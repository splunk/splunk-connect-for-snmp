import json
import runpy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from redbeat.decoder import RedBeatJSONEncoder
from redbeat.schedulers import RedBeatScheduler, RedBeatSchedulerEntry
from test_polling_jitter_integration import NOW, read_message

from splunk_connect_for_snmp import customtaskmanager
from splunk_connect_for_snmp.common import polling_jitter
from splunk_connect_for_snmp.common.polling_jitter import (
    INITIAL_REGISTRATION,
    SCHEDULE_CONTEXT,
    JitterSettings,
    calculate_offset,
)
from splunk_connect_for_snmp.common.task_generator import (
    PollTaskGenerator,
    WalkTaskGenerator,
)
from splunk_connect_for_snmp.inventory import tasks as inventory_tasks
from splunk_connect_for_snmp.jitter_reconcile import apply_entry_policy


def _load(entry):
    return RedBeatSchedulerEntry.from_key(entry.key, app=entry.app)


def _score(entry):
    return entry.app.redbeat_redis.zscore(
        entry.app.redbeat_conf.schedule_key, entry.key
    )


def _entry(
    app,
    device="agent-01",
    kind="poll",
    interval=60,
    due=NOW,
    count=7,
    managed=False,
    window=60,
    immediate=False,
):
    generator = (
        WalkTaskGenerator(f"{device}:161", interval, app, None, "Walk")
        if kind == "walk"
        else PollTaskGenerator(f"{device}:161", interval, app, None, ["A", "B"], 120)
    )
    definition = generator.generate_task_definition()
    definition["run_immediately"] = immediate
    entry = RedBeatSchedulerEntry(**definition)
    entry.total_run_count = count
    entry.last_run_at = due - timedelta(seconds=interval)
    if managed:
        settings = (
            JitterSettings(True, poll_windows_by_interval={interval: window})
            if kind == "poll"
            else JitterSettings(True, window)
        )
        _, fingerprint = calculate_offset(device, 161, interval, kind, settings)
        entry.save_with_first_due(due, fingerprint)
    else:
        entry.save()
        meta = {
            "last_run_at": entry.last_run_at,
            "total_run_count": count,
        }
        app.redbeat_redis.hset(
            entry.key, "meta", json.dumps(meta, cls=RedBeatJSONEncoder)
        )
        app.redbeat_redis.zadd(
            app.redbeat_conf.schedule_key, {entry.key: due.timestamp()}
        )
    return _load(entry)


@pytest.fixture
def automatic(app, monkeypatch):
    app.now = lambda: NOW
    app.conf.redbeat_entry_policy = apply_entry_policy
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(True, 60))
    scheduler = RedBeatScheduler(app, lazy=True, max_interval=10)
    try:
        yield scheduler
    finally:
        scheduler.close()


@pytest.fixture
def profile_walk_callback(app, monkeypatch):
    monkeypatch.setattr(customtaskmanager, "app", app)
    monkeypatch.setattr(inventory_tasks, "app", app)
    monkeypatch.setattr(inventory_tasks, "get_mongo_client", MagicMock())
    get_inventory = MagicMock()
    monkeypatch.setattr(inventory_tasks, "get_inventory", get_inventory)
    profile_manager = MagicMock()
    monkeypatch.setattr(inventory_tasks, "ProfilesManager", profile_manager)

    def run(device, interval=120, *, initial=False, profiles=("a", "b", "c", "d", "e")):
        get_inventory.return_value = SimpleNamespace(
            address=device, port=161, profiles=profiles, smart_profiles=False
        )
        profile_manager.return_value.return_collection.return_value = {
            profile: {"frequency": interval} for profile in profiles
        }
        work = {"address": f"{device}:161", "chain_of_tasks_expiry_time": 120}
        if initial:
            work[SCHEDULE_CONTEXT] = INITIAL_REGISTRATION
        inventory_tasks.inventory_setup_poller(work)
        entries = [
            RedBeatSchedulerEntry.from_key(key, app=app)
            for key in app.redbeat_redis.scan_iter(
                f"redbeat:sc4snmp;{device}:161;{interval};poll*"
            )
        ]
        by_profiles = {
            tuple(sorted(entry.kwargs["profiles"])): entry for entry in entries
        }
        assert len(by_profiles) == len(entries)
        return by_profiles

    return run


@pytest.mark.parametrize(
    "interval,use_default", [(120, True), (120, False), (300, False), (301, False)]
)
def test_profile_window_groups_run_independently_after_beat_restart(
    app, monkeypatch, profile_walk_callback, interval, use_default
):
    settings = JitterSettings(
        True,
        use_default_poll_window=use_default,
        poll_windows_by_interval={interval: 30},
        poll_windows_by_profile={"e": (31, 90)},
    )
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    app.conf.redbeat_entry_policy = apply_entry_policy
    created_at = NOW + timedelta(microseconds=250000)
    app.now = lambda: created_at
    groups = profile_walk_callback("agent-01", interval, initial=True)
    assert set(groups) == {("a", "b", "c", "d"), ("e",)}
    primary, split = groups[("a", "b", "c", "d")], groups[("e",)]
    assert primary.name == f"sc4snmp;agent-01:161;{interval};poll"
    assert split.key != primary.key
    due_times = []
    for entry, window in ((primary, 30), (split, (31, 90))):
        offset, fingerprint = calculate_offset(
            "agent-01",
            161,
            interval,
            "poll",
            JitterSettings(True, poll_windows_by_interval={interval: window}),
        )
        first_due = created_at + timedelta(
            seconds=offset + (interval if interval <= 300 else 0)
        )
        assert entry.jitter_fingerprint == fingerprint
        assert entry.last_run_at + entry.schedule.run_every == first_due
        assert _score(entry) == int(first_due.timestamp())
        due_times.append(first_due)
    assert due_times[0] < due_times[1]

    # A retry of the first WALK must not make either pending POLL run early.
    retried = profile_walk_callback("agent-01", interval, initial=True)
    for profiles, entry in retried.items():
        assert entry.entry_id == groups[profiles].entry_id
        assert entry.last_run_at == groups[profiles].last_run_at
        assert not entry._strtobool(entry.run_immediately)

    scheduler = RedBeatScheduler(app, lazy=True)
    with app.connection_for_read() as connection:
        queue = connection.SimpleQueue(app.conf.task_default_queue)
        try:
            app.now = lambda: due_times[0] - timedelta(microseconds=1)
            scheduler.tick()
            assert read_message(queue) is None
            scheduler.close()
            scheduler = RedBeatScheduler(app, lazy=True)

            for entry, due in zip((primary, split), due_times):
                app.now = lambda due=due: due
                scheduler.tick()
                message = read_message(queue)
                assert message is not None
                assert set(message.payload[1]["profiles"]) == set(
                    entry.kwargs["profiles"]
                )
                message.ack()
                assert read_message(queue) is None
                stored = _load(entry)
                assert stored.entry_id == entry.entry_id
                assert stored.total_run_count == 1
                assert stored.last_run_at == due
                assert _score(stored) == int(
                    (due + timedelta(seconds=interval)).timestamp()
                )
        finally:
            queue.close()
            scheduler.close()


def test_reordering_profiles_preserves_poll_keys_and_accepted_deadlines(
    app, monkeypatch, profile_walk_callback
):
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(
            True,
            poll_windows_by_interval={120: 30},
            poll_windows_by_profile={"d": (31, 90), "e": (31, 90)},
        ),
    )
    app.now = lambda: NOW
    groups = profile_walk_callback(
        "agent-01", initial=True, profiles=("e", "c", "d", "a", "b")
    )
    primary, split = groups[("a", "b", "c")], groups[("d", "e")]
    assert primary.name == "sc4snmp;agent-01:161;120;poll"
    assert split.name == f"{primary.name};d"
    assert primary.kwargs["profiles"] == ["a", "b", "c"]
    assert split.kwargs["profiles"] == ["d", "e"]
    accepted = {
        profiles: (entry.key, entry.entry_id, entry.last_run_at, _score(entry))
        for profiles, entry in groups.items()
    }

    app.now = lambda: NOW + timedelta(seconds=10)
    updated = profile_walk_callback(
        "agent-01", profiles=("b", "a", "d", "c", "e", "b", "d")
    )
    assert {profiles: entry.kwargs for profiles, entry in updated.items()} == {
        profiles: entry.kwargs for profiles, entry in groups.items()
    }
    assert {
        profiles: (entry.key, entry.entry_id, entry.last_run_at, _score(entry))
        for profiles, entry in updated.items()
    } == accepted


def test_profile_window_groups_keep_deadlines_until_walk_reconciles_toggle(
    app, monkeypatch, automatic, profile_walk_callback
):
    def settings(enabled=True, window=(31, 90)):
        return JitterSettings(
            enabled,
            poll_windows_by_interval={120: 30},
            poll_windows_by_profile={"e": window},
        )

    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings())
    groups = profile_walk_callback("agent-01", initial=True)
    primary, split = groups[("a", "b", "c", "d")], groups[("e",)]
    accepted = {key: (entry.entry_id, _score(entry)) for key, entry in groups.items()}
    saved_due = accepted[("e",)][1]

    # A repeated callback and a bounds edit with the same membership retain
    # the existing identities and both accepted deadlines.
    for window in ((31, 90), (95, 100)):
        monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings(window=window))
        updated = profile_walk_callback("agent-01")
        assert {
            key: (entry.entry_id, _score(entry)) for key, entry in updated.items()
        } == accepted

    app.now = lambda: datetime.fromtimestamp(saved_due, timezone.utc)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(split))
    publish.assert_called_once()
    assert publish.call_args.args[2]["profiles"] == ["e"]
    assert _load(split).jitter_fingerprint.startswith("sha256-v1:95-100:")
    assert 95 <= _score(split) - saved_due - 120 <= 100

    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings(enabled=False))
    primary_due = _score(primary)
    merged = profile_walk_callback("agent-01")
    all_profiles = ("a", "b", "c", "d", "e")
    assert set(merged) == {all_profiles}
    assert merged[all_profiles].entry_id == primary.entry_id
    assert _score(merged[all_profiles]) == primary_due
    assert not app.redbeat_redis.exists(split.key)
    assert _score(split) is None

    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings())
    regrouped = profile_walk_callback("agent-01")
    assert set(regrouped) == set(groups)
    assert regrouped[("a", "b", "c", "d")].entry_id == primary.entry_id
    assert _score(regrouped[("a", "b", "c", "d")]) == primary_due
    assert regrouped[("e",)].entry_id != split.entry_id


def test_split_poll_recovery_and_device_delete_leave_other_target_intact(
    app, monkeypatch, automatic, profile_walk_callback
):
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(
            True,
            poll_windows_by_interval={120: 30},
            poll_windows_by_profile={"e": (31, 90)},
        ),
    )
    other = profile_walk_callback("other-agent-01", initial=True)
    groups = profile_walk_callback("agent-01", initial=True)
    primary, split = groups[("a", "b", "c", "d")], groups[("e",)]
    split.delete()
    recovered = profile_walk_callback("agent-01")
    assert recovered[("a", "b", "c", "d")].entry_id == primary.entry_id
    assert recovered[("e",)].entry_id != split.entry_id
    assert not recovered[("e",)].jitter_fingerprint
    assert _score(recovered[("e",)]) == (NOW + timedelta(seconds=120)).timestamp()

    incomplete_key = f"{primary.key};incomplete"
    app.redbeat_redis.hset(incomplete_key, "meta", "{}")
    app.redbeat_redis.zadd(
        app.redbeat_conf.schedule_key, {incomplete_key: NOW.timestamp()}
    )
    other_namespace_key = incomplete_key.replace(
        "redbeat:sc4snmp;", "redbeat:other-sc4snmp;", 1
    )
    app.redbeat_redis.hset(other_namespace_key, "meta", "{}")
    foreign_key = f"foreign:{primary.key}"
    app.redbeat_redis.hset(foreign_key, "meta", "{}")
    customtaskmanager.CustomPeriodicTaskManager().delete_all_tasks_of_host(
        "agent-01:161"
    )
    assert not app.redbeat_redis.exists(incomplete_key)
    assert (
        app.redbeat_redis.zscore(app.redbeat_conf.schedule_key, incomplete_key) is None
    )
    assert app.redbeat_redis.exists(other_namespace_key)
    assert app.redbeat_redis.exists(foreign_key)
    for entry in recovered.values():
        assert not app.redbeat_redis.exists(entry.key)
        assert _score(entry) is None
    for entry in other.values():
        assert _load(entry).entry_id == entry.entry_id
        assert _score(entry) is not None

    readded = profile_walk_callback("agent-01", initial=True)
    for key, entry in readded.items():
        assert entry.entry_id != recovered[key].entry_id
        assert entry.jitter_fingerprint == groups[key].jitter_fingerprint


def test_500_devices_adopt_change_window_disable_and_reenable(
    app, monkeypatch, automatic
):
    entries = [
        _entry(app, f"agent-{index:04}", kind, interval)
        for index in range(500)
        for kind, interval in (("walk", 1800), ("poll", 60), ("poll", 600))
    ]
    payloads = {entry.key: (entry.kwargs, entry.options) for entry in entries}
    keys = {entry.key for entry in entries}
    assert len(keys) == 1500
    settings_sequence = (
        JitterSettings(True, 60),
        JitterSettings(True, 120),
        JitterSettings(False, 120),
        JitterSettings(True, 120),
    )
    for transition, settings in enumerate(settings_sequence):
        monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
        with patch.object(app, "send_task") as publish:
            for original in entries:
                entry = _load(original)
                seconds = int(entry.schedule.run_every.total_seconds())
                kind = "walk" if entry.task.endswith(".walk") else "poll"
                device = entry.kwargs["address"].rsplit(":", 1)[0]
                due = datetime.fromtimestamp(_score(entry), timezone.utc)
                before = app.redbeat_redis.hgetall(entry.key)
                app.now = lambda: due - timedelta(microseconds=1)
                with patch.object(polling_jitter.hashlib, "sha256") as hashing:
                    automatic.maybe_due(entry)
                hashing.assert_not_called()
                assert app.redbeat_redis.hgetall(entry.key) == before
                assert _score(entry) == due.timestamp()

                app.now = lambda: due
                automatic.maybe_due(_load(entry))
                stored = _load(entry)
                baseline = due.timestamp() + seconds
                if settings.enabled:
                    offset, fingerprint = calculate_offset(
                        device, 161, seconds, kind, settings
                    )
                    same_cap = transition == 1 and seconds == 60
                    expected = baseline + (0 if same_cap else offset)
                    assert stored.jitter_fingerprint == fingerprint
                else:
                    quotient, remainder = divmod(baseline, seconds)
                    expected = (quotient + (remainder * 2 >= seconds)) * seconds
                    assert stored.jitter_fingerprint is None
                assert _score(stored) == expected
                assert expected > due.timestamp()
                assert stored.total_run_count == 8 + transition
                assert (stored.kwargs, stored.options) == payloads[stored.key]
        assert publish.call_count == 1500

    restarted = RedBeatScheduler(app, lazy=True, max_interval=10)
    try:
        app.now = lambda: NOW - timedelta(seconds=1)
        before = {
            entry.key: (app.redbeat_redis.hgetall(entry.key), _score(entry))
            for entry in entries
        }
        with patch.object(polling_jitter.hashlib, "sha256") as hashing:
            for entry in entries:
                restarted.maybe_due(_load(entry))
        hashing.assert_not_called()
        assert before == {
            entry.key: (app.redbeat_redis.hgetall(entry.key), _score(entry))
            for entry in entries
        }
        assert app.redbeat_redis.zcard(app.redbeat_conf.schedule_key) == 1500
        assert (
            set(app.redbeat_redis.zrange(app.redbeat_conf.schedule_key, 0, -1)) == keys
        )
    finally:
        restarted.close()


@pytest.mark.parametrize(
    "kind,interval,old_window",
    [
        ("walk", 1800, 120),
        ("poll", 60, 120),
        ("poll", 600, 120),
        ("poll", 200, (40, 90)),
    ],
)
def test_disabled_invalid_window_preserves_saved_run_and_allows_reenable(
    app, monkeypatch, automatic, kind, interval, old_window
):
    due = NOW + timedelta(seconds=20)
    entry = _entry(
        app, kind=kind, interval=interval, due=due, managed=True, window=old_window
    )
    accepted = app.redbeat_redis.hgetall(entry.key)
    monkeypatch.setenv("POLLING_JITTER_ENABLED", "false")
    monkeypatch.setenv("POLLING_JITTER_DEFAULT_WINDOW_SECONDS", "abc")
    settings = runpy.run_path(polling_jitter.__file__)["JITTER_SETTINGS"]
    assert (settings.enabled, settings.window_seconds) == (False, 60)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)

    app.now = lambda: due - timedelta(microseconds=1)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(entry))
    publish.assert_not_called()
    assert app.redbeat_redis.hgetall(entry.key) == accepted
    assert _score(entry) == due.timestamp()

    app.now = lambda: due
    with (
        patch.object(app, "send_task") as publish,
        patch.object(polling_jitter.hashlib, "sha256") as hashing,
    ):
        automatic.maybe_due(_load(entry))
    publish.assert_called_once()
    hashing.assert_not_called()
    stored = _load(entry)
    baseline = due.timestamp() + interval
    quotient, remainder = divmod(baseline, interval)
    following = (quotient + (remainder * 2 >= interval)) * interval
    assert _score(stored) == following
    assert stored.jitter_fingerprint is None
    assert stored.total_run_count == 8
    assert stored.kwargs == entry.kwargs
    assert not app.redbeat_redis.sismember("run_immediately", entry.key)

    app.now = lambda: datetime.fromtimestamp(following, timezone.utc)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(stored)
    publish.assert_called_once()
    assert _score(entry) == following + interval
    assert _load(entry).jitter_fingerprint is None

    monkeypatch.setenv("POLLING_JITTER_ENABLED", "true")
    monkeypatch.setenv("POLLING_JITTER_DEFAULT_WINDOW_SECONDS", "120")
    settings = runpy.run_path(polling_jitter.__file__)["JITTER_SETTINGS"]
    assert (settings.enabled, settings.window_seconds) == (True, 120)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    stored_due = _score(entry)
    app.now = lambda: datetime.fromtimestamp(stored_due, timezone.utc)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(entry))
    publish.assert_called_once()
    offset, fingerprint = calculate_offset("agent-01", 161, interval, kind, settings)
    assert _score(entry) == stored_due + interval + offset
    assert _load(entry).jitter_fingerprint == fingerprint
    assert _load(entry).total_run_count == 10


@pytest.mark.parametrize("interval,base_delay", [(200, 200), (301, 0)])
def test_configured_range_phases_first_poll_and_survives_scheduler_restart(
    app, monkeypatch, interval, base_delay
):
    monkeypatch.setenv("POLLING_JITTER_ENABLED", "true")
    monkeypatch.setenv(
        "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL",
        json.dumps(
            [
                {"interval": 200, "window": [40, 90]},
                {"interval": 301, "window": [40, 90]},
                {"interval": 601, "window": 300},
            ]
        ),
    )
    settings = runpy.run_path(polling_jitter.__file__)["JITTER_SETTINGS"]
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    monkeypatch.setattr(customtaskmanager, "app", app)
    app.conf.redbeat_entry_policy = apply_entry_policy
    created_at = NOW + timedelta(microseconds=250000)
    app.now = lambda: created_at
    definition = PollTaskGenerator(
        "agent-01:161", interval, app, None, ["A", "B"], 120
    ).generate_task_definition()
    customtaskmanager.CustomPeriodicTaskManager().manage_task(
        initial_registration=True, **definition
    )
    entry = RedBeatSchedulerEntry.from_key("redbeat:" + definition["name"], app=app)
    due = entry.last_run_at + entry.schedule.run_every
    offset = (due - created_at).total_seconds() - base_delay
    assert 40 <= offset <= 90
    assert offset.is_integer()
    assert entry.jitter_fingerprint.startswith("sha256-v1:40-90:")
    assert _score(entry) == int(due.timestamp())

    scheduler = RedBeatScheduler(app, lazy=True)
    with app.connection_for_read() as connection:
        queue = connection.SimpleQueue(app.conf.task_default_queue)
        try:
            app.now = lambda: due - timedelta(microseconds=1)
            scheduler.tick()
            assert read_message(queue) is None
            scheduler.close()

            scheduler = RedBeatScheduler(app, lazy=True)
            app.now = lambda: due
            scheduler.tick()
            message = read_message(queue)
            assert message is not None
            assert message.payload[1]["profiles"] == ["A", "B"]
            message.ack()
            assert read_message(queue) is None
            stored = _load(entry)
            assert stored.entry_id == entry.entry_id
            assert stored.jitter_fingerprint == entry.jitter_fingerprint
            assert stored.total_run_count == 1
            assert stored.last_run_at == due
            assert _score(stored) == int(
                (due + timedelta(seconds=interval)).timestamp()
            )
        finally:
            queue.close()
            scheduler.close()


@pytest.mark.parametrize("kind,interval", [("walk", 1800), ("poll", 60), ("poll", 600)])
def test_recovery_first_run_keeps_old_due_then_phases_following_interval(
    app, monkeypatch, automatic, kind, interval
):
    immediate = kind == "walk" or interval > 300
    first = NOW if immediate else NOW + timedelta(seconds=interval)
    entry = _entry(
        app, kind=kind, interval=interval, due=first, count=0, immediate=immediate
    )
    before = app.redbeat_redis.hgetall(entry.key)
    if not immediate:
        app.now = lambda: first - timedelta(microseconds=1)
        with patch.object(app, "send_task") as publish:
            automatic.maybe_due(entry)
        publish.assert_not_called()
    assert app.redbeat_redis.hgetall(entry.key) == before
    assert not _load(entry).jitter_fingerprint
    app.now = lambda: first
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_called_once()
    stored = _load(entry)
    offset, fingerprint = calculate_offset(
        "agent-01", 161, interval, kind, JitterSettings(True, 60)
    )
    assert stored.total_run_count == 1
    assert stored.jitter_fingerprint == fingerprint
    assert _score(stored) == (first + timedelta(seconds=interval + offset)).timestamp()
    assert "_schedule_context" not in publish.call_args.args[2]


@pytest.mark.parametrize("kind,interval", [("walk", 1800), ("poll", 60), ("poll", 600)])
def test_exact_adoption_due_and_normal_following_intervals(
    app, monkeypatch, automatic, kind, interval
):
    entry = _entry(app, kind=kind, interval=interval)
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_called_once()
    offset, _ = calculate_offset(
        "agent-01", 161, interval, kind, JitterSettings(True, 60)
    )
    due = datetime.fromtimestamp(_score(entry), timezone.utc)
    assert due == NOW + timedelta(seconds=interval + offset)
    for cycle in range(3):
        current = due + timedelta(seconds=cycle * interval)
        app.now = lambda: current - timedelta(microseconds=1)
        with patch.object(app, "send_task") as publish:
            automatic.tick()
        publish.assert_not_called()
        app.now = lambda: current
        with patch.object(app, "send_task") as publish:
            automatic.tick()
        publish.assert_called_once()
        stored = _load(entry)
        assert stored.total_run_count == 9 + cycle
        assert stored.last_run_at == current
        assert _score(stored) == (current + timedelta(seconds=interval)).timestamp()


@pytest.mark.parametrize(
    "interval,old_window,new_window",
    [
        (60, 60, 120),
        (10, 9, 10),
        (10, 10, 9),
        (60, 59, 60),
        (60, 60, 59),
        (200, (40, 200), (40, 199)),
    ],
)
def test_same_effective_window_changes_only_saved_fingerprint(
    app, monkeypatch, automatic, interval, old_window, new_window
):
    entry = _entry(
        app,
        interval=interval,
        due=NOW + timedelta(seconds=41),
        managed=True,
        window=old_window,
    )
    before = app.redbeat_redis.hgetall(entry.key)
    score = _score(entry)
    settings = JitterSettings(True, poll_windows_by_interval={interval: new_window})
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    automatic.maybe_due(entry)
    assert app.redbeat_redis.hgetall(entry.key) == before
    assert _score(entry) == score
    app.now = lambda: datetime.fromtimestamp(score, timezone.utc)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(entry))
    publish.assert_called_once()
    after = app.redbeat_redis.hgetall(entry.key)
    assert set(before) == set(after)
    assert {field for field in before if before[field] != after[field]} == {
        "jitter_fingerprint",
        "meta",
    }
    assert _score(entry) == score + interval
    _, fingerprint = calculate_offset("agent-01", 161, interval, "poll", settings)
    assert _load(entry).jitter_fingerprint == fingerprint


@pytest.mark.parametrize(
    "interval,old_window,new_window",
    [
        (600, 120, 10),
        (600, 60, 120),
        (10, 8, 9),
        (10, 9, 8),
        (60, 58, 59),
        (200, 90, (40, 90)),
        (200, (40, 90), (60, 90)),
        (200, (40, 90), 90),
    ],
)
def test_effective_window_change_adds_new_offset_once_without_subtracting_old(
    app, monkeypatch, automatic, interval, old_window, new_window
):
    entry = _entry(
        app,
        interval=interval,
        due=NOW + timedelta(seconds=55),
        managed=True,
        window=old_window,
    )
    settings = JitterSettings(True, poll_windows_by_interval={interval: new_window})
    offset, fingerprint = calculate_offset("agent-01", 161, interval, "poll", settings)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    before = app.redbeat_redis.hgetall(entry.key)
    automatic.maybe_due(entry)
    assert app.redbeat_redis.hgetall(entry.key) == before
    assert _score(entry) == (NOW + timedelta(seconds=55)).timestamp()
    app.now = lambda: NOW + timedelta(seconds=55)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(entry))
    publish.assert_called_once()
    stored = _load(entry)
    assert stored.jitter_fingerprint == fingerprint
    next_due = NOW + timedelta(seconds=55 + interval + offset)
    assert _score(stored) == next_due.timestamp()
    before = app.redbeat_redis.hgetall(entry.key)
    with patch.object(polling_jitter.hashlib, "sha256") as hashing:
        automatic.maybe_due(stored)
    hashing.assert_not_called()
    assert app.redbeat_redis.hgetall(entry.key) == before

    app.now = lambda: next_due
    with (
        patch.object(app, "send_task") as publish,
        patch.object(polling_jitter.hashlib, "sha256") as hashing,
    ):
        automatic.maybe_due(stored)
    publish.assert_called_once()
    hashing.assert_not_called()
    assert _score(entry) == (next_due + timedelta(seconds=interval)).timestamp()


@pytest.mark.parametrize(
    "kind,interval,old_window,expected_window",
    [
        ("walk", 1800, 60, 120),
        ("poll", 600, 60, 300),
        ("poll", 60, 60, 120),
        ("poll", 90, 60, 60),
        ("poll", 900, 240, 60),
    ],
)
def test_window_overrides_apply_after_saved_run_and_preserve_cadence(
    app, monkeypatch, automatic, kind, interval, old_window, expected_window
):
    due = NOW + timedelta(seconds=20)
    entry = _entry(
        app, kind=kind, interval=interval, due=due, managed=True, window=old_window
    )
    settings = JitterSettings(
        True, 60, walk_window_seconds=120, poll_windows_by_interval={600: 300, 60: 120}
    )
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    initial = app.redbeat_redis.hgetall(entry.key)

    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(entry)
        publish.assert_not_called()
        assert app.redbeat_redis.hgetall(entry.key) == initial
        assert _score(entry) == due.timestamp()

        app.now = lambda: due
        automatic.maybe_due(_load(entry))
        publish.assert_called_once()

        offset, fingerprint = calculate_offset(
            "agent-01", 161, interval, kind, JitterSettings(True, expected_window)
        )
        changed_range = min(old_window, interval - 1) != min(
            expected_window, interval - 1
        )
        next_due = due + timedelta(seconds=interval + (offset if changed_range else 0))
        stored = _load(entry)
        assert stored.jitter_fingerprint == fingerprint
        assert stored.kwargs == entry.kwargs
        assert _score(entry) == next_due.timestamp()

        app.now = lambda: next_due
        automatic.maybe_due(stored)
        assert publish.call_count == 2
        assert _score(entry) == (next_due + timedelta(seconds=interval)).timestamp()
        assert _load(entry).total_run_count == entry.total_run_count + 2


@pytest.mark.parametrize("due_seconds,expected", [(80, 120), (90, 180), (100, 180)])
def test_disable_selects_nearest_future_boundary_with_ties_later(
    app, monkeypatch, automatic, due_seconds, expected
):
    entry = _entry(app, due=NOW + timedelta(seconds=due_seconds), managed=True)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(False, 60))
    before = app.redbeat_redis.hgetall(entry.key)
    automatic.maybe_due(entry)
    assert app.redbeat_redis.hgetall(entry.key) == before
    assert _score(entry) == (NOW + timedelta(seconds=due_seconds)).timestamp()
    app.now = lambda: NOW + timedelta(seconds=due_seconds)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(entry))
    publish.assert_called_once()
    stored = _load(entry)
    assert stored.jitter_fingerprint is None
    assert _score(stored) == (NOW + timedelta(seconds=expected)).timestamp()
    assert stored.last_run_at == NOW + timedelta(seconds=expected - 60)
    assert stored.total_run_count == 8


@pytest.mark.parametrize(
    "after_lower,microseconds,expected",
    [(104, 500000, 270), (105, 0, 480), (105, 1, 480), (106, 500000, 480)],
)
def test_disable_210_second_grid_uses_fractional_reservation_without_rounding(
    app, monkeypatch, automatic, after_lower, microseconds, expected
):
    # These 210-second UTC boundaries are 12:04:30 and 12:08:00 on this date.
    # Disable chooses the one nearest to reservation + interval, with ties later.
    due = NOW + timedelta(seconds=60 + after_lower)
    entry = _entry(app, interval=210, due=due, managed=True)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(False, 60))
    app.now = lambda: due + timedelta(microseconds=microseconds)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(_load(entry))
    publish.assert_called_once()
    stored = _load(entry)
    assert stored.jitter_fingerprint is None
    assert stored.total_run_count == 8
    assert _score(stored) == (NOW + timedelta(seconds=expected)).timestamp()
    assert _score(stored) % 210 == 0


def test_disable_keeps_current_run_when_nearest_boundary_has_passed(
    app, monkeypatch, automatic
):
    entry = _entry(app, due=NOW + timedelta(seconds=80), managed=True)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(False, 60))
    app.now = lambda: NOW + timedelta(seconds=70)
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_not_called()
    assert _score(entry) == (NOW + timedelta(seconds=80)).timestamp()
    assert _load(entry).jitter_fingerprint
    app.now = lambda: NOW + timedelta(seconds=80)
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_called_once()
    stored = _load(entry)
    assert stored.jitter_fingerprint is None
    assert stored.total_run_count == 8
    assert _score(stored) == (NOW + timedelta(seconds=120)).timestamp()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("run_immediately", [False, True])
def test_pending_requests_run_before_policy_changes(
    app, monkeypatch, automatic, enabled, run_immediately
):
    entry = _entry(app, interval=600, due=NOW + timedelta(seconds=600), managed=True)
    request_due = NOW if run_immediately else NOW + timedelta(seconds=15)
    entry.request_run(request_due, run_immediately=run_immediately)
    accepted = app.redbeat_redis.hgetall(entry.key)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(enabled, 120))
    loaded = _load(entry)
    app.now = lambda: request_due - timedelta(microseconds=1)
    with patch.object(app, "send_task") as publish:
        automatic.maybe_due(loaded)
    publish.assert_not_called()
    assert app.redbeat_redis.hgetall(entry.key) == accepted
    app.now = lambda: request_due
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_called_once()
    stored = _load(entry)
    assert not stored._strtobool(stored.run_immediately)
    assert stored.total_run_count == 8
    assert bool(stored.jitter_fingerprint) is enabled


def test_initial_walk_arguments_are_served_before_window_adoption(
    app, monkeypatch, automatic
):
    entry = _entry(app, kind="walk", interval=1800, count=0, managed=True)
    definition = json.loads(app.redbeat_redis.hget(entry.key, "definition"))
    definition["first_run_kwargs"] = {"_schedule_context": "initial_registration"}
    app.redbeat_redis.hset(entry.key, "definition", json.dumps(definition))
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(True, 120))
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_called_once()
    assert publish.call_args.args[2]["_schedule_context"] == "initial_registration"
    stored = _load(entry)
    assert stored.total_run_count == 1
    assert stored.first_run_kwargs == {}
    assert stored.jitter_fingerprint.startswith("sha256-v1:120:")


@pytest.mark.parametrize(
    "interval,wait,ordinary_interval", [(300, 300, 20), (301, 0, 20), (301, 0, 600)]
)
def test_selective_first_walk_registers_only_matching_poll_schedules_with_jitter(
    app, monkeypatch, automatic, interval, wait, ordinary_interval
):
    settings = JitterSettings(
        enabled=True,
        use_default_poll_window=False,
        poll_windows_by_profile={"A": (40, 90), "B": (40, 90)},
    )
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", settings)
    monkeypatch.setattr(customtaskmanager, "app", app)
    monkeypatch.setattr(inventory_tasks, "app", app)
    manager = customtaskmanager.CustomPeriodicTaskManager()
    target = "agent-01:161"
    definition = WalkTaskGenerator(
        target, 1800, app, None, "Walk"
    ).generate_task_definition()
    # The loader omits this flag when protecting a possibly concurrent first WALK.
    definition.pop("run_immediately")
    manager.manage_task(initial_registration=True, **definition)
    walk = RedBeatSchedulerEntry.from_key(f"redbeat:{definition['name']}", app=app)
    walk_offset, walk_fingerprint = calculate_offset(
        "agent-01", 161, 1800, "walk", JitterSettings(True)
    )
    walk_due = NOW + timedelta(seconds=walk_offset)
    assert walk.jitter_fingerprint == walk_fingerprint
    assert _score(walk) == walk_due.timestamp()
    assert not walk.is_due()[0]
    assert walk.first_run_kwargs == {SCHEDULE_CONTEXT: INITIAL_REGISTRATION}
    assert SCHEDULE_CONTEXT not in walk.kwargs
    app.now = lambda: walk_due
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_called_once()
    first_work = publish.call_args.args[2]
    assert first_work[SCHEDULE_CONTEXT] == INITIAL_REGISTRATION
    assert not _load(walk).first_run_kwargs
    assert _load(walk).jitter_fingerprint == walk_fingerprint
    assert _score(walk) == (walk_due + timedelta(seconds=1800)).timestamp()

    # Pass the dispatched WALK context through the production profile callback.
    inventory = SimpleNamespace(
        address="agent-01", port=161, profiles=["A", "B", "C"], smart_profiles=False
    )
    profiles = {
        "A": {"frequency": interval},
        "B": {"frequency": interval},
        "C": {"frequency": ordinary_interval},
    }
    with (
        patch.object(inventory_tasks, "get_mongo_client", return_value=MagicMock()),
        patch.object(inventory_tasks, "get_inventory", return_value=inventory),
        patch.object(inventory_tasks, "ProfilesManager") as profile_manager,
        patch.object(
            customtaskmanager,
            "schedule_window",
            wraps=customtaskmanager.schedule_window,
        ) as resolve_window,
    ):
        profile_manager.return_value.return_collection.return_value = profiles
        inventory_tasks.inventory_setup_poller(first_work)
    assert resolve_window.call_count == 2

    selected = RedBeatSchedulerEntry.from_key(
        f"redbeat:sc4snmp;{target};{interval};poll", app=app
    )
    ordinary = RedBeatSchedulerEntry.from_key(
        f"redbeat:sc4snmp;{target};{ordinary_interval};poll", app=app
    )
    offset, fingerprint = calculate_offset(
        "agent-01",
        161,
        interval,
        "poll",
        JitterSettings(True, poll_windows_by_interval={interval: (40, 90)}),
    )
    assert selected.jitter_fingerprint == fingerprint
    assert selected.last_run_at + selected.schedule.run_every == walk_due + timedelta(
        seconds=wait + offset
    )
    assert set(selected.kwargs["profiles"]) == {"A", "B"}
    assert not ordinary.jitter_fingerprint
    assert (
        _score(ordinary)
        == (walk_due + timedelta(seconds=ordinary_interval)).timestamp()
    )
    assert bool(app.redbeat_redis.sismember("run_immediately", ordinary.key)) == (
        ordinary_interval > 300
    )
    assert SCHEDULE_CONTEXT not in selected.kwargs
    assert app.redbeat_redis.zcard(app.redbeat_conf.schedule_key) == 3


@pytest.mark.parametrize(
    "interleaving", ["pending", "selected", "reserved", "replaced", "urgent"]
)
def test_first_walk_update_preserves_one_shot_state_with_selective_polls(
    app, monkeypatch, automatic, interleaving
):
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(
            True, use_default_poll_window=False, poll_windows_by_profile={"A": 20}
        ),
    )
    monkeypatch.setattr(customtaskmanager, "app", app)
    manager = customtaskmanager.CustomPeriodicTaskManager()
    definition = WalkTaskGenerator(
        "agent-01:161", 1800, app, None, "Walk"
    ).generate_task_definition()
    manager.manage_task(initial_registration=True, **definition)
    first = RedBeatSchedulerEntry.from_key(f"redbeat:{definition['name']}", app=app)
    first_due = first.last_run_at + first.schedule.run_every
    assert first_due > NOW
    assert first.jitter_fingerprint
    updates = {"name": first.name, "kwargs": {**first.kwargs, "profile": "UpdatedWalk"}}
    if interleaving == "urgent":
        updates["run_immediately"] = True

    if interleaving == "selected":
        app.now = lambda: first_due
        selected = automatic.schedule[first.name]
        assert selected.kwargs == first.kwargs
        assert not app.redbeat_redis.sismember("run_immediately", first.key)
        updates["schedule"] = WalkTaskGenerator(
            "agent-01:161", 3600, app, None, "UpdatedWalk"
        ).generate_task_definition()["schedule"]
    elif interleaving == "reserved":
        app.now = lambda: first_due
        with patch.object(app, "send_task") as publish:
            automatic.tick()
        assert publish.call_args.args[2][SCHEDULE_CONTEXT] == INITIAL_REGISTRATION
    elif interleaving == "replaced":
        first.delete()
        manager.manage_task(initial_registration=True, **definition)
    accepted = _load(first)
    score = _score(accepted)

    if interleaving == "replaced":
        with pytest.raises(KeyError):
            manager.update_task(first, updates)
        assert _load(first).kwargs == accepted.kwargs
        assert accepted.entry_id != first.entry_id
    else:
        manager.update_task(
            first, updates, inventory_update=interleaving in ("pending", "selected")
        )
        assert _load(first).kwargs["profile"] == "UpdatedWalk"
    stored = _load(first)
    assert stored.entry_id == accepted.entry_id
    expected_context = {} if interleaving == "urgent" else accepted.first_run_kwargs
    assert stored.first_run_kwargs == expected_context
    assert stored.total_run_count == accepted.total_run_count
    assert _score(stored) == (NOW.timestamp() if interleaving == "urgent" else score)

    if interleaving in ("pending", "selected", "urgent"):
        if interleaving == "pending":
            app.now = lambda: first_due
        with patch.object(app, "send_task") as publish:
            if interleaving == "selected":
                automatic.maybe_due(selected)
                publish.assert_not_called()
            automatic.tick()
        publish.assert_called_once()
        assert publish.call_args.args[2].get(SCHEDULE_CONTEXT) == expected_context.get(
            SCHEDULE_CONTEXT
        )
        assert publish.call_args.args[2]["profile"] == "UpdatedWalk"
        assert not _load(first).first_run_kwargs
        if interleaving == "selected":
            assert _score(first) == (first_due + timedelta(seconds=3600)).timestamp()


def test_profile_assignment_changes_apply_after_the_accepted_poll(
    app, monkeypatch, automatic
):
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(
            True, use_default_poll_window=False, poll_windows_by_profile={"A": (3, 7)}
        ),
    )
    monkeypatch.setattr(customtaskmanager, "app", app)
    manager = customtaskmanager.CustomPeriodicTaskManager()
    definition = PollTaskGenerator(
        "agent-01:161", 60, app, None, ["B"], 120
    ).generate_task_definition()
    manager.manage_task(initial_registration=True, **definition)
    entry = RedBeatSchedulerEntry.from_key(f"redbeat:{definition['name']}", app=app)
    first_due = entry.last_run_at + entry.schedule.run_every

    manager.manage_task(
        name=entry.name, kwargs={**entry.kwargs, "profiles": ["A", "B"]}
    )
    selected = _load(entry)
    assert _score(selected) == first_due.timestamp()
    assert not selected.jitter_fingerprint
    app.now = lambda: first_due
    automatic.maybe_due(selected)
    mixed = _load(entry)
    mixed_due = first_due + timedelta(seconds=60)
    assert _score(mixed) == mixed_due.timestamp()
    assert not mixed.jitter_fingerprint

    manager.manage_task(name=entry.name, kwargs={**entry.kwargs, "profiles": ["A"]})
    selected = _load(entry)
    assert _score(selected) == mixed_due.timestamp()
    app.now = lambda: mixed_due
    automatic.maybe_due(selected)
    phased = _load(entry)
    next_due = phased.last_run_at + phased.schedule.run_every
    assert 3 <= (next_due - mixed_due).total_seconds() - 60 <= 7
    assert phased.jitter_fingerprint.startswith("sha256-v1:3-7:")

    manager.manage_task(name=entry.name, kwargs={**entry.kwargs, "profiles": ["B"]})
    unselected = _load(entry)
    assert unselected.jitter_fingerprint == phased.jitter_fingerprint
    assert _score(unselected) == next_due.timestamp()
    app.now = lambda: next_due
    automatic.maybe_due(unselected)
    stored = _load(entry)
    assert not stored.jitter_fingerprint
    assert stored.entry_id == entry.entry_id
    assert stored.total_run_count == 3
    assert _score(stored) == (mixed_due + timedelta(seconds=120)).timestamp()


@pytest.mark.parametrize("reload_inventory", [False, True])
def test_selective_policy_keeps_walk_and_retires_only_unmatched_polls(
    app, monkeypatch, automatic, reload_inventory
):
    accepted_due = NOW + timedelta(seconds=20)
    walk = _entry(
        app, kind="walk", interval=1800, due=accepted_due, managed=True, window=1
    )
    poll = _entry(app, due=accepted_due, managed=True)
    poll.kwargs["profiles"] = ["A"]
    poll.save(guarded=True)
    unselected = _entry(app, interval=90, due=accepted_due, managed=True)
    unselected.kwargs["profiles"] = ["C"]
    unselected.save(guarded=True)
    monkeypatch.setattr(customtaskmanager, "app", app)
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(
            True,
            walk_window_seconds=1,
            use_default_poll_window=False,
            poll_windows_by_profile={"A": 60},
        ),
    )
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    publish.assert_not_called()
    assert (
        _score(walk) == _score(poll) == _score(unselected) == accepted_due.timestamp()
    )

    walk_due = accepted_due
    if reload_inventory:
        customtaskmanager.CustomPeriodicTaskManager().manage_task(
            name=walk.name, inventory_update=True, run_immediately=True
        )
        walk_due = NOW + timedelta(seconds=1)
        assert _score(walk) == walk_due.timestamp()
    app.now = lambda: walk_due
    with patch.object(polling_jitter.hashlib, "sha256") as hashing:
        automatic.maybe_due(_load(walk))
        app.now = lambda: accepted_due
        automatic.maybe_due(_load(poll))
        automatic.maybe_due(_load(unselected))
    hashing.assert_not_called()
    assert _load(walk).jitter_fingerprint == walk.jitter_fingerprint
    assert _load(walk).entry_id == walk.entry_id
    assert _score(walk) == (walk_due + timedelta(seconds=1800)).timestamp()
    assert _load(poll).jitter_fingerprint == poll.jitter_fingerprint
    assert _score(poll) == (accepted_due + timedelta(seconds=60)).timestamp()
    assert not _load(unselected).jitter_fingerprint
    assert _load(unselected).entry_id == unselected.entry_id
    # The accepted run completes before the following run rejoins the UTC grid.
    assert _load(unselected).total_run_count == unselected.total_run_count + 1
    assert _score(unselected) == (NOW + timedelta(seconds=90)).timestamp()


@pytest.mark.parametrize("excluded", ["disabled", "discovery"])
def test_disabled_and_nonpolling_entries_keep_their_existing_state(
    app, monkeypatch, automatic, excluded
):
    entry = _entry(app, due=NOW + timedelta(seconds=60))
    definition = json.loads(app.redbeat_redis.hget(entry.key, "definition"))
    if excluded == "disabled":
        definition["enabled"] = "False"
    else:
        definition["task"] = "splunk_connect_for_snmp.discovery.tasks.discovery"
    app.redbeat_redis.hset(entry.key, "definition", json.dumps(definition))
    before = app.redbeat_redis.hgetall(entry.key)
    loaded = _load(entry)
    assert apply_entry_policy(loaded) is None
    assert app.redbeat_redis.hgetall(entry.key) == before
    assert _score(entry) == (NOW + timedelta(seconds=60)).timestamp()


def test_one_bad_saved_policy_does_not_block_other_due_entries(
    app, monkeypatch, automatic
):
    invalid = _entry(app, "agent-invalid", managed=True)
    valid = _entry(app, "agent-valid")
    app.redbeat_redis.hset(invalid.key, "jitter_fingerprint", json.dumps("invalid"))
    with patch.object(app, "send_task") as publish:
        automatic.tick()
    assert publish.call_count == 2
    assert _load(valid).jitter_fingerprint.startswith("sha256-v1:60:")
    assert _score(valid) > NOW.timestamp()
    assert _score(invalid) == (NOW + timedelta(seconds=60)).timestamp()
    assert _load(invalid).total_run_count == 8


@pytest.mark.parametrize("window,interval", [(1, 60), (10, 10), (60, 10)])
def test_positive_offset_bounds_and_profiles_remain_grouped(
    app, monkeypatch, automatic, window, interval
):
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(True, window))
    entry = _entry(app, interval=interval)
    options = entry.options
    automatic.maybe_due(entry)
    stored = _load(entry)
    offset = _score(stored) - (NOW + timedelta(seconds=interval)).timestamp()
    assert 1 <= offset <= min(window, interval - 1)
    if window == 1:
        assert offset == 1
    assert stored.kwargs["profiles"] == ["A", "B"]
    assert stored.options == options
    assert app.redbeat_redis.zcard(app.redbeat_conf.schedule_key) == 1


def test_restart_continues_mixed_policies_without_rephasing_completed_entries(
    app, monkeypatch, automatic
):
    applied = _entry(
        app, "agent-applied", due=NOW + timedelta(seconds=60), managed=True
    )
    waiting = _entry(app, "agent-waiting")
    before = app.redbeat_redis.hgetall(applied.key)
    restarted = RedBeatScheduler(app, lazy=True, max_interval=10)
    try:
        with patch.object(app, "send_task") as publish:
            restarted.tick()
        publish.assert_called_once()
        assert _load(waiting).jitter_fingerprint
        assert app.redbeat_redis.hgetall(applied.key) == before
    finally:
        restarted.close()

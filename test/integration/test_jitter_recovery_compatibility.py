from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from redbeat.schedulers import RedBeatSchedulerEntry
from test_managed_jitter_requests import saved
from test_polling_jitter_integration import NOW, create_entry

from splunk_connect_for_snmp import customtaskmanager
from splunk_connect_for_snmp.common import (
    inventory_processor,
    polling_jitter,
)
from splunk_connect_for_snmp.common.polling_jitter import (
    JitterSettings,
    calculate_offset,
)
from splunk_connect_for_snmp.common.task_generator import WalkTaskGenerator
from splunk_connect_for_snmp.inventory import tasks


@pytest.fixture
def manager(app, monkeypatch):
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(True, 60))
    monkeypatch.setattr(customtaskmanager, "app", app)
    monkeypatch.setattr(inventory_processor, "app", app)
    monkeypatch.setattr(tasks, "app", app)
    app.now = lambda: NOW
    return customtaskmanager.CustomPeriodicTaskManager()


def record(group=None):
    return SimpleNamespace(
        address="router-01",
        port=161,
        walk_interval=1800,
        profiles=["A"],
        smart_profiles=False,
        asdict=lambda: {"address": "router-01", "port": 161, "group": group},
    )


def inventory_mongo(retained, modified=None):
    mongo = MagicMock()
    collection = mongo.sc4snmp.inventory
    document = dict(record().asdict(), _id="device-record") if retained else {}

    def find_one(query, _projection):
        if document and query.items() <= document.items():
            return dict(document)
        return None

    def update_one(query, changes, upsert=False):
        matched = find_one(query, None) is not None
        inserted = not matched and upsert
        changed = any(
            document.get(name) != value
            for name, value in changes.get("$set", {}).items()
        ) or any(name in document for name in changes.get("$unset", {}))
        if inserted:
            document.update(_id="device-record")
            document.update(changes.get("$setOnInsert", {}))
        if matched or inserted:
            document.update(changes.get("$set", {}))
            for name in changes.get("$unset", {}):
                document.pop(name, None)
        return SimpleNamespace(
            matched_count=int(matched),
            modified_count=int(matched and changed) if modified is None else modified,
            upserted_id=document["_id"] if inserted else None,
        )

    collection.find_one.side_effect = find_one
    collection.update_one.side_effect = update_one
    return mongo


def register_inventory(manager, mongo, expiry=False, group=None):
    processor = inventory_processor.InventoryRecordManager(mongo, manager)
    processor.update(
        record(group),
        {"profiles": "A", "walk_interval": "1800", "group": group},
        {},
        expiry,
    )
    return processor


def assert_legacy(app, entry):
    assert not app.redbeat_redis.hexists(entry.key, "jitter_fingerprint")
    assert entry.first_run_kwargs == {}
    assert "_schedule_context" not in entry.kwargs


@pytest.mark.parametrize("reserve_before_resume", [False, True])
def test_second_inventory_loader_preserves_initial_walk(
    app, manager, reserve_before_resume
):
    mongo = inventory_mongo(False)
    collection = mongo.sc4snmp.inventory
    write = collection.update_one.side_effect
    key = "redbeat:sc4snmp;router-01:161;walk"
    offset, fingerprint = calculate_offset(
        "router-01", 161, 1800, "walk", JitterSettings(True, 60)
    )
    first_due = NOW + timedelta(seconds=offset)
    accepted = {}

    def load_between_mongo_and_redis(query, changes, upsert=False):
        status = write(query, changes, upsert)
        if status.upserted_id is not None:
            assert not app.redbeat_redis.exists(key)
            register_inventory(manager, mongo)
            entry = RedBeatSchedulerEntry.from_key(key, app=app)
            assert (
                entry.jitter_fingerprint == fingerprint
            ), "Second loader created an unphased WALK"
            assert entry.first_run_kwargs == {
                "_schedule_context": "initial_registration"
            }
            assert entry.last_run_at + entry.schedule.run_every == first_due
            assert not entry.is_due()[0]
            if reserve_before_resume:
                app.now = lambda: first_due
                next(entry)
            accepted.update(app.redbeat_redis.hgetall(key))
        return status

    collection.update_one.side_effect = load_between_mongo_and_redis
    register_inventory(manager, mongo)
    assert accepted
    assert app.redbeat_redis.hgetall(key) == accepted
    assert not app.redbeat_redis.sismember("run_immediately", key)
    stored = RedBeatSchedulerEntry.from_key(key, app=app)
    assert stored.total_run_count == int(reserve_before_resume)
    expected_due = first_due + timedelta(seconds=1800 * reserve_before_resume)
    assert stored.last_run_at + stored.schedule.run_every == expected_due
    assert (
        app.redbeat_redis.zscore(app.redbeat_conf.schedule_key, key)
        == expected_due.timestamp()
    )


@pytest.mark.parametrize("retry_mode", ["enabled", "disabled", "expiry_rebuild"])
def test_retry_finishes_pending_registration_then_recovery_stays_immediate(
    app, manager, monkeypatch, retry_mode
):
    mongo = inventory_mongo(False)
    with patch.object(manager, "manage_task", side_effect=ConnectionError):
        with pytest.raises(ConnectionError):
            register_inventory(manager, mongo)

    if retry_mode == "disabled":
        monkeypatch.setattr(
            polling_jitter, "JITTER_SETTINGS", JitterSettings(False, 60)
        )
    register_inventory(manager, mongo, expiry=retry_mode == "expiry_rebuild")
    first_walk = RedBeatSchedulerEntry.from_key(
        "redbeat:sc4snmp;router-01:161;walk", app=app
    )
    if retry_mode == "enabled":
        assert first_walk.jitter_fingerprint
        assert first_walk.first_run_kwargs == {
            "_schedule_context": "initial_registration"
        }
        assert not first_walk.is_due()[0]
    else:
        assert_legacy(app, first_walk)
        assert first_walk.is_due()[0]
    first_walk.delete()

    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(True, 60))
    register_inventory(manager, mongo)
    recovered = saved(first_walk)
    assert_legacy(app, recovered)
    assert recovered.is_due()[0]


@pytest.mark.parametrize("reserved", [False, True])
def test_changed_inventory_recovers_after_first_walk_marker_clear_fails(
    app, manager, reserved
):
    mongo = inventory_mongo(False)
    collection = mongo.sc4snmp.inventory
    write = collection.update_one.side_effect

    def fail_marker_clear(query, changes, upsert=False):
        if "$unset" in changes:
            collection.update_one.side_effect = write
            raise ConnectionError("simulated marker cleanup failure")
        return write(query, changes, upsert)

    collection.update_one.side_effect = fail_marker_clear
    with pytest.raises(ConnectionError):
        register_inventory(manager, mongo)

    key = "redbeat:sc4snmp;router-01:161;walk"
    entry = RedBeatSchedulerEntry.from_key(key, app=app)
    offset, _ = calculate_offset(
        "router-01", 161, 1800, "walk", JitterSettings(True, 60)
    )
    first_due = NOW + timedelta(seconds=offset)
    assert collection.find_one(
        {"address": "router-01", "port": 161, "_first_walk_pending": True}, None
    )
    if reserved:
        app.now = lambda: first_due
        next(entry)
        changed_at = first_due + timedelta(seconds=1)
    else:
        changed_at = NOW + timedelta(seconds=1)

    app.now = lambda: changed_at
    register_inventory(manager, mongo, group="GroupB")

    updated = RedBeatSchedulerEntry.from_key(key, app=app)
    expected_due = changed_at + timedelta(seconds=offset) if reserved else first_due
    assert updated.kwargs["group"] == "GroupB"
    assert updated.total_run_count == int(reserved)
    assert updated.first_run_kwargs == (
        {} if reserved else {"_schedule_context": "initial_registration"}
    )
    assert app.redbeat_redis.zscore(app.redbeat_conf.schedule_key, key) == (
        expected_due.timestamp()
    )
    assert (
        collection.find_one(
            {"address": "router-01", "port": 161, "_first_walk_pending": True}, None
        )
        is None
    )


@pytest.mark.parametrize("modified", [0, 1])
def test_retained_inventory_missing_walk_rebuilds_without_jitter(
    app, monkeypatch, manager, modified
):
    mongo = inventory_mongo(True, modified)
    register_inventory(manager, mongo)
    entry = RedBeatSchedulerEntry.from_key(
        "redbeat:sc4snmp;router-01:161;walk", app=app
    )
    assert_legacy(app, entry)
    assert entry.is_due()[0]
    assert entry.kwargs["profile"] == "WalkProfile"
    assert entry.options["link"]
    invocation = next(entry)
    assert "_schedule_context" not in invocation.kwargs
    assert saved(entry).last_run_at == NOW
    assert (
        app.redbeat_redis.zscore(app.redbeat_conf.schedule_key, entry.key)
        == (NOW + timedelta(seconds=1800)).timestamp()
    )


@pytest.mark.parametrize("managed", [False, True])
def test_retained_walk_with_new_inventory_is_not_first_registration(
    app, monkeypatch, manager, managed
):
    if managed:
        _, _, entry = create_entry(app, monkeypatch, "walk", 1800)
        fingerprint = entry.jitter_fingerprint
    else:
        definition = WalkTaskGenerator(
            "router-01:161", 1800, app, None, "Walk"
        ).generate_task_definition()
        manager.manage_task(**definition)
        entry = RedBeatSchedulerEntry.from_key("redbeat:" + definition["name"], app=app)
    app.now = lambda: NOW + timedelta(minutes=2)
    register_inventory(manager, inventory_mongo(False))
    updated = saved(entry)
    assert updated.first_run_kwargs == entry.first_run_kwargs
    assert "_schedule_context" not in updated.kwargs
    if managed:
        assert updated.jitter_fingerprint == fingerprint
        assert updated._strtobool(updated.run_immediately)
        assert updated.last_run_at == entry.last_run_at
        assert updated.is_due()[0]
    else:
        assert_legacy(app, updated)
        assert updated.is_due()[0]


def test_expiry_recreation_discards_old_jitter_and_keeps_new_task_options(
    app, monkeypatch, manager
):
    from splunk_connect_for_snmp.common import task_generator

    _, _, walk = create_entry(app, monkeypatch, "walk", 1800)
    _, _, poll = create_entry(app, monkeypatch, interval=600)
    new_expiry = walk.options["expires"] + 60
    assert manager.did_expiry_time_change(
        new_expiry, [customtaskmanager.WALK_TASK, customtaskmanager.POLL_TASK]
    )
    assert not app.redbeat_redis.exists(walk.key)
    assert not app.redbeat_redis.exists(poll.key)
    monkeypatch.setattr(task_generator, "CHAIN_OF_TASKS_EXPIRY_TIME", new_expiry)
    monkeypatch.setattr(
        WalkTaskGenerator,
        "WALK_CHAIN_OF_TASKS",
        {**WalkTaskGenerator.WALK_CHAIN_OF_TASKS, "expires": new_expiry},
    )
    register_inventory(manager, inventory_mongo(True), expiry=True)
    entry = saved(walk)
    assert_legacy(app, entry)
    assert entry.options["expires"] == new_expiry
    assert entry.kwargs["chain_of_tasks_expiry_time"] == new_expiry
    assert entry.is_due()[0]


def test_later_walk_recreates_missing_polls_without_offsets(app, monkeypatch, manager):
    profiles = {
        name: {"frequency": frequency, "varBinds": [["SNMPv2-MIB", "sysName", 0]]}
        for name, frequency in (("A", 60), ("B", 300), ("C", 301), ("D", 600))
    }
    ir = record()
    ir.profiles = list(profiles)
    mongo = MagicMock()
    mongo.__getitem__.return_value = mongo.sc4snmp
    mongo.sc4snmp.targets.find_one.return_value = {"state": {}}
    monkeypatch.setattr(tasks, "get_mongo_client", lambda: mongo)
    monkeypatch.setattr(tasks, "get_inventory", lambda *args: ir)
    monkeypatch.setattr(
        tasks.ProfilesManager, "return_collection", lambda self: profiles
    )
    tasks.inventory_setup_poller.run(
        {"address": "router-01:161", "chain_of_tasks_expiry_time": 120}
    )
    for interval in (60, 300, 301, 600):
        entry = RedBeatSchedulerEntry.from_key(
            f"redbeat:sc4snmp;router-01:161;{interval};poll", app=app
        )
        assert_legacy(app, entry)
        assert entry.is_due()[0] is (interval > 300)
        assert entry.options["expires"] == 120
    assert len(list(app.redbeat_redis.scan_iter("redbeat:sc4snmp;*"))) == 4


def test_genuine_device_readdition_keeps_offset_and_uses_new_first_due(
    app, monkeypatch, manager
):
    _, _, original = create_entry(app, monkeypatch, "walk", 1800)
    fingerprint = original.jitter_fingerprint
    offset, _ = calculate_offset(
        "router-01", 161, 1800, "walk", JitterSettings(True, 60)
    )
    processor = inventory_processor.InventoryRecordManager(
        inventory_mongo(False), manager
    )
    processor.delete("router-01:161")
    assert not app.redbeat_redis.exists(original.key)
    baseline = NOW + timedelta(minutes=5)
    app.now = lambda: baseline
    register_inventory(manager, inventory_mongo(False))
    recreated = saved(original)
    assert recreated.jitter_fingerprint == fingerprint
    assert recreated.first_run_kwargs == {"_schedule_context": "initial_registration"}
    assert (
        app.redbeat_redis.zscore(app.redbeat_conf.schedule_key, recreated.key)
        == (baseline + timedelta(seconds=offset)).timestamp()
    )

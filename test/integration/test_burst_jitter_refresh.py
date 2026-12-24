from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import pytest
from redbeat.schedulers import RedBeatSchedulerEntry
from test_jitter_profile_features import ADDRESS, configure_mongo, inventory_record
from test_managed_jitter_requests import reserve_initial, saved
from test_polling_jitter_integration import NOW, create_entry, read_message

from splunk_connect_for_snmp import customtaskmanager
from splunk_connect_for_snmp.common import polling_jitter
from splunk_connect_for_snmp.common.polling_jitter import (
    INITIAL_REGISTRATION,
    ORDINARY_WALK,
    SCHEDULE_CONTEXT,
    WALK_REFRESH_DUE,
    JitterSettings,
    schedule_phase,
)
from splunk_connect_for_snmp.common.task_generator import PollTaskGenerator
from splunk_connect_for_snmp.inventory import tasks
from splunk_connect_for_snmp.polling_scheduler import PollingScheduler


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("first", INITIAL_REGISTRATION),
        ("recurring", ORDINARY_WALK),
        ("inventory", ORDINARY_WALK),
        ("whole_second_inventory", None),
        ("repeat_inventory", ORDINARY_WALK),
        ("urgent_then_inventory", None),
        ("inventory_then_urgent", None),
        ("migration", None),
    ],
)
def test_walk_dispatch_only_marks_confirmed_ordinary_refreshes(
    app, monkeypatch, mode, expected
):
    manager, data, entry = create_entry(app, monkeypatch, "walk", 1800)
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(True, post_walk_refresh_seconds=60),
    )
    if mode != "first":
        entry = reserve_initial(app, entry)
        now = app.now() + timedelta(
            seconds=1, microseconds=0 if mode == "whole_second_inventory" else 250000
        )
        app.now = lambda: now
    if mode == "urgent_then_inventory":
        manager.manage_task(name=data["name"], run_immediately=True)
    if mode in (
        "inventory",
        "whole_second_inventory",
        "repeat_inventory",
        "urgent_then_inventory",
        "inventory_then_urgent",
    ):
        manager.manage_task(inventory_update=True, **data)
    if mode == "repeat_inventory":
        later = app.now() + timedelta(milliseconds=250)
        app.now = lambda: later
        manager.manage_task(inventory_update=True, **data)
    if mode == "inventory_then_urgent":
        manager.manage_task(name=data["name"], run_immediately=True)
        assert WALK_REFRESH_DUE not in saved(entry).kwargs
    if mode == "migration":
        manager.manage_task(inventory_update=True, **data)
        manager.rerun_all_walks()
        assert WALK_REFRESH_DUE not in saved(entry).kwargs

    entry = saved(entry)
    due = entry.last_run_at + entry.schedule.run_every
    app.now = lambda: due
    with (
        closing(PollingScheduler(app, lazy=True, max_interval=3600)) as scheduler,
        app.connection_for_read() as connection,
        connection.SimpleQueue(app.conf.task_default_queue) as queue,
    ):
        scheduler.apply_async(entry)
        message = read_message(queue)
        assert message is not None
        outgoing = message.payload[1]
    assert outgoing.get(SCHEDULE_CONTEXT) == expected
    assert WALK_REFRESH_DUE not in outgoing
    assert SCHEDULE_CONTEXT not in saved(entry).kwargs


def test_inventory_request_racing_an_urgent_deadline_is_not_marked_ordinary(
    app, monkeypatch
):
    manager, data, entry = create_entry(app, monkeypatch, "walk", 1800)
    entry = reserve_initial(app, entry)
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(True, post_walk_refresh_seconds=60),
    )
    now = app.now() + timedelta(microseconds=250000)
    app.now = lambda: now
    original_request = RedBeatSchedulerEntry.request_run

    def urgent_before_write(candidate, due, **kwargs):
        if WALK_REFRESH_DUE in candidate.kwargs:
            urgent_due = due.replace(microsecond=0)
            app.now = lambda: urgent_due
            original_request(saved(entry), urgent_due, run_immediately=True)
        return original_request(candidate, due, **kwargs)

    with patch.object(RedBeatSchedulerEntry, "request_run", urgent_before_write):
        manager.manage_task(inventory_update=True, **data)

    entry = saved(entry)
    assert entry.last_run_at + entry.schedule.run_every == app.now()
    with closing(PollingScheduler(app, lazy=True, max_interval=3600)) as scheduler:
        outgoing = scheduler.reserve(entry)
    assert SCHEDULE_CONTEXT not in outgoing.kwargs
    assert WALK_REFRESH_DUE not in outgoing.kwargs


@pytest.mark.parametrize(
    "state, interval",
    [
        ("spread", 301),
        ("spread", 600),
        ("late", 600),
        ("first", 600),
        ("soon", 600),
        ("overdue", 600),
        ("pending", 600),
        ("reserved_old_profile", 600),
        ("short", 300),
        ("legacy", 600),
        ("missing", 600),
        ("old_worker", 600),
        ("disabled", 600),
        ("invalid_clock", 600),
        ("future_clock", 600),
    ],
)
def test_long_poll_refresh_from_the_inventory_callback(
    app, monkeypatch, state, interval
):
    monkeypatch.setattr(customtaskmanager, "app", app)
    monkeypatch.setattr(polling_jitter, "JITTER_SETTINGS", JitterSettings(True))
    app.now = lambda: NOW
    manager = customtaskmanager.CustomPeriodicTaskManager()
    data = PollTaskGenerator(
        ADDRESS, interval, app, None, ["previous"], 120
    ).generate_task_definition()
    manager.manage_task(initial_registration=True, **data)
    entry = RedBeatSchedulerEntry.from_key("redbeat:" + data["name"], app=app)
    if state != "first":
        entry = reserve_initial(app, entry)
    monkeypatch.setattr(
        polling_jitter,
        "JITTER_SETTINGS",
        JitterSettings(state != "disabled", post_walk_refresh_seconds=120),
    )
    monkeypatch.setattr(tasks, "app", app)
    monkeypatch.setattr(tasks, "POLL_BASE_PROFILES", False)
    configure_mongo(
        monkeypatch,
        {
            "changed": {
                "frequency": interval,
                "varBinds": [["SNMPv2-MIB", "sysName", 0]],
            }
        },
        inventory_record("changed", smart=False),
    )
    _, offset, _ = schedule_phase(entry, JitterSettings(True, 120))
    initial_due = entry.last_run_at + entry.schedule.run_every
    completed_at = app.now() + timedelta(seconds=1)
    if state in ("soon", "overdue"):
        completed_at = initial_due - timedelta(microseconds=1)
    callback_time = completed_at
    if state == "overdue":
        callback_time = initial_due + timedelta(seconds=1)
    if state == "late":
        callback_time += timedelta(seconds=offset + 1)
    app.now = lambda: callback_time
    if state == "pending":
        entry.request_run(completed_at, run_immediately=True)
    if state == "reserved_old_profile":
        reserved = next(saved(entry))
        assert reserved.kwargs["profiles"] == ["previous"]
        entry = saved(entry)
    if state in ("legacy", "missing"):
        entry.delete()
    if state == "legacy":
        manager.manage_task(**data)
    if state != "missing":
        before = saved(entry)
        before_due = before.last_run_at + before.schedule.run_every

    caught_at = completed_at.timestamp()
    if state == "invalid_clock":
        caught_at = float("inf")
    if state == "future_clock":
        caught_at = (completed_at + timedelta(minutes=1)).timestamp()
    work = {
        "address": ADDRESS,
        "chain_of_tasks_expiry_time": 120,
        "time": caught_at,
    }
    if state != "old_worker":
        work[SCHEDULE_CONTEXT] = ORDINARY_WALK
    tasks.inventory_setup_poller.run(work)

    after = saved(entry)
    after_due = after.last_run_at + after.schedule.run_every
    assert after.kwargs["profiles"] == ["changed"]
    if state in ("spread", "late", "reserved_old_profile"):
        assert after_due == completed_at + timedelta(seconds=offset)
        assert after.jitter_fingerprint == before.jitter_fingerprint
        assert after.entry_id == before.entry_id
        assert after.total_run_count == before.total_run_count
        tasks.inventory_setup_poller.run(work)
        assert saved(entry).last_run_at == after.last_run_at
    elif state in ("first", "soon", "overdue", "pending", "short"):
        assert after_due == before_due
        assert after.run_immediately == before.run_immediately
    else:
        assert after.is_due()[0]
        if state in ("legacy", "missing"):
            assert after.jitter_fingerprint is None

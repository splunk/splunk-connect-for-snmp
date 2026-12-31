import math

import pytest

from integration_tests.tests.jitter.checks import assert_entry_policy, expected_policy
from integration_tests.tests.jitter.delivery import (
    assert_indexed_for_all,
    delivery_profiles,
    wait_successful_polls,
)
from integration_tests.utils.polling import short_profiles, wait_for


def first_observations(live, expected):
    wait_for(
        lambda: any(
            len(snapshot["entries"]) == expected for snapshot in live.observations
        ),
        "complete initial schedule observations",
        live.timeout,
    )
    first = {}
    for snapshot in live.observations:
        for key, entry in snapshot["entries"].items():
            first.setdefault(key, (snapshot["finished_at"], entry))
    assert len(first) == expected, "Not every initial deadline was captured"
    assert all(
        entry["count"] == 0 for _, entry in first.values()
    ), "A first reservation was observed without its initial deadline"
    return first


def assert_first_deadline(entry, device, window, started, observed_at):
    assert_entry_policy(entry, device, window)
    offset = expected_policy(
        device["address"], device["port"], entry["interval"], entry["kind"], window
    )["offset"]
    baseline = entry["due"] - offset
    if entry["kind"] == "poll" and entry["interval"] <= 300:
        baseline -= entry["interval"]
    assert started <= baseline <= observed_at


@pytest.mark.part9
@pytest.mark.parametrize("enabled", [False, True])
def test_registration_grouping_and_first_deadlines(jitter_live, enabled):
    live = jitter_live

    profiles = short_profiles()
    profiles["jitter_same_frequency"] = {
        "frequency": 10,
        "varBinds": [["SNMPv2-MIB", "sysDescr", 0]],
    }
    rows = live.inventory("jitter_short;jitter_same_frequency")

    started, _ = live.configure(profiles, rows, enabled=enabled, window=20)
    live.wait_entries(len(live.devices) * 2)

    if not enabled:
        entries = list(live.snapshot()["entries"].values())
        assert all(entry["fingerprint"] is None for entry in entries)
        assert all(not entry["first_run_kwargs"] for entry in entries)
        polls = [entry for entry in entries if entry["kind"] == "poll"]
        assert len(polls) == len(live.devices)
        assert all(
            set(entry["profiles"]) == {"jitter_short", "jitter_same_frequency"}
            for entry in polls
        )
        return
    captured = first_observations(live, len(live.devices) * 2)
    by_label = {device["label"]: device for device in live.devices}

    for observed_at, entry in captured.values():
        assert_first_deadline(entry, by_label[entry["label"]], 20, started, observed_at)
        if entry["kind"] == "walk":
            assert entry["first_run_kwargs"] == {
                "_schedule_context": "initial_registration"
            }
        if entry["kind"] == "poll":
            assert set(entry["profiles"]) == {"jitter_short", "jitter_same_frequency"}


@pytest.mark.part9
def test_registration_uses_walk_and_per_interval_poll_windows(
    jitter_live, setup_splunk
):
    live = jitter_live
    profiles = {
        **short_profiles(),
        "jitter_grouped": {
            "frequency": 10,
            "varBinds": [["SNMPv2-MIB", "sysDescr", 0]],
        },
        "jitter_ranged": {
            "frequency": 20,
            "varBinds": [["SNMPv2-MIB", "sysUpTime", 0]],
        },
        "jitter_fallback": {
            "frequency": 30,
            "varBinds": [["SNMPv2-MIB", "sysUpTime", 0]],
        },
    }
    started, _ = live.configure(
        profiles,
        live.inventory(";".join(profiles)),
        enabled=True,
        window=3,
        walk_window=11,
        poll_windows_by_interval=[
            {"interval": 10, "window": 6},
            {"interval": 20, "window": [17, 20]},
        ],
    )
    captured = first_observations(live, len(live.devices) * 4)
    devices = {device["label"]: device for device in live.devices}
    poll_windows = {10: 6, 20: (17, 20), 30: 3}
    for observed_at, entry in captured.values():
        window = 11 if entry["kind"] == "walk" else poll_windows[entry["interval"]]
        assert_first_deadline(
            entry, devices[entry["label"]], window, started, observed_at
        )
        if entry["kind"] == "poll" and entry["interval"] == 10:
            assert set(entry["profiles"]) == {"jitter_short", "jitter_grouped"}

    wait_successful_polls(live, frequencies=tuple(poll_windows))
    assert_indexed_for_all(live, setup_splunk, started, kinds=("metrics",))


@pytest.mark.part9
def test_selective_polls_keep_default_first_walk_jitter(jitter_live, setup_splunk):
    live = jitter_live
    frequency = 25
    poll_groups = {
        "IP1": [(("a", "b", "c", "d"), 6), (("e",), (8, 12))],
        "IP2": [(("e",), (8, 12))],
        "IP3": [(("a",), 6)],
        "IP4": [(("ordinary",), None)],
        "IP5": [(("e",), (8, 12)), (("fixed",), (3, 3))],
    }
    profiles = {
        name: {
            "frequency": 30 if name == "ordinary" else frequency,
            "varBinds": [["SNMPv2-MIB", "sysUpTime", 0]],
        }
        for name in ("a", "b", "c", "d", "e", "ordinary", "fixed")
    }
    expected = {
        (label, frozenset(names)): window
        for label, groups in poll_groups.items()
        for names, window in groups
    }
    rows = live.inventory()
    devices = {device["label"]: device for device in live.devices}
    for device, row in zip(live.devices, rows, strict=True):
        row["profiles"] = ";".join(
            name for names, _ in poll_groups[device["label"]] for name in names
        )

    settings = {
        "enabled": True,
        "window": None,
        "use_default_poll_window": False,
        "poll_windows_by_interval": [{"interval": frequency, "window": 6}],
        "poll_windows_by_profile": {"e": [8, 12], "fixed": [3, 3]},
    }
    # Register in two batches so the test runs with the default poller memory.
    started, _ = live.configure(profiles, rows[:3], **settings)
    live.wait_entries(sum(1 + len(poll_groups[d["label"]]) for d in live.devices[:3]))
    live.configure(profiles, rows, **settings)
    seen = set()
    count = len(devices) + len(expected)
    for observed_at, entry in first_observations(live, count).values():
        label = entry["label"]
        device = devices[label]
        if entry["kind"] == "walk":
            assert_first_deadline(entry, device, 60, started, observed_at)
            assert entry["first_run_kwargs"] == {
                "_schedule_context": "initial_registration"
            }
            continue
        names = frozenset(entry["profiles"])
        identity = label, names
        window = expected[identity]
        assert entry["interval"] == (30 if names == {"ordinary"} else frequency)
        seen.add(identity)
        if window is None:
            assert entry["fingerprint"] is None
        else:
            assert_first_deadline(entry, device, window, started, observed_at)
    assert seen == expected.keys()

    wait_for(
        lambda: {
            (event["label"], frozenset(event["profiles"]))
            for event in live.events
            if event["kind"] == "poll" and event["state"] == "task-succeeded"
        }
        >= expected.keys(),
        "successful POLL delivery for each profile group",
        live.timeout,
    )
    assert_indexed_for_all(live, setup_splunk, started, kinds=("metrics",))


@pytest.mark.part9
def test_ordinary_recurrence_does_not_add_the_offset_again(jitter_live, setup_splunk):
    live = jitter_live

    started, _ = live.configure(
        short_profiles(), live.inventory(), enabled=True, window=8
    )
    live.wait_entries(len(live.devices) * 2)
    live.wait_count("IP1/poll/10", 3)
    observations = [
        (
            snapshot["finished_at"],
            snapshot["entries"]["IP1/poll/10"],
        )
        for snapshot in live.observations
        if "IP1/poll/10" in snapshot["entries"]
    ]
    checked = 0

    for (_, before), (new_time, after) in zip(observations, observations[1:]):
        if after["count"] == before["count"] + 1:
            assert after["fingerprint"] == before["fingerprint"]
            assert after["entry_id"] == before["entry_id"]
            reserved_at = after["last_run_at"]
            # Beat can choose its run time before the previous Redis read,
            # then save that reservation while the observer is reading.
            assert before["last_run_at"] <= reserved_at <= new_time
            assert reserved_at >= before["due"]
            assert math.isclose(after["due"] - reserved_at, 10, abs_tol=0.000001)
            checked += 1

    assert checked >= 2, "Insufficient consecutive reservation evidence"
    wait_successful_polls(live, frequencies=(10,))
    assert_indexed_for_all(live, setup_splunk, started, kinds=("metrics",))


@pytest.mark.part11
@pytest.mark.long_interval
def test_initial_300_and_301_second_boundary(jitter_live, setup_splunk):
    live = jitter_live

    profiles = {
        f"jitter_{frequency}": {
            "frequency": frequency,
            "varBinds": [["SNMPv2-MIB", "sysUpTime", 0]],
        }
        for frequency in (300, 301)
    }

    started, _ = live.configure(
        profiles, live.inventory("jitter_300;jitter_301"), enabled=True, window=20
    )
    live.wait_entries(len(live.devices) * 3)
    captured = first_observations(live, len(live.devices) * 3)
    devices = {device["label"]: device for device in live.devices}

    for observed, entry in captured.values():
        assert_first_deadline(entry, devices[entry["label"]], 20, started, observed)
    live.wait_count("IP1/poll/300", 1)
    live.wait_count("IP1/poll/301", 1)
    wait_successful_polls(live, frequencies=(300, 301))
    assert_indexed_for_all(live, setup_splunk, started, kinds=("metrics",))


@pytest.mark.part9
def test_events_and_metrics_are_indexed_for_every_simulator(jitter_live, setup_splunk):
    live = jitter_live

    started, _ = live.configure(
        delivery_profiles(),
        live.inventory("jitter_short;jitter_events"),
        enabled=True,
        window=8,
    )
    live.wait_entries(len(live.devices) * 3)
    wait_successful_polls(live)
    assert_indexed_for_all(live, setup_splunk, started)

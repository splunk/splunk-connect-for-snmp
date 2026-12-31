import json
import runpy
from datetime import datetime, timedelta, timezone
from traceback import format_exception
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from splunk_connect_for_snmp.common import polling_jitter
from splunk_connect_for_snmp.common.common import positive_integer
from splunk_connect_for_snmp.common.polling_jitter import (
    JitterSettings,
    PollingJitterError,
    applied_window,
    calculate_offset,
    canonical_identity,
    effective_offset_range,
    first_due,
    schedule_phase,
    schedule_window,
)

UTC = timezone.utc
NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


def read_settings(environment):
    with patch(
        "os.getenv", side_effect=lambda key, default=None: environment.get(key, default)
    ):
        return runpy.run_path(polling_jitter.__file__)["JITTER_SETTINGS"]


def test_settings_are_read_once(monkeypatch):
    original = polling_jitter.JITTER_SETTINGS
    monkeypatch.setenv(
        "POLLING_JITTER_ENABLED", "true" if not original.enabled else "false"
    )
    monkeypatch.setenv("POLLING_JITTER_DEFAULT_WINDOW_SECONDS", "10")
    assert polling_jitter.JITTER_SETTINGS is original


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True),
        ("TRUE", True),
        ("TrUe", True),
        ("false", False),
        ("FALSE", False),
        ("1", True),
        ("yes", True),
        ("Y", True),
        ("t", True),
        ("0", False),
        ("no", False),
        ("N", False),
        ("f", False),
    ],
)
def test_boolean_environment(value, expected):
    settings = read_settings({"POLLING_JITTER_ENABLED": value})
    assert settings.enabled is expected
    assert settings.window_seconds == 60


def test_absent_settings():
    settings = read_settings({})
    assert (settings.enabled, settings.window_seconds) == (False, 60)


@pytest.mark.parametrize("value", ["", " true ", "invalid"])
def test_unrecognized_enablement_defaults_to_false(value):
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": value,
            "POLLING_JITTER_DEFAULT_WINDOW_SECONDS": "abc",
        }
    )
    assert (settings.enabled, settings.window_seconds) == (False, 60)


@pytest.mark.parametrize("enabled", ["false", "true"])
@pytest.mark.parametrize("value", ["1", "10", "60", "86400"])
def test_valid_window(enabled, value):
    assert read_settings(
        {
            "POLLING_JITTER_ENABLED": enabled,
            "POLLING_JITTER_DEFAULT_WINDOW_SECONDS": value,
        }
    ).window_seconds == (int(value) if enabled == "true" else 60)


def test_disabled_window_is_not_read():
    def environment(key, default=None):
        if key.startswith("POLLING_JITTER_") and key != "POLLING_JITTER_ENABLED":
            raise AssertionError("Disabled jitter must not read unused settings")
        return default

    with patch("os.getenv", side_effect=environment):
        settings = runpy.run_path(polling_jitter.__file__)["JITTER_SETTINGS"]
    assert (settings.enabled, settings.window_seconds) == (False, 60)


@pytest.mark.parametrize("enabled", ["false", "true"])
@pytest.mark.parametrize(
    "value",
    [
        "",
        "0",
        "-1",
        "1.0",
        "1e2",
        "true",
        "false",
        "abc",
        "86401",
        " 60 ",
        "+60",
        "\u0666\u0660",
        "\uff16\uff10",
    ],
)
def test_window_validation_depends_on_enablement(enabled, value):
    environment = {
        "POLLING_JITTER_ENABLED": enabled,
        "POLLING_JITTER_DEFAULT_WINDOW_SECONDS": value,
    }
    if enabled == "false":
        settings = read_settings(environment)
        assert (settings.enabled, settings.window_seconds) == (False, 60)
        return
    with pytest.raises(
        ValueError, match="POLLING_JITTER_DEFAULT_WINDOW_SECONDS"
    ) as error:
        read_settings(environment)
    assert type(error.value) is ValueError


def test_optional_window_configuration():
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_WALK_WINDOW_SECONDS": "86400",
            "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL": (
                '[{"interval": 2.0, "window": [1.0, 2.0]}, '
                '{"interval": 10, "window": 86400.0}, '
                '{"interval": 200, "window": [40.0, 90.0]}, '
                '{"interval": 300, "window": [1, 300]}, '
                '{"interval": 600, "window": 1, "unexpected": 1}]'
            ),
            "POLLING_JITTER_POLL_WINDOWS_BY_PROFILE": '{"interfaces": [40.0, 90.0], "cpu": 20.0}',
        }
    )
    assert settings.window_seconds == 60
    assert settings.walk_window_seconds == 86400
    # Comparing JSON also checks that whole floats were stored as integers.
    assert json.dumps(settings.poll_windows_by_interval) == json.dumps(
        {2: 2, 10: 86400, 200: (40, 90), 300: 300, 600: 1}
    )
    assert json.dumps(settings.poll_windows_by_profile) == json.dumps(
        {"interfaces": (40, 90), "cpu": 20}
    )
    with patch(
        "os.getenv", side_effect=AssertionError("Settings are loaded at startup")
    ):
        assert settings.window_for("walk", 200) == 86400
        assert settings.window_for("poll", 200) == (40, 90)
        assert settings.window_for("poll", 90) == 60


def test_selective_polls_keep_the_global_walk_window():
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_USE_DEFAULT_POLL_WINDOW": "false",
            "POLLING_JITTER_DEFAULT_WINDOW_SECONDS": "48",
            "POLLING_JITTER_POLL_WINDOWS_BY_PROFILE": (
                '{"interfaces": 200, "health check": [40, 90], "base": [1, 20]}'
            ),
        }
    )
    assert not settings.use_default_poll_window
    assert settings.poll_windows_by_profile == {
        "interfaces": 200,
        "health check": (40, 90),
        "base": 20,
    }
    assert settings.window_for("walk", 1800) == 48
    assert settings.window_for("poll", 200, ("interfaces",)) == 200
    assert settings.window_for("poll", 200, ("unlisted",)) == 0


@pytest.mark.parametrize("walk_window,expected", [(None, 60), ("75", 75)])
def test_selective_polls_without_rules_only_phase_walks(walk_window, expected):
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_USE_DEFAULT_POLL_WINDOW": "false",
            "POLLING_JITTER_WALK_WINDOW_SECONDS": walk_window,
        }
    )
    assert (
        schedule_window(SimpleNamespace(task="snmp.tasks.walk"), settings) == expected
    )
    poll_entry = SimpleNamespace(
        task="snmp.tasks.poll",
        kwargs={"address": "router-01:161"},
        schedule=SimpleNamespace(run_every=timedelta(seconds=200)),
    )
    assert schedule_window(poll_entry, settings) == 0
    with pytest.raises(PollingJitterError, match="No polling jitter window"):
        schedule_phase(poll_entry, settings)
    with pytest.raises(PollingJitterError, match="No polling jitter window"):
        calculate_offset("router-01", 161, 200, "poll", settings)


def test_selective_polls_still_require_a_valid_global_window():
    with pytest.raises(ValueError, match="POLLING_JITTER_DEFAULT_WINDOW_SECONDS"):
        read_settings(
            {
                "POLLING_JITTER_ENABLED": "true",
                "POLLING_JITTER_USE_DEFAULT_POLL_WINDOW": "false",
                "POLLING_JITTER_DEFAULT_WINDOW_SECONDS": "invalid",
            }
        )


@pytest.mark.parametrize("value", [None, "", "{}"])
def test_absent_profile_overrides_preserve_default_window(value):
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_POLL_WINDOWS_BY_PROFILE": value,
        }
    )
    assert settings.use_default_poll_window
    assert settings.poll_windows_by_profile is None
    assert settings.window_for("poll", 200, ("interfaces",)) == 60


@pytest.mark.parametrize(
    "value",
    [
        "invalid-value",
        "null",
        "200",
        "[]",
        '{"": 20}',
        '{" interfaces": 20}',
        '{"interfaces ": 20}',
        '{"interfaces": 20, "interfaces": 200}',
        '{"interfaces": true}',
        '{"interfaces": "200"}',
        '{"interfaces": 200.5}',
        '{"interfaces": 0}',
        '{"interfaces": 86401}',
        '{"interfaces": {}}',
        '{"interfaces": [10]}',
        '{"interfaces": [10, 20, 30]}',
        '{"interfaces": [false, 20]}',
        '{"interfaces": [10, 20.5]}',
        '{"interfaces": [0, 20]}',
        '{"interfaces": [20, 10]}',
        '{"interfaces": [10, 86401]}',
    ],
)
def test_invalid_profile_window_overrides(value):
    variable = "POLLING_JITTER_POLL_WINDOWS_BY_PROFILE"
    with pytest.raises(ValueError, match=variable) as error:
        read_settings({"POLLING_JITTER_ENABLED": "true", variable: value})
    assert value not in str(error.value)


@pytest.mark.parametrize(
    "use_default_poll_window,kind,interval,profiles,expected",
    [
        (True, "walk", 200, ("interfaces",), 120),
        (False, "walk", 200, ("interfaces",), 120),
        (True, "poll", 200, ("interfaces",), (40, 90)),
        (False, "poll", 200, ("interfaces",), (40, 90)),
        (False, "poll", 200, ("other",), 50),
        (True, "poll", 90, ("other",), 60),
        (False, "poll", 90, ("other",), 0),
        (True, "poll", 30, ("interfaces",), 60),
        (False, "poll", 30, ("interfaces",), 0),
    ],
)
def test_profile_override_precedence(
    use_default_poll_window, kind, interval, profiles, expected
):
    settings = JitterSettings(
        enabled=True,
        walk_window_seconds=120,
        poll_windows_by_interval={200: 50},
        poll_windows_by_profile={"interfaces": (40, 90)},
        use_default_poll_window=use_default_poll_window,
    )
    assert settings.window_for(kind, interval, profiles) == expected
    entry = SimpleNamespace(
        kwargs={"profiles": profiles},
        task=f"snmp.tasks.{kind}",
        schedule=SimpleNamespace(run_every=timedelta(seconds=interval)),
    )
    assert schedule_window(entry, settings) == expected


@pytest.mark.parametrize("profiles", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("window_b,expected", [(40, 50), (86400, 200), ((1, 200), 200)])
def test_grouped_profiles_choose_one_window(profiles, window_b, expected):
    settings = JitterSettings(
        enabled=True,
        poll_windows_by_interval={200: 50},
        poll_windows_by_profile={"a": 200, "b": window_b},
        use_default_poll_window=False,
    )
    assert settings.window_for("poll", 200, profiles) == expected


@pytest.mark.parametrize(
    "interval_window,use_default,profile_window,expected",
    [
        (30, True, (31, 90), 30),
        (None, True, (31, 90), 60),
        (None, False, (31, 90), 0),
        (200, True, 120, 120),
    ],
)
def test_retained_poll_group_considers_profiles_using_fallback(
    interval_window, use_default, profile_window, expected
):
    settings = JitterSettings(
        enabled=True,
        poll_windows_by_interval={120: interval_window} if interval_window else None,
        poll_windows_by_profile={"e": profile_window},
        use_default_poll_window=use_default,
    )
    entry = SimpleNamespace(
        kwargs={"profiles": ["a", "b", "c", "d", "e"]},
        task="snmp.tasks.poll",
        schedule=SimpleNamespace(run_every=timedelta(seconds=120)),
    )
    assert schedule_window(entry, settings) == expected


def test_poll_profile_groups_keep_the_interval_window_for_other_profiles():
    settings = JitterSettings(
        enabled=True,
        use_default_poll_window=False,
        poll_windows_by_interval={120: 30},
        poll_windows_by_profile={"e": (31, 90)},
    )
    groups = settings.poll_profile_groups(120, iter(["e", "d", "b", "a", "c", "e"]))
    assert groups == [["a", "b", "c", "d"], ["e"]]
    assert [settings.window_for("poll", 120, group) for group in groups] == [
        30,
        (31, 90),
    ]


@pytest.mark.parametrize(
    "enabled,overrides,expected",
    [
        (False, {"a": (31, 90)}, [["a", "b", "c"]]),
        (True, None, [["a", "b", "c"]]),
        (True, {"unassigned": (31, 90)}, [["a", "b", "c"]]),
        (True, {"a": 120, "b": 200}, [["a", "b", "c"]]),
        (True, {"a": (40, 120), "b": (40, 200)}, [["a", "b"], ["c"]]),
        (True, {"a": (40, 120), "b": (41, 120)}, [["a"], ["b"], ["c"]]),
    ],
)
def test_poll_profile_groups_compare_effective_capped_bounds(
    enabled, overrides, expected
):
    settings = JitterSettings(
        enabled=enabled,
        poll_windows_by_interval={120: 200},
        poll_windows_by_profile=overrides,
    )
    assert settings.poll_profile_groups(120, ["b", "c", "a", "b"]) == expected
    assert settings.poll_profile_groups(120, ["a", "c", "b"]) == expected
    assert settings.poll_profile_groups(120, []) == []
    assert settings.poll_profile_groups(120, ["a", "a"]) == [["a"]]


def test_poll_profile_groups_keep_invalid_overrides_with_the_ordinary_profiles():
    settings = JitterSettings(
        enabled=True,
        use_default_poll_window=False,
        poll_windows_by_profile={"a": (31, 90), "b": (120, 150)},
    )
    groups = settings.poll_profile_groups(120, ["a", "b", "c"])
    assert groups == [["a"], ["b", "c"]]
    assert settings.window_for("poll", 120, groups[1]) == 0
    assert settings.window_for("poll", 120, ["a", "b"]) == 0


@pytest.mark.parametrize("window_seconds", [60, 30])
def test_poll_profile_groups_keep_the_same_primary_when_the_fallback_changes(
    window_seconds,
):
    settings = JitterSettings(
        enabled=True,
        window_seconds=window_seconds,
        poll_windows_by_profile={"a": (31, 90), "e": 30},
    )
    assert settings.poll_profile_groups(120, ["e", "a"]) == [["a"], ["e"]]


def test_poll_profile_groups_resolve_generated_profile_overrides_for_the_target():
    target = "router-01.example:161"
    inherited = "a__router-01|example:161"
    exact = "b__router-01|example:161"
    unmatched = "a__router-02|example:161"
    settings = JitterSettings(
        enabled=True,
        poll_windows_by_interval={120: 30},
        poll_windows_by_profile={
            "a": (31, 90),
            "b": 30,
            exact: (91, 110),
        },
    )
    groups = settings.poll_profile_groups(120, [unmatched, inherited, exact], target)
    assert groups == [[inherited], [unmatched], [exact]]
    assert [settings.window_for("poll", 120, group, target) for group in groups] == [
        (31, 90),
        30,
        (91, 110),
    ]


@pytest.mark.parametrize("window,expected", [(200, (1, 199)), ((40, 200), (40, 199))])
def test_profile_phase_caps_offsets_for_the_existing_cadence(window, expected):
    entry = SimpleNamespace(
        kwargs={"address": "router-01:161", "profiles": ["interfaces"]},
        task="snmp.tasks.poll",
        schedule=SimpleNamespace(run_every=timedelta(seconds=200)),
    )
    settings = JitterSettings(
        enabled=True, poll_windows_by_profile={"interfaces": window}
    )
    phase = schedule_phase(entry, settings)
    assert phase.window == window
    assert phase.offset_range == expected
    assert expected[0] <= phase.offset <= expected[1]


def test_disabled_schedule_phase_skips_window_selection():
    entry = SimpleNamespace(
        kwargs={"address": "router-01:161"},
        task="snmp.tasks.poll",
        schedule=SimpleNamespace(run_every=timedelta(seconds=200)),
    )
    with patch.object(polling_jitter, "schedule_window") as select_window:
        with pytest.raises(PollingJitterError, match="No polling jitter window"):
            schedule_phase(entry, JitterSettings())
    select_window.assert_not_called()


def test_profile_override_is_shared_by_generated_conditional_profiles():
    target = "router-01.example:161"
    settings = JitterSettings(
        enabled=True,
        use_default_poll_window=False,
        poll_windows_by_profile={"interface__stats": (40, 90), "exact": 70},
    )
    assert settings.window_for(
        "poll", 200, ("interface__stats__router-01|example:161",), target
    ) == (40, 90)
    assert (
        settings.window_for(
            "poll", 200, ("interface__stats__another-router|example:161",), target
        )
        == 0
    )
    assert settings.window_for("poll", 200, ("exact",), target) == 70


@pytest.mark.parametrize("poll_windows", [None, "", "[]"])
def test_empty_optional_windows_default_to_existing_policy(poll_windows):
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_WALK_WINDOW_SECONDS": "",
            "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL": poll_windows,
        }
    )
    assert settings.window_seconds == 60
    assert settings.walk_window_seconds is None
    assert settings.poll_windows_by_interval is None
    assert settings.window_for("poll", 200) == 60


def test_disabled_jitter_ignores_invalid_interval_windows():
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "false",
            "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL": '[{"interval": "600"}]',
        }
    )
    assert not settings.enabled
    assert settings.poll_windows_by_interval is None


@pytest.mark.parametrize("value", ["invalid-value", "0", "-1", "2.0", "true", "86401"])
def test_invalid_optional_walk_window(value):
    variable = "POLLING_JITTER_WALK_WINDOW_SECONDS"
    with pytest.raises(ValueError, match=variable) as error:
        read_settings({"POLLING_JITTER_ENABLED": "true", variable: value})
    assert "invalid-value" not in str(error.value)


@pytest.mark.parametrize(
    "value",
    [
        "invalid-value",
        "null",
        '{"600": 300}',
        "[600]",
        '[{"window": 300}]',
        '[{"interval": 600}]',
        '[{"interval": 600, "window": 120}, {"interval": 600, "window": 300}]',
        '[{"interval": 600.0, "window": 120}, {"interval": 600, "window": 300}]',
        '[{"interval": "600", "window": 300}]',
        '[{"interval": true, "window": 300}]',
        '[{"interval": 1, "window": 300}]',
        '[{"interval": 0, "window": 300}]',
        '[{"interval": -600, "window": 300}]',
        '[{"interval": 600.5, "window": 300}]',
        '[{"interval": 600, "window": true}]',
        '[{"interval": 600, "window": "300"}]',
        '[{"interval": 600, "window": 300.5}]',
        '[{"interval": 600, "window": 0}]',
        '[{"interval": 600, "window": 86401}]',
        '[{"interval": 600, "window": {}}]',
        '[{"interval": 200, "window": []}]',
        '[{"interval": 200, "window": [40]}]',
        '[{"interval": 200, "window": [40, 90, 100]}]',
        '[{"interval": 200, "window": [true, 90]}]',
        '[{"interval": 200, "window": [40, "90"]}]',
        '[{"interval": 200, "window": [40, 90.5]}]',
        '[{"interval": 200, "window": [0, 90]}]',
        '[{"interval": 200, "window": [90, 40]}]',
        '[{"interval": 200, "window": [200, 200]}]',
        '[{"interval": 200, "window": [40, 201]}]',
        '[{"interval": 86402, "window": [40, 86401]}]',
    ],
)
def test_invalid_poll_window_overrides(value):
    variable = "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL"
    with pytest.raises(ValueError, match=variable) as error:
        read_settings({"POLLING_JITTER_ENABLED": "true", variable: value})
    assert value not in str(error.value)


def test_invalid_poll_window_interval_is_not_exposed_in_traceback():
    variable = "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL"
    interval = "invalid-cadence-marker"
    with pytest.raises(ValueError, match=variable) as error:
        read_settings(
            {
                "POLLING_JITTER_ENABLED": "true",
                variable: json.dumps([{"interval": interval, "window": 300}]),
            }
        )
    assert interval not in "".join(format_exception(error.value))


@pytest.mark.parametrize(
    "kind,interval,expected_window",
    [
        ("walk", 200, 120),
        ("walk", 600, 120),
        ("poll", 600, 300),
        ("poll", 10, 120),
        ("poll", 90, 60),
    ],
)
def test_schedule_offsets_select_only_their_own_window(kind, interval, expected_window):
    settings = JitterSettings(
        True,
        60,
        walk_window_seconds=120,
        poll_windows_by_interval={200: (40, 90), 600: 300, 10: 120},
    )
    actual = calculate_offset("router-01", 161, interval, kind, settings)
    expected = calculate_offset(
        "router-01", 161, interval, kind, JitterSettings(True, expected_window)
    )
    assert actual == expected
    offset, fingerprint = actual
    assert 1 <= offset <= min(interval - 1, expected_window)
    assert applied_window(fingerprint) == expected_window


@pytest.mark.parametrize(
    "bounds,number,expected",
    [
        ((40, 90), 0, 40),
        ((40, 90), 50, 90),
        ((40, 90), 51, 40),
        ((40, 200), 159, 199),
        ((199, 200), 7, 199),
        ((45, 45), 7, 45),
    ],
)
def test_poll_offset_uses_inclusive_bounds_and_restores_saved_range(
    bounds, number, expected
):
    settings = JitterSettings(True, poll_windows_by_interval={200: bounds})
    digest = number.to_bytes(32, "big")
    with patch("splunk_connect_for_snmp.common.polling_jitter.hashlib.sha256") as sha:
        sha.return_value.digest.return_value = digest
        offset, fingerprint = calculate_offset("router-01", 161, 200, "poll", settings)
        restored = calculate_offset(
            "router-01",
            161,
            200,
            "poll",
            JitterSettings(True, applied_window(fingerprint)),
        )

    assert offset == expected
    assert fingerprint == f"sha256-v1:{bounds[0]}-{bounds[1]}:{digest.hex()}"
    assert restored == (offset, fingerprint)


@pytest.mark.parametrize(
    "value", [0, -1, 0.5, 1.0, True, False, None, "", "1.5", "-2", "invalid"]
)
def test_invalid_interval(value):
    with pytest.raises(ValueError, match="Polling interval"):
        calculate_offset("router-01", 161, value, "poll", JitterSettings(True))


def test_one_second_interval_has_no_jitter_slot():
    with pytest.raises(PollingJitterError, match="Polling interval"):
        calculate_offset("router-01", 161, 1, "poll", JitterSettings(True))


@pytest.mark.parametrize(
    "address,normalized",
    [
        ("192.0.2.1", "192.0.2.1"),
        ("2001:0db8:0000::1", "2001:db8::1"),
        (" ROUTER-01 ", "router-01"),
    ],
)
@pytest.mark.parametrize("port", [1, 161, 65535])
def test_canonical_identity(address, normalized, port):
    with patch("socket.getaddrinfo", side_effect=AssertionError("No DNS lookup")):
        assert (
            canonical_identity(address, port, 60, "poll")
            == f"v1|poll|{normalized}|{port}|60"
        )


@pytest.mark.parametrize(
    "address",
    [
        "",
        " ",
        "bad|address",
        "router\n",
        "router\t",
        "a\x00b",
        "router\u200b",
        "bad host",
        "not:ipv6",
    ],
)
def test_invalid_address_does_not_echo_input(address):
    with pytest.raises(
        PollingJitterError, match="Invalid jitter device address"
    ) as error:
        canonical_identity(address, 161, 60, "poll")
    assert str(error.value) == "Invalid jitter device address"


@pytest.mark.parametrize("port", [0, -1, 65536, True, 1.5, "bad"])
def test_invalid_port(port):
    with pytest.raises(ValueError, match="SNMP port"):
        canonical_identity("router-01", port, 60, "poll")


@pytest.mark.parametrize("kind", ["enrich", "discovery", "trap", "WALK", "", None])
def test_only_walk_and_poll_identities(kind):
    with pytest.raises(PollingJitterError, match="task type"):
        canonical_identity("router-01", 161, 60, kind)


@pytest.mark.parametrize("interval,offset", [(60, 47), (300, 56)])
def test_fixed_vectors(interval, offset):
    actual, fingerprint = calculate_offset(
        "router-01", 161, interval, "poll", JitterSettings(True)
    )
    assert actual == offset
    assert fingerprint.startswith("sha256-v1:60:")
    assert len(fingerprint.rsplit(":", 1)[1]) == 64
    assert first_due(NOW + timedelta(seconds=interval), actual) == NOW + timedelta(
        seconds=interval + offset
    )


def test_ten_600_second_poll_vectors():
    offsets = [
        calculate_offset(f"router-{i:02}", 161, 600, "poll", JitterSettings(True))[0]
        for i in range(1, 11)
    ]
    assert offsets == [22, 38, 49, 17, 16, 43, 24, 22, 51, 50]
    assert offsets[0] == offsets[7]  # Different schedules can share an offset.


def test_repeatability_and_changed_identity():
    args = ("router-01", 161, 60, "poll")
    original = calculate_offset(*args, JitterSettings(True))
    assert calculate_offset(*args, JitterSettings(True)) == original
    for changed in [
        ("router-02", 161, 60, "poll"),
        ("router-01", 162, 60, "poll"),
        ("router-01", 161, 300, "poll"),
        ("router-01", 161, 60, "walk"),
    ]:
        assert calculate_offset(*changed, JitterSettings(True))[1] != original[1]


@pytest.mark.parametrize(
    "interval,window,expected",
    [(10, 60, 9), (10, 5, 5), (60, 60, 59), (300, 60, 60), (2, 60, 1), (60, 1, 1)],
)
def test_effective_offset_range(interval, window, expected):
    assert effective_offset_range(window, interval) == (1, expected)


@pytest.mark.parametrize("window", [(0, 0), (0, 60), (-1, 60)])
def test_offset_range_rejects_nonpositive_minimum(window):
    with pytest.raises(PollingJitterError, match="at least one second"):
        calculate_offset("router-01", 161, 60, "poll", JitterSettings(True, window))


def test_effective_window_and_configured_fingerprint():
    args = ("router-01", 161, 10, "poll")
    offset, fingerprint = calculate_offset(*args, JitterSettings(True, 60))
    assert 1 <= offset <= 9
    other_offset, other_fingerprint = calculate_offset(*args, JitterSettings(True, 120))
    assert other_offset == offset
    assert other_fingerprint != fingerprint
    assert (
        calculate_offset("router-01", 161, 300, "poll", JitterSettings(True, 60))[0]
        == 56
    )


@pytest.mark.parametrize("interval,window", [(2, 60), (60, 1), (2, 1), (60, (1, 1))])
def test_single_slot(interval, window):
    assert (
        calculate_offset(
            "router-01", 161, interval, "poll", JitterSettings(True, window)
        )[0]
        == 1
    )


@pytest.mark.parametrize(
    "interval,window,number,offset",
    [
        (300, 60, 0, 1),
        (300, 60, 59, 60),
        (10, 60, 0, 1),
        (10, 60, 8, 9),
        (10, 60, 9, 1),
        (60, 60, 58, 59),
        (60, 60, 59, 1),
    ],
)
def test_offset_bounds_stay_below_interval(interval, window, number, offset):
    with patch("splunk_connect_for_snmp.common.polling_jitter.hashlib.sha256") as sha:
        sha.return_value.digest.return_value = number.to_bytes(32, "big")
        actual, _ = calculate_offset(
            "router-01", 161, interval, "poll", JitterSettings(True, window)
        )
        assert actual == offset
        assert 0 < actual < interval


@pytest.mark.parametrize("microsecond", [0, 1, 250000, 999999])
def test_first_due_adds_exact_offset_and_preserves_microseconds(microsecond):
    baseline = NOW.replace(microsecond=microsecond)
    due = first_due(baseline, 20)
    assert due == baseline + timedelta(seconds=20)
    assert due.microsecond == microsecond


def test_positive_decimal_text():
    assert positive_integer("0060", "interval") == 60


def test_jitter_error_remains_compatible_with_value_error():
    with pytest.raises(ValueError) as error:
        calculate_offset("bad|address", 161, 60, "poll", JitterSettings(True))
    assert isinstance(error.value, PollingJitterError)


def test_shared_integer_validation_remains_generic():
    with pytest.raises(ValueError) as error:
        positive_integer(0, "Shared setting")
    assert type(error.value) is ValueError


@pytest.mark.parametrize("window", [1, 60, 86400])
def test_applied_policy_reuses_its_saved_window(window):
    _, fingerprint = calculate_offset(
        "router-01", 161, 1800, "walk", JitterSettings(True, window)
    )
    assert applied_window(fingerprint) == window


@pytest.mark.parametrize(
    "fingerprint",
    [
        "unknown:60:" + "a" * 64,
        "sha256-v1:0:" + "a" * 64,
        "sha256-v1:86401:" + "a" * 64,
        "sha256-v1:1.5:" + "a" * 64,
        "sha256-v1:90-40:" + "a" * 64,
        "sha256-v1:0-90:" + "a" * 64,
        "sha256-v1:40-86401:" + "a" * 64,
        "sha256-v1:60:" + "a" * 63,
        "sha256-v1:60:" + "g" * 64,
        "sha256-v1:60:" + "aa " * 32,
        "sha256-v1:60",
    ],
)
def test_invalid_applied_policy_is_refused(fingerprint):
    with pytest.raises(PollingJitterError, match="applied"):
        applied_window(fingerprint)

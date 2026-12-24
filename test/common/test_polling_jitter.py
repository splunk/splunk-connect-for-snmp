import runpy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from splunk_connect_for_snmp.common import polling_jitter
from splunk_connect_for_snmp.common.common import positive_integer
from splunk_connect_for_snmp.common.polling_jitter import (
    JitterSettings,
    PollingJitterError,
    applied_settings,
    calculate_offset,
    canonical_identity,
    effective_offset_range,
    first_due,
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
    monkeypatch.setenv("POLLING_JITTER_WINDOW_SECONDS", "10")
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
        {"POLLING_JITTER_ENABLED": value, "POLLING_JITTER_WINDOW_SECONDS": "abc"}
    )
    assert (settings.enabled, settings.window_seconds) == (False, 60)


@pytest.mark.parametrize("enabled", ["false", "true"])
@pytest.mark.parametrize("value", ["1", "10", "60", "86400"])
def test_valid_window(enabled, value):
    assert read_settings(
        {"POLLING_JITTER_ENABLED": enabled, "POLLING_JITTER_WINDOW_SECONDS": value}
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
        "POLLING_JITTER_WINDOW_SECONDS": value,
    }
    if enabled == "false":
        settings = read_settings(environment)
        assert (settings.enabled, settings.window_seconds) == (False, 60)
        return
    with pytest.raises(ValueError, match="POLLING_JITTER_WINDOW_SECONDS") as error:
        read_settings(environment)
    assert type(error.value) is ValueError


def test_optional_window_configuration():
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_WALK_WINDOW_SECONDS": "86400",
            "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL": (
                '{"10": 86400, "200": [40, 90], "300": [1, 300], "600": 1}'
            ),
            "POLLING_JITTER_POST_WALK_REFRESH_SECONDS": "1",
        }
    )
    assert settings.window_seconds == 60
    assert settings.walk_window_seconds == 86400
    assert settings.poll_windows_by_interval == {
        10: 86400,
        200: (40, 90),
        300: 300,
        600: 1,
    }
    assert settings.post_walk_refresh_seconds == 1
    with patch(
        "os.getenv", side_effect=AssertionError("Settings are loaded at startup")
    ):
        assert settings.window_for("walk", 200) == 86400
        assert settings.window_for("poll", 200) == (40, 90)
        assert settings.window_for("poll", 90) == 60


@pytest.mark.parametrize("poll_windows", [None, "", "{}"])
def test_empty_optional_windows_default_to_existing_policy(poll_windows):
    settings = read_settings(
        {
            "POLLING_JITTER_ENABLED": "true",
            "POLLING_JITTER_WALK_WINDOW_SECONDS": "",
            "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL": poll_windows,
            "POLLING_JITTER_POST_WALK_REFRESH_SECONDS": "",
        }
    )
    assert settings.window_seconds == 60
    assert settings.walk_window_seconds is None
    assert settings.poll_windows_by_interval is None
    assert settings.post_walk_refresh_seconds is None
    assert settings.window_for("poll", 200) == 60


@pytest.mark.parametrize(
    "variable",
    [
        "POLLING_JITTER_WALK_WINDOW_SECONDS",
        "POLLING_JITTER_POST_WALK_REFRESH_SECONDS",
    ],
)
@pytest.mark.parametrize("value", ["invalid-value", "0", "-1", "2.0", "true", "86401"])
def test_invalid_optional_scalar_windows(variable, value):
    with pytest.raises(ValueError, match=variable) as error:
        read_settings({"POLLING_JITTER_ENABLED": "true", variable: value})
    assert "invalid-value" not in str(error.value)


@pytest.mark.parametrize(
    "value",
    [
        "invalid-value",
        "null",
        '[{"600": 300}]',
        '{"600": 120, "600": 300}',
        '{"0600": 300}',
        '{"1": 300}',
        '{"0": 300}',
        '{"-600": 300}',
        '{"600.0": 300}',
        '{"600": true}',
        '{"600": "300"}',
        '{"600": 300.0}',
        '{"600": 0}',
        '{"600": 86401}',
        '{"600": {}}',
        '{"200": []}',
        '{"200": [40]}',
        '{"200": [40, 90, 100]}',
        '{"200": [true, 90]}',
        '{"200": [40, "90"]}',
        '{"200": [40, 90.0]}',
        '{"200": [0, 90]}',
        '{"200": [90, 40]}',
        '{"200": [200, 200]}',
        '{"200": [40, 201]}',
        '{"86402": [40, 86401]}',
    ],
)
def test_invalid_poll_window_overrides(value):
    variable = "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL"
    with pytest.raises(ValueError, match=variable) as error:
        read_settings({"POLLING_JITTER_ENABLED": "true", variable: value})
    assert value not in str(error.value)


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
    assert applied_settings(fingerprint) == JitterSettings(True, expected_window)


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
            "router-01", 161, 200, "poll", applied_settings(fingerprint)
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


@pytest.mark.parametrize("interval,window", [(2, 60), (60, 1), (2, 1)])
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
    assert applied_settings(fingerprint) == JitterSettings(True, window)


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
        applied_settings(fingerprint)

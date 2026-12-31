#
# Copyright 2021 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
import hashlib
import ipaddress
import json
import logging
import os
import unicodedata
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from jsonschema import ValidationError, validate

from splunk_connect_for_snmp.common.common import human_bool, positive_integer

logger = logging.getLogger(__name__)


class PollingJitterError(ValueError):
    """Raised when polling jitter settings or scheduling values are invalid."""


with suppress(ImportError, OSError):
    from dotenv import load_dotenv

    load_dotenv()

# Changing these environment values takes effect when this process restarts.
POLLING_JITTER_ENABLED = human_bool(os.getenv("POLLING_JITTER_ENABLED", "false"))
# Ignore configured windows while jitter is disabled. Beat still reads each
# saved policy so it can align the run after the one already scheduled.
POLLING_JITTER_DEFAULT_WINDOW_SECONDS = 60
POLLING_JITTER_USE_DEFAULT_POLL_WINDOW = True
POLLING_JITTER_WALK_WINDOW_SECONDS: str | None = None
POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL: str | None = None
if POLLING_JITTER_ENABLED:
    POLLING_JITTER_USE_DEFAULT_POLL_WINDOW = human_bool(
        os.getenv("POLLING_JITTER_USE_DEFAULT_POLL_WINDOW", "true"), default=True
    )
    POLLING_JITTER_DEFAULT_WINDOW_SECONDS = positive_integer(
        os.getenv("POLLING_JITTER_DEFAULT_WINDOW_SECONDS", "60"),
        "POLLING_JITTER_DEFAULT_WINDOW_SECONDS",
        86400,
    )
    POLLING_JITTER_WALK_WINDOW_SECONDS = os.getenv("POLLING_JITTER_WALK_WINDOW_SECONDS")
    POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL = os.getenv(
        "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL"
    )
INITIAL_REGISTRATION = "initial_registration"
SCHEDULE_CONTEXT = "_schedule_context"
NO_WINDOW = 0

POLL_INTERVAL_SCHEMA = {"type": "integer", "minimum": 2}
POLL_WINDOW_SCHEMA = {
    "anyOf": [
        {"type": "integer", "minimum": 1, "maximum": 86400},
        {
            "type": "array",
            "items": {"type": "integer", "minimum": 1, "maximum": 86400},
            "minItems": 2,
            "maxItems": 2,
        },
    ]
}

JitterWindow = int | tuple[int, int]


@dataclass(frozen=True, slots=True)
class SchedulingPhase:
    """Hold the timing and policy from one jitter calculation."""

    interval_seconds: int
    offset: int
    fingerprint: str
    window: JitterWindow
    offset_range: tuple[int, int]


@dataclass(frozen=True)
class JitterSettings:
    """Store configured jitter windows."""

    enabled: bool = False
    window_seconds: JitterWindow = 60
    walk_window_seconds: int | None = None
    poll_windows_by_interval: dict[int, JitterWindow] | None = None
    poll_windows_by_profile: dict[str, JitterWindow] | None = None
    use_default_poll_window: bool = True

    def window_for(
        self,
        task_type: str,
        interval: int,
        profiles: Iterable[str] = (),
        target: str | None = None,
    ) -> JitterWindow:
        """
        Select the requested window for one recurring schedule.

        :param task_type: Either walk or poll
        :param interval: Schedule interval in whole seconds
        :param profiles: Profile names assigned to the schedule
        :param target: Device address and port used in generated profile names

        :return: Requested window before applying the interval limit, or
            NO_WINDOW for an ordinary schedule
        """
        if task_type == "walk":
            return self.walk_window_seconds or self.window_seconds
        fallback = self.window_seconds if self.use_default_poll_window else NO_WINDOW
        if self.poll_windows_by_interval:
            fallback = self.poll_windows_by_interval.get(interval, fallback)
        if not self.poll_windows_by_profile or not profiles:
            return fallback

        matching_windows = {}
        effective_ranges = set()
        generated_suffix = ""
        uses_fallback = False
        for name in profiles:
            window = self.poll_windows_by_profile.get(name)
            if window is None and target and "__" in name:
                if not generated_suffix:
                    generated_suffix = f"__{target.replace('.', '|')}"
                if name.endswith(generated_suffix):
                    name = name[: -len(generated_suffix)]
                    window = self.poll_windows_by_profile.get(name)
            if window is None:
                uses_fallback = True
                continue
            try:
                effective_ranges.add(effective_offset_range(window, interval))
            except PollingJitterError:
                logger.warning(
                    "Polling jitter range for profile %r does not fit its %s-second POLL",
                    name,
                    interval,
                )
                uses_fallback = True
                continue
            matching_windows[name] = window

        if len(effective_ranges) > 1:
            logger.warning(
                "Conflicting polling jitter windows for profiles %s at %s seconds. "
                "Using the interval or default policy",
                ", ".join(map(repr, matching_windows)),
                interval,
            )
            return fallback
        if not matching_windows:
            return fallback
        # An existing POLL can still contain mixed profiles until its next WALK.
        if uses_fallback and (
            not fallback
            or effective_offset_range(fallback, interval) not in effective_ranges
        ):
            return fallback
        # Equivalent capped windows choose the same fingerprint in any order.
        selected = min(
            matching_windows.values(),
            key=lambda window: window[1] if isinstance(window, tuple) else window,
        )
        if isinstance(selected, tuple) and selected[0] == 1:
            return selected[1]
        return selected

    def poll_profile_groups(
        self, interval: int, profiles: Iterable[str], target: str | None = None
    ) -> list[list[str]]:
        """
        Group profiles at one POLL cadence by their effective offset range.

        Sort unique profile names so assignment order cannot change the POLL
        payload or which group uses the primary key.
        Equivalent ranges share one group, including ranges capped by the cadence.

        :param interval: POLL interval in whole seconds
        :param profiles: Profile names assigned at this interval
        :param target: Device address and port used in generated profile names

        :return: Ordered groups of unique profile names
        """
        names = sorted(set(profiles))
        if not names:
            return []
        if len(names) == 1 or not self.enabled or not self.poll_windows_by_profile:
            return [names]

        groups: dict[JitterWindow, list[str]] = {}
        for name in names:
            window = self.window_for("poll", interval, (name,), target)
            bounds = effective_offset_range(window, interval) if window else NO_WINDOW
            groups.setdefault(bounds, []).append(name)

        return list(groups.values())


def _read_poll_windows[Key: (int, str)](
    value: str | None, key_type: type[Key]
) -> dict[Key, JitterWindow] | None:
    if not value:
        return None

    try:
        # Keep object pairs for profile windows so duplicate names remain visible.
        entries = json.loads(
            value, object_pairs_hook=tuple if key_type is str else None
        )
        if not isinstance(entries, list if key_type is int else tuple):
            raise ValueError("Invalid window collection")
        windows: dict[Key, JitterWindow] = {}
        for entry in entries:
            if key_type is int:
                key, window = entry["interval"], entry["window"]
                validate(key, POLL_INTERVAL_SCHEMA)
                key = int(key)
            else:
                key, window = entry
                if not key or key.strip() != key:
                    raise ValueError("Invalid profile name")
            if key in windows:
                raise ValueError("Duplicate key")
            validate(window, POLL_WINDOW_SCHEMA)
            if isinstance(window, list):
                lower, upper = map(int, window)
                if lower > upper or (key_type is int and (lower >= key or upper > key)):
                    raise ValueError("Invalid window bounds")
                window = upper if lower == 1 else (lower, upper)
            else:
                window = int(window)
            windows[key] = window
        return windows or None
    except (KeyError, RecursionError, TypeError, ValidationError, ValueError):
        if key_type is str:
            message = (
                "POLLING_JITTER_POLL_WINDOWS_BY_PROFILE must be a JSON object "
                "with distinct profile names. Each window must be an integer "
                "from 1 to 86400 or an inclusive [minimum, maximum] pair of "
                "those integers with minimum at most maximum"
            )
        else:
            message = (
                "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL must be a JSON list of objects "
                "with distinct integer interval values greater than one and a window. "
                "Each window must be an integer from 1 to 86400 or an inclusive "
                "[minimum, maximum] pair of those integers with minimum at most maximum, "
                "minimum below the interval and maximum at most the interval"
            )
    # Raise outside the handler so startup errors omit raw configuration values.
    raise PollingJitterError(message)


JITTER_SETTINGS = (
    JitterSettings(
        enabled=True,
        window_seconds=POLLING_JITTER_DEFAULT_WINDOW_SECONDS,
        walk_window_seconds=(
            positive_integer(
                POLLING_JITTER_WALK_WINDOW_SECONDS,
                "POLLING_JITTER_WALK_WINDOW_SECONDS",
                86400,
            )
            if POLLING_JITTER_WALK_WINDOW_SECONDS
            else None
        ),
        poll_windows_by_interval=_read_poll_windows(
            POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL, int
        ),
        poll_windows_by_profile=_read_poll_windows(
            os.getenv("POLLING_JITTER_POLL_WINDOWS_BY_PROFILE"), str
        ),
        use_default_poll_window=POLLING_JITTER_USE_DEFAULT_POLL_WINDOW,
    )
    if POLLING_JITTER_ENABLED
    else JitterSettings()
)


def schedule_window(entry, settings: JitterSettings) -> JitterWindow:
    """
    Select the configured window for a WALK or POLL entry.

    :param entry: Recurring polling entry
    :param settings: Enabled jitter settings

    :return: Requested window before applying the interval limit, or
        NO_WINDOW for an ordinary schedule
    """
    task_type = "walk" if entry.task.endswith(".walk") else "poll"
    if task_type == "walk":
        return settings.walk_window_seconds or settings.window_seconds
    if not (settings.poll_windows_by_interval or settings.poll_windows_by_profile):
        return (
            settings.window_seconds if settings.use_default_poll_window else NO_WINDOW
        )
    interval = entry.schedule.run_every
    seconds = interval.days * 86400 + interval.seconds
    if not settings.poll_windows_by_profile:
        return settings.window_for(task_type, seconds)
    return settings.window_for(
        task_type,
        seconds,
        entry.kwargs.get("profiles") or (),
        entry.kwargs.get("address"),
    )


def applied_window(fingerprint: str) -> JitterWindow:
    """
    Validate the saved policy and read its requested window.

    :param fingerprint: Saved algorithm, configured window and identity digest

    :return: Requested maximum or requested inclusive bounds in seconds
    :raises PollingJitterError: If the saved policy is invalid or unsupported
    """
    try:
        algorithm, window, digest = fingerprint.split(":")
        if (
            algorithm != "sha256-v1"
            or len(digest) != 64
            or len(bytes.fromhex(digest)) != 32
        ):
            raise ValueError("Invalid applied policy")
        lower, separator, upper = window.partition("-")
        if not separator:
            return positive_integer(window, "Jitter window", 86400)
        minimum = positive_integer(lower, "Minimum offset", 86400)
        maximum = positive_integer(upper, "Maximum offset", 86400)
        if minimum > maximum:
            raise ValueError("Invalid applied window bounds")
        return minimum, maximum
    except ValueError as error:
        raise PollingJitterError("Invalid applied polling jitter policy") from error


def canonical_identity(
    address: str, port: int | str, interval: int | str, task_type: str
) -> str:
    """
    Build the stable identity used to choose a schedule's jitter offset.

    IP addresses use standard formatting and hostnames are trimmed and
    case-folded without a DNS lookup. This does not change schedule keys.

    :param address: Device IP address or hostname, without a port
    :param port: Device SNMP port
    :param interval: Polling interval in whole seconds
    :param task_type: Either walk or poll

    :return: Canonical identity containing no credentials or profile names
    :raises PollingJitterError: If the address or task type is invalid
    :raises ValueError: If the port or interval is invalid
    """
    # An address must not add extra fields or hide characters in the text
    # used to calculate its offset.
    if (
        not isinstance(address, str)
        or "|" in address
        or any(unicodedata.category(char).startswith("C") for char in address)
    ):
        raise PollingJitterError("Invalid jitter device address")
    address = address.strip()
    if not address or any(char.isspace() for char in address):
        raise PollingJitterError("Invalid jitter device address")
    try:
        address = str(ipaddress.ip_address(address))
    except ValueError:
        if ":" in address:
            raise PollingJitterError("Invalid jitter device address") from None
        address = address.casefold()
    if task_type not in ("walk", "poll"):
        raise PollingJitterError("Jitter task type must be walk or poll")
    port = positive_integer(port, "SNMP port", 65535)
    interval = positive_integer(interval, "Polling interval")
    # Changing a password or profile name must not change the offset. Use only
    # the device address, port, interval and whether this is a WALK or POLL.
    return f"v1|{task_type}|{address}|{port}|{interval}"


def effective_offset_range(window: JitterWindow, interval: int) -> tuple[int, int]:
    """
    Return the first and last possible offsets for this schedule.

    :param window: Requested maximum or inclusive offset range in seconds
    :param interval: Schedule interval in whole seconds

    :return: Inclusive bounds with the maximum capped below the interval
    """
    lower, upper = window if isinstance(window, tuple) else (1, window)
    if interval < 2:
        raise PollingJitterError("Polling interval must exceed one second")
    upper = min(upper, interval - 1)
    if not 1 <= lower <= upper:
        raise PollingJitterError(
            "Polling jitter offsets must be at least one second and below the interval"
        )
    return lower, upper


def calculate_offset(
    address: str,
    port: int | str,
    interval: int | str,
    task_type: str,
    settings: JitterSettings,
) -> tuple[int, str]:
    """
    Choose a repeatable positive offset for one recurring schedule.

    The offset is at least one second and strictly below the schedule's
    interval. The configured window can limit it further. Phased intervals
    must exceed one second. The same identity and window always give the
    same offset. Different identities may share an offset.

    :param address: Device IP address or hostname
    :param port: Device SNMP port
    :param interval: Schedule interval in whole seconds, greater than one
    :param task_type: Either walk or poll
    :param settings: Validated jitter settings

    :return: Offset in seconds and the applied-policy fingerprint
    :raises PollingJitterError: If the address or task type is invalid
    :raises ValueError: If the port or interval is invalid
    """
    phase = _calculate_phase(address, port, interval, task_type, settings)
    return phase.offset, phase.fingerprint


def _calculate_phase(
    address: str,
    port: int | str,
    interval: int | str,
    task_type: str,
    settings: JitterSettings,
    *,
    window: JitterWindow | None = None,
) -> SchedulingPhase:
    identity = canonical_identity(address, port, interval, task_type)
    interval = int(interval)
    if window is None:
        window = settings.window_for(task_type, interval)
    if not window:
        raise PollingJitterError("No polling jitter window applies to this schedule")
    offset_range = effective_offset_range(window, interval)
    lower, upper = offset_range
    # SHA-256 distributes polling schedules and is not used for security.
    # nosemgrep: splunk.python-detect-crypto-imports
    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    offset = lower + int.from_bytes(digest, "big") % (upper - lower + 1)
    # Save the requested window so Beat can notice a later settings change,
    # even when this schedule's interval kept its offset range smaller.
    saved_window = f"{window[0]}-{window[1]}" if isinstance(window, tuple) else window
    fingerprint = f"sha256-v1:{saved_window}:{digest.hex()}"
    return SchedulingPhase(interval, offset, fingerprint, window, offset_range)


def first_due(baseline: datetime, offset: int) -> datetime:
    """
    Add one offset while retaining the baseline's microseconds.

    Used for initial scheduling, an inventory refresh or a later policy change.
    Callers provide a UTC baseline and the calculated positive offset.

    :param baseline: Due time before the offset, as an aware UTC timestamp
    :param offset: Positive whole-second offset

    :return: Baseline plus exactly the offset, retaining microseconds
    """
    return baseline + timedelta(seconds=offset)


def schedule_phase(
    entry, settings: JitterSettings, *, window: JitterWindow | None = None
) -> SchedulingPhase:
    """
    Calculate an offset from a recurring WALK or POLL definition.

    The address is split at its last colon so IPv6 addresses stay intact.
    Profile names and credentials are not part of the calculation.

    :param entry: Recurring polling entry
    :param settings: Validated jitter settings
    :param window: Requested window already selected by the caller, when available

    :return: Timing and policy from the calculation
    :raises PollingJitterError: If the polling definition cannot be phased
    :raises ValueError: If a numeric identity value is invalid
    """
    interval = entry.schedule.run_every
    if interval.microseconds:
        raise PollingJitterError("Polling jitter requires a whole-second interval")
    seconds = interval.days * 86400 + interval.seconds
    target = entry.kwargs.get("address")
    if not isinstance(target, str) or ":" not in target:
        raise PollingJitterError("Polling jitter requires a device address with a port")
    # IPv6 addresses contain colons too. Only the final colon separates the port.
    address, port = target.rsplit(":", 1)
    task_type = "walk" if entry.task.endswith(".walk") else "poll"
    if window is None and settings.enabled:
        window = schedule_window(entry, settings)
    if not window:
        raise PollingJitterError("No polling jitter window applies to this schedule")
    return _calculate_phase(address, port, seconds, task_type, settings, window=window)

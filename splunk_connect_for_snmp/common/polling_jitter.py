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
import os
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from splunk_connect_for_snmp.common.common import human_bool, positive_integer


class PollingJitterError(ValueError):
    """Raised when polling jitter settings or scheduling values are invalid."""


with suppress(ImportError, OSError):
    from dotenv import load_dotenv

    load_dotenv()

# Changing these environment values takes effect when this process restarts.
POLLING_JITTER_ENABLED = human_bool(os.getenv("POLLING_JITTER_ENABLED", "false"))
# Ignore configured windows while jitter is disabled. Beat still reads each
# saved policy so it can align the run after the one already scheduled.
POLLING_JITTER_WINDOW_SECONDS = 60
POLLING_JITTER_WALK_WINDOW_SECONDS: str | None = None
POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL: str | None = None
POLLING_JITTER_POST_WALK_REFRESH_SECONDS: str | None = None
if POLLING_JITTER_ENABLED:
    POLLING_JITTER_WINDOW_SECONDS = positive_integer(
        os.getenv("POLLING_JITTER_WINDOW_SECONDS", "60"),
        "POLLING_JITTER_WINDOW_SECONDS",
        86400,
    )
    POLLING_JITTER_WALK_WINDOW_SECONDS = os.getenv("POLLING_JITTER_WALK_WINDOW_SECONDS")
    POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL = os.getenv(
        "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL"
    )
    POLLING_JITTER_POST_WALK_REFRESH_SECONDS = os.getenv(
        "POLLING_JITTER_POST_WALK_REFRESH_SECONDS"
    )
INITIAL_REGISTRATION = "initial_registration"
ORDINARY_WALK = "ordinary_walk"
SCHEDULE_CONTEXT = "_schedule_context"
WALK_REFRESH_DUE = "_walk_refresh_due"
WALK_TASK = "splunk_connect_for_snmp.snmp.tasks.walk"

JitterWindow = int | tuple[int, int]


@dataclass(frozen=True)
class JitterSettings:
    """Store configured jitter windows and the optional POLL refresh window."""

    enabled: bool = False
    window_seconds: JitterWindow = 60
    walk_window_seconds: int | None = None
    poll_windows_by_interval: dict[int, JitterWindow] | None = None
    post_walk_refresh_seconds: int | None = None

    def window_for(self, task_type: str, interval: int) -> JitterWindow:
        """
        Select the requested window for one recurring schedule.

        :param task_type: Either walk or poll
        :param interval: Schedule interval in whole seconds

        :return: Requested window before applying the interval limit
        """
        if task_type == "walk":
            return self.walk_window_seconds or self.window_seconds
        if self.poll_windows_by_interval:
            return self.poll_windows_by_interval.get(interval, self.window_seconds)
        return self.window_seconds


def _read_poll_windows(value: str | None) -> dict[int, JitterWindow] | None:
    if not value:
        return None

    try:
        # Keep object pairs so duplicate intervals remain visible.
        pairs = json.loads(value, object_pairs_hook=tuple)
        if not isinstance(pairs, tuple):
            raise ValueError("Expected an object")
        if not pairs:
            return None
        windows: dict[int, JitterWindow] = {}
        for key, window in pairs:
            interval = int(key)
            if interval < 2 or key != str(interval) or interval in windows:
                raise ValueError("Invalid or duplicate interval")
            if type(window) is int and 1 <= window <= 86400:
                windows[interval] = window
            elif (
                isinstance(window, list)
                and len(window) == 2
                and all(type(bound) is int for bound in window)
            ):
                lower, upper = window
                if not (
                    1 <= lower < interval and lower <= upper <= min(interval, 86400)
                ):
                    raise ValueError("Invalid window bounds")
                windows[interval] = upper if lower == 1 else (lower, upper)
            else:
                raise ValueError("Invalid window")
        return windows
    except (ValueError, RecursionError):
        raise PollingJitterError(
            "POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL must be a JSON object with "
            "distinct canonical integer intervals "
            "greater than one. Each window must be an integer from 1 to 86400 or "
            "an inclusive [minimum, maximum] pair of those integers with minimum "
            "at most maximum, minimum below the interval and maximum at most the interval"
        ) from None


JITTER_SETTINGS = (
    JitterSettings(
        enabled=True,
        window_seconds=POLLING_JITTER_WINDOW_SECONDS,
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
            POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL
        ),
        post_walk_refresh_seconds=(
            positive_integer(
                POLLING_JITTER_POST_WALK_REFRESH_SECONDS,
                "POLLING_JITTER_POST_WALK_REFRESH_SECONDS",
                86400,
            )
            if POLLING_JITTER_POST_WALK_REFRESH_SECONDS
            else None
        ),
    )
    if POLLING_JITTER_ENABLED
    else JitterSettings()
)


def schedule_window(entry, jitter_settings: JitterSettings) -> JitterWindow:
    """
    Select the configured window for a WALK or POLL entry.

    :param entry: Recurring polling entry
    :param jitter_settings: Configured jitter windows

    :return: Requested window before applying the interval limit
    """
    if not (
        jitter_settings.walk_window_seconds or jitter_settings.poll_windows_by_interval
    ):
        return jitter_settings.window_seconds
    task_type = "walk" if entry.task.endswith(".walk") else "poll"
    interval = entry.schedule.run_every
    return jitter_settings.window_for(
        task_type, interval.days * 86400 + interval.seconds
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


def applied_settings(fingerprint: str) -> JitterSettings:
    """
    Read the policy already applied to a managed schedule.

    While jitter is enabled, an inventory refresh uses this saved window even
    if the configured window has changed. Beat applies a new window to the run
    following its next reservation.

    :param fingerprint: Saved algorithm, configured window and identity digest

    :return: Settings for the saved policy
    :raises PollingJitterError: If the saved policy is invalid or unsupported
    """
    return JitterSettings(True, applied_window(fingerprint))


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
    if lower > upper:
        raise PollingJitterError(
            "Polling jitter range has no offsets below the interval"
        )
    return lower, upper


def calculate_offset(
    address: str,
    port: int | str,
    interval: int | str,
    task_type: str,
    jitter_settings: JitterSettings,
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
    :param jitter_settings: Validated jitter settings

    :return: Offset in seconds and the applied-policy fingerprint
    :raises PollingJitterError: If the address or task type is invalid
    :raises ValueError: If the port or interval is invalid
    """
    identity = canonical_identity(address, port, interval, task_type)
    interval = int(interval)
    window = jitter_settings.window_for(task_type, interval)
    lower, upper = effective_offset_range(window, interval)
    # SHA-256 distributes polling schedules and is not used for security.
    # nosemgrep: splunk.python-detect-crypto-imports
    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    offset = lower + int.from_bytes(digest, "big") % (upper - lower + 1)
    # Save the requested window so Beat can notice a later settings change,
    # even when this schedule's interval kept its offset range smaller.
    saved_window = f"{window[0]}-{window[1]}" if isinstance(window, tuple) else window
    return offset, f"sha256-v1:{saved_window}:{digest.hex()}"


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


def schedule_phase(entry, jitter_settings: JitterSettings) -> tuple[int, int, str]:
    """
    Calculate an offset from a recurring WALK or POLL definition.

    The address is split at its last colon so IPv6 addresses stay intact.
    Profile names and credentials are not part of the calculation.

    :param entry: Recurring polling entry
    :param jitter_settings: Validated jitter settings

    :return: Interval seconds, positive offset and policy fingerprint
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
    offset, fingerprint = calculate_offset(
        address, port, seconds, task_type, jitter_settings
    )
    return seconds, offset, fingerprint

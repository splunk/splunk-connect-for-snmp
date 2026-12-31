# Polling jitter Configuration

Polling jitter spreads WALKs and POLLs over time to reduce bursts of SNMP traffic while keeping their configured intervals. It is disabled by default. When you enable it with the default settings, WALKs and POLLs share a 60-second window. You can set a separate WALK window or override the POLL window by interval or profile.

For example, two devices each use five profiles with the default window and no overrides. Profiles A and B poll every 60 seconds, and profiles C, D, and E poll every 100 seconds. Each device gets two POLL schedules, one per frequency. Profiles in the same schedule share its jitter offset, and separate schedules can get different offsets.

If the first POLLs would otherwise be due at 12:01:00, jitter could spread them as follows.

| SNMP device | Profiles in its POLL task | Frequency   | Jitter offset | First POLL due |
| ----------- | ------------------------- | ----------- | ------------- | -------------- |
| `snmp-01`   | A, B                      | 60 seconds  | 5 seconds     | 12:01:05       |
| `snmp-01`   | C, D, E                   | 100 seconds | 15 seconds    | 12:01:15       |
| `snmp-02`   | A, B                      | 60 seconds  | 25 seconds    | 12:01:25       |
| `snmp-02`   | C, D, E                   | 100 seconds | 40 seconds    | 12:01:40       |

## Requirements for polling jitter

- **MongoDB schema version 6.** On an existing deployment, check that the `version` field in `sc4snmp.schema_version` is `6`. If the schema is older or the record is missing, follow the supported SC4SNMP upgrade path. A fresh installation initializes the schema during inventory setup.

## Enable polling jitter

These examples enable polling jitter and keep the other default settings.

/// tab | microk8s
Enable jitter in `values.yaml` under `scheduler.pollingJitter`.

```yaml
scheduler:
  pollingJitter:
    enabled: true
    useDefaultPollWindow: true
    defaultWindowSeconds: 60
    walkWindowSeconds: null
    pollWindowsByInterval: []
    pollWindowsByProfile: {}
```

By default, `walkWindowSeconds` is unset and both POLL override collections are empty.

To apply changes, run the upgrade command.

```shell
microk8s helm3 upgrade --install snmp -f values.yaml splunk-connect-for-snmp/splunk-connect-for-snmp --namespace=sc4snmp --create-namespace
```
///

/// tab | docker compose
Enable jitter in `.env`.

```text
POLLING_JITTER_ENABLED=true
POLLING_JITTER_USE_DEFAULT_POLL_WINDOW=true
POLLING_JITTER_DEFAULT_WINDOW_SECONDS=60
POLLING_JITTER_WALK_WINDOW_SECONDS=
POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL=
POLLING_JITTER_POLL_WINDOWS_BY_PROFILE=
```

By default, the WALK window and both POLL override variables are blank.

Apply changes from the `docker_compose` directory.

```shell
sudo docker compose up -d
```
///

See [Available jitter options](#available-jitter-options) to customize the windows.

An offset is at least one second and stays below the polling interval. For example, a 10-second POLL with a 60-second window can receive an offset of 1–9 seconds. Several schedules can receive the same offset.

Timing changes apply gradually. Retained schedules keep their next run time when their window changes. See [Polling is delayed after changing jitter](../troubleshooting/polling-issues.md#polling-is-delayed-after-changing-jitter).

## Available jitter options

Use these settings to enable polling jitter and configure its windows.

| Helm setting | Docker Compose variable | Description | Default |
| --- | --- | --- | --- |
| `enabled` | `POLLING_JITTER_ENABLED` | Enables jitter for WALKs and POLLs. | `false` |
| `useDefaultPollWindow` | `POLLING_JITTER_USE_DEFAULT_POLL_WINDOW` | When `true`, POLLs without an applicable override use `defaultWindowSeconds`. Set to `false` to use ordinary timing for those POLLs. | `true` |
| `defaultWindowSeconds` | `POLLING_JITTER_DEFAULT_WINDOW_SECONDS` | Window in seconds for WALKs without a separate window and for POLLs that use the default window. | `60` |
| `walkWindowSeconds` | `POLLING_JITTER_WALK_WINDOW_SECONDS` | Sets a separate jitter window for WALKs, including first WALKs during onboarding. When unset, WALKs use `defaultWindowSeconds`. | `null` in Helm, blank in Docker Compose |
| `pollWindowsByInterval` | `POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL` | Lists POLL overrides with a whole-number `interval` of at least 2 seconds and a `window` for each interval. Use each interval once. | `[]` in Helm, blank in Docker Compose |
| `pollWindowsByProfile` | `POLLING_JITTER_POLL_WINDOWS_BY_PROFILE` | Sets a maximum offset or an inclusive offset range for a named polling profile. | `{}` in Helm, blank in Docker Compose |

Set windows and range bounds to whole numbers from 1 through 86,400 seconds. A single number sets the maximum offset and starts the range at 1 second. For an interval override range, use a lower bound below the interval and an upper bound between the lower bound and the interval. SC4SNMP caps the actual offset one second below the interval. A profile range with a lower bound at or above the profile's interval cannot apply.

SC4SNMP uses the first applicable rule for each polling profile.

1. Use the matching `pollWindowsByProfile` window if its lower bound is below the polling interval.
2. Use the window from `pollWindowsByInterval` if it matches the polling interval.
3. Use `defaultWindowSeconds` if `useDefaultPollWindow` is `true`.
4. Use ordinary POLL timing without a jitter offset.

Set `useDefaultPollWindow` to `false` to apply POLL jitter only through the profile or interval rules. For WALKs, SC4SNMP uses `walkWindowSeconds` when set and `defaultWindowSeconds` otherwise, with either value of `useDefaultPollWindow`. If you omit `defaultWindowSeconds`, the fallback is 60 seconds.

In this example, the device has a 1,800-second WALK and the four polling profiles listed below. The example enables the default POLL window. To use only the specified profile and interval windows, change `useDefaultPollWindow` to `false`.

/// tab | microk8s
```yaml
scheduler:
  pollingJitter:
    enabled: true
    useDefaultPollWindow: true
    defaultWindowSeconds: 60
    walkWindowSeconds: 120
    pollWindowsByInterval:
      - interval: 120
        window: 30
    pollWindowsByProfile:
      interface_stats: [31, 90]
      hardware_health: 15
```
///

/// tab | docker compose
```text
POLLING_JITTER_ENABLED=true
POLLING_JITTER_USE_DEFAULT_POLL_WINDOW=true
POLLING_JITTER_DEFAULT_WINDOW_SECONDS=60
POLLING_JITTER_WALK_WINDOW_SECONDS=120
POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL='[{"interval":120,"window":30}]'
POLLING_JITTER_POLL_WINDOWS_BY_PROFILE='{"interface_stats":[31,90],"hardware_health":15}'
```
///

| Task | Interval | `useDefaultPollWindow: true` | `useDefaultPollWindow: false` |
| --- | ---: | --- | --- |
| `interface_stats` POLL | 120 seconds | 31–90 seconds from the profile rule | 31–90 seconds from the profile rule |
| `system_metrics` POLL | 120 seconds | 1–30 seconds from the interval rule | 1–30 seconds from the interval rule |
| `hardware_health` POLL | 90 seconds | 1–15 seconds from the profile rule | 1–15 seconds from the profile rule |
| `environment_stats` POLL | 300 seconds | 1–60 seconds from `defaultWindowSeconds` | Ordinary timing without a jitter offset |
| WALK | 1,800 seconds | 1–120 seconds from `walkWindowSeconds` | 1–120 seconds from `walkWindowSeconds` |

If you omit `walkWindowSeconds` in this example, the WALK uses offsets of 1–60 seconds from `defaultWindowSeconds` in either mode.

The two 120-second profiles run in separate POLL tasks because their effective ranges differ. Profiles on the same device share a POLL task when both their intervals and effective ranges match, including after the interval cap.

An existing device's next successful WALK applies changes that split or combine profile groups. Until then, a POLL that still combines profiles with different effective ranges follows the interval rule or the applicable fallback. A newly created POLL schedule on an existing device uses ordinary timing for its first run and then applies its configured window. With jitter disabled, profiles combine by interval on the next successful WALK.

On Kubernetes, apply the jitter settings and wait for the previous poller Pods to finish terminating. Then let the affected devices complete their next scheduled WALK, or apply an inventory change that triggers a WALK.

## Rollback to a version without polling jitter

If you are keeping your existing Redis state, apply the changes in two steps.

1. Disable jitter with `scheduler.pollingJitter.enabled: false` in Helm or `POLLING_JITTER_ENABLED=false` in Docker Compose. Run a Helm upgrade with the current chart version or redeploy the current Docker Compose version. Let each affected device complete a WALK to merge its POLLs, let the affected schedules run once with jitter disabled, and wait for pending polling work to finish.
2. Run a second Helm upgrade using the chart version and values for the version you are rolling back to. For Docker Compose, redeploy using that version and its supported configuration.

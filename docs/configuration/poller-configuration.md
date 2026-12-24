# Poller Configuration

Poller is a service which is responsible for querying
SNMP devices using the SNMP GET and WALK functionalities. Poller executes two main types of tasks:

- The Walk task executes SNMP walk. SNMP walk is an SNMP application that uses SNMP GETNEXT requests to
collect SNMP data from the network and infrastructure of SNMP-enabled devices, such as switches and routers. It is a time-consuming task,
which may overload the SNMP device when executed too often. It is used by the SC4SNMP to collect and push all OID values, which the provided ACL has access to.

- The Get task is a lightweight task that queries a subset of OIDs defined by the customer. This task monitors OIDs, such as memory or CPU utilization.

Poller has an `inventory`, which defines what and how often SC4SNMP has to poll.

### Poller configuration file

/// tab | microk8s
The poller configuration is kept in a `values.yaml` file in the `poller` section.
`values.yaml` is used during the installation process for configuring Kubernetes values.

See the following poller example configuration:
```yaml
poller:
  usernameSecrets:
   - sc4snmp-hlab-sha-aes
   - sc4snmp-hlab-sha-des
  enableFullWalk: false
  inventory: |
    address,port,version,community,secret,security_engine,walk_interval,profiles,smart_profiles,max_oid_to_process,delete
    10.202.4.202,,2c,public,,,2000,,,,
```

!!! info
    The header line (`address,port,version,community,secret,security_engine,walk_interval,profiles,smart_profiles,max_oid_to_process,delete`) is necessary for the correct execution of SC4SNMP. Do not remove it.

!!! info
    Starting with version 1.15.0, the max_oid_to_process field has been introduced as an optional addition to the inventory header. This update is backward compatible, and existing inventory headers remain fully supported.

///

/// tab | docker compose
The poller behaviour is configured via environment variables in `.env`. The inventory is configured in a separate `inventory.csv` file - see [Inventory configuration](inventory.md).
///

## Polling jitter

Polling jitter spreads WALKs and POLLs over time to reduce bursts of SNMP traffic while keeping their configured intervals. It is disabled by default and uses a 60-second window when enabled.

For example, two devices each use five profiles. Profiles A and B poll every 60 seconds, and profiles C, D, and E poll every 100 seconds. Each device gets two POLL schedules, one per frequency. Profiles in the same schedule share its jitter offset, and separate schedules can get different offsets.

If the first POLLs would otherwise be due at 12:01:00, jitter could spread them as follows.

| SNMP device | Profiles in its POLL task | Frequency   | Jitter offset | First POLL due |
| ----------- | ------------------------- | ----------- | ------------- | -------------- |
| `snmp-01`   | A, B                      | 60 seconds  | 5 seconds     | 12:01:05       |
| `snmp-01`   | C, D, E                   | 100 seconds | 15 seconds    | 12:01:15       |
| `snmp-02`   | A, B                      | 60 seconds  | 25 seconds    | 12:01:25       |
| `snmp-02`   | C, D, E                   | 100 seconds | 40 seconds    | 12:01:40       |

### Requirements for polling jitter

- **MongoDB schema version 6.** On an existing deployment, check that the `version` field in `sc4snmp.schema_version` is `6`. If the schema is older or the record is missing, follow the supported SC4SNMP upgrade path. A fresh installation initializes the schema during inventory setup.

### Enable polling jitter

/// tab | microk8s
Enable jitter in `values.yaml` under `scheduler.pollingJitter`.

```yaml
scheduler:
  pollingJitter:
    enabled: true
    windowSeconds: 60
```

Helm requires `windowSeconds` to be a whole number from 1 through 86,400.

To apply changes, run the upgrade command.

```shell
microk8s helm3 upgrade --install snmp -f values.yaml splunk-connect-for-snmp/splunk-connect-for-snmp --namespace=sc4snmp --create-namespace
```
///

/// tab | docker compose
Enable jitter in `.env`.

```text
POLLING_JITTER_ENABLED=true
POLLING_JITTER_WINDOW_SECONDS=60
```

When jitter is enabled, set the window to a whole number from 1 through 86,400 seconds.

Apply changes from the `docker_compose` directory.

```shell
sudo docker compose up -d
```
///

An offset is at least one second and stays below the polling interval. For example, a 10-second POLL with a 60-second window can receive an offset of 1–9 seconds. Several schedules can receive the same offset.

Settings changes apply gradually. Existing schedules keep their next run time. See [Polling is delayed after changing jitter](../troubleshooting/polling-issues.md#polling-is-delayed-after-changing-jitter).

### Spread bursts with separate windows

When polling jitter is enabled, use these optional settings to control where work is spread out.

| Helm setting | Docker Compose variable | Effect |
| --- | --- | --- |
| `walkWindowSeconds` | `POLLING_JITTER_WALK_WINDOW_SECONDS` | Sets the jitter window for WALK schedules, including first WALKs during onboarding. |
| `pollWindowsByInterval` | `POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL` | Sets a maximum offset or an inclusive offset range for a POLL interval. Profiles on the same device and interval share one POLL task and one offset. |
| `postWalkRefreshSeconds` | `POLLING_JITTER_POST_WALK_REFRESH_SECONDS` | Spreads refreshes of existing jittered POLLs above 300 seconds after ordinary WALKs. A refresh can run earlier than the next scheduled POLL. Urgent and recovery requests keep their existing timing. |

Set windows and range bounds to whole numbers from 1 through 86,400 seconds. A single number sets the maximum offset and starts the range at 1 second. For a range, use a lower bound below the interval and an upper bound between the lower bound and the interval. If the upper bound equals the interval, the largest offset is one second below it. Schedules without an override use `windowSeconds`. Leave the refresh window unset for immediate post-WALK refreshes.

For example, give WALKs a 120-second window, 200-second POLLs offsets from 40 to 90 seconds, 601-second POLLs offsets from 1 to 300 seconds, and eligible post-WALK refreshes a 90-second window.

/// tab | microk8s
```yaml
scheduler:
  pollingJitter:
    enabled: true
    windowSeconds: 60
    walkWindowSeconds: 120
    pollWindowsByInterval:
      "200": [40, 90]
      "601": 300
    postWalkRefreshSeconds: 90
```
///

/// tab | docker compose
```text
POLLING_JITTER_ENABLED=true
POLLING_JITTER_WINDOW_SECONDS=60
POLLING_JITTER_WALK_WINDOW_SECONDS=120
POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL='{"200":[40,90],"601":300}'
POLLING_JITTER_POST_WALK_REFRESH_SECONDS=90
```
///

Before rolling back to a version that supports only single-number overrides, replace each range with a single number on the current version. Allow each affected POLL to run once and adopt the new setting before rolling back with the existing Redis state.

### Disable automatic polling of base profiles

There are [two profiles](https://github.com/splunk/splunk-connect-for-snmp/blob/main/splunk_connect_for_snmp/profiles/base.yaml) that are being polled by default, so that even without any configuration set up, you can see
the data in Splunk. You can disable it with the following parameter:

/// tab | microk8s
```yaml
poller:
  pollBaseProfiles: false
```
///

/// tab | docker compose
Set in `.env`:
```
POLL_BASE_PROFILES=false
```
///

### Default walk scope

The default walk profile is polling only `SNMPv2-MIB`. If the full OID tree walk is required it can be enabled:

/// tab | microk8s
```yaml
poller:
  enableFullWalk: true
```
///

/// tab | docker compose
Set in `.env`:
```
ENABLE_FULL_WALK=true
```
///

### IPv6 hostname resolution

When IPv6 is enabled and device is dual stack, the hostname resolution will try to resolve the name to the IPv6 address first, then to the IPv4 address.

### Define maxRepetitions

The maxRepetitions is a parameter used in SNMP GetBulk call. It is responsible for controlling the
amount of variables in one request.

/// tab | microk8s
```yaml
poller:
  maxRepetitions: 10
```
///

/// tab | docker compose
Set in `.env`:
```
MAX_REPETITIONS=10
```
///

`maxRepetitions` variable is the amount of requested next oids in response for each of varbinds in one request sent.

For example:

The configured variables:

/// tab | microk8s
```yaml
poller:
  maxRepetitions: 2
```
///

/// tab | docker compose
```
MAX_REPETITIONS=2
```
///

The requested varbinds in one getBulk call:
```
IP-MIB.ipNetToMediaNetAddress
```

[![PDU Request Example](../images/request_pdu_flow.png)](../images/request_pdu_flow.png)

After third ResponsePDU the returned oids are out of scope for requested table, so the call is stopped.
It can be spotted on diagram that response for `IP-MIB.ipNetToMediaNetAddress` includes 2 oids as max repetition variable was set to 2.

### Define usernameSecrets

Secrets are required to run SNMPv3 polling. To add v3 authentication details, create the secret: [SNMPv3 Configuration](snmpv3.md), and put its name in `usernameSecrets`.

/// tab | microk8s
```yaml
poller:
  usernameSecrets:
    - sc4snmp-hlab-sha-aes
```
///

/// tab | docker compose
In docker compose, SNMPv3 credentials are managed through `secrets.json`. Set the path to the folder containing it in `.env`:

```
SECRET_FOLDER_PATH=/absolute/path/to/secrets/folder
```

All secrets defined in `secrets.json` are automatically available to the poller. See [SNMPv3 configuration](snmpv3.md) for details on creating secrets.
///

### Append OID index part to the metrics

Not every SNMP metric object is structured with its index as a one of the field values. We can append the index part of OID with:

/// tab | microk8s
```yaml
poller:
  metricsIndexingEnabled: true
```
///

/// tab | docker compose
Set in `.env`:
```
METRICS_INDEXING_ENABLED=true
```
///

So the following change will make this metric object (derived from the OID `1.3.6.1.2.1.6.20.1.4.0.0.443`)

```
{
   frequency: 5
   metric_name:sc4snmp.TCP-MIB.tcpListenerProcess: 309
   mibIndex: 0.0.443
   profiles: generic_switch
}
```

out of this object:
```
{
   frequency: 5
   metric_name:sc4snmp.TCP-MIB.tcpListenerProcess: 309
   profiles: generic_switch
}
```

### Replace "-" with "_" in metrics name

There is a known issue with metric names that are not following the Splunk metric schema. Read more at [addressing metric naming](../troubleshooting/general-issues.md#addressing-metric-naming-conflicts-for-splunk-integration).
To ensure seamless compatibility and avoid potential issues, SC4SNMP provides a configuration option to automatically convert
hyphens in metric names to underscores.

/// tab | microk8s
You can enable this conversion by setting the `splunkMetricNameHyphenToUnderscore` parameter to `true` within the `poller` section of your SC4SNMP configuration:

```yaml
poller:
  splunkMetricNameHyphenToUnderscore: true
```
///

/// tab | docker compose
Set in `.env`:
```
SPLUNK_METRIC_NAME_HYPHEN_TO_UNDERSCORE=true
```
///

Enabling this option transforms metric names from their hyphenated format to an underscore-separated format, aligning them with common Splunk metric naming conventions.

Before conversion (hyphens):

```json
{
  "frequency": "60",
  "ifAdminStatus": "up",
  "ifAlias": "1",
  "ifDescr": "GigabitEthernet1",
  "ifIndex": "1",
  "ifName": "Gi1",
  "ifOperStatus": "up",
  "ifPhysAddress": "0a:aa:ef:53:67:15",
  "ifType": "ethernetCsmacd",
  "metric_name:sc4snmp.IF-MIB.ifInDiscards": 0,
  "metric_name:sc4snmp.IF-MIB.ifInErrors": 0,
  "metric_name:sc4snmp.IF-MIB.ifInOctets": 1481605109,
  "metric_name:sc4snmp.IF-MIB.ifOutDiscards": 0,
  "metric_name:sc4snmp.IF-MIB.ifOutErrors": 0,
  "metric_name:sc4snmp.IF-MIB.ifOutOctets": 3942570709,
  "profiles": "TEST"
}
```

After conversion (underscores):

```json
{
  "frequency": "60",
  "ifAdminStatus": "up",
  "ifAlias": "1",
  "ifDescr": "GigabitEthernet1",
  "ifIndex": "1",
  "ifName": "Gi1",
  "ifOperStatus": "up",
  "ifPhysAddress": "0a:aa:ef:53:67:15",
  "ifType": "ethernetCsmacd",
  "metric_name:sc4snmp.IF_MIB.ifInDiscards": 0,
  "metric_name:sc4snmp.IF_MIB.ifInErrors": 0,
  "metric_name:sc4snmp.IF_MIB.ifInOctets": 1481605109,
  "metric_name:sc4snmp.IF_MIB.ifOutDiscards": 0,
  "metric_name:sc4snmp.IF_MIB.ifOutErrors": 0,
  "metric_name:sc4snmp.IF_MIB.ifOutOctets": 3942570709,
  "profiles": "TEST"
}
```

### Configure inventory

See [Inventory configuration](inventory.md) for the full field reference and instructions on how to apply changes.

# Discovery Configuration

The discovery feature automatically discovers SNMP-enabled devices within a given subnet. Based on the discovery results, a `discovery_devices.csv` is generated and can be used to configure polling.

Discovery supports IPv4 and IPv6 subnets, SNMP v1, v2c, and v3 devices, and basic grouping of devices using SNMP `sysDescr` from `SNMPv2-MIB` (OID `1.3.6.1.2.1.1.1.0`).

## Enable Discovery

/// tab | microk8s
Set `discovery.enabled` to `true` in `values.yaml`:

```yaml
discovery:
  enabled: true
```

To apply changes, run the upgrade command:

```shell
microk8s helm3 upgrade --install snmp -f values.yaml splunk-connect-for-snmp/splunk-connect-for-snmp --namespace=sc4snmp --create-namespace
```
///

/// tab | docker compose
Set `COMPOSE_PROFILES=discovery` in your `.env` file. This starts the `discovery` and `worker-discovery` containers:

```
COMPOSE_PROFILES=discovery
```

To apply changes, recreate the containers:

```shell
sudo docker compose up -d
```
///

## Configuration overview

/// tab | microk8s
All discovery settings are configured in the `discovery` section of `values.yaml`:

```yaml
discovery:
  enabled:
  logLevel:
  subnetDiscoveryConcurrency:
  ipv6Enabled:
  discoveryPath:
  usernameSecrets: []
  autodiscovery:
    discovery_key:
      frequency:
      delete_already_discovered:
      network_address:
      version:
      community:
      port:
      device_rules:
        - name:
          patterns:
          group:
```

### Example

```yaml
discovery:
  enabled: true
  logLevel: "INFO"
  subnetDiscoveryConcurrency: 10
  ipv6Enabled: true
  discoveryPath: "/home/user/sc4snmp"
  usernameSecrets:
    - sc4snmp-hlab-sha-aes

  autodiscovery:
    discovery_version2c:
      frequency: 86400
      delete_already_discovered: true
      network_address: 10.202.4.200/30
      version: "2c"
      community: "public"
      port: 161
      device_rules:
        - name: "Linux servers"
          patterns: "*linux*"
          group: "linux-group"

    discovery_version3:
      frequency: 43200
      delete_already_discovered: false
      network_address: 10.202.4.200/30
      version: "3"
      port: 161
      secret: sc4snmp-hlab-sha-aes
      security_engine: "80001f8880e761866965756b6800000000"
      device_rules:
        - name: "Windows servers"
          patterns: "*Windows*"
          group: "windows-group"
```
///

/// tab | docker compose
Discovery settings are split across two files:

- **`.env`** — general settings: log level, output path, SNMPv3 secrets toggle, and subnet discovery concurrency.
- **`discovery-config.yaml`** — autodiscovery tasks. Set `DISCOVERY_CONFIG_FILE_ABSOLUTE_PATH` in `.env` to the absolute path of this file.

```yaml
ipv6Enabled:
autodiscovery:
  discovery_key:
    frequency:
    delete_already_discovered:
    network_address:
    version:
    community:
    port:
    device_rules:
      - name:
        patterns:
        group:
```

### Example `discovery-config.yaml`:

```yaml
ipv6Enabled: true
autodiscovery:
  discovery_version2c:
    frequency: 86400
    delete_already_discovered: true
    network_address: 10.202.4.200/30
    version: "2c"
    community: "public"
    port: 161
    device_rules:
      - name: "Linux servers"
        patterns: "*linux*"
        group: "linux-group"

  discovery_version3:
    frequency: 43200
    delete_already_discovered: false
    network_address: 10.202.4.200/30
    version: "3"
    port: 161
    secret: sc4snmp-hlab-sha-aes
    security_engine: "80001f8880e761866965756b6800000000"
    device_rules:
      - name: "Windows servers"
        patterns: "*Windows*"
        group: "windows-group"
```
///

## Define log level

Allowed values: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`, `FATAL`. Default: `INFO`.

/// tab | microk8s
```yaml
discovery:
  logLevel: "INFO"
```
///

/// tab | docker compose
```
DISCOVERY_LOG_LEVEL=INFO
```
///

## Enable IPv6

Set `ipv6Enabled` to `true` to enable IPv6 subnet scanning.

/// tab | microk8s
```yaml
discovery:
  ipv6Enabled: true
```
///

/// tab | docker compose
In `discovery-config.yaml`:

```yaml
ipv6Enabled: true
```
///

!!! info
    If `ipv6Enabled` is `false`, then the task will not be created for discovery keys with an IPv6 network address.

## Define subnet discovery concurrency

Controls how many subnet IPs are checked concurrently inside one discovery task. Increase it to discover large subnets faster, or lower it to reduce SNMP traffic, memory usage, and load on the discovery worker.

/// tab | microk8s
```yaml
discovery:
  subnetDiscoveryConcurrency: 10
```
///

/// tab | docker compose
```
SUBNET_DISCOVERY_CONCURRENCY=10
```
///

!!! info
    This setting is separate from `worker.discovery.concurrency` in microk8s and `WORKER_DISCOVERY_CONCURRENCY` in docker compose. Those settings control Celery worker task concurrency.

## Define discovery path

Specifies the absolute path where the worker creates `discovery_devices.csv`. With `discoveryPath`, each Kubernetes worker node has its own backup. Replacement scans update the copy on the node that runs the scan.

To share one CSV backup across Kubernetes nodes, set `discovery.existingClaim` to the name of an existing ReadWriteMany PVC in the release namespace. The claim takes precedence over `discoveryPath`, and the worker continues to write `/app/discovery/discovery_devices.csv`. The claim's filesystem must allow the worker to write and atomically replace the file. Copy the existing CSV into the root of the claim before upgrading if you want to keep results that were recorded only in that file.

/// tab | microk8s
```yaml
discovery:
  discoveryPath: "/home/user/sc4snmp"
  # Set to a shared PVC name to use the claim instead of discoveryPath.
  existingClaim: ""
```
///

/// tab | docker compose
```
DISCOVERY_PATH=/your/local/folder/path
```
///

!!! info
    The path provided should have read-write permission for user and group `10001`.

## Define SNMPv3 secrets

/// tab | microk8s
The `usernameSecrets` key defines which Kubernetes Secret objects are used for SNMPv3 discovery. The value must be the name of a Secret object.

```yaml
discovery:
  usernameSecrets:
    - sc4snmp-homesecure-sha-aes
    - sc4snmp-homesecure-sha-des
```
///

/// tab | docker compose
Set `ENABLE_WORKER_DISCOVERY_SECRETS=true` in `.env` to enable SNMPv3 secrets for the discovery worker, and ensure your secrets are configured in `secrets.json`.

```
ENABLE_WORKER_DISCOVERY_SECRETS=true
```
///

For more information on how to define secrets, see [SNMPv3 Configuration](snmpv3.md).

## Configure discovery tasks

Discovery tasks are defined under the `autodiscovery` section. Each task can target a specific subnet with its own SNMP version, credentials, and grouping logic. The discovery key (task name) must start with a letter (not a number).

Each task supports the following fields:

| Field                       | Description                                                                                                           | Default | Required |
|-----------------------------|-----------------------------------------------------------------------------------------------------------------------|---------|----------|
| `frequency`                 | Time interval (in seconds) between each run of the discovery task. If set to less than 6 hours, 6 hours will be used. | `86400` | NO       |
| `delete_already_discovered` | Deletes entries from the previous run under the same discovery key before writing new ones.                           | `false` | NO       |
| `network_address`           | Subnet in CIDR notation to scan. Supports IPv4 or IPv6.                                                               |         | YES      |
| `port`                      | SNMP listening port.                                                                                                  | `161`   | NO       |
| `version`                   | SNMP version. Allowed values: `1`, `2c`, `3`.                                                                         | `2c`    | NO       |
| `community`                 | SNMP community string. Required when `version` is `1` or `2c`.                                                        |         | NO       |
| `secret`                    | Reference to the SNMPv3 secret to use for discovery. Required when `version` is `3`.                                  |         | NO       |
| `security_engine`           | SNMPv3 security engine ID. If not provided for version `3`, it will be autogenerated.                                 |         | NO       |

### Define delete_already_discovered

The `delete_already_discovered` flag controls retention for each discovery entry in MongoDB and the CSV backup.

- `true` replaces the entry's earlier results after a complete scan, even when every probe reports no match. A scan interrupted by a worker-side error or the scan deadline preserves the earlier results.
- `false` keeps the entry's earlier results and adds distinct confirmed sightings, including sightings from an incomplete scan. For example, a device that matches a different group appears in both rows. An identical row refreshes **Last seen** in MongoDB.

### Define device_rules

The `device_rules` section organizes discovered devices into logical groups based on pattern matching against their SNMP system description (`sysDescr`).

Each rule consists of:

- `name`: A label to identify the rule. Should be unique within the list.
- `patterns`: A wildcard pattern (supports `*`) matched against the `sysDescr` returned from SNMP.
- `group`: The name of the group to assign matched devices to.

```yaml
device_rules:
  - name: "Linux Devices"
    patterns: "*Linux*"
    group: "linux-group"
```

## Configure subnet discovery limits, timeouts, and retries

The discovery worker stops probing at 90% of its task timeout, leaving the remaining time to save results. A scan with slow or unresponsive devices can take approximately `ceil(candidate hosts / subnet discovery concurrency) × UDP timeout × (UDP retries + 1)` seconds before processing overhead. Split large subnets into smaller entries or adjust worker settings if the estimate exceeds the probe time budget.

/// tab | microk8s
```yaml
discovery:
  subnetDiscoveryConcurrency: 10

worker:
  discovery:
    taskTimeout: 2400
  udpConnectionTimeout: 3
  udpConnectionRetries: 5
```
///

/// tab | docker compose
```
WORKER_DISCOVERY_TASK_TIMEOUT=2400
SUBNET_DISCOVERY_CONCURRENCY=10
UDP_CONNECTION_TIMEOUT=3
UDP_CONNECTION_RETRIES=5
```
///

| Field | microk8s | docker compose | Description | Default |
|-------|----------|----------------|-------------|---------|
| Subnet discovery concurrency | `discovery.subnetDiscoveryConcurrency` | `SUBNET_DISCOVERY_CONCURRENCY` | Number of subnet IPs checked concurrently inside one discovery task. This controls per-task subnet discovery, not Celery worker task concurrency. | `10` |
| Task timeout | `worker.discovery.taskTimeout` | `WORKER_DISCOVERY_TASK_TIMEOUT` | Maximum execution time in seconds for a discovery task. The probe deadline is 90% of this value. | `2400` |
| UDP timeout | `worker.udpConnectionTimeout` | `UDP_CONNECTION_TIMEOUT` | Timeout in seconds for each SNMP request. Increase for high-latency networks. | `3` |
| UDP retries | `worker.udpConnectionRetries` | `UDP_CONNECTION_RETRIES` | Number of times a request is retried if there is no response. | `5` |

## Troubleshooting

For common issues such as permission errors, tasks exceeding the time limit, or no output in `discovery_devices.csv`, see [Discovery issues](../troubleshooting/discovery-issues.md).

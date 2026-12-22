# Changelog

## Unreleased

### Changed
- **UI proxy**
  - `UI.frontEnd.serviceType` and `UI.backEnd.serviceType` to choose the Kubernetes Service type of the UI, and `UI.frontEnd.trustedProxyCIDRs` to run the UI behind a reverse proxy while keeping per-client login rate limiting. See [Running the GUI behind a reverse 
  proxy](docs/microk8s/gui/enable-gui.md#running-the-gui-behind-a-reverse-proxy).
  - `UI.backEnd.trustedProxyCIDRs`: the backend trusts `X-Forwarded-For` only from callers inside these ranges (the frontend pods), so login rate limiting stays per client for any backend Service type and cannot be spoofed by callers outside them.
  - Optional `UI.backEnd.networkPolicy.enabled` creates a NetworkPolicy that allows ingress to the UI backend only from the UI frontend pods (requires a network plugin that enforces NetworkPolicy and `UI.backEnd.serviceType: ClusterIP`).
  - Inventory job now takes its log level from `poller.logLevel` instead of `scheduler.logLevel`, defaulting to `INFO`.
  - The UI frontend is now served by nginx instead of the webpack development server, and the browser reaches the backend through the frontend under `/api`. `UI.backEnd.serviceType` defaults to `ClusterIP`, so the backend NodePort (`30002`) is no longer exposed unless `serviceType: NodePort` is set. Remove any manual patches that override the frontend container command or edit files inside the frontend pod.
- The MIB server is now sourced from [`splunk/mibs`](https://github.com/splunk/mibs) instead of `pysnmp/mibs`.
- Add minimal polling frequency for profiles. Automatically set polling profile frequencies below 5 seconds to 5 seconds.
- **Discovery page**
  - Seed UI-managed Discovery from YAML and store it in MongoDB. Disabling the UI clears its Discovery configuration and returns to YAML.
  - Run a separate Discovery job when applying Discovery changes from the UI.
  - Save discovered devices and last-seen timestamps in MongoDB alongside the CSV backup.
  - Share the CSV backup across Kubernetes workers with `discovery.existingClaim`.
  - Document Discovery setup and Inventory import in the [Discovery GUI guide](docs/microk8s/gui/discovery-gui.md).

### Fixed
- Raise the minimum PySNMP version to 7.1.34 so SNMP engines can start after the signed 32-bit Unix timestamp limit.
- A value whose SNMP type differs from the type declared in its MIB no longer drops the whole poll. When `prettyPrint()` fails, the raw value is used and a warning with the OID, class, tag set and raw value is logged.
- Validate Discovery ports as integers from 1 to 65535.
- **Discovery page**
  - Use the configuration captured at Apply time for queued Discovery jobs.
  - Apply Discovery defaults when seeding the UI from YAML.
  - Reserve time to save scan results and keep prior results after incomplete replacement scans.
  - Recognize IPv6 literals as Inventory hosts and honor inherited group ports.
  - Schedule standalone replacements when a group is removed in the same Inventory Apply.

## [1.18.1]

### Changed
- Inventory job now takes its log level from `poller.logLevel` instead of `scheduler.logLevel`, defaulting to `INFO`.

### Fixed
- Downgrade and pin PySMI to 1.6.3 to restore compatibility with MIBs containing enumeration labels with underscores, which PySMI 2.0.0 fails to parse.

## [1.18.0]

### Changed
- **Python and PySNMP modernization**
  - Require Python 3.13 across the application, containers, CI, and development tooling, and replace the legacy `pysnmplib` stack with Lextudio `pysnmp` 7.1.29, `pyasn1` 0.6, `pysmi` 2.0, and `pysnmpcrypto`.
  - Migrate polling, walking, discovery, authentication, MIB resolution, and trap reception to the asyncio with SNMP engines scoped and cleaned up per event loop.
  - Add `multi_bulk_walk_cmd` to walk multiple OID subtrees concurrently while tracking each subtree independently.
  - Add configurable concurrent subnet scanning through `discovery.subnetDiscoveryConcurrency` and `SUBNET_DISCOVERY_CONCURRENCY`.
  - Add configurable container user naming through `deploymentUser` and `DEPLOYMENT_USER`.
- Add WORKER_POLLER_TASK_TIMEOUT for poller worker and move CELERY_TASK_TIMEOUT for discovery to it worker section with rename to WORKER_DISCOVERY_TASK_TIMEOUT.

### Fixed
- Fix misleading ASN.1 errors generated when processing valid SNMPv1/v2c traps.
- Add `TimeStamp`, `TimeInterval`, `TestAndIncr`, and `ZeroBasedCounter32` as metrics types.
- Fix the discovery job deleting all walk and poll schedules on every run. When `CHAIN_OF_TASKS_EXPIRY_TIME` changes, the inventory and discovery jobs now only reset their own schedules.
- Fix MongoDB client leaks in Celery workers that made worker memory and MongoDB connection counts grow over time.
- Fix devices with a missing walk schedule getting stuck in a permanent restart-detection loop. Missing or failing walk is logged instead of crashing enrichment.
- Fix the inventory job launched by the UI's "Apply changes" using a different `CHAIN_OF_TASKS_EXPIRY_TIME` than the one launched by `helm upgrade`.
- Fix the inventory loader crashing entirely when a single RedBeat schedule is missing its definition in Redis. The malformed entry is now skipped and logged, so inventory, profile, and group changes are no longer blocked by it, and the existing self-heal recreates the skipped schedule on the next loader run.
- Fix `worker.x.maxMemoryPerChild` rendering in scientific notation (e.g. `1.5e+06` instead of `1500000`) when set to a large value, which silently disabled `--max-memory-per-child` for that worker.

## [1.17.1]

### Changed
- Add `mongodb.replicationAuthTransition.transitionTimeout` to configure the authentication-transition deadline, which defaults to one replica initialization timeout per MongoDB member.
- Add configurable IPv6 listener support for Redis, MongoDB, and the MIB server with `redis.ipv6Enabled`, `mongodb.ipv6Enabled`, and `mibserver.ipv6Enabled`.
- Extend the existing Docker Compose `IPv6_ENABLED` option to configure MongoDB and MIB server listeners.
- Provided `MAX_MEMORY_PER_CHILD` / `maxMemoryPerChild` setting to celery workers.
- Provided configurable options to control the docker logging: `DOCKER_LOG_DRIVER`, `DOCKER_LOG_MAX_SIZE`, `DOCKER_LOG_MAX_FILE`, `DOCKER_LOG_COMPRESS` to prevent the disk usage growth

### Fixed
- **MongoDB Authentication Improvements**
  - Preserve the chart-managed MongoDB replica key across Helm upgrades and remove the unused option for an external replica-key Secret.
  - Support enabling authentication on an existing MongoDB replica set with MongoDB's `transitionToAuth` compatibility mode, ordered member replacement, resumable phases, and verification of MongoDB members and SC4SNMP clients.
- Revalidates the Mongo-backed MIB index cache whenever a trap or poller worker starts/restart.
- Preserve unresolved trap varbind fields during custom translation processing, preventing processing failures and errors
- Harden the security context for kubernetes templates
- Fix schedules not resuming for unchanged inventory records after Redis/RedBeat is reset while MongoDB data is preserved
- Prevent duplicate profiles when merging varbind mappings to avoid mappings growing unnecessarily large

## [1.17.0]

### Changed
- add authorisation for UI
- add MAX_TASKS_PER_CHILD setting to celery workers
- **Trap Handling Improvements**
  - Unresolved trap varbinds forwarding: Raw OID-value pairs that fail MIB translation can now be forwarded to Splunk under sc4snmp::unresolved instead of being silently dropped. Opt-in via
  INCLUDE_UNRESOLVED_TRAP_VARBINDS=true / worker.trap.enableIncludeUnresolvedVarbinds
  - Trap varbind decode limit: Added MAX_TRAP_VARBINDS_TO_DECODE / traps.maxVarbindsToDecode to cap varbinds processed per trap (default: 0 = unlimited)
  - Improved MIB resolution for traps: Complete overhaul — table instance OIDs, ASN.1 value coercion, placeholder symbol re-resolution, retry loops for async MIB loads, and enterprise OID preloading
- **Autodiscovery**: Automatic detection of SNMP-enabled devices within subnets
  - New `discovery` service and `worker-discovery` worker handle subnet scanning and CSV output
  - Discovery tasks configured via `discovery-config.yaml` (Kubernetes) or docker-compose profile `discovery`
  - Supports SNMPv1/v2c/v3, IPv6 subnets, device rules (regex group matching), and periodic scheduling
  - New Helm values: `discovery.*`, `worker.discovery.*`, `worker.udpConnectionRetries`
  - New docker-compose env vars: `COMPOSE_PROFILES=discovery`, `DISCOVERY_PATH`, `WORKER_DISCOVERY_*`
  
### Fixed
- prevent MongoDB 8.x SIGSEGV on Linux kernel >= 6.19 by defaulting `GLIBC_TUNABLES=glibc.pthread.rseq=1` on the mongo container.

## [1.16.0]

### Changed
- improve the documentation
- add max_oid_to_process configuration per device
- **MongoDB Migration**: Replaced Bitnami MongoDB chart dependency with custom Kubernetes manifests
  - Removed `bitnami/mongodb` chart dependency from `Chart.yaml`
  - Added standalone MongoDB StatefulSet template
  - Added HA/replication MongoDB StatefulSet
  - Added secret to authenticate to MongoDB
  - Updated to official `mongo:8.2.2` image (previously Bitnami-patched image)
- **Offline installation**: Updated `create_packages.sh` to pull MongoDB-related images and Redis for air-gapped environments

### Fixed
- fix reusing the snmp engine for snmpv3 calls
- fix out of range error for varbinds without tuple index
- fix missing engine discovery id in traps docker_compose.yaml

## [1.15.0]

### Changed
- **Kubernetes Labels Unification**: Standardized labels across all SC4SNMP components
  - Applied standard Kubernetes label scheme: `app.kubernetes.io/name`, `app.kubernetes.io/instance`, `app.kubernetes.io/component`, `app.kubernetes.io/managed-by`
  - Enables consistent pod filtering and querying across SC4SNMP components (trap, scheduler, worker-poller, worker-sender, worker-trap, redis, mongodb)
  - Subcharts (mibserver, mongodb) maintain their own chart names
- add support for providing token as a secret in both kubernetes and docker compose deployments, add support for vault in kubernetes
- add support for local MIB files in docker compose deployment
- add support for Redis HA with Sentinel integration
- **Redis Migration**: Replaced Bitnami Redis chart with custom Kubernetes manifests
  - Updated to official Redis image version 8.2.2 (addresses security vulnerabilities)
  - Added authentication support (password or Kubernetes Secret)
  - Implemented automatic data migration from Bitnami deployments (PVC reuse)
  - Enabled AOF persistence by default for data durability
- add CounterBasedGauge64 and ZeroBasedCounter64 as metrics types
- manage snmpv3 secrets for docker compose from docker entrypoint
- **Engine Id discovery**: Add engine id discovery for traps
  - Discover engine id from incoming traps
  - Store engine id in mongoDB

### Fixed
- fix problem with service rendering when `traps.service.usemetallb` is set to false
- fix setting snmpv3 to be able to set secret without privProtocol and privKey
- fix add error handling for inventory.csv misconfigured as dir

## [1.14.1]
- update mongodb volumePermission image repository to `bitnamileagcy`

## [1.14.0]
- change bulkWalk `nonRepeater` to 0 and allow user to set `MAX_REPETITIONS` to achieve better polling performance
- update bitnami image repository to `bitnamileagcy`

## [1.13.0]

### Changed
- implemented mTLS for Splunk 10
- update default microk8s to 1.33
- introduce `splunkMetricNameHyphenToUnderscore` parameter to make metric names follow Splunk schema
- change default walk to get only SNMPv2-MIB
- add `disableMongoDebugLogging` parameter to disable extensive pymnogo logs while `logLevel` is set to `DEBUG`
- add `includeSecurityContextId` parameter to control whether to add the `context_engine_id` field to v3 trap events

### Fixed
- fix text SNMP values with numbers and 'E' being interpreted as scientific notation
- added missing `ipv6Enabled` flag in poller


## [1.12.3]

### Changed
- change redis service name workers call from redis-headless to redis-master
- migrate MongoDB subchart to 15.6.26
- update MongoDB docker image to 7.0.14 for SC4SNMP docker installation

### Fixed
- Ensured `.Values.secret.name` is used during secret creation to prevent mismatched secret references in deployments
- lack of `externalTrafficPolicy` in `values.schema.json`
- update `mibserver` to 1.15.21 to fix problems with rendering pvc in case of local mibs compilation


## [1.12.2]

### Changed
- add IF-MIB.ifOperStatus to baseIF profile
- allow to set subnets for docker network configuration from .env file
- update ipv4 and ipv6 traps to be sent on the same port

### Fixed
- add communities for v1 traps
- add nodeSelector to worker chart
- upgrade base docker image
- dns resolution if only ipv4 is used
- fix CVEs on docker image

## [1.12.1]

### Changed
- general refactor of documentation
- merge docker compose files into one

### Fixed
- dns resolution for ipv6

## [1.12.0]

### Changed
- add metrics dashboard
- add support for IPv6 polling and traps for kubernetes deployment
- add support for IPv6 polling and traps for docker deployment
- add nodeSelector and podAntiAffinity to sim chart
- add support for new IP format in dashboard

## [1.11.0]

### Changed
- add docker compose deployment
- update default microk8s to 1.30
- change group and user ID in Docker image to 10001:10001
- create and/or change ownership of /tmp and /.pysnmp to 10001:10001 in Dockerfile
- while mounting volumes in docker compose explicitly mount them as read only or read write
- added `values.yaml` schema validation using `values.schema.json`
- released beta version of improved polling performance
- added `yamllint` validation for the `values.yaml` formatting
- added "in code" validation of groups and profiles
- added logs configuration to docker compose deployment
- add support for different security level in snmp v3

### Fixed
- fixed a bug with configuration from values.yaml not being transferred to the UI while migrating to SC4SNMP-UI

## [1.10.0]

### Changed
- add sc4snmp ui
- add reverse dns lookup in traps
- upgrade chart dependencies: redis to ~18.5.0, mibserver to 1.15.7
- add beta support for docker-compose deployment
- add log messages for invalid traps configuration
- review and update of documentation

### Fixed
- error handling to be more precise

## [1.9.3]

### Changed
- add regex and option to negate conditional profiles search
- downgrade of some log messages from warning to info
- upgrade of pymongo to v4
- make max walk retries configurable and decrease it from 50 to 5 by default to not waste time and resources on 
continuously ask devices that does not respond

### Fixed
- empty profile name when MIB family name and a polled varbind differs
- stop mib search on vendor if oid is for enterprise tree

## [1.9.2]

### Changed
- add option to enable liveness and readiness probes on workers

## [1.9.1]

### Changed
- add option to configure sourcetype for traps and polling events
- integration tests moved from AWS to github-actions

### Fixed
- missing mongodb's persistence and trap's loadBalancerIp in values.yaml file
- securityEngineId set from inventory.csv

## [1.9.0]

### Changed
- add possibility to poll compound indexes (more than one value, ex. `['IP-MIB', 'ipAddressStatus', 'ipv4', '172.31.27.144']`)
- add option to automatically poll SNMP objects based on provided conditions with conditional profiles
- remove IF-MIB from the scope of the default small walk

### Fixed
- possibility to use hostname instead of the bare ip address in polling
- getting rid off `An error of SNMP isWalk=False for a host 54.91.99.113 occurred: tooBig at ?` with limiting maximum 
number of varBinds polled at once `maxOidToProcess`

## [1.8.6]

### Changed

- update mibserver to 1.15.0 and document how to use local MIBs feature
- update mibserver to 1.15.1 to allow local MIB compilation in offline environment

### Fixed

- fix metrics enrichment issue - context were overwritten in some cases in the MongoDB, and the results looked not coherent

## [1.8.5]

### Changed

- delete lookup chart functionality as it wasn't working with older versions of Kubernetes
- add NodePort option for trap service to make using SC4SNMP in multinode easier
- appending OID metrics index on demand
- update mibserver to 1.14.10
- upgrade versions of charts: MongoDB to 12.1.31, Redis to 17.3.18
- add migration for MongoDB chart (setFeatureCompatibilityVersion and recreate as an updateStartegy)

### Fixed

- fix wrongly mounted usernameSecrets 

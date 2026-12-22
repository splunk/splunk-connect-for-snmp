# Discovery

## Purpose
The SNMP Discovery feature in Splunk Connect for SNMP provides an automated way to identify SNMP-enabled devices within user-specified subnets. Instead of manually scanning networks or maintaining a static list of devices, users can now use this feature to generate an up-to-date list of IP addresses where SNMP is actively running.

!!! info
    Review discovered devices and add them to Inventory from the [Discovery GUI](./microk8s/gui/discovery-gui.md). You can also use the CSV backup to update your SNMP polling configuration manually.


### This feature is useful when:
- Visibility into which devices in the network have SNMP enabled is required.
- A fast way to generate a list of devices for which further monitoring is needed.

## How It Works
The discovery process consists of two main steps:

### 1. List devices
To begin, the system identifies all the devices within the defined subnet.

### 2. SNMP Probing
Once the list of devices is identified:

- The system sends SNMP requests to each device using the credentials specified in the configuration (e.g., community strings or SNMPv3 secrets).
- If the device responds successfully to an SNMP poll, the IP is considered SNMP-enabled.
- The discovery worker saves successfully discovered devices to MongoDB and to the CSV backup.

This output can later be used by the user to configure polling.

### Multi-Subnet Support
Multiple discovery jobs can be configured to run independently for different subnets. Each job can have its frequency, SNMP version, credentials, and grouping logic. This makes it easy to scan different parts of your network separately.

## Output Format

In SC4SNMP UI, open **Discovery** and select **Discovered devices**. Filter the results by discovery entry. **Last seen** records the latest scan that found the same combination of device and scan details.

MongoDB stores confirmed sightings from scans run after the worker is upgraded. Earlier results from your existing CSV remain available in that file. Saved device results remain available after their discovery entry is deleted. The [retention setting](./configuration/discovery-configuration.md#define-delete_already_discovered) controls whether a new scan replaces or adds to its entry's results.

Discovery also writes `discovery_devices.csv`. The CSV lists the discovery name, subnet, IP address, port, SNMP version, group, Secret name, and community. On Kubernetes, `discoveryPath` keeps a separate backup on each worker node. Set [`discovery.existingClaim`](./configuration/discovery-configuration.md#define-discovery-path) to share one backup across nodes. MongoDB provides a single view of results from all workers.

Example:

```csv
key,subnet,ip,port,version,group,secret,community
discovery_version2c,10.202.4.200/30,10.202.4.202,161,2c,linux-group,,public
```

!!! info
    This file serves as a reference and does not automatically update any active polling configuration. Users are expected to manually review and incorporate this list into their SNMP polling setup as needed.


## Configuration
To configure and run SNMP Autodiscovery, refer to [Discovery configuration](./configuration/discovery-configuration.md).

# Configuring discovery in GUI

Use the **Discovery** tab to schedule SNMP scans, review discovered devices, and add selected devices to Inventory for polling.

## Before you begin

- Enable the GUI with `UI.enable: true` and Discovery with `discovery.enabled: true` in your Helm values. Configure writable storage for the Discovery CSV backup. [Enable GUI](enable-gui.md), [Discovery storage](../../configuration/discovery-configuration.md#define-discovery-path)
- For SNMPv3 scans, create the Kubernetes Secret and list its name in `discovery.usernameSecrets`. For IPv6 scans, set `discovery.ipv6Enabled: true`. [Discovery configuration](../../configuration/discovery-configuration.md)

## Add a discovery entry

Open **Discovery**, select **Discovery entries**, and click **Add network**. Each entry defines one subnet, the credentials to use, and how often to scan it.

![Discovery entries](../../images/ui_docs/discovery/discovery_entries.png){ style="border:2px solid" }

| Field | What to enter |
| --- | --- |
| **Name** | A unique name that starts with a character other than a digit. Use a name without whitespace or semicolons. |
| **Network address** | An IPv4 or IPv6 CIDR, such as `192.0.2.0/28` or `2001:db8::/120`. Include the prefix length. Use `/32` for a single IPv4 address or `/128` for a single IPv6 address. |
| **SNMP version** | `1`, `2c` (the default), or `3`. |
| **Port** | A decimal integer from 1 to 65535. Leave blank to use 161. |
| **Community** | For SNMPv1 or SNMPv2c, a community string containing ASCII letters, digits, dots, underscores, hyphens, spaces, or tabs. Enter at least one character other than whitespace. |
| **Secret** | For SNMPv3, the name of a Kubernetes Secret listed in `discovery.usernameSecrets`. |
| **Security engine** | Optional SNMPv3 engine ID with 10 to 64 hexadecimal characters. Leave blank to detect it during the scan. |
| **Frequency (seconds)** | A whole number of at least 21600 (6 hours). The form starts at 86400 (24 hours). |
| **Delete already discovered** | **No** (the default) keeps the entry's previous results and adds new sightings. **Yes** replaces the entry's results after a complete scan. If the scan is incomplete, the previous results remain available. |

![Add network form](../../images/ui_docs/discovery/add_network.png){ style="border:2px solid" }

### Assign discovered devices to groups

To classify devices by their SNMP system description (`sysDescr`), click **Add rule** and enter a rule name, a wildcard pattern such as `*Cisco*`, and a group name. Select an existing group or type its name. Use the arrows to reorder rules.

Discovery checks the rules from top to bottom and uses the first case-insensitive match. Devices that match no rule get `default_group`. The group in a Discovery result can be used when adding the device to Inventory. [Device rules](../../configuration/discovery-configuration.md#define-device_rules)

### Save and apply

1. Click **Add** to save the entry as a draft.
2. Click **Apply changes** on the **Discovery** tab to submit the scan configuration. If a previous Discovery configuration job is still present, the update can be queued.
3. Open **Discovered devices** after the scan runs to see its results.

## Edit or delete a discovery entry

In **Discovery entries**, click the pencil icon in a row to edit the entry. Update its fields and click **Save**. The name stays fixed. To delete an entry, click the trash icon and confirm with **Delete**.

Click **Apply changes** on the **Discovery** tab to submit these changes. Deleting an entry removes its scan schedule once applied. Its saved device results remain available.

## Review discovered devices

Open **Discovery → Discovered devices**. Select **All** in the **Entry** filter to see results across entries, or select an entry to see its results. **Last seen** shows when Discovery last recorded that sighting. If the view was open during a scan, reload the page to see the latest results.

Select **Hide devices already in Inventory** to show devices that can be added. A device is already configured when its IP address and port match an Inventory host or an active Inventory group member.

![Discovered devices and Inventory controls](../../images/ui_docs/discovery/discovered_devices.png){ style="border:2px solid" }

## Add discovered devices to Inventory

Configure `poller.inventory` in your Helm values before applying Inventory changes. For SNMPv3 devices, list the Secrets in `poller.usernameSecrets`. For IPv6 devices, set `poller.ipv6Enabled: true`. [Inventory configuration](../../configuration/inventory.md)

1. Select the devices to add using the row checkboxes, then click **Add to Inventory**. Select devices one page at a time. Changing the page, page size, or filters clears your selection.
2. In **Add discovered devices to Inventory**, choose a destination and review the **Add as** column for each device.

    - **Add as individual hosts** creates a separate Inventory host for each selected device.
   ![Inventory destination and device preview](../../images/ui_docs/discovery/add_to_inventory_preview.png){ style="border:2px solid" }
    - **Use matched groups where active** adds each device to its matched group if the group exists in **Groups** and is present in **Inventory** without a pending removal. Devices in `default_group` or without an active matched group are added as individual hosts. This option is available when at least one selected device has an active matched group.
    ![Inventory destination and device preview](../../images/ui_docs/discovery/add_to_inventory_group.png){ style="border:2px solid" }
3. For individual hosts, review the polling settings. The same settings apply to all individual hosts in the selection. Group members use their group's polling settings.

    | Field | What to enter |
    | --- | --- |
    | **Walk Interval (s)** | An integer from 1800 to 604800 seconds. The default is 1800 seconds. |
    | **Max OID to process** | A positive integer, or leave blank to use the connector default. |
    | **Profiles** | Select existing profiles if the hosts need them. |
    | **Smart Profiles enabled** | Select to enable Smart Profiles for the hosts. |

    The import uses the IP address, port, SNMP version, and credentials from each result. For SNMPv3 devices, Inventory detects the engine ID during polling.

4. Click **Add devices**. Review the **Status** and **Details** columns to see which devices were added, skipped, or failed. If two results for the same IP address and port conflict, select the result you want to use and retry.

    ![Per-device import results](../../images/ui_docs/discovery/add_to_inventory_results.png){ style="border:2px solid" }

5. Click **Go to Inventory** to review the additions, then click **Apply changes** on the **Inventory** tab to start polling them. Until you apply the Inventory changes, the additions are drafts. [Configuring Inventory](inventory-gui.md)

## Restore configuration

Select **Restore configuration**, then confirm with **Restore**. The GUI loads the available saved section files for Discovery, Profiles, Groups, and Inventory into their respective drafts. This replaces pending edits for sections that have a saved file. Restore reads the saved files in `UI.valuesFileDirectory`, including `sc4snmp_ui_discovery_autodiscovery.yaml` for Discovery.

![Restore configuration confirmation](../../images/ui_docs/discovery/restore_configuration.png){ style="border:2px solid" }

Review the restored drafts. Click **Apply changes** on **Discovery** to submit the restored scan configuration, and on **Inventory** to submit the restored polling configuration, including Groups and Profiles. [Apply changes and Restore](apply-changes.md)

When the GUI first loads Discovery configuration, it imports `discovery.autodiscovery` from the deployment. Once Discovery is managed in the GUI, use the GUI or restore a saved section file to update the entries. Later edits to `discovery.autodiscovery` in Helm values or the ConfigMap are ignored.

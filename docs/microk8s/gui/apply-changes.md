# Apply changes


In order to apply changes from the GUI to the core SC4SNMP, press the `Apply changes` button. Update can be made minimum 5 minutes
after the previous one was applied. If the `Apply changes` button is clicked earlier, new update will be scheduled automatically 
and the following message with ETA will be displayed:


![ETA](../../images/ui_docs/apply_changes/update_time.png){ style="border:2px solid; width:500px; height:auto" }


Scheduled update triggers new kubernetes job `job/snmp-splunk-connect-for-snmp-inventory`. If the ETA elapsed and the 
previous `job/snmp-splunk-connect-for-snmp-inventory` is still present in the `sc4snmp` kubernetes namespace,
creation of the new job will be retried 10 times. If `Apply changes` is clicked during retries, the following message
will be displayed:


![Retries](../../images/ui_docs/apply_changes/retries.png){ style="border:2px solid; width:500px; height:auto" }

## Restore configuration

![Restore configuration](../../images/ui_docs/apply_changes/restore_configuration.png){ style="border:2px solid" }

Select **Restore configuration**, next to **Apply changes**, to load the available saved section files for Profiles, Groups, Inventory, and Discovery from `UI.valuesFileDirectory`. Restore replaces the editable configuration for each section that has a saved file.

![Restore configuration window](../../images/ui_docs/apply_changes/restore_configuration_window.png){ style="border:2px solid; width:500px; height:auto" }

Confirm with **Restore** and review the restored drafts. Select **Apply changes** on **Inventory** to submit the Inventory, Groups, and Profiles configuration. Select **Apply changes** on **Discovery** to submit the Discovery configuration.

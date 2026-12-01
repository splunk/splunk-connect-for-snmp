# Upgrading SC4SNMP

See the following to update SC4SNMP.

!!! warning     
    Upgrading SC4SNMP from version `1.12.2` to `1.12.3` includes MongoDB upgrade. In case of any issues refer to [this instruction](../troubleshooting/general-issues.md#upgrading-sc4snmp-from-1122-to-1123).

!!! warning
    Changing `mongodb.auth.rootPassword` (or the root-password Secret) and running `helm upgrade`
    does **not** change the password stored inside an already-initialized MongoDB database. See
    [Rotating the MongoDB password](configuration/mongo-configuration.md#rotating-the-mongodb-password)
    for the correct procedure before upgrading with a changed password.

!!! note
    If the upgrade changes `mongodb.auth.enabled` from `false` to `true` in replication mode, follow [Enable authentication on an existing replica set](configuration/mongo-configuration.md#enable-authentication-on-an-existing-replica-set) before running the upgrade.

!!! warning
    Changing `mongodb.auth.enabled` from `true` to `false` in replication mode can leave the MongoDB members without a valid replica-set configuration. If MongoDB cannot elect a PRIMARY after the rollout, follow [Recover the replica set after disabling authentication](configuration/mongo-configuration.md#recover-the-replica-set-after-disabling-authentication).

Before upgrading to a release with polling jitter, check the [MongoDB schema requirement](../configuration/poller-configuration.md#requirements-for-polling-jitter) and follow the [rolling upgrade sequence](../configuration/poller-configuration.md#upgrade-from-a-release-without-polling-jitter).

Before rolling back to a release without polling jitter, disable jitter. Confirm it is off for all schedules and let pending and running polling work finish before rolling back.

## Upgrade to the latest version

To upgrade SC4SNMP to the latest version, simply run the following command:

```yaml
microk8s helm3 repo update
```

Afterwards, run:

```yaml
microk8s helm3 upgrade --install snmp -f values.yaml splunk-connect-for-snmp/splunk-connect-for-snmp --namespace=sc4snmp --create-namespace
```

SC4SNMP will be upgraded to the newest version. You can see the latest version after running the following command:
```yaml
microk8s helm3 search repo snmp
```

The following should be the output:

```
NAME                                           	CHART VERSION	APP VERSION	DESCRIPTION                           
splunk-connect-for-snmp/splunk-connect-for-snmp	1.6.2        	1.6.2      	A Helm chart for SNMP Connect for SNMP
```

In this case, the latest version is `1.6.2` and it will be installed after running the `helm3 upgrade` command.


## Upgrade to a specific version

Alternatively, you can install one of the previous versions, or a development one. You can list all the previous versions using:

```yaml
microk8s helm3 search repo snmp --versions
```

And all the development versions using:

```yaml
microk8s helm3 search repo snmp --devel
```

To upgrade your SC4SNMP instance to any of the listed versions, run `helm3 upgrade` with the `--version` flag:


```yaml
microk8s helm3 upgrade --install snmp -f values.yaml splunk-connect-for-snmp/splunk-connect-for-snmp --namespace=sc4snmp --create-namespace --version <VERSION>
```

See the following example:

```yaml
microk8s helm3 upgrade --install snmp -f values.yaml splunk-connect-for-snmp/splunk-connect-for-snmp --namespace=sc4snmp --create-namespace --version 1.6.3-beta.13
```

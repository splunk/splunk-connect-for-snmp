import asyncio
import copy
import fnmatch
import ipaddress
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass

from celery import Task
from celery.utils.log import get_task_logger
from filelock import FileLock
from pymongo.errors import PyMongoError
from pysnmp.hlapi.v3arch.asyncio import (
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    get_cmd,
)
from pysnmp.proto import errind
from redbeat.schedulers import get_redis

from splunk_connect_for_snmp.common.common import get_mongo_client
from splunk_connect_for_snmp.common.csv_record_manager import CSVRecordManager
from splunk_connect_for_snmp.common.discovery_record import DiscoveryRecord
from splunk_connect_for_snmp.discovery.exceptions import DiscoveryError
from splunk_connect_for_snmp.discovery.results import store_discovered_devices
from splunk_connect_for_snmp.snmp.auth import get_discovery_auth, setup_transport_target

logger = get_task_logger(__name__)

DISCOVERY_FOLDER_PATH = os.getenv("DISCOVERY_FOLDER_PATH", "/app/discovery")
DISCOVERY_CSV_PATH = os.path.join(DISCOVERY_FOLDER_PATH, "discovery_devices.csv")
DISCOVERY_LOCK_PATH = os.path.join(DISCOVERY_FOLDER_PATH, "discovery_devices.lock")
SUBNET_DISCOVERY_CONCURRENCY = int(os.getenv("SUBNET_DISCOVERY_CONCURRENCY", 10))
DEFAULT_GROUP_NAME = "default_group"
MONGO_DB = os.getenv("MONGO_DB", "sc4snmp")
DEFAULT_TASK_TIMEOUT = 2400
SCAN_TIME_FRACTION = 0.9

# PySNMP also returns SNMPv3 REPORT PDUs as typed error indications.
# These are completed probes that found no matching device for this entry.
NO_MATCH_INDICATIONS = (
    errind.RequestTimedOut,
    errind.UnsupportedSecurityLevel,
    errind.NotInTimeWindow,
    errind.UnknownUserName,
    errind.UnknownEngineID,
    errind.WrongDigest,
    errind.DecryptionError,
    errind.ReportPduReceived,
)


@dataclass(frozen=True)
class ScanOutcome:
    devices: list[dict]
    failed_probes: int = 0
    deadline_reached: bool = False


class Discovery(Task):
    @staticmethod
    def close_snmp_engine(snmp_engine: SnmpEngine):
        """Release transport resources held by a discovery SNMP engine."""
        try:
            snmp_engine.close_dispatcher()
        except Exception as e:
            logger.debug(f"Error while closing discovery SNMP engine: {e}")

    def find_device_group(self, varbinds, device_rules) -> str:
        """
        Find the device group based on varbind's value matching rules.

        :param varbinds: SNMP varbinds.
        :param device_rules: List of rules with patterns and groups

        :returns: Group name (defaults to DEFAULT_GROUP_NAME if no match)
        """
        device_rules_errors = []  # type: ignore
        if not isinstance(device_rules, list):
            return DEFAULT_GROUP_NAME

        value = varbinds[0][1].prettyPrint()

        for device_rule in device_rules:
            try:
                pattern = device_rule.get("patterns")
                if not pattern:
                    continue

                regex_pattern = fnmatch.translate(pattern)
                if re.search(regex_pattern, value, re.IGNORECASE):
                    group_name = device_rule.get("group", DEFAULT_GROUP_NAME)
                    if device_rules_errors:
                        logger.warning(
                            f"Invalid device rules found for: {device_rules_errors} and continue with {group_name}"
                        )
                    return group_name
            except Exception as e:
                device_rules_errors.append(
                    {"device_rule": device_rule, "error": str(e)}
                )
                continue

        if device_rules_errors:
            logger.warning(
                f"Invalid device rules found: {device_rules_errors} and continue with {DEFAULT_GROUP_NAME}"
            )

        return DEFAULT_GROUP_NAME

    async def check_snmp_device(
        self,
        ip: str,
        discovery_record: DiscoveryRecord,
        snmp_engine: SnmpEngine,
    ) -> dict | None:
        """
        Check if an SNMP device responds at the given IP.
        :param ip: IP address of target device.
        :param discovery_record: A Discovery Record object.
        :param snmp_engine: SNMP engine to use for this check.

        :return: A dictionary containing discovery_record with group_name.
        """
        discovery_record.address = ip
        transport_target = await setup_transport_target(discovery_record)
        auth_data = await get_discovery_auth(logger, discovery_record, snmp_engine)

        error_indication, error_status, error_index, var_binds = await get_cmd(
            snmp_engine,
            auth_data,
            transport_target,
            ContextData(),
            ObjectType(ObjectIdentity("SNMPv2-MIB", "sysDescr", 0)),
        )

        if error_indication:
            if not isinstance(error_indication, NO_MATCH_INDICATIONS):
                raise error_indication
            logger.debug(
                "No matching SNMP response from %s (%s)",
                ip,
                type(error_indication).__name__,
            )
            return None

        if error_status != 0:
            logger.debug(
                f"SNMP error status for {ip}: {error_status} at index {error_index}"
            )
            return None

        group_name = self.find_device_group(var_binds, discovery_record.device_rules)

        return {
            "key": discovery_record.discovery_name,
            "ip": ip,
            "subnet": discovery_record.network_address,
            "group": group_name,
            "version": discovery_record.version,
            "port": discovery_record.port,
            "secret": discovery_record.secret,
            "community": discovery_record.community,
        }

    def discover_snmp_devices(
        self,
        hosts: Iterable[str],
        discovery_record: DiscoveryRecord,
    ) -> ScanOutcome:
        """Scan a lazy stream of hosts with one engine and a deadline."""
        return asyncio.run(self._discover_snmp_devices(hosts, discovery_record))

    async def _discover_snmp_devices(
        self,
        hosts: Iterable[str],
        discovery_record: DiscoveryRecord,
    ) -> ScanOutcome:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SCAN_TIME_FRACTION * (
            self.app.conf.task_time_limit or DEFAULT_TASK_TIMEOUT
        )
        snmp_engine = SnmpEngine()
        addresses = iter(enumerate(hosts))
        sightings = {}
        failed_probes = 0
        deadline_reached = False

        async def scan_hosts():
            nonlocal failed_probes, deadline_reached
            # Coroutines share this iterator on the same event loop. Each pulls a
            # new address only when it is ready, keeping in-flight work bounded.
            for position, ip in addresses:
                if loop.time() >= deadline:
                    deadline_reached = True
                    return
                try:
                    device = await self.check_snmp_device(
                        ip, copy.deepcopy(discovery_record), snmp_engine
                    )
                except Exception as error:
                    failed_probes += 1
                    logger.debug(
                        "SNMP probe failed for %s (%s)", ip, type(error).__name__
                    )
                else:
                    if device is not None:
                        sightings[position] = device

        try:
            try:
                async with asyncio.timeout_at(deadline):
                    concurrency = max(1, SUBNET_DISCOVERY_CONCURRENCY)
                    await asyncio.gather(*(scan_hosts() for _ in range(concurrency)))
            except TimeoutError:
                deadline_reached = True
        finally:
            self.close_snmp_engine(snmp_engine)

        return ScanOutcome(
            [sightings[position] for position in sorted(sightings)],
            failed_probes,
            deadline_reached,
        )

    def add_devices_detail_to_csv(
        self, snmp_devices_detail, delete_flag, discovery_name
    ):
        """Add snmp devices detail to CSV"""
        lock = FileLock(DISCOVERY_LOCK_PATH)
        with lock:
            csv_service = CSVRecordManager(DISCOVERY_CSV_PATH)
            if delete_flag is True:
                csv_service.delete_rows_by_key(discovery_name)
            csv_service.create_rows(snmp_devices_detail)

    def save_results(self, snmp_devices_detail, discovery_record: DiscoveryRecord):
        name = (discovery_record.discovery_name or "").strip()
        replace = discovery_record.delete_already_discovered is True
        redis = get_redis(self.app)
        lock_timeout = self.app.conf.task_time_limit or DEFAULT_TASK_TIMEOUT
        # Serialize the two writes for this entry. Different entries also share
        # the CSV, so hold a separate lock across its read and replacement.
        with redis.lock(
            f"sc4snmp:discovery-results:{MONGO_DB}:{name}",
            timeout=lock_timeout,
            blocking_timeout=30,
        ):
            with redis.lock(
                f"sc4snmp:discovery-csv:{MONGO_DB}",
                timeout=lock_timeout,
                blocking_timeout=30,
            ):
                self.add_devices_detail_to_csv(snmp_devices_detail, replace, name)
            try:
                collection = get_mongo_client()[MONGO_DB].discovered_devices
                store_discovered_devices(collection, snmp_devices_detail, name, replace)
            except PyMongoError as error:
                # Bulk write errors can include community strings in their details.
                raise DiscoveryError(
                    "Unable to save discovery results to MongoDB "
                    f"({type(error).__name__}). The CSV backup was saved."
                ) from None

    def do_work(self, discovery_record: DiscoveryRecord) -> list:
        try:
            network_address = discovery_record.network_address
            if network_address is None:
                raise DiscoveryError("A network address is required for discovery.")
            logger.info(
                f"Starting SNMP discovery for '{discovery_record.discovery_name}' "
                f"on subnet {network_address} with "
                f"SUBNET_DISCOVERY_CONCURRENCY: {SUBNET_DISCOVERY_CONCURRENCY}"
            )
            network = ipaddress.ip_network(network_address, strict=False)
            outcome = self.discover_snmp_devices(
                map(str, network.hosts()), discovery_record
            )
            if outcome.failed_probes or outcome.deadline_reached:
                reasons = []
                if outcome.failed_probes:
                    reasons.append(f"{outcome.failed_probes} probe failures")
                if outcome.deadline_reached:
                    reasons.append("scan deadline reached")
                message = (
                    f"Discovery scan for '{discovery_record.discovery_name}' "
                    f"was incomplete ({', '.join(reasons)})."
                )
                if discovery_record.delete_already_discovered or not outcome.devices:
                    raise DiscoveryError(message + " Previous results were retained.")
                logger.warning("%s Saving confirmed sightings.", message)

            self.save_results(outcome.devices, discovery_record)
            logger.info(
                "Saved %d discovered devices for '%s'.",
                len(outcome.devices),
                discovery_record.discovery_name,
            )
            return outcome.devices
        except DiscoveryError:
            raise
        except Exception as error:
            raise DiscoveryError(
                f"Error occurred while finding SNMP enabled device: {error}"
            ) from error

import argparse
import ipaddress
import logging
import os
import sys
from contextlib import suppress

import pymongo
import yaml
from redbeat.schedulers import get_redis

from splunk_connect_for_snmp import customtaskmanager
from splunk_connect_for_snmp.common.common import human_bool
from splunk_connect_for_snmp.common.customised_json_formatter import (
    CustomisedJSONFormatter,
)
from splunk_connect_for_snmp.common.discovery_record import DiscoveryRecord
from splunk_connect_for_snmp.common.task_generator import DiscoveryTaskGenerator
from splunk_connect_for_snmp.discovery.configuration import (
    activate_discovery_snapshot,
    get_discovery_snapshot,
    reset_discovery_ui_database,
)
from splunk_connect_for_snmp.poller import app

with suppress(ImportError, OSError):
    from dotenv import load_dotenv

    load_dotenv()

DISCOVERY_CONFIG_PATH = os.getenv(
    "DISCOVERY_CONFIG_PATH", "/app/discovery/discovery-config.yaml"
)
MONGO_URI = os.getenv("MONGO_URI")
MONGO_DB = os.getenv("MONGO_DB", "sc4snmp")
CONFIG_FROM_MONGO = human_bool(os.getenv("CONFIG_FROM_MONGO", "false").lower())
DISCOVERY_SNAPSHOT_ID = os.getenv("DISCOVERY_SNAPSHOT_ID")
CHAIN_OF_TASKS_EXPIRY_TIME = int(os.getenv("CHAIN_OF_TASKS_EXPIRY_TIME", "60"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

formatter = CustomisedJSONFormatter()

logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)

# writing to stdout
handler = logging.StreamHandler(sys.stdout)
handler.setLevel(LOG_LEVEL)
handler.setFormatter(formatter)
logger.addHandler(handler)


def autodiscovery_task_definition(discovery_record, app):
    discovery_definition = DiscoveryTaskGenerator(
        discovery_record=discovery_record, app=app
    )
    task_config = discovery_definition.generate_task_definition()
    return task_config


def check_ipv6(subnet):
    network = ipaddress.ip_network(subnet, strict=False)
    return isinstance(network, ipaddress.IPv6Network)


def _discovery_schedule_lock():
    return get_redis(app).lock(
        "sc4snmp:discovery:configuration-lock", timeout=600, blocking_timeout=120
    )


def _reconcile_schedules(autodiscovery, ipv6_enabled):
    task_configs = []
    for key, value in autodiscovery.items():
        discovery_record = DiscoveryRecord(**dict(value, discovery_name=key))
        if check_ipv6(value["network_address"]) and not ipv6_enabled:
            logger.info(
                "Skipping task for the discovery: %s because IPv6 is disabled.", key
            )
            continue
        task_configs.append(autodiscovery_task_definition(discovery_record, app))

    periodic_obj = customtaskmanager.CustomPeriodicTaskManager()
    if periodic_obj.did_expiry_time_change(
        CHAIN_OF_TASKS_EXPIRY_TIME, [customtaskmanager.DISCOVERY_TASK]
    ):
        logger.info("Task expiry time was modified, generating new tasks for discovery")

    active_schedules = []
    for task_config in task_configs:
        logger.info("Adding discovery task: %s", task_config["name"])
        periodic_obj.manage_task(**task_config)
        active_schedules.append(task_config["name"])
    periodic_obj.delete_unused_discovery_tasks(active_schedules)


def reset_ui_state():
    if not MONGO_URI:
        raise ValueError("MONGO_URI is required to reset Discovery UI configuration")
    with pymongo.MongoClient(MONGO_URI) as mongo_client:
        with _discovery_schedule_lock():
            reset_discovery_ui_database(mongo_client[MONGO_DB])


def load():
    try:
        with open(DISCOVERY_CONFIG_PATH, encoding="utf-8") as file:
            config_runtime = yaml.safe_load(file)
        ipv6_enabled = config_runtime.get("ipv6Enabled", False)
        autodiscovery = config_runtime.get("autodiscovery", {}) or {}
        if not MONGO_URI:
            if CONFIG_FROM_MONGO or DISCOVERY_SNAPSHOT_ID:
                raise ValueError(
                    "MONGO_URI is required when CONFIG_FROM_MONGO is enabled"
                )
            _reconcile_schedules(autodiscovery, ipv6_enabled)
            return 0

        with pymongo.MongoClient(MONGO_URI) as mongo_client:
            database = mongo_client[MONGO_DB]
            with _discovery_schedule_lock():
                if not CONFIG_FROM_MONGO:
                    if not DISCOVERY_SNAPSHOT_ID:
                        reset_discovery_ui_database(database)
                        _reconcile_schedules(autodiscovery, ipv6_enabled)
                    return 0

                snapshot = get_discovery_snapshot(
                    database, autodiscovery, DISCOVERY_SNAPSHOT_ID
                )
                if snapshot is None:
                    logger.info(
                        "No applicable Discovery snapshot. Keeping existing schedules."
                    )
                    return 0
                entries, manifest = snapshot
                _reconcile_schedules(entries, ipv6_enabled)
                activate_discovery_snapshot(database, manifest)
        return 0
    except Exception as e:
        logger.error(f"Error occurred while creating the task: {e}")
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manage Discovery schedules")
    parser.add_argument("--reset-ui-state", action="store_true")
    arguments = parser.parse_args()
    if arguments.reset_ui_state:
        reset_ui_state()
    else:
        sys.exit(load())

import copy
import logging
import os
import sys
from contextlib import suppress
from csv import DictReader
from typing import List

import pymongo

from splunk_connect_for_snmp.common import polling_jitter
from splunk_connect_for_snmp.common.collection_manager import GroupsManager
from splunk_connect_for_snmp.common.common import human_bool
from splunk_connect_for_snmp.common.customised_json_formatter import (
    CustomisedJSONFormatter,
)
from splunk_connect_for_snmp.common.inventory_record import InventoryRecord
from splunk_connect_for_snmp.common.task_generator import WalkTaskGenerator
from splunk_connect_for_snmp.poller import app

with suppress(ImportError, OSError):
    from dotenv import load_dotenv

    load_dotenv()

CONFIG_PATH = os.getenv("CONFIG_PATH", "/app/config/config.yaml")
INVENTORY_PATH = os.getenv("INVENTORY_PATH", "/app/inventory/inventory.csv")
CONFIG_FROM_MONGO = human_bool(os.getenv("CONFIG_FROM_MONGO", "false").lower())
ALLOWED_KEYS_VALUES = [
    "address",
    "port",
    "community",
    "secret",
    "version",
    "security_engine",
    "securityEngine",
    "max_oid_to_process",
]

ENABLE_FULL_WALK = human_bool(os.getenv("ENABLE_FULL_WALK", "false").lower())
FIRST_WALK_PENDING = "_first_walk_pending"

formatter = CustomisedJSONFormatter()
logger = logging.getLogger(__name__)
logger.setLevel("DEBUG")

# writing to stdout
handler = logging.StreamHandler(sys.stdout)
handler.setLevel("DEBUG")
handler.setFormatter(formatter)
logger.addHandler(handler)


def transform_key_to_address(target):
    if ":" in target:
        address, port = target.rsplit(":", 1)
    else:
        return target, 161
    return address, int(port)


def transform_address_to_key(address, port):
    if not port or int(port) == 161:
        return f"{address}:161"
    else:
        return f"{address}:{port}"


def gen_walk_task(ir: InventoryRecord, profile=None, group=None):
    target = transform_address_to_key(ir.address, ir.port)
    walk_definition = WalkTaskGenerator(
        target=target,
        schedule_period=ir.walk_interval,
        app=app,
        host_group=group,
        profile=profile,
    )
    task_config = walk_definition.generate_task_definition()
    return task_config


def return_hosts_from_deleted_groups(
    previous_groups, new_groups, inventory_group_port_mapping
):
    inventory_lines_to_delete = []
    for group_name in previous_groups.keys():
        previous_groups_keys = get_groups_keys(
            previous_groups[group_name], group_name, inventory_group_port_mapping
        )
        if group_name not in new_groups:
            inventory_lines_to_delete += previous_groups_keys
        else:
            new_groups_keys = get_groups_keys(
                new_groups[group_name], group_name, inventory_group_port_mapping
            )
            deleted_hosts = set(previous_groups_keys) - set(new_groups_keys)
            inventory_lines_to_delete += deleted_hosts
    return inventory_lines_to_delete


def get_groups_keys(list_of_groups, group_name, inventory_group_port_mapping):
    group_port = inventory_group_port_mapping.get(group_name, 161)
    groups_keys = [
        f"{transform_address_to_key(element.get('address'), element.get('port', group_port))}"
        for element in list_of_groups
    ]
    return groups_keys


class InventoryProcessor:
    def __init__(self, group_manager: GroupsManager, inventory_ui_collection):
        self.inventory_records: List[dict] = []
        self.group_manager = group_manager
        self.hosts_from_groups: dict = {}
        self.inventory_group_port_mapping: dict = {}
        self.single_hosts: List[dict] = []
        self.inventory_ui_collection = inventory_ui_collection

    def get_all_hosts(self):
        if CONFIG_FROM_MONGO:
            logger.info("Loading inventory from inventory_ui collection")
            ir_reader = list(self.inventory_ui_collection.find({}, {"_id": 0}))
        else:
            try:
                with open(INVENTORY_PATH, encoding="utf-8") as csv_file:
                    logger.info("Loading inventory from %s", INVENTORY_PATH)
                    ir_reader = list(DictReader(csv_file))

            except IsADirectoryError:
                logger.error(
                    "Inventory file %s not correctly created in the deployment.",
                    INVENTORY_PATH,
                    exc_info=True,
                )
                return [], {}

        for inventory_line in ir_reader:
            self.process_line(inventory_line)
        for source_record in self.single_hosts:
            address = source_record["address"]
            port = source_record.get("port")
            host = transform_address_to_key(address, port)
            was_present = self.hosts_from_groups.get(host, None)
            if was_present is None:
                self.inventory_records.append(source_record)
            else:
                logger.warning(
                    "Record: %s has been already configured in group. Skipping...", host
                )
        return self.inventory_records, self.inventory_group_port_mapping

    def process_line(self, source_record):
        address = source_record["address"]
        # Inventory record is commented out
        if address.startswith("#"):
            logger.warning("Record: %s is commented out. Skipping...", address)
        # Address is an IP address
        elif address[0].isdigit():
            self.single_hosts.append(source_record)
        # Address is a group
        else:
            self.get_group_hosts(source_record, address)

    def get_group_hosts(self, source_object, group_name):
        groups = self.group_manager.return_element(group_name, {"$exists": 1})
        group_list = list(groups)
        if group_list:
            groups_object_list = list(group_list[0].values())
            self.inventory_group_port_mapping[group_name] = (
                source_object["port"] if source_object["port"] else 161
            )
            for group_object in groups_object_list[0]:
                host_group_object = copy.copy(source_object)
                for key in group_object.keys():
                    if key in ALLOWED_KEYS_VALUES:
                        host_group_object[key] = group_object[key]
                    else:
                        logger.warning(
                            "Key %s is not allowed to be changed from the group level",
                            key,
                        )
                address = str(group_object["address"])
                port = group_object.get("port")
                host = transform_address_to_key(address, port)
                self.hosts_from_groups[host] = True
                host_group_object["group"] = group_name
                self.inventory_records.append(host_group_object)
        else:
            logger.warning(
                "Group %s doesn't exist in the configuration. Treating %s as a "
                "hostname",
                group_name,
                group_name,
            )
            self.single_hosts.append(source_object)


class InventoryRecordManager:
    def __init__(self, mongo_client, periodic_objects_collection):
        self.targets_collection = mongo_client.sc4snmp.targets
        self.inventory_collection = mongo_client.sc4snmp.inventory
        self.attributes_collection = mongo_client.sc4snmp.attributes
        self.periodic_object_collection = periodic_objects_collection

    def delete(self, target):
        address, port = transform_key_to_address(target)
        self.periodic_object_collection.delete_all_tasks_of_host(target)
        self.inventory_collection.delete_one({"address": address, "port": port})
        self.targets_collection.delete_many({"address": target})
        self.attributes_collection.delete_many({"address": target})
        logger.info("Deleting record: %s", target)

    def update(
        self, inventory_record, new_source_record, runtime_profiles, expiry_time_changed
    ):
        """
        Save inventory and request a WALK for new or changed records.

        Save first-WALK intent with a new inventory row so another loader can
        finish the registration if it sees the row before the WALK exists.
        Missing schedules for existing devices keep their usual recovery timing.

        :param inventory_record: Validated device inventory record
        :param new_source_record: Incoming CSV or UI record
        :param runtime_profiles: Available profile definitions
        :param expiry_time_changed: Whether schedule recreation is in progress

        :return: None
        """
        # Only a device absent from both inventory and WALK schedules when
        # registration begins gets an initial offset. The pending marker keeps
        # that decision visible to another loader. Lost Redis schedules and
        # expiry rebuilds need recovery timing so existing devices can resume
        # polling promptly.
        use_initial_jitter = (
            polling_jitter.JITTER_SETTINGS.enabled and not expiry_time_changed
        )
        target = transform_address_to_key(
            inventory_record.address, inventory_record.port
        )
        device = {"address": inventory_record.address, "port": inventory_record.port}

        prior_inventory = None
        mark_first_walk_pending = False
        if use_initial_jitter:
            prior_inventory = self.inventory_collection.find_one(
                device, {"_id": 1, FIRST_WALK_PENDING: 1}
            )
            mark_first_walk_pending = (
                prior_inventory is None
                and not self.periodic_object_collection.walk_task_exists(target)
            )

        profiles = new_source_record["profiles"].split(";")
        walk_profile = self.return_walk_profile(runtime_profiles, profiles)
        if walk_profile:
            inventory_record.walk_interval = int(new_source_record["walk_interval"])
        mongo_update = {"$set": inventory_record.asdict()}
        if mark_first_walk_pending:
            # Save the intent in the same write as the new device.
            mongo_update["$setOnInsert"] = {FIRST_WALK_PENDING: True}
        status = self.inventory_collection.update_one(device, mongo_update, upsert=True)
        new_record = status.matched_count == 0
        changed_record = bool(status.modified_count)

        pending_query = {**device, FIRST_WALK_PENDING: True}
        pending_inventory = None
        if use_initial_jitter and (
            prior_inventory is None or prior_inventory.get(FIRST_WALK_PENDING)
        ):
            # Another loader may have inserted the row or already saved its WALK.
            pending_inventory = self.inventory_collection.find_one(
                pending_query, {"_id": 1}
            )
        initial_registration = pending_inventory is not None

        should_schedule_walk = True
        if new_record:
            logger.info("New Record %s %s", inventory_record, status.upserted_id)
            if mark_first_walk_pending and not initial_registration:
                # If the other loader saved the WALK, keep its accepted deadline.
                should_schedule_walk = (
                    not self.periodic_object_collection.walk_task_exists(target)
                )
                if not should_schedule_walk:
                    logger.debug("Preserving existing first WALK for %s", target)
        elif changed_record:
            logger.info("Modified Record %s", inventory_record)
            if initial_registration:
                logger.debug(
                    "Inventory changed while first-WALK intent remains for %s", target
                )
        else:
            logger.info("Unchanged Record %s", inventory_record)
            if expiry_time_changed:
                logger.info(
                    "Task expiry time was modified, generating new tasks for record %s",
                    inventory_record,
                )
            elif not self.periodic_object_collection.walk_task_exists(target):
                logger.info(
                    "Walk task for %s is missing from the scheduler (e.g. "
                    "Redis/RedBeat was reset); re-registering it",
                    target,
                )
            else:
                should_schedule_walk = False
        if should_schedule_walk:
            task_config = gen_walk_task(
                inventory_record, walk_profile, new_source_record.get("group")
            )
            if initial_registration and not changed_record:
                # Keep the accepted deadline if another loader created the WALK.
                task_config.pop("run_immediately", None)
            self.periodic_object_collection.manage_task(
                initial_registration=initial_registration,
                inventory_update=not initial_registration or changed_record,
                **task_config,
            )
        # Clear the intent only after the WALK has been saved or found in Redis.
        clear_pending = {"$unset": {FIRST_WALK_PENDING: ""}}
        if pending_inventory is not None:
            cleared = self.inventory_collection.update_one(
                {"_id": pending_inventory["_id"], FIRST_WALK_PENDING: True},
                clear_pending,
            )
            if not new_record and cleared.modified_count:
                logger.debug("Cleared pending first-WALK intent for %s", target)
        elif not use_initial_jitter and should_schedule_walk and not new_record:
            # A successful ordinary WALK can finish registration after a settings change.
            self.inventory_collection.update_one(pending_query, clear_pending)

    def return_walk_profile(self, runtime_profiles, inventory_profiles):
        walk_profile = None
        if ENABLE_FULL_WALK:
            return None
        if inventory_profiles:
            walk_profiles = [
                p
                for p in inventory_profiles
                if runtime_profiles.get(p, {}).get("condition", {}).get("type")
                == "walk"
            ]
            if walk_profiles:
                # if there's more than one walk profile, we're choosing the last one on the list
                walk_profile = walk_profiles[-1]
        if not walk_profile:
            walk_profile = "WalkProfile"
        return walk_profile

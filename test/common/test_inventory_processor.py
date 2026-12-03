import logging
import os
from unittest import TestCase, mock
from unittest.mock import Mock, mock_open, patch

import pytest
from _pytest.logging import caplog

from splunk_connect_for_snmp.common.inventory_processor import (
    InventoryProcessor,
    InventoryRecordManager,
    gen_walk_task,
    return_hosts_from_deleted_groups,
    transform_address_to_key,
    transform_key_to_address,
)
from splunk_connect_for_snmp.common.inventory_record import InventoryRecord

mock_inventory_only_address = """address
54.234.85.76"""

mock_inventory_only_address_ipv6 = """address
2001:0db8:ac10:fe01::0001"""

mock_inventory_host_same_as_in_group = """address,port,version,community,secret,security_engine,walk_interval,profiles,smart_profiles,delete
group1,,2c,public,,,1805,group_profile,False,False
0.0.0.0,,2c,public,,,1805,solo_profile1,False,False
0.0.0.0,1161,2c,public,,,1805,solo_profile2,False,False
2001:0db8:ac10:fe01::0001,,2c,public,,,1805,solo_profile3,False,False
2001:0db8:ac10:fe01:0000:0000:0000:0001,1166,2c,public,,,1805,solo_profile4,False,False
"""


# TODO: write new test for walkProfile and full walk with flag
@pytest.mark.usefixtures("caplog")
class TestInventoryProcessor(TestCase):
    profiles = {
        "test5": {"frequency": 6, "varBinds": [["IP-MIB"]]},
        "test_33": {
            "condition": {"type": "walk"},
            "frequency": 77,
            "varBinds": [["UDP-MIB"]],
        },
        "generic_switch": {"frequency": 5, "varBinds": [["TCP-MIB"]]},
        "walk1": {
            "condition": {"type": "walk"},
            "varBinds": [["IP-MIB"], ["SNMPv2-MIB"], ["TCP-MIB"]],
        },
        "test_auto": {
            "frequency": 30,
            "condition": {
                "type": "field",
                "field": "SNMPv2-MIB.sysDescr",
                "patterns": ["1234"],
            },
            "varBinds": [["SNMPv2-MIB", "sysContact"]],
        },
    }

    def test_transform_key_to_address(self):
        self.assertEqual(("123.0.0.1", 777), transform_key_to_address("123.0.0.1:777"))
        self.assertEqual(("123.0.0.1", 161), transform_key_to_address("123.0.0.1:161"))
        self.assertEqual(("123.0.0.1", 161), transform_key_to_address("123.0.0.1"))
        self.assertEqual(
            ("2001:0db8:ac10:fe01:0000:0000:0000:0001", 161),
            transform_key_to_address("2001:0db8:ac10:fe01:0000:0000:0000:0001:161"),
        )
        self.assertEqual(
            ("2001:0db8:ac10:fe01:0000:0000:0000:0001", 333),
            transform_key_to_address("2001:0db8:ac10:fe01:0000:0000:0000:0001:333"),
        )
        self.assertEqual(
            ("2001:0db8:ac10:fe01::0001", 161),
            transform_key_to_address("2001:0db8:ac10:fe01::0001:161"),
        )

    def test_transform_address_to_key(self):
        self.assertEqual(transform_address_to_key("127.0.0.1", 333), "127.0.0.1:333")
        self.assertEqual(transform_address_to_key("127.0.0.1", 161), "127.0.0.1:161")
        self.assertEqual(
            transform_address_to_key("2001:0db8:ac10:fe01::0001", 161),
            "2001:0db8:ac10:fe01::0001:161",
        )
        self.assertEqual(
            transform_address_to_key("2001:0db8:ac10:fe01:0000:0000:0000:0001", 333),
            "2001:0db8:ac10:fe01:0000:0000:0000:0001:333",
        )

    def test_return_hosts_from_deleted_groups_one_host(self):
        previous_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1", "port": 999},
            ],
            "switches": [
                {"address": "12.22.23.33", "port": 161},
                {"address": "1.1.1.1", "port": 162},
            ],
        }
        new_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1", "port": 999},
            ],
            "switches": [{"address": "12.22.23.33", "port": 161}],
        }

        self.assertEqual(
            return_hosts_from_deleted_groups(
                previous_groups,
                new_groups,
                {"group1": {"port": 161}, "switches": {"port": 161}},
            ),
            ["1.1.1.1:162"],
        )

    def test_return_hosts_from_deleted_groups_one_host_ipv6(self):
        previous_groups = {
            "group1": [
                {"address": "2001:0db8:ac10:fe01::0001", "port": 161},
                {"address": "2001:0db8:bc10:fe03:0000:0000:0000:0001", "port": 999},
            ],
            "switches": [
                {"address": "fd02::ae84:454f:3e03:4c80", "port": 161},
                {"address": "fd01::bc60:000f:4e02:3c70", "port": 162},
            ],
        }
        new_groups = {
            "group1": [
                {"address": "2001:0db8:ac10:fe01::0001", "port": 161},
                {"address": "2001:0db8:bc10:fe03:0000:0000:0000:0001", "port": 999},
            ],
            "switches": [{"address": "fd02::ae84:454f:3e03:4c80", "port": 161}],
        }

        self.assertEqual(
            return_hosts_from_deleted_groups(
                previous_groups,
                new_groups,
                {"group1": {"port": 161}, "switches": {"port": 161}},
            ),
            ["fd01::bc60:000f:4e02:3c70:162"],
        )

    def test_return_hosts_from_deleted_groups_whole_group(self):
        previous_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1", "port": 999},
            ],
            "switches": [
                {"address": "12.22.23.33", "port": 161},
                {"address": "1.1.1.1", "port": 162},
            ],
        }
        new_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1", "port": 999},
            ],
        }

        self.assertEqual(
            return_hosts_from_deleted_groups(
                previous_groups,
                new_groups,
                {"group1": 161, "switches": 161},
            ),
            ["12.22.23.33:161", "1.1.1.1:162"],
        )

    def test_return_hosts_from_deleted_groups_one_host_and_group(self):
        previous_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1", "port": 999},
            ],
            "switches": [
                {"address": "12.22.23.33", "port": 161},
                {"address": "1.1.1.1", "port": 162},
            ],
        }
        new_groups = {
            "switches": [{"address": "12.22.23.33"}],
        }

        self.assertEqual(
            return_hosts_from_deleted_groups(
                previous_groups,
                new_groups,
                {"group1": 161, "switches": 161},
            ),
            ["123.0.0.1:161", "178.8.8.1:999", "1.1.1.1:162"],
        )

    def test_return_hosts_empty(self):
        previous_groups = {}
        new_groups = {}
        self.assertEqual(
            return_hosts_from_deleted_groups(previous_groups, new_groups, {}), []
        )

    def test_return_hosts_new_ones(self):
        previous_groups = {}
        new_groups = {"switches": [{"address": "12.22.23.33", "port": 161}]}
        self.assertEqual(
            return_hosts_from_deleted_groups(
                previous_groups, new_groups, {"switches": {"port": 161}}
            ),
            [],
        )

    def test_return_deleted_host_without_port_config(self):
        previous_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1"},
            ]
        }
        new_groups = {
            "group1": [
                {"address": "123.0.0.1", "port": 161},
                {"address": "178.8.8.1", "port": 162},
            ]
        }
        self.assertEqual(
            ["178.8.8.1:1161"],
            return_hosts_from_deleted_groups(
                previous_groups, new_groups, {"group1": 1161}
            ),
        )

    def test_get_group_hosts(self):
        group_manager = Mock()
        group_object = {
            "address": "group1",
            "port": "",
            "version": "2c",
            "community": "public",
            "secret": "",
            "securityEngine": "",
            "walk_interval": "788",
            "profiles": "walk1;generic_switch",
            "SmartProfiles": "f",
            "delete": "",
        }
        group_object_returned = [
            {
                "address": "123.0.0.1",
                "port": 161,
                "version": "2c",
                "community": "public",
                "secret": "",
                "securityEngine": "",
                "walk_interval": "788",
                "profiles": "walk1;generic_switch",
                "SmartProfiles": "f",
                "group": "group1",
                "delete": "",
            },
            {
                "address": "178.8.8.1",
                "port": 999,
                "version": "2c",
                "community": "public",
                "secret": "",
                "securityEngine": "",
                "walk_interval": "788",
                "profiles": "walk1;generic_switch",
                "SmartProfiles": "f",
                "group": "group1",
                "delete": "",
            },
        ]
        inventory_processor = InventoryProcessor(group_manager, Mock())
        group_manager.return_element.return_value = [
            {
                "group1": [
                    {"address": "123.0.0.1", "port": 161},
                    {"address": "178.8.8.1", "port": 999},
                ]
            }
        ]
        inventory_processor.get_group_hosts(group_object, "group1")
        self.assertListEqual(
            inventory_processor.inventory_records, group_object_returned
        )

    @mock.patch("splunk_connect_for_snmp.common.inventory_processor.logger")
    def test_get_group_hosts_hostname(self, logger):
        group_manager = Mock()
        group_object = {
            "address": "ec2-54-91-99-115.compute-1.amazonaws.com",
            "port": "",
            "version": "2c",
            "community": "public",
            "secret": "",
            "securityEngine": "",
            "walk_interval": "788",
            "profiles": "walk1;generic_switch",
            "SmartProfiles": "f",
            "delete": "",
        }
        inventory_processor = InventoryProcessor(group_manager, Mock())
        group_manager.return_element.return_value = []
        inventory_processor.get_group_hosts(
            group_object, "ec2-54-91-99-115.compute-1.amazonaws.com"
        )
        logger.warning.assert_called_with(
            "Group ec2-54-91-99-115.compute-1.amazonaws.com doesn't exist in the configuration. Treating ec2-54-91-99-115.compute-1.amazonaws.com as a hostname"
        )
        self.assertEqual(inventory_processor.single_hosts, [group_object])
        self.assertEqual(inventory_processor.inventory_records, [])

    @mock.patch("splunk_connect_for_snmp.common.inventory_processor.logger")
    def test_process_line_comment(self, logger):
        source_record = {"address": "#54.234.85.76"}
        inventory_processor = InventoryProcessor(Mock(), Mock())
        inventory_processor.process_line(source_record)
        logger.warning.assert_called_with(
            "Record: #54.234.85.76 is commented out. Skipping..."
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.collection_manager.CONFIG_FROM_MONGO",
        False,
    )
    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.CONFIG_FROM_MONGO",
        False,
    )
    @patch(
        "builtins.open", new_callable=mock_open, read_data=mock_inventory_only_address
    )
    def test_process_line_host(self, m_inventory):
        source_record = {"address": "54.234.85.76"}
        inventory_processor = InventoryProcessor(Mock(), Mock())
        inventory_processor.get_all_hosts()
        self.assertEqual(inventory_processor.inventory_records, [source_record])

    def test_process_line_group(self):
        source_record = {"address": "group1"}
        inventory_processor = InventoryProcessor(Mock(), Mock())
        inventory_processor.get_group_hosts = Mock()
        inventory_processor.process_line(source_record)
        inventory_processor.get_group_hosts.assert_called_with(source_record, "group1")

    @patch(
        "builtins.open",
        new_callable=mock_open,
        read_data=mock_inventory_only_address_ipv6,
    )
    def test_process_line_host_ipv6(self, m_inventory):
        source_record = {"address": "2001:0db8:ac10:fe01::0001"}
        inventory_processor = InventoryProcessor(Mock(), Mock())
        inventory_processor.get_all_hosts()
        self.assertEqual(inventory_processor.inventory_records, [source_record])

    @mock.patch(
        "splunk_connect_for_snmp.common.collection_manager.CONFIG_FROM_MONGO",
        False,
    )
    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.CONFIG_FROM_MONGO",
        False,
    )
    @patch(
        "builtins.open",
        new_callable=mock_open,
        read_data=mock_inventory_host_same_as_in_group,
    )
    def test_ignore_line_host_configured_in_group(self, m_load_element):
        returned_group = [
            {
                "group1": [
                    {"address": "0.0.0.0", "port": "161"},
                    {"address": "127.0.0.1", "port": "161"},
                    {"address": "2001:0db8:ac10:fe01::0001", "port": "161"},
                ]
            }
        ]
        group_manager = Mock()
        group_manager.return_element.return_value = returned_group
        inventory_processor = InventoryProcessor(group_manager, Mock())
        expected = [
            {
                "address": "0.0.0.0",
                "port": "161",
                "version": "2c",
                "community": "public",
                "secret": "",
                "security_engine": "",
                "walk_interval": "1805",
                "profiles": "group_profile",
                "smart_profiles": "False",
                "delete": "False",
                "group": "group1",
            },
            {
                "address": "127.0.0.1",
                "port": "161",
                "version": "2c",
                "community": "public",
                "secret": "",
                "security_engine": "",
                "walk_interval": "1805",
                "profiles": "group_profile",
                "smart_profiles": "False",
                "delete": "False",
                "group": "group1",
            },
            {
                "address": "2001:0db8:ac10:fe01::0001",
                "port": "161",
                "version": "2c",
                "community": "public",
                "secret": "",
                "security_engine": "",
                "walk_interval": "1805",
                "profiles": "group_profile",
                "smart_profiles": "False",
                "delete": "False",
                "group": "group1",
            },
            {
                "address": "0.0.0.0",
                "port": "1161",
                "version": "2c",
                "community": "public",
                "secret": "",
                "security_engine": "",
                "walk_interval": "1805",
                "profiles": "solo_profile2",
                "smart_profiles": "False",
                "delete": "False",
            },
            {
                "address": "2001:0db8:ac10:fe01:0000:0000:0000:0001",
                "port": "1166",
                "version": "2c",
                "community": "public",
                "secret": "",
                "security_engine": "",
                "walk_interval": "1805",
                "profiles": "solo_profile4",
                "smart_profiles": "False",
                "delete": "False",
            },
        ]
        inventory_processor.get_all_hosts()
        self.assertEqual(expected, inventory_processor.inventory_records)

    def test_ipv6_literals_use_direct_host_path_without_changing_address_keys(self):
        for address in ("fd00::1", "FE80:0000::0002", "::1"):
            with self.subTest(address=address):
                processor = InventoryProcessor(Mock(), Mock())
                source_record = {"address": address, "port": 65535}
                processor.process_line(source_record)

                self.assertEqual(processor.single_hosts, [source_record])
                processor.group_manager.return_element.assert_not_called()
                key = transform_address_to_key(address, 65535)
                self.assertEqual(key, f"{address}:65535")
                self.assertEqual(transform_key_to_address(key), (address, 65535))

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.CONFIG_FROM_MONGO",
        True,
    )
    def test_group_ipv6_members_use_effective_port(self):
        devices = [
            {"address": "fd00::1"},
            {"address": "fd00::2", "port": None},
            {"address": "::3", "port": ""},
            {"address": "fd00::4", "port": 65535},
        ]
        groups = {"routers": devices}
        group_manager = Mock()
        group_manager.return_element.return_value = [groups]
        inventory = Mock()
        inventory.find.return_value = [
            {"address": "routers", "port": 1161, "profiles": []},
            {"address": "fd00::1", "port": 1161, "profiles": []},
            {"address": "fd00::1", "port": 161, "profiles": []},
        ]
        processor = InventoryProcessor(group_manager, inventory)

        records, ports = processor.get_all_hosts()

        self.assertEqual(ports, {"routers": 1161})
        self.assertEqual(
            [(row["address"], row["port"], row.get("group")) for row in records],
            [
                ("fd00::1", 1161, "routers"),
                ("fd00::2", 1161, "routers"),
                ("::3", 1161, "routers"),
                ("fd00::4", 65535, "routers"),
                ("fd00::1", 161, None),
            ],
        )
        walk = gen_walk_task(InventoryRecord(**records[0]), group="routers")
        self.assertEqual(walk["name"], "sc4snmp;fd00::1:1161;walk")
        self.assertEqual(
            return_hosts_from_deleted_groups(groups, {}, ports),
            ["fd00::1:1161", "fd00::2:1161", "::3:1161", "fd00::4:65535"],
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.ENABLE_FULL_WALK",
        True,
    )
    def test_return_walk_profile(self):
        inventory_profiles = ["walk1", "generic_switch"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertIsNone(
            inventory_record_manager.return_walk_profile(
                self.profiles, inventory_profiles
            )
        )

    def test_return_walk_profile_more_than_one_no_enable(self):
        inventory_profiles = ["walk1", "test_33", "generic_switch"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertEqual(
            inventory_record_manager.return_walk_profile(
                self.profiles, inventory_profiles
            ),
            "test_33",
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.ENABLE_FULL_WALK",
        True,
    )
    def test_return_walk_profile_no_walk_in_inventory(self):
        inventory_profiles = ["generic_switch"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertIsNone(
            inventory_record_manager.return_walk_profile(
                self.profiles, inventory_profiles
            )
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.ENABLE_FULL_WALK",
        True,
    )
    def test_return_walk_profile_no_walk_in_config(self):
        inventory_profiles = ["generic_switch", "walk2"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertIsNone(
            inventory_record_manager.return_walk_profile(
                self.profiles, inventory_profiles
            )
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.ENABLE_FULL_WALK",
        True,
    )
    def test_return_walk_profile_no_config(self):
        inventory_profiles = ["generic_switch", "walk2"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertIsNone(
            inventory_record_manager.return_walk_profile({}, inventory_profiles)
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.ENABLE_FULL_WALK",
        True,
    )
    def test_return_walk_profile_no_config_no_inventory(self):
        inventory_profiles = []
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertIsNone(
            inventory_record_manager.return_walk_profile({}, inventory_profiles)
        )

    @mock.patch(
        "splunk_connect_for_snmp.common.inventory_processor.ENABLE_FULL_WALK",
        True,
    )
    def test_return_walk_profile_no_inventory(self):
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertIsNone(
            inventory_record_manager.return_walk_profile(self.profiles, [])
        )

    def test_return_walk_profile_no_enable(self):
        inventory_profiles = ["walk1", "generic_switch"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertEqual(
            inventory_record_manager.return_walk_profile(
                self.profiles, inventory_profiles
            ),
            "walk1",
        )

    def test_return_walk_profile_no_walk_in_inventory_no_enable(self):
        inventory_profiles = ["generic_switch"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertEqual(
            inventory_record_manager.return_walk_profile(
                self.profiles, inventory_profiles
            ),
            "WalkProfile",
        )

    def test_return_walk_profile_no_config_no_enable(self):
        inventory_profiles = ["generic_switch", "walk2"]
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertEqual(
            inventory_record_manager.return_walk_profile({}, inventory_profiles),
            "WalkProfile",
        )

    def test_return_walk_profile_no_config_no_inventory_no_enable(self):
        inventory_profiles = []
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertEqual(
            inventory_record_manager.return_walk_profile({}, inventory_profiles),
            "WalkProfile",
        )

    def test_return_walk_profile_no_inventory_no_enable(self):
        inventory_record_manager = InventoryRecordManager(Mock(), Mock())
        self.assertEqual(
            inventory_record_manager.return_walk_profile(self.profiles, []),
            "WalkProfile",
        )

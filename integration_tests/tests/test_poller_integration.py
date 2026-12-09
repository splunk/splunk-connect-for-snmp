#   ########################################################################
#   Copyright 2021 Splunk Inc.
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.
#   ########################################################################
import logging
import os
import time
from datetime import datetime, timezone

import pytest
from ruamel.yaml.scalarstring import DoubleQuotedScalarString as dq
from ruamel.yaml.scalarstring import SingleQuotedScalarString as sq

from integration_tests.utils.splunk_test_utils import (
    assert_splunk_search_absent,
    install_mib_index_refresh_test_mib,
    mib_index_refresh_test_environment,
    rebuild_stack_preserve_mongo_compose,
    rebuild_stack_preserve_mongo_microk8s,
    restart_worker_for_mib_index_refresh,
    splunk_single_search,
    update_file_microk8s,
    update_groups_compose,
    update_groups_microk8s,
    update_inventory_compose,
    update_profiles_compose,
    update_profiles_microk8s,
    upgrade_docker_compose,
    upgrade_env_compose,
    upgrade_helm_microk8s,
    wait_for_mib_refresh_cleanup_microk8s,
    wait_for_mib_refresh_worker_log,
    wait_for_splunk_search,
    yaml_escape_list,
)

logger = logging.getLogger(__name__)
SPLUNK_RESULT_RETRIES = int(os.getenv("POLLER_SPLUNK_RESULT_RETRIES", "5"))
SPLUNK_RESULT_RETRY_WAIT = int(os.getenv("POLLER_SPLUNK_RESULT_RETRY_WAIT", "30"))
HVR_POLLER_OID = "1.3.6.1.4.1.42705.2.1.0"
HVR_POLLER_FIELD = "HVR-MIB.hvrPollerStatus.value"
HVR_POLLER_VALUE = "mib-index-refresh-poller"
HVR_POLLER_CONTROL_FIELD = "SNMPv2-MIB.sysDescr.value"
HVR_POLLER_CONTROL_VALUE = "mib-index-refresh-control"


def _poller_field_search(host, field, value, earliest):
    return f"""search index="netops" sourcetype="sc4snmp:event"
        host="{host}" earliest={earliest} "{field}"="{value}" | head 1"""


def _wait_for_poller_field(service, host, field, expected_value, earliest, timeout=180):
    wait_for_splunk_search(
        service,
        _poller_field_search(host, field, expected_value, earliest),
        f"{field!r}={expected_value!r} from {host}",
        timeout,
    )


def _assert_poller_field_absent(service, host, field, value, earliest):
    assert_splunk_search_absent(
        service,
        _poller_field_search(host, field, value, earliest),
        f"poller field {field!r}={value!r} from {host}",
    )


@pytest.fixture
def hvr_poller_mib_environment(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    target = f"{trap_external_ip}:1166"
    profile_name = "mib_index_refresh_profile"
    profile = {
        profile_name: {
            "frequency": 5,
            "varBinds": [
                yaml_escape_list(sq("SNMPv2-MIB"), sq("sysDescr"), 0),
                yaml_escape_list(sq("SNMPv2-SMI"), sq("enterprises")),
            ],
        }
    }
    inventory_record = f"{trap_external_ip},1166,2c,hvr,,,600,{profile_name},,"
    deleted_inventory_record = f"{inventory_record}t"
    helm_value_files = ()
    inventory_configured = False

    if deployment not in {"microk8s", "docker-compose"}:
        raise ValueError(f"Unsupported SC4SNMP deployment: {deployment}")

    try:
        if deployment == "microk8s":
            update_profiles_microk8s(profile)
            update_file_microk8s([inventory_record], "inventory.yaml")
            inventory_configured = True
            helm_value_files = ("inventory.yaml", "profiles.yaml")
        else:
            update_profiles_compose(profile)
            update_inventory_compose([inventory_record])
            inventory_configured = True
            upgrade_docker_compose()
            # Confirm periodic polling before replacing the initial worker.
            service = request.getfixturevalue("setup_splunk")
            for _ in range(2):
                _wait_for_poller_field(
                    service,
                    target,
                    HVR_POLLER_CONTROL_FIELD,
                    HVR_POLLER_CONTROL_VALUE,
                    int(time.time()) + 1,
                )

        with mib_index_refresh_test_environment(
            deployment,
            "poller",
            helm_value_files=helm_value_files,
        ) as local_mibs_dir:
            install_mib_index_refresh_test_mib(deployment, local_mibs_dir)
            yield deployment, target
    finally:
        if inventory_configured:
            if deployment == "microk8s":
                update_file_microk8s([deleted_inventory_record], "inventory.yaml")
                upgrade_helm_microk8s(["inventory.yaml"])
                wait_for_mib_refresh_cleanup_microk8s()
            else:
                update_inventory_compose([deleted_inventory_record])
                upgrade_docker_compose()


@pytest.mark.part1
class TestSanity:
    def test_poller_integration_event(self, setup_splunk):
        logger.info("Integration test for poller event")
        search_string = (
            """search index="netops" sourcetype="sc4snmp:event" earliest=-5m"""
        )
        result_count, events_count = run_retried_single_search(
            setup_splunk, search_string
        )
        assert result_count > 0
        assert events_count > 0

    def test_poller_integration_metric(self, setup_splunk):
        logger.info("Integration test for poller metric")
        search_string = "| mcatalog values(metric_name) where index=netmetrics AND metric_name=sc4snmp.* earliest=-5m"
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string
        )

        assert result_count > 0
        assert metric_count > 0

    def test_enrich_works_for_IFMIB(self, setup_splunk):
        logger.info("Integration test for enrichment")
        search_string = """| mpreview index=netmetrics | search sourcetype="sc4snmp:metric"
        | search "metric_name:sc4snmp.IF-MIB*if"
        | search "ifDescr" AND "ifAdminStatus" AND "ifOperStatus" AND "ifPhysAddress" AND "ifIndex" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string
        )

        assert result_count > 0
        assert metric_count > 0

    def test_default_profiles_events(self, setup_splunk):
        logger.info("Integration test for sc4snmp:event")
        search_string = """search index=netops | search "IF-MIB.ifAlias" AND "IF-MIB.ifAdminStatus"
        AND "IF-MIB.ifDescr" AND "IF-MIB.ifName" sourcetype="sc4snmp:event" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_profile(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile = {
        "generic_switch": {
            "frequency": 5,
            "varBinds": [
                yaml_escape_list(sq("TCP-MIB")),
                yaml_escape_list(sq("IF-MIB"), sq("ifType"), 1),
            ],
        }
    }

    if str(deployment) == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,generic_switch,,"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        update_inventory_compose(
            [f"{trap_external_ip},,2c,public,,,600,generic_switch,,"]
        )
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if str(deployment) == "microk8s":
        upgrade_helm_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,generic_switch,,t"]
        )
    else:
        update_inventory_compose(
            [f"{trap_external_ip},,2c,public,,,600,generic_switch,,t"]
        )
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_profile")
@pytest.mark.part1
class TestProfiles:
    def test_static_profiles_metrics(self, setup_splunk):
        search_string = """| mpreview index=netmetrics| spath profiles | search profiles=generic_switch
        | search "TCP-MIB" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_static_profiles_event(self, setup_splunk):
        search_string = """search index=netops sourcetype="sc4snmp:event" "IF-MIB.ifType" AND NOT "IF-MIB.ifAdminStatus" """
        logger.info("Integration test static profile - events")
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_value_type_differs_from_mib(request):
    """
    The simulator (integration_tests/snmpsim/data/public.snmprec) answers with an
    INTEGER for cucsComputeRackUnitModel.1, which the MIB declares as SnmpAdminString,
    and with a normal string for cucsComputeRackUnitSerial.1.
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile = {
        "value_type_differs_from_mib": {
            "frequency": 5,
            "varBinds": [
                yaml_escape_list(
                    sq("CISCO-UNIFIED-COMPUTING-COMPUTE-MIB"),
                    sq("cucsComputeRackUnitModel"),
                ),
                yaml_escape_list(
                    sq("CISCO-UNIFIED-COMPUTING-COMPUTE-MIB"),
                    sq("cucsComputeRackUnitSerial"),
                ),
            ],
        }
    }
    inventory_record = (
        f"{trap_external_ip},1166,2c,public,,,600,value_type_differs_from_mib,,"
    )

    if str(deployment) == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s([inventory_record], "inventory.yaml")
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        update_inventory_compose([inventory_record])
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if str(deployment) == "microk8s":
        update_file_microk8s([f"{inventory_record}t"], "inventory.yaml")
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose([f"{inventory_record}t"])
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_value_type_differs_from_mib")
@pytest.mark.part1
class TestValueTypeDiffersFromMib:
    """
    A value whose SNMP type differs from the type declared in its MIB must not make
    the poll fail: before the fix pysnmp raised
    AttributeError: 'SnmpAdminString' object has no attribute 'getNamedValues'
    and no data from the poll reached Splunk.
    """

    def test_value_with_unexpected_type_is_kept(self, setup_splunk):
        search_string = f"""search index=netops sourcetype="sc4snmp:event"
        "CISCO-UNIFIED-COMPUTING-COMPUTE-MIB.cucsComputeRackUnitModel" """
        logger.info("Integration test: INTEGER sent for an SnmpAdminString object")
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_other_values_from_the_same_poll_are_kept(self, setup_splunk):
        search_string = f"""search index=netops sourcetype="sc4snmp:event"
        "CISCO-UNIFIED-COMPUTING-COMPUTE-MIB.cucsComputeRackUnitSerial" "FCH12345ABC" """
        logger.info("Integration test: values next to a mismatched value are kept")
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_profiles(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile = {
        "new_profile": {"frequency": 7, "varBinds": [yaml_escape_list(sq("IP-MIB"))]},
        "generic_switch": {
            "frequency": 5,
            "varBinds": [yaml_escape_list(sq("UDP-MIB"))],
        },
    }
    if deployment == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,new_profile;generic_switch,,"],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        update_inventory_compose(
            [f"{trap_external_ip},,2c,public,,,600,new_profile;generic_switch,,"]
        )
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,new_profile;generic_switch,,t"],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [f"{trap_external_ip},,2c,public,,,600,new_profile;generic_switch,,t"]
        )
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_profiles")
@pytest.mark.part1
class TestProfilesWorkflow:
    def test_add_new_profile_and_reload(self, setup_splunk):
        search_string = """| mpreview index=netmetrics| spath profiles | search profiles=new_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_disable_one_profile_and_reload(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        deployment = request.config.getoption("sc4snmp_deployment")
        logger.info("Integration test for deleting one profile and reloading")
        profile = {
            "new_profile": {
                "frequency": 7,
                "varBinds": [yaml_escape_list(sq("IP-MIB"))],
            }
        }
        if deployment == "microk8s":
            update_profiles_microk8s(profile)
            update_file_microk8s(
                [f"{trap_external_ip},,2c,public,,,600,new_profile,,"], "inventory.yaml"
            )
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_profiles_compose(profile)
            update_inventory_compose(
                [f"{trap_external_ip},,2c,public,,,600,new_profile,,"]
            )
            upgrade_docker_compose()
        time.sleep(70)
        search_string = """| mpreview index=netmetrics| spath profiles | search profiles=generic_switch earliest=-20s """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 0
        assert metric_count == 0

    def test_delete_inventory_line(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        deployment = request.config.getoption("sc4snmp_deployment")
        logger.info("Integration test for deleting one profile and reloading")
        if deployment == "microk8s":
            update_file_microk8s(
                [f"{trap_external_ip},,2c,public,,,600,new_profile,,t"],
                "inventory.yaml",
            )
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_inventory_compose(
                [f"{trap_external_ip},,2c,public,,,600,new_profile,,t"]
            )
            upgrade_docker_compose()
        time.sleep(40)
        search_string = """| mpreview index=netmetrics earliest=-20s """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 0
        assert metric_count == 0


@pytest.fixture(scope="class")
def setup_smart_profiles(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    logger.info("Integration test for fields smart profiles")
    profile = {
        "smart_profile_field": {
            "frequency": 5,
            "condition": {
                "type": "field",
                "field": "SNMPv2-MIB.sysDescr",
                "patterns": [".*zeus.*"],
            },
            "varBinds": [
                yaml_escape_list(sq("IP-MIB"), sq("icmpOutDestUnreachs"), 0),
                yaml_escape_list(sq("IP-MIB"), sq("icmpOutEchoReps"), 0),
            ],
        }
    }
    if deployment == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,,t,"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,600,,t,"])
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,,t,t"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,600,,t,t"])
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_smart_profiles")
@pytest.mark.part1
class TestSmartProfiles:
    def test_smart_profiles_field(self, setup_splunk):
        search_string = """| mpreview index=netmetrics earliest=-30s | spath profiles | search profiles=smart_profile_field frequency=5 | search icmpOutDestUnreachs """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_smart_profiles_custom_translations(self, setup_splunk):
        logger.info(
            "Integration test for fields base smart profiles with custom translations"
        )
        search_string_base = """| mpreview index=netmetrics| spath profiles | search profiles=smart_profile_field | search myCustomName1 """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string_base, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_smart_profiles_base(self, setup_splunk):
        logger.info("Integration test for fields base smart profiles")
        time.sleep(300)
        search_string_baseIF = (
            """| mpreview index=netmetrics| spath profiles | search profiles=BaseIF """
        )
        search_string_baseUpTime = """| mpreview index=netmetrics| spath profiles | search profiles=BaseUpTime """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string_baseIF
        )
        assert result_count > 0
        assert metric_count > 0
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string_baseUpTime
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture
def setup_modify_profile(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile_name, frequency, smart_profiles = getattr(
        request, "param", ("test_modify", 5, False)
    )
    profile = {
        profile_name: {
            "frequency": frequency,
            "varBinds": [yaml_escape_list(sq("UDP-MIB"))],
        },
    }
    if smart_profiles:
        profile[profile_name]["condition"] = {
            "type": "field",
            "field": "SNMPv2-MIB.sysDescr",
            "patterns": [".*zeus.*"],
        }
    assigned_profile = "" if smart_profiles else profile_name
    inventory_record = (
        f"{trap_external_ip},,2c,public,,,600,{assigned_profile},"
        f"{str(smart_profiles).lower()},"
    )
    earliest = int(time.time())
    try:
        if deployment == "microk8s":
            update_profiles_microk8s(profile)
            update_file_microk8s([inventory_record], "inventory.yaml")
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_profiles_compose(profile)
            update_inventory_compose([inventory_record])
            upgrade_docker_compose()
        time.sleep(30)
        yield profile_name, earliest
    finally:
        if deployment == "microk8s":
            update_file_microk8s([f"{inventory_record}t"], "inventory.yaml")
            upgrade_helm_microk8s(["inventory.yaml"])
        else:
            update_inventory_compose([f"{inventory_record}t"])
            upgrade_docker_compose()
        time.sleep(20)


@pytest.mark.part2
@pytest.mark.parametrize(
    "setup_modify_profile",
    [
        pytest.param(("minimum_frequency_normal", 4, False), id="normal"),
        pytest.param(("minimum_frequency_smart", 4, True), id="smart"),
    ],
    indirect=True,
)
def test_profile_frequency_below_minimum_is_set_to_five_seconds(
    setup_modify_profile, setup_splunk
):
    profile_name, earliest = setup_modify_profile
    result_count, metric_count = wait_for_splunk_search(
        setup_splunk,
        f"| mpreview index=netmetrics earliest={earliest} | spath profiles "
        f"| search profiles={profile_name} frequency=5 | search UDP-MIB",
        f"{profile_name} metrics with frequency=5",
        timeout=180,
    )
    assert result_count > 0
    assert metric_count > 0


@pytest.mark.usefixtures("setup_modify_profile")
@pytest.mark.part2
class TestModifyProfilesFrequency:
    def test_sanity_frequency_field(self, setup_splunk):
        search_string = """| mpreview index=netmetrics earliest=-30s | search profiles=test_modify frequency=5 """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 3
        )
        assert result_count > 0
        assert metric_count > 0

    def test_modify_frequency_field(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        deployment = request.config.getoption("sc4snmp_deployment")
        profile = {
            "test_modify": {
                "frequency": 7,
                "varBinds": [yaml_escape_list(sq("UDP-MIB"))],
            },
        }
        if deployment == "microk8s":
            update_profiles_microk8s(profile)
            update_file_microk8s(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,t"],
                "inventory.yaml",
            )
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_profiles_compose(profile)
            update_inventory_compose(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,t"]
            )
            upgrade_docker_compose()

        time.sleep(60)

        if deployment == "microk8s":
            update_file_microk8s(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,"],
                "inventory.yaml",
            )
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_inventory_compose(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,"]
            )
            upgrade_docker_compose()

        time.sleep(30)
        search_string = """| mpreview index=netmetrics earliest=-30s | search profiles=test_modify frequency=7 """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 8
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.mark.usefixtures("setup_modify_profile")
@pytest.mark.part2
class TestModifyProfilesVarBinds:
    def test_sanity_varBinds_field(self, setup_splunk):
        search_string = """| mpreview index=netmetrics earliest=-30s | search profiles=test_modify UDP-MIB"""
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_modify_varBinds_field(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        deployment = request.config.getoption("sc4snmp_deployment")
        profile = {
            "test_modify": {
                "frequency": 7,
                "varBinds": [
                    yaml_escape_list(sq("TCP-MIB")),
                    yaml_escape_list(sq("IP-MIB"), sq("icmpOutDestUnreachs"), 0),
                    yaml_escape_list(sq("UCD-SNMP-MIB"), sq("laIndex")),
                ],
            },
        }
        if deployment == "microk8s":
            update_profiles_microk8s(profile)
            update_file_microk8s(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,t"],
                "inventory.yaml",
            )
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_profiles_compose(profile)
            update_inventory_compose(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,t"]
            )
            upgrade_docker_compose()

        time.sleep(60)

        if deployment == "microk8s":
            update_file_microk8s(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,"],
                "inventory.yaml",
            )
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
        else:
            update_inventory_compose(
                [f"{trap_external_ip},,2c,public,,,600,test_modify,f,"]
            )
            upgrade_docker_compose()

        time.sleep(20)
        search_string = """| mpreview index=netmetrics earliest=-15s | search profiles=test_modify TCP-MIB """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0
        search_string = """| mpreview index=netmetrics  earliest=-15s | search profiles=test_modify | search icmpOutDestUnreachs """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0
        search_string = """| mpreview index=netmetrics earliest=-20s | search  laIndex | dedup metric_name:sc4snmp.UCD-SNMP-MIB.laIndex """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 3
        assert metric_count == 3


@pytest.fixture
def setup_small_walk(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile = {
        "walk1": {
            "condition": {"type": "walk"},
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,20,walk1,f,"], "inventory2.yaml"
        )
        upgrade_helm_microk8s(["inventory2.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        upgrade_env_compose("ENABLE_FULL_WALK", "false")
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,20,walk1,f,"])
        upgrade_docker_compose()

    time.sleep(30)

    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,20,walk1,f,t"], "inventory2.yaml"
        )
        upgrade_helm_microk8s(["inventory2.yaml"])
    else:
        upgrade_env_compose("ENABLE_FULL_WALK", "true")
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,20,walk1,f,t"])
        upgrade_docker_compose()

    time.sleep(20)


@pytest.mark.usefixtures("setup_small_walk")
@pytest.mark.part2
class TestSmallWalk:
    def test_check_if_walk_scope_was_smaller(self, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics earliest=-20s | search metric_name=sc4snmp.TCP-MIB.* """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 1
        )
        assert result_count == 0
        assert metric_count == 0
        search_string = (
            """| mpreview index=netmetrics earliest=-20s | search "IP-MIB" """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture
def setup_small_walk_with_full_walk_enabled(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile = {
        "walk1": {
            "condition": {"type": "walk"},
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
    }
    if deployment == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,20,walk1,f,"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        upgrade_env_compose("ENABLE_FULL_WALK", "true")
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,20,walk1,f,"])
        upgrade_docker_compose()
    time.sleep(20)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,20,walk1,f,t"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,20,walk1,f,t"])
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_small_walk_with_full_walk_enabled")
@pytest.mark.part2
class TestSmallWalkWithFullWalkEnabled:
    def test_check_if_full_walk_is_done_with_profile_set(self, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics earliest=-40s | search "TCP-MIB" """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 1
        )
        assert result_count > 0
        assert metric_count > 0
        search_string = (
            """| mpreview index=netmetrics earliest=-40s | search "IP-MIB" """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture
def setup_partial_walk(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")

    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,20,,f,"], "inventory2.yaml"
        )
        upgrade_helm_microk8s(["inventory2.yaml", "profiles.yaml"])
    else:
        upgrade_env_compose("ENABLE_FULL_WALK", "false")
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,20,,f,"])
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,20,,f,t"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        upgrade_env_compose("ENABLE_FULL_WALK", "true")
        update_inventory_compose([f"{trap_external_ip},,2c,public,,,20,,f,"])
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_partial_walk")
@pytest.mark.part2
class TestPartialWalk:
    def test_check_if_partial_walk_is_done(self, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics earliest=-20s | search metric_name=sc4snmp.TCP-MIB.* """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 1
        )
        assert result_count == 0
        assert metric_count == 0
        search_string = """| mpreview index=netmetrics earliest=-20s | search metric_name=sc4snmp.IP-MIB.* """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 0
        assert metric_count == 0
        search_string = (
            """| mpreview index=netmetrics earliest=-20s | search "SNMPv2-MIB" """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture()
def setup_v3_connection(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    time.sleep(60)
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},1161,3,,sv3poller,,20,v3profile,f,"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        profile = {
            "v3profile": {
                "frequency": 5,
                "varBinds": [
                    yaml_escape_list(sq("IF-MIB")),
                    yaml_escape_list(sq("TCP-MIB")),
                    yaml_escape_list(sq("UDP-MIB")),
                ],
            },
        }
        update_profiles_compose(profile)
        update_inventory_compose(
            [f"{trap_external_ip},1161,3,,sv3poller,,20,v3profile,f,"]
        )
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [f"{trap_external_ip},1161,3,,sv3poller,,20,v3profile,f,t"],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [f"{trap_external_ip},1161,3,,sv3poller,,20,v3profile,f,t"]
        )
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_v3_connection")
@pytest.mark.part2
class TestSNMPv3Connection:
    def test_snmpv3_walk(self, setup_splunk):
        time.sleep(200)
        search_string = """| mpreview index=netmetrics | search profiles=v3profile"""
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_groups(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "single_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
        "routers_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
        "switches_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
    }
    groups = {
        "routers": [
            {"address": trap_external_ip, "port": 1163},
            {"address": trap_external_ip, "port": 1164},
        ],
        "switches": [
            {"address": trap_external_ip},
            {"address": trap_external_ip, "port": 1162},
        ],
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_groups_microk8s(groups)
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,",
                f"routers,,2c,public,,,600,routers_profile,,",
                f"switches,,2c,public,,,600,switches_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml", "groups.yaml"])
    else:
        update_profiles_compose(profiles)
        update_groups_compose(groups)
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,",
                f"routers,,2c,public,,,600,routers_profile,,",
                f"switches,,2c,public,,,600,switches_profile,,",
            ]
        )
        upgrade_docker_compose()

    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,t",
                f"routers,,2c,public,,,600,routers_profile,,t",
                f"switches,,2c,public,,,600,switches_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,t",
                f"routers,,2c,public,,,600,routers_profile,,t",
                f"switches,,2c,public,,,600,switches_profile,,t",
            ]
        )
        upgrade_docker_compose()
    time.sleep(100)


@pytest.mark.usefixtures("setup_groups")
@pytest.mark.part3
class TestGroupsInventory:
    def test_ip_address_inventory(self, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=single_profile"""
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_switches_group(self, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=switches_profile"""
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_routers_group(self, setup_splunk):
        time.sleep(30)
        search_string = """| mpreview index=netmetrics | search profiles=routers_profile | stats dc(event) by host"""
        result_count, _ = run_retried_single_search(setup_splunk, search_string, 2)
        assert result_count == 2

    def test_edit_routers_group(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        deployment = request.config.getoption("sc4snmp_deployment")
        new_groups = {
            "routers": [{"address": trap_external_ip, "port": 1164}],
            "switches": [
                {"address": trap_external_ip},
                {"address": trap_external_ip, "port": 1162},
            ],
        }
        if deployment == "microk8s":
            update_groups_microk8s(new_groups)
            upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml", "groups.yaml"])
        else:
            update_groups_compose(new_groups)
            upgrade_docker_compose()

        time.sleep(60)
        search_string = f"""| mpreview index=netmetrics earliest=-20s | search profiles=routers_profile host="{trap_external_ip}:1163" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 1
        )
        assert result_count == 0
        assert metric_count == 0


@pytest.fixture(scope="class")
def setup_single_ang_group(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "single_profile_1": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
        "single_profile_2": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
        "switches_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
    }
    groups = {
        "switches": [
            {"address": trap_external_ip, "port": 1162},
        ],
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_groups_microk8s(groups)
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile_1,,",
                f"{trap_external_ip},1162,2c,public,,,600,single_profile_2,,",
                f"switches,,2c,public,,,600,switches_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml", "groups.yaml"])
    else:
        update_profiles_compose(profiles)
        update_groups_compose(groups)
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile_1,,",
                f"{trap_external_ip},1162,2c,public,,,600,single_profile_2,,",
                f"switches,,2c,public,,,600,switches_profile,,",
            ]
        )
        upgrade_docker_compose()

    time.sleep(120)
    yield

    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile_1,,t",
                f"{trap_external_ip},1162,2c,public,,,600,single_profile_2,,t",
                f"switches,,2c,public,,,600,switches_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile_1,,t",
                f"{trap_external_ip},1162,2c,public,,,600,single_profile_2,,t",
                f"switches,,2c,public,,,600,switches_profile,,t",
            ]
        )
        upgrade_docker_compose()
    time.sleep(100)


@pytest.mark.usefixtures("setup_single_ang_group")
@pytest.mark.part3
class TestIgnoreSingleIfInGroup:
    def test_host_from_group(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        time.sleep(20)
        search_string = f"""| mpreview index=netmetrics | search profiles=switches_profile AND host="{trap_external_ip}:1162" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_inline_host_not_present_in_group(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        time.sleep(20)
        search_string = f"""| mpreview index=netmetrics | search profiles=single_profile_1 AND host="{trap_external_ip}:1165" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_inline_host_present_in_group(self, request, setup_splunk):
        trap_external_ip = request.config.getoption("trap_external_ip")
        time.sleep(20)
        search_string = f"""| mpreview index=netmetrics | search profiles=single_profile_2 AND host="{trap_external_ip}:1162" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 1
        )
        assert result_count == 0
        assert metric_count == 0


@pytest.fixture(scope="class")
def setup_single_gt_and_lt_profiles(request):
    """
    Expected values for IF-MIB.ifIndex:
        - IF-MIB.ifIndex.1 = 21
        - IF-MIB.ifIndex.2 = 10

    gt_profile should result in polling IF-MIB.ifOutDiscards.1
    lt_profile should result in polling IF-MIB.ifOutDiscards.2
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "gt_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("gt"), "value": 20}
            ],
        },
        "lt_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("lt"), "value": 20}
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,gt_profile;lt_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [f"{trap_external_ip},1166,2c,public,,,600,gt_profile;lt_profile,,"]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,gt_profile;lt_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [f"{trap_external_ip},1166,2c,public,,,600,gt_profile;lt_profile,,t"]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_single_gt_and_lt_profiles")
@pytest.mark.part3
class TestSingleGtAndLtCorrectCondition:
    def test_gt_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics | search profiles=gt_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_lt_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics | search profiles=lt_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_single_in_and_equals_profiles(request):
    """
    Expected values for IF-MIB.ifDescr:
        - IF-MIB.ifDescr.1 = lo
        - IF-MIB.ifDescr.2 = eth0

    in_profile should result in polling IF-MIB.ifOutDiscards.2
    equals_profile should result in polling IF-MIB.ifOutDiscards.1
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "in_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("in"),
                    "value": [dq("eth0"), dq("test value")],
                }
            ],
        },
        "equals_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("equals"),
                    "value": dq("lo"),
                }
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,in_profile;equals_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [f"{trap_external_ip},1166,2c,public,,,600,in_profile;equals_profile,,"]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,in_profile;equals_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [f"{trap_external_ip},1166,2c,public,,,600,in_profile;equals_profile,,t"]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_single_in_and_equals_profiles")
@pytest.mark.part4
class TestSingleInAndEqualsCorrectCondition:
    def test_in_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics | search profiles=in_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_equals_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=equals_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_single_regex_and_options_profiles(request):
    """
    Expected values for IF-MIB.ifDescr:
        - IF-MIB.ifDescr = lo
        - IF-MIB.ifDescr = eth0

    regex_profile should result in polling IF-MIB.ifDescr
    options_profile should result in polling IF-MIB.ifDescr
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "regex_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("regex"),
                    "value": dq(".o"),
                }
            ],
        },
        "options_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("regex"),
                    "value": dq(".TH0/i"),
                }
            ],
        },
    }
    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,regex_profile;options_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [f"{trap_external_ip},1166,2c,public,,,600,regex_profile;options_profile,,"]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,regex_profile;options_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,regex_profile;options_profile,,t"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_single_regex_and_options_profiles")
@pytest.mark.part4
class TestSingleRegexCorrectCondition:
    def test_regex_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=regex_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_regex_with_options_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=options_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_single_gt_and_lt_profiles_with_negation(request):
    """
    Expected values for IF-MIB.ifIndex:
        - IF-MIB.ifIndex.1 = 21
        - IF-MIB.ifIndex.2 = 10

    not_gt_profile should result in polling IF-MIB.ifOutDiscards.1
    not_lt_profile should result in polling IF-MIB.ifOutDiscards.2
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "not_gt_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifIndex",
                    "operation": dq("gt"),
                    "value": 20,
                    "negate_operation": dq("true"),
                }
            ],
        },
        "not_lt_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifIndex",
                    "operation": dq("lt"),
                    "value": 20,
                    "negate_operation": dq("true"),
                }
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_gt_profile;not_lt_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [f"{trap_external_ip},1166,2c,public,,,600,not_gt_profile;not_lt_profile,,"]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_gt_profile;not_lt_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_gt_profile;not_lt_profile,,t"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_single_gt_and_lt_profiles_with_negation")
@pytest.mark.part4
class TestSingleGtAndLtWithNegationCorrectCondition:
    def test_not_gt_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=not_gt_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_not_lt_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=not_lt_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_single_in_and_equals_profiles_with_negation(request):
    """
    Expected values for IF-MIB.ifDescr:
        - IF-MIB.ifDescr.1 = lo
        - IF-MIB.ifDescr.2 = eth0

    not_in_profile should result in polling IF-MIB.ifOutDiscards.2
    not_equals_profile should result in polling IF-MIB.ifOutDiscards.1
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "not_in_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("in"),
                    "value": [dq("lo"), dq("test value")],
                    "negate_operation": dq("true"),
                }
            ],
        },
        "not_equals_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("equals"),
                    "value": dq("eth0"),
                    "negate_operation": dq("true"),
                }
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_in_profile;not_equals_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_in_profile;not_equals_profile,,"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_in_profile;not_equals_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_in_profile;not_equals_profile,,t"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_single_in_and_equals_profiles_with_negation")
@pytest.mark.part4
class TestSingleInAndEqualsWithNegationCorrectCondition:
    def test_not_in_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=not_in_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_not_equals_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=not_equals_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_single_regex_and_options_profiles_with_negation(request):
    """
    Expected values for IF-MIB.ifDescr:
        - IF-MIB.ifDescr = lo
        - IF-MIB.ifDescr = eth0

    not_regex_profile should result in polling IF-MIB.ifDescr
    not_options_profile should result in polling IF-MIB.ifDescr
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "not_regex_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("regex"),
                    "value": dq("e.h0"),
                    "negate_operation": dq("true"),
                }
            ],
        },
        "not_options_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("regex"),
                    "value": dq("L./i"),
                    "negate_operation": dq("true"),
                }
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_regex_profile;not_options_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_regex_profile;not_options_profile,,"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_regex_profile;not_options_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,not_regex_profile;not_options_profile,,t"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_single_regex_and_options_profiles_with_negation")
@pytest.mark.part5
class TestSingleRegexWithNegationCorrectCondition:
    def test_not_regex_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=not_regex_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_not_regex_with_options_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=not_options_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_multiple_conditions_profiles(request):
    """
    Expected values for IF-MIB.ifDescr:
        - IF-MIB.ifDescr.1 = lo
        - IF-MIB.ifDescr.2 = eth0

    Expected values for IF-MIB.ifIndex:
        - IF-MIB.ifIndex.1 = 21
        - IF-MIB.ifIndex.2 = 10

    gt_and_equals_profile should result in polling IF-MIB.ifOutDiscards.1
    lt_and_in_profile should result in polling IF-MIB.ifOutDiscards.2
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "gt_and_equals_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("gt"), "value": 20},
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("equals"),
                    "value": dq("lo"),
                },
            ],
        },
        "lt_and_in_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("lt"), "value": 20},
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("in"),
                    "value": [dq("eth0"), dq("test value")],
                },
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,gt_and_equals_profile;lt_and_in_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,gt_and_equals_profile;lt_and_in_profile,,"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,gt_and_equals_profile;lt_and_in_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,gt_and_equals_profile;lt_and_in_profile,,t"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_multiple_conditions_profiles")
@pytest.mark.part5
class TestMultipleCorrectConditions:
    def test_gt_and_equals_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=gt_and_equals_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

    def test_lt_and_in_profile(self, request, setup_splunk):
        time.sleep(20)
        search_string = (
            """| mpreview index=netmetrics | search profiles=lt_and_in_profile """
        )
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0


@pytest.fixture(scope="class")
def setup_wrong_conditions_profiles(request):
    """
    Expected values for IF-MIB.ifDescr:
        - IF-MIB.ifDescr.1 = lo
        - IF-MIB.ifDescr.2 = eth0

    Expected values for IF-MIB.ifIndex:
        - IF-MIB.ifIndex.1 = 21
        - IF-MIB.ifIndex.2 = 10

    None of the profiles below should poll anything.
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "wrong_gt_and_equals_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("gt"), "value": 20},
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("equals"),
                    "value": dq("eth0"),
                },
            ],
        },
        "wrong_lt_and_in_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("lt"), "value": 20},
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("in"),
                    "value": [dq("test value 1"), dq("test value 2")],
                },
            ],
        },
        "wrong_equals_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("equals"), "value": 200}
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,wrong_gt_and_equals_profile;wrong_lt_and_in_profile;wrong_equals_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,wrong_gt_and_equals_profile;wrong_lt_and_in_profile;wrong_equals_profile,,"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1166,2c,public,,,600,wrong_gt_and_equals_profile;wrong_lt_and_in_profile;wrong_equals_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1166,2c,public,,,600,wrong_gt_and_equals_profile;wrong_lt_and_in_profile;wrong_equals_profile,,t"
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_wrong_conditions_profiles")
@pytest.mark.part5
class TestWrongConditions:
    def test_wrong_profiles(self, request, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics | search profiles=wrong_gt_and_equals_profile OR profiles=wrong_lt_and_in_profile OR profiles=wrong_equals_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 0
        assert metric_count == 0


@pytest.fixture(scope="class")
def setup_misconfigured_profiles(request):
    """
    None of the profiles below should poll anything.
    """
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "no_varbinds_profile": {
            "frequency": 7,
            "varBinds": [],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("gt"), "value": 20},
                {
                    "field": "IF-MIB.ifDescr",
                    "operation": dq("equals"),
                    "value": dq("eth0"),
                },
            ],
        },
        "no_operation_key_in_condition_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("lt"), "value": 20},
                {
                    "field": "IF-MIB.ifDescr",
                    "value": [dq("test value 1"), dq("test value 2")],
                },
            ],
        },
        "no_frequency_profile": {
            "varBinds": [yaml_escape_list(sq("IF-MIB"), sq("ifOutDiscards"))],
            "conditions": [
                {"field": "IF-MIB.ifIndex", "operation": dq("equals"), "value": 200}
            ],
        },
        "no_patterns_profile": {
            "frequency": 3,
            "condition": {
                "type": "field",
                "field": "SNMPv2-MIB.sysDescr",
            },
            "varBinds": [
                yaml_escape_list(sq("IP-MIB"), sq("icmpOutDestUnreachs"), 0),
                yaml_escape_list(sq("IP-MIB"), sq("icmpOutEchoReps"), 0),
            ],
        },
    }

    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,no_varbinds_profile;no_operation_key_in_condition_profile;no_frequency_profile;no_patterns_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profiles)
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,no_varbinds_profile;no_operation_key_in_condition_profile;no_frequency_profile;no_patterns_profile,,",
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,no_varbinds_profile;no_operation_key_in_condition_profile;no_frequency_profile;no_patterns_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,no_varbinds_profile;no_operation_key_in_condition_profile;no_frequency_profile;no_patterns_profile,,t",
            ]
        )
        upgrade_docker_compose()
    time.sleep(120)


@pytest.mark.usefixtures("setup_misconfigured_profiles")
@pytest.mark.part6
class TestMisconfiguredProfiles:
    def test_wrong_profiles(self, request, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics | search profiles=no_varbinds_profile OR profiles=no_operation_key_in_condition_profile OR profiles=no_frequency_profile OR profiles=no_patterns_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 0
        assert metric_count == 0


@pytest.fixture(scope="class")
def setup_misconfigured_groups(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profiles = {
        "routers_wrong_group_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
        "switches_wrong_group_profile": {
            "frequency": 7,
            "varBinds": [yaml_escape_list(sq("IP-MIB"))],
        },
    }
    groups = {
        "routers": [
            {"address": trap_external_ip, "port": 1163},
            {"address": trap_external_ip, "port": 1164, "wrong_key": 1},
        ],
        "switches": [
            {"addre": trap_external_ip},
            {"address": trap_external_ip, "port": 1162},
        ],
    }
    if deployment == "microk8s":
        update_profiles_microk8s(profiles)
        update_groups_microk8s(groups)
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,",
                f"routers,,2c,public,,,600,routers_wrong_group_profile,,",
                f"switches,,2c,public,,,600,switches_wrong_group_profile,,",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml", "groups.yaml"])
    else:
        update_profiles_compose(profiles)
        update_groups_compose(groups)
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,",
                f"routers,,2c,public,,,600,routers_wrong_group_profile,,",
                f"switches,,2c,public,,,600,switches_wrong_group_profile,,",
            ]
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    time.sleep(120)
    yield
    if deployment == "microk8s":
        update_file_microk8s(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,t",
                f"routers,,2c,public,,,600,routers_wrong_group_profile,,t",
                f"switches,,2c,public,,,600,switches_wrong_group_profile,,t",
            ],
            "inventory.yaml",
        )
        upgrade_helm_microk8s(["inventory.yaml"])
    else:
        update_inventory_compose(
            [
                f"{trap_external_ip},1165,2c,public,,,600,single_profile,,t",
                f"routers,,2c,public,,,600,routers_wrong_group_profile,,t",
                f"switches,,2c,public,,,600,switches_wrong_group_profile,,t",
            ]
        )
        upgrade_docker_compose()
    time.sleep(100)


@pytest.mark.usefixtures("setup_misconfigured_groups")
@pytest.mark.part6
class TestMisconfiguredGroups:
    def test_wrong_groups(self, request, setup_splunk):
        time.sleep(20)
        search_string = """| mpreview index=netmetrics | search profiles=routers_wrong_group_profile OR profiles=routers_wrong_group_profile """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count == 0
        assert metric_count == 0


def run_retried_single_search(
    setup_splunk,
    search_string,
    retries=SPLUNK_RESULT_RETRIES,
    wait=SPLUNK_RESULT_RETRY_WAIT,
):
    for attempt in range(retries + 1):
        result_count, metric_count = splunk_single_search(setup_splunk, search_string)
        if result_count or metric_count:
            return result_count, metric_count
        if attempt < retries:
            logger.info(
                f"Attempt {attempt + 1}/{retries + 1}: no results. "
                f"Waiting {wait}s..."
            )
            time.sleep(wait)
    return 0, 0


@pytest.mark.part6
def test_poller_new_local_mib_is_unresolved_before_worker_restart(
    hvr_poller_mib_environment, setup_splunk
):
    deployment, target = hvr_poller_mib_environment
    started_at = datetime.now(timezone.utc)
    earliest = int(started_at.timestamp())
    log_start = started_at.isoformat().replace("+00:00", "Z")

    _wait_for_poller_field(
        setup_splunk,
        target,
        HVR_POLLER_CONTROL_FIELD,
        HVR_POLLER_CONTROL_VALUE,
        earliest,
    )
    _assert_poller_field_absent(
        setup_splunk,
        target,
        HVR_POLLER_FIELD,
        HVR_POLLER_VALUE,
        earliest,
    )
    wait_for_mib_refresh_worker_log(
        deployment,
        "poller",
        log_start,
        ("no mib found", HVR_POLLER_OID, f"from {target}"),
        f"worker-poller to report an unresolved {HVR_POLLER_OID} "
        f"lookup from {target}",
    )


@pytest.mark.part6
def test_poller_new_local_mib_is_resolved_after_worker_restart(
    hvr_poller_mib_environment, setup_splunk
):
    deployment, target = hvr_poller_mib_environment
    earliest = int(time.time())

    restart_worker_for_mib_index_refresh(deployment, "poller")

    _wait_for_poller_field(
        setup_splunk,
        target,
        HVR_POLLER_FIELD,
        HVR_POLLER_VALUE,
        earliest,
    )


@pytest.fixture(scope="class")
def setup_rebuild(request):
    trap_external_ip = request.config.getoption("trap_external_ip")
    deployment = request.config.getoption("sc4snmp_deployment")
    profile = {
        "rebuild_profile": {
            "frequency": 5,
            "varBinds": [yaml_escape_list(sq("TCP-MIB"))],
        }
    }

    if str(deployment) == "microk8s":
        update_profiles_microk8s(profile)
        update_file_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,rebuild_profile,,"], "inventory.yaml"
        )
        upgrade_helm_microk8s(["inventory.yaml", "profiles.yaml"])
    else:
        update_profiles_compose(profile)
        update_inventory_compose(
            [f"{trap_external_ip},,2c,public,,,600,rebuild_profile,,"]
        )
        upgrade_docker_compose()
    time.sleep(30)
    yield
    if str(deployment) == "microk8s":
        upgrade_helm_microk8s(
            [f"{trap_external_ip},,2c,public,,,600,rebuild_profile,,t"]
        )
    else:
        update_inventory_compose(
            [f"{trap_external_ip},,2c,public,,,600,rebuild_profile,,t"]
        )
        upgrade_docker_compose()
    time.sleep(20)


@pytest.mark.usefixtures("setup_rebuild")
@pytest.mark.part6
class TestRebuildWithoutConfigChange:
    """
    Reproduces the reported scenario: the environment is rebuilt from scratch (all pods /
    containers deleted, Redis wiped) while the MongoDB volume/PVC survives untouched, and no
    inventory/profile/group config is changed. Polling must resume on its own, without any
    edit made through the UI.
    """

    def test_polling_resumes_after_rebuild_without_config_change(
        self, request, setup_splunk
    ):
        search_string = """| mpreview index=netmetrics | search profiles=rebuild_profile
        | search "TCP-MIB" """

        # Sanity check: metrics are flowing for the profile before the rebuild.
        result_count, metric_count = run_retried_single_search(
            setup_splunk, search_string, 2
        )
        assert result_count > 0
        assert metric_count > 0

        deployment = request.config.getoption("sc4snmp_deployment")
        logger.info(
            "Simulating a rebuild that wipes Redis/RedBeat but preserves the Mongo "
            "volume, with no inventory/profile/group config change"
        )
        if str(deployment) == "microk8s":
            rebuild_stack_preserve_mongo_microk8s()
        else:
            rebuild_stack_preserve_mongo_compose()
        time.sleep(60)

        # Metrics must resume for the same profile with a recent time window, even though
        # nothing was changed in the UI/config after the rebuild.
        recent_search_string = """| mpreview index=netmetrics earliest=-3m | search profiles=rebuild_profile
        | search "TCP-MIB" """
        result_count, metric_count = run_retried_single_search(
            setup_splunk, recent_search_string, 5, wait=30
        )
        assert result_count > 0
        assert metric_count > 0

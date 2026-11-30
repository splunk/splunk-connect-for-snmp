import json
import time

import pytest

from integration_tests.utils.mibserver import prepare_local_mib_environment
from integration_tests.utils.splunk_test_utils import (
    restart_worker_for_mib_index_refresh,
    wait_for_splunk_search,
)

LOCAL_MIB_SCALAR_VALUES = (
    ("sc4snmpTestObject", "local-mib-poller", 1),
    ("sc4snmpTestLevel", -5, 2),
    ("sc4snmpTestState", "ready-state", 3),
    ("sc4snmpTestBits", "first, ninth", 4),
    ("sc4snmpTestOid", "SC4SNMP-TEST-MIB::sc4snmpTestIdentity", 10),
    ("sc4snmpTestHex", "0xabcd", 12),
    ("sc4snmpTestBinary", "0xaa", 13),
)


@pytest.fixture(scope="module")
def local_mib_runtime_environment(request):
    deployment = request.config.getoption("sc4snmp_deployment")
    host = request.config.getoption("trap_external_ip")
    prepare_local_mib_environment(deployment)
    return deployment, host, f"{host}:1166"


@pytest.mark.mibserver
def test_poller_local_mib_scalar_get_and_restart(
    local_mib_runtime_environment, setup_splunk
):
    deployment, _, target = local_mib_runtime_environment
    earliest = int(time.time())
    conditions = " ".join(
        f'"SC4SNMP-TEST-MIB.{symbol}.value"={json.dumps(value)} '
        f'"SC4SNMP-TEST-MIB.{symbol}.oid"="1.3.6.1.4.1.99999.{oid}.0"'
        for symbol, value, oid in LOCAL_MIB_SCALAR_VALUES
    )

    def wait_for_scalar_event(since):
        wait_for_splunk_search(
            setup_splunk,
            f'search index="netops" sourcetype="sc4snmp:event" '
            f'host="{target}" earliest={since} {conditions} | head 1',
            "a local MIB scalar event with translated values and exact OIDs",
        )

    wait_for_scalar_event(earliest)
    restart_worker_for_mib_index_refresh(deployment, "poller")
    wait_for_scalar_event(int(time.time()) + 1)


@pytest.mark.mibserver
@pytest.mark.parametrize("mode", ["symbolic", "discovered"])
def test_poller_local_mib_walks_and_metrics(
    local_mib_runtime_environment, setup_splunk, mode
):
    _, _, target = local_mib_runtime_environment
    earliest = int(time.time())
    profile_filter = (
        'profiles="local_mib_symbolic" ' if mode == "symbolic" else "frequency=11 "
    )

    def wait_for_metrics(expected):
        conditions = " ".join(
            f'"{field}"={json.dumps(value)}' for field, value in expected.items()
        )
        wait_for_splunk_search(
            setup_splunk,
            f"| mpreview index=netmetrics earliest={earliest} "
            f'| search host="{target}" sourcetype="sc4snmp:metric" '
            f"{profile_filter}{conditions} | head 1",
            "local MIB metrics with matching row labels and values",
        )

    scalar_fields = {symbol: value for symbol, value, _ in LOCAL_MIB_SCALAR_VALUES}
    scalar_fields["sc4snmpTestAddress"] = "0.0.0.0"
    for symbol, value in (
        ("sc4snmpTestCounter", 12345),
        ("sc4snmpTestLargeCounter", 4294967301),
        ("sc4snmpTestGauge", 42),
        ("sc4snmpTestTicks", 123456),
        ("sc4snmpTestUnsigned", 17),
    ):
        wait_for_metrics(
            {f"metric_name:sc4snmp.SC4SNMP-TEST-MIB.{symbol}": value, **scalar_fields}
        )
    for label, base_value, augmented_value in (
        ("alpha", 4294967311, 73),
        ("beta", 4294967312, 74),
    ):
        wait_for_metrics(
            {
                "metric_name:sc4snmp.SC4SNMP-TEST-MIB.sc4snmpTestValue": base_value,
                "sc4snmpTestDescription": f"local-row-{label}",
            }
        )
        wait_for_metrics(
            {
                "metric_name:sc4snmp.SC4SNMP-TEST-EXT-MIB.sc4snmpTestExtra": augmented_value,
                "sc4snmpTestExtraLabel": f"local-augmented-{label}",
            }
        )

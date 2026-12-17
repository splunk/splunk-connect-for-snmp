import asyncio
import csv
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from pysnmp.hlapi.v3arch.asyncio import (
    USM_AUTH_HMAC96_SHA,
    USM_PRIV_CFB128_AES,
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    UsmUserData,
    get_cmd,
)

DISCOVERY_OUTPUT_DIR = Path(
    os.getenv(
        "AUTODISCOVERY_OUTPUT_DIR",
        Path(__file__).resolve().parents[1] / "discovery",
    )
)
DISCOVERY_CSV = DISCOVERY_OUTPUT_DIR / "discovery_devices.csv"
SIMULATOR_PROFILES = {
    "microk8s": {
        "namespace": "microk8s-agent-simulator",
        "prefixes": {
            "integration_v2c": "10.1.1",
            "integration_v3": "10.2.2",
        },
    },
    "docker-compose": {
        "namespace": "docker-agent-simulator",
        "prefixes": {
            "integration_v2c": "10.4.4",
            "integration_v3": "10.5.5",
        },
    },
}
DISCOVERY_VARIATIONS = {
    "integration_v2c": {
        "agent_prefix": "v1",
        "variation": "v2c",
        "version": "2c",
        "community": "public",
        "secret": "",
        "group": "autodiscovery-v2c",
    },
    "integration_v3": {
        "agent_prefix": "v2",
        "variation": "v3",
        "version": "3",
        "community": "",
        "secret": "autodiscovery-v3-sha-aes",
        "group": "autodiscovery-v3-sha",
    },
}
AGENTS_PER_VARIATION = 3
SUBNET_PREFIX_LENGTH = 29
EXPECTED_DEVICE_COUNT = AGENTS_PER_VARIATION * len(DISCOVERY_VARIATIONS)
AUTODISCOVERY_PORT = 161
AUTODISCOVERY_COMPLETION_TIMEOUT = int(
    os.getenv("AUTODISCOVERY_COMPLETION_TIMEOUT", "500")
)
COMMAND_TIMEOUT = int(os.getenv("AUTODISCOVERY_COMMAND_TIMEOUT", "120"))
REMOVABLE_SIMULATOR_NAME = f"snmp-agent-v1-{AGENTS_PER_VARIATION:03d}"
OFFLINE_NETWORK_POLICY = "autodiscovery-offline-agent"


def build_expected_by_key(prefixes):
    assert (
        prefixes.keys() == DISCOVERY_VARIATIONS.keys()
    ), "Simulator prefix keys must exactly match discovery variation keys"
    expected = {}
    for discovery_key, variation in DISCOVERY_VARIATIONS.items():
        prefix = prefixes[discovery_key]
        details = variation.copy()
        agent_prefix = details.pop("agent_prefix")
        expected[discovery_key] = {
            "ips": {
                f"{prefix}.{index}" for index in range(1, AGENTS_PER_VARIATION + 1)
            },
            "names": {
                f"snmp-agent-{agent_prefix}-{index:03d}"
                for index in range(1, AGENTS_PER_VARIATION + 1)
            },
            "subnet": f"{prefix}.0/{SUBNET_PREFIX_LENGTH}",
            **details,
        }
    return expected


BASE_OID_SPECS = (
    ("SNMPv2-MIB", "sysDescr", 0),
    ("SNMPv2-MIB", "sysObjectID", 0),
    ("SNMPv2-MIB", "sysUpTime", 0),
    ("SNMPv2-MIB", "sysName", 0),
    ("1.3.6.1.2.1.2.1.0",),
)


@pytest.fixture(scope="module")
def deployment(request):
    return request.config.getoption("sc4snmp_deployment")


@pytest.fixture(scope="module")
def simulator_profile(deployment):
    assert deployment in SIMULATOR_PROFILES, f"Unsupported deployment: {deployment}"
    profile = SIMULATOR_PROFILES[deployment]
    return {
        **profile,
        "namespace": os.getenv(
            "AUTODISCOVERY_SIMULATOR_NAMESPACE", profile["namespace"]
        ),
    }


@pytest.fixture(scope="module")
def expected_by_key(simulator_profile):
    return build_expected_by_key(simulator_profile["prefixes"])


def read_discovery_rows():
    try:
        with DISCOVERY_CSV.open(newline="", encoding="utf-8") as csv_file:
            return list(csv.DictReader(csv_file))
    except (FileNotFoundError, csv.Error):
        # The worker rewrites the file under its own lock. A host-side read can
        # briefly overlap that replacement, so retry until the module timeout.
        return []


def rows_for_key(rows, discovery_key):
    return [row for row in rows if row.get("key") == discovery_key]


def ips_for_key(rows, discovery_key):
    return {row["ip"] for row in rows_for_key(rows, discovery_key)}


def has_complete_matrix(rows, deployed_agents):
    return len(rows) == EXPECTED_DEVICE_COUNT and all(
        ips_for_key(rows, discovery_key) == agents["ips"]
        for discovery_key, agents in deployed_agents.items()
    )


@pytest.fixture(scope="module")
def discovered_rows(deployed_agents):
    deadline = time.monotonic() + AUTODISCOVERY_COMPLETION_TIMEOUT
    last_rows = []
    while time.monotonic() < deadline:
        last_rows = read_discovery_rows()
        if has_complete_matrix(last_rows, deployed_agents):
            return last_rows
        time.sleep(2)

    pytest.fail(
        f"Autodiscovery did not produce the expected {EXPECTED_DEVICE_COUNT}-device "
        f"matrix within {AUTODISCOVERY_COMPLETION_TIMEOUT} seconds. "
        f"CSV={DISCOVERY_CSV}; rows={last_rows}"
    )


def run_checked(command, input_text=None, timeout=COMMAND_TIMEOUT):
    try:
        result = subprocess.run(
            command,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(
            f"Command timed out after {timeout} seconds: {' '.join(command)}\n"
            f"stdout: {error.stdout or ''}\nstderr: {error.stderr or ''}"
        )
    assert result.returncode == 0, (
        f"Command failed: {' '.join(command)}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    return result.stdout.strip()


@pytest.fixture(scope="module")
def deployed_agents(simulator_profile, expected_by_key):
    pods = json.loads(
        run_checked(
            [
                "sudo",
                "microk8s",
                "kubectl",
                "get",
                "pods",
                "-n",
                simulator_profile["namespace"],
                "-l",
                "sc4snmp.integration.autodiscovery=true",
                "-o",
                "json",
            ]
        )
    )["items"]

    key_by_variation = {
        expected["variation"]: discovery_key
        for discovery_key, expected in expected_by_key.items()
    }
    deployed = {
        discovery_key: {"ips": set(), "names": set()}
        for discovery_key in expected_by_key
    }
    for pod in pods:
        variation = pod["metadata"]["labels"]["variation"]
        discovery_key = key_by_variation.get(variation)
        assert discovery_key, f"Unexpected simulator variation: {variation}"
        deployed[discovery_key]["ips"].add(pod["status"].get("podIP", ""))
        deployed[discovery_key]["names"].add(pod["metadata"]["name"])

    assert len(pods) == EXPECTED_DEVICE_COUNT
    for discovery_key, expected in expected_by_key.items():
        assert deployed[discovery_key]["ips"] == expected["ips"]
        assert deployed[discovery_key]["names"] == expected["names"]

    return deployed


def discovery_worker_exec_prefix(deployment):
    if deployment == "microk8s":
        pod_name = run_checked(
            [
                "sudo",
                "microk8s",
                "kubectl",
                "get",
                "pod",
                "-n",
                "sc4snmp",
                "-l",
                "app.kubernetes.io/component=worker-discovery",
                "--field-selector=status.phase=Running",
                "-o",
                "jsonpath={.items[0].metadata.name}",
            ]
        )
        assert pod_name, "No running MicroK8s discovery worker found"
        return [
            "sudo",
            "microk8s",
            "kubectl",
            "exec",
            "-n",
            "sc4snmp",
            pod_name,
            "--",
        ]

    container_names = run_checked(
        [
            "sudo",
            "docker",
            "ps",
            "--filter",
            "label=com.docker.compose.service=worker-discovery",
            "--format",
            "{{.Names}}",
        ]
    ).splitlines()
    assert container_names, "No running Docker Compose discovery worker found"
    return ["sudo", "docker", "exec", container_names[0]]


def rerun_v2c_discovery(deployment, v2c_subnet):
    discovery_script = f"""
from splunk_connect_for_snmp.common.discovery_record import DiscoveryRecord
from splunk_connect_for_snmp.discovery.discovery_manager import Discovery
from splunk_connect_for_snmp.poller import app

record = DiscoveryRecord(
    discovery_name="integration_v2c",
    network_address="{v2c_subnet}",
    address=None,
    port={AUTODISCOVERY_PORT},
    version="2c",
    community="public",
    secret=None,
    security_engine="",
    frequency=21600,
    delete_already_discovered=True,
    device_rules=[{{
        "name": "integration-v2c-agents",
        "patterns": "*autodiscovery integration v2c*",
        "group": "autodiscovery-v2c",
    }}],
)
Discovery.bind(app)
Discovery().do_work(record)
"""
    # The exec process needs the connection URLs initialized by the worker entrypoint.
    run_checked(
        discovery_worker_exec_prefix(deployment)
        + [
            "/bin/sh",
            "-ec",
            ". /app/construct-connection-strings.sh\n"
            'exec /app/.venv/bin/python -c "$1"',
            "rerun-v2c-discovery",
            discovery_script,
        ],
    )


def rerun_v2c_discovery_until_ips(
    deployment,
    v2c_subnet,
    expected_ips,
    timeout=AUTODISCOVERY_COMPLETION_TIMEOUT,
):
    deadline = time.monotonic() + timeout
    last_ips = set()
    while time.monotonic() < deadline:
        rerun_v2c_discovery(deployment, v2c_subnet)
        last_ips = ips_for_key(read_discovery_rows(), "integration_v2c")
        if last_ips == expected_ips:
            return
        time.sleep(1)
    pytest.fail(
        f"Discovery key integration_v2c did not reach expected IPs "
        f"{expected_ips} after repeated discovery runs; last IPs={last_ips}"
    )


def stop_removable_simulator(simulator_profile):
    network_policy = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": OFFLINE_NETWORK_POLICY,
            "namespace": simulator_profile["namespace"],
            "labels": {"sc4snmp.integration.autodiscovery": "true"},
        },
        "spec": {
            "podSelector": {"matchLabels": {"agent-id": REMOVABLE_SIMULATOR_NAME}},
            "policyTypes": ["Ingress"],
        },
    }
    run_checked(
        [
            "sudo",
            "microk8s",
            "kubectl",
            "apply",
            "-f",
            "-",
        ],
        input_text=json.dumps(network_policy),
    )


def start_removable_simulator(simulator_profile):
    run_checked(
        [
            "sudo",
            "microk8s",
            "kubectl",
            "delete",
            "networkpolicy",
            OFFLINE_NETWORK_POLICY,
            "-n",
            simulator_profile["namespace"],
            "--ignore-not-found=true",
        ]
    )


async def fetch_base_oids(address, auth_data):
    snmp_engine = SnmpEngine()
    try:
        result = await get_cmd(
            snmp_engine,
            auth_data,
            await UdpTransportTarget.create(
                (address, AUTODISCOVERY_PORT), timeout=2, retries=2
            ),
            ContextData(),
            *(ObjectType(ObjectIdentity(*oid_spec)) for oid_spec in BASE_OID_SPECS),
        )
        return result
    finally:
        snmp_engine.close_dispatcher()


@pytest.mark.discovery
def test_autodiscovery_csv_matches_all_deployed_agents(
    discovered_rows, deployed_agents, expected_by_key
):
    assert len(discovered_rows) == EXPECTED_DEVICE_COUNT

    for discovery_key, expected in expected_by_key.items():
        rows = rows_for_key(discovered_rows, discovery_key)
        csv_ips = ips_for_key(discovered_rows, discovery_key)
        assert csv_ips == deployed_agents[discovery_key]["ips"]
        assert csv_ips == expected["ips"]
        assert {row["subnet"] for row in rows} == {expected["subnet"]}


@pytest.mark.discovery
def test_autodiscovery_records_v2c_and_v3_credentials(discovered_rows, expected_by_key):
    for discovery_key, expected in expected_by_key.items():
        rows = rows_for_key(discovered_rows, discovery_key)
        assert {row["version"] for row in rows} == {expected["version"]}
        assert {row["community"] for row in rows} == {expected["community"]}
        assert {row["secret"] for row in rows} == {expected["secret"]}
        assert {row["port"] for row in rows} == {str(AUTODISCOVERY_PORT)}


@pytest.mark.discovery
def test_autodiscovery_applies_sysdescr_device_rules(discovered_rows, expected_by_key):
    for discovery_key, expected in expected_by_key.items():
        groups = {row["group"] for row in rows_for_key(discovered_rows, discovery_key)}
        assert groups == {expected["group"]}


@pytest.mark.discovery
@pytest.mark.usefixtures("discovered_rows")
def test_delete_already_discovered_removes_offline_device(
    deployment, simulator_profile, expected_by_key
):
    v2c_configuration = expected_by_key["integration_v2c"]
    expected_ips = v2c_configuration["ips"]
    v2c_prefix = simulator_profile["prefixes"]["integration_v2c"]
    removable_simulator_ip = f"{v2c_prefix}.{AGENTS_PER_VARIATION}"
    expected_without_offline_device = expected_ips - {removable_simulator_ip}

    # Do not seed or edit discovery_devices.csv in the test. Changing device
    # availability lets the deployed discovery feature own every CSV write.
    stop_removable_simulator(simulator_profile)
    try:
        rerun_v2c_discovery_until_ips(
            deployment,
            v2c_configuration["subnet"],
            expected_without_offline_device,
        )
    finally:
        start_removable_simulator(simulator_profile)
        rerun_v2c_discovery_until_ips(
            deployment, v2c_configuration["subnet"], expected_ips
        )


@pytest.mark.discovery
@pytest.mark.asyncio
@pytest.mark.usefixtures("discovered_rows")
async def test_get_cmd_resolves_base_mib_oids_from_simulator_ips(
    simulator_profile,
):
    requests = (
        (
            f'{simulator_profile["prefixes"]["integration_v2c"]}.1',
            CommunityData("public", mpModel=1),
            "autodiscovery integration v2c",
        ),
        (
            f'{simulator_profile["prefixes"]["integration_v3"]}.1',
            UsmUserData(
                "autodiscovery-sha",
                authKey="AuthPass1",
                privKey="PrivPass1",
                authProtocol=USM_AUTH_HMAC96_SHA,
                privProtocol=USM_PRIV_CFB128_AES,
            ),
            "autodiscovery integration v3 SHA",
        ),
    )

    responses = await asyncio.gather(
        *(fetch_base_oids(address, auth_data) for address, auth_data, _ in requests)
    )
    for response, (_, _, expected_description) in zip(responses, requests):
        error_indication, error_status, error_index, var_binds = response
        assert error_indication is None
        assert not error_status, f"SNMP error at index {error_index}: {error_status}"
        assert len(var_binds) == len(BASE_OID_SPECS)
        assert var_binds[0][0].prettyPrint() == "SNMPv2-MIB::sysDescr.0"
        assert expected_description in var_binds[0][1].prettyPrint()
        assert var_binds[3][1].prettyPrint().startswith("autodiscovery-")
        assert var_binds[4][1].prettyPrint() == "1"

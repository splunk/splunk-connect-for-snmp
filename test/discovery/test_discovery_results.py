import asyncio
import csv
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from pymongo.errors import AutoReconnect
from pysnmp.proto import errind

from splunk_connect_for_snmp.common.discovery_record import DiscoveryRecord
from splunk_connect_for_snmp.discovery import discovery_manager, results
from splunk_connect_for_snmp.discovery.exceptions import DiscoveryError

DEVICE = {
    "key": "office-lan",
    "subnet": "2001:db8::/64",
    "ip": "2001:db8::1",
    "port": 161,
    "version": "2c",
    "group": "routers",
    "secret": None,
    "community": "public",
}
OTHER_ENTRY = {**DEVICE, "key": "lab"}
CSV_FIELDS = ["key", "subnet", "ip", "port", "version", "group", "secret", "community"]


@pytest.fixture()
def worker(monkeypatch, tmp_path):
    csv_path = tmp_path / "discovery_devices.csv"
    monkeypatch.setattr(discovery_manager, "DISCOVERY_CSV_PATH", str(csv_path))
    monkeypatch.setattr(
        discovery_manager,
        "DISCOVERY_LOCK_PATH",
        str(tmp_path / "discovery_devices.lock"),
    )
    collection = Mock()
    redis = MagicMock()
    monkeypatch.setattr(discovery_manager, "get_redis", lambda app: redis)
    monkeypatch.setattr(
        discovery_manager,
        "get_mongo_client",
        lambda: {
            discovery_manager.MONGO_DB: SimpleNamespace(discovered_devices=collection)
        },
    )
    task = discovery_manager.Discovery()
    monkeypatch.setattr(discovery_manager, "SnmpEngine", Mock())
    return task, collection, csv_path, redis.lock


def run_scan(task, devices, replace=False, name=DEVICE["key"]):
    record = DiscoveryRecord(
        discovery_name=name,
        network_address=DEVICE["subnet"],
        community=DEVICE["community"],
        delete_already_discovered=replace,
    )
    with patch.object(
        task,
        "discover_snmp_devices",
        return_value=discovery_manager.ScanOutcome(devices),
    ):
        assert task.do_work(record) == devices


def read_backup(path):
    with path.open(newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        assert reader.fieldnames == CSV_FIELDS
        return list(reader)


def test_append_retains_distinct_rows_and_refreshes_identical_sightings(
    worker, monkeypatch
):
    task, collection, csv_path, lock = worker
    first_seen = datetime(2026, 11, 26, 9, tzinfo=UTC)
    last_seen = datetime(2026, 11, 26, 15, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.side_effect = [first_seen, last_seen]
    monkeypatch.setattr(results, "datetime", clock)

    run_scan(task, [DEVICE])
    run_scan(
        task,
        [DEVICE, {**DEVICE, "port": "161", "secret": ""}, {**DEVICE, "group": "lab"}],
    )

    (first_update,) = collection.bulk_write.call_args_list[0].args[0]
    repeated_update, changed_update = collection.bulk_write.call_args.args[0]
    assert first_update._upsert and repeated_update._upsert and changed_update._upsert
    assert first_update._filter == repeated_update._filter
    assert repeated_update._filter != changed_update._filter
    assert first_update._doc["$max"]["last_seen"] == first_seen
    assert repeated_update._doc["$max"]["last_seen"] == last_seen
    assert changed_update._doc["$setOnInsert"]["group"] == "lab"
    assert collection.bulk_write.call_args.kwargs == {"ordered": False}
    assert collection.create_index.call_args == call(
        [("key", 1), ("ip", 1), ("_id", 1)]
    )
    collection.delete_many.assert_not_called()
    assert [row["group"] for row in read_backup(csv_path)] == ["routers", "lab"]
    assert [args.args[0] for args in lock.call_args_list] == [
        f"sc4snmp:discovery-results:{discovery_manager.MONGO_DB}:office-lan",
        f"sc4snmp:discovery-csv:{discovery_manager.MONGO_DB}",
    ] * 2


def test_replace_clears_only_the_scanned_entry_even_when_no_devices_respond(worker):
    task, collection, csv_path, lock = worker
    run_scan(task, [OTHER_ENTRY], name=OTHER_ENTRY["key"])
    run_scan(task, [DEVICE])
    run_scan(task, [{**DEVICE, "port": 1161}], replace=True)

    (update,) = collection.bulk_write.call_args.args[0]
    scan_id = update._doc["$set"]["scan_id"]
    assert collection.mock_calls[-2:] == [
        call.bulk_write([update], ordered=False),
        call.delete_many({"key": DEVICE["key"], "scan_id": {"$ne": scan_id}}),
    ]
    assert [(row["key"], row["port"]) for row in read_backup(csv_path)] == [
        ("lab", "161"),
        ("office-lan", "1161"),
    ]

    collection.reset_mock()
    run_scan(task, [], replace=True)

    collection.bulk_write.assert_not_called()
    (query,) = collection.delete_many.call_args.args
    assert query["key"] == DEVICE["key"]
    assert query["scan_id"]["$ne"] != scan_id
    assert [row["key"] for row in read_backup(csv_path)] == [OTHER_ENTRY["key"]]
    assert [args.args[0] for args in lock.call_args_list[1::2]] == [
        f"sc4snmp:discovery-csv:{discovery_manager.MONGO_DB}"
    ] * 4


def test_mongo_failure_keeps_the_csv_backup_and_skips_the_mongo_cleanup(worker):
    task, collection, csv_path, _ = worker
    collection.bulk_write.side_effect = AutoReconnect("interrupted")

    with pytest.raises(DiscoveryError, match="The CSV backup was saved"):
        run_scan(task, [DEVICE], replace=True)

    assert [row["ip"] for row in read_backup(csv_path)] == [DEVICE["ip"]]
    collection.delete_many.assert_not_called()


def test_failed_csv_publish_keeps_the_previous_backup(worker, monkeypatch):
    task, collection, csv_path, _ = worker
    run_scan(task, [DEVICE])
    collection.reset_mock()
    monkeypatch.setattr(
        discovery_manager.os, "replace", Mock(side_effect=OSError("publish failed"))
    )

    with pytest.raises(DiscoveryError, match="publish failed"):
        run_scan(task, [{**DEVICE, "port": 1161}], replace=True)

    assert [row["port"] for row in read_backup(csv_path)] == ["161"]
    collection.bulk_write.assert_not_called()


@pytest.mark.parametrize(
    ("indication", "complete"),
    [
        (errind.requestTimedOut, True),
        (errind.unknownUserName, True),
        (errind.unsupportedAuthProtocol, False),
    ],
    ids=["no-response", "remote-report", "worker-error"],
)
def test_typed_probe_outcomes_control_empty_replacement(
    worker, monkeypatch, indication, complete
):
    task, collection, csv_path, _ = worker
    run_scan(task, [DEVICE])
    collection.reset_mock()
    monkeypatch.setattr(discovery_manager, "setup_transport_target", AsyncMock())
    monkeypatch.setattr(discovery_manager, "get_discovery_auth", AsyncMock())
    monkeypatch.setattr(
        discovery_manager, "get_cmd", AsyncMock(return_value=(indication, 0, 0, []))
    )
    record = DiscoveryRecord(
        discovery_name=DEVICE["key"],
        network_address="2001:db8::1/128",
        version="3",
        secret="mounted-secret",
        delete_already_discovered=True,
    )

    if complete:
        assert task.do_work(record) == []
        assert not read_backup(csv_path)
        collection.delete_many.assert_called_once()
    else:
        with pytest.raises(DiscoveryError, match="1 probe failure"):
            task.do_work(record)
        assert [row["ip"] for row in read_backup(csv_path)] == [DEVICE["ip"]]
        assert not collection.mock_calls


def test_missing_v3_secret_preserves_previous_results(worker, monkeypatch):
    task, collection, csv_path, _ = worker
    run_scan(task, [DEVICE])
    collection.reset_mock()
    monkeypatch.setattr(discovery_manager, "setup_transport_target", AsyncMock())
    monkeypatch.setattr(
        discovery_manager,
        "get_discovery_auth",
        AsyncMock(side_effect=FileNotFoundError("secret is not mounted")),
    )
    record = DiscoveryRecord(
        discovery_name=DEVICE["key"],
        network_address="2001:db8::1/128",
        version="3",
        secret="missing-secret",
        delete_already_discovered=True,
    )

    with pytest.raises(DiscoveryError, match="Previous results were retained"):
        task.do_work(record)

    assert [row["ip"] for row in read_backup(csv_path)] == [DEVICE["ip"]]
    assert not collection.mock_calls


@pytest.mark.parametrize("replace_existing", [True, False])
def test_failed_probe_with_a_sighting_only_persists_in_append_mode(
    worker, monkeypatch, replace_existing
):
    task, collection, csv_path, _ = worker
    run_scan(task, [DEVICE])
    collection.reset_mock()
    new_device = {**DEVICE, "ip": "2001:db8::2"}
    monkeypatch.setattr(
        task,
        "check_snmp_device",
        AsyncMock(side_effect=[OSError("transport unavailable"), new_device]),
    )
    record = DiscoveryRecord(
        discovery_name=DEVICE["key"],
        network_address="2001:db8::2/127",
        community=DEVICE["community"],
        delete_already_discovered=replace_existing,
    )

    if replace_existing:
        with pytest.raises(DiscoveryError, match="Previous results were retained"):
            task.do_work(record)
        assert [row["ip"] for row in read_backup(csv_path)] == [DEVICE["ip"]]
        assert not collection.mock_calls
    else:
        assert task.do_work(record) == [new_device]
        assert [row["ip"] for row in read_backup(csv_path)] == [
            DEVICE["ip"],
            new_device["ip"],
        ]
        collection.bulk_write.assert_called_once()
        collection.delete_many.assert_not_called()


@pytest.mark.parametrize("replace_existing", [True, False])
def test_deadline_bounds_in_flight_probes_and_controls_persistence(
    worker, monkeypatch, replace_existing
):
    task, collection, csv_path, _ = worker
    run_scan(task, [DEVICE])
    collection.reset_mock()
    monkeypatch.setitem(task.app.conf, "task_time_limit", 0.05)
    monkeypatch.setattr(discovery_manager, "SUBNET_DISCOVERY_CONCURRENCY", 2)
    new_device = {**DEVICE, "ip": "2001:db8::2"}
    pending, canceled = [], []

    async def probe(ip, record, engine):
        if ip == new_device["ip"]:
            return new_device
        pending.append(ip)
        try:
            await asyncio.Event().wait()
        finally:
            canceled.append(ip)

    def hosts():
        yield from (new_device["ip"], "2001:db8::3", "2001:db8::4")
        pytest.fail("the worker read ahead while both probes were in flight")

    record = DiscoveryRecord(
        discovery_name=DEVICE["key"],
        network_address="2001:db8::/64",
        community=DEVICE["community"],
        delete_already_discovered=replace_existing,
    )
    monkeypatch.setattr(task, "check_snmp_device", probe)
    monkeypatch.setattr(
        discovery_manager.ipaddress,
        "ip_network",
        lambda *args, **kwargs: Mock(hosts=hosts),
    )

    if replace_existing:
        with pytest.raises(DiscoveryError, match="scan deadline reached"):
            task.do_work(record)
        assert [row["ip"] for row in read_backup(csv_path)] == [DEVICE["ip"]]
        assert not collection.mock_calls
    else:
        assert task.do_work(record) == [new_device]
        assert [row["ip"] for row in read_backup(csv_path)] == [
            DEVICE["ip"],
            new_device["ip"],
        ]
        collection.bulk_write.assert_called_once()
        collection.delete_many.assert_not_called()

    assert sorted(canceled) == sorted(pending) == ["2001:db8::3", "2001:db8::4"]

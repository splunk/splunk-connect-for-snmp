import csv
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest
from pymongo.errors import AutoReconnect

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
    # Only exercise persistence. The SNMP response payload is supplied by each test.
    monkeypatch.setattr(task, "get_host_list", lambda subnet: [])
    monkeypatch.setattr(task, "discover_snmp_devices", Mock())
    return task, collection, csv_path, redis.lock


def run_scan(task, devices, replace=False, name=DEVICE["key"]):
    task.discover_snmp_devices.return_value = devices
    record = DiscoveryRecord(
        discovery_name=name,
        network_address=DEVICE["subnet"],
        community=DEVICE["community"],
        delete_already_discovered=replace,
    )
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
    assert lock.call_args.args == (
        f"sc4snmp:discovery-results:{discovery_manager.MONGO_DB}:office-lan",
    )


def test_replace_clears_only_the_scanned_entry_even_when_no_devices_respond(worker):
    task, collection, csv_path, _ = worker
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

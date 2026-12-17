from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch

import pytest

from splunk_connect_for_snmp.common.discovery_record import DiscoveryRecord
from splunk_connect_for_snmp.discovery import configuration, loader

FILE_ENTRIES = {
    "from_file": {
        "frequency": 86400,
        "delete_already_discovered": False,
        "network_address": "192.0.2.0/30",
        "version": "2c",
        "community": "public",
        "port": 161,
    }
}


def make_database(state=None, entries=None, revision=2):
    database = MagicMock()
    database.used_ui_discovery.find_one.return_value = state
    database.discovery_config_snapshots.find_one.return_value = {
        "_id": "snapshot",
        "generation": "generation",
        "revision": revision,
        "entry_count": len(entries or {}),
        "kind": "manifest",
    }
    database.discovery_config_snapshots.find.return_value = [
        {"kind": "entry", "snapshot_id": "snapshot", "entry": dict(value, name=name)}
        for name, value in (entries or {}).items()
    ]
    return database


def test_initial_mongo_load_seeds_drafts_and_bootstrap_snapshot_from_helm():
    file_entries = {
        "from_file": {
            "network_address": "192.0.2.0/30",
            "community": "public",
            "frequency": 600,
            "port": None,
            "delete_already_discovered": None,
        }
    }
    normalized_entries = {
        "from_file": {
            **FILE_ENTRIES["from_file"],
            "frequency": 21600,
            "security_engine": "",
        }
    }
    database = make_database(entries=normalized_entries, revision=0)
    with patch.object(
        configuration,
        "uuid4",
        side_effect=[
            SimpleNamespace(hex="generation"),
            SimpleNamespace(hex="snapshot"),
        ],
    ):
        entries, manifest = configuration.get_discovery_snapshot(
            database, file_entries, None
        )

    assert entries == normalized_entries
    normalized_entry = dict(normalized_entries["from_file"], name="from_file")
    database.discovery_ui.update_one.assert_called_once_with(
        {"name": "from_file"},
        {"$setOnInsert": normalized_entry},
        upsert=True,
    )
    database.discovery_config_snapshots.insert_many.assert_called_once_with(
        [{"snapshot_id": "snapshot", "kind": "entry", "entry": normalized_entry}]
    )
    database.discovery_config_snapshots.insert_one.assert_called_once_with(manifest)
    assert database.used_ui_discovery.update_one.call_count == 2
    database.used_ui_discovery.update_one.assert_any_call(
        {},
        {"$set": {"used_ui_discovery": False, "initializing": True}},
        upsert=True,
    )
    database.used_ui_discovery.update_one.assert_called_with(
        {},
        {
            "$set": {
                "used_ui_discovery": True,
                "generation": "generation",
                "bootstrap_snapshot_id": "snapshot",
            },
            "$unset": {"initializing": ""},
        },
    )
    database.discovery_ui.find.assert_not_called()


def test_legacy_mongo_mode_does_not_apply_drafts_or_file_configuration():
    database = make_database({"used_ui_discovery": True})
    assert configuration.get_discovery_snapshot(database, FILE_ENTRIES, None) is None
    database.discovery_ui.find.assert_not_called()
    database.discovery_config_snapshots.find_one.assert_not_called()


@pytest.mark.parametrize("pinned", [True, False])
def test_loader_reads_only_the_pinned_or_active_snapshot(pinned):
    database = make_database(
        {
            "used_ui_discovery": True,
            "generation": "generation",
            "active_snapshot_id": "previous" if pinned else "snapshot",
            "pending_snapshot_id": "newer",
        },
        {"submitted": {"network_address": "192.0.2.0/24"}},
    )
    assert configuration.get_discovery_snapshot(
        database, FILE_ENTRIES, "snapshot" if pinned else None
    )[0] == {"submitted": {"network_address": "192.0.2.0/24"}}
    database.discovery_ui.find.assert_not_called()
    database.discovery_config_snapshots.find_one.assert_called_once_with(
        {"_id": "snapshot", "kind": "manifest"}
    )


@pytest.mark.parametrize(
    "state",
    [
        {"used_ui_discovery": False},
        {"used_ui_discovery": True, "generation": "old"},
        {"used_ui_discovery": True, "generation": "generation", "active_revision": 3},
    ],
)
def test_old_or_disabled_snapshot_never_reconciles(state):
    database = make_database(state)
    assert (
        configuration.get_discovery_snapshot(database, FILE_ENTRIES, "snapshot") is None
    )
    database.discovery_config_snapshots.find.assert_not_called()
    database.discovery_ui.update_one.assert_not_called()


def test_empty_snapshot_is_distinct_from_a_missing_or_incomplete_snapshot():
    database = make_database(
        {
            "used_ui_discovery": True,
            "generation": "generation",
            "active_snapshot_id": "snapshot",
        }
    )
    assert configuration.get_discovery_snapshot(database, FILE_ENTRIES, None)[0] == {}
    database.discovery_config_snapshots.find_one.return_value["entry_count"] = 1
    with pytest.raises(ValueError, match="Incomplete"):
        configuration.get_discovery_snapshot(database, FILE_ENTRIES, None)
    database.discovery_config_snapshots.find_one.return_value = None
    with pytest.raises(ValueError, match="Missing"):
        configuration.get_discovery_snapshot(database, FILE_ENTRIES, None)


@pytest.mark.parametrize("initializing", [True, False])
def test_reset_fences_before_cleanup_and_leaves_marker_until_cleanup_succeeds(
    initializing,
):
    database = make_database(
        {
            "used_ui_discovery": not initializing,
            "generation": "old",
            "initializing": initializing,
        }
    )
    database.discovery_config_snapshots.drop.side_effect = RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        configuration.reset_discovery_ui_database(database)

    reset_update = database.used_ui_discovery.update_one.call_args.args[1]
    assert reset_update["$set"]["reset_pending"] is True
    assert reset_update["$set"]["used_ui_discovery"] is False
    assert reset_update["$set"]["generation"] != "old"
    assert set(reset_update["$unset"]) == {
        "bootstrap_snapshot_id",
        "initializing",
        "active_snapshot_id",
        "active_revision",
        "pending_snapshot_id",
        "pending_revision",
    }
    database.config_collection.update_one.assert_not_called()
    database.used_ui_discovery.update_one.assert_called_once()

    database.used_ui_discovery.find_one.return_value = reset_update["$set"]
    database.discovery_config_snapshots.drop.side_effect = None
    configuration.reset_discovery_ui_database(database)

    database.config_collection.update_one.assert_called_once_with(
        {},
        {
            "$unset": {
                "jobs.discovery": "",
                "revisions.discovery": "",
                "applied_revisions.discovery": "",
            }
        },
    )
    database.used_ui_discovery.update_one.assert_called_with(
        {}, {"$unset": {"reset_pending": ""}}
    )
    database.discovered_devices.drop.assert_not_called()
    database.inventory_ui.drop.assert_not_called()


@pytest.mark.parametrize("reconciliation_fails", [True, False])
def test_pinned_loader_marks_revision_only_after_successful_reconciliation(
    reconciliation_fails,
):
    database = make_database(
        {
            "used_ui_discovery": True,
            "generation": "generation",
            "pending_snapshot_id": "snapshot",
        },
        FILE_ENTRIES,
    )
    with (
        patch.object(loader, "CONFIG_FROM_MONGO", True),
        patch.object(loader, "DISCOVERY_SNAPSHOT_ID", "snapshot"),
        patch.object(loader, "MONGO_URI", "mongodb://mock"),
        patch("builtins.open", new_callable=mock_open, read_data="autodiscovery: {}\n"),
        patch.object(loader, "pymongo") as mongo,
        patch.object(loader, "_discovery_schedule_lock"),
        patch.object(loader, "_reconcile_schedules") as reconcile,
    ):
        mongo.MongoClient.return_value.__enter__.return_value.__getitem__.return_value = (
            database
        )
        if reconciliation_fails:
            reconcile.side_effect = RuntimeError("Redis failed")
            with pytest.raises(RuntimeError, match="Redis failed"):
                loader.load()
        else:
            assert loader.load() == 0

    reconcile.assert_called_once_with(FILE_ENTRIES, False)
    if reconciliation_fails:
        database.used_ui_discovery.update_one.assert_not_called()
        database.config_collection.update_one.assert_not_called()
    else:
        database.used_ui_discovery.update_one.assert_called_once_with(
            {"used_ui_discovery": True, "generation": "generation"},
            {
                "$set": {"active_snapshot_id": "snapshot", "active_revision": 2},
                "$unset": {"bootstrap_snapshot_id": ""},
            },
        )
        database.config_collection.update_one.assert_called_once_with(
            {}, {"$max": {"applied_revisions.discovery": 2}}, upsert=True
        )


def test_mongo_mode_without_mongo_uri_fails():
    with (
        patch.object(loader, "CONFIG_FROM_MONGO", True),
        patch.object(loader, "MONGO_URI", None),
        patch("builtins.open", new_callable=mock_open, read_data="autodiscovery: {}\n"),
        pytest.raises(ValueError, match="MONGO_URI"),
    ):
        loader.load()


@pytest.mark.parametrize("port", [0, -1, 65536, "161", True])
def test_port_validator_rejects_invalid_values(port):
    with pytest.raises(ValueError):
        DiscoveryRecord(network_address="10.0.0.0/24", port=port)


@pytest.mark.parametrize("port", [None, 1, 161, 65535])
def test_port_validator_accepts_valid_values(port):
    record = DiscoveryRecord(network_address="10.0.0.0/24", port=port)
    assert record.port == (161 if port is None else port)


@pytest.mark.parametrize(
    "provided",
    [
        {},
        {
            "frequency": None,
            "version": None,
            "port": None,
            "delete_already_discovered": None,
        },
    ],
    ids=["omitted", "null"],
)
def test_discovery_record_applies_effective_defaults(provided):
    record = DiscoveryRecord(network_address="192.0.2.0/24", **provided)

    assert record.version == "2c"
    assert record.frequency == 86400
    assert record.port == 161
    assert record.delete_already_discovered is False

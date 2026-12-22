from uuid import uuid4

from splunk_connect_for_snmp.common.discovery_record import DiscoveryRecord


def reset_discovery_ui_database(database):
    state = database.used_ui_discovery.find_one({}) or {}
    if state.get("used_ui_discovery") or state.get("initializing"):
        database.used_ui_discovery.update_one(
            {},
            {
                "$set": {
                    "used_ui_discovery": False,
                    "generation": uuid4().hex,
                    "reset_pending": True,
                },
                "$unset": {
                    "bootstrap_snapshot_id": "",
                    "initializing": "",
                    "active_snapshot_id": "",
                    "active_revision": "",
                    "pending_snapshot_id": "",
                    "pending_revision": "",
                },
            },
        )
    elif not state.get("reset_pending"):
        return

    database.discovery_ui.drop()
    database.discovery_config_snapshots.drop()
    database.config_collection.update_one(
        {},
        {
            "$unset": {
                "jobs.discovery": "",
                "revisions.discovery": "",
                "applied_revisions.discovery": "",
            }
        },
    )
    database.used_ui_discovery.update_one({}, {"$unset": {"reset_pending": ""}})


def _initialize_discovery_ui_database(database, file_autodiscovery):
    """Seed drafts and record the Helm configuration separately from any UI edits."""
    generation = uuid4().hex
    snapshot_id = uuid4().hex
    entries = []
    for name, value in file_autodiscovery.items():
        effective = DiscoveryRecord(**value).dict(
            exclude={"address", "discovery_name"}, exclude_none=True
        )
        entries.append(dict(effective, name=name))
    database.used_ui_discovery.update_one(
        {},
        {"$set": {"used_ui_discovery": False, "initializing": True}},
        upsert=True,
    )
    for entry in entries:
        database.discovery_ui.update_one(
            {"name": entry["name"]}, {"$setOnInsert": entry}, upsert=True
        )
    snapshots = database.discovery_config_snapshots
    snapshots.create_index("snapshot_id")
    if entries:
        snapshots.insert_many(
            [
                {"snapshot_id": snapshot_id, "kind": "entry", "entry": entry}
                for entry in entries
            ]
        )
    snapshots.insert_one(
        {
            "_id": snapshot_id,
            "generation": generation,
            "revision": 0,
            "entry_count": len(entries),
            "kind": "manifest",
        }
    )
    state = {
        "used_ui_discovery": True,
        "generation": generation,
        "bootstrap_snapshot_id": snapshot_id,
    }
    database.used_ui_discovery.update_one(
        {}, {"$set": state, "$unset": {"initializing": ""}}
    )
    return state


def get_discovery_snapshot(database, file_autodiscovery, pinned_snapshot_id):
    """Return the immutable entries and manifest, or None to keep active schedules."""
    state = database.used_ui_discovery.find_one({}) or {}
    if not state.get("used_ui_discovery"):
        if pinned_snapshot_id:
            return None
        if state.get("reset_pending"):
            reset_discovery_ui_database(database)
        state = _initialize_discovery_ui_database(database, file_autodiscovery)

    snapshot_id = (
        pinned_snapshot_id
        or state.get("active_snapshot_id")
        or state.get("bootstrap_snapshot_id")
    )
    if snapshot_id is None:
        # A UI-controlled deployment from before snapshot support. Its drafts may
        # contain unsubmitted edits, so only a new explicit Apply can take over.
        return None

    snapshots = database.discovery_config_snapshots
    manifest = snapshots.find_one({"_id": snapshot_id, "kind": "manifest"})
    if manifest is None:
        if pinned_snapshot_id and snapshot_id not in (
            state.get("pending_snapshot_id"),
            state.get("active_snapshot_id"),
        ):
            return None
        raise ValueError(f"Missing discovery configuration snapshot {snapshot_id}")
    if manifest["generation"] != state.get("generation"):
        return None
    if manifest["revision"] < state.get("active_revision", 0):
        return None

    entries = {}
    for document in snapshots.find({"snapshot_id": snapshot_id, "kind": "entry"}):
        entry = dict(document["entry"])
        entries[entry.pop("name")] = entry
    if len(entries) != manifest["entry_count"]:
        raise ValueError(f"Incomplete discovery configuration snapshot {snapshot_id}")
    return entries, manifest


def activate_discovery_snapshot(database, manifest):
    result = database.used_ui_discovery.update_one(
        {"used_ui_discovery": True, "generation": manifest["generation"]},
        {
            "$set": {
                "active_snapshot_id": manifest["_id"],
                "active_revision": manifest["revision"],
            },
            "$unset": {"bootstrap_snapshot_id": ""},
        },
    )
    if result.matched_count:
        database.config_collection.update_one(
            {},
            {"$max": {"applied_revisions.discovery": manifest["revision"]}},
            upsert=True,
        )

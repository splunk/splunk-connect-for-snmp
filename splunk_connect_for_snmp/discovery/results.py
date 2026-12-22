import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from pymongo import ASCENDING, UpdateOne
from pymongo.collection import Collection

from splunk_connect_for_snmp.common.csv_record_manager import normalize_discovery_row


def store_discovered_devices(
    collection: Collection,
    rows: Sequence[Mapping[str, object]],
    discovery_name: str,
    replace: bool,
) -> None:
    """Save one completed scan while the caller holds the entry's results lock."""
    scan_id = uuid4().hex
    last_seen = datetime.now(UTC)
    updates = {}
    for input_row in rows:
        row = normalize_discovery_row(input_row)
        # The full CSV row identifies a sighting. The same entry and IP can have
        # distinct results when fields such as port or group change.
        # nosemgrep: splunk.python-detect-crypto-imports
        row_id = sha256(json.dumps(row, sort_keys=True).encode("utf-8")).hexdigest()
        updates[row_id] = UpdateOne(
            {"_id": row_id},
            {
                "$setOnInsert": row,
                "$set": {"scan_id": scan_id},
                "$max": {"last_seen": last_seen},
            },
            upsert=True,
        )

    if updates:
        collection.create_index(
            [("key", ASCENDING), ("ip", ASCENDING), ("_id", ASCENDING)]
        )
        collection.bulk_write(list(updates.values()), ordered=False)

    if replace:
        # Finish the upserts before removing old results so a failed write leaves
        # the earlier results available. An empty scan clears only its own entry.
        collection.delete_many({"key": discovery_name, "scan_id": {"$ne": scan_id}})

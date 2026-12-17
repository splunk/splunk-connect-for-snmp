import csv
import os
from collections.abc import Mapping
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile

from celery.utils.log import get_task_logger

logger = get_task_logger(__name__)

DISCOVERY_RESULT_FIELDS = (
    "key",
    "subnet",
    "ip",
    "port",
    "version",
    "group",
    "secret",
    "community",
)


def normalize_discovery_row(row: Mapping[str, object]) -> dict[str, str]:
    """Use the same row values for CSV output and MongoDB deduplication."""
    return {
        field: "" if row.get(field) is None else str(row[field]).strip()
        for field in DISCOVERY_RESULT_FIELDS
    }


class CSVRecordManager:
    def __init__(self, filename):
        self.filename = filename
        self.columns = DISCOVERY_RESULT_FIELDS

        try:
            if not os.path.isfile(filename):
                with open(filename, mode="w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=self.columns)
                    writer.writeheader()
                self.rows = []
            else:
                with open(filename, newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    self.rows = [normalize_discovery_row(row) for row in reader]
        except Exception as e:
            logger.error(f"Error occurred while reading CSV file: {e}")
            raise

    def _write_to_csv(self):
        """Publish the updated backup after the entire CSV has been written."""
        try:
            path = Path(self.filename).resolve()
            with NamedTemporaryFile(
                mode="w",
                newline="",
                encoding="utf-8",
                dir=path.parent,
                delete_on_close=False,
            ) as staged_csv:
                writer = csv.DictWriter(staged_csv, fieldnames=self.columns)
                writer.writeheader()
                writer.writerows(self.rows)
                staged_csv.close()
                os.chmod(staged_csv.name, S_IMODE(path.stat().st_mode))
                os.replace(staged_csv.name, path)
        except Exception as e:
            logger.error(f"Error occurred while writing CSV: {e}")
            raise

    def create_rows(self, inputs):
        """Append rows to the backup, skipping sightings with identical values."""
        try:
            existing = {tuple(row.values()) for row in self.rows}
            for input_row in inputs:
                row = normalize_discovery_row(input_row)
                key = tuple(row.values())
                if key not in existing:
                    self.rows.append(row)
                    existing.add(key)

            self._write_to_csv()
        except Exception as e:
            logger.error(f"Error occurred while adding new rows: {e}")
            raise

    def delete_rows_by_key(self, key):
        """Delete all rows where the 'key' column matches."""
        try:
            self.rows = [
                row for row in self.rows if row["key"].strip() != str(key).strip()
            ]
        except Exception as e:
            logger.error(f"Error occurred while deleting row by key: {e}")
            raise

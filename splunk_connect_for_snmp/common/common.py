#
# Copyright 2021 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
import logging
import os
import sys
import time
import typing
from typing import Union

import pymongo
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError

from splunk_connect_for_snmp.common.customised_json_formatter import (
    CustomisedJSONFormatter,
)

_mongo_client: MongoClient | None = None
_mongo_client_pid: int | None = None


def get_mongo_client() -> MongoClient:
    """Return this process's shared MongoClient, creating a new one after fork."""
    global _mongo_client, _mongo_client_pid
    pid = os.getpid()
    if _mongo_client is None or _mongo_client_pid != pid:
        # A client inherited via fork belongs to the parent: replace, don't close.
        _mongo_client = pymongo.MongoClient(os.getenv("MONGO_URI"), connect=False)
        _mongo_client_pid = pid
    return _mongo_client


def close_mongo_client() -> None:
    global _mongo_client, _mongo_client_pid
    if _mongo_client is not None and _mongo_client_pid == os.getpid():
        _mongo_client.close()
    _mongo_client = None
    _mongo_client_pid = None


def human_bool(flag: Union[str, bool], default: bool = False) -> bool:

    if flag is None:
        return False

    if isinstance(flag, bool):
        return flag

    if flag.lower() in [
        "true",
        "1",
        "t",
        "y",
        "yes",
    ]:
        return True
    elif flag.lower() in [
        "false",
        "0",
        "f",
        "n",
        "no",
    ]:
        return False
    else:
        return default


class BadlyFormattedFieldError(Exception):
    pass


def convert_to_float(value: typing.Any, ignore_error: bool = False) -> typing.Any:
    try:
        return float(value)
    except ValueError:
        if ignore_error:
            return value
        raise BadlyFormattedFieldError(f"Value '{value}' should be numeric")


def disable_mongo_logging():
    logging.getLogger("mongo").setLevel(logging.CRITICAL)
    logging.getLogger("pymongo").setLevel(logging.CRITICAL)


def get_startup_logger(name: str) -> logging.Logger:
    """
    Return a logger usable before Celery configures task logging.

    :param name: Name of the logger used for startup messages

    :return: Logger configured to emit startup messages independently of Celery
    """
    logger = logging.getLogger(name)
    logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(CustomisedJSONFormatter())
        logger.addHandler(handler)
        logger.propagate = False
    return logger


def wait_for_mongodb_replicaset(logger=None, max_retries=120, retry_interval=5):
    """
    Wait for MongoDB to be ready before starting the application.
    For replica sets, waits for PRIMARY to be elected.
    """
    if logger is None:
        logger = get_startup_logger(
            "splunk_connect_for_snmp.wait_for_mongodb_replicaset"
        )

    mongo_mode = os.getenv("MONGODB_MODE", "standalone").lower()
    if mongo_mode == "standalone":
        logger.info("MongoDB is in standalone mode, skipping ReplicaSet wait")
        return

    mongo_uri = os.getenv("MONGO_URI")

    if not mongo_uri:
        logger.warning("MONGO_URI not set, exiting application")
        sys.exit(1)

    logger.info("Waiting for MongoDB ReplicaSet to be ready and elect the primary...")

    for attempt in range(1, max_retries + 1):
        if attempt != 1:
            time.sleep(retry_interval)
        try:
            # Try to connect
            with MongoClient(
                mongo_uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000
            ) as client:

                # Execute a simple operation to verify PRIMARY exists
                client.admin.command("ping")

                # For replica sets, verify PRIMARY exists
                if "replicaSet=" in mongo_uri:
                    if client.primary is None:
                        continue
                    logger.info("PRIMARY found: %s", client.primary)

            logger.info("MongoDB is ready")
            return

        except (ServerSelectionTimeoutError, ConnectionFailure, Exception) as e:
            if attempt >= max_retries:
                logger.info("MongoDB not ready after %ss", max_retries * retry_interval)
                logger.info("   Error: %s", e)
                sys.exit(1)

        logger.info("  Still waiting... (%s/%s)", attempt, max_retries)


def positive_integer(value: object, name: str, maximum: int | None = None) -> int:
    """
    Read a positive whole number from an integer or ASCII digit string.

    :param value: Integer or ASCII digit string to validate
    :param name: Field name included in an error message
    :param maximum: Optional inclusive upper limit

    :return: Validated positive integer
    :raises ValueError: If the value is invalid or exceeds the maximum
    """
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        raise ValueError(
            f"{name} must be a positive whole number"
            + (f" up to {maximum}" if maximum else "")
        )
    return value

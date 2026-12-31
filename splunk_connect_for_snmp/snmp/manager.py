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
import ipaddress
import typing
from contextlib import suppress

from pysnmp.proto import rfc1902
from pysnmp.proto.errind import EmptyResponse
from pysnmp.smi import error
from requests import Session
from requests.exceptions import RequestException

from splunk_connect_for_snmp.common.collection_manager import ProfilesManager
from splunk_connect_for_snmp.inventory.loader import transform_address_to_key
from splunk_connect_for_snmp.snmp.varbinds_resolver import ProfileCollection

with suppress(ImportError, OSError):
    from dotenv import load_dotenv

    load_dotenv()

import os
import time
from typing import Any, Dict, List, Set, Tuple, Union

import pymongo
from celery import Task
from celery.utils.log import get_task_logger
from pysnmp.hlapi.v3arch.asyncio import SnmpEngine, get_cmd
from pysnmp.smi import builder, compiler, view
from pysnmp.smi.rfc1902 import ObjectIdentity, ObjectType
from requests_cache import MongoCache

from splunk_connect_for_snmp.common.common import (
    get_mongo_client,
    get_startup_logger,
    human_bool,
)
from splunk_connect_for_snmp.common.inventory_record import InventoryRecord
from splunk_connect_for_snmp.common.requests import CachedLimiterSession
from splunk_connect_for_snmp.snmp.auth import get_auth, setup_transport_target
from splunk_connect_for_snmp.snmp.context import get_context_data
from splunk_connect_for_snmp.snmp.exceptions import SnmpActionError
from splunk_connect_for_snmp.snmp.mib_index_validator import MibIndexResponseValidator
from splunk_connect_for_snmp.snmp.multi_bulk_walk_cmd import multi_bulk_walk_cmd

MIB_SOURCES = os.getenv("MIB_SOURCES", "https://pysnmp.github.io/mibs/asn1/@mib@")
MIB_INDEX = os.getenv("MIB_INDEX", "https://pysnmp.github.io/mibs/index.csv")
MIB_STANDARD = os.getenv("MIB_STANDARD", "https://pysnmp.github.io/mibs/standard.txt")
HOSTS_TO_IGNORE_NOT_INCREASING_OIDS = os.getenv("IGNORE_NOT_INCREASING_OIDS", "").split(
    ","
)
MONGO_DB = os.getenv("MONGO_DB", "sc4snmp")
IGNORE_EMPTY_VARBINDS = human_bool(os.getenv("IGNORE_EMPTY_VARBINDS", False))
CONFIG_PATH = os.getenv("CONFIG_PATH", "/app/config/config.yaml")
PROFILES_RELOAD_DELAY = int(os.getenv("PROFILES_RELOAD_DELAY", "60"))
UDP_CONNECTION_TIMEOUT = int(os.getenv("UDP_CONNECTION_TIMEOUT", 3))
MAX_OID_TO_PROCESS = int(os.getenv("MAX_OID_TO_PROCESS", 70))
PYSNMP_DEBUG = os.getenv("PYSNMP_DEBUG", "")
MAX_REPETITIONS = int(os.getenv("MAX_REPETITIONS", 10))

DEFAULT_STANDARD_MIBS = [
    "HOST-RESOURCES-MIB",
    "IF-MIB",
    "IP-MIB",
    "SNMPv2-MIB",
    "TCP-MIB",
    "UDP-MIB",
]

PYSNMP_PROTOCOL_MIBS = (
    "SNMPv2-MIB",
    "SNMP-MPD-MIB",
    "SNMP-COMMUNITY-MIB",
    "SNMP-TARGET-MIB",
    "SNMP-USER-BASED-SM-MIB",
)

logger = get_task_logger(__name__)
startup_logger = get_startup_logger(f"{__name__}.startup")


if PYSNMP_DEBUG:
    # Usage: PYSNMP_DEBUG=dsp,msgproc,io

    # List of available debug flags:
    # io, dsp, msgproc, secmod, mibbuild, mibview, mibinstrum, acl, proxy, app, all

    from pysnmp import debug

    debug_flags = list(debug.FLAG_MAP.keys())
    enabled_debug_flags = [
        debug_flag.strip()
        for debug_flag in PYSNMP_DEBUG.split(",")
        if debug_flag.strip() in debug_flags
    ]

    if enabled_debug_flags:
        debug.set_logger(
            debug.Debug(*enabled_debug_flags, options={"loggerName": logger})
        )


def return_address_and_port(target):
    if ":" in target:
        address_tuple = target.rsplit(":", 1)
        return address_tuple[0], int(address_tuple[1])
    else:
        return target, 161


def is_increasing_oids_ignored(host, port):
    if (
        host in HOSTS_TO_IGNORE_NOT_INCREASING_OIDS
        or f"{host}:{port}" in HOSTS_TO_IGNORE_NOT_INCREASING_OIDS
    ):
        return True
    return False


def get_inventory(mongo_inventory, address):
    host, port = return_address_and_port(address)
    ir_doc = mongo_inventory.find_one({"address": host, "port": port})
    if ir_doc is None:
        raise ValueError(f"Inventory Doc deleted unable to complete task for {address}")
    logger.debug("%s", ir_doc)
    ir_doc.pop("_id", None)
    return InventoryRecord(**ir_doc)


def _any_failure_happened(
    error_indication, error_status, error_index, varbinds: tuple, address, is_walk
) -> bool:
    """
    This function checks if any failure happened during GET or BULK operation.
    :param error_indication: True value indicates SNMP engine error.
    :param error_status: True value indicates SNMP PDU error.
    :param error_index: Non-zero value refers to varBinds[errorIndex-1].
    :param varbinds: a sequential tuple of varbinds
    :param address: IP address.
    :param is_walk: A bool indicating whether walk is True or False
    :return: if any failure happened
    """
    if error_indication:
        if isinstance(error_indication, EmptyResponse) and IGNORE_EMPTY_VARBINDS:
            return False
        raise SnmpActionError(
            f"An error of SNMP isWalk={is_walk} for a host {address} occurred: {error_indication}"
        )
    elif error_status:
        result = "{} at {}".format(
            error_status.prettyPrint(),
            error_index and varbinds[int(error_index) - 1][0] or "?",
        )
        raise SnmpActionError(
            f"An error of SNMP isWalk={is_walk} for a host {address} occurred: {result}"
        )
    return False


def is_mib_resolved(id):
    if (
        id.startswith("RFC1213-MIB::")
        or id.startswith("SNMPv2-SMI::enterprises.")
        or id.startswith("SNMPv2-SMI::mib-2")
    ):
        return False
    else:
        return True


def get_group_key(mib, oid, index) -> str:
    parts = []
    for iv in index:
        ivt = type(iv._value).__name__
        # Object Name means this is by itself
        if ivt == "ObjectName":
            parts.append(f"{ivt}={oid}")
        elif ivt == "tuple":
            ivtp = []
            for iv_tuple in iv._value:
                try:
                    ivtp.append(f"{type(iv_tuple).__name__}={str(iv_tuple._value)}")
                except Exception:
                    ivtp.append(f"{type(iv_tuple).__name__}={str(iv_tuple)}")
            parts.append(f"{ivt}={'|'.join(ivtp)}")
        else:
            parts.append(f"{ivt}={str(iv._value)}")
    return mib + "::" + ";".join(parts)


MTYPES_CC = tuple(
    [
        "Counter32",
        "Counter64",
        "TimeTicks",
        "CounterBasedGauge64",
        "ZeroBasedCounter64",
        "TimeStamp",
    ]
)
MTYPES_G = tuple(
    [
        "Gauge32",
        "Gauge64",
        "Integer",
        "Integer32",
        "Unsigned32",
        "Unsigned64",
        "TimeInterval",
        "TestAndIncr",
        "ZeroBasedCounter32",
    ]
)
MTYPES_R = tuple(["ObjectIdentifier", "ObjectIdentity"])
MTYPES = tuple(["cc", "c", "g"])


_PRINTABLE_OCTETS = frozenset(range(0x20, 0x7F))  # space .. '~'


def _looks_like_raw_address(octets: bytes) -> bool:
    """
    True for 4/16-octet payloads that look like raw network-order address bytes.

    The trap receiver has no MIB context, so an InetAddress arrives as a bare
    OCTET STRING with no type hint. Real address bytes are almost always
    non-printable; printable runs (e.g. b"eth0", b"ABCD") are far more likely to
    be text and must not be mangled into a bogus IP.
    """
    return len(octets) in (4, 16) and any(b not in _PRINTABLE_OCTETS for b in octets)


def format_trap_varbind_value(val) -> str:
    """
    Serialize a trap varbind ASN.1 value for the Celery worker queue.

    Genuine SNMP ``IpAddress`` values already ``prettyPrint()`` as dotted-quad.
    Bare OCTET STRINGs that look like raw address bytes (e.g. InetAddress before
    MIB resolution) are rendered as IPv4/IPv6; other binary payloads fall back to
    hex so they are not corrupted. ``prettyPrint()`` normally returns a string;
    empty string is common for opaque OCTET STRINGs and ``None`` is handled
    defensively.
    """
    if isinstance(val, rfc1902.IpAddress):
        return val.prettyPrint()

    displayed = val.prettyPrint() if hasattr(val, "prettyPrint") else None

    with suppress(AttributeError, TypeError, ValueError):
        octets = bytes(val.asOctets())
        if _looks_like_raw_address(octets):
            if len(octets) == 4:
                return str(ipaddress.IPv4Address(octets))
            return str(ipaddress.IPv6Address(octets))
        if (displayed is None or displayed == "") and octets:
            return "0x" + octets.hex()

    return displayed if displayed is not None else ""


def value_as_best(value) -> Union[str, float]:
    try:
        return float(value)
    except ValueError:
        return value
    except TypeError:
        return value


def _safe_str(render) -> str:
    """Return ``render()`` as text, or a description of the error it raised."""
    try:
        return str(render())
    except Exception as exc:
        return f"<{type(exc).__name__}: {exc}>"


def raw_value_text(snmp_val) -> str:
    """
    Text of the value held by an SNMP object, without applying the MIB display hint.

    Used when ``prettyPrint()`` fails because the object's class (taken from the MIB)
    does not match the type the agent actually sent.
    """
    raw = getattr(snmp_val, "_value", None)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace")
    return "" if raw is None else str(raw)


def describe_varbind(varbind) -> str:
    """
    Render a varbind for log messages without ever raising.

    ``str(varbind)`` calls ``prettyPrint()`` on the value, which is the same call that
    failed when the varbind could not be processed. Formatting the varbind inside the
    ``except`` block therefore raised again and aborted the whole poll. Every part
    below is rendered on its own, so one failing part cannot hide the others.

    :param varbind: ObjectType (OID identity, value) as returned by pysnmp
    :return: single-line description with the OID, the value class and tag set and the
        raw value
    """
    try:
        identity, value = varbind[0], varbind[1]
    except Exception as exc:
        return f"<unreadable varbind {type(varbind).__name__}: {exc}>"

    value_type = type(value)
    return (
        f"oid={_safe_str(identity.get_oid)} "
        f"name={_safe_str(identity.prettyPrint)} "
        f"value_class={value_type.__name__} "
        f"value_bases={[base.__name__ for base in value_type.__mro__[1:5]]} "
        f"value_tags={_safe_str(lambda: value.tagSet)} "
        f"raw_value={_safe_str(lambda: repr(value._value))} "
        f"pretty_value={_safe_str(value.prettyPrint)}"
    )


def map_metric_type(t, snmp_value):
    if t in MTYPES_CC:
        metric_type = "cc"
    elif t in MTYPES_G:
        metric_type = "g"
    elif t in MTYPES_R:
        metric_type = "r"
    else:
        metric_type = "f"
    # If this claims to be a metric type but isn't a number make it a te (type error)
    if metric_type in MTYPES:
        try:
            float(snmp_value)
        except ValueError:
            metric_type = "te"
    return metric_type


def fill_empty_value(index_number, metric_value, target):
    if metric_value is None or (isinstance(metric_value, str) and not metric_value):
        if isinstance(index_number, bytes):
            try:
                metric_value = str(index_number, "utf-8")
            except UnicodeDecodeError:
                logger.error(
                    "index_number=%s metric_value=%s target=%s",
                    index_number,
                    metric_value,
                    target,
                )
                metric_value = "sc4snmp:unconvertable"
        else:
            metric_value = index_number
    return metric_value


def extract_index_number(index):
    if not index:
        return 0
    index_number = index[0]._value
    if isinstance(index_number, typing.Tuple):
        index_number = index_number[0] if index_number else 0
    return index_number


def extract_indexes(index):
    """
    Extracts indexes from OIDs of metrics.
    Not always MIB files are structurized the way one of the field is a meaningful index.
    :param index: pysnmp object retrieved from a device
    :return: list
    """
    indexes_to_return = []
    if not index:
        return [0]
    if isinstance(index, tuple):
        for element in index:
            if isinstance(element._value, bytes):
                element_value = ".".join(str(byte) for byte in element._value)
                indexes_to_return.append(element_value)
            elif isinstance(element._value, tuple):
                element_value = list(element)
                indexes_to_return += element_value
            else:
                indexes_to_return.append(element._value)
    return indexes_to_return


class Poller(Task):
    def __init__(self, **kwargs):
        self.standard_mibs = []
        self.mongo_client = get_mongo_client()

        if kwargs.get("no_mongo"):
            self.session = Session()
            self._uses_cached_mib_index_session = False
        else:
            self.session = CachedLimiterSession(
                per_second=120,
                backend=MongoCache(connection=self.mongo_client, db_name=MONGO_DB),
                expire_after=1800,
                match_headers=False,
                stale_if_error=True,
                allowable_codes=[200],
                autoclose=False,  # don't close the shared process-wide client
            )
            self._uses_cached_mib_index_session = True

        self.profiles_manager = ProfilesManager(self.mongo_client)
        self.profiles = self.profiles_manager.return_collection()
        self.profiles_collection = ProfileCollection(self.profiles)
        self.profiles_collection.process_profiles()
        self.last_modified = time.time()
        self.already_loaded_mibs = set()
        # MIBs we have tried to load (loaded or failed); prevents retrying a
        # persistently-missing MIB on every trap (and the warning spam).
        self.already_attempted_mibs = set()
        # Reusing the MIB data across task runs while creating each network engine
        # inside the event loop used by its poll or walk.
        self.builder = builder.MibBuilder()
        self.mib_view_controller = view.MibViewController(self.builder)
        # Loading the protocol MIBs that SnmpEngine normally adds to its own builder.
        self.builder.load_modules(*PYSNMP_PROTOCOL_MIBS)
        compiler.add_mib_compiler(self.builder, sources=[MIB_SOURCES])

        for mib in DEFAULT_STANDARD_MIBS:
            self.standard_mibs.append(mib)
            self.builder.load_modules(mib)

        self.mib_map: Dict[str, str] = {}
        if not self._refresh_mib_map(reason="startup"):
            raise RuntimeError("Unable to initialize the MIB index")
        # Drop the MIB server connection so forked children don't inherit its socket.
        self.session.close()

    def rebind_mongo_client(self):
        """Use this process's MongoClient; called in each forked child."""
        # self.session keeps the parent's (closed) client; only startup uses it.
        self.mongo_client = get_mongo_client()
        self.profiles_manager = ProfilesManager(self.mongo_client)

    def _refresh_mib_map(self, reason: str) -> bool:
        """
        Retrieve the MIB index and rebuild the worker's in-memory mapping.

        Cached sessions conditionally revalidate the stored response with
        mibserver. A changed index replaces the cached response, while an
        unchanged or stale fallback response can reuse the cached body. The
        returned CSV is parsed into a temporary dictionary, and ``mib_map`` is
        replaced only when the result contains at least one mapping. Otherwise,
        the existing map is preserved.

        :param reason: Reason the refresh was requested, such as worker startup

        :return: True when a usable MIB index was loaded, otherwise False
        """
        conditional_refresh = self._uses_cached_mib_index_session
        previous_mapping_count = len(self.mib_map)
        response_validator: MibIndexResponseValidator = MibIndexResponseValidator()
        response_hooks = {"response": response_validator}

        startup_logger.info(
            "MIB index refresh requested reason=%s task=%s conditional_refresh=%s",
            reason,
            self.name,
            conditional_refresh,
        )
        try:
            if conditional_refresh:
                # Revalidate the cached index. requests-cache may reuse it when it
                # is unchanged or mibserver is unavailable.
                response = self.session.get(
                    MIB_INDEX, refresh=True, hooks=response_hooks
                )
            else:
                response = self.session.get(MIB_INDEX, hooks=response_hooks)
        except (RequestException, pymongo.errors.PyMongoError) as exc:
            failed_response = getattr(exc, "response", None)
            status_code = getattr(failed_response, "status_code", "unavailable")
            from_cache = getattr(failed_response, "from_cache", "unknown")
            startup_logger.exception(
                "MIB index refresh failed reason=%s task=%s status=%s from_cache=%s "
                "valid_mappings=0 previous_map_preserved=True previous_mappings=%s",
                reason,
                self.name,
                status_code,
                from_cache,
                previous_mapping_count,
            )
            return False

        status_code = response.status_code
        from_cache = bool(getattr(response, "from_cache", False))
        # requests-cache sets revalidated=True after a successful 304 response.
        revalidated = bool(getattr(response, "revalidated", False))
        startup_logger.info(
            "MIB index refresh response reason=%s task=%s status=%s "
            "from_cache=%s revalidated=%s",
            reason,
            self.name,
            status_code,
            from_cache,
            revalidated,
        )

        if conditional_refresh and from_cache and not revalidated:
            startup_logger.warning(
                "Live MIB index could not be confirmed during the %s refresh "
                "task=%s; stale cached MIB metadata may be in use, and "
                "newly compiled MIBs may not be available until a successful worker "
                "restart or later refresh",
                reason,
                self.name,
            )

        if status_code != 200:
            startup_logger.error(
                "MIB index refresh failed reason=%s task=%s status=%s from_cache=%s "
                "revalidated=%s valid_mappings=0 previous_map_preserved=True "
                "previous_mappings=%s",
                reason,
                self.name,
                status_code,
                from_cache,
                revalidated,
                previous_mapping_count,
            )
            return False

        new_mib_map, malformed_rows = response_validator.parse_response(response)

        if malformed_rows:
            startup_logger.warning(
                "MIB index refresh ignored malformed rows reason=%s "
                "task=%s status=%s from_cache=%s revalidated=%s malformed_rows=%s",
                reason,
                self.name,
                status_code,
                from_cache,
                revalidated,
                malformed_rows,
            )

        if not new_mib_map:
            startup_logger.error(
                "MIB index refresh failed reason=%s task=%s status=%s from_cache=%s "
                "revalidated=%s valid_mappings=0 malformed_rows=%s "
                "previous_map_preserved=True previous_mappings=%s",
                reason,
                self.name,
                status_code,
                from_cache,
                revalidated,
                malformed_rows,
                previous_mapping_count,
            )
            return False

        self.mib_map = new_mib_map
        startup_logger.info(
            "MIB index refresh completed reason=%s task=%s status=%s from_cache=%s "
            "revalidated=%s valid_mappings=%s malformed_rows=%s",
            reason,
            self.name,
            status_code,
            from_cache,
            revalidated,
            len(new_mib_map),
            malformed_rows,
        )
        return True

    async def do_work(
        self,
        ir: InventoryRecord,
        is_walk: bool = False,
        profiles: Union[List[str], None] = None,
    ):
        """Running one poll or walk with one event-loop-owned SNMP engine.

        Celery reuses the Poller task instance, while the poll and walk entry
        points run their coroutines with asyncio.run(). A network-active
        SnmpEngine keeps the event loop used by its transport dispatcher, so it
        should not be kept across those task runs. Creating the engine here lets
        authentication, GET, and bulk walk share the current loop. Its context
        manager closes the transports on success, error, or cancellation before
        the entry point closes that loop. MIB data remains on the Poller because
        the standalone builder does not own network or event-loop resources.

        :param ir: Inventory record
        :param is_walk: Whether to run in walk mode.
        :param profiles: Profile names used to select GET and bulk-walk varbinds.
        :return: A tuple containing the retry flag and collected metrics.
        """
        retry = False
        address = transform_address_to_key(ir.address, ir.port)
        logger.info("Preparing task for %s", ir.address)

        if time.time() - self.last_modified > PROFILES_RELOAD_DELAY or is_walk:
            self.profiles = self.profiles_manager.return_collection()
            self.profiles_collection.update(self.profiles)
            self.last_modified = time.time()
            logger.debug("Profiles reloaded")

        varbinds_get, get_mapping, varbinds_bulk, bulk_mapping = self.get_varbinds(
            address, is_walk=is_walk, profiles=profiles
        )

        metrics: Dict[str, Any] = {}
        if not varbinds_get and not varbinds_bulk:
            logger.info("No work to do for %s", address)
            return False, {}

        # Keeping the engine in this scope closes its transports before the poll or
        # walk leaves the event loop pysnmp bound them to.
        with SnmpEngine() as snmp_engine:
            snmp_engine.cache["mibViewController"] = self.mib_view_controller
            auth_data = await get_auth(logger, ir, snmp_engine)
            context_data = get_context_data()

            transport = await setup_transport_target(ir)

            max_oid = (
                ir.max_oid_to_process if ir.max_oid_to_process else MAX_OID_TO_PROCESS
            )

            if varbinds_bulk:
                await self.run_bulk_request(
                    snmp_engine,
                    address,
                    auth_data,
                    bulk_mapping,
                    context_data,
                    ir,
                    metrics,
                    transport,
                    varbinds_bulk,
                    is_walk,
                    max_oid,
                )

            if varbinds_get:
                await self.run_get_request(
                    snmp_engine,
                    address,
                    auth_data,
                    context_data,
                    get_mapping,
                    ir,
                    metrics,
                    transport,
                    varbinds_get,
                    is_walk,
                    max_oid,
                )

        for group_key, metric in metrics.items():
            if "profiles" in metrics[group_key]:
                metrics[group_key]["profiles"] = ",".join(
                    metrics[group_key]["profiles"]
                )

        return retry, metrics

    async def run_get_request(
        self,
        snmp_engine,
        address,
        auth_data,
        context_data,
        get_mapping,
        ir: InventoryRecord,
        metrics: dict,
        transport,
        varbinds_get,
        is_walk,
        max_oid_to_process,
    ):
        # some devices cannot process more OID than X, so it is necessary to divide it on chunks
        for varbind_chunk in self.get_varbind_chunk(varbinds_get, max_oid_to_process):
            try:
                error_indication, error_status, error_index, varbind_table = (
                    await get_cmd(
                        snmp_engine,
                        auth_data,
                        transport,
                        context_data,
                        *varbind_chunk,
                        lookupMib=True,
                    )
                )
            except Exception as e:
                logger.exception("Error while performing get_cmd: %s", e)
                continue

            if not _any_failure_happened(
                error_indication,
                error_status,
                error_index,
                varbind_table,
                ir.address,
                is_walk,
            ):
                self.process_snmp_data(varbind_table, metrics, address, get_mapping)

    async def run_bulk_request(
        self,
        snmp_engine,
        address,
        auth_data,
        bulk_mapping,
        context_data,
        ir: InventoryRecord,
        metrics: dict,
        transport,
        varbinds_bulk,
        is_walk,
        max_oid_to_process,
    ):
        """
        Perform asynchronous SNMP BULK requests on multiple varbinds simultaneously.

        This function uses multi_bulk_walk_cmd to walk multiple SNMP varbinds in parallel
        within a single SNMP session, reducing network roundtrips and improving performance.

        :param address: IP address of the SNMP device to query
        :param auth_data: SNMP authentication data
        :param bulk_mapping: mapping dictionary to process SNMP metrics
        :param context_data: SNMP ContextData object
        :param ir: object containing SNMP device info
        :param metrics: dictionary to store metrics collected from SNMP responses
        :param transport: SNMP transport target
        :param varbinds_bulk: set of SNMP varbinds to query in parallel
        :param is_walk: boolean flag indicating if it is a walk operation

        :return: None

        ## NOTE
        - The current `bulkCmd` of PySNMP does not support the `lexicographicMode` option.
          As a result, the walk is not strictly confined to the requested varBind subtree and may go beyond the requested OID subtree,
          with a high chance of duplicate OIDs.
        - Uses custom `multi_bulk_walk_cmd` which walks multiple varbinds simultaneously
        - Each varbind respects `lexicographicMode=False` independently
        - Each varbind walks only its own OID subtree and stops at its boundary
        - Prevents walking beyond requested subtrees and eliminates duplicate OIDs
        """

        for varbind_chunk in self.get_varbind_chunk(
            list(varbinds_bulk), max_oid_to_process
        ):
            async for (
                error_indication,
                error_status,
                error_index,
                varbind_table,
            ) in multi_bulk_walk_cmd(
                snmp_engine,
                auth_data,
                transport,
                context_data,
                0,
                MAX_REPETITIONS,
                *varbind_chunk,
                lexicographicMode=False,
                lookupMib=True,
                ignoreNonIncreasingOid=is_increasing_oids_ignored(ir.address, ir.port),
            ):
                if not _any_failure_happened(
                    error_indication,
                    error_status,
                    error_index,
                    varbind_table,
                    ir.address,
                    is_walk,
                ):
                    _, tmp_mibs, _ = self.process_snmp_data(
                        varbind_table, metrics, address, bulk_mapping
                    )

                    if tmp_mibs:
                        loaded = self.load_mibs(tmp_mibs)
                        self.already_loaded_mibs.update(loaded)

                        self.process_snmp_data(
                            varbind_table, metrics, address, bulk_mapping
                        )

    def get_varbind_chunk(self, lst, n):
        for i in range(0, len(lst), n):
            yield lst[i : i + n]

    def load_mibs(self, mibs: List[str]) -> Set[str]:
        logger.info("loading mib modules %s", mibs)
        loaded = set()
        for mib in mibs:
            if mib:
                try:
                    self.builder.load_modules(mib)
                    loaded.add(mib)
                except Exception as e:
                    logger.warning("Error loading mib for %s, %s", mib, e)
        return loaded

    def is_mib_known(self, id: str, oid: str, target: str) -> Tuple[bool, str]:
        mib_map = self.mib_map
        oid_list = tuple(oid.split("."))
        # if oid match enterprise, then search should stop if there is no match to vendor
        start = 6 if oid.startswith("1.3.6.1.4.1") else 5
        for i in range(len(oid_list), start, -1):
            oid_to_check = ".".join(oid_list[:i])
            mib = mib_map.get(oid_to_check)
            if mib is not None:
                logger.debug("found %s for %s based on %s", mib, id, oid_to_check)
                return True, mib
        logger.warning("no mib found %s based on %s from %s", id, oid, target)
        return False, ""

    def get_varbinds(self, address, is_walk=False, profiles=[]):
        varbinds_bulk = set()
        varbinds_get = set()
        get_mapping = {}
        bulk_mapping = {}

        if is_walk and not profiles:
            varbinds_bulk.add(ObjectType(ObjectIdentity("1.3.6")))
            return varbinds_get, get_mapping, varbinds_bulk, bulk_mapping

        joined_profile_object = self.profiles_collection.get_polling_info_from_profiles(
            profiles, is_walk
        )
        if joined_profile_object:
            mib_families = joined_profile_object.get_mib_families()
            mib_files_to_load = [
                mib_family
                for mib_family in mib_families
                if mib_family not in self.already_loaded_mibs
            ]
            if mib_files_to_load:
                loaded = self.load_mibs(mib_files_to_load)
                self.already_loaded_mibs.update(loaded)
            (
                varbinds_get,
                get_mapping,
                varbinds_bulk,
                bulk_mapping,
            ) = joined_profile_object.return_mapping_and_varbinds()
        logger.debug("host=%s varbinds_get=%s", address, varbinds_get)
        logger.debug("host=%s get_mapping=%s", address, get_mapping)
        logger.debug("host=%s varbinds_bulk=%s", address, varbinds_bulk)
        logger.debug("host=%s bulk_mapping=%s", address, bulk_mapping)
        return varbinds_get, get_mapping, varbinds_bulk, bulk_mapping

    def process_snmp_data(self, varbind_table, metrics, target, mapping={}):
        retry = False
        remotemibs = []
        for varbind in varbind_table:
            index, metric, mib, oid, varbind_id = self.init_snmp_data(varbind)

            if is_mib_resolved(varbind_id):
                group_key = get_group_key(mib, oid, index)
                self.handle_groupkey_without_metrics(group_key, index, mapping, metrics)
                try:

                    metric_type, metric_value = self.set_metrics_index(
                        index, target, varbind
                    )

                    profile = self.set_profile_name(mapping, metric, mib, varbind_id)
                    if metric_value == "No more variables left in this MIB View":
                        continue

                    self.handle_metrics(
                        group_key,
                        metric,
                        metric_type,
                        metric_value,
                        metrics,
                        mib,
                        oid,
                        profile,
                    )
                except Exception:
                    # Do not format ``varbind`` directly: its prettyPrint() may be the
                    # call that failed above and would abort the whole poll.
                    logger.exception(
                        "Exception processing data from %s %s",
                        target,
                        describe_varbind(varbind),
                    )
            else:
                found = self.find_new_mibs(oid, remotemibs, target, varbind_id)
                if found:
                    retry = True
                    break

        return retry, remotemibs, metrics

    def find_new_mibs(self, oid, remotemibs, target, varbind_id):
        found, mib = self.is_mib_known(varbind_id, oid, target)
        if mib and mib not in remotemibs:
            remotemibs.append(mib)
        return found

    def handle_metrics(
        self, group_key, metric, metric_type, metric_value, metrics, mib, oid, profile
    ):
        if metric_type in MTYPES and (isinstance(metric_value, float)):
            metrics[group_key]["metrics"][f"{mib}.{metric}"] = {
                "time": time.time(),
                "type": metric_type,
                "value": metric_value,
                "oid": oid,
            }
            if profile and profile not in metrics[group_key]["profiles"]:
                metrics[group_key]["profiles"].append(profile)
        else:
            metrics[group_key]["fields"][f"{mib}.{metric}"] = {
                "time": time.time(),
                "type": metric_type,
                "value": metric_value,
                "oid": oid,
            }

    def set_profile_name(self, mapping, metric, mib, varbind_id):
        """
        Finds the profile named based on the passed data.
        """
        profile = None
        if mapping:
            profile = mapping.get(
                varbind_id.replace('"', ""),
                mapping.get(f"{mib}::{metric}", mapping.get(mib)),
            )
            # when varbind name differs from mib-family,
            # we are checking if there's any key that includes this mib to get profile
            profile = self.match_mapping_to_profile(mapping, mib, profile)
            profile = self.clean_profile_name(profile)
        return profile

    def clean_profile_name(self, profile):
        if profile and "__" in profile:
            profile = ",".join(name.partition("__")[0] for name in profile.split(","))
        return profile

    def match_mapping_to_profile(self, mapping, mib, profile):
        if not profile:
            key = [prof for mib_map, prof in mapping.items() if mib in mib_map]
            if key:
                profile = key[0]
        return profile

    def set_metrics_index(self, index, target, varbind):
        snmp_val = varbind[1]
        snmp_type = type(snmp_val).__name__
        metric_type = map_metric_type(snmp_type, snmp_val)
        try:
            printed_value = snmp_val.prettyPrint()
        except Exception as exc:
            printed_value = raw_value_text(snmp_val)
            logger.warning(
                "Value from %s does not match its MIB syntax "
                "(%s: %s); using the raw value. %s",
                target,
                type(exc).__name__,
                exc,
                describe_varbind(varbind),
            )
        metric_value = value_as_best(printed_value)
        index_number = extract_index_number(index)
        metric_value = fill_empty_value(index_number, metric_value, target)
        return metric_type, metric_value

    def handle_groupkey_without_metrics(self, group_key, index, mapping, metrics):
        if group_key not in metrics:
            indexes = extract_indexes(index)
            metrics[group_key] = {
                "metrics": {},
                "fields": {},
                "indexes": indexes,
            }
            if mapping:
                metrics[group_key]["profiles"] = []

    def init_snmp_data(self, varbind):
        """
        Extract SNMP varbind information.
        :param varbind: ObjectType

        :return: A index, metric, mib, oid, varbind_id
        """
        oid = str(varbind[0].get_oid())
        varbind_id = varbind[0].prettyPrint()
        mib, metric, index = varbind[0].get_mib_symbol()
        return index, metric, mib, oid, varbind_id

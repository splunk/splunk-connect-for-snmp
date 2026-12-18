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
import re
from contextlib import suppress

from splunk_connect_for_snmp.common.custom_translations import load_custom_translations

with suppress(ImportError, OSError):
    from dotenv import load_dotenv

    load_dotenv()

import json
import os
from typing import Optional, Union
from urllib.parse import urlunsplit

from celery import Task, shared_task
from celery.utils.log import get_task_logger
from requests import ConnectionError, ConnectTimeout, ReadTimeout, Session, Timeout

from splunk_connect_for_snmp.common.common import human_bool

SPLUNK_HEC_SCHEME = os.getenv("SPLUNK_HEC_SCHEME", "https")
SPLUNK_HEC_HOST = os.getenv("SPLUNK_HEC_HOST", "127.0.0.1")
SPLUNK_HEC_PORT = os.getenv("SPLUNK_HEC_PORT", None)
SPLUNK_HEC_PATH = os.getenv("SPLUNK_HEC_PATH", "services/collector")
SPLUNK_HEC_MTLS_CLIENT_CERT = os.getenv("SPLUNK_HEC_MTLS_CLIENT_CERT", None)
SPLUNK_HEC_MTLS_CLIENT_KEY = os.getenv("SPLUNK_HEC_MTLS_CLIENT_KEY", None)
SPLUNK_HEC_MTLS_CA_CERT = os.getenv("SPLUNK_HEC_MTLS_CA_CERT", None)
SPLUNK_METRIC_NAME_HYPHEN_TO_UNDERSCORE = human_bool(
    os.getenv("SPLUNK_METRIC_NAME_HYPHEN_TO_UNDERSCORE", "false")
)
METRICS_INDEXING_ENABLED = human_bool(os.getenv("METRICS_INDEXING_ENABLED", "false"))

url = {
    "scheme": SPLUNK_HEC_SCHEME,
    "hostn_enc": SPLUNK_HEC_HOST,
    "path": SPLUNK_HEC_PATH,
}
if SPLUNK_HEC_PORT:
    url["port"] = ":" + SPLUNK_HEC_PORT
else:
    url["port"] = ""
url["query"] = ""
url["frag"] = ""

SPLUNK_HEC_URI = urlunsplit(
    (
        url["scheme"],
        (url["hostn_enc"]) + (url["port"]),
        url["path"],
        url["query"],
        url["frag"],
    )
)

SPLUNK_HEC_INDEX_EVENTS = os.getenv("SPLUNK_HEC_INDEX_EVENTS", "netops")
SPLUNK_HEC_INDEX_METRICS = os.getenv("SPLUNK_HEC_INDEX_METRICS", "netmetrics")
SPLUNK_SOURCETYPE_TRAPS = os.getenv("SPLUNK_SOURCETYPE_TRAPS", "sc4snmp:traps")
SPLUNK_SOURCETYPE_POLLING_METRICS = os.getenv(
    "SPLUNK_SOURCETYPE_POLLING_METRICS", "sc4snmp:metric"
)
SPLUNK_SOURCETYPE_POLLING_EVENTS = os.getenv(
    "SPLUNK_SOURCETYPE_POLLING_EVENTS", "sc4snmp:event"
)
SC4SNMP_VERSION = os.getenv("SC4SNMP_VERSION", "0.0.0")
if human_bool(os.getenv("SPLUNK_HEC_INSECURESSL", "yes"), default=True):
    SPLUNK_HEC_TLSVERIFY = False
else:
    SPLUNK_HEC_TLSVERIFY = True

OTEL_METRICS_URL = os.getenv("OTEL_METRICS_URL", None)
SCIENTIFIC_VALUE = re.compile(r"^[+-]?\d+(\.\d+)?[eE][+-]?\d+$")

logger = get_task_logger(__name__)


def _read_hec_token() -> Optional[str]:
    """Read token from SPLUNK_HEC_TOKEN_FILE if set and readable, else from SPLUNK_HEC_TOKEN env."""
    token_file = os.getenv("SPLUNK_HEC_TOKEN_FILE")
    if token_file and os.path.isfile(token_file):
        try:
            with open(token_file, encoding="utf-8") as f:
                token = f.read().strip()
                if token:
                    return token
                logger.warning(
                    "SPLUNK_HEC_TOKEN_FILE is set and readable but the file is empty; "
                    "falling back to SPLUNK_HEC_TOKEN env."
                )
        except OSError:
            pass
    return os.getenv("SPLUNK_HEC_TOKEN", None)


SPLUNK_HEC_TOKEN = _read_hec_token()

# Token is only appropriate if we are working direct with Splunk
if SPLUNK_HEC_TOKEN:
    SPLUNK_HEC_HEADERS = {
        "Authorization": f"Splunk {SPLUNK_HEC_TOKEN}",
        "__splunk_app_name": "sc4snmp",
        "__splunk_app_version": SC4SNMP_VERSION,
    }
else:
    logger.warning(
        "SPLUNK_HEC_TOKEN is empty; data will not be sent to Splunk HEC. "
        "Set SPLUNK_HEC_TOKEN or SPLUNK_HEC_TOKEN_FILE."
    )
    SPLUNK_HEC_HEADERS = {}
SPLUNK_HEC_CHUNK_SIZE = int(os.getenv("SPLUNK_HEC_CHUNK_SIZE", "50"))

SPLUNK_AGGREGATE_TRAPS_EVENTS = human_bool(
    os.getenv("SPLUNK_AGGREGATE_TRAPS_EVENTS", "false"), default=False
)


class HECTask(Task):
    def __init__(self):
        self.session = Session()

        # if we have CA cert for verifacation and we are not under insecureSSL mode
        if (
            SPLUNK_HEC_MTLS_CA_CERT is not None
            and os.path.exists(SPLUNK_HEC_MTLS_CA_CERT)
            and SPLUNK_HEC_TLSVERIFY
        ):
            self.session.verify = SPLUNK_HEC_MTLS_CA_CERT
        else:
            self.session.verify = SPLUNK_HEC_TLSVERIFY

        self.session.headers = SPLUNK_HEC_HEADERS
        self.session.logger = logger

        if (
            SPLUNK_HEC_MTLS_CLIENT_CERT is not None
            and SPLUNK_HEC_MTLS_CLIENT_KEY is not None
            and os.path.exists(SPLUNK_HEC_MTLS_CLIENT_CERT)
            and os.path.exists(SPLUNK_HEC_MTLS_CLIENT_KEY)
        ):
            self.session.cert = (
                SPLUNK_HEC_MTLS_CLIENT_CERT,
                SPLUNK_HEC_MTLS_CLIENT_KEY,
            )


class PrepareTask(Task):
    def __init__(self):
        self.custom_translations = load_custom_translations()


# This tasks is retryable when using otel or local splunk this should be rare but
# may happen
@shared_task(
    bind=True,
    base=HECTask,
    default_retry_delay=5,
    max_retries=60,
    retry_backoff=True,
    retry_backoff_max=1,
    autoretry_for=[ConnectionError, ConnectTimeout, ReadTimeout, Timeout],
    retry_jitter=True,
)
def send(self, data):
    if SPLUNK_HEC_TOKEN:
        do_send(data["events"], SPLUNK_HEC_URI, self)
        do_send(data["metrics"], SPLUNK_HEC_URI, self)
    if OTEL_METRICS_URL:
        do_send(data["metrics"], OTEL_METRICS_URL, self)


def do_send(data, destination_url, self):
    # If a device is very large a walk may produce more than 1MB of data.
    # 50 items is a reasonable guess to keep the post under the http post size limit
    # and be reasonable efficient
    for i in range(0, len(data), SPLUNK_HEC_CHUNK_SIZE):
        # using sessions is important this avoid expensive setup time
        try:
            response = self.session.post(
                destination_url,
                data="\n".join(data[i : i + SPLUNK_HEC_CHUNK_SIZE]),
                timeout=60,
            )
        except ConnectionError:
            logger.warning("Unable to communicate with %s endpoint", destination_url)
            self.retry(countdown=30)
            raise
        # 200 is good
        if response.status_code in (200, 202):
            logger.debug("Response code is %s %s", response.status_code, response.text)
        # These errors can't be retried
        elif response.status_code in (403, 401, 400):
            logger.error("Response code is %s %s", response.status_code, response.text)
        # These can be but are not exceptions so we will setup retry ourself
        elif response.status_code in (500, 503):
            logger.warning(
                "Response code is %s %s", response.status_code, response.text
            )
            self.retry(countdown=5)
        # Any other response code is undocumented we have to treat this as fatal
        else:
            logger.error("Response code is %s %s", response.status_code, response.text)


def value_as_best(value) -> Union[str, float]:
    try:
        # When the values are of a format "849867E3" it is typically something like a serial number
        # we don't want to interpret it like a scientific notation 849867 * 10^3
        if isinstance(value, str) and SCIENTIFIC_VALUE.match(value):
            return value
        return float(value)
    except ValueError:
        return value
    except TypeError:
        return value


@shared_task(bind=True, base=PrepareTask)
def prepare(self, work):
    events = []
    metrics = []
    if work.get("sourcetype") == SPLUNK_SOURCETYPE_TRAPS:
        return {
            "events": prepare_trap_data(
                apply_custom_translations(work, self.custom_translations)
            ),
            "metrics": metrics,
        }

    work = apply_custom_translations(work, self.custom_translations)

    for key, data in work["result"].items():
        if len(data["metrics"].keys()) > 0:
            metric = {
                "time": work["time"],
                "event": "metric",
                "source": "sc4snmp",
                "sourcetype": SPLUNK_SOURCETYPE_POLLING_METRICS,
                "host": work["address"],
                "index": SPLUNK_HEC_INDEX_METRICS,
                "fields": {},
            }
            set_metrics_fields(data, metric, work)
            metrics.append(json.dumps(metric, indent=None))
        else:
            event = {
                "time": work["time"],
                "event": json.dumps(data["fields"]),
                "source": "sc4snmp",
                "sourcetype": SPLUNK_SOURCETYPE_POLLING_EVENTS,
                "host": work["address"],
                "index": SPLUNK_HEC_INDEX_EVENTS,
            }
            events.append(json.dumps(event, indent=None))

    return {"metrics": metrics, "events": events}


def set_metrics_fields(data, metric, work):
    if "frequency" in work:
        metric["fields"]["frequency"] = work["frequency"]
    if "profiles" in data:
        metric["fields"]["profiles"] = data["profiles"]
    if work.get("group"):
        metric["fields"]["group"] = work.get("group")
    for field, values in data["fields"].items():
        short_field = field.split(".")[-1]
        metric["fields"][short_field] = value_as_best(values["value"])
    for field, values in data["metrics"].items():
        if SPLUNK_METRIC_NAME_HYPHEN_TO_UNDERSCORE:
            field = field.replace("-", "_")
        metric["fields"][f"metric_name:sc4snmp.{field}"] = value_as_best(
            values["value"]
        )
    if METRICS_INDEXING_ENABLED and "indexes" in data:
        indexes_to_string = [str(index) for index in data["indexes"]]
        metric["fields"]["mibIndex"] = ".".join(indexes_to_string)


def prepare_trap_data(work):
    events = []
    for key, data in work["result"].items():
        processed = {}
        if data["metrics"]:
            for k, v in data["metrics"].items():
                processed[k] = v
                processed[k]["value"] = value_as_best(v["value"])
        event = {
            "time": work["time"],
            "event": json.dumps({**data["fields"], **processed}),
            "source": "sc4snmp",
            "sourcetype": SPLUNK_SOURCETYPE_TRAPS,
            "host": work["address"],
            "index": SPLUNK_HEC_INDEX_EVENTS,
        }
        if "fields" in work:
            event["fields"] = work["fields"]
        events.append(event)
    if SPLUNK_AGGREGATE_TRAPS_EVENTS:
        events = aggregate_traps(events)
    events = [json.dumps(e, indent=None) for e in events]
    return events


def apply_custom_translations(work, custom_translations):
    if custom_translations:
        for key, data in work["result"].items():
            apply_custom_translation_to_collection(custom_translations, data, "fields")
            apply_custom_translation_to_collection(custom_translations, data, "metrics")
    return work


def apply_custom_translation_to_collection(custom_translations, data, key):
    new_data = {}
    for field, values in data[key].items():
        # Resolved fields use the ``MIB.symbol`` format, while unresolved trap
        # varbinds use the ``unresolved::<numeric OID>`` format. Preserve unresolved
        # fields and split only at the first separator when applying custom translations.
        mib, separator, name = field.partition(".")
        if not separator:
            new_data[field] = values
            continue

        ct = custom_translations.get(mib, {}).get(name, None)
        if ct:
            if key == "fields":
                values["name"] = f"{mib}.{ct}"
            new_data[f"{mib}.{ct}"] = values
        else:
            new_data[field] = values
    data[key] = new_data


def aggregate_traps(events):
    tmp_events = {}
    for event in events:
        e = json.loads(event["event"])
        tmp_events.update(e)
    events[0]["event"] = json.dumps(tmp_events, indent=None)
    events = events[:1]
    return events

#!/usr/bin/env python3
"""Probe the vendor energy-statistics cloud API for your own heat pumps (dev tool).

**This is a development tool. It is NOT part of the shipped Home Assistant
integration.** Nothing under ``custom_components/`` imports it.

Why it exists (#265): the iLetComfort app shows energy history from a separate
vendor service (``/api/apps-oem/...``). We do not know if that service has data
for every model. This script asks the same endpoints as the app, for each
appliance on YOUR account, and prints a summary that is safe to put in a public
GitHub issue.

The summary shows only the structure of each response: dictionary keys, list
lengths and value types. It never shows energy values, serial numbers, tokens,
account data or appliance names. Exceptions: for the keys ``type`` / ``unit`` /
``yunit`` it shows short enum strings (``"heat"``, ``"kWh"``), and for date keys
it shows only the date format (``"9999-99-99"``).

The script is read-only. It sends only the queries that the app sends. It
signs each request like the app: v1 signing with the app key, plus the access
token in an ``accessToken`` header. The signing code is in ``cloud.py``.

For an EU account the script asks two hosts, because we do not know which host
an EU account must use. The summary has one block for each host.

With ``--checks``, the script also prints a ``checks:`` block for each host and
appliance. The checks read the values, but print only yes/no results, counts,
whole-hour, whole-minute and whole-percent differences, the UTC offset of the
machine, time-of-day labels and allowlisted units (see ``run_checks``).

Usage::

    python3 -m pip install requests cryptography
    export ILETCOMFORT_ACCOUNT='you@example.com'
    export ILETCOMFORT_PASSWORD='...'
    python3 scripts/energy_probe.py

The script does not need Home Assistant. It loads the integration's cloud
client from its files and does not run the integration package
``__init__.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
import os
import random
import re
import sys
import time
import types
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

if sys.version_info < (3, 9):  # pragma: no cover - checked on the user's machine
    sys.exit("energy_probe.py needs Python 3.9 or later.")

import requests

# ---------------------------------------------------------------------------
# Load the cloud client without Home Assistant
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PACKAGE_DIR = _REPO_ROOT / "custom_components" / "iletcomfort"
_SHIM = "_iletcomfort_energy_probe_shim"


def _load_integration_modules() -> tuple[Any, Any, Any, Any]:
    """Return the ``cloud``, ``const``, ``session`` and sn8 ``profile`` modules.

    ``import custom_components.iletcomfort.cloud`` runs the package
    ``__init__.py``, which imports Home Assistant. A reporter who runs this
    script usually does not have Home Assistant. Thus we register a stub
    package whose ``__path__`` is the integration directory. The relative
    imports in ``cloud.py`` (``.session``, ``.const``) then resolve inside the
    stub, and the real ``__init__.py`` does not run. Signing and password
    encryption stay in one place (``cloud.py``).
    """
    if _SHIM not in sys.modules:
        shim = types.ModuleType(_SHIM)
        shim.__path__ = [str(_PACKAGE_DIR)]
        shim.__package__ = _SHIM
        sys.modules[_SHIM] = shim
    cloud = importlib.import_module(f"{_SHIM}.cloud")
    const = importlib.import_module(f"{_SHIM}.const")
    session = importlib.import_module(f"{_SHIM}.session")

    profile_name = f"{_SHIM}.sn8_profile"
    profile = sys.modules.get(profile_name)
    if profile is None:
        # protocols/__init__.py imports the whole dialect stack; load only the
        # dependency-free profile.py file.
        spec = importlib.util.spec_from_file_location(
            profile_name, _PACKAGE_DIR / "protocols" / "profile.py",
        )
        if spec is None or spec.loader is None:  # pragma: no cover - broken checkout
            raise ImportError("cannot load protocols/profile.py")
        profile = importlib.util.module_from_spec(spec)
        sys.modules[profile_name] = profile
        spec.loader.exec_module(profile)
    return cloud, const, session, profile


_cloud, _const, _session, _profile = _load_integration_modules()

DollinCloudClient = _cloud.DollinCloudClient
ApiError = _cloud.ApiError
AuthError = _session.AuthError
REGION_URLS: dict[str, str] = _const.REGION_URLS
REGION_EU: str = _const.REGION_EU
REGION_US: str = _const.REGION_US

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Hosts of the vendor energy service for each account region, in probe order.
#: The US host is verified with a US account. Both EU hosts have the routes,
#: but we do not know which one an EU account must use, so the script asks both.
ENERGY_HOSTS: dict[str, tuple[str, ...]] = {
    REGION_US: ("https://us.ibuildinghvac.com",),
    REGION_EU: ("https://eu.ibuildinghvac.com", "https://hbtapp-prod.mideaibp.com"),
}
API_PREFIX = "/api/apps-oem"
APP_NAME = "iLetComfort"

#: The app treats ``success and errorCode == 200`` as a good v3 answer.
OK_ERROR_CODE = 200

def default_token_file(region: str) -> Path:
    """One cache file for each region: a token from one region fails on the other."""
    return Path.home() / f".iletcomfort_energy_token_{region}.json"


DEFAULT_HISTORY_DAYS = 30

SUMMARY_BEGIN = "===== BEGIN ENERGY PROBE SUMMARY (safe to paste) ====="
SUMMARY_END = "===== END ENERGY PROBE SUMMARY ====="

REDACTED = "<redacted>"
OTHER_KEY = "<data key>"
OTHER_ENUM = "<other>"

MAX_SHAPE_DEPTH = 12
MAX_SHAPE_LINES = 200
MAX_KEYS_PER_DICT = 60
MAX_ITEMS_PER_LIST = 2000
MAX_ENUM_VALUES = 12
MAX_PATTERNS = 5
MAX_ERROR_MSG = 120
# Free text is cut to this size before redaction. The e-mail pattern is
# quadratic on long text without spaces, so an uncut server message (stack
# trace, base64) could stall the probe.
MAX_REDACT_INPUT = 1024
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_RAW_TEXT = 64 * 1024

_ENUM_KEYS = frozenset({"type", "unit", "yunit"})
_DATE_KEYS = frozenset({"statisticaltime", "time", "date", "day", "starttime", "endtime"})

_IDENTIFIER_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,47}")
#: Keys with more digits than this can be data (dates, codes, serials).
_MAX_KEY_DIGITS = 3
#: Keys this long that mix letters and digits look like ids (uid, nid, hex).
_ID_LIKE_KEY_LEN = 16
#: Enum values never contain digits, so an energy value cannot pass.
_SAFE_ENUM = re.compile(r"[A-Za-z][A-Za-z_ /%-]{0,23}")
_NUMERIC_STRING = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_SN8_CODE = re.compile(r"[0-9A-Z]{8}")
_PATTERN_KEEP = set("-:/ .TZ+")
# Free text from the server can echo identifiers we do not know about.
_LONG_ALNUM = re.compile(r"[A-Za-z0-9]{16,}")
_LONG_DIGITS = re.compile(r"\d{8,}")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_EMAIL = re.compile(r"[^\s@<>\"'(),;:]+(?:@|%40)[^\s@<>\"'(),;:]+", re.IGNORECASE)
NUMBER_PLACEHOLDER = "<n>"

#: Vendor codes seen on this service, with what they mean.
_ERROR_NOTES: dict[int, str] = {
    3010: "the request had no token",
    3014: "request signature rejected (missing or wrong signing)",
    3114016: (
        "this host does not accept a token from this account's region; "
        "with two EU hosts, one of them can be the wrong host"
    ),
    500: "server error (a bogus token also gives this)",
}

LOGIN_WAR_WARNING = (
    "WARNING: the cloud allows only one active session for each account. "
    "When this script logs in, the iLetComfort app and Home Assistant lose "
    "their session and must log in again."
)

MISSING_CREDENTIALS = (
    "No usable credentials in the environment. Set ILETCOMFORT_ACCOUNT and "
    "ILETCOMFORT_PASSWORD. Do not put them on the command line: shell history "
    "and ps show the command line."
)

RAW_FILE_WARNING = (
    "Do NOT post this file. It contains your serial number and your energy "
    "values. Paste only the summary between the BEGIN and END lines."
)


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProbeDates:
    """Dates that the history endpoints ask for."""

    day: date
    start: date
    end: date


@dataclass(frozen=True)
class EndpointRequest:
    """One energy-service call."""

    name: str
    path: str
    body: dict[str, Any]


def default_dates(today: date) -> ProbeDates:
    """Yesterday for the hourly list; the 30 days up to yesterday for the daily list."""
    yesterday = today - timedelta(days=1)
    return ProbeDates(
        day=yesterday,
        start=yesterday - timedelta(days=DEFAULT_HISTORY_DAYS - 1),
        end=yesterday,
    )


def build_requests(sn: str, dates: ProbeDates) -> list[EndpointRequest]:
    """Build the calls that the iLetComfort app makes, in the app order."""

    def body(**fields: str) -> dict[str, Any]:
        return {"sn": sn, **fields, "app": APP_NAME}

    v3 = f"{API_PREFIX}/v3/energy"
    return [
        EndpointRequest("getEnergyLatest", f"{v3}/getEnergyLatest", body()),
        EndpointRequest("getTotalDetail", f"{v3}/getTotalDetail", body()),
        EndpointRequest("getSummaryDetail", f"{v3}/getSummaryDetail", body()),
        EndpointRequest(
            "getHourInfoList", f"{v3}/getHourInfoList", body(day=dates.day.isoformat()),
        ),
        EndpointRequest(
            "getAllInfoList",
            f"{v3}/getAllInfoList",
            body(
                type="DAY",
                startTime=dates.start.isoformat(),
                endTime=dates.end.isoformat(),
            ),
        ),
        EndpointRequest(
            "getStartDateForSn",
            f"{API_PREFIX}/energyStatistics/check/getStartDateForSn",
            body(nid=sn),
        ),
    ]


def encode_body(body: dict[str, Any]) -> str:
    """Return the compact JSON text that is signed and sent."""
    return json.dumps(body, separators=(",", ":"))


def build_headers(json_body: str, access_token: str) -> dict[str, str]:
    """Return the v1 headers, signed with the APP key, plus the ``accessToken`` header.

    The service rejects a request without this signature (errorCode 3014). The
    header set is the same as ``DollinCloudClient._v1_request`` in
    ``cloud.py``, but with the app key (not the iot key) and the token always
    set. ``json_body`` must be the exact text that is sent.
    """
    # Look up sign_v1 at call time, so that signing stays in cloud.py.
    signature: str
    random_value: str
    signature, random_value = _cloud.sign_v1(json_body, use_iot_key=False)
    return {
        "Content-Type": "application/json",
        "User-Agent": _cloud.APP_USER_AGENT,
        "random": random_value,
        "src": "20",
        "appid": _cloud.APP_ID,
        "language": "en_US",
        "clienttype": "2",
        "appvnum": "1.6.4",
        "stamp": time.strftime("%Y%m%d%H%M%S"),
        "deviceid": hashlib.sha256(
            f"iletcomfort-py-{int(time.time())}".encode()
        ).hexdigest()[:32].upper(),
        "sign": signature,
        "reqid": hashlib.md5(
            f"{time.time()}-{random.random()}".encode()
        ).hexdigest(),
        "accessToken": access_token,
    }


@dataclass
class EndpointResult:
    """What one call returned. ``payload`` is set only for parsed JSON."""

    http_status: int | None = None
    byte_count: int = 0
    payload: Any = None
    is_json: bool = False
    error: str | None = None
    raw_text: str | None = field(default=None, repr=False)
    #: The signature that was sent. Only for redaction; never print or save it.
    sent_sign: str = field(default="", repr=False)


def post_endpoint(
    http: requests.Session,
    host: str,
    request: EndpointRequest,
    access_token: str,
    *,
    timeout: float,
) -> EndpointResult:
    """POST one call. Never raises for network, HTTP or JSON errors.

    The signature is over the JSON text, and the same text goes out as UTF-8
    bytes. (requests encodes a ``str`` body as Latin-1.)
    """
    sent_sign = ""
    try:
        json_body = encode_body(request.body)
        headers = build_headers(json_body, access_token)
        sent_sign = headers["sign"]
        response = http.post(
            host.rstrip("/") + request.path,
            data=json_body.encode("utf-8"),
            headers=headers,
            timeout=timeout,
            # requests forwards custom headers (the token) to a redirect target.
            allow_redirects=False,
        )
    except Exception as err:  # noqa: BLE001 - one bad endpoint must not stop the run
        # RequestException and also unexpected errors (for example
        # UnicodeEncodeError). The exception text can contain the URL or
        # the serial; print only the class.
        return EndpointResult(error=f"request failed: {type(err).__name__}", sent_sign=sent_sign)

    content = response.content or b""
    result = EndpointResult(
        http_status=response.status_code, byte_count=len(content), sent_sign=sent_sign,
    )
    if len(content) > MAX_BODY_BYTES:
        result.error = "response too large; not parsed"
        return result
    result.raw_text = content[:MAX_RAW_TEXT].decode("utf-8", errors="replace")
    if not 200 <= response.status_code < 300:
        result.error = "HTTP error; body not shown"
        return result
    try:
        result.payload = json.loads(content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        result.error = "response is not JSON; body not shown"
        return result
    result.is_json = True
    return result


# ---------------------------------------------------------------------------
# Redaction and shape description
# ---------------------------------------------------------------------------

def secret_variants(secrets: Iterable[str]) -> tuple[str, ...]:
    """Return the lower-case forms of each secret, also URL-encoded.

    The server can echo a value in another case (``John.Doe@...``) or
    URL-encoded (``john.doe%40...``). Longest first, so that a long secret
    is replaced before a short secret inside it.
    """
    found: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        for variant in (secret, quote(secret, safe=""), secret.replace("@", "%40")):
            found.add(variant.lower())
    return tuple(sorted(found, key=len, reverse=True))


def _secret_pattern(secrets: Iterable[str]) -> re.Pattern[str] | None:
    variants = secret_variants(secrets)
    if not variants:
        return None
    # One pass, so that a secret cannot match inside an earlier placeholder.
    return re.compile("|".join(re.escape(v) for v in variants), re.IGNORECASE)


def redact_text(text: str, secrets: Iterable[str], *, keep_numbers: bool = False) -> str:
    """Remove secrets, e-mail addresses, long ids and numbers from free text.

    Every number becomes ``<n>``, so that no energy value or part of a serial
    reaches the summary. ``keep_numbers`` keeps short numbers (for the vendor
    code in a login error); runs of 8 or more digits are still removed.
    """
    if len(text) > MAX_REDACT_INPUT:
        # Drop the last, possibly split, word so that the cut cannot leave
        # part of an address or id that the patterns no longer match.
        text = text[:MAX_REDACT_INPUT].rsplit(None, 1)[0] + " ..."
    pattern = _secret_pattern(secrets)
    if pattern is not None:
        text = pattern.sub(REDACTED, text)
    text = _EMAIL.sub(REDACTED, text)
    text = _LONG_ALNUM.sub(REDACTED, text)
    if keep_numbers:
        text = _LONG_DIGITS.sub(REDACTED, text)
    else:
        text = _NUMBER.sub(NUMBER_PLACEHOLDER, text)
    # Keep the text on one line and free of control characters.
    return "".join(ch if ch.isprintable() else " " for ch in text)


def redact_deep(value: Any, secrets: Iterable[str]) -> Any:
    """Return ``value`` with every secret (any case) replaced in every string and key."""
    pattern = _secret_pattern(secrets)

    def scrub(text: str) -> str:
        return text if pattern is None else pattern.sub(REDACTED, text)

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return scrub(item)
        if isinstance(item, dict):
            return {scrub(str(k)): walk(v) for k, v in item.items()}
        if isinstance(item, list):
            return [walk(v) for v in item]
        return item

    return walk(value)


def _contains_secret(text: str, variants: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(v in lowered for v in variants)


def _safe_key(key: Any, variants: tuple[str, ...]) -> str:
    """Return a key that is safe to print, or :data:`OTHER_KEY`.

    Keys can be data (dates, serials, hex ids). Print only short
    identifier-like keys with few digits.
    """
    if not isinstance(key, str) or not _IDENTIFIER_KEY.fullmatch(key):
        return OTHER_KEY
    digits = sum(ch.isdigit() for ch in key)
    if digits > _MAX_KEY_DIGITS:
        return OTHER_KEY
    if len(key) >= _ID_LIKE_KEY_LEN and digits and any(ch.isalpha() for ch in key):
        return OTHER_KEY
    if _contains_secret(key, variants):
        return OTHER_KEY
    return key


def _safe_enum(value: str, variants: tuple[str, ...]) -> str:
    if _SAFE_ENUM.fullmatch(value) and not _contains_secret(value, variants):
        return value
    return OTHER_ENUM


def date_pattern(value: str) -> str:
    """Return the format of a date string: digits become 9, letters become a."""
    out = []
    for ch in value[:32]:
        if ch.isdigit():
            out.append("9")
        elif ch in _PATTERN_KEEP:
            out.append(ch)
        elif ch.isalpha():
            out.append("a")
        else:
            out.append("?")
    if len(value) > 32:
        out.append("...")
    return "".join(out)


@dataclass
class _Node:
    """Merged structure of all values seen at one path."""

    kinds: set[str] = field(default_factory=set)
    children: dict[str, _Node] = field(default_factory=dict)
    item: _Node | None = None
    min_len: int | None = None
    max_len: int | None = None
    enums: set[str] = field(default_factory=set)
    patterns: set[str] = field(default_factory=set)
    numbers: int = 0
    nonzero: int = 0
    dropped_keys: int = 0
    dropped_items: bool = False
    depth_limited: bool = False


def _number_is_zero(value: float) -> bool:
    return value == 0


def _walk(value: Any, node: _Node, key: str | None, depth: int, secrets: tuple[str, ...]) -> None:
    if depth > MAX_SHAPE_DEPTH:
        node.depth_limited = True
        return
    lowered = key.lower() if key else ""
    if value is None:
        node.kinds.add("null")
    elif isinstance(value, bool):
        node.kinds.add("bool")
    elif isinstance(value, (int, float)):
        node.kinds.add(type(value).__name__)
        node.numbers += 1
        if not _number_is_zero(value):
            node.nonzero += 1
    elif isinstance(value, str):
        if lowered in _DATE_KEYS:
            node.kinds.add("str")
            if len(node.patterns) < MAX_PATTERNS:
                node.patterns.add(date_pattern(value))
        elif lowered in _ENUM_KEYS:
            node.kinds.add("str")
            if len(node.enums) < MAX_ENUM_VALUES:
                node.enums.add(_safe_enum(value, secrets))
        elif _NUMERIC_STRING.fullmatch(value.strip()):
            node.kinds.add("numeric str")
            node.numbers += 1
            if not _number_is_zero(float(value)):
                node.nonzero += 1
        else:
            node.kinds.add("str")
    elif isinstance(value, dict):
        node.kinds.add("dict")
        for raw_key, child_value in value.items():
            label = _safe_key(raw_key, secrets)
            child = node.children.get(label)
            if child is None:
                if len(node.children) >= MAX_KEYS_PER_DICT:
                    node.dropped_keys += 1
                    continue
                child = node.children[label] = _Node()
            _walk(child_value, child, label, depth + 1, secrets)
    elif isinstance(value, list):
        node.kinds.add("list")
        length = len(value)
        node.min_len = length if node.min_len is None else min(node.min_len, length)
        node.max_len = length if node.max_len is None else max(node.max_len, length)
        if node.item is None:
            node.item = _Node()
        if length > MAX_ITEMS_PER_LIST:
            node.dropped_items = True
        for element in value[:MAX_ITEMS_PER_LIST]:
            _walk(element, node.item, key, depth + 1, secrets)
    else:
        node.kinds.add(type(value).__name__)


_KIND_ORDER = ("dict", "list", "str", "numeric str", "int", "float", "bool", "null")


def _describe(node: _Node) -> str:
    if node.depth_limited and not node.kinds:
        return "... (depth limit)"
    parts: list[str] = []
    for kind in sorted(node.kinds, key=lambda k: (_KIND_ORDER.index(k) if k in _KIND_ORDER else 99, k)):
        if kind == "list":
            if node.min_len == node.max_len:
                parts.append(f"list[{node.min_len}]")
            else:
                parts.append(f"list[{node.min_len}..{node.max_len}]")
        else:
            parts.append(kind)
    text = " | ".join(parts) or "?"
    if node.enums:
        text += " values [" + ", ".join(json.dumps(v) for v in sorted(node.enums)) + "]"
    if node.patterns:
        text += " format [" + ", ".join(json.dumps(p) for p in sorted(node.patterns)) + "]"
    if node.numbers:
        all_zero = "yes" if node.nonzero == 0 else "no"
        text += f" (numbers: {node.numbers}, all zero/null: {all_zero})"
    if node.dropped_items:
        text += f" (only the first {MAX_ITEMS_PER_LIST} items read)"
    if node.depth_limited:
        text += " ... (depth limit)"
    return text


def _render(node: _Node, label: str, indent: int, lines: list[str]) -> bool:
    """Append lines; return False when the line limit stops the output."""
    if len(lines) >= MAX_SHAPE_LINES:
        lines.append("... (output limit)")
        return False
    lines.append(f"{'  ' * indent}{label}: {_describe(node)}")
    for child_label, child in node.children.items():
        if not _render(child, child_label, indent + 1, lines):
            return False
    if node.dropped_keys:
        if len(lines) >= MAX_SHAPE_LINES:
            lines.append("... (output limit)")
            return False
        lines.append(f"{'  ' * (indent + 1)}({node.dropped_keys} more keys not shown)")
    if node.item is not None and (node.item.kinds or node.item.depth_limited):
        return _render(node.item, "[*]", indent + 1, lines)
    return True


def describe_shape(value: Any, *, secrets: frozenset[str], label: str = "data") -> list[str]:
    """Describe the structure of ``value`` without any of its values.

    Shows keys, list lengths and leaf types. Exceptions: short enum strings
    under ``type``/``unit``/``yunit``, the format of date strings, and a flag
    that tells if all numbers at a path are zero or null.
    """
    root = _Node()
    _walk(value, root, None, 0, secret_variants(secrets))
    lines: list[str] = []
    _render(root, label, 0, lines)
    return lines


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

def _scalar_label(value: Any) -> str:
    if value is None:
        return "missing"
    if isinstance(value, bool):
        return "true" if value else "false"
    return f"<{type(value).__name__}>"


def _error_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit() and len(value) <= 10:
        return int(value)
    return None


def summarize_result(name: str, result: EndpointResult, secrets: frozenset[str]) -> list[str]:
    """Return the pasteable lines for one endpoint."""
    if result.http_status is None:
        return [f"{name}: {result.error}"]
    head = f"{name}: HTTP {result.http_status}"
    if not result.is_json:
        return [f"{head}, {result.byte_count} bytes, {result.error}"]

    payload = result.payload
    if not isinstance(payload, dict) or not ({"success", "errorCode"} & payload.keys()):
        lines = [f"{head}, JSON is not an envelope (top level: {type(payload).__name__})"]
        lines += ["  " + line for line in describe_shape(payload, secrets=secrets, label="body")]
        return lines

    success = payload.get("success")
    code = _error_code(payload.get("errorCode"))
    code_text = str(code) if code is not None else _scalar_label(payload.get("errorCode"))
    ok = success is True and code == OK_ERROR_CODE
    lines = [
        f"{head}, success={_scalar_label(success)}, errorCode={code_text}, "
        f"ok={'yes' if ok else 'no'}"
    ]
    message = payload.get("errorMsg")
    if isinstance(message, str):
        cleaned = redact_text(message, secrets).replace('"', "'").replace("\\", "/")
        lines.append(f'  errorMsg="{cleaned[:MAX_ERROR_MSG]}"')
    elif message is not None:
        lines.append(f"  errorMsg={_scalar_label(message)}")
    if code is not None and code in _ERROR_NOTES:
        lines.append(f"  note: {_ERROR_NOTES[code]}")
    lines += ["  " + line for line in describe_shape(payload.get("data"), secrets=secrets)]
    return lines


def safe_sn8(appliance: dict[str, Any]) -> str:
    """Return the appliance sn8 if it is a plain 8-character model code."""
    sn8, _source = _profile.appliance_sn8(appliance)
    if isinstance(sn8, str) and _SN8_CODE.fullmatch(sn8):
        return sn8
    return "unknown"


def describe_serial(sn: Any) -> str:
    """Describe the serial format without the serial."""
    if not isinstance(sn, str) or not sn:
        return "sn: missing"
    plain = _profile.sn8_from_serial(sn) is not None
    return f"sn: {len(sn)} chars, plain C3 serial form: {'yes' if plain else 'no'}"


def _appliance_secrets(appliances: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for appliance in appliances:
        for key in ("sn", "applianceCode", "name", "owner", "uid", "id", "nid"):
            value = appliance.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                text = str(value)
                if len(text) >= 3:
                    found.add(text)
    return found


# ---------------------------------------------------------------------------
# Checks (--checks)
# ---------------------------------------------------------------------------
#
# The checks read the energy values, but they print only: counts, whole-hour
# and whole-minute differences, UTC offsets, whole percents (clamped to
# +-999), time-of-day labels (from a parsed time, never the raw string),
# allowlisted units, enum-safe type names and letters-only key names. A check
# that cannot read its input prints "unknown (<fixed reason>)". It never
# prints exception text, because that text can contain a value.

ELECTRICITY_LIST = "electricityInfoDTOS"
ELECTRICITY_POINTS = "electricityInfoListDTOS"
ENERGY_LIST = "energyInfoListDTOS"
ENERGY_POINTS = "energyInfoListDTOS"
COP_LIST = "copInfoListDTOS"
COP_POINTS = "copInfoListDTOS"
KNOWN_DATA_KEYS = frozenset({ELECTRICITY_LIST, ENERGY_LIST, COP_LIST})
ENERGY_PARTS = ("heat", "dhw", "cool")

#: Wide limits, so that no sum or ratio of server values overflows.
_EXACT = Context(prec=60, Emax=999_999_999_999, Emin=-999_999_999_999)
#: Larger time differences print as ">48 h" / ">1440 min": they could tell a date.
MAX_HOURS_DIFF = 48
MAX_MINUTES_DIFF = 1440
#: A larger relative difference prints as ">999%": a tiny denominator must
#: not echo an energy value.
MAX_PERCENT = 999
MAX_RECHECK_MINUTES = 30
MAX_TEMP_DAYS = 14

HOUR_FORMAT = "%Y-%m-%d %H:%M:%S"
#: Units that a check can print. Other units print as ``<other>``.
SAFE_UNITS = frozenset({"°C", "℃", "°F", "℉", "K", "kWh", "Wh", "kW", "W", "%", "Hz", "kPa", "bar"})
TEMP_UNITS = frozenset({"°C", "℃", "°F", "℉"})
_LETTERS_KEY = re.compile(r"[A-Za-z][A-Za-z]{0,47}")


class CheckUnknown(Exception):
    """A check cannot read its input. The message is a fixed reason, never data."""


def response_data(result: EndpointResult | None) -> Any:
    """Return ``data`` of a parsed envelope, or ``None``."""
    if result is None or not result.is_json or not isinstance(result.payload, dict):
        return None
    return result.payload.get("data")


def _hour_label(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, HOUR_FORMAT)
    except ValueError:
        return None


def _day_label(value: Any) -> date | None:
    """Return the date of a daily label (``YYYY-MM-DD``) or of an hourly label."""
    if not isinstance(value, str):
        return None
    hour = _hour_label(value)
    if hour is not None:
        return hour.date()
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None




def series_by_type(data: Any, list_key: str, points_key: str) -> dict[str, list[dict[str, Any]]]:
    """Return ``{type: [point, ...]}`` for one DTO list. Raise :class:`CheckUnknown`."""
    if not isinstance(data, dict):
        raise CheckUnknown("no data")
    groups = data.get(list_key)
    if not isinstance(groups, list):
        raise CheckUnknown(f"no {list_key} list")
    out: dict[str, list[dict[str, Any]]] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        kind = group.get("type")
        points = group.get(points_key)
        if isinstance(kind, str) and isinstance(points, list) and kind not in out:
            out[kind] = [p for p in points if isinstance(p, dict)]
    if not out:
        raise CheckUnknown(f"no typed series in {list_key}")
    return out


def _all_series(data: Any, list_key: str, points_key: str) -> list[dict[str, Any]]:
    series = series_by_type(data, list_key, points_key).get("all")
    if series is None:
        raise CheckUnknown("no 'all' series")
    return series


def _clamped(value: int, limit: int, unit: str) -> str:
    """Return ``value unit``, or ``>limit unit`` / ``<-limit unit``.

    A large difference is clamped, so that it cannot tell the date of a label.
    """
    if value > limit:
        return f">{limit} {unit}"
    if value < -limit:
        return f"<-{limit} {unit}"
    return f"{value} {unit}"


def _hours_text(delta: timedelta) -> str:
    return _clamped(math.floor(delta.total_seconds() / 3600), MAX_HOURS_DIFF, "h")


def _minutes_text(delta: timedelta) -> str:
    return _clamped(math.floor(delta.total_seconds() / 60), MAX_MINUTES_DIFF, "min")


def format_utc_offset(offset: timedelta | None) -> str:
    """Return ``+HH:MM`` / ``-HH:MM``."""
    if offset is None:
        raise CheckUnknown("the machine has no UTC offset")
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True)
class _Value:
    """An exact value and its rounding: half a unit of its last decimal place."""

    number: Decimal
    rounding: Decimal


def _value(raw: Any) -> _Value | None:
    """Parse a number or numeric string exactly; ``None`` for null, "" and others.

    A string keeps its decimal places (``"0.30"`` has 2). A JSON number uses
    its shortest text (``0.1`` has 1), so float noise does not count. A zero
    counts as exact: the service sends ``"0"`` for no use.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and not math.isfinite(raw):
            return None
        text = repr(raw)
    elif isinstance(raw, str) and _NUMERIC_STRING.fullmatch(raw.strip()):
        text = raw.strip()
    else:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    exponent = number.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    rounding = Decimal(0) if number == 0 else Decimal(5) * Decimal(10) ** (-places - 1)
    return _Value(number, rounding)


def _compare(left: list[_Value], right: list[_Value]) -> tuple[str, Decimal, Decimal]:
    """Compare ``sum(left)`` with ``sum(right)``.

    Return ``("yes" | "within rounding" | "no", difference, right sum)``. The
    rounding tolerance is the sum of the rounding of every term.
    """
    with localcontext(_EXACT):
        total_left = sum((v.number for v in left), Decimal(0))
        total_right = sum((v.number for v in right), Decimal(0))
        diff = total_left - total_right
        tolerance = sum((v.rounding for v in (*left, *right)), Decimal(0))
        if diff == 0:
            return "yes", diff, total_right
        if abs(diff) <= tolerance:
            return "within rounding", diff, total_right
        return "no", diff, total_right


def _percent(diff: Decimal, base: Decimal) -> str:
    """Return the whole percent ``diff / |base|``, clamped to +-999."""
    if base == 0:
        return "unknown (daily value is zero)"
    with localcontext(_EXACT):
        ratio = diff / abs(base) * 100
        if not ratio.is_finite():
            return "unknown (no finite ratio)"
        # Clamp before rounding: a tiny base gives a very large ratio.
        if ratio > MAX_PERCENT:
            return f">{MAX_PERCENT}%"
        if ratio < -MAX_PERCENT:
            return f"<-{MAX_PERCENT}%"
        percent = int(ratio.to_integral_value(rounding=ROUND_HALF_EVEN))
    return f"{percent:+d}%" if percent else "0%"


def _verdict(left: list[_Value], right: list[_Value]) -> str:
    result, diff, base = _compare(left, right)
    if result != "no":
        return result
    return f"no, difference {_percent(diff, base)}"


def check_hour_labels(hourly: Any, day: date) -> list[str]:
    """Check 1: the hourly ``all`` electricity labels."""
    points = _all_series(hourly, ELECTRICITY_LIST, ELECTRICITY_POINTS)
    if not points:
        raise CheckUnknown("the 'all' series is empty")
    labels = [_hour_label(p.get("statisticalTime")) for p in points]
    parsed = [label for label in labels if label is not None]
    if len(parsed) != len(labels):
        raise CheckUnknown("a label is not YYYY-MM-DD HH:MM:SS")
    steps = all(b - a == timedelta(hours=1) for a, b in zip(parsed, parsed[1:]))
    same_day = all(label.date() == day for label in parsed)
    return [
        f"points {len(parsed)}, first {parsed[0].strftime('%H:%M:%S')}, "
        f"last {parsed[-1].strftime('%H:%M:%S')}, 1-hour steps: {_yes(steps)}, "
        f"all on the requested day: {_yes(same_day)}"
    ]


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


def _latest_label(points: list[dict[str, Any]], *, non_zero: bool) -> datetime | None:
    """Return the latest label with a value (or a non-zero value).

    Raise :class:`CheckUnknown` when no label has the expected format.
    """
    latest: datetime | None = None
    parsed_any = False
    for point in points:
        label = _hour_label(point.get("statisticalTime"))
        if label is None:
            continue
        parsed_any = True
        value = _value(point.get("value"))
        if value is None or (non_zero and value.number == 0):
            continue
        if latest is None or label > latest:
            latest = label
    if not parsed_any and points:
        raise CheckUnknown("a label is not YYYY-MM-DD HH:MM:SS")
    return latest


def check_time_zone(today_hourly: Any, latest: Any, now: datetime) -> list[str]:
    """Check 2: the time of the newest data against the machine clock.

    The labels have no time zone. The differences use the wall time, so on a
    day with a daylight-saving change they can be 1 hour wrong.
    """
    now_local = now.replace(tzinfo=None)
    now_utc = now.astimezone(timezone.utc).replace(tzinfo=None)
    lines = [f"machine UTC offset {format_utc_offset(now.utcoffset())}"]

    try:
        points = _all_series(today_hourly, ELECTRICITY_LIST, ELECTRICITY_POINTS)
    except CheckUnknown as err:
        lines.append(f"today hourly: unknown ({err})")
    else:
        for non_zero, text in ((False, "a value"), (True, "a non-zero value")):
            head = f"today hourly, latest label with {text}"
            try:
                label = _latest_label(points, non_zero=non_zero)
            except CheckUnknown as err:
                lines.append(f"{head}: unknown ({err})")
                continue
            if label is None:
                lines.append(f"{head}: unknown (no such label)")
            else:
                lines.append(
                    f"{head} {label.strftime('%H:%M:%S')}, "
                    f"now local minus label {_hours_text(now_local - label)}, "
                    f"now UTC minus label {_hours_text(now_utc - label)}"
                )

    dto = latest.get("electricityDTO") if isinstance(latest, dict) else None
    stamp = _hour_label(dto.get("statisticalTime")) if isinstance(dto, dict) else None
    if stamp is None:
        lines.append("getEnergyLatest electricity time: unknown (no electricityDTO.statisticalTime)")
    else:
        lines.append(
            "getEnergyLatest electricity time, "
            f"now local minus time {_minutes_text(now_local - stamp)}, "
            f"now UTC minus time {_minutes_text(now_utc - stamp)}"
        )
    return lines


def _values(points: list[dict[str, Any]], key: str) -> list[_Value]:
    return [v for v in (_value(p.get(key)) for p in points) if v is not None]


def _daily_value(points: list[dict[str, Any]], day: date, key: str) -> _Value | None:
    for point in points:
        if _day_label(point.get("statisticalTime")) == day:
            return _value(point.get(key))
    return None


def _compare_one(points: list[dict[str, Any]], daily: list[dict[str, Any]], day: date, key: str) -> str:
    values = _values(points, key)
    value = _daily_value(daily, day, key)
    if not values:
        return "unknown (no hourly values)"
    if value is None:
        return "unknown (no daily value for the day)"
    return f"equal: {_verdict(values, [value])}"


def _compare_lines(
    name: str, hourly: dict[str, list[dict[str, Any]]], daily: dict[str, list[dict[str, Any]]],
    day: date, key: str, variants: tuple[str, ...],
) -> list[str]:
    lines = []
    for kind in sorted(set(hourly) & set(daily)):
        label = f"{name} {_safe_enum(kind, variants)}"
        try:
            lines.append(f"{label}: {_compare_one(hourly[kind], daily[kind], day, key)}")
        except Exception as err:  # noqa: BLE001 - one type must not stop the others
            lines.append(f"{label}: unknown (check failed: {type(err).__name__})")
    if not lines:
        lines.append(f"{name}: unknown (no type in both lists)")
    return lines


def check_hourly_vs_daily(
    hourly: Any, daily: Any, dates: ProbeDates, secrets: frozenset[str] = frozenset(),
) -> list[str]:
    """Check 3: the sum of the hourly values against the daily value of the day."""
    if not dates.start <= dates.day <= dates.end:
        raise CheckUnknown("the daily range does not include the requested day")
    variants = secret_variants(secrets)
    lines: list[str] = []
    for name, list_key, points_key, key in (
        ("electricity", ELECTRICITY_LIST, ELECTRICITY_POINTS, "value"),
        ("energy", ENERGY_LIST, ENERGY_POINTS, "allEnergyProduce"),
    ):
        try:
            lines += _compare_lines(
                name,
                series_by_type(hourly, list_key, points_key),
                series_by_type(daily, list_key, points_key),
                dates.day, key, variants,
            )
        except CheckUnknown as err:
            lines.append(f"{name}: unknown ({err})")
    lines.append("COP: skipped (ratio)")
    return lines


class _Counts:
    """Counts of the results of one sum check."""

    def __init__(self) -> None:
        self.results = {"yes": 0, "within rounding": 0, "no": 0}
        self.unchecked = 0

    def add(self, left: list[_Value | None], right: list[_Value | None]) -> None:
        if any(v is None for v in (*left, *right)):
            self.unchecked += 1
            return
        result, _diff, _base = _compare(
            [v for v in left if v is not None], [v for v in right if v is not None],
        )
        self.results[result] += 1

    @property
    def total(self) -> int:
        return sum(self.results.values()) + self.unchecked

    def text(self) -> str:
        r = self.results
        return (
            f"yes {r['yes']}, within rounding {r['within rounding']}, no {r['no']}, "
            f"not checked {self.unchecked}"
        )


def check_thermal_fields(data: Any) -> str:
    """Check 4: allEnergyProduce = energyProduce + energyReProduce."""
    groups = series_by_type(data, ENERGY_LIST, ENERGY_POINTS)
    counts = _Counts()
    zero = 0
    for points in groups.values():
        for point in points:
            reproduce = _value(point.get("energyReProduce"))
            if reproduce is not None and reproduce.number == 0:
                zero += 1
            counts.add(
                [_value(point.get("allEnergyProduce"))],
                [_value(point.get("energyProduce")), reproduce],
            )
    if counts.total == 0:
        raise CheckUnknown("no energy points")
    return f"{counts.text()}, energyReProduce zero {zero}"


def _category_counts(groups: dict[str, list[dict[str, Any]]], parts: list[str], key: str) -> str:
    if "all" not in groups:
        raise CheckUnknown("no 'all' series")
    if not parts:
        raise CheckUnknown("no part series")
    by_label: dict[str, dict[str, _Value | None]] = {}
    for kind in ("all", *parts):
        for point in groups[kind]:
            label = point.get("statisticalTime")
            if isinstance(label, str):
                by_label.setdefault(label, {})[kind] = _value(point.get(key))
    counts = _Counts()
    for values in by_label.values():
        if "all" in values:
            counts.add([values["all"]], [values.get(kind) for kind in parts])
    if counts.total == 0:
        raise CheckUnknown("no labelled 'all' points")
    return counts.text()


def check_category_sums(data: Any, period: str) -> list[str]:
    """Check 5: ``all`` against the sum of the other types, for each label."""
    lines = []
    try:
        electricity = series_by_type(data, ELECTRICITY_LIST, ELECTRICITY_POINTS)
        parts = sorted(k for k in electricity if k != "all")
        head = f"{period} electricity (all = sum of {len(parts)} other types)"
        try:
            lines.append(f"{head}: {_category_counts(electricity, parts, 'value')}")
        except CheckUnknown as err:
            lines.append(f"{head}: unknown ({err})")
    except CheckUnknown as err:
        lines.append(f"{period} electricity: unknown ({err})")
    try:
        energy = series_by_type(data, ENERGY_LIST, ENERGY_POINTS)
        present = [k for k in ENERGY_PARTS if k in energy]
        head = f"{period} energy (all = sum of {len(present)} parts: {', '.join(present)})"
        try:
            lines.append(f"{head}: {_category_counts(energy, present, 'allEnergyProduce')}")
        except CheckUnknown as err:
            lines.append(f"{head}: unknown ({err})")
    except CheckUnknown as err:
        lines.append(f"{period} energy: unknown ({err})")
    return lines


def check_daily_range(daily: Any, dates: ProbeDates) -> str:
    """Check 6: the requested days against the returned daily points."""
    points = _all_series(daily, ELECTRICITY_LIST, ELECTRICITY_POINTS)
    days = {_day_label(p.get("statisticalTime")) for p in points}
    requested = (dates.end - dates.start).days + 1
    return (
        f"requested days {requested}, points {len(points)}, "
        f"end date present: {_yes(dates.end in days)}, "
        f"start date present: {_yes(dates.start in days)}"
    )


def _point_units(items: list[Any]) -> tuple[int, set[str]]:
    """Return the number of points and their units, also one level deeper."""
    points = 0
    units: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        nested = [v for v in item.values() if isinstance(v, list)]
        inner = [p for lst in nested for p in lst if isinstance(p, dict)]
        candidates = inner if inner else [item]
        points += len(candidates)
        for point in candidates:
            unit = point.get("unit")
            if isinstance(unit, str):
                units.add(unit if unit in SAFE_UNITS else OTHER_ENUM)
    return points, units


def check_other_keys(hourly: Any, secrets: frozenset[str]) -> list[str]:
    """Check 8: data keys that are not the three known DTO lists."""
    if not isinstance(hourly, dict):
        raise CheckUnknown("no data")
    variants = secret_variants(secrets)
    lines = []
    for key, value in hourly.items():
        if key in KNOWN_DATA_KEYS:
            continue
        name = (
            key if isinstance(key, str) and _LETTERS_KEY.fullmatch(key)
            and not _contains_secret(key, variants) else OTHER_KEY
        )
        if isinstance(value, list):
            points, units = _point_units(value)
            unit_text = "[" + ", ".join(json.dumps(u, ensure_ascii=False) for u in sorted(units)) + "]"
            lines.append(
                f"{name}, items {len(value)}, points {points}, units {unit_text if units else 'none'}"
            )
        else:
            lines.append(f"{name}, not a list")
        if len(lines) >= MAX_KEYS_PER_DICT:
            break
    return lines or ["none"]


def _labelled_values(data: Any) -> dict[str, _Value | None]:
    points = _all_series(data, ELECTRICITY_LIST, ELECTRICITY_POINTS)
    return {
        p["statisticalTime"]: _value(p.get("value"))
        for p in points if isinstance(p.get("statisticalTime"), str)
    }


def count_changed_points(before: Any, after: Any) -> str:
    """Check 7: compare two replies of one hourly ``all`` electricity list.

    A new value: the label had no value (or no label), and now has one. A
    changed value: the label has a value in both, and the values differ. A
    removed value: the label had a value, and now has none (or no label).
    """
    old = _labelled_values(before)
    new = _labelled_values(after)
    if not old and not new:
        raise CheckUnknown("no labelled points")
    added = changed = removed = 0
    for label in old.keys() | new.keys():
        a, b = old.get(label), new.get(label)
        if a is None and b is not None:
            added += 1
        elif a is not None and b is None:
            removed += 1
        elif a is not None and b is not None and a.number != b.number:
            changed += 1
    return (
        f"labels before {len(old)}, now {len(new)}, new values {added}, "
        f"changed values {changed}, removed values {removed}"
    )


@dataclass(frozen=True)
class CheckInputs:
    """The responses that the checks read."""

    dates: ProbeDates
    hourly: Any
    daily: Any
    latest: Any
    today_hourly: Any
    now: datetime
    secrets: frozenset[str]


def _guard(label: str, run: Callable[[], str | list[str]], joiner: str = ": ") -> list[str]:
    """Run one check; print ``unknown`` for any failure, never the error text."""
    try:
        result = run()
    except CheckUnknown as err:
        return [f"{label}: unknown ({err})"]
    except Exception as err:  # noqa: BLE001 - one check must not stop the others
        return [f"{label}: unknown (check failed: {type(err).__name__})"]
    lines = [result] if isinstance(result, str) else list(result)
    return [f"{label}{joiner}{line}" for line in lines]


def run_checks(inputs: CheckInputs) -> list[str]:
    """Return the ``checks:`` lines for one host and appliance."""
    hourly, daily = inputs.hourly, inputs.daily
    lines: list[str] = []
    lines += _guard("hour labels (electricity all)", lambda: check_hour_labels(hourly, inputs.dates.day))
    lines += _guard("time zone", lambda: check_time_zone(inputs.today_hourly, inputs.latest, inputs.now))
    lines += _guard("hourly vs daily", lambda: check_hourly_vs_daily(hourly, daily, inputs.dates, inputs.secrets), " ")
    formula = "(allEnergyProduce = energyProduce + energyReProduce)"
    lines += _guard(f"thermal fields hourly {formula}", lambda: check_thermal_fields(hourly))
    lines += _guard(f"thermal fields daily {formula}", lambda: check_thermal_fields(daily))
    lines += _guard("category sums", lambda: check_category_sums(hourly, "hourly"), " ")
    lines += _guard("category sums", lambda: check_category_sums(daily, "daily"), " ")
    lines += _guard("daily range", lambda: check_daily_range(daily, inputs.dates))
    lines += _guard("other data key", lambda: check_other_keys(hourly, inputs.secrets))
    return lines


def extract_hourly_temperatures(hourly: Any) -> dict[int, float]:
    """Extract hourly outdoor temperatures (hour 0..23 -> °C/°F) from ``getHourInfoList`` data.

    Reads only non-energy lists whose points carry a temperature unit in
    ``TEMP_UNITS`` and finite values in a plausible ambient range (-60..80),
    so energy values or identifiers can never be returned.
    """
    if not isinstance(hourly, dict):
        return {}
    for key, value in hourly.items():
        if key in KNOWN_DATA_KEYS or not isinstance(value, list):
            continue
        candidates: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            nested = [v for v in item.values() if isinstance(v, list)]
            inner = [p for lst in nested for p in lst if isinstance(p, dict)]
            candidates.extend(inner if inner else [item])
        if not any(
            isinstance(p.get("unit"), str) and p.get("unit") in TEMP_UNITS
            for p in candidates
        ):
            continue
        by_hour: dict[int, float] = {}
        for point in candidates:
            stamp = _hour_label(point.get("statisticalTime"))
            parsed = _value(point.get("value"))
            if stamp is None or parsed is None:
                continue
            temp = float(parsed.number)
            if not math.isfinite(temp) or not -60.0 <= temp <= 80.0:
                continue
            by_hour[stamp.hour] = round(temp, 1)
        if by_hour:
            return by_hour
    return {}


def summarize_temp_profile(days: list[tuple[date, Any]]) -> list[str]:
    """Format multi-day hourly outdoor temperatures and their mean diurnal curve (#281)."""
    lines: list[str] = []
    buckets: dict[int, list[float]] = {h: [] for h in range(24)}
    for day, hourly in days:
        by_hour = extract_hourly_temperatures(hourly)
        if not by_hour:
            lines.append(f"{day.isoformat()}: no temperature series")
            continue
        for hour, temp in by_hour.items():
            buckets[hour].append(temp)
        min_h = min(by_hour, key=lambda h: (by_hour[h], h))
        max_h = max(by_hour, key=lambda h: (by_hour[h], -h))
        series = " ".join(f"{h:02d}={by_hour[h]:.1f}" for h in sorted(by_hour))
        lines.append(
            f"{day.isoformat()} ({len(by_hour)} pts, "
            f"min {by_hour[min_h]:.1f}@{min_h:02d}:00, "
            f"max {by_hour[max_h]:.1f}@{max_h:02d}:00): {series}"
        )
    means = {
        h: round(sum(vals) / len(vals), 1)
        for h, vals in buckets.items()
        if vals
    }
    if means:
        trough_h = min(means, key=lambda h: (means[h], h))
        peak_h = max(means, key=lambda h: (means[h], -h))
        mean_series = " ".join(f"{h:02d}={means[h]:.1f}" for h in sorted(means))
        lines.append(
            f"mean by hour (trough {means[trough_h]:.1f}@{trough_h:02d}:00, "
            f"peak {means[peak_h]:.1f}@{peak_h:02d}:00): {mean_series}"
        )
    return lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _iso_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}") from err


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    There is no option for credentials and no option for a serial. The script
    reads the credentials from the environment, and it probes only the
    appliances on your own account.
    """
    parser = argparse.ArgumentParser(
        prog="energy_probe.py",
        description=(
            "Check if the vendor energy-statistics service has history for the "
            "heat pumps on your account. The script is read-only. It prints a "
            "redacted summary that is safe to paste into a public issue (#265). "
            "This is a development tool. It is not part of the integration."
        ),
        epilog=(
            "Set the credentials in the environment: ILETCOMFORT_ACCOUNT and "
            "ILETCOMFORT_PASSWORD. The cloud allows only one active session for "
            "each account. A login stops the session of the iLetComfort app and "
            "of Home Assistant. The exit code is 0 when the login and the "
            "appliance list work, also when an energy endpoint fails."
        ),
    )
    parser.add_argument(
        "--region", default=REGION_EU, choices=sorted(ENERGY_HOSTS),
        help=(
            "region of your account (default: %(default)s). The script asks "
            "us.ibuildinghvac.com for us, and both eu.ibuildinghvac.com and "
            "hbtapp-prod.mideaibp.com for eu"
        ),
    )
    parser.add_argument(
        "--host", default=None,
        help=(
            "ask only this energy service host, not the hosts of the region; "
            "must use https"
        ),
    )
    parser.add_argument(
        "--day", type=_iso_date, default=None,
        help="day for the hourly list, YYYY-MM-DD (default: yesterday)",
    )
    parser.add_argument(
        "--start", type=_iso_date, default=None,
        help=(
            "first day for the daily list, YYYY-MM-DD "
            f"(default: {DEFAULT_HISTORY_DAYS} days before today)"
        ),
    )
    parser.add_argument(
        "--end", type=_iso_date, default=None,
        help="last day for the daily list, YYYY-MM-DD (default: yesterday)",
    )
    parser.add_argument(
        "--token-file", default=None, type=Path,
        help=(
            "cache file for the access token, so that a second run does not "
            "log in again (default: ~/.iletcomfort_energy_token_<region>.json)"
        ),
    )
    parser.add_argument(
        "--save-raw", type=Path, default=None, metavar="PATH",
        help=(
            "also write the full raw responses to PATH for your own check. "
            "Do NOT post this file: it contains your serial number and energy values"
        ),
    )
    parser.add_argument(
        "--checks", action="store_true",
        help=(
            "also print a 'checks:' block for each host and appliance. The checks "
            "read the values, but print only yes/no results, counts, time-of-day "
            "labels, whole-hour and whole-minute differences, the UTC offset of "
            "this machine, whole percents and known units. This sends one more "
            "hourly query (for today) for each host and appliance"
        ),
    )
    parser.add_argument(
        "--recheck-minutes", type=int, default=0, metavar="N",
        help=(
            "with --checks: wait N minutes (0 to "
            f"{MAX_RECHECK_MINUTES}), ask again for the hourly lists of the requested "
            "day and of today, and count the new, changed and removed hourly values "
            "(default: 0, no recheck)"
        ),
    )
    parser.add_argument(
        "--temp-days", type=int, default=0, metavar="N",
        help=(
            f"fetch N consecutive days (0 to {MAX_TEMP_DAYS}) of getHourInfoList "
            "starting at --day and print the hourly outdoor temperature series and "
            "mean diurnal curve so it can be matched against public weather data "
            "to settle DST (#281). Prints outdoor temperatures only, never energy values"
        ),
    )
    parser.add_argument(
        "--timeout", type=float, default=30.0,
        help="timeout for each request in seconds (default: %(default)s)",
    )
    return parser


def _parse_args(argv: list[str] | None, today: date) -> tuple[argparse.Namespace, ProbeDates]:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.host is not None:
        host = urlsplit(args.host)
        if host.scheme != "https" or not host.hostname or host.query or host.fragment:
            parser.error("--host must be an https:// URL without a query")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a finite number more than 0")
    if not 0 <= args.recheck_minutes <= MAX_RECHECK_MINUTES:
        parser.error(f"--recheck-minutes must be from 0 to {MAX_RECHECK_MINUTES}")
    if args.recheck_minutes and not args.checks:
        parser.error("--recheck-minutes needs --checks")
    if not 0 <= args.temp_days <= MAX_TEMP_DAYS:
        parser.error(f"--temp-days must be from 0 to {MAX_TEMP_DAYS}")
    defaults = default_dates(today)
    dates = ProbeDates(
        day=args.day or defaults.day,
        start=args.start or defaults.start,
        end=args.end or defaults.end,
    )
    if dates.start > dates.end:
        parser.error("--start must not be after --end")
    if args.token_file is None:
        args.token_file = default_token_file(args.region)
    return args, dates


def _credentials(env: dict[str, str]) -> tuple[str, str] | None:
    account = env.get("ILETCOMFORT_ACCOUNT")
    password = env.get("ILETCOMFORT_PASSWORD")
    if not account or not password:
        return None
    return account, password


def _private_file(path: Path) -> None:
    """Create ``path`` with mode 0600, or set that mode on an existing file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)


def _login(client: Any, token_file: Path, credentials: tuple[str, str]) -> None:
    """Log in and cache only the token (not the UID or profile fields)."""
    client.login(*credentials)
    try:
        _private_file(token_file)
        client.save_token(token_file)
        os.chmod(token_file, 0o600)
    except (OSError, ValueError) as err:  # ValueError: a cache file that is not UTF-8
        print(f"Logged in; could not cache the token in {token_file.name} ({type(err).__name__})")
        return
    # Print only the file name: the folder can contain the user name.
    print(f"Logged in; cached the access token in {token_file.name}")


_HTTP_AUTH_STATUSES = frozenset({401, 403})


def _http_status(err: requests.HTTPError) -> int | None:
    response = getattr(err, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _list_appliances(client: Any, args: argparse.Namespace, env: dict[str, str]) -> list[dict[str, Any]] | int:
    """Log in if necessary and list the appliances. Return an exit code on failure."""
    credentials = _credentials(env)
    try:
        from_cache = client.load_token(args.token_file)
    except Exception as err:  # noqa: BLE001 - a broken cache file must not print a traceback with its path
        print(
            f"Note: could not read the cached token in {args.token_file.name} "
            f"({type(err).__name__}); logging in again"
        )
        from_cache = False
    try:
        if from_cache:
            print(f"Using the cached access token from {args.token_file.name}")
        elif credentials is None:
            print(f"No cached token. {MISSING_CREDENTIALS}", file=sys.stderr)
            return 2
        else:
            _login(client, args.token_file, credentials)
        try:
            appliances = client.list_appliances()
        except (AuthError, ApiError, requests.HTTPError) as err:
            # A cached token can be stale, or come from the other region
            # (that gives an ApiError, not an AuthError), or get HTTP 401/403.
            # Log in again once.
            if isinstance(err, requests.HTTPError) and _http_status(err) not in _HTTP_AUTH_STATUSES:
                raise
            if not from_cache:
                raise
            if credentials is None:
                print(
                    f"The cached token was rejected. {MISSING_CREDENTIALS}",
                    file=sys.stderr,
                )
                return 1
            print("The cached token was rejected; logging in again")
            _login(client, args.token_file, credentials)
            appliances = client.list_appliances()
    except (AuthError, ApiError) as err:
        secrets = [*(credentials or ()), client.access_token or ""]
        message = redact_text(str(err), secrets, keep_numbers=True)
        print(f"Login failed: {message}", file=sys.stderr)
        return 1
    except requests.HTTPError as err:
        print(f"Login failed: HTTP {_http_status(err)}", file=sys.stderr)
        return 1
    except requests.RequestException as err:
        print(f"Login failed: network error ({type(err).__name__})", file=sys.stderr)
        return 1
    except Exception as err:  # noqa: BLE001 - a malformed reply must not print a traceback
        # The exception text can contain reply data; print only the class.
        print(f"Login failed: unexpected reply ({type(err).__name__})", file=sys.stderr)
        return 1
    if not isinstance(appliances, list):
        print("Login failed: the appliance list has an unknown format", file=sys.stderr)
        return 1
    return [a for a in appliances if isinstance(a, dict)]


def _write_raw(path: Path, entries: list[dict[str, Any]], secrets: set[str], today: date) -> None:
    document = redact_deep(
        {
            "warning": RAW_FILE_WARNING,
            "generated": today.isoformat(),
            "responses": entries,
        },
        secrets,
    )
    _private_file(path)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.chmod(path, 0o600)


@dataclass
class _ProbeRun:
    """Shared state for every call of one run."""

    http: requests.Session
    token: str
    secrets: frozenset[str]
    raw_entries: list[dict[str, Any]]
    sent_signs: set[str]
    timeout: float

    def fetch(
        self, host: str, hostname: str, index: int, sn8: str, request: EndpointRequest,
        label: str | None = None,
    ) -> EndpointResult:
        """POST one call and record it for the raw file (never the headers)."""
        result = post_endpoint(self.http, host, request, self.token, timeout=self.timeout)
        # The server can echo the signature; remove it from the raw file too.
        self.sent_signs.add(result.sent_sign)
        self.raw_entries.append({
            "host": hostname,
            "appliance": index,
            "sn8": sn8,
            "endpoint": label or request.name,
            "path": request.path,
            "request": request.body,
            "http_status": result.http_status,
            "bytes": result.byte_count,
            "error": result.error,
            "json": result.payload if result.is_json else None,
            "text": None if result.is_json else result.raw_text,
        })
        return result


@dataclass(frozen=True)
class _RecheckTarget:
    """One hourly query to ask again after the --recheck-minutes wait."""

    host: str
    hostname: str
    host_index: int
    index: int
    sn8: str
    #: (label, request, the first reply) for the requested day and for today.
    lists: tuple[tuple[str, EndpointRequest, Any], ...]


def _hour_request(sn: str, day: date) -> EndpointRequest:
    request = next(r for r in build_requests(sn, ProbeDates(day, day, day)) if r.name == "getHourInfoList")
    return request


def _probe_appliance(
    run: _ProbeRun,
    host: str,
    hostname: str,
    host_index: int,
    index: int,
    appliance: dict[str, Any],
    dates: ProbeDates,
    *,
    clock: Callable[[], datetime] | None,
    temp_days: int = 0,
) -> _RecheckTarget | None:
    """Ask every endpoint on one host for one appliance and print the summary lines.

    With ``clock`` set (``--checks``), also ask for the hourly list of today and
    print the ``checks:`` block. Return what a recheck must ask again.
    """
    sn8 = safe_sn8(appliance)
    sn = appliance.get("sn")
    print(f"appliance #{index} (sn8 {sn8})")
    print(f"  {describe_serial(sn)}")
    if not isinstance(sn, str) or not sn:
        print("  skipped: the appliance has no serial")
        return None
    results: dict[str, EndpointResult] = {}
    for request in build_requests(sn, dates):
        result = run.fetch(host, hostname, index, sn8, request)
        results[request.name] = result
        # Also remove an echoed signature from the summary (defence in depth).
        endpoint_secrets = run.secrets | {result.sent_sign} if result.sent_sign else run.secrets
        try:
            lines = summarize_result(request.name, result, endpoint_secrets)
        except Exception as err:  # noqa: BLE001 - keep going with the next endpoint
            lines = [f"{request.name}: summary failed ({type(err).__name__})"]
        print("\n".join("  " + line for line in lines), flush=True)
    if temp_days > 0:
        day_entries: list[tuple[date, Any]] = [
            (dates.day, response_data(results.get("getHourInfoList")))
        ]
        for offset in range(1, temp_days):
            target_day = dates.day + timedelta(days=offset)
            extra = run.fetch(
                host,
                hostname,
                index,
                sn8,
                _hour_request(sn, target_day),
                f"getHourInfoList ({target_day.isoformat()})",
            )
            day_entries.append((target_day, response_data(extra)))
        print(
            f"  temperature profile ({temp_days} days from {dates.day.isoformat()}):"
        )
        print(
            "\n".join("    " + line for line in summarize_temp_profile(day_entries)),
            flush=True,
        )
    if clock is None:
        return None

    # The extra call has no summary lines: its request has today's date.
    today_request = _hour_request(sn, clock().date())
    today_result = run.fetch(host, hostname, index, sn8, today_request, "getHourInfoList (today)")
    # Read the clock after the fetch, so that the time differences are current.
    now = clock()
    hourly = response_data(results.get("getHourInfoList"))
    inputs = CheckInputs(
        dates=dates,
        hourly=hourly,
        daily=response_data(results.get("getAllInfoList")),
        latest=response_data(results.get("getEnergyLatest")),
        today_hourly=response_data(today_result),
        now=now,
        secrets=run.secrets | {r.sent_sign for r in (*results.values(), today_result) if r.sent_sign},
    )
    print("  checks:")
    print("\n".join("    " + line for line in run_checks(inputs)), flush=True)
    return _RecheckTarget(host, hostname, host_index, index, sn8, (
        ("requested day", _hour_request(sn, dates.day), hourly),
        ("today", today_request, inputs.today_hourly),
    ))


def _recheck(run: _ProbeRun, targets: list[_RecheckTarget], minutes: int, sleep: Callable[[float], None]) -> None:
    """Check 7: wait once, ask each hourly list again and count the changes."""
    # Not in the summary: this line goes to stderr.
    print(
        f"Waiting {minutes} minutes before the recheck of the hourly lists. "
        "Do not stop the script.",
        file=sys.stderr,
        flush=True,
    )
    sleep(minutes * 60)
    for target in targets:
        for name, request, before in target.lists:
            result = run.fetch(
                target.host, target.hostname, target.index, target.sn8, request,
                f"getHourInfoList (recheck {name})",
            )
            label = (
                f"recheck after {minutes} min, host #{target.host_index} "
                f"appliance #{target.index}, {name}"
            )
            after = response_data(result)
            lines = _guard(label, lambda: count_changed_points(before, after))
            print("\n".join(lines), flush=True)


def energy_hosts(args: argparse.Namespace) -> list[str]:
    """Return the hosts to probe, in order: the ``--host`` value, or the region hosts."""
    if args.host is not None:
        return [args.host.rstrip("/")]
    return [h.rstrip("/") for h in ENERGY_HOSTS[args.region]]


EXIT_INTERRUPTED = 130


def main(
    argv: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    today: date | None = None,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> int:
    """Entry point. Returns a process exit code.

    ``now`` returns the local time with its UTC offset, and ``sleep`` waits for
    ``--recheck-minutes``. Tests inject both.

    A traceback shows folder paths (and can show data), so this never lets
    one out: Ctrl-C gives exit code 130, and any other error exit code 1 with
    only the error class.
    """
    try:
        return _main(argv, env=env, today=today, now=now, sleep=sleep)
    except KeyboardInterrupt:
        print("\nStopped by the user. The summary is not complete.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as err:  # noqa: BLE001 - last resort: no traceback
        print(f"The probe stopped: unexpected error ({type(err).__name__})", file=sys.stderr)
        return 1


def _main(
    argv: list[str] | None,
    *,
    env: dict[str, str] | None,
    today: date | None,
    now: Callable[[], datetime] | None,
    sleep: Callable[[float], None] | None,
) -> int:
    today = today or date.today()
    clock = now or (lambda: datetime.now().astimezone())
    wait = sleep or time.sleep
    args, dates = _parse_args(argv, today)
    environment = dict(os.environ if env is None else env)
    hosts = energy_hosts(args)

    print(LOGIN_WAR_WARNING)

    client = DollinCloudClient(api_base=REGION_URLS[args.region], timeout=args.timeout)
    listed = _list_appliances(client, args, environment)
    if isinstance(listed, int):
        return listed
    appliances = listed
    token = client.access_token or ""

    log_secrets = {token, *(_credentials(environment) or ())}
    secrets = frozenset({s for s in log_secrets if s} | _appliance_secrets(appliances))

    raw_entries: list[dict[str, Any]] = []
    sent_signs: set[str] = set()
    print(SUMMARY_BEGIN)
    print(
        f"region={args.region} hosts={len(hosts)} "
        f"day={dates.day.isoformat()} range={dates.start.isoformat()}..{dates.end.isoformat()}"
    )
    if not appliances:
        print("No appliances on this account.")

    with requests.Session() as http:
        run = _ProbeRun(http, token, secrets, raw_entries, sent_signs, args.timeout)
        targets: list[_RecheckTarget] = []
        for host_index, host in enumerate(hosts if appliances else [], start=1):
            hostname = urlsplit(host).hostname
            print(f"host #{host_index} {hostname}")
            for index, appliance in enumerate(appliances, start=1):
                target = _probe_appliance(
                    run, host, str(hostname), host_index, index, appliance, dates,
                    clock=clock if args.checks else None,
                    temp_days=args.temp_days,
                )
                if target is not None:
                    targets.append(target)
        if args.recheck_minutes and targets:
            _recheck(run, targets, args.recheck_minutes, wait)
    print(SUMMARY_END)

    if args.save_raw is not None:
        try:
            _write_raw(
                args.save_raw, raw_entries, {s for s in log_secrets | sent_signs if s}, today,
            )
        except OSError as err:
            print(
                f"Could not write the raw file {args.save_raw.name} ({type(err).__name__})",
                file=sys.stderr,
            )
        else:
            print(f"Wrote the raw responses to {args.save_raw.name}. {RAW_FILE_WARNING}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

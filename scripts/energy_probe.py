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
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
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
    except OSError as err:
        print(f"Logged in; could not cache the token ({type(err).__name__})")
        return
    print(f"Logged in; cached the access token in {token_file}")


_HTTP_AUTH_STATUSES = frozenset({401, 403})


def _http_status(err: requests.HTTPError) -> int | None:
    response = getattr(err, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _list_appliances(client: Any, args: argparse.Namespace, env: dict[str, str]) -> list[dict[str, Any]] | int:
    """Log in if necessary and list the appliances. Return an exit code on failure."""
    credentials = _credentials(env)
    from_cache = client.load_token(args.token_file)
    try:
        if from_cache:
            print(f"Using the cached access token from {args.token_file}")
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


def _probe_appliance(
    http: requests.Session,
    host: str,
    hostname: str,
    index: int,
    appliance: dict[str, Any],
    dates: ProbeDates,
    token: str,
    secrets: frozenset[str],
    raw_entries: list[dict[str, Any]],
    sent_signs: set[str],
    *,
    timeout: float,
) -> None:
    """Ask every endpoint on one host for one appliance and print the summary lines."""
    sn8 = safe_sn8(appliance)
    sn = appliance.get("sn")
    print(f"appliance #{index} (sn8 {sn8})")
    print(f"  {describe_serial(sn)}")
    if not isinstance(sn, str) or not sn:
        print("  skipped: the appliance has no serial")
        return
    for request in build_requests(sn, dates):
        result = post_endpoint(http, host, request, token, timeout=timeout)
        # The server can echo the signature; remove it from the raw file too.
        sent_signs.add(result.sent_sign)
        # Also remove an echoed signature from the summary (defence in depth).
        endpoint_secrets = secrets | {result.sent_sign} if result.sent_sign else secrets
        try:
            lines = summarize_result(request.name, result, endpoint_secrets)
        except Exception as err:  # noqa: BLE001 - keep going with the next endpoint
            lines = [f"{request.name}: summary failed ({type(err).__name__})"]
        print("\n".join("  " + line for line in lines), flush=True)
        # Never put the request headers (token, signature) in this entry.
        raw_entries.append({
            "host": hostname,
            "appliance": index,
            "sn8": sn8,
            "endpoint": request.name,
            "path": request.path,
            "request": request.body,
            "http_status": result.http_status,
            "bytes": result.byte_count,
            "error": result.error,
            "json": result.payload if result.is_json else None,
            "text": None if result.is_json else result.raw_text,
        })


def energy_hosts(args: argparse.Namespace) -> list[str]:
    """Return the hosts to probe, in order: the ``--host`` value, or the region hosts."""
    if args.host is not None:
        return [args.host.rstrip("/")]
    return [h.rstrip("/") for h in ENERGY_HOSTS[args.region]]


def main(
    argv: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    today: date | None = None,
) -> int:
    """Entry point. Returns a process exit code."""
    today = today or date.today()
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
        for host_index, host in enumerate(hosts if appliances else [], start=1):
            hostname = urlsplit(host).hostname
            print(f"host #{host_index} {hostname}")
            for index, appliance in enumerate(appliances, start=1):
                _probe_appliance(
                    http, host, str(hostname), index, appliance, dates, token,
                    secrets, raw_entries, sent_signs, timeout=args.timeout,
                )
    print(SUMMARY_END)

    if args.save_raw is not None:
        try:
            _write_raw(
                args.save_raw, raw_entries, {s for s in log_secrets | sent_signs if s}, today,
            )
        except OSError as err:
            print(f"Could not write the raw file ({type(err).__name__})", file=sys.stderr)
        else:
            print(f"Wrote the raw responses to {args.save_raw}. {RAW_FILE_WARNING}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

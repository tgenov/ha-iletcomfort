"""Remote HA-native read-only diagnostic probes (#377).

Provides the ``iletcomfort.capture_probe`` Home Assistant action so users with
remote HA access can run read-only protocol probes and paired running/idle
captures without setting up CLI scripts or triggering a ``14005`` login war.

All captures are serial-redacted before storage, kept only in memory on the
coordinator (cleared on reload/restart), and surfaced under ``probe_captures``
in **Download diagnostics**.
"""

from __future__ import annotations

import calendar
import json
import logging
import math
import re
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from statistics import median
from typing import TYPE_CHECKING, Any, cast

import aiohttp
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_REGION, DEFAULT_REGION, DOMAIN
from .dollin_protocol import ApiError
from .energy_cloud import (
    DEFAULT_TIMEOUT,
    MAX_RESPONSE_BYTES,
    EnergyCloudError,
    EnergyPeriod,
    EnergyQuery,
)
from .energy_history import Category, Metric, RequestWindow, parse_hourly
from .energy_policy import CANDIDATE_RULE_FIXED_UTC1
from .protocols import build_page_query, get_adapter, page_reply_matches
from .protocols.codecs import extract_c3_body, parse_hex_response
from .protocols.redact import (
    redact_probe_body as redact_probe_body,
)
from .protocols.redact import (
    redact_probe_frame as redact_probe_frame,
)

if TYPE_CHECKING:
    from .coordinator import ILetComfortCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_CAPTURE_PROBE = "capture_probe"

PROBE_MODE_SNAPSHOT = "snapshot"
PROBE_MODE_PAGES = "pages"
PROBE_MODE_SUBTYPES = "subtypes"
PROBE_MODE_ENERGY_TEMP_PROFILE = "energy_temp_profile"
PROBE_MODE_ENERGY_SCHEMA = "energy_schema"
PROBE_MODES = (
    PROBE_MODE_SNAPSHOT,
    PROBE_MODE_PAGES,
    PROBE_MODE_SUBTYPES,
    PROBE_MODE_ENERGY_TEMP_PROFILE,
    PROBE_MODE_ENERGY_SCHEMA,
)
PROBE_SLOTS = ("a", "b")

# Standard read-only page and subtype probe sets.
PROBE_PAGES = (0x2010, 0x2F10, 0x2F12, 0x2F17)
PROBE_SUBTYPES = (0x01, 0x02, 0x05, 0x07, 0x0A, 0x10)
# Legacy 171H120F power-display endpoint (oldProject/pages/power-display.js, #529).
THERMAL_ANALYSIS_URL = "https://hbtapp-prod.midea.com/thermal/analysis/result"
_THERMAL_READ_CHUNK_BYTES = 64 * 1024


_build_page_query = build_page_query
_page_reply_matches = page_reply_matches

MAX_TEMP_PROFILE_DAYS = 14
_KNOWN_ENERGY_DATA_KEYS = frozenset(
    {"electricityInfoDTOS", "energyInfoListDTOS", "copInfoListDTOS"}
)
_TEMP_UNITS = frozenset({"°C", "℃", "°F", "℉"})
_CELSIUS_UNITS = frozenset({"°C", "℃"})
_HOUR_FORMAT = "%Y-%m-%d %H:%M:%S"
_SCHEMA_ENUM_KEYS = frozenset(
    {"type", "unit", "yunit", "energyType", "dataType", "version"}
)
_SCHEMA_DATE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?|\d{4}-\d{2}|\d{2}:\d{2}(?::\d{2})?)$"
)
_SCHEMA_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")
_SCHEMA_LONG_DIGITS_RE = re.compile(r"\d{6,}")
_SCHEMA_WHITESPACE_RE = re.compile(r"\s")
_SCHEMA_TOKEN_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")
_SCHEMA_MAX_KEY_LEN = 48
_SCHEMA_MAX_DEPTH = 6
_SCHEMA_MAX_KEYS = 32
_SCHEMA_MAX_ITEMS = 64
_SCHEMA_MAX_ENUMS = 16
_SCHEMA_MAX_FORMATS = 8


def _looks_sensitive_token(text: str) -> bool:
    if "@" in text or _SCHEMA_LONG_DIGITS_RE.search(text):
        return True
    return bool(
        _SCHEMA_TOKEN_KEY_RE.match(text)
        and sum(ch.isdigit() for ch in text) >= 4
    )


def _safe_schema_key(key: Any) -> str:
    text = str(key)
    if (
        len(text) > _SCHEMA_MAX_KEY_LEN
        or _SCHEMA_WHITESPACE_RE.search(text)
        or _looks_sensitive_token(text)
    ):
        return "<redacted>"
    return text


class _ShapeNode:
    """Mutable accumulator for privacy-safe JSON structure summarization."""

    __slots__ = (
        "kinds",
        "children",
        "dropped_keys",
        "item",
        "min_len",
        "max_len",
        "truncated",
        "depth_limited",
        "enums",
        "formats",
        "numbers",
        "nonzero",
    )

    def __init__(self) -> None:
        self.kinds: set[str] = set()
        self.children: dict[str, _ShapeNode] = {}
        self.dropped_keys: int = 0
        self.item: _ShapeNode | None = None
        self.min_len: int | None = None
        self.max_len: int | None = None
        self.truncated: bool = False
        self.depth_limited: bool = False
        self.enums: set[str] = set()
        self.formats: set[str] = set()
        self.numbers: int = 0
        self.nonzero: int = 0

    def record_number(self, num: float) -> None:
        self.kinds.add("number")
        self.numbers += 1
        if not math.isfinite(num) or num != 0.0:
            self.nonzero += 1

    def to_dict(self) -> Any:
        if (
            self.kinds == {"null"}
            and not self.children
            and self.item is None
            and not self.depth_limited
        ):
            return "null"
        if (
            self.kinds == {"bool"}
            and not self.children
            and self.item is None
            and not self.depth_limited
        ):
            return "bool"
        if (
            self.kinds == {"str"}
            and not self.enums
            and not self.formats
            and not self.children
            and self.item is None
            and not self.depth_limited
        ):
            return "str"

        out: dict[str, Any] = {}
        ordered_kinds = sorted(self.kinds)
        out["type"] = ordered_kinds[0] if len(ordered_kinds) == 1 else ordered_kinds
        if self.numbers:
            out["count"] = self.numbers
            out["all_zero"] = self.nonzero == 0
        if self.enums:
            out["values"] = sorted(self.enums)
        if self.formats:
            out["formats"] = sorted(self.formats)
        if self.min_len is not None and self.max_len is not None:
            if self.min_len == self.max_len:
                out["len"] = self.min_len
            else:
                out["min_len"] = self.min_len
                out["max_len"] = self.max_len
        if self.truncated:
            out["truncated"] = True
        if self.children:
            out["keys"] = {k: v.to_dict() for k, v in self.children.items()}
        if self.dropped_keys:
            out["dropped_keys"] = self.dropped_keys
        if self.item is not None and (self.item.kinds or self.item.depth_limited):
            out["item"] = self.item.to_dict()
        if self.depth_limited:
            out["depth_limited"] = True
        return out


def _walk_shape(
    value: Any,
    node: _ShapeNode,
    parent_key: str | None,
    depth: int,
    *,
    max_depth: int,
    max_keys: int,
    max_items: int,
) -> None:
    if value is None:
        node.kinds.add("null")
        return
    if isinstance(value, bool):
        node.kinds.add("bool")
        return
    if isinstance(value, (int, float)):
        node.record_number(float(value))
        return
    if isinstance(value, str):
        stripped = value.strip()
        if _SCHEMA_NUM_RE.match(stripped):
            try:
                node.record_number(float(stripped))
                return
            except ValueError:
                pass
        node.kinds.add("str")
        if _SCHEMA_DATE_RE.match(stripped):
            if len(node.formats) < _SCHEMA_MAX_FORMATS:
                node.formats.add(re.sub(r"\d", "9", stripped))
            return
        if (
            parent_key in _SCHEMA_ENUM_KEYS
            and 0 < len(stripped) <= 24
            and not _looks_sensitive_token(stripped)
            and len(node.enums) < _SCHEMA_MAX_ENUMS
        ):
            node.enums.add(stripped)
        return
    if depth >= max_depth:
        node.depth_limited = True
        return
    if isinstance(value, dict):
        node.kinds.add("dict")
        for raw_key, child_val in value.items():
            safe_key = _safe_schema_key(raw_key)
            if safe_key not in node.children:
                if len(node.children) >= max_keys:
                    node.dropped_keys += 1
                    continue
                node.children[safe_key] = _ShapeNode()
            _walk_shape(
                child_val,
                node.children[safe_key],
                safe_key,
                depth + 1,
                max_depth=max_depth,
                max_keys=max_keys,
                max_items=max_items,
            )
        return
    if isinstance(value, list):
        node.kinds.add("list")
        length = len(value)
        node.min_len = length if node.min_len is None else min(node.min_len, length)
        node.max_len = length if node.max_len is None else max(node.max_len, length)
        if length > max_items:
            node.truncated = True
        if node.item is None:
            node.item = _ShapeNode()
        for item in value[:max_items]:
            _walk_shape(
                item,
                node.item,
                None,
                depth + 1,
                max_depth=max_depth,
                max_keys=max_keys,
                max_items=max_items,
            )
        return
    node.kinds.add(type(value).__name__)


def summarize_energy_shape(
    value: Any,
    *,
    max_depth: int = _SCHEMA_MAX_DEPTH,
    max_keys: int = _SCHEMA_MAX_KEYS,
    max_items: int = _SCHEMA_MAX_ITEMS,
) -> Any:
    """Summarize an energy-cloud JSON payload without leaking values or serials.

    Preserves dictionary keys (redacting serial-like keys), list lengths, leaf
    types, allowlisted enum strings (``type``/``unit``/``yunit``), masked date
    formats (``9999-99-99``), and whether numeric leaves are all zero.
    """
    root = _ShapeNode()
    _walk_shape(
        value,
        root,
        None,
        0,
        max_depth=max_depth,
        max_keys=max_keys,
        max_items=max_items,
    )
    return root.to_dict()

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("mode"): vol.In(PROBE_MODES),
        vol.Optional("slot", default="a"): vol.In(PROBE_SLOTS),
        vol.Optional("label"): vol.All(cv.string, vol.Length(max=80)),
        vol.Optional("day"): cv.date,
        vol.Optional("days", default=7): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MAX_TEMP_PROFILE_DAYS)
        ),
    }
)


def extract_hourly_temperatures(hourly: Any) -> dict[int, float]:
    """Extract hourly outdoor temperatures (hour 0..23 -> °C/°F) from getHourInfoList.

    Reads only non-energy lists whose points carry a temperature unit and
    finite values in -60..80, so energy values or identifiers never appear.
    """
    if not isinstance(hourly, dict):
        return {}
    for key, value in hourly.items():
        if key in _KNOWN_ENERGY_DATA_KEYS or not isinstance(value, list):
            continue
        candidates: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            nested = [v for v in item.values() if isinstance(v, list)]
            inner = [p for lst in nested for p in lst if isinstance(p, dict)]
            candidates.extend(inner if inner else [item])
        if not any(
            isinstance(p.get("unit"), str) and p.get("unit") in _TEMP_UNITS
            for p in candidates
        ):
            continue
        by_hour: dict[int, float] = {}
        for point in candidates:
            stamp_raw = point.get("statisticalTime")
            val_raw = point.get("value")
            if not isinstance(stamp_raw, str) or val_raw is None or isinstance(val_raw, bool):
                continue
            try:
                stamp = datetime.strptime(stamp_raw.strip(), _HOUR_FORMAT)
                temp = float(val_raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(temp) or not -60.0 <= temp <= 80.0:
                continue
            by_hour[stamp.hour] = round(temp, 1)
        if by_hour:
            return by_hour
    return {}


def summarize_temp_profile(days: list[tuple[date, Any]]) -> dict[str, Any]:
    """Summarize multi-day hourly outdoor temperatures and mean diurnal curve."""
    day_rows: list[dict[str, Any]] = []
    buckets: dict[int, list[float]] = {h: [] for h in range(24)}
    for day, hourly in days:
        by_hour = extract_hourly_temperatures(hourly)
        if not by_hour:
            day_rows.append({"date": day.isoformat(), "points": 0, "hourly": {}})
            continue
        for hour, temp in by_hour.items():
            buckets[hour].append(temp)
        min_h = min(by_hour, key=lambda h: (by_hour[h], h))
        max_h = max(by_hour, key=lambda h: (by_hour[h], -h))
        day_rows.append(
            {
                "date": day.isoformat(),
                "points": len(by_hour),
                "min": {"temp": by_hour[min_h], "hour": f"{min_h:02d}:00"},
                "max": {"temp": by_hour[max_h], "hour": f"{max_h:02d}:00"},
                "hourly": {f"{h:02d}": by_hour[h] for h in sorted(by_hour)},
            }
        )
    means = {
        h: round(sum(vals) / len(vals), 1)
        for h, vals in buckets.items()
        if vals
    }
    mean_summary: dict[str, Any] = {
        "by_hour": {f"{h:02d}": means[h] for h in sorted(means)},
        "trough_hour": None,
        "peak_hour": None,
    }
    if means:
        trough_h = min(means, key=lambda h: (means[h], h))
        peak_h = max(means, key=lambda h: (means[h], -h))
        mean_summary["trough_hour"] = f"{trough_h:02d}:00"
        mean_summary["peak_hour"] = f"{peak_h:02d}:00"
    return {"days": day_rows, "mean": mean_summary}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _capture_snapshot_payload(
    coordinator: ILetComfortCoordinator,
    *,
    slot: str,
    label: str | None,
    captured_at: datetime,
) -> dict[str, Any]:
    state = coordinator.data
    if state is None:
        raise HomeAssistantError(
            "The heat pump has not reported any state yet; wait for the first poll or push.",
            translation_domain=DOMAIN,
            translation_key="probe_no_state",
        )
    return {
        "mode": PROBE_MODE_SNAPSHOT,
        "slot": slot,
        "label": label,
        "captured_at": captured_at.isoformat(),
        "operation_mode": coordinator.session.policy.operation_mode,
        "sn8": coordinator.sn8,
        "variant": state.variant,
        "status_source": state.status_source,
        "status_received_at": _iso(state.last_status_update),
        "energy_received_at": _iso(state.last_energy_update),
        "raw_frames": {
            f"0x{subtype:02x}": redact_probe_body(body)
            for subtype, body in sorted(state.raw_frames.items())
        },
        "summary": {
            "mode_name": state.status.mode_name if state.status is not None else None,
            "compressor_frequency": state.compressor_frequency,
            "compressor_running": state.compressor_running,
            "heating_active": state.heating_active,
            "dhw_active": state.dhw_active,
            "ibh_running": state.ibh_running,
            "outdoor_temp": state.outdoor_temp,
            "water_inlet_temp": state.water_inlet_temp,
            "water_outlet_temp": state.water_outlet_temp,
            "dhw_tank_temp": state.dhw_tank_temp,
            "total_energy_kwh": state.total_energy_kwh,
            "total_thermal_energy_kwh": state.total_thermal_energy_kwh,
            "error_code": state.error_code,
        },
    }


async def _run_c3_probe(
    coordinator: ILetComfortCoordinator,
    *,
    kind: str,
    queries: Iterable[tuple[str, str, Callable[[bytes], str]]],
) -> dict[str, Any]:
    """Run a serialized batch of read-only C3 queries under ``coordinator.device_lock`` (#516)."""
    results: dict[str, Any] = {}
    async with coordinator.device_lock:
        for key, cmd, classify_outcome in queries:
            try:
                raw_hex = await coordinator.session.async_run_authenticated_coro(
                    partial(
                        coordinator.client.async_query_hex_command,
                        coordinator.appliance_code,
                        cmd,
                    ),
                    reason=f"diagnostic {kind} probe {key}",
                )
            except ApiError as err:
                results[key] = {"outcome": "rejected", "error_code": err.code}
                continue
            except Exception as err:
                results[key] = {"outcome": "error", "error_type": type(err).__name__}
                continue
            try:
                _body_type, body = extract_c3_body(parse_hex_response(raw_hex))
            except ValueError:
                results[key] = {"outcome": "invalid_frame", "bytes": 0}
                continue
            results[key] = {
                "outcome": classify_outcome(bytes(body)),
                "body_len": len(body),
                "frame": redact_probe_frame(raw_hex),
            }
    return results


async def _run_pages_probe(
    coordinator: ILetComfortCoordinator,
    *,
    label: str | None,
    captured_at: datetime,
) -> dict[str, Any]:
    queries = [
        (
            f"0x{page:04x}",
            _build_page_query(page),
            lambda body, p=page: "answered" if _page_reply_matches(body, p) else "echo",
        )
        for page in PROBE_PAGES
    ]
    results = await _run_c3_probe(coordinator, kind="page", queries=queries)
    return {
        "mode": PROBE_MODE_PAGES,
        "label": label,
        "captured_at": captured_at.isoformat(),
        "sn8": coordinator.sn8,
        "pages": results,
    }


async def _run_subtypes_probe(
    coordinator: ILetComfortCoordinator,
    *,
    label: str | None,
    captured_at: datetime,
) -> dict[str, Any]:
    adapter = get_adapter(coordinator.sn8)

    def _classify_subtype(body: bytes, subtype: int) -> str:
        if len(body) > 1 and body[0] == subtype:
            return "answered"
        if len(body) <= 1:
            return "echo"
        return "other"

    queries = [
        (
            f"0x{subtype:02x}",
            adapter.build_query(subtype),
            lambda body, st=subtype: _classify_subtype(body, st),
        )
        for subtype in PROBE_SUBTYPES
    ]
    results = await _run_c3_probe(coordinator, kind="subtype", queries=queries)
    payload: dict[str, Any] = {
        "mode": PROBE_MODE_SUBTYPES,
        "label": label,
        "captured_at": captured_at.isoformat(),
        "sn8": coordinator.sn8,
        "subtypes": results,
    }
    table_queries = adapter.diagnostic_table_probes()
    if table_queries:
        payload["tables"] = await _run_c3_probe(
            coordinator, kind="table", queries=table_queries
        )
    return payload


async def _run_energy_temp_profile_probe(
    coordinator: ILetComfortCoordinator,
    *,
    start_day: date,
    days: int,
    label: str | None,
    captured_at: datetime,
) -> dict[str, Any]:
    meta = coordinator.appliance_meta
    sn = meta.get("sn") if isinstance(meta, dict) else None
    if not isinstance(sn, str) or not sn:
        raise HomeAssistantError(
            "Appliance serial is not available yet; wait for the integration to finish setup.",
            translation_domain=DOMAIN,
            translation_key="probe_serial_unavailable",
        )
    entry = coordinator.config_entry
    region = (
        entry.data.get(CONF_REGION, DEFAULT_REGION)
        if entry is not None
        else DEFAULT_REGION
    )
    energy_client = coordinator.get_energy_client()
    day_entries: list[tuple[date, Any]] = []
    errors: list[dict[str, Any]] = []
    for offset in range(days):
        target_day = start_day + timedelta(days=offset)
        try:
            data = await coordinator.session.async_run_authenticated_coro(
                partial(energy_client.async_get_hour_info_list, sn, target_day),
                reason="diagnostic energy temperature profile",
            )
        except EnergyCloudError as err:
            errors.append(
                {
                    "date": target_day.isoformat(),
                    "error_type": type(err).__name__,
                    "error_code": err.code,
                }
            )
            day_entries.append((target_day, None))
        except Exception as err:
            errors.append(
                {
                    "date": target_day.isoformat(),
                    "error_type": type(err).__name__,
                    "error_code": None,
                }
            )
            day_entries.append((target_day, None))
        else:
            day_entries.append((target_day, data))

    return {
        "mode": PROBE_MODE_ENERGY_TEMP_PROFILE,
        "label": label,
        "captured_at": captured_at.isoformat(),
        "sn8": coordinator.sn8,
        "region": region,
        "host": energy_client.active_host,
        "start_day": start_day.isoformat(),
        "days_requested": days,
        "profile": summarize_temp_profile(day_entries),
        "errors": errors,
    }


def _safe_nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num) or num < 0.0:
        return 0.0
    return num


def _safe_temp_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not -60.0 <= num <= 80.0:
        return None
    return num


def _extract_v3_hourly_t4(v3_hourly: Any, window: RequestWindow) -> dict[datetime, float]:
    """Extract v3 ``temp4InfoListDTOS`` keyed by UTC hour start (fixed UTC+1, °C only)."""
    if not isinstance(v3_hourly, dict):
        return {}
    raw_list = v3_hourly.get("temp4InfoListDTOS")
    if not isinstance(raw_list, list):
        return {}
    by_hour: dict[datetime, float] = {}
    for point in raw_list:
        if not isinstance(point, dict):
            continue
        unit = point.get("unit")
        if unit is not None and (not isinstance(unit, str) or unit not in _CELSIUS_UNITS):
            continue
        stamp_raw = point.get("statisticalTime")
        if not isinstance(stamp_raw, str):
            continue
        try:
            naive = datetime.strptime(stamp_raw.strip(), _HOUR_FORMAT)
        except ValueError:
            continue
        start_utc = naive.replace(tzinfo=CANDIDATE_RULE_FIXED_UTC1.tz).astimezone(UTC)
        if start_utc.minute or start_utc.second or start_utc.microsecond:
            continue
        if not (window.start_utc <= start_utc < window.end_utc):
            continue
        temp = _safe_temp_float(point.get("value"))
        if temp is None:
            continue
        by_hour[start_utc] = temp
    return by_hour


def _compare_temperature_overlap(
    temp_by_hour: dict[datetime, float],
    v3_temp: dict[datetime, float],
) -> dict[str, Any] | None:
    """Compute privacy-safe hourly temperature shift metrics (no raw values)."""
    if not temp_by_hour or not v3_temp:
        return None
    shifts_out: dict[str, dict[str, Any]] = {}
    best_shift: int | None = None
    best_score: tuple[int, int, int, int, int] = (-1, -1, -999_999_999, -1, -999)
    for shift in (-2, -1, 0, 1, 2):
        delta = timedelta(hours=shift)
        abs_diffs = [
            abs(t_val - v3_temp[ts + delta])
            for ts, t_val in temp_by_hour.items()
            if (ts + delta) in v3_temp
        ]
        matched_hours = len(abs_diffs)
        within_0_5c = sum(1 for d in abs_diffs if d <= 0.5 + 1e-9)
        within_1_0c = sum(1 for d in abs_diffs if d <= 1.0 + 1e-9)
        mae = round(sum(abs_diffs) / matched_hours, 3) if matched_hours else None
        max_abs_diff = round(max(abs_diffs), 3) if matched_hours else None
        shifts_out[str(shift)] = {
            "matched_hours": matched_hours,
            "within_0_5c": within_0_5c,
            "within_1_0c": within_1_0c,
            "mae": mae,
            "max_abs_diff": max_abs_diff,
        }
        if matched_hours > 0 and mae is not None:
            score = (
                within_0_5c,
                within_1_0c,
                -round(mae * 1000),
                matched_hours,
                -abs(shift),
            )
            if score > best_score:
                best_score = score
                best_shift = shift
    return {
        "best_shift_hours": best_shift,
        "shifts": shifts_out,
    }


def _magnitude_bucket(value: float) -> str:
    if value <= 0.0:
        return "0"
    if value < 1.0:
        return "<1"
    if value < 100.0:
        return "1..100"
    if value < 10000.0:
        return "100..10000"
    return ">=10000"


def _ratio_or_tag(
    num: float,
    den: float,
    *,
    num_zero: str = "thermal_zero",
    den_zero: str = "v3_zero",
) -> float | str:
    if num == 0.0 and den == 0.0:
        return "both_zero"
    if den == 0.0:
        return den_zero
    if num == 0.0:
        return num_zero
    return round(num / den, 4)


def _parse_thermal_timestamp(raw: Any, target_day: date) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
            return datetime(
                target_day.year,
                target_day.month,
                target_day.day,
                parsed.hour,
                parsed.minute,
                parsed.second,
                tzinfo=UTC,
            )
        except ValueError:
            continue
    return None


def compare_thermal_analysis_vs_v3(
    thermal_day: Any,
    v3_hourly: Any,
    target_day: date,
) -> dict[str, Any] | None:
    """Compute a privacy-safe numeric cross-check between ``/thermal/analysis/result`` and v3.

    Never emits raw energy values, raw temperatures, serial numbers, or dates —
    only dimensionless ratios, match counts, temperature error summaries,
    time-of-day bounds, version enum, and coarse magnitude buckets (#529).
    """
    if not isinstance(thermal_day, dict):
        return None
    if "totalPowerReport" not in thermal_day and isinstance(thermal_day.get("data"), dict):
        thermal_day = thermal_day["data"]

    raw_version = thermal_day.get("version")
    version: str | None = None
    if isinstance(raw_version, str):
        stripped = raw_version.strip()
        if (
            0 < len(stripped) <= 24
            and not _SCHEMA_WHITESPACE_RE.search(stripped)
            and not _SCHEMA_DATE_RE.match(stripped)
            and not _looks_sensitive_token(stripped)
        ):
            version = stripped

    power_report = thermal_day.get("totalPowerReport")
    raw_power_list = (
        power_report.get("powerReportList")
        if isinstance(power_report, dict)
        else None
    )
    power_by_hour: dict[datetime, dict[str, float]] = {}
    raw_timestamps: list[datetime] = []
    if isinstance(raw_power_list, list):
        for entry in raw_power_list:
            if not isinstance(entry, dict):
                continue
            ts = _parse_thermal_timestamp(entry.get("periodOfTime"), target_day)
            if ts is None:
                continue
            raw_timestamps.append(ts)
            hour_ts = ts.replace(minute=0, second=0, microsecond=0)
            bucket = power_by_hour.setdefault(
                hour_ts,
                {
                    "heat": 0.0,
                    "dhw": 0.0,
                    "cool": 0.0,
                    "no_pattern": 0.0,
                    "heat_th": 0.0,
                    "dhw_th": 0.0,
                    "cool_th": 0.0,
                    "no_pattern_th": 0.0,
                },
            )
            bucket["heat"] += _safe_nonneg_float(entry.get("theHeatingPower"))
            bucket["dhw"] += _safe_nonneg_float(entry.get("theHotWaterPower"))
            bucket["cool"] += _safe_nonneg_float(entry.get("theRefrigerationPower"))
            bucket["no_pattern"] += _safe_nonneg_float(entry.get("theNoPatternPower"))
            bucket["heat_th"] += _safe_nonneg_float(entry.get("theHeatingThermal"))
            bucket["dhw_th"] += _safe_nonneg_float(entry.get("theHotWaterThermal"))
            bucket["cool_th"] += _safe_nonneg_float(entry.get("theRefrigerationThermal"))
            bucket["no_pattern_th"] += _safe_nonneg_float(entry.get("theNoPatternThermal"))

    aux_report = thermal_day.get("totalAuxiliaryRunningReport")
    raw_aux_list = (
        aux_report.get("auxiliaryRunningTimeReportList")
        if isinstance(aux_report, dict)
        else None
    )
    aux_by_hour: dict[datetime, dict[str, float]] = {}
    if isinstance(raw_aux_list, list):
        for entry in raw_aux_list:
            if not isinstance(entry, dict):
                continue
            ts = _parse_thermal_timestamp(entry.get("periodOfTime"), target_day)
            if ts is None:
                continue
            hour_ts = ts.replace(minute=0, second=0, microsecond=0)
            aux_bucket = aux_by_hour.setdefault(hour_ts, {"tbh": 0.0, "ibh": 0.0})
            aux_bucket["tbh"] += _safe_nonneg_float(entry.get("tbhElectricity"))
            aux_bucket["ibh"] += _safe_nonneg_float(
                entry.get("ibhElectricity")
            ) + _safe_nonneg_float(entry.get("ibh2Electricity"))

    raw_temp_list = thermal_day.get("temperatureReportList")
    temp_samples_by_hour: dict[datetime, list[float]] = {}
    raw_temp_timestamps: list[datetime] = []
    if isinstance(raw_temp_list, list):
        for entry in raw_temp_list:
            if not isinstance(entry, dict):
                continue
            ts = _parse_thermal_timestamp(entry.get("periodOfTime"), target_day)
            if ts is None:
                continue
            temp_val = _safe_temp_float(entry.get("t4TimePeriodAverage"))
            if temp_val is None:
                continue
            raw_temp_timestamps.append(ts)
            hour_ts = ts.replace(minute=0, second=0, microsecond=0)
            temp_samples_by_hour.setdefault(hour_ts, []).append(temp_val)
    temp_by_hour = {
        hour_ts: sum(vals) / len(vals)
        for hour_ts, vals in temp_samples_by_hour.items()
    }
    sorted_raw_temp_timestamps = sorted(raw_temp_timestamps)
    temp_time_range_utc = (
        f"{sorted_raw_temp_timestamps[0].strftime('%H:%M:%S')}..{sorted_raw_temp_timestamps[-1].strftime('%H:%M:%S')}"
        if sorted_raw_temp_timestamps
        else None
    )

    sorted_hours = sorted(power_by_hour)
    sorted_raw_timestamps = sorted(raw_timestamps)
    time_range_utc = (
        f"{sorted_raw_timestamps[0].strftime('%H:%M:%S')}..{sorted_raw_timestamps[-1].strftime('%H:%M:%S')}"
        if sorted_raw_timestamps
        else None
    )

    sum_heat = sum(r["heat"] for r in power_by_hour.values())
    sum_dhw = sum(r["dhw"] for r in power_by_hour.values())
    sum_cool = sum(r["cool"] for r in power_by_hour.values())
    sum_no_pattern = sum(r["no_pattern"] for r in power_by_hour.values())
    sum_heat_th = sum(r["heat_th"] for r in power_by_hour.values())
    sum_dhw_th = sum(r["dhw_th"] for r in power_by_hour.values())
    sum_cool_th = sum(r["cool_th"] for r in power_by_hour.values())
    sum_no_pattern_th = sum(r["no_pattern_th"] for r in power_by_hour.values())

    list_vs_summary: dict[str, float | str] = {}
    if isinstance(power_report, dict):
        summary_specs = (
            (
                "heating_power",
                sum_heat,
                (
                    "totalHighPriceHeatingPower",
                    "totalLowerPriceHeatingPower",
                    "totalAverageHeatingPower",
                ),
            ),
            (
                "hot_water_power",
                sum_dhw,
                (
                    "totalHighPriceHotWaterPower",
                    "totalLowerPriceHotWaterPower",
                    "totalAverageHotWaterPower",
                ),
            ),
            (
                "refrigeration_power",
                sum_cool,
                (
                    "totalHighPriceRefrigerationPower",
                    "totalLowerPriceRefrigerationPower",
                    "totalAverageRefrigerationPower",
                ),
            ),
            (
                "no_pattern_power",
                sum_no_pattern,
                (
                    "totalHighPriceNoPatternPower",
                    "totalLowerPriceNoPatternPower",
                    "totalAverageNoPatternPower",
                ),
            ),
            ("heating_thermal", sum_heat_th, ("totalHeatingThermal",)),
            ("hot_water_thermal", sum_dhw_th, ("totalHotWaterThermal",)),
            ("refrigeration_thermal", sum_cool_th, ("totalRefrigerationThermal",)),
            ("no_pattern_thermal", sum_no_pattern_th, ("totalNoPatternThermal",)),
        )
        for label, list_sum, summary_keys in summary_specs:
            if any(k in power_report for k in summary_keys):
                summary_sum = sum(_safe_nonneg_float(power_report.get(k)) for k in summary_keys)
                list_vs_summary[label] = _ratio_or_tag(
                    list_sum,
                    summary_sum,
                    num_zero="list_zero",
                    den_zero="summary_zero",
                )

    v3_overlap: dict[str, Any] | None = None
    if v3_hourly is not None and (power_by_hour or temp_by_hour):
        day_window = RequestWindow.local_day(target_day, CANDIDATE_RULE_FIXED_UTC1.tz)
        temp_overlap = _compare_temperature_overlap(
            temp_by_hour,
            _extract_v3_hourly_t4(v3_hourly, day_window),
        )
        v3_by_key: dict[tuple[Metric, Category], dict[datetime, float]] = {}
        v3_all_elec: dict[datetime, float] = {}
        if power_by_hour:
            parsed_v3 = parse_hourly(
                v3_hourly,
                day_window,
                CANDIDATE_RULE_FIXED_UTC1,
            )
            for point in parsed_v3.points:
                v3_by_key.setdefault((point.metric, point.category), {})[point.start_utc] = float(
                    point.kwh
                )

            v3_all_elec = dict(v3_by_key.get((Metric.ELECTRICITY, Category.ALL), {}))
            if not v3_all_elec:
                for cat in (Category.HEAT, Category.DHW, Category.COOL, Category.OTHERS):
                    for ts, val in v3_by_key.get((Metric.ELECTRICITY, cat), {}).items():
                        v3_all_elec[ts] = v3_all_elec.get(ts, 0.0) + val

        if not v3_all_elec and temp_overlap is not None:
            v3_overlap = {
                "best_shift_hours": None,
                "shifts": None,
                "category_ratios": None,
                "temperature_overlap": temp_overlap,
            }

        if v3_all_elec:
            shifts_out: dict[str, dict[str, Any]] = {}
            best_shift: int | None = None
            best_score: tuple[int, int, int, int, int] = (-1, -1, -1, -1, -999)
            for shift in (-2, -1, 0, 1, 2):
                delta = timedelta(hours=shift)
                matched_vals: list[tuple[float, float]] = []
                within_5pct = 0
                exact_0_05 = 0
                ratios: list[float] = []
                for ts, row in power_by_hour.items():
                    v3_ts = ts + delta
                    if v3_ts not in v3_all_elec:
                        continue
                    t_val = row["heat"] + row["dhw"] + row["cool"] + row["no_pattern"]
                    v_val = v3_all_elec[v3_ts]
                    matched_vals.append((t_val, v_val))
                    if abs(t_val - v_val) <= 0.05:
                        exact_0_05 += 1
                    if v_val > 0.0:
                        ratios.append(t_val / v_val)
                        if abs(t_val - v_val) / v_val <= 0.05:
                            within_5pct += 1
                    elif t_val <= 0.01:
                        within_5pct += 1
                med_ratio = median(ratios) if ratios else None
                scale_consistent = 0
                for t_val, v_val in matched_vals:
                    if v_val > 0.0:
                        if med_ratio is not None and med_ratio > 0.0:
                            if abs((t_val / v_val) - med_ratio) / med_ratio <= 0.05:
                                scale_consistent += 1
                    elif t_val <= 0.01:
                        scale_consistent += 1
                matched_hours = len(matched_vals)
                shifts_out[str(shift)] = {
                    "matched_hours": matched_hours,
                    "scale_consistent": scale_consistent,
                    "within_5pct": within_5pct,
                    "exact_within_0_05": exact_0_05,
                    "median_ratio": round(med_ratio, 4) if med_ratio is not None else None,
                }
                if matched_hours > 0:
                    score = (
                        scale_consistent,
                        within_5pct,
                        exact_0_05,
                        matched_hours,
                        -abs(shift),
                    )
                    if score > best_score:
                        best_score = score
                        best_shift = shift

            matched_pairs = (
                [
                    (ts, ts + timedelta(hours=best_shift))
                    for ts in sorted_hours
                    if (ts + timedelta(hours=best_shift)) in v3_all_elec
                ]
                if best_shift is not None
                else []
            )
            if not matched_pairs:
                v3_overlap = {
                    "best_shift_hours": None,
                    "shifts": shifts_out,
                    "category_ratios": None,
                    "temperature_overlap": temp_overlap,
                }
            else:
                def _v3_sum(metric: Metric, category: Category) -> float:
                    series = v3_by_key.get((metric, category), {})
                    return sum(series.get(v3_ts, 0.0) for _, v3_ts in matched_pairs)

                m_heat = 0.0
                m_dhw = 0.0
                m_cool = 0.0
                m_no_pattern = 0.0
                m_tbh = 0.0
                m_ibh = 0.0
                m_v2_heat = 0.0
                m_v2_dhw = 0.0
                m_v2_cool = 0.0
                m_heat_th = 0.0
                m_dhw_th = 0.0
                m_cool_th = 0.0
                m_no_pattern_th = 0.0
                for ts, _ in matched_pairs:
                    row = power_by_hour[ts]
                    aux = aux_by_hour.get(ts, {})
                    h_val = row["heat"]
                    d_val = row["dhw"]
                    c_val = row["cool"]
                    np_val = row["no_pattern"]
                    tbh_val = aux.get("tbh", 0.0)
                    ibh_val = aux.get("ibh", 0.0)
                    m_heat += h_val
                    m_dhw += d_val
                    m_cool += c_val
                    m_no_pattern += np_val
                    m_tbh += tbh_val
                    m_ibh += ibh_val
                    total_4 = h_val + d_val + c_val + np_val
                    heat_dhw = h_val + d_val
                    m_v2_cool += max(
                        0.0, c_val - (c_val / total_4 * tbh_val if total_4 > 0.0 else 0.0)
                    )
                    m_v2_heat += max(
                        0.0,
                        h_val
                        - (h_val / total_4 * tbh_val if total_4 > 0.0 else 0.0)
                        - (h_val / heat_dhw * ibh_val if heat_dhw > 0.0 else 0.0),
                    )
                    m_v2_dhw += max(
                        0.0,
                        d_val
                        - (d_val / total_4 * tbh_val if total_4 > 0.0 else 0.0)
                        - (d_val / heat_dhw * ibh_val if heat_dhw > 0.0 else 0.0),
                    )
                    m_heat_th += row["heat_th"]
                    m_dhw_th += row["dhw_th"]
                    m_cool_th += row["cool_th"]
                    m_no_pattern_th += row["no_pattern_th"]

                raw_elec_sum = m_heat + m_dhw + m_cool + m_no_pattern
                v3_all_sum = sum(v3_all_elec[v3_ts] for _, v3_ts in matched_pairs)
                category_ratios: dict[str, float | str] = {
                    "elec_raw_sum_vs_v3_all": _ratio_or_tag(raw_elec_sum, v3_all_sum),
                    "elec_raw_plus_aux_vs_v3_all": _ratio_or_tag(
                        raw_elec_sum + m_tbh + m_ibh, v3_all_sum
                    ),
                    "elec_heat_raw_vs_v3_heat": _ratio_or_tag(
                        m_heat, _v3_sum(Metric.ELECTRICITY, Category.HEAT)
                    ),
                    "elec_heat_v2_vs_v3_heat": _ratio_or_tag(
                        m_v2_heat, _v3_sum(Metric.ELECTRICITY, Category.HEAT)
                    ),
                    "elec_dhw_raw_vs_v3_dhw": _ratio_or_tag(
                        m_dhw, _v3_sum(Metric.ELECTRICITY, Category.DHW)
                    ),
                    "elec_dhw_v2_vs_v3_dhw": _ratio_or_tag(
                        m_v2_dhw, _v3_sum(Metric.ELECTRICITY, Category.DHW)
                    ),
                    "elec_cool_raw_vs_v3_cool": _ratio_or_tag(
                        m_cool, _v3_sum(Metric.ELECTRICITY, Category.COOL)
                    ),
                    "elec_cool_v2_vs_v3_cool": _ratio_or_tag(
                        m_v2_cool, _v3_sum(Metric.ELECTRICITY, Category.COOL)
                    ),
                    "elec_no_pattern_vs_v3_others": _ratio_or_tag(
                        m_no_pattern, _v3_sum(Metric.ELECTRICITY, Category.OTHERS)
                    ),
                    "aux_tbh_vs_v3_tbh": _ratio_or_tag(
                        m_tbh, _v3_sum(Metric.ELECTRICITY, Category.TBH)
                    ),
                    "aux_ibh_vs_v3_ibh": _ratio_or_tag(
                        m_ibh, _v3_sum(Metric.ELECTRICITY, Category.IBH)
                    ),
                    "thermal_heat_vs_all_produce": _ratio_or_tag(
                        m_heat_th, _v3_sum(Metric.THERMAL_ALL_PRODUCE, Category.HEAT)
                    ),
                    "thermal_heat_vs_produce": _ratio_or_tag(
                        m_heat_th, _v3_sum(Metric.THERMAL_PRODUCE, Category.HEAT)
                    ),
                    "thermal_heat_vs_reproduce": _ratio_or_tag(
                        m_heat_th, _v3_sum(Metric.THERMAL_REPRODUCE, Category.HEAT)
                    ),
                    "thermal_dhw_vs_all_produce": _ratio_or_tag(
                        m_dhw_th, _v3_sum(Metric.THERMAL_ALL_PRODUCE, Category.DHW)
                    ),
                    "thermal_dhw_vs_produce": _ratio_or_tag(
                        m_dhw_th, _v3_sum(Metric.THERMAL_PRODUCE, Category.DHW)
                    ),
                    "thermal_dhw_vs_reproduce": _ratio_or_tag(
                        m_dhw_th, _v3_sum(Metric.THERMAL_REPRODUCE, Category.DHW)
                    ),
                    "thermal_cool_vs_all_produce": _ratio_or_tag(
                        m_cool_th, _v3_sum(Metric.THERMAL_ALL_PRODUCE, Category.COOL)
                    ),
                    "thermal_sum_vs_v3_all_produce": _ratio_or_tag(
                        m_heat_th + m_dhw_th + m_cool_th + m_no_pattern_th,
                        _v3_sum(Metric.THERMAL_ALL_PRODUCE, Category.ALL),
                    ),
                    "thermal_sum_no_standby_vs_v3_all_produce": _ratio_or_tag(
                        m_heat_th + m_dhw_th + m_cool_th,
                        _v3_sum(Metric.THERMAL_ALL_PRODUCE, Category.ALL),
                    ),
                }
                v3_overlap = {
                    "best_shift_hours": best_shift,
                    "shifts": shifts_out,
                    "category_ratios": category_ratios,
                    "temperature_overlap": temp_overlap,
                }

    return {
        "version": version,
        "hours_count": len(power_by_hour),
        "aux_hours_count": len(aux_by_hour),
        "temp_hours_count": len(temp_by_hour),
        "time_range_utc": time_range_utc,
        "temp_time_range_utc": temp_time_range_utc,
        "elec_total_bucket": _magnitude_bucket(sum_heat + sum_dhw + sum_cool + sum_no_pattern),
        "thermal_total_bucket": _magnitude_bucket(
            sum_heat_th + sum_dhw_th + sum_cool_th + sum_no_pattern_th
        ),
        "list_vs_summary_ratios": list_vs_summary,
        "v3_overlap": v3_overlap,
    }


async def _async_probe_thermal_analysis(
    websession: Any,
    sn: str,
    *,
    target_day: date,
    week_start: date,
    week_end: date,
    v3_hourly: Any = None,
) -> dict[str, Any]:
    """Probe the legacy 171H120F ``/thermal/analysis/result`` endpoint (#529).

    Returns only HTTP status and privacy-safe structural shapes (no values or
    serial numbers). Never raises on network/HTTP/JSON failures.
    """
    windows = (
        ("DAY", f"{target_day.isoformat()} 00:00:00", f"{target_day.isoformat()} 23:59:59"),
        ("WEEK", f"{week_start.isoformat()} 00:00:00", f"{week_end.isoformat()} 23:59:59"),
    )
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
    results: dict[str, Any] = {}
    day_parsed: Any = None
    for report_type, start_ts, end_ts in windows:
        body_bytes = json.dumps(
            {
                "sn": sn,
                "reportTimeType": report_type,
                "startTime": start_ts,
                "endTime": end_ts,
                "deviceNumber": 0,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        status: int | None = None
        try:
            async with websession.post(
                THERMAL_ANALYSIS_URL,
                data=body_bytes,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
                allow_redirects=False,
            ) as response:
                status = int(response.status)
                if status != 200:
                    results[report_type] = {
                        "ok": False,
                        "http_status": status,
                        "error_type": "HttpStatusError",
                    }
                    continue
                raw_cl = response.headers.get("Content-Length")
                if raw_cl is not None:
                    try:
                        content_length = int(raw_cl)
                    except ValueError:
                        content_length = None
                    if content_length is not None and content_length > MAX_RESPONSE_BYTES:
                        results[report_type] = {
                            "ok": False,
                            "http_status": status,
                            "error_type": "ResponseTooLarge",
                        }
                        continue
                chunks: list[bytes] = []
                total = 0
                oversized = False
                async for chunk in response.content.iter_chunked(_THERMAL_READ_CHUNK_BYTES):
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        oversized = True
                        break
                    chunks.append(chunk)
                if oversized:
                    results[report_type] = {
                        "ok": False,
                        "http_status": status,
                        "error_type": "ResponseTooLarge",
                    }
                    continue
                parsed = json.loads(b"".join(chunks).decode("utf-8"))
        except Exception as err:
            results[report_type] = {
                "ok": False,
                "http_status": status,
                "error_type": type(err).__name__,
            }
        else:
            if report_type == "DAY":
                day_parsed = parsed
            results[report_type] = {
                "ok": True,
                "http_status": status,
                "shape": summarize_energy_shape(parsed),
            }
    out: dict[str, Any] = {
        "url": THERMAL_ANALYSIS_URL,
        "results": results,
    }
    comparison = compare_thermal_analysis_vs_v3(day_parsed, v3_hourly, target_day)
    if comparison is not None:
        out["comparison"] = comparison
    return out


async def _run_energy_schema_probe(
    coordinator: ILetComfortCoordinator,
    *,
    target_day: date,
    label: str | None,
    captured_at: datetime,
) -> dict[str, Any]:
    meta = coordinator.appliance_meta
    sn = meta.get("sn") if isinstance(meta, dict) else None
    if not isinstance(sn, str) or not sn:
        raise HomeAssistantError(
            "Appliance serial is not available yet; wait for the integration to finish setup.",
            translation_domain=DOMAIN,
            translation_key="probe_serial_unavailable",
        )
    entry = coordinator.config_entry
    region = (
        entry.data.get(CONF_REGION, DEFAULT_REGION)
        if entry is not None
        else DEFAULT_REGION
    )
    energy_client = coordinator.get_energy_client()
    daily_start = target_day - timedelta(days=6)
    days_since_sunday = (target_day.weekday() + 1) % 7
    week_start = target_day - timedelta(days=days_since_sunday)
    week_end = week_start + timedelta(days=6)
    month_start = target_day.replace(day=1)
    month_end = target_day.replace(
        day=calendar.monthrange(target_day.year, target_day.month)[1]
    )
    year_start = date(target_day.year, 1, 1)
    year_end = date(target_day.year, 12, 31)
    queries: tuple[tuple[str, EnergyQuery], ...] = (
        ("getStartDateForSn", EnergyQuery.start_date(sn)),
        ("getEnergyLatest", EnergyQuery.energy_latest(sn)),
        ("getTotalDetail", EnergyQuery.total_detail(sn)),
        ("getSummaryDetail", EnergyQuery.summary_detail(sn)),
        ("getHourInfoList", EnergyQuery.hour_info(sn, target_day)),
        ("getAllInfoList", EnergyQuery.all_info(sn, EnergyPeriod.DAY, daily_start, target_day)),
        ("getAllInfoList:WEEK", EnergyQuery.all_info(sn, EnergyPeriod.WEEK, week_start, week_end)),
        ("getAllInfoList:MONTH", EnergyQuery.all_info(sn, EnergyPeriod.MONTH, month_start, month_end)),
        ("getAllInfoList:YEAR", EnergyQuery.all_info(sn, EnergyPeriod.YEAR, year_start, year_end)),
    )
    hosts_out: dict[str, dict[str, Any]] = {}
    v3_hourly_data: Any = None
    for host in energy_client.hosts:
        host_results: dict[str, Any] = {}
        for result_key, query in queries:
            try:
                resp = await coordinator.session.async_run_authenticated_coro(
                    partial(energy_client.async_fetch, query, host=host),
                    reason=f"diagnostic energy schema ({result_key})",
                )
            except EnergyCloudError as err:
                host_results[result_key] = {
                    "ok": False,
                    "error_type": type(err).__name__,
                    "error_code": err.code,
                }
            except Exception as err:
                host_results[result_key] = {
                    "ok": False,
                    "error_type": type(err).__name__,
                    "error_code": None,
                }
            else:
                if (
                    result_key == "getHourInfoList"
                    and v3_hourly_data is None
                    and resp.data is not None
                    and parse_hourly(
                        resp.data,
                        RequestWindow.local_day(target_day, CANDIDATE_RULE_FIXED_UTC1.tz),
                        CANDIDATE_RULE_FIXED_UTC1,
                    ).points
                ):
                    v3_hourly_data = resp.data
                host_results[result_key] = {
                    "ok": True,
                    "shape": summarize_energy_shape(resp.data),
                }
        hosts_out[host] = host_results

    thermal_analysis = await _async_probe_thermal_analysis(
        async_get_clientsession(coordinator.hass),
        sn,
        target_day=target_day,
        week_start=week_start,
        week_end=week_end,
        v3_hourly=v3_hourly_data,
    )

    return {
        "mode": PROBE_MODE_ENERGY_SCHEMA,
        "label": label,
        "captured_at": captured_at.isoformat(),
        "sn8": coordinator.sn8,
        "region": region,
        "day": target_day.isoformat(),
        "daily_window": f"{daily_start.isoformat()}..{target_day.isoformat()}",
        "week_window": f"{week_start.isoformat()}..{week_end.isoformat()}",
        "month_window": f"{month_start.isoformat()}..{month_end.isoformat()}",
        "year_window": f"{year_start.isoformat()}..{year_end.isoformat()}",
        "hosts": hosts_out,
        "thermal_analysis": thermal_analysis,
    }


async def async_run_probe(
    coordinator: ILetComfortCoordinator,
    *,
    mode: str,
    slot: str = "a",
    label: str | None = None,
    day: date | None = None,
    days: int = 7,
) -> dict[str, Any]:
    """Execute one read-only diagnostic probe and store it on ``coordinator``."""
    phone_app = not coordinator.session.policy.allows_background_polling
    if phone_app and mode != PROBE_MODE_SNAPSHOT:
        raise HomeAssistantError(
            "Cloud diagnostic probes are not available in phone app coexistence mode "
            "(to avoid interrupting the mobile app session). Use mode 'snapshot' to "
            "capture the current cached/push state.",
            translation_domain=DOMAIN,
            translation_key="probe_phone_app_mode",
        )
    captured_at = datetime.now(UTC)
    if mode == PROBE_MODE_SNAPSHOT:
        if not phone_app:
            await coordinator.async_refresh()
        payload = _capture_snapshot_payload(
            coordinator, slot=slot, label=label, captured_at=captured_at
        )
        coordinator.probe_captures[f"snapshot_{slot}"] = payload
        return payload
    if mode == PROBE_MODE_PAGES:
        payload = await _run_pages_probe(
            coordinator, label=label, captured_at=captured_at
        )
        coordinator.probe_captures[PROBE_MODE_PAGES] = payload
        return payload
    if mode == PROBE_MODE_SUBTYPES:
        payload = await _run_subtypes_probe(
            coordinator, label=label, captured_at=captured_at
        )
        coordinator.probe_captures[PROBE_MODE_SUBTYPES] = payload
        return payload
    if mode == PROBE_MODE_ENERGY_TEMP_PROFILE:
        start_day = day or (date.today() - timedelta(days=days))
        payload = await _run_energy_temp_profile_probe(
            coordinator,
            start_day=start_day,
            days=days,
            label=label,
            captured_at=captured_at,
        )
        coordinator.probe_captures[PROBE_MODE_ENERGY_TEMP_PROFILE] = payload
        return payload
    if mode == PROBE_MODE_ENERGY_SCHEMA:
        target_day = day or (date.today() - timedelta(days=1))
        payload = await _run_energy_schema_probe(
            coordinator,
            target_day=target_day,
            label=label,
            captured_at=captured_at,
        )
        coordinator.probe_captures[PROBE_MODE_ENERGY_SCHEMA] = payload
        return payload
    raise HomeAssistantError(
        f"Unsupported probe mode: {mode}",
        translation_domain=DOMAIN,
        translation_key="probe_unsupported_mode",
        translation_placeholders={"mode": mode},
    )


def _resolve_coordinator(
    hass: HomeAssistant, entry_id: str
) -> ILetComfortCoordinator:
    coordinator: ILetComfortCoordinator | None = hass.data.get(DOMAIN, {}).get(entry_id)
    if coordinator is None:
        raise HomeAssistantError(
            "The selected iLetComfort integration entry is not loaded.",
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
        )
    return coordinator


async def _async_handle_capture_probe(call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(call.hass, call.data["config_entry_id"])
    return await async_run_probe(
        coordinator,
        mode=call.data["mode"],
        slot=call.data.get("slot", "a"),
        label=call.data.get("label"),
        day=call.data.get("day"),
        days=call.data.get("days", 7),
    )


def async_setup_services(hass: HomeAssistant) -> None:
    """Register ``iletcomfort.capture_probe`` (one time)."""
    if hass.services.has_service(DOMAIN, SERVICE_CAPTURE_PROBE):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_CAPTURE_PROBE,
        _async_handle_capture_probe,
        schema=cast(Any, SERVICE_SCHEMA),
        supports_response=SupportsResponse.OPTIONAL,
    )

"""Remote HA-native read-only diagnostic probes (#377).

Provides the ``iletcomfort.capture_probe`` Home Assistant action so users with
remote HA access can run read-only protocol probes and paired running/idle
captures without setting up CLI scripts or triggering a ``14005`` login war.

All captures are serial-redacted before storage, kept only in memory on the
coordinator (cleared on reload/restart), and surfaced under ``probe_captures``
in **Download diagnostics**.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .c3_frame import build_c3_frame, extract_c3_body, parse_hex_response
from .cloud import ApiError
from .const import CONF_REGION, DEFAULT_REGION, DOMAIN
from .energy_cloud import EnergyCloudClient, EnergyCloudError
from .protocols import get_adapter
from .protocols.redact import redact_frame_for_log

if TYPE_CHECKING:
    from .coordinator import ILetComfortCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_CAPTURE_PROBE = "capture_probe"

PROBE_MODE_SNAPSHOT = "snapshot"
PROBE_MODE_PAGES = "pages"
PROBE_MODE_SUBTYPES = "subtypes"
PROBE_MODE_ENERGY_TEMP_PROFILE = "energy_temp_profile"
PROBE_MODES = (
    PROBE_MODE_SNAPSHOT,
    PROBE_MODE_PAGES,
    PROBE_MODE_SUBTYPES,
    PROBE_MODE_ENERGY_TEMP_PROFILE,
)
PROBE_SLOTS = ("a", "b")

# Standard read-only page and subtype probe sets.
PROBE_PAGES = (0x2010, 0x2F10, 0x2F12, 0x2F17)
_PAGE_QUERY_TAIL = (0xFF, 0x1C, 0xFF, 0xFF, 0x00, 0xFF, 0xFF)
_MIN_PAGE_BODY_LEN = 20
PROBE_SUBTYPES = (0x01, 0x02, 0x05, 0x07, 0x0A, 0x10)


def _build_page_query(page: int) -> str:
    body = bytes([0x00, (page >> 8) & 0xFF, page & 0xFF, *_PAGE_QUERY_TAIL])
    return build_c3_frame(0x03, body)


def _page_reply_matches(body: bytes | bytearray, page: int) -> bool:
    return (
        len(body) >= _MIN_PAGE_BODY_LEN
        and body[0] == 0x00
        and body[1] == (page >> 8) & 0xFF
        and body[2] == page & 0xFF
    )

MAX_TEMP_PROFILE_DAYS = 14
_KNOWN_ENERGY_DATA_KEYS = frozenset(
    {"electricityInfoDTOS", "energyInfoListDTOS", "copInfoListDTOS"}
)
_TEMP_UNITS = frozenset({"°C", "℃", "°F", "℉"})
_HOUR_FORMAT = "%Y-%m-%d %H:%M:%S"
# Any contiguous run of >=16 uppercase alphanumeric ASCII bytes in an unknown
# frame body looks like a Midea serial and is zeroed out for defense in depth.
_ASCII_SERIAL_RE = re.compile(rb"[0-9A-Z]{16,}")
_API_ERROR_CODE_RE = re.compile(r"\bcode=(\d+)\b")


def _api_error_code(err: ApiError) -> int | None:
    """Extract numeric vendor code from ``ApiError`` without keeping raw text."""
    code = getattr(err, "code", None)
    if isinstance(code, int):
        return code
    match = _API_ERROR_CODE_RE.search(str(err))
    return int(match.group(1)) if match else None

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


def _format_hex(raw: bytes) -> str:
    return ",".join(f"{b:02x}" for b in raw)


def _scrub_ascii_serials(body: bytes) -> bytes:
    """Zero out any >=16-byte uppercase alphanumeric ASCII run in ``body``."""
    if not _ASCII_SERIAL_RE.search(body):
        return body
    buf = bytearray(body)
    for match in _ASCII_SERIAL_RE.finditer(body):
        start, end = match.span()
        buf[start:end] = bytes(end - start)
    return bytes(buf)


def redact_probe_frame(raw_hex: str) -> str:
    """Redact known serial areas and any ASCII serial runs from a C3 frame hex."""
    try:
        frame = bytes(parse_hex_response(raw_hex))
    except (TypeError, ValueError):
        return ""
    redacted = redact_frame_for_log(frame)
    if len(redacted) >= 12 and redacted[0] == 0xAA:
        body = redacted[10:-1]
        scrubbed = _scrub_ascii_serials(body)
        if scrubbed != body:
            redacted = redacted[:10] + scrubbed + redacted[-1:]
    return _format_hex(redacted)


def redact_probe_body(body: bytes) -> str:
    """Redact ASCII serial runs from an already-extracted C3 body."""
    return _format_hex(_scrub_ascii_serials(bytes(body)))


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


async def _run_pages_probe(
    coordinator: ILetComfortCoordinator,
    *,
    label: str | None,
    captured_at: datetime,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    use_async = getattr(coordinator.client, "uses_async_transport", False) is True
    async with coordinator._write_lock:
        for page in PROBE_PAGES:
            key = f"0x{page:04x}"
            cmd = _build_page_query(page)
            try:
                if use_async:
                    raw_hex = await coordinator.session.async_run_authenticated_coro(
                        partial(
                            coordinator.client.async_query_hex_command,
                            coordinator.appliance_code,
                            cmd,
                        ),
                        reason=f"diagnostic page probe {key}",
                    )
                else:
                    raw_hex = await coordinator.session.async_run_authenticated(
                        partial(
                            coordinator.client.query_hex_command,
                            coordinator.appliance_code,
                            cmd,
                        ),
                        reason=f"diagnostic page probe {key}",
                    )
            except ApiError as err:
                results[key] = {"outcome": "rejected", "error_code": _api_error_code(err)}
                continue
            except Exception as err:
                results[key] = {"outcome": "error", "error_type": type(err).__name__}
                continue
            try:
                _body_type, body = extract_c3_body(parse_hex_response(raw_hex))
            except ValueError:
                results[key] = {"outcome": "invalid_frame", "bytes": 0}
                continue
            matched = _page_reply_matches(body, page)
            results[key] = {
                "outcome": "answered" if matched else "echo",
                "body_len": len(body),
                "frame": redact_probe_frame(raw_hex),
            }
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
    results: dict[str, Any] = {}
    adapter = get_adapter(coordinator.sn8)
    use_async = getattr(coordinator.client, "uses_async_transport", False) is True
    async with coordinator._write_lock:
        for subtype in PROBE_SUBTYPES:
            key = f"0x{subtype:02x}"
            cmd = adapter.build_query(subtype)
            try:
                if use_async:
                    raw_hex = await coordinator.session.async_run_authenticated_coro(
                        partial(
                            coordinator.client.async_query_hex_command,
                            coordinator.appliance_code,
                            cmd,
                        ),
                        reason=f"diagnostic subtype probe {key}",
                    )
                else:
                    raw_hex = await coordinator.session.async_run_authenticated(
                        partial(
                            coordinator.client.query_hex_command,
                            coordinator.appliance_code,
                            cmd,
                        ),
                        reason=f"diagnostic subtype probe {key}",
                    )
            except ApiError as err:
                results[key] = {"outcome": "rejected", "error_code": _api_error_code(err)}
                continue
            except Exception as err:
                results[key] = {"outcome": "error", "error_type": type(err).__name__}
                continue
            try:
                _body_type, body = extract_c3_body(parse_hex_response(raw_hex))
            except ValueError:
                results[key] = {"outcome": "invalid_frame", "bytes": 0}
                continue
            if len(body) > 1 and body[0] == subtype:
                outcome = "answered"
            elif len(body) <= 1:
                outcome = "echo"
            else:
                outcome = "other"
            results[key] = {
                "outcome": outcome,
                "body_len": len(body),
                "frame": redact_probe_frame(raw_hex),
            }
    return {
        "mode": PROBE_MODE_SUBTYPES,
        "label": label,
        "captured_at": captured_at.isoformat(),
        "sn8": coordinator.sn8,
        "subtypes": results,
    }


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
    energy_client = EnergyCloudClient(
        None,
        region,
        lambda: coordinator.client.access_token,
        websession=async_get_clientsession(coordinator.hass),
    )
    day_entries: list[tuple[date, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        for offset in range(days):
            target_day = start_day + timedelta(days=offset)
            try:
                if getattr(energy_client, "uses_async_transport", False) is True:
                    data = await coordinator.session.async_run_authenticated_coro(
                        partial(energy_client.async_get_hour_info_list, sn, target_day),
                        reason="diagnostic energy temperature profile",
                    )
                else:
                    data = await coordinator.session.async_run_authenticated(
                        partial(energy_client.get_hour_info_list, sn, target_day),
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
    finally:
        await coordinator.hass.async_add_executor_job(energy_client.close)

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
    if coordinator._phone_app and mode != PROBE_MODE_SNAPSHOT:
        raise HomeAssistantError(
            "Cloud diagnostic probes are not available in phone app coexistence mode "
            "(to avoid interrupting the mobile app session). Use mode 'snapshot' to "
            "capture the current cached/push state.",
            translation_domain=DOMAIN,
            translation_key="probe_phone_app_mode",
        )
    captured_at = datetime.now(UTC)
    if mode == PROBE_MODE_SNAPSHOT:
        if not coordinator._phone_app:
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

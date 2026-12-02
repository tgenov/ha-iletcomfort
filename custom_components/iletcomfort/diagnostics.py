"""Diagnostics support for the iLetComfort integration.

Produces a one-click, credential-redacted snapshot of everything a maintainer
needs to debug a wrong/empty-entity report: the device's raw C3 frames (the same
bytes the debug log emits as ``STATUS RAW:`` / ``SENSORS RAW:``), the fully
decoded status/sensors fields, and the entry/coordinator context. See
``docs/TROUBLESHOOTING.md``.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .api import SENSOR_DISCONNECTED, TEMP_OFFSET, ITSStatus, mask_identifier
from .const import CONF_APPLIANCE_CODE, DOMAIN
from .coordinator import ILetComfortCoordinator
from .energy_sync import diagnostics_block as energy_history_diagnostics
from .protocols import flatten_status, get_adapter

# Account credentials are the only secrets in the entry. Region is kept as-is.
# appliance_code is a device-unique identifier, so it is suffix-masked (see
# mask_identifier) rather than left intact — sn8 already covers model
# correlation, so the maintainer loses nothing by not seeing the full code.
TO_REDACT = {CONF_EMAIL, CONF_PASSWORD}

# Appliance metadata is surfaced to help maintainers identify the device class
# for model-specific decoding (issue #22). Redact the account/device-identifying
# fields; keep applianceType/modelNumber/sn8/online/etc. which are the
# discriminators a maintainer needs.
APPLIANCE_TO_REDACT = {"owner", "sn", "name"}


def _sensors_temperature_scan(raw_body: bytes) -> dict[int, float | None]:
    """Decode every byte of the sensors body as a ``_temp_offset`` temperature.

    Returns a ``{body_index: decoded_celsius}`` mapping.  ``body[0]`` is the
    subtype byte; data offsets begin at ``body[1]`` (``d+0`` in the decoder).
    A ``None`` value means the byte encodes ``SENSOR_DISCONNECTED``.

    When a maintainer receives a diagnostics file for a device model whose
    water-temperature reading is wrong (e.g. always 0 °C), they can cross-
    reference this scan against the real value shown in the official app to
    quickly identify which byte position carries that temperature.
    """
    return {
        i: (
            None
            if (raw_byte - TEMP_OFFSET) == SENSOR_DISCONNECTED
            else float(raw_byte - TEMP_OFFSET)
        )
        for i, raw_byte in enumerate(raw_body)
    }


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _format_hex(raw: bytes) -> str:
    """Render raw frame bytes as comma-separated hex, matching the debug log.

    Mirrors the formatting in ``coordinator.py`` so a diagnostics dump and a
    ``STATUS RAW:`` / ``SENSORS RAW:`` log line are byte-for-byte comparable.
    """
    return ",".join(f"{b:02x}" for b in raw)


def _serialize_frame(obj: Any) -> Any:
    """Convert a decoded status/sensors dataclass into a JSON-safe dict.

    ``raw_body`` is bytes (not JSON-serializable), so it is replaced with its
    hex rendering; every other field is a primitive already. ``ITSStatus``
    per-dialect sub-structs keep their flat ``kjrh120l_*`` / ``atw_*`` keys.
    """
    if not is_dataclass(obj) or isinstance(obj, type):
        return obj
    data = flatten_status(obj) if isinstance(obj, ITSStatus) else asdict(obj)
    raw = data.pop("raw_body", b"")
    data["raw_body"] = _format_hex(raw)
    return data


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: ILetComfortCoordinator = hass.data[DOMAIN][entry.entry_id]
    state = coordinator.data

    # async_redact_data leaves appliance_code intact (it is not a credential);
    # suffix-mask the device-unique id so a shared diagnostics file can be
    # loosely correlated without exposing the full identifier.
    entry_data = async_redact_data(dict(entry.data), TO_REDACT)
    if CONF_APPLIANCE_CODE in entry_data:
        entry_data[CONF_APPLIANCE_CODE] = mask_identifier(
            entry_data[CONF_APPLIANCE_CODE]
        )

    appliance = (
        async_redact_data(dict(coordinator.appliance_meta), APPLIANCE_TO_REDACT)
        if coordinator.appliance_meta is not None
        else None
    )
    if appliance is not None and "applianceCode" in appliance:
        appliance["applianceCode"] = mask_identifier(appliance["applianceCode"])

    status_obj = state.status if state is not None else None
    sensors_obj = state.sensors if state is not None else None
    raw_frames: dict[int, bytes] = dict(state.raw_frames) if state is not None else {}
    if not raw_frames:
        if status_obj is not None and status_obj.raw_body:
            raw_frames[0x01] = bytes(status_obj.raw_body)
        if sensors_obj is not None and sensors_obj.raw_body:
            raw_sensors = bytes(sensors_obj.raw_body)
            raw_frames[raw_sensors[0]] = raw_sensors

    adapter = get_adapter(coordinator.sn8)
    energy_merged = getattr(coordinator, "atw_energy_notify", None)
    if not isinstance(energy_merged, bytes):
        energy_merged = None
    health = coordinator.health_snapshot
    raw_0x02 = raw_frames.get(0x02, b"")
    # Preserve legacy synthetic tests whose sensors.raw_body does not start with
    # 0x02 (e.g. b"\xbb\x02...") while ensuring ATW 0x10 frames are never
    # offset-scanned with -35 as if they were 0x02.
    scan_source = (
        raw_0x02
        if raw_0x02
        else (
            bytes(sensors_obj.raw_body)
            if sensors_obj is not None
            and sensors_obj.raw_body
            and sensors_obj.raw_body[:1] != b"\x10"
            else b""
        )
    )

    payload: dict[str, Any] = {
        "entry": {
            "version": entry.version,
            "data": entry_data,
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "status_degraded": health.status_degraded,
            "sensors_degraded": health.sensors_degraded,
            "repair_issued": health.repair_issued,
            # Frame receive times (#129): how old the 0x01 status values and
            # the MQTT 0x04 values are.
            "last_status_update": _isoformat(
                state.last_status_update if state is not None else None
            ),
            "last_status_source": (
                state.last_status_source if state is not None else None
            ),
            "last_energy_update": _isoformat(
                state.last_energy_update if state is not None else None
            ),
            # MQTT push health (#316): requested/running, link, certificate
            # expiry and the last start failure (error class and code only).
            "push": coordinator.push_diagnostics(),
            # HA-primary poll/push merge state (#345): the energy counter
            # source and its latch, the reused optional subtypes, the 0x04
            # flags after an outage, and the push link state. No identifier.
            "merge": merge_diagnostics(coordinator),
            # The last retained 0x04 frame whose lower counter was ignored
            # (#334): field names and when; None when it never happened.
            "energy_counter_guarded": energy_counter_guard_diagnostics(
                getattr(coordinator, "health_machine", None)
            ),
        },
        "protocol": {
            "resolved_profile": adapter.profile.value,
            # The sn8 that selected the profile and where it came from
            # (``cloud`` field or ``serial`` fallback, #260). Model-level only.
            "resolved_sn8": coordinator.sn8,
            "sn8_source": getattr(coordinator, "sn8_source", "unknown"),
            "matched_variant": adapter.describe_variant(status_obj),
            "atw_0x02_placeholder": (
                adapter.sensors_placeholder(raw_0x02) if raw_0x02 else None
            ),
            "kjrh120l_zone1_capable": coordinator.kjrh120l_zone1_capable,
            "probes": coordinator.capabilities.probes_as_dict(),
            "raw_frames": {
                f"0x{subtype:02x}": _format_hex(body)
                for subtype, body in sorted(raw_frames.items())
            },
            # The merged 0x04 energy state actually applied: the latest valid
            # value per field, except that a counter guarded against a
            # retained replay (#334) can read ffffffff when there was no
            # earlier value (it then keeps the counter in use).
            # raw_frames["0x04"] is the literal last frame.
            "atw_energy_notify_merged": (
                _format_hex(energy_merged) if energy_merged is not None else None
            ),
        },
        "appliance": appliance,
        "status": _serialize_frame(status_obj),
        "sensors": _serialize_frame(sensors_obj),
        "sensors_temperature_scan": _sensors_temperature_scan(scan_source),
        # Counts, codes, dates and the host only: no energy value, serial or token.
        "energy_history": energy_history_diagnostics(
            getattr(coordinator, "energy_sync", None), entry
        ),
    }
    probe_captures = getattr(coordinator, "probe_captures", None)
    if probe_captures:
        payload["probe_captures"] = dict(probe_captures)
    return payload


def energy_counter_guard_diagnostics(machine: Any) -> dict[str, Any] | None:
    """Return the last retained 0x04 counter guard for diagnostics (#334)."""
    guard = getattr(machine, "energy_counter_guard", None)
    if guard is None:
        return None
    fields, at = guard
    return {"fields": list(fields), "at": _isoformat(at)}


def merge_diagnostics(coordinator: ILetComfortCoordinator) -> dict[str, Any]:
    """Return the HA-primary poll/push merge state for diagnostics (#345).

    The machine-owned values come from ``coordinator.merge_snapshot``; the
    push link values (``push_live``, ``push_outage_exceeded``) are coordinator
    properties: the health machine owns the outage (#347), and ``push_live``
    also checks the MQTT link. ``reused_subtypes`` uses the ``raw_frames`` key form.
    """
    merge = coordinator.merge_snapshot
    return {
        "counter_source": merge.counter_source,
        "counter_source_latched": merge.counter_source_latched,
        "counter_source_final": merge.counter_source_final,
        "undecided_polls": merge.undecided_polls,
        "live_energy_seen": merge.live_energy_seen,
        "reused_subtypes": [f"0x{subtype:02x}" for subtype in merge.reused_subtypes],
        "energy_flags_stale": merge.energy_flags_stale,
        "push_live": coordinator.push_live,
        "push_outage_exceeded": coordinator.push_outage_exceeded,
    }

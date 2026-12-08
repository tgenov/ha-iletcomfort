"""ATW (171H120F) optional subtype probe catalogue and overlay chain (#120, #139, #314)."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from ...api import ITSSensors, ITSStatus
from ..probes import OptionalProbe, OverlayContext
from .decode import (
    ATW_ECO_MIN_LEN,
    ATW_ECO_SUBTYPE,
    ATW_ENERGY_NOTIFY_SUBTYPE,
    ATW_HMI_PARAMS_MIN_LEN,
    ATW_HMI_PARAMS_SUBTYPE,
    ATW_SILENT_MIN_LEN,
    ATW_SILENT_SUBTYPE,
    ATW_UNIT_PARAMS_MIN_LEN,
    ATW_UNIT_PARAMS_SUBTYPE,
    _atw_unit_s8,
    _replace_atw_features,
    apply_atw_eco,
    apply_atw_energy_notify,
    apply_atw_hmi_params,
    apply_atw_hmi_sensor_run_hours,
    apply_atw_silent,
    apply_atw_unit_params,
    atw_c3_basic,
    atw_features,
    atw_sensors_are_placeholder,
    mask_atw_unit_params_serial,
    read_atw_unit_counters,
)

# Live 0x10 fields that must be cleared on the counters-only path (reused 0x10
# or phone-app push rebuild) so a stale setup-poll value is never republished
# as a current reading (P2, #366, #372).
_ATW_UNIT_LIVE_STATUS_FIELDS = (
    "comp_frq",
    "comp_running",
    "exv_drg",
    "pressure_h",
    "pressure_l",
    "fan_speed_rpm",
    "comp_current",
    "comp_target_frq",
    "unit_capacity_kw",
    "instant_power_kw",
    "instant_renew_power_kw",
)
_ATW_UNIT_LIVE_SENSOR_FIELDS = (
    "t3_temp",
    "t4_temp",
    "tp_temp",
    "twin_temp",
    "twout_temp",
    "odu_voltage",
    "t1_temp",
    "t2_temp",
    "t2b_temp",
    "suction_temp",
    "dc_current",
    "dc_voltage",
    "tf_temp",
    "water_flow",
)

# Optional subtypes the coordinator probes on ATW units (#120, #139, #188).
_ATW_UNIT_PARAMS_PROBE = OptionalProbe(
    subtype=ATW_UNIT_PARAMS_SUBTYPE,
    label="unit parameters",
    min_len=ATW_UNIT_PARAMS_MIN_LEN,
    sanitize=mask_atw_unit_params_serial,
    query_label="ATW unit_params (0x10)",
    capability="atw_unit_params",
    diagnostics_key="0x10_unit_params",
)
_ATW_HMI_PARAMS_PROBE = OptionalProbe(
    subtype=ATW_HMI_PARAMS_SUBTYPE,
    label="HMI parameters",
    min_len=ATW_HMI_PARAMS_MIN_LEN,
    requires=ATW_UNIT_PARAMS_SUBTYPE,
    query_label="ATW hmi_params (0x0A)",
    capability="atw_hmi_params",
    diagnostics_key="0x0a_hmi_params",
)
_ATW_SILENT_PROBE = OptionalProbe(
    subtype=ATW_SILENT_SUBTYPE,
    label="silent",
    min_len=ATW_SILENT_MIN_LEN,
    query_label="ATW silent (0x05)",
    capability="atw_silent",
    diagnostics_key="0x05_silent",
)
_ATW_ECO_PROBE = OptionalProbe(
    subtype=ATW_ECO_SUBTYPE,
    label="eco",
    min_len=ATW_ECO_MIN_LEN,
    expected_types=(ATW_ECO_SUBTYPE, ATW_SILENT_SUBTYPE),
    query_label="ATW eco (0x07)",
    capability="atw_eco",
    diagnostics_key="0x07_eco",
)

# Every optional subtype the ATW dialect can ask for (#348): the coordinator
# reports a session probe outcome for each one after every poll.
ATW_PROBE_CATALOGUE: tuple[OptionalProbe, ...] = (
    _ATW_UNIT_PARAMS_PROBE,
    _ATW_HMI_PARAMS_PROBE,
    _ATW_SILENT_PROBE,
    _ATW_ECO_PROBE,
)

# A confirmed 0x10 (and its 0x0A run hours) that a poll did not ask for is
# reused from the last poll in HA-primary mode (#314); the overlay then
# applies only its cumulative counters (``OverlayContext.reused_subtypes``).
_ATW_REUSABLE_SUBTYPES = (ATW_UNIT_PARAMS_SUBTYPE, ATW_HMI_PARAMS_SUBTYPE)


def atw_reusable_subtypes(*, regular_polling: bool) -> tuple[int, ...]:
    """Return the ATW subtypes a poll may reuse without asking again (#314, #348).

    Only in HA-primary mode (``regular_polling``): there the reused frame is
    at most one poll interval old and gives only its counters. Phone app
    mode keeps the rule before #314 (no reuse).
    """
    return _ATW_REUSABLE_SUBTYPES if regular_polling else ()


def atw_optional_probes(
    status: ITSStatus, raw_frames: Mapping[int, bytes]
) -> tuple[OptionalProbe, ...]:
    """Return the optional ATW subtypes to query this poll, in order.

    - 0x10 unit parameters only when the 0x02 frame is a non-telemetry
      schedule template (#120), then 0x0A HMI parameters only once this
      poll has a 0x10 frame (fresh or transient fallback).
    - 0x05 Silent and 0x07 ECO only when the status matches the C3 basic
      layout (#139/#188).
    """
    probes: list[OptionalProbe] = []
    if atw_sensors_are_placeholder(raw_frames.get(0x02, b"")):
        probes += (_ATW_UNIT_PARAMS_PROBE, _ATW_HMI_PARAMS_PROBE)
    if atw_c3_basic(status) is not None:
        probes += (_ATW_SILENT_PROBE, _ATW_ECO_PROBE)
    return tuple(probes)


def _apply_atw_unit_counters(unit_body: bytes, status: ITSStatus) -> ITSStatus:
    """Re-apply only the cumulative (TOTAL_INCREASING) counters from a 0x10 frame."""
    total_kwh, total_thermal = read_atw_unit_counters(unit_body)
    updates: dict[str, Any] = {}
    if total_kwh is not None:
        updates["total_kwh"] = total_kwh
    if total_thermal is not None:
        updates["total_thermal_kwh"] = total_thermal
    return dataclasses.replace(status, **updates) if updates else status


def _reconcile_retained_silent(silent_body: bytes, status: ITSStatus) -> ITSStatus:
    """Overlay a retained 0x05 frame, letting the current 0x01 Silent bit win.

    0x01 ``body[3] & 0x02`` carries only binary Silent on/off; the level lives
    in 0x05 (#139). With a 0x05 frame from an earlier poll:

    - 0x01 off: Silent off, level 0; keep ``silent_super_selected`` from
      0x05 (bit 3 is retained by the unit even when Silent is off).
    - 0x01 on and 0x05 on: keep the 0x05 level.
    - 0x01 on but 0x05 off: the level is unknown, so the silent fields are
      cleared and entities fall back to ``c3_basic.silent_mode``.
    """
    overlaid = apply_atw_silent(silent_body, status)
    basic = atw_c3_basic(status)
    silent_mode = atw_features(overlaid).silent_mode
    if basic is None or silent_mode is None:
        # Short (<= 6-byte) 0x05 ECO fallback or an invalid frame.
        return overlaid
    if not basic.silent_mode:
        return _replace_atw_features(overlaid, silent_mode=False, silent_level=0)
    if silent_mode:
        return overlaid
    return _replace_atw_features(
        overlaid,
        silent_mode=None,
        silent_level=None,
        silent_super_selected=None,
    )


def apply_atw_overlays(
    status: ITSStatus,
    sensors: ITSSensors | None,
    raw_frames: Mapping[int, bytes],
    *,
    retained_subtypes: bool,
    energy_notify: bytes | None,
    context: OverlayContext | None = None,
) -> tuple[ITSStatus, ITSSensors | None]:
    """Apply the ATW optional subtype overlay chain (order documented in build_snapshot).

    ``context`` (#314, HA-primary mode; None keeps the rule before #314):

    - ``regular_polling``: a retained 0x10 frame is at most one poll
      interval old, so a push re-applies all of it (compressor, pressures,
      EXV), not only the counters.
    - ``reused_subtypes``: a 0x10 frame that the poll reused without asking
      again gives only its counters, never live telemetry (that would hide
      the fresh 0x02 values). A reused 0x0A gives only its run-hours
      counter, not the run time in minutes.
    - ``counter_source`` (the latched session source): "poll" means the 0x10
      counters, and the 0x04 frame sets only its flags (and t4 only when the
      0x10 t4 is absent). "push" means the 0x04 counters, and 0x10 sets no
      counters. "undecided" means no counters from 0x04. One source per unit
      and session, so a TOTAL_INCREASING counter never alternates between
      two sources (a false meter reset in HA statistics).
    """
    ctx = context or OverlayContext()
    source = ctx.counter_source
    apply_unit_counters = source != "push"
    unit_body = raw_frames.get(ATW_UNIT_PARAMS_SUBTYPE)
    if unit_body is not None:
        counters_only = ATW_UNIT_PARAMS_SUBTYPE in ctx.reused_subtypes or (
            retained_subtypes and not ctx.regular_polling
        )
        if counters_only:
            if apply_unit_counters:
                status = _apply_atw_unit_counters(unit_body, status)
            cleared: dict[str, Any] = dict.fromkeys(_ATW_UNIT_LIVE_STATUS_FIELDS)
            status = dataclasses.replace(status, **cleared)
            if sensors is not None:
                if sensors.raw_body[:1] == bytes((ATW_UNIT_PARAMS_SUBTYPE,)):
                    cleared_sensors: dict[str, Any] = dict.fromkeys(
                        _ATW_UNIT_LIVE_SENSOR_FIELDS
                    )
                    sensors = dataclasses.replace(sensors, **cleared_sensors)
                elif sensors.suction_temp is not None:
                    sensors = dataclasses.replace(sensors, suction_temp=None)
        elif sensors is not None:
            status, sensors = apply_atw_unit_params(
                unit_body, status, sensors, apply_counters=apply_unit_counters
            )
        else:
            status, _ = apply_atw_unit_params(
                unit_body, status, ITSSensors(), apply_counters=apply_unit_counters
            )
    hmi_body = raw_frames.get(ATW_HMI_PARAMS_SUBTYPE)
    if hmi_body is not None:
        hmi_live = ATW_HMI_PARAMS_SUBTYPE not in ctx.reused_subtypes and not (
            retained_subtypes and not ctx.regular_polling
        )
        status = apply_atw_hmi_params(hmi_body, status, live=hmi_live)
        if sensors is not None:
            sensors = apply_atw_hmi_sensor_run_hours(hmi_body, sensors)
    if atw_c3_basic(status) is not None:
        silent_body = raw_frames.get(ATW_SILENT_SUBTYPE)
        if silent_body is not None:
            status = (
                _reconcile_retained_silent(silent_body, status)
                if retained_subtypes
                else apply_atw_silent(silent_body, status)
            )
        eco_body = raw_frames.get(ATW_ECO_SUBTYPE)
        if eco_body is not None:
            status = apply_atw_eco(eco_body, status)
    energy_body = (
        energy_notify
        if energy_notify is not None
        else raw_frames.get(ATW_ENERGY_NOTIFY_SUBTYPE)
    )
    if energy_body is not None:
        status, sensors = apply_atw_energy_notify(
            energy_body,
            status,
            sensors,
            apply_counters=source in (None, "push"),
            # On the "poll" source the 0x10 t4 wins; when that frame has no
            # t4 (0x7F), each live 0x04 frame updates t4 between polls.
            apply_outdoor=source != "poll"
            or unit_body is None
            or _atw_unit_s8(unit_body[8]) is None,
        )
    if ctx.energy_flags_stale:
        # After a long MQTT outage the flags may have changed unseen (#315):
        # unknown until the next *live* 0x04 frame (the unit sends one only
        # when a flag changes, so this can take hours, by design). Counters
        # and t4 keep their value.
        status = dataclasses.replace(status, ibh_running=None)
        status = _replace_atw_features(
            status, operation_flags=None, dhw_active=None, tbh_running=None
        )
    return status, sensors

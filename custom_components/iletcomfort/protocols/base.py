"""ProtocolAdapter interface and normalized HeatPumpState domain model (#110, #172, #192)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from ..api import ITSSensors, ITSStatus
from ..c3_basic import C3BasicStatus
from ..commands import HeatPumpCommand
from .atw import atw_features, atw_heating_active
from .kjrh120l import (
    KJRH120L_RUN_MODE_AUTO,
    KJRH120L_RUN_MODE_COOL,
    KJRH120L_RUN_MODE_HEAT,
    kjrh120l_dhw_range,
    kjrh120l_status,
    kjrh120l_zone1_range,
)
from .probes import CounterSource, OptionalProbe, OverlayContext, ProbeOutcome
from .push_energy import PushEnergyRules
from .profile import ModelProfile
from .read import ReadPlan
from .views import ClimateView, EntityCapabilities, ViewContext, status_active_setpoint
from .write import WriteContext, WritePlan


def profile_climate_temp_bounds(
    profile: ModelProfile, set_mode: int | None
) -> tuple[float, float]:
    """Return ``(min_temp, max_temp)`` for ``profile`` and SET ``set_mode``."""
    from . import get_adapter

    return get_adapter(profile).climate_temp_bounds(None, set_mode)


@dataclass(frozen=True)
class HeatPumpState:
    """Normalized, profile-agnostic snapshot of a heat pump poll cycle.

    This is ``coordinator.data``. Entities read only the domain-named
    properties below, never the protocol-internal ``status`` / ``sensors``
    (``ITSStatus`` / ``ITSSensors``) wire fields. A property returns ``None``
    when the dialect did not decode the value (unknown), which is distinct
    from a decoded zero/off. Model-specific routing lives here (data-driven)
    or in the selected ``ProtocolAdapter`` (#110, #111).
    """

    profile: ModelProfile
    variant: str
    status: ITSStatus
    sensors: ITSSensors | None = None
    raw_frames: dict[int, bytes] = field(default_factory=dict)
    # Receive times stamped by the acquisition state machine, not by the pure
    # decoders (#129). None until a frame of that kind arrives.
    status_received_at: datetime | None = None
    status_source: str | None = None  # "poll" or "push"
    energy_received_at: datetime | None = None
    # Live kW readings from the vendor cloud ``getEnergyLatest`` endpoint (#412).
    cloud_instant_power_kw: float | None = None
    cloud_thermal_power_kw: float | None = None
    cloud_renew_power_kw: float | None = None

    # -- data age -------------------------------------------------------------

    @property
    def last_status_update(self) -> datetime | None:
        """When the last 0x01 status frame arrived (tank, setpoints, fault)."""
        return self.status_received_at

    @property
    def last_status_source(self) -> str | None:
        """How the last 0x01 status frame arrived: ``poll`` or ``push``."""
        return self.status_source

    @property
    def last_energy_update(self) -> datetime | None:
        """When the last MQTT 0x04 frame arrived (energy, IBH, DHW Active)."""
        return self.energy_received_at

    # -- frame evidence -------------------------------------------------------

    @property
    def has_atw_0x10(self) -> bool:
        """Return True when live ATW subtype 0x10 telemetry populated this state."""
        return 0x10 in self.raw_frames

    @property
    def _has_extended_telemetry(self) -> bool:
        """ATW 0x10 or a dialect that polls extended telemetry populated this state."""
        if self.has_atw_0x10:
            return True
        from . import get_adapter

        return get_adapter(self.profile).polls_extended_telemetry

    @property
    def _has_energy_frame(self) -> bool:
        """ATW 0x10, MQTT 0x04 or polled extended energy telemetry populated this state."""
        return self._has_extended_telemetry or 0x04 in self.raw_frames

    # -- temperatures ---------------------------------------------------------

    @property
    def water_inlet_temp(self) -> float | None:
        """Water inlet temperature in °C."""
        return self.sensors.twin_temp if self.sensors is not None else None

    @property
    def water_outlet_temp(self) -> float | None:
        """Water outlet temperature in °C."""
        return self.sensors.twout_temp if self.sensors is not None else None

    @property
    def dhw_tank_temp(self) -> float | None:
        """Domestic hot water tank temperature in °C (dialect-routed to th_temp)."""
        return self.sensors.th_temp if self.sensors is not None else None

    @property
    def outdoor_temp(self) -> float | None:
        """Outdoor ambient temperature in °C."""
        if self.sensors is not None and self.sensors.t4_temp is not None:
            return self.sensors.t4_temp
        return kjrh120l_status(self.status).outdoor_temp

    @property
    def condenser_temp(self) -> float | None:
        """Condenser (T3) temperature in °C."""
        return self.sensors.t3_temp if self.sensors is not None else None

    @property
    def evaporator_temp(self) -> float | None:
        """Evaporator (T2) temperature in °C."""
        return self.sensors.t2_temp if self.sensors is not None else None

    @property
    def refrigerant_temp(self) -> float | None:
        """Refrigerant (TF) temperature in °C."""
        return self.sensors.tf_temp if self.sensors is not None else None

    @property
    def plate_hx_temp(self) -> float | None:
        """Plate heat exchanger (TP) temperature in °C."""
        return self.sensors.tp_temp if self.sensors is not None else None

    @property
    def climate_current_temperature(self) -> float | None:
        """Return dialect-aware climate current temperature (#110, #192)."""
        from . import get_adapter

        return get_adapter(self.profile).climate_current_temperature(self.sensors)

    # -- compressor, energy, refrigerant circuit -------------------------------

    @property
    def compressor_running(self) -> bool | None:
        """Whether the compressor runs; None when the dialect has no signal."""
        return self.status.comp_running

    @property
    def compressor_frequency(self) -> int | None:
        """Compressor frequency in Hz; None when not decoded."""
        return self.status.comp_frq

    @property
    def total_energy_kwh(self) -> float | None:
        """Cumulative electrical energy in kWh; None (never 0) when not decoded."""
        return self.status.total_kwh

    @property
    def total_thermal_energy_kwh(self) -> int | None:
        """Cumulative thermal energy in kWh from ATW 0x10 / MQTT 0x04 / energy pages only."""
        if not self._has_energy_frame:
            return None
        return self.status.total_thermal_kwh

    @property
    def compressor_run_hours(self) -> int | None:
        """Cumulative compressor run hours; None (never 0) when not decoded."""
        return self.status.comp_total_run_hours

    @property
    def high_pressure(self) -> int | None:
        """Refrigerant high pressure (raw device units); None when not decoded."""
        return self.status.pressure_h

    @property
    def low_pressure(self) -> int | None:
        """Refrigerant low pressure (raw device units); None when not decoded."""
        return self.status.pressure_l

    @property
    def exv_opening(self) -> int | None:
        """Electronic expansion valve opening (steps), from extended telemetry only."""
        if not self._has_extended_telemetry:
            return None
        return self.status.exv_drg

    @property
    def heat_pump_capacity_kw(self) -> float | None:
        """Current heat pump capacity in kW (controller "HEAT PUMP CAPACITY")."""
        if not self._has_extended_telemetry:
            return None
        return self.status.unit_capacity_kw

    @property
    def instant_power_kw(self) -> float | None:
        """Instantaneous electrical power in kW (device 0x10 or cloud getEnergyLatest)."""
        if self._has_extended_telemetry and self.status.instant_power_kw is not None:
            return self.status.instant_power_kw
        return self.cloud_instant_power_kw

    @property
    def instant_renew_power_kw(self) -> float | None:
        """Instantaneous renewable/ambient power in kW (device 0x10 or cloud getEnergyLatest)."""
        if self._has_extended_telemetry and self.status.instant_renew_power_kw is not None:
            return self.status.instant_renew_power_kw
        return self.cloud_renew_power_kw

    @property
    def instant_thermal_power_kw(self) -> float | None:
        """Instantaneous total thermal output power in kW (cloud getEnergyLatest, #412)."""
        return self.cloud_thermal_power_kw

    @property
    def compressor_target_frequency(self) -> int | None:
        """Compressor target frequency in Hz (controller "IDU TARGET FREQUENCY")."""
        if not self._has_extended_telemetry:
            return None
        return self.status.comp_target_frq

    @property
    def compressor_current(self) -> int | None:
        """Compressor current in A (controller "COMP. CURRENT")."""
        if not self._has_extended_telemetry:
            return None
        return self.status.comp_current

    @property
    def fan_speed_rpm(self) -> int | None:
        """Outdoor fan speed in rpm (controller "FAN SPEED")."""
        if not self._has_extended_telemetry:
            return None
        return self.status.fan_speed_rpm

    @property
    def compressor_run_minutes(self) -> int | None:
        """Compressor run time in minutes (controller "COMP. RUN TIME").

        A run timer of unknown reset behaviour, not a lifetime counter.
        """
        if not self._has_extended_telemetry:
            return None
        return self.status.comp_run_minutes

    @property
    def suction_temp(self) -> float | None:
        """Compressor suction (Th) temperature in °C."""
        if not self._has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.suction_temp

    @property
    def buffer_tank_temp(self) -> float | None:
        """Buffer tank (TBt) temperature in °C (KJRH-120L2 0x2F10 body[137..138], #272)."""
        if not self._has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.buffer_tank_temp

    @property
    def water_flow_m3h(self) -> float | None:
        """Water flow in m³/h, from extended telemetry only."""
        if not self._has_extended_telemetry or self.sensors is None:
            return None
        flow = self.sensors.water_flow
        return round(flow / 100.0, 2) if flow is not None else None

    @property
    def dc_bus_voltage(self) -> int | None:
        """Inverter DC bus voltage in V, from extended telemetry only."""
        if not self._has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.dc_voltage

    @property
    def dc_current(self) -> int | None:
        """Inverter DC current in A, from extended telemetry only."""
        if not self._has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.dc_current

    @property
    def odu_voltage(self) -> int | None:
        """Outdoor unit supply voltage in V."""
        return self.sensors.odu_voltage if self.sensors is not None else None

    @property
    def odu_current(self) -> float | None:
        """Outdoor unit current in A."""
        return self.sensors.odu_current if self.sensors is not None else None

    @property
    def odu_firmware_version(self) -> str | None:
        """Outdoor unit firmware version string, None when not reported."""
        if self.sensors is None:
            return None
        return self.sensors.odu_version or None

    # -- faults and auxiliary heaters ------------------------------------------

    @property
    def error_code(self) -> int | None:
        """Vendor numeric error code (0 = no fault, None = unknown, #319)."""
        return self.status.error_code

    @property
    def has_error(self) -> bool | None:
        """Whether the unit reports a fault (None = unknown, #319)."""
        code = self.status.error_code
        if code is None:
            return None
        return code != 0

    @property
    def ibh_running(self) -> bool | None:
        """Whether the internal backup heater runs (None = unknown).

        On ATW (171H120F) only the MQTT 0x04 push carries it (#129).
        """
        return self.status.ibh_running

    @property
    def dhw_active(self) -> bool | None:
        """Whether the unit heats domestic hot water now (None = unknown).

        From the ATW MQTT 0x04 push status byte (#129). This is the actual
        operation, not the DHW power setting.
        """
        return atw_features(self.status).dhw_active

    @property
    def heating_active(self) -> bool | None:
        """Whether the unit is in heating operation now (None = unknown).

        From the ATW MQTT 0x04 push status byte, bit 0x01 (#129). It is not
        Zone-1 power and not proven to be the compressor: never use it for
        ``compressor_running`` or the climate action (AGENTS.md "Principles").
        """
        return atw_heating_active(atw_features(self.status))

    # -- operating modes --------------------------------------------------------

    @property
    def operating_mode(self) -> int:
        """Status-frame operating mode (0 off, 1 heat, 2 cool, 3 auto, 4 water pump)."""
        return self.status.mode

    @property
    def active_setpoint(self) -> float:
        """Setpoint of the active mode in °C (falls back to the direct target byte)."""
        return status_active_setpoint(self.status)

    @property
    def boost_enabled(self) -> bool:
        """Whether legacy boost (ctrl_flag 2) is active."""
        return self.sensors is not None and self.sensors.ctrl_flag == 2

    @property
    def reported_silent_level(self) -> int | None:
        """Silent level from a dedicated silent frame (ATW 0x05), else None.

        0 = off, 1 = Level 1, 2 = Level 2 (Super Silent).
        """
        return atw_features(self.status).silent_level

    @property
    def silent_level(self) -> int:
        """Effective silent level: 0 = off, 1 = Level 1, 2 = Level 2.

        ATW 0x05 level first, then the C3 basic binary Silent flag (Level 1),
        then the legacy ctrl_flag/mute_level pair.
        """
        silent_level = atw_features(self.status).silent_level
        if silent_level is not None:
            return silent_level
        basic = self.atw_c3_basic
        if basic is not None:
            return 1 if basic.silent_mode else 0
        if self.sensors is None or self.sensors.ctrl_flag != 1:
            return 0
        # mute_level: 0 = Level 1, 1 = Level 2
        return 2 if self.sensors.mute_level == 1 else 1

    @property
    def silent_enabled(self) -> bool | None:
        """Whether silent mode is on (KJRH-120L body[21], ATW 0x05, C3 basic, legacy)."""
        kjrh_silent = kjrh120l_status(self.status).silent
        if kjrh_silent is not None:
            return kjrh_silent
        silent_mode = atw_features(self.status).silent_mode
        if silent_mode is not None:
            return silent_mode
        basic = self.atw_c3_basic
        if basic is not None:
            return basic.silent_mode
        if self.sensors is None:
            return None
        from . import get_adapter

        # The KJRH-120L does not decode ctrl_flag: a body without body[21],
        # also one too short to decode at all, is unknown, not off.
        if not get_adapter(self.profile).legacy_silent_flag:
            return None
        return self.sensors.ctrl_flag == 1

    @property
    def super_silent_selected(self) -> bool | None:
        """Whether the KJRH-120L Silent level is Super silent (0x05 field 0x3b)."""
        return kjrh120l_status(self.status).super_silent

    @property
    def eco_enabled(self) -> bool | None:
        """Whether ECO is on (ATW 0x07/0x05, else C3 basic flag); None if unknown."""
        eco_mode = atw_features(self.status).eco_mode
        if eco_mode is not None:
            return eco_mode
        basic = self.atw_c3_basic
        return basic.eco_mode if basic is not None else None

    # -- zones and domestic hot water ---------------------------------------------

    @property
    def zone1_power(self) -> bool | None:
        """Whether Zone 1 is switched on; None when the dialect does not report it."""
        zone1_power = kjrh120l_status(self.status).zone1_power
        if zone1_power is not None:
            return zone1_power
        basic = self.atw_c3_basic
        return basic.zone1_power if basic is not None else None

    @property
    def zone1_run_mode(self) -> str | None:
        """Zone 1 run mode ``"heat"`` / ``"cool"`` / ``"auto"``; None for other codes."""
        run_mode = kjrh120l_status(self.status).run_mode
        if run_mode == KJRH120L_RUN_MODE_HEAT:
            return "heat"
        if run_mode == KJRH120L_RUN_MODE_COOL:
            return "cool"
        if run_mode == KJRH120L_RUN_MODE_AUTO:
            return "auto"
        return None

    @property
    def zone1_target_temp(self) -> float | None:
        """Zone 1 target in °C (KJRH-120L body[12], else the C3 basic target)."""
        zone1_setpoint = kjrh120l_status(self.status).zone1_setpoint
        if zone1_setpoint is not None:
            return zone1_setpoint
        basic = self.atw_c3_basic
        if basic is None:
            return None
        return float(basic.zone1_target) if basic.zone1_water_temp else basic.room_target

    @property
    def zone1_water_target(self) -> float | None:
        """C3 basic Zone 1 water target (body[6]) in °C, whatever the control mode."""
        basic = self.atw_c3_basic
        return float(basic.zone1_target) if basic is not None else None

    @property
    def room_target(self) -> float | None:
        """C3 basic Zone 1 room target (body[9] / 2) in °C, whatever the control mode."""
        basic = self.atw_c3_basic
        return basic.room_target if basic is not None else None

    @property
    def zone1_temp_mode(self) -> str | None:
        """C3 basic Zone 1 control field: ``"water"`` or ``"room"``; None if not C3."""
        basic = self.atw_c3_basic
        if basic is None:
            return None
        return "water" if basic.zone1_water_temp else "room"

    @property
    def zone2_water_target(self) -> float | None:
        """C3 basic Zone 2 water target in °C; None when not C3 basic."""
        basic = self.atw_c3_basic
        return float(basic.zone2_target) if basic is not None else None

    @property
    def zone1_target_range(self) -> tuple[int, int] | None:
        """Device-reported Zone 1 ``(min, max)`` for the current run mode, if valid."""
        return kjrh120l_zone1_range(self.status)

    @property
    def zone1_curve_enabled(self) -> bool | None:
        """Whether the Zone 1 weather curve is on (KJRH-120L body[16], else C3 basic)."""
        zone1_curve = kjrh120l_status(self.status).zone1_curve
        if zone1_curve is not None:
            return zone1_curve
        basic = self.atw_c3_basic
        return basic.zone1_curve if basic is not None else None

    @property
    def zone2_curve_enabled(self) -> bool | None:
        """Whether the Zone 2 weather curve is on (C3 basic)."""
        basic = self.atw_c3_basic
        return basic.zone2_curve if basic is not None else None

    @property
    def dhw_power(self) -> bool | None:
        """Whether DHW heating is switched on; None when not reported."""
        dhw_power = kjrh120l_status(self.status).dhw_power
        if dhw_power is not None:
            return dhw_power
        basic = self.atw_c3_basic
        return basic.dhw_power if basic is not None else None

    @property
    def fast_dhw_enabled(self) -> bool | None:
        """Whether Fast DHW is on (KJRH-120L body[19], else C3 basic)."""
        fast_dhw = kjrh120l_status(self.status).fast_dhw
        if fast_dhw is not None:
            return fast_dhw
        basic = self.atw_c3_basic
        return basic.fast_dhw if basic is not None else None

    @property
    def tbh_enabled(self) -> bool | None:
        """Whether the KJRH-120L tank backup heater (TBH) is switched on (body[18])."""
        return kjrh120l_status(self.status).tbh

    @property
    def dhw_target_temp(self) -> float | None:
        """DHW target in °C (dialect-routed); None when not reported."""
        from . import get_adapter

        return get_adapter(self.profile).dhw_target_temp(self.status)

    @property
    def dhw_target_range(self) -> tuple[float, float] | None:
        """Device-reported DHW ``(min, max)``, ignoring zeroed or inverted limits."""
        kjrh = kjrh120l_dhw_range(self.status)
        if kjrh is not None:
            return float(kjrh[0]), float(kjrh[1])
        from .atw import atw_dhw_target_range

        return atw_dhw_target_range(self.atw_c3_basic)

    # -- dialect helpers (climate regime logic, #192) ---------------------------

    @property
    def atw_c3_basic(self) -> C3BasicStatus | None:
        """Return the C3 basic status when supported by this dialect, else None."""
        from . import get_adapter

        return get_adapter(self.profile).c3_basic(self.status)

    def is_kjrh120l_dual(self, zone1_latched: bool) -> bool:
        """Return whether this unit is the dual Zone-1 + DHW KJRH-120L variant."""
        from . import get_adapter

        return get_adapter(self.profile).is_kjrh120l_dual(self.status, zone1_latched)

    def climate_temp_bounds(self, set_mode: int | None) -> tuple[float, float]:
        """Return ``(min_temp, max_temp)`` for the climate entity (#110)."""
        from . import get_adapter

        return get_adapter(self.profile).climate_temp_bounds(self.status, set_mode)


class ProtocolAdapter(Protocol):
    """Per-family protocol dialect contract (#110)."""

    profile: ModelProfile
    # Whether the device publishes 0x01 status pushes on a fixed cadence while
    # idle. Only then can silence on a live MQTT link mean the data is stale.
    periodic_status_push: bool
    # What an unsolicited MQTT energy frame means for this dialect (#348):
    # its subtype, the merge and the retained-frame counter guard. None when
    # the dialect does not overlay a push energy frame
    # (``apply_overlays(energy_notify=...)``, #358); the health machine keeps
    # the frames in an ``EnergyLedger``.
    push_energy: PushEnergyRules | None
    # Whether an MQTT 0x01 status push is decoded and published. False keeps
    # the polled state when the dialect does not use the 0x01 layout.
    accepts_status_push: bool
    # Whether each poll reads extended telemetry outside ATW 0x10 (EXV, water
    # flow, DC bus, thermal energy), so HeatPumpState may publish those values.
    polls_extended_telemetry: bool
    # Whether the options flow offers the opt-in C3 basic control.
    offers_c3_basic_control: bool
    # Whether HA-primary mode may also run the MQTT push listener next to
    # polling (#312). Only dialects with merge rules for poll + push set it.
    supports_primary_push: bool
    # Whether a Zone-1 observation is latched in the config entry (once seen,
    # kept across Zone-1-off frames and restarts) and honoured afterwards.
    latches_zone1_capability: bool
    # Whether the legacy ITS sensors ctrl_flag may stand for Silent on/off
    # when no other frame reports it. False where that byte is not decoded,
    # so Silent reads unknown instead of a false "off".
    legacy_silent_flag: bool
    # Every optional subtype probe this dialect can return from
    # ``optional_probes`` (#348). The coordinator reports the session outcome
    # of each one after every poll (``counter_source_candidate``), also when
    # this poll did not ask for it. Empty when the dialect has no probes.
    probe_catalogue: tuple[OptionalProbe, ...]

    def build_query(self, subtype: int) -> str:
        """Build the wire hex query command for ``subtype``."""

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        """Return the declarative, sans-I/O read plan for device status."""

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        """Return the declarative, sans-I/O read plan for device sensors."""

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        """Return the profile-canonical ITSStatus for ``status``."""

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        """Return the profile-canonical ITSSensors for ``sensors``."""

    def describe_variant(self, status: ITSStatus | None) -> str:
        """Return the structural variant label for diagnostics."""

    def sensors_placeholder(self, raw_0x02: bytes) -> bool | None:
        """Whether a 0x02 frame is a non-telemetry placeholder; None if not detected."""

    def observed_zone1(self, status: ITSStatus) -> bool:
        """Whether ``status`` shows a Zone 1 worth latching (see latches_zone1_capability)."""

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        """Optional subtypes to query this poll, in order (pure, #110).

        ``status`` is this poll's dialect-decoded status and ``raw_frames``
        the 0x01/0x02 frames collected so far. ``zone1_latched`` is the
        coordinator's latched Zone 1 observation (``latches_zone1_capability``),
        the same gate as the Zone 1 entities.
        """

    def reusable_subtypes(self, *, regular_polling: bool) -> tuple[int, ...]:
        """Subtypes a poll may reuse from the last poll without asking (#314, #348).

        A subtype from ``probe_catalogue`` whose probe is confirmed for the
        session, that this poll did not fetch, is re-added from the last
        valid reply and reported in ``OverlayContext.reused_subtypes`` (the
        overlay then applies only its cumulative counters). In the order
        returned. ``regular_polling`` is True in HA-primary mode. Empty when
        the dialect reuses nothing.
        """

    def apply_overlays(
        self,
        status: ITSStatus,
        sensors: ITSSensors | None,
        raw_frames: Mapping[int, bytes],
        *,
        retained_subtypes: bool,
        energy_notify: bytes | None,
        context: OverlayContext | None = None,
    ) -> tuple[ITSStatus, ITSSensors | None]:
        """Overlay this dialect's optional subtype frames (see ``build_snapshot``)."""


    def counter_source_candidate(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSource | None:
        """Propose this poll's energy counter source (#314); None: no rule.

        Called in HA-primary mode after each poll. The health machine latches
        the result for the session (``AcquisitionHealthStateMachine``), so the
        source of a TOTAL_INCREASING counter never alternates.
        """

    def counter_source_final(self, probe_outcomes: Mapping[int, ProbeOutcome]) -> bool:
        """Return True when this poll's candidate can no longer change (#344).

        The health machine then latches it at once. A "push" candidate that is
        not final latches only once a live push energy frame arrived.
        """

    def climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        """Return the dialect-appropriate climate current temperature."""

    def climate_temp_bounds(
        self, status: ITSStatus | None, set_mode: int | None
    ) -> tuple[float, float]:
        """Return ``(min_temp, max_temp)`` for the climate entity."""

    def is_kjrh120l_dual(
        self, status: ITSStatus | None, zone1_latched: bool
    ) -> bool:
        """Return whether this device is a dual Zone-1 + DHW KJRH-120L unit."""

    def c3_basic(self, status: ITSStatus | None) -> C3BasicStatus | None:
        """Return the C3 basic status when supported by this dialect, else None."""

    def dhw_target_temp(self, status: ITSStatus) -> float | None:
        """Return the DHW target in °C as this dialect reports it, else None."""

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        """Project which optional entities exist / may appear (pure, #192)."""

    def climate_view(self, status: ITSStatus | None, ctx: ViewContext) -> ClimateView:
        """Project the main (Zone 1 / DHW) climate entity (pure, #192)."""

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        """Project the Zone-2 climate entity (pure, #192)."""

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        """Plan ``command`` as a wire write for this dialect (pure, no I/O, #113).

        Returns a static ``WritePlan`` or a read-modify-write plan naming the
        fresh query to run immediately before encoding. Raises ``WriteRefused``
        (surfaced verbatim) for HA-side gating refusals, and ``ApiError`` /
        ``ValueError`` when the command is outside this dialect's validated
        write envelope.
        """

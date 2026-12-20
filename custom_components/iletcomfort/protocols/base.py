"""ProtocolAdapter interface and normalized HeatPumpState domain model (#110, #172, #192)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from ..commands import HeatPumpCommand
from .codecs import build_c3_query
from .its import QUERY_TO_SET_MODE, ITSSensors, ITSStatus
from .probes import (
    CounterSourceDecision,
    OptionalProbe,
    OverlayContext,
    ProbeOutcome,
)
from .profile import ModelProfile
from .push_energy import PushEnergyRules
from .read import ReadPlan, c3_sensors_read_plan, c3_status_read_plan
from .views import (
    NO_ZONE2_VIEW,
    ClimateView,
    EntityCapabilities,
    ViewContext,
    status_active_setpoint,
)
from .write import WriteContext, WritePlan


@dataclass(frozen=True)
class DialectStateView:
    """Dialect-owned state projection consumed by :class:`HeatPumpState`.

    Each :class:`ProtocolAdapter` builds this once in ``project_state(status,
    sensors)`` during snapshot construction, keeping ``HeatPumpState``
    genuinely profile-agnostic with zero imports of concrete dialect modules.
    """

    climate_current_temperature: float | None = None
    dhw_active: bool | None = None
    heating_active: bool | None = None
    tbh_running: bool | None = None
    outdoor_temp: float | None = None
    reported_silent_level: int | None = None
    silent_level: int = 0
    silent_enabled: bool | None = None
    super_silent_selected: bool | None = None
    eco_enabled: bool | None = None
    boost_enabled: bool | None = None
    zone1_power: bool | None = None
    zone1_run_mode: str | None = None
    zone1_target_temp: float | None = None
    zone1_water_target: float | None = None
    room_target: float | None = None
    zone1_temp_mode: str | None = None
    zone2_water_target: float | None = None
    zone1_target_range: tuple[int, int] | None = None
    zone1_curve_enabled: bool | None = None
    zone2_curve_enabled: bool | None = None
    dhw_power: bool | None = None
    fast_dhw_enabled: bool | None = None
    tbh_enabled: bool | None = None
    dhw_target_temp: float | None = None
    dhw_target_range: tuple[float, float] | None = None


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
    # Pre-projected dialect state and telemetry flags, populated once during
    # snapshot construction (``build_snapshot``) so HeatPumpState never does
    # lazy adapter lookups or dialect-specific frame checks.
    dialect_view: DialectStateView = field(default_factory=DialectStateView)
    has_extended_telemetry: bool = False
    has_energy_frame: bool = False
    # Receive times stamped by the acquisition state machine, not by the pure
    # decoders (#129). None until a frame of that kind arrives.
    status_received_at: datetime | None = None
    status_source: str | None = None  # "poll" or "push"
    energy_received_at: datetime | None = None
    # Live kW readings from the vendor cloud ``getEnergyLatest`` endpoint (#412).
    cloud_instant_power_kw: float | None = None
    cloud_thermal_power_kw: float | None = None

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
        return self.dialect_view.outdoor_temp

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
        return self.dialect_view.climate_current_temperature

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
        if not self.has_energy_frame:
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
        if not self.has_extended_telemetry:
            return None
        return self.status.exv_drg

    @property
    def heat_pump_capacity_kw(self) -> float | None:
        """Current heat pump capacity in kW (controller "HEAT PUMP CAPACITY")."""
        if not self.has_extended_telemetry:
            return None
        return self.status.unit_capacity_kw

    @property
    def instant_power_kw(self) -> float | None:
        """Instantaneous electrical power in kW (device 0x10 or cloud getEnergyLatest)."""
        if self.has_extended_telemetry and self.status.instant_power_kw is not None:
            return self.status.instant_power_kw
        return self.cloud_instant_power_kw

    @property
    def instant_renew_power_kw(self) -> float | None:
        """Instantaneous renewable/ambient power in kW (ATW 0x10 body[85..86] / 100)."""
        if not self.has_extended_telemetry:
            return None
        return self.status.instant_renew_power_kw

    @property
    def instant_thermal_power_kw(self) -> float | None:
        """Instantaneous total thermal output power in kW (cloud getEnergyLatest, #412)."""
        return self.cloud_thermal_power_kw

    @property
    def compressor_target_frequency(self) -> int | None:
        """Compressor target frequency in Hz (controller "IDU TARGET FREQUENCY")."""
        if not self.has_extended_telemetry:
            return None
        return self.status.comp_target_frq

    @property
    def compressor_current(self) -> int | None:
        """Compressor current in A (controller "COMP. CURRENT")."""
        if not self.has_extended_telemetry:
            return None
        return self.status.comp_current

    @property
    def fan_speed_rpm(self) -> int | None:
        """Outdoor fan speed in rpm (controller "FAN SPEED")."""
        if not self.has_extended_telemetry:
            return None
        return self.status.fan_speed_rpm

    @property
    def compressor_run_minutes(self) -> int | None:
        """Compressor run time in minutes (controller "COMP. RUN TIME").

        A run timer of unknown reset behaviour, not a lifetime counter.
        """
        if not self.has_extended_telemetry:
            return None
        return self.status.comp_run_minutes

    @property
    def suction_temp(self) -> float | None:
        """Compressor suction (Th) temperature in °C."""
        if not self.has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.suction_temp

    @property
    def buffer_tank_temp(self) -> float | None:
        """Buffer tank (TBt) temperature in °C (KJRH-120L2 0x2F10 body[137..138], #272)."""
        if not self.has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.buffer_tank_temp

    @property
    def water_flow_m3h(self) -> float | None:
        """Water flow in m³/h, from extended telemetry only."""
        if not self.has_extended_telemetry or self.sensors is None:
            return None
        flow = self.sensors.water_flow
        return round(flow / 100.0, 2) if flow is not None else None

    @property
    def dc_bus_voltage(self) -> int | None:
        """Inverter DC bus voltage in V, from extended telemetry only."""
        if not self.has_extended_telemetry or self.sensors is None:
            return None
        return self.sensors.dc_voltage

    @property
    def dc_current(self) -> int | None:
        """Inverter DC current in A, from extended telemetry only."""
        if not self.has_extended_telemetry or self.sensors is None:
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
        return self.dialect_view.dhw_active

    @property
    def heating_active(self) -> bool | None:
        """Whether the unit is in heating operation now (None = unknown).

        From the ATW MQTT 0x04 push status byte, bit 0x01 (#129). It is not
        Zone-1 power and not proven to be the compressor: never use it for
        ``compressor_running`` or the climate action (AGENTS.md "Principles").
        """
        return self.dialect_view.heating_active

    @property
    def tbh_running(self) -> bool | None:
        """Whether the tank backup heater is running now (None = unknown).

        From the ATW MQTT 0x04 push status byte, bit 0x08 (#190, confirmed on
        one 171H120F unit). Diagnostic only; never feeds ``compressor_running``
        or the climate action (AGENTS.md "Principles", P1/P6).
        """
        return self.dialect_view.tbh_running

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
        """Whether boost is active (dialect projection, else legacy ctrl_flag 2)."""
        if self.dialect_view.boost_enabled is not None:
            return self.dialect_view.boost_enabled
        return self.sensors is not None and self.sensors.ctrl_flag == 2

    @property
    def reported_silent_level(self) -> int | None:
        """Silent level from a dedicated silent frame (ATW 0x05), else None.

        0 = off, 1 = Level 1, 2 = Level 2 (Super Silent).
        """
        return self.dialect_view.reported_silent_level

    @property
    def silent_level(self) -> int:
        """Effective silent level: 0 = off, 1 = Level 1, 2 = Level 2.

        ATW 0x05 level first, then the C3 basic binary Silent flag (Level 1),
        then the legacy ctrl_flag/mute_level pair.
        """
        return self.dialect_view.silent_level

    @property
    def silent_enabled(self) -> bool | None:
        """Whether silent mode is on (KJRH-120L body[21], ATW 0x05, C3 basic, legacy)."""
        return self.dialect_view.silent_enabled

    @property
    def super_silent_selected(self) -> bool | None:
        """Whether the KJRH-120L Silent level is Super silent (0x05 field 0x3b)."""
        return self.dialect_view.super_silent_selected

    @property
    def eco_enabled(self) -> bool | None:
        """Whether ECO is on (ATW 0x07/0x05, else C3 basic flag); None if unknown."""
        return self.dialect_view.eco_enabled

    # -- zones and domestic hot water ---------------------------------------------

    @property
    def zone1_power(self) -> bool | None:
        """Whether Zone 1 is switched on; None when the dialect does not report it."""
        return self.dialect_view.zone1_power

    @property
    def zone1_run_mode(self) -> str | None:
        """Zone 1 run mode ``"heat"`` / ``"cool"`` / ``"auto"``; None for other codes."""
        return self.dialect_view.zone1_run_mode

    @property
    def zone1_target_temp(self) -> float | None:
        """Zone 1 target in °C (KJRH-120L body[12], else the C3 basic target)."""
        return self.dialect_view.zone1_target_temp

    @property
    def zone1_water_target(self) -> float | None:
        """C3 basic Zone 1 water target (body[6]) in °C, whatever the control mode."""
        return self.dialect_view.zone1_water_target

    @property
    def room_target(self) -> float | None:
        """C3 basic Zone 1 room target (body[9] / 2) in °C, whatever the control mode."""
        return self.dialect_view.room_target

    @property
    def zone1_temp_mode(self) -> str | None:
        """C3 basic Zone 1 control field: ``"water"`` or ``"room"``; None if not C3."""
        return self.dialect_view.zone1_temp_mode

    @property
    def zone2_water_target(self) -> float | None:
        """C3 basic Zone 2 water target in °C; None when not C3 basic."""
        return self.dialect_view.zone2_water_target

    @property
    def zone1_target_range(self) -> tuple[int, int] | None:
        """Device-reported Zone 1 ``(min, max)`` for the current run mode, if valid."""
        return self.dialect_view.zone1_target_range

    @property
    def zone1_curve_enabled(self) -> bool | None:
        """Whether the Zone 1 weather curve is on (KJRH-120L body[16], else C3 basic)."""
        return self.dialect_view.zone1_curve_enabled

    @property
    def zone2_curve_enabled(self) -> bool | None:
        """Whether the Zone 2 weather curve is on (C3 basic)."""
        return self.dialect_view.zone2_curve_enabled

    @property
    def dhw_power(self) -> bool | None:
        """Whether DHW heating is switched on; None when not reported."""
        return self.dialect_view.dhw_power

    @property
    def fast_dhw_enabled(self) -> bool | None:
        """Whether Fast DHW is on (KJRH-120L body[19], else C3 basic)."""
        return self.dialect_view.fast_dhw_enabled

    @property
    def tbh_enabled(self) -> bool | None:
        """Whether the tank backup heater (TBH) is switched on (KJRH-120L body[18], else C3 basic)."""
        return self.dialect_view.tbh_enabled

    @property
    def dhw_target_temp(self) -> float | None:
        """DHW target in °C (dialect-routed); None when not reported."""
        return self.dialect_view.dhw_target_temp

    @property
    def dhw_target_range(self) -> tuple[float, float] | None:
        """Device-reported DHW ``(min, max)``, ignoring zeroed or inverted limits."""
        return self.dialect_view.dhw_target_range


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
    # Whether the options flow offers the opt-in C3 basic control.
    offers_c3_basic_control: bool
    # Whether HA-primary mode may also run the MQTT push listener next to
    # polling (#312). Only dialects with merge rules for poll + push set it.
    supports_primary_push: bool
    # Whether a Zone-1 observation is latched in the config entry (once seen,
    # kept across Zone-1-off frames and restarts) and honoured afterwards.
    latches_zone1_capability: bool
    # Every optional subtype probe this dialect can return from
    # ``optional_probes`` (#348). The coordinator reports the session outcome
    # of each one after every poll (``counter_source_decision``), also when
    # this poll did not ask for it. Empty when the dialect has no probes.
    probe_catalogue: tuple[OptionalProbe, ...]
    # Diagnostics keys emitted as ``None`` in ``flatten_status`` for every
    # snapshot so diagnostics dumps keep a stable schema across dialects (#236).
    baseline_diagnostic_keys: tuple[str, ...]
    baseline_diagnostic_order: int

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


    def counter_source_decision(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSourceDecision | None:
        """Propose this poll's energy counter source and finality (#314, #512); None: no rule.

        Called in HA-primary mode after each poll. The health machine latches
        the result for the session (``AcquisitionHealthStateMachine``), so the
        source of a TOTAL_INCREASING counter never alternates. When ``final``
        is True the candidate can no longer change and latches at once; a
        non-final "push" candidate latches only once a live push energy frame
        arrives.
        """

    def has_extended_telemetry(self, raw_frames: Mapping[int, bytes]) -> bool:
        """Return True when extended telemetry (EXV, flow, DC bus, power) is present."""

    def has_energy_frame(self, raw_frames: Mapping[int, bytes]) -> bool:
        """Return True when a frame carrying thermal energy counters is present."""

    def redact_frame(self, frame: bytes) -> bytes:
        """Mask any serial bytes this dialect embeds in a raw C3 frame.

        Must return ``frame`` unchanged (the same object) when ``frame`` does
        not match a serial-bearing reply of this dialect.
        """

    def is_scannable_sensors_frame(self, body: bytes) -> bool:
        """Return True when ``body`` may be offset-scanned as a 0x02 sensors frame."""

    def restore_set_mode(self, status: ITSStatus) -> int | None:
        """Return the SET mode to remember for power-on restore, or None."""

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        """Project dialect-owned fields onto a :class:`DialectStateView`."""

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

    def diagnostic_table_probes(
        self,
    ) -> tuple[tuple[str, str, Callable[[bytes], str]], ...]:
        """Return optional dialect-specific read-only table probes for diagnostics."""

    def plan_write(self, command: HeatPumpCommand, ctx: WriteContext) -> WritePlan:
        """Plan ``command`` as a wire write for this dialect (pure, no I/O, #113).

        Returns a static ``WritePlan`` or a read-modify-write plan naming the
        fresh query to run immediately before encoding. Raises ``WriteRefused``
        (surfaced verbatim) for HA-side gating refusals, and ``ApiError`` /
        ``ValueError`` when the command is outside this dialect's validated
        write envelope.
        """


class BaseProtocolAdapter:
    """Default implementations shared by concrete ``ProtocolAdapter`` dialects (#429, #512).

    Subclasses set ``profile`` and override only the hooks where their dialect
    differs from the standard C3 defaults, keeping ``ProtocolAdapter`` as the
    structural typing contract.
    """

    periodic_status_push: bool = True
    accepts_status_push: bool = True
    push_energy: PushEnergyRules | None = None
    offers_c3_basic_control: bool = False
    supports_primary_push: bool = False
    probe_catalogue: tuple[OptionalProbe, ...] = ()
    latches_zone1_capability: bool = False
    baseline_diagnostic_keys: tuple[str, ...] = ()
    baseline_diagnostic_order: int = 100

    def build_query(self, subtype: int) -> str:
        return build_c3_query(subtype)

    def plan_status_read(self) -> ReadPlan[ITSStatus]:
        return c3_status_read_plan(self)  # type: ignore[arg-type]

    def plan_sensors_read(self) -> ReadPlan[ITSSensors]:
        return c3_sensors_read_plan(self)  # type: ignore[arg-type]

    def sensors_placeholder(self, raw_0x02: bytes) -> bool | None:
        return None

    def optional_probes(
        self,
        status: ITSStatus,
        raw_frames: Mapping[int, bytes],
        *,
        zone1_latched: bool,
    ) -> tuple[OptionalProbe, ...]:
        return ()

    def reusable_subtypes(self, *, regular_polling: bool) -> tuple[int, ...]:
        return ()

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
        return status, sensors

    def counter_source_decision(
        self, probe_outcomes: Mapping[int, ProbeOutcome]
    ) -> CounterSourceDecision | None:
        return None

    def observed_zone1(self, status: ITSStatus) -> bool:
        return False

    def has_extended_telemetry(self, raw_frames: Mapping[int, bytes]) -> bool:
        return False

    def has_energy_frame(self, raw_frames: Mapping[int, bytes]) -> bool:
        return self.has_extended_telemetry(raw_frames)

    def redact_frame(self, frame: bytes) -> bytes:
        return frame

    def is_scannable_sensors_frame(self, body: bytes) -> bool:
        return bool(body)

    def _climate_current_temperature(self, sensors: ITSSensors | None) -> float | None:
        return sensors.twin_temp if sensors is not None else None

    def restore_set_mode(self, status: ITSStatus) -> int | None:
        if status.mode == 0:
            return None
        return QUERY_TO_SET_MODE.get(status.mode)

    def _dhw_target_temp(self, status: ITSStatus) -> float | None:
        return None

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        if sensors is None or sensors.ctrl_flag != 1:
            silent_level = 0
        else:
            # mute_level: 0 = Level 1, 1 = Level 2
            silent_level = 2 if sensors.mute_level == 1 else 1
        silent_enabled = None if sensors is None else sensors.ctrl_flag == 1
        return DialectStateView(
            climate_current_temperature=self._climate_current_temperature(sensors),
            silent_level=silent_level,
            silent_enabled=silent_enabled,
            dhw_target_temp=self._dhw_target_temp(status),
        )

    def diagnostic_table_probes(
        self,
    ) -> tuple[tuple[str, str, Callable[[bytes], str]], ...]:
        return ()

    def zone2_climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return NO_ZONE2_VIEW

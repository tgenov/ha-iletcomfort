"""DataUpdateCoordinator for the iLetComfort integration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HassJob, HassJobType, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
import requests

from .api import (
    ApiError,
    AppCert,
    AuthError,
    ILetComfortClient,
    ITSSensors,
    ITSStatus,
    mask_identifier,
)
from .c3_basic import C3BasicStatus
from .capabilities import DeviceCapabilities, ProbeState
from .cloud import call_with_stale_retry
from .commands import HeatPumpCommand
from . import const
from .const import (
    CONF_APPLIANCE_CODE,
    CONF_C3_BASIC_CONTROL,
    CONF_COUNTER_SOURCE,
    CONF_ENABLE_MQTT_PUSH,
    CONF_HA_PRIMARY_PUSH,
    CONF_KJRH120L_ZONE1_CAPABLE,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DEFAULT_C3_BASIC_CONTROL,
    DEFAULT_ENABLE_MQTT_PUSH,
    DEFAULT_HA_PRIMARY_PUSH,
    DEFAULT_OPERATION_MODE,
    DEFAULT_REGION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OPERATION_MODE_PHONE_APP,
    REGION_URLS,
    MQTT_STATUS_STALE_AFTER,
)
from .health import (
    OFFLINE_REPAIR_THRESHOLD as OFFLINE_REPAIR_THRESHOLD,
    SUSTAINED_FAILURE_THRESHOLD as SUSTAINED_FAILURE_THRESHOLD,
    AcquisitionHealthStateMachine,
    AcquisitionTransition,
    HealthSnapshot,
    Latched,
    MergeSnapshot,
)
from .mqtt import ILetComfortPushClient
from .mqtt_credentials import CERT_RENEW_RETRY, error_summary
from .protocols.atw import (
    ATW_ECO_SUBTYPE,
    ATW_HMI_PARAMS_SUBTYPE,
    ATW_SILENT_SUBTYPE,
    ATW_UNIT_PARAMS_SUBTYPE,
)
from .protocols import (
    ClimateView,
    OptionalProbe,
    ProbeOutcome,
    EntityCapabilities,
    HeatPumpState,
    ViewContext,
    get_adapter,
    project_climate_view,
    project_entity_capabilities,
    project_zone2_climate_view,
    run_write_plan,
    WriteContext,
    WritePlan,
    appliance_sn8,
    dialect_label,
    WriteRefused,
)
from .session import DollinSessionManager, SessionPolicyError

if TYPE_CHECKING:
    from .energy_sync import EnergyHistorySync

_LOGGER = logging.getLogger(__name__)

# Wait between two HA-primary push starts after a failure (#313): the same
# hourly retry as a failed certificate rotation.
PRIMARY_PUSH_RETRY_SECONDS = CERT_RENEW_RETRY.total_seconds()
# HA-primary mode with push (#315): how long the MQTT link may be down before
# the push-only entities go unavailable. Reconnects of about 2 s (rc=7, seen
# on #129) must not flap them.
PUSH_OUTAGE_GRACE_SECONDS = 60

OFFLINE_REPAIR_ID = "device_offline_{entry_id}"
# HA-primary MQTT push could not start; polling continues (#316).
PUSH_START_REPAIR_ID = "push_start_failed_{entry_id}"


class _ClientFileTokenStore:
    """TokenStore adapter delegating to client.load_token/save_token (#109)."""

    def __init__(self, client: ILetComfortClient, filepath: Path) -> None:
        self._client = client
        self._filepath = filepath

    def load(self) -> str | None:
        if self._client.load_token(self._filepath):
            token = self._client.access_token
            if isinstance(token, str) and token:
                return token
            return "__loaded__"
        return None

    def save(self, token: str | None) -> None:
        if token is not None:
            self._client.access_token = token
        self._client.save_token(self._filepath)


class ILetComfortCoordinator(DataUpdateCoordinator[HeatPumpState]):
    """Coordinator that polls the iLetComfort cloud API."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.entry = entry
        region = entry.data.get(CONF_REGION, DEFAULT_REGION)
        api_base = REGION_URLS.get(region, REGION_URLS[DEFAULT_REGION])
        self.client = ILetComfortClient(api_base=api_base)
        self.appliance_code: str = entry.data.get(CONF_APPLIANCE_CODE, "")
        self._region = region
        operation_mode = entry.options.get(CONF_OPERATION_MODE)
        if operation_mode is None:
            operation_mode = (
                OPERATION_MODE_PHONE_APP
                if entry.options.get(
                    CONF_ENABLE_MQTT_PUSH, DEFAULT_ENABLE_MQTT_PUSH
                )
                else DEFAULT_OPERATION_MODE
            )
        # Options this coordinator was built with. The entry update listener
        # reloads only when these change, so a data-only update (the KJRH-120L
        # Zone 1 latch) does not reload the entry.
        self.options_snapshot: dict[str, Any] = dict(entry.options)
        self._phone_app = operation_mode == OPERATION_MODE_PHONE_APP
        # HA-primary mode can also listen for MQTT push next to polling
        # (#312). It starts only on a dialect that allows it (see
        # ``_push_wanted``); phone app mode always listens.
        # ``const.PRIMARY_PUSH_AVAILABLE`` is a kill switch: when False, a
        # stored True counts as off.
        self._primary_push_requested = (
            const.PRIMARY_PUSH_AVAILABLE
            and not self._phone_app
            and bool(entry.options.get(CONF_HA_PRIMARY_PUSH, DEFAULT_HA_PRIMARY_PUSH))
        )
        self._push_client: ILetComfortPushClient | None = None
        # After a failed start in HA-primary mode, polling continues and push
        # is tried again at most once an hour (on the next poll after that),
        # never on every poll. A dialect change starts a new attempt at once.
        self._primary_push_failed_adapter: object | None = None
        self._primary_push_retry_at: float | None = None
        self._primary_push_retry_wall: datetime | None = None
        self._primary_push_warned = False
        # Last push start failure, for diagnostics only (#316): the error class
        # and the vendor code. Never the message (it can carry a token).
        self._push_start_error: dict[str, Any] | None = None
        self._push_repair_active = False
        # Monotonic time of the last live push frame (#316); a retained 0x04
        # broker replay does not count. Diagnostics only.
        self._last_live_push_at: float | None = None
        self._push_sync_task: asyncio.Task[None] | None = None
        # Set on unload (async_stop_push): no poll that ends later can start
        # push again.
        self._push_closed = False
        # Cloud metadata for this appliance (applianceType, modelNumber, sn8, …),
        # cached for model selection and diagnostics. Failed/incomplete lookups
        # are retried until the model code is available. See
        # ``_ensure_appliance_meta``.
        self.appliance_meta: dict[str, Any] | None = None
        self._logged_model_selection: tuple[str | None, str, str] | None = None
        self._token_file = (
            Path(hass.config.path(".storage"))
            / f"iletcomfort_token_{entry.entry_id}"
        )
        self.session = DollinSessionManager(
            self.client,
            email=entry.data.get(CONF_EMAIL, ""),
            password=entry.data.get(CONF_PASSWORD, ""),
            token_store=_ClientFileTokenStore(self.client, self._token_file),
            operation_mode=operation_mode,
            run_blocking=hass.async_add_executor_job,
            reauth_hook=lambda: self._async_login(),
        )
        # Framework-independent acquisition & health state machine (#112).
        # The 0x04 merge rules run only with push requested (#347).
        self.health_machine = AcquisitionHealthStateMachine(
            operation_mode=operation_mode,
            primary_push=self._primary_push_requested,
        )
        # Serialises writes for this appliance: a C3 basic SET is built from a
        # fresh status read, so overlapping read/modify/write transactions
        # would otherwise undo each other's changes.
        self._write_lock = asyncio.Lock()
        self._c3_basic_control: bool = bool(
            entry.options.get(CONF_C3_BASIC_CONTROL, DEFAULT_C3_BASIC_CONTROL)
        )
        self._push_status_watchdog: Callable[[], None] | None = None
        # HA-primary push link (#315): the grace timer for an outage (the
        # health machine owns the outage state, #347), and the token of the
        # current client's link callbacks (a late callback from an older
        # client is dropped).
        self._push_outage_timer: Callable[[], None] | None = None
        self._push_link_token: object | None = None
        # entity_capabilities cache: (data, sn8, view context, result).
        self._caps_cache: tuple[Any, str | None, ViewContext, EntityCapabilities] | None = None
        # Centralized runtime probe / capability state (#171).
        self.capabilities = DeviceCapabilities()
        # Last valid optional ATW subtype bodies (0x10, 0x0A, 0x05, 0x07),
        # retained as transient-error fallback so a single cloud blip never
        # drops telemetry to unknown or resets TOTAL_INCREASING energy (#118).
        self._last_atw_subtypes: dict[int, bytes] = {}
        # Optional subtypes the dialect asked for in the current poll (#314):
        # an undecided probe that is asked again differs from one not asked.
        self._requested_subtypes: set[int] = set()
        # Energy-history import (#278); None when the option is off.
        self.energy_sync: EnergyHistorySync | None = None
        if not self._stores_counter_source and CONF_COUNTER_SOURCE in entry.data:
            # The operation mode or the push option changed (each change
            # reloads the entry): a stored source no longer applies (#347).
            self._clear_stored_counter_source()

    @property
    def health_snapshot(self) -> HealthSnapshot:
        """Public immutable health projection consumed by diagnostics (#112)."""
        return self.health_machine.health

    @property
    def merge_snapshot(self) -> MergeSnapshot:
        """Public immutable poll/push merge projection for diagnostics (#345)."""
        return self.health_machine.merge_snapshot

    @property
    def push_live(self) -> bool:
        """False while requested HA-primary push data cannot arrive (#315, #345)."""
        return self._push_data_live

    @property
    def push_outage_exceeded(self) -> bool:
        """An HA-primary MQTT outage outlasted the grace period (#315, #345).

        It goes back to False when the link is up again; the 0x04 flags then
        stay unknown (``MergeSnapshot.energy_flags_stale``) until the next
        live 0x04 frame. The health machine owns it (#347).
        """
        return self.health_machine.push_outage_exceeded

    @property
    def _push_outage_exceeded(self) -> bool:
        return self.health_machine.push_outage_exceeded

    @property
    def atw_energy_notify(self) -> bytes | None:
        """Public accessor for the merged sentinel-filtered ATW 0x04 energy state."""
        return self.health_machine.atw_energy_notify

    @property
    def _atw_energy_notify(self) -> bytes | None:
        return self.health_machine.atw_energy_notify

    @_atw_energy_notify.setter
    def _atw_energy_notify(self, value: bytes | None) -> None:
        self.health_machine.atw_energy_notify = value

    @property
    def _last_on_state(self) -> tuple[int, int] | None:
        return self.health_machine.last_on_state

    @_last_on_state.setter
    def _last_on_state(self, value: tuple[int, int] | None) -> None:
        self.health_machine.last_on_state = value

    @property
    def _last_push_status_at(self) -> float | None:
        return self.health_machine.health.last_push_status_at

    @property
    def _status_degraded(self) -> bool:
        return self.health_machine.health.status_degraded

    @property
    def _sensors_degraded(self) -> bool:
        return self.health_machine.health.sensors_degraded

    @property
    def _repair_issued(self) -> bool:
        return self.health_machine.health.repair_issued

    @property
    def _operation_mode(self) -> str:
        return self.session.policy.operation_mode

    @_operation_mode.setter
    def _operation_mode(self, value: str) -> None:
        self.session.set_operation_mode(value)
        self.health_machine.set_operation_mode(value)

    @property
    def _atw_unit_params_supported(self) -> bool | None:
        return self.capabilities.atw_unit_params.supported

    @_atw_unit_params_supported.setter
    def _atw_unit_params_supported(self, value: bool | None) -> None:
        self.capabilities.atw_unit_params.supported = value

    @property
    def _atw_hmi_params_supported(self) -> bool | None:
        return self.capabilities.atw_hmi_params.supported

    @_atw_hmi_params_supported.setter
    def _atw_hmi_params_supported(self, value: bool | None) -> None:
        self.capabilities.atw_hmi_params.supported = value

    @property
    def last_on_state(self) -> tuple[int, int] | None:
        """Return the last known on-state (set_mode, temperature)."""
        return self._last_on_state

    @property
    def sn8(self) -> str | None:
        """Return this appliance's sn8 model code, if known.

        Read from the cached cloud metadata (``appliance_meta``); it selects the
        model decode profile (issue #22 / #12). When the cloud ``sn8`` field is
        empty, it is derived from the serial (``sn[9:17]``, #260). None when
        metadata is absent or has neither, which resolves to the STANDARD
        profile.
        """
        return self._resolved_sn8()[0]

    @property
    def sn8_source(self) -> str:
        """Return where ``sn8`` came from: ``cloud``, ``serial`` or ``unknown``."""
        return self._resolved_sn8()[1]

    def _resolved_sn8(self) -> tuple[str | None, str]:
        if self.appliance_meta is None:
            return None, "unknown"
        return appliance_sn8(self.appliance_meta)

    @property
    def c3_basic_control_enabled(self) -> bool:
        """Return whether the owner opted into C3 basic control for this unit."""
        return self._c3_basic_control

    @property
    def c3_basic(self) -> C3BasicStatus | None:
        """Decoded C3 basic status for an ATW unit (sn8 171H120F), else None."""
        if self.data is None:
            return None
        basic = self.data.atw_c3_basic
        return basic if isinstance(basic, C3BasicStatus) else None

    @property
    def c3_basic_controllable(self) -> C3BasicStatus | None:
        """The C3 basic status when the owner enabled C3 basic control.

        Control is opt-in (options flow): it is hardware-validated on one
        model variant only, so other 171H120F variants keep their existing
        behaviour until an owner confirms it on their unit.
        """
        return self.c3_basic if self._c3_basic_control else None

    @property
    def kjrh120l_zone1_capable(self) -> bool:
        """Return whether this KJRH-120L has ever reported a Zone 1.

        True once ``_observe_kjrh120l_zone1`` has latched the flag in
        ``entry.data``. The dialect is checked as well, so the flag never
        enables Zone 1 entities on a dialect that does not latch it.
        """
        return (
            get_adapter(self.sn8).latches_zone1_capability
            and self.entry.data.get(CONF_KJRH120L_ZONE1_CAPABLE) is True
        )

    @property
    def view_context(self) -> ViewContext:
        """Owner options and latched observations for dialect projections (#192)."""
        return ViewContext(
            c3_basic_control=self._c3_basic_control,
            kjrh120l_zone1_latched=self.kjrh120l_zone1_capable,
            # Phone app coexistence mode refuses every write (#266).
            writes_allowed=self.session.policy.allows_writes,
            # The session listens for MQTT push frames (0x04, #129): always in
            # phone app mode, and in HA-primary mode when the owner enabled
            # it (#312). "Requested", not "running": while sn8 is unknown the
            # push-only entities must stay possible (see ViewContext).
            receives_push=self._push_requested,
            push_live=self._push_data_live,
        )

    @property
    def _push_data_live(self) -> bool:
        """False while requested HA-primary push data cannot arrive (#315).

        True in phone app mode (an MQTT outage there makes every entity
        unavailable) and when HA-primary push is not requested.
        """
        if self._phone_app or not self._primary_push_requested:
            return True
        return self._push_link_up or self.health_machine.push_data_live

    @property
    def _push_link_up(self) -> bool:
        """The push client runs and its MQTT link is connected."""
        return (
            self._push_client is not None
            and self.health_snapshot.mqtt_transport_connected is True
        )

    def _track_push_link(self) -> None:
        """Follow the HA-primary push link with a grace period (#315).

        Link down (or push not running): start a timer of
        ``PUSH_OUTAGE_GRACE_SECONDS``; only when it ends with the link still
        down do the push-only entities go unavailable. Link up: cancel the
        timer. After an outage that outlasted the timer, the 0x04 status
        flags read unknown until the next 0x04 frame, because they may have
        changed while the link was down.

        The coordinator owns only the timer; the health machine owns the
        outage and the stale flags (#347): ``on_link_outage_exceeded``,
        ``on_link_restored`` and ``on_link_outage_cleared``.
        """
        if (
            self._phone_app
            or self._push_closed
            or not self._primary_push_applies()
        ):
            # Arm the outage only where push is wanted for the current dialect
            # (``_primary_push_applies``: requested and allowed). Not
            # ``_push_wanted``: that is also False during the hourly retry
            # after a failed start, which is the outage this must catch.
            self._cancel_push_outage_timer()
            self._apply_transition(self.health_machine.on_link_outage_cleared())
            return
        if self._push_link_up:
            self._cancel_push_outage_timer()
            self._apply_transition(
                self.health_machine.on_link_restored(
                    sn8=self.sn8, cached_state=self.data
                )
            )
            return
        if (
            self.health_machine.push_outage_exceeded
            or self._push_outage_timer is not None
        ):
            return
        self._push_outage_timer = async_call_later(
            self.hass,
            PUSH_OUTAGE_GRACE_SECONDS,
            HassJob(
                self._on_push_outage_grace_ended,
                "iLetComfort MQTT push outage grace",
                cancel_on_shutdown=True,
                job_type=HassJobType.Callback,
            ),
        )

    def _cancel_push_outage_timer(self) -> None:
        if self._push_outage_timer is not None:
            self._push_outage_timer()
            self._push_outage_timer = None

    @callback
    def _on_push_outage_grace_ended(self, _now: Any) -> None:
        """The grace period ended: still down means the push data is unavailable."""
        self._push_outage_timer = None
        if self._push_link_up or self._push_closed:
            return
        self._apply_transition(self.health_machine.on_link_outage_exceeded())
        self.async_update_listeners()

    @property
    def entity_capabilities(self) -> EntityCapabilities:
        """Which optional entities the selected dialect exposes now (#192).

        Cached per data snapshot, ``sn8`` and view context (#315): every
        entity's ``available`` reads it, and those change only on a data
        update, a profile change or a push link change.
        """
        ctx = self.view_context
        cached = self._caps_cache
        if (
            cached is not None
            and cached[0] is self.data
            and cached[1] == self.sn8
            and cached[2] == ctx
        ):
            return cached[3]
        caps = project_entity_capabilities(self.sn8, self.data, ctx)
        self._caps_cache = (self.data, self.sn8, ctx, caps)
        return caps

    @property
    def climate_view(self) -> ClimateView:
        """The main climate entity as the selected dialect projects it (#192)."""
        return project_climate_view(self.sn8, self.data, self.view_context)

    @property
    def zone2_climate_view(self) -> ClimateView:
        """The Zone-2 climate entity as the selected dialect projects it (#192)."""
        return project_zone2_climate_view(self.sn8, self.data, self.view_context)

    @callback
    def _observe_kjrh120l_zone1(self, status: ITSStatus) -> None:
        """Latch Zone 1 capability the first time a KJRH-120L frame shows it.

        The KJRH-120L dialect's ``observed_zone1`` (``kjrh120l_has_zone1``)
        reads body[8:10], the Zone 1 / Zone 2 power
        state, which drops to 00 00 while Zone 1 is off (snapshot 2026-11-18).
        One positive frame is therefore kept in ``entry.data`` and never
        cleared by a later frame.
        """
        if self.kjrh120l_zone1_capable:
            return
        adapter = get_adapter(self.sn8)
        if not adapter.latches_zone1_capability:
            return
        if not adapter.observed_zone1(status):
            return
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_KJRH120L_ZONE1_CAPABLE: True},
        )

    @property
    def _stores_counter_source(self) -> bool:
        """The latched counter source is kept in entry.data (#347).

        Only in HA-primary mode with push requested (combined mode, #314):
        phone app mode and plain HA-primary mode never store it.
        """
        return not self._phone_app and self._primary_push_requested

    def _clear_stored_counter_source(self) -> None:
        data = {**self.entry.data}
        data.pop(CONF_COUNTER_SOURCE, None)
        self.hass.config_entries.async_update_entry(self.entry, data=data)

    def _restore_counter_source(self) -> None:
        """Restore a stored counter source once the dialect is known (#347).

        While ``sn8`` is unknown (the STANDARD default) nothing changes: that
        is no proof of a dialect change. A known ``sn8`` of another dialect,
        or a record that is not valid, clears the stored source.
        """
        stored = self.entry.data.get(CONF_COUNTER_SOURCE)
        if stored is None or not self._stores_counter_source:
            return
        sn8 = self.sn8
        if sn8 is None:
            return
        source = stored.get("source") if isinstance(stored, dict) else None
        final = stored.get("final") if isinstance(stored, dict) else None
        if (
            source not in ("poll", "push")
            or not isinstance(final, bool)
            or stored.get("dialect") != dialect_label(sn8)
        ):
            _LOGGER.debug("Clearing the stored energy counter source (dialect changed)")
            self._clear_stored_counter_source()
            return
        self._apply_transition(
            self.health_machine.on_counter_source_restored(
                "poll" if source == "poll" else "push", final=final
            ),
            publish=False,
        )

    def _store_counter_source(self) -> None:
        """Keep a newly latched counter source in entry.data (#347).

        Written only on a change; the entry update listener does not reload
        for a data-only change (as for the KJRH-120L Zone 1 latch).
        """
        if not self._stores_counter_source:
            return
        state = self.health_machine.counter_source_state
        sn8 = self.sn8
        if not isinstance(state, Latched) or sn8 is None:
            return
        record = {
            "source": state.source,
            "final": state.final,
            "dialect": dialect_label(sn8),
        }
        if self.entry.data.get(CONF_COUNTER_SOURCE) == record:
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_COUNTER_SOURCE: record}
        )

    async def _async_update_data(self) -> HeatPumpState:
        """Fetch status and sensors from the heat pump."""
        try:
            return await self.session.async_run_authenticated_coro(
                self._poll,
                reason="poll",
                reauth_error_types=(ApiError,),
            )
        except AuthError as err:
            raise UpdateFailed(f"Re-auth failed: {err}") from err
        except (ApiError, Exception) as err:
            if self.data is not None:
                _LOGGER.warning("Poll error, using cached data: %s", err)
                return self.data
            raise UpdateFailed(f"Error: {err}") from err

    def _apply_transition(
        self,
        transition: AcquisitionTransition,
        *,
        publish: bool = True,
    ) -> None:
        """Execute HA side effects described by a state-machine transition (#112)."""
        for level, message in transition.log_events:
            _LOGGER.log(level, "%s", message)

        if transition.reset_capabilities:
            self.data = None  # type: ignore[assignment]
            self._last_atw_subtypes.clear()
            self._requested_subtypes.clear()
            self.capabilities.reset_probes()

        if transition.disable_polling:
            self.update_interval = None

        if transition.repair_action == "create":
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                OFFLINE_REPAIR_ID.format(entry_id=self.entry.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="device_offline",
                translation_placeholders={
                    "appliance_code": mask_identifier(self.appliance_code),
                },
            )
        elif transition.repair_action == "delete":
            ir.async_delete_issue(
                self.hass,
                DOMAIN,
                OFFLINE_REPAIR_ID.format(entry_id=self.entry.entry_id),
            )

        if transition.watchdog_action == "schedule":
            self._schedule_push_status_watchdog()
        elif transition.watchdog_action == "cancel":
            self._cancel_push_status_watchdog()

        if publish:
            if transition.update_error is not None:
                self.async_set_update_error(UpdateFailed(transition.update_error))
            elif transition.publish_state and transition.state is not None:
                if self._phone_app:
                    # Push is the only source: a push restores availability.
                    self.async_set_updated_data(transition.state)
                else:
                    self._publish_without_poll_success(transition.state)

    def _publish_without_poll_success(self, state: HeatPumpState) -> None:
        """Publish push data in HA-primary mode (#315).

        ``async_set_updated_data`` would set ``last_update_success`` to True,
        which hides a failed poll, and reschedule the next poll, so pushes
        less than one interval apart would stop polling. Here only the data
        and the entities change: availability and the poll schedule stay
        with polling. After a failed poll the entities stay unavailable, and
        the pushed data is kept for when the poll recovers.
        """
        self.data = state
        self.async_update_listeners()

    async def _poll(self) -> HeatPumpState:
        """Run the actual polling calls in the executor."""
        previous_sn8 = self.sn8
        await self._ensure_appliance_meta()
        self._log_model_selection()
        self._apply_transition(
            self.health_machine.on_profile_check(
                self.sn8, previous_sn8=previous_sn8
            ),
            publish=False,
        )
        self._restore_counter_source()
        cached: HeatPumpState | None = self.data
        sn8 = self.sn8

        # The poll start on the monotonic clock (#314 decision, #347): a 0x01
        # push that arrives from now on wins over this poll's status reply,
        # which can show the state from before the push.
        poll_started_at = time.monotonic()
        try:
            status: ITSStatus = await self.hass.async_add_executor_job(
                self.client.query_status, self.appliance_code, sn8,
            )
            status_received_at = dt_util.utcnow()
            self._apply_transition(
                self.health_machine.record_query_result("status", succeeded=True),
                publish=False,
            )
        except AuthError:
            raise  # bubble up for re-auth
        except Exception as err:
            if cached is None:
                raise
            status = cached.status
            status_received_at = None
            self._apply_transition(
                self.health_machine.record_query_result(
                    "status", succeeded=False, error=err
                ),
                publish=False,
            )

        await asyncio.sleep(2)

        try:
            sensors: ITSSensors = await self.hass.async_add_executor_job(
                self.client.query_sensors, self.appliance_code, sn8,
            )
            self._apply_transition(
                self.health_machine.record_query_result("sensors", succeeded=True),
                publish=False,
            )
        except AuthError:
            raise  # bubble up for re-auth
        except Exception as err:
            cached_sensors = cached.sensors if cached is not None else None
            if cached_sensors is None:
                raise
            sensors = cached_sensors
            self._apply_transition(
                self.health_machine.record_query_result(
                    "sensors", succeeded=False, error=err
                ),
                publish=False,
            )

        if status.raw_body:
            _LOGGER.debug(
                "STATUS RAW: %s",
                ",".join(f"{b:02x}" for b in status.raw_body),
            )
            _LOGGER.debug(
                "STATUS: mode=%d set_temp=%d tr_temp=%s trdh_def=%s "
                "ef1=0x%02x ef2=0x%02x status_flags=0x%02x",
                status.mode,
                status.set_temperature,
                status.tr_temperature,
                status.trdh_def,
                status.enable_flags_1,
                status.enable_flags_2,
                status.status_flags_raw,
            )

        if sensors.raw_body:
            _LOGGER.debug(
                "SENSORS RAW: %s",
                ",".join(f"{b:02x}" for b in sensors.raw_body),
            )
            _LOGGER.debug(
                "SENSORS: t3=%s t4=%s t2=%s twin=%s twout=%s "
                "th=%s tf=%s tp=%s t1=%s",
                sensors.t3_temp,
                sensors.t4_temp,
                sensors.t2_temp,
                sensors.twin_temp,
                sensors.twout_temp,
                sensors.th_temp,
                sensors.tf_temp,
                sensors.tp_temp,
                sensors.t1_temp,
            )

        adapter = get_adapter(sn8)

        raw_frames: dict[int, bytes] = {}
        if status.raw_body:
            raw_frames[0x01] = bytes(status.raw_body)
        if self.health_snapshot.sensors_degraded:
            cached_0x02 = cached.raw_frames.get(0x02) if cached is not None else None
            if cached_0x02:
                raw_frames[0x02] = bytes(cached_0x02)
        elif sensors.raw_body and sensors.raw_body[:1] == b"\x02":
            raw_frames[0x02] = bytes(sensors.raw_body)

        # The dialect decides which optional subtypes to probe (e.g. ATW 0x10
        # then 0x0A on a 0x02 schedule template, #120; 0x05/0x07 on a C3 basic
        # status, #139/#188). Units that reject a subtype on the initial probe
        # (e.g. code=1214 on Rotenso) latch unsupported; transient errors after
        # a subtype is confirmed retry on the next poll and reuse its last frame.
        self._requested_subtypes = set()
        for spec in adapter.optional_probes(status, raw_frames):
            self._requested_subtypes.add(spec.subtype)
            if spec.requires is not None and spec.requires not in raw_frames:
                continue
            await self._async_probe_optional_subtype(spec, raw_frames)
        # A confirmed 0x10 (and its 0x0A run hours) that this poll did not
        # ask for (its 0x02 frame was not a schedule template this time) is
        # reused from the last poll, as on a transient error, so the counters
        # keep their polled value and never fall back to another source
        # (#314). It is marked reused: the dialect then applies only its
        # cumulative counters, never its live telemetry, which would hide
        # this poll's fresh 0x02 values. Only in HA-primary mode: phone app
        # mode keeps the rule before #314.
        reused_subtypes: set[int] = set()
        regular_polling = self.health_machine.policy.allows_background_polling
        for subtype in (ATW_UNIT_PARAMS_SUBTYPE, ATW_HMI_PARAMS_SUBTYPE):
            probe, _ = self._probe_target(subtype)
            if (
                regular_polling
                and probe.supported is True
                and subtype not in raw_frames
                and subtype in self._last_atw_subtypes
            ):
                raw_frames[subtype] = self._last_atw_subtypes[subtype]
                reused_subtypes.add(subtype)

        self._observe_kjrh120l_zone1(status)

        transition = self.health_machine.on_poll_complete(
            sn8=sn8,
            status=status,
            sensors=sensors,
            raw_frames=raw_frames,
            status_received_at=status_received_at,
            probe_outcomes=self._probe_outcomes(),
            reused_subtypes=frozenset(reused_subtypes),
            poll_started_at=poll_started_at,
        )
        self._apply_transition(transition, publish=False)
        self._store_counter_source()
        assert transition.state is not None
        # The dialect can settle or change on any poll: start or stop
        # HA-primary push to match (#313). No-op unless the owner enabled it.
        self.schedule_push_sync()
        # A push that is requested but not up starts the outage grace (#315).
        self._track_push_link()
        return transition.state

    def _probe_outcomes(self) -> dict[int, ProbeOutcome]:
        """Return the session outcome of each optional subtype probe (#314)."""
        return {
            subtype: ProbeOutcome(
                supported=self._probe_target(subtype)[0].supported,
                requested=subtype in self._requested_subtypes,
            )
            for subtype in (
                ATW_UNIT_PARAMS_SUBTYPE,
                ATW_HMI_PARAMS_SUBTYPE,
                ATW_SILENT_SUBTYPE,
                ATW_ECO_SUBTYPE,
            )
        }

    def _probe_target(
        self, subtype: int
    ) -> tuple[ProbeState, Callable[[str], bytes]]:
        """Return the session probe state and client fetcher for ``subtype``."""
        targets: dict[int, tuple[ProbeState, Callable[[str], bytes]]] = {
            ATW_UNIT_PARAMS_SUBTYPE: (
                self.capabilities.atw_unit_params,
                self.client.query_atw_unit_params,
            ),
            ATW_HMI_PARAMS_SUBTYPE: (
                self.capabilities.atw_hmi_params,
                self.client.query_atw_hmi_params,
            ),
            ATW_SILENT_SUBTYPE: (
                self.capabilities.atw_silent,
                self.client.query_atw_silent,
            ),
            ATW_ECO_SUBTYPE: (
                self.capabilities.atw_eco,
                self.client.query_atw_eco,
            ),
        }
        return targets[subtype]

    async def _async_probe_optional_subtype(
        self, spec: OptionalProbe, raw_frames: dict[int, bytes]
    ) -> bytes | None:
        """Probe one optional C3 subtype, disabling for the session on ApiError."""
        subtype, label, min_len = spec.subtype, spec.label, spec.min_len
        probe, fetcher = self._probe_target(subtype)
        if not probe.should_probe:
            return None
        try:
            body = await self.hass.async_add_executor_job(
                fetcher, self.appliance_code,
            )
        except AuthError:
            raise
        except ApiError as err:
            if probe.supported is None:
                probe.mark_unsupported(str(err))
                _LOGGER.info(
                    "ATW subtype 0x%02X %s not supported (%s); "
                    "disabling 0x%02X polling for this session",
                    subtype,
                    label,
                    err,
                    subtype,
                )
            else:
                _LOGGER.debug(
                    "Transient ATW subtype 0x%02X %s ApiError (retrying next poll): %s",
                    subtype,
                    label,
                    err,
                )
        except Exception as err:  # noqa: BLE001 — transient error, retry later
            _LOGGER.debug(
                "ATW subtype 0x%02X %s query failed: %s", subtype, label, err
            )
        else:
            if isinstance(body, (bytes, bytearray)) and len(body) >= min_len:
                probe.mark_supported()
                raw = bytes(body)
                if spec.sanitize is not None:
                    # Before storage: the reply can hold the unit serial.
                    raw = spec.sanitize(raw)
                self._last_atw_subtypes[subtype] = raw
                raw_frames[subtype] = raw
                return raw
            reply_len = len(body) if isinstance(body, (bytes, bytearray)) else 0
            if probe.supported is None:
                # Before any valid reply, an invalid frame disables the probe
                # for the session, as an ApiError does (AGENTS.md §4). Without
                # this, a unit that always answers short would stay undecided
                # and hide its push energy counters all session (#314).
                probe.mark_unsupported(f"short/invalid reply ({reply_len} bytes)")
                _LOGGER.info(
                    "ATW subtype 0x%02X %s returned an invalid reply (%d bytes); "
                    "disabling 0x%02X polling for this session",
                    subtype,
                    label,
                    reply_len,
                    subtype,
                )
            else:
                _LOGGER.debug(
                    "ATW subtype 0x%02X %s returned short/invalid reply (%d bytes)",
                    subtype,
                    label,
                    reply_len,
                )
        if probe.supported is True and subtype in self._last_atw_subtypes:
            cached = self._last_atw_subtypes[subtype]
            raw_frames[subtype] = cached
            return cached
        return None

    async def _async_login(self) -> None:
        """Authenticate and store the token."""
        await self.session.async_login()

        # Auto-discover appliance if not set
        if not self.appliance_code:
            appliances = await self.session.async_discover_appliances()
            if appliances:
                self.appliance_code = str(appliances[0].get("applianceCode", ""))
                _LOGGER.info(
                    "Discovered appliance: %s",
                    mask_identifier(self.appliance_code),
                )

    def _log_model_selection(self) -> None:
        """Log the model code and the selected dialect once per change (#260).

        A report of an unsupported unit then shows the sn8 without a
        diagnostics file (which cannot be downloaded while setup fails). The
        sn8 is a model code, not a per-device identifier; the serial is never
        logged.
        """
        sn8, source = self._resolved_sn8()
        selection = (sn8, source, dialect_label(sn8))
        if selection == self._logged_model_selection:
            return
        self._logged_model_selection = selection
        if sn8 is None:
            _LOGGER.info(
                "Appliance %s: model code (sn8) unknown; using the %s protocol dialect",
                mask_identifier(self.appliance_code),
                selection[2],
            )
            return
        _LOGGER.info(
            "Appliance %s: model code sn8=%s (from %s); using the %s protocol dialect",
            mask_identifier(self.appliance_code),
            sn8,
            source,
            selection[2],
        )

    async def _ensure_appliance_meta(self) -> None:
        """Cache this appliance's cloud metadata for model selection.

        The ``list_appliances`` response carries fields (e.g. ``applianceType``,
        ``modelNumber``, ``sn8``) that a maintainer can use to identify the
        device class for model-specific frame decoding (issue #22). This is
        used for both decoding and control. A failed lookup is retried on the
        next poll; it is logged at DEBUG and leaves ``appliance_meta`` as None.
        """
        # Keep asking while the code is not from the cloud field: a derived
        # (serial) code must not hide a cloud value that arrives later.
        if self.sn8_source == "cloud":
            return
        try:
            appliances = await self.session.async_discover_appliances()
            if not appliances:
                return
            for appliance in appliances:
                if str(appliance.get("applianceCode", "")) == str(self.appliance_code):
                    self.appliance_meta = appliance
                    return
        except Exception as err:  # noqa: BLE001 — retry on the next poll
            _LOGGER.debug("Could not fetch appliance metadata: %s", err)

    async def async_first_refresh_with_login(self) -> None:
        """Login first, then do the initial data refresh."""
        await self.session.async_load_or_login()

        await self._ensure_appliance_meta()

        await self.async_config_entry_first_refresh()

        await self.async_sync_push()

    async def async_execute_command(self, action: Callable[[], Any]) -> Any:
        """Run a blocking write command with uniform safety, re-auth, and refresh.

        Centralizes the write contract for every protocol dialect (#172):
        1. Rejects writes in read-only phone-app coexistence mode.
        2. Serialises transactions per appliance via ``self._write_lock``
           (spanning fresh read → SET → any auth retry).
        3. Retries once on ``AuthError`` after re-authenticating.
        4. Translates client/validation/network errors into ``HomeAssistantError``
           without triggering a spurious refresh.
        5. Requests a coordinator refresh on success.
        """
        self._require_writable()

        try:
            async with self._write_lock:
                result = await self.session.async_run_authenticated(
                    action, reason="set"
                )
        except (
            ApiError,
            AuthError,
            ValueError,
            requests.RequestException,
        ) as err:
            raise HomeAssistantError(f"Heat pump command failed: {err}") from err
        await self.async_request_refresh()
        return result

    def _require_writable(self) -> None:
        """Reject writes in read-only phone-app coexistence mode."""
        try:
            self.session.policy.require_writable()
        except SessionPolicyError as err:
            raise HomeAssistantError(str(err)) from err

    def _write_context(self) -> WriteContext:
        """Snapshot the state a dialect needs to plan a write (#113)."""
        return WriteContext(
            status=self.data.status if self.data is not None else None,
            last_on_state=self._last_on_state,
            c3_basic_control=self._c3_basic_control,
            kjrh120l_zone1_latched=self.kjrh120l_zone1_capable,
        )

    async def async_send_command(self, command: HeatPumpCommand) -> None:
        """Plan ``command`` in the selected device dialect and execute it (#113).

        Capability checks, ranges, refusal rules and frame encoding live in the
        dialect's pure ``plan_write``; this method only adds the transaction:
        phone-app guard, write lock, fresh read → SET, re-auth and refresh.
        """
        self._require_writable()
        try:
            plan = get_adapter(self.sn8).plan_write(command, self._write_context())
        except WriteRefused as err:
            raise HomeAssistantError(str(err)) from err
        except (ApiError, ValueError) as err:
            raise HomeAssistantError(f"Heat pump command failed: {err}") from err
        await self.async_execute_plan(plan)

    async def async_execute_plan(self, plan: WritePlan) -> dict[str, Any]:
        """Run a dialect ``WritePlan`` (fresh read → encode → SET) in one transaction."""
        appliance_code = self.appliance_code

        def _send(command_hex: str) -> str:
            return self.client.send_hex_command(appliance_code, command_hex)

        def _read(command_hex: str) -> str:
            # The fresh read is a query: repeat it once after a stale keep-alive
            # connection (#306). The SET in ``_send`` is never repeated.
            return call_with_stale_retry(lambda: _send(command_hex))

        # A static plan has no fresh read, so its SET would be the first request
        # after up to one poll interval idle and could hit a stale keep-alive
        # connection (#306). A harmless status read through the retrying read
        # path opens a fresh connection first; the SET is never repeated. When
        # the warm-up read still fails, the write fails before any SET is sent.
        warm_up = (
            get_adapter(self.sn8).plan_status_read().commands[0]
            if plan.fresh_read is None
            else None
        )

        def _run() -> dict[str, Any]:
            if warm_up is not None:
                _read(warm_up)
            result = run_write_plan(plan, _send, read=_read)
            _LOGGER.debug("write %s -> %s", plan.description, result["sent"])
            return result

        result: dict[str, Any] = await self.async_execute_command(_run)
        return result

    # -- MQTT real-time push (issue #55 phone-app mode; #312 HA-primary option) --

    @property
    def _push_requested(self) -> bool:
        """Return whether the owner's options ask for MQTT push (any dialect)."""
        return self._phone_app or self._primary_push_requested

    def _push_wanted(self) -> bool:
        """Return whether the push listener should run now.

        Phone app mode always listens. HA-primary mode listens only when the
        owner enabled it and the selected dialect allows push next to polling
        (``supports_primary_push``); while ``sn8`` is unknown the STANDARD
        default does not allow it, so push waits until the dialect settles.
        """
        if self._push_closed:
            return False
        if self._phone_app:
            return True
        if not self._primary_push_requested:
            return False
        adapter = get_adapter(self.sn8)
        if not adapter.supports_primary_push:
            return False
        return not (
            self._primary_push_failed_adapter is adapter
            and self._primary_push_retry_at is not None
            and time.monotonic() < self._primary_push_retry_at
        )

    def _primary_push_applies(self) -> bool:
        """Return True when HA-primary push is requested and the dialect allows it."""
        return (
            self._primary_push_requested
            and get_adapter(self.sn8).supports_primary_push
        )

    def _raise_push_repair(self) -> None:
        """Create the push Repair issue once per failure streak (#316)."""
        if self._push_repair_active:
            return
        self._push_repair_active = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            PUSH_START_REPAIR_ID.format(entry_id=self.entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="push_start_failed",
            translation_placeholders={
                "appliance_code": mask_identifier(self.appliance_code),
            },
        )

    def _push_certificate_expired(self) -> bool:
        """Return True when the live MQTT certificate is past its expiry."""
        expires = getattr(self._push_client, "certificate_expires_at", None)
        return isinstance(expires, datetime) and expires <= dt_util.utcnow()

    @callback
    def _on_push_renewal_failed(self) -> None:
        """A certificate renewal failed (#316).

        Diagnostics show it in every mode. In HA-primary mode an expired
        certificate means push has stopped until a renewal works, so the push
        Repair issue is raised. Phone app mode has its own unavailable state
        and gets no Repair.
        """
        if self._phone_app or self._push_client is None:
            return
        if self._push_certificate_expired():
            self._raise_push_repair()

    def _clear_push_start_repair(self) -> None:
        """Remove the push-start Repair issue and the stored failure (#316)."""
        self._push_start_error = None
        self._primary_push_retry_wall = None
        self._push_repair_active = False
        ir.async_delete_issue(
            self.hass, DOMAIN, PUSH_START_REPAIR_ID.format(entry_id=self.entry.entry_id)
        )

    def push_diagnostics(self) -> dict[str, Any]:
        """MQTT push health for diagnostics (#316). No token, key or serial."""
        health = self.health_machine.health
        last_push = self._last_live_push_at
        client = self._push_client
        expires = getattr(client, "certificate_expires_at", None) if client else None
        renewal_error = getattr(client, "last_renewal_error", None) if client else None
        renewal_failed_at = (
            getattr(client, "last_renewal_failed_at", None) if client else None
        )
        retry_pending = (
            client is None
            and self._primary_push_retry_wall is not None
            and self._primary_push_retry_at is not None
            and self._primary_push_failed_adapter is get_adapter(self.sn8)
        )
        return {
            "requested": self._push_requested,
            "wanted": self._push_wanted(),
            "running": client is not None,
            "mqtt_transport_connected": health.mqtt_transport_connected,
            "mqtt_status_fresh": health.mqtt_status_fresh,
            "seconds_since_last_push": (
                round(time.monotonic() - last_push, 1) if last_push is not None else None
            ),
            "certificate_expires_at": (
                expires.isoformat() if isinstance(expires, datetime) else None
            ),
            "last_start_error": (
                dict(self._push_start_error) if self._push_start_error else None
            ),
            "next_start_retry_at": (
                self._primary_push_retry_wall.isoformat()
                if retry_pending and self._primary_push_retry_wall is not None
                else None
            ),
            # True when the hourly retry time has passed, so the next poll
            # tries again. False with no pending retry (e.g. a dialect change).
            "retry_due": bool(
                retry_pending
                and self._primary_push_retry_at is not None
                and time.monotonic() >= self._primary_push_retry_at
            ),
            "last_renewal_error": (
                dict(renewal_error) if isinstance(renewal_error, dict) else None
            ),
            "last_renewal_failed_at": (
                renewal_failed_at.isoformat()
                if isinstance(renewal_failed_at, datetime)
                else None
            ),
        }

    async def async_sync_push(self) -> None:
        """Start or stop the MQTT push listener to match the mode and dialect."""
        if self._push_closed:
            return
        if not self._phone_app and not self._primary_push_applies():
            # Toggle off, or a dialect without HA-primary push: a Repair from
            # an earlier failure (also from an earlier run) no longer applies.
            self._clear_push_start_repair()
        if self._push_wanted():
            await self.async_start_push()
        elif self._push_client is not None and not self._phone_app:
            await self._async_stop_push_client()

    @callback
    def schedule_push_sync(self) -> None:
        """Start or stop HA-primary push in the background after a poll (#313).

        The dialect can settle or change on any poll (``sn8`` from metadata).
        Push start mints a certificate over the network, so it runs as an
        entry background task and never delays the poll.
        """
        if self._push_closed or not self._primary_push_requested:
            return
        if self._push_repair_active and not self._primary_push_applies():
            # The dialect changed away from one with HA-primary push (#316).
            self._clear_push_start_repair()
        running = self._push_client is not None
        if self._push_wanted() == running:
            return
        if self._push_sync_task is not None and not self._push_sync_task.done():
            return
        self._push_sync_task = self.entry.async_create_background_task(
            self.hass, self.async_sync_push(), "iletcomfort MQTT push sync"
        )

    async def async_start_push(self) -> None:
        """Start the MQTT push listener when the mode and dialect want it.

        Phone-app coexistence disables account polling before connecting; if
        push cannot start, entities are marked unavailable rather than
        silently restarting the login war. In HA-primary mode (#312) polling
        continues, and after a failed start push is tried again at most once
        an hour. A cancelled start (unload) keeps the client, so
        ``async_stop_push`` stops it.
        """
        if not self._push_wanted() or self._push_client is not None:
            return
        if self._phone_app:
            self.update_interval = None
        token = object()
        self._push_link_token = token
        self._push_client = ILetComfortPushClient(
            self.hass,
            self.client,
            region=self._region,
            appliance_code=self.appliance_code,
            on_status=partial(self._push_status_threadsafe, token=token),
            on_energy=partial(self._push_energy_threadsafe, token=token),
            on_connected_change=partial(self._push_connected_threadsafe, token=token),
            get_certificate=self._async_get_push_certificate,
            on_renewal_failed=self._on_push_renewal_failed,
        )
        try:
            await self._push_client.async_start()
        except Exception as err:  # noqa: BLE001 — push is best-effort
            self._push_start_error = error_summary(err)
            if self._phone_app:
                _LOGGER.warning(
                    "MQTT push failed to start; phone app mode remains read-only "
                    "and unavailable: %s",
                    err,
                )
            else:
                self._record_primary_push_failure(err)
            self._push_client = None
            self._push_link_token = None
            self._apply_transition(self.health_machine.on_push_start_failed())
            self._track_push_link()
        else:
            self._primary_push_failed_adapter = None
            self._primary_push_retry_at = None
            self._primary_push_warned = False
            self._clear_push_start_repair()

    def _record_primary_push_failure(self, err: Exception) -> None:
        """Wait an hour before the next HA-primary push start; warn one time."""
        self._primary_push_failed_adapter = get_adapter(self.sn8)
        self._primary_push_retry_at = time.monotonic() + PRIMARY_PUSH_RETRY_SECONDS
        self._primary_push_retry_wall = dt_util.utcnow() + timedelta(
            seconds=PRIMARY_PUSH_RETRY_SECONDS
        )
        self._raise_push_repair()
        if self._primary_push_warned:
            _LOGGER.debug("MQTT push failed to start again; next try in 1 hour: %s", err)
            return
        self._primary_push_warned = True
        _LOGGER.warning(
            "MQTT push failed to start; polling continues without push and push "
            "is tried again at most once an hour: %s",
            err,
        )

    async def _async_get_push_certificate(self) -> AppCert:
        """Mint a push certificate, re-authenticating only when required."""
        return await self.session.async_mint_mqtt_certificate()

    async def async_stop_push(self) -> None:
        """Stop push for good on unload: no later poll can start it again.

        A push start that is still running (the background sync task) is
        cancelled and awaited first, so a transport that its executor
        finishes is retired and no client stays behind.
        """
        self._push_closed = True
        self._cancel_push_outage_timer()
        task = self._push_sync_task
        self._push_sync_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])
        await self._async_stop_push_client()

    async def _async_stop_push_client(self) -> None:
        """Stop the MQTT push listener, if running."""
        self._apply_transition(self.health_machine.on_push_stopped(), publish=False)
        if self._push_client is None:
            return
        self._push_link_token = None
        try:
            await self._push_client.async_stop()
        finally:
            self._push_client = None
            self._track_push_link()

    def _push_status_threadsafe(
        self, status: ITSStatus, token: object | None = None
    ) -> None:
        """Marshal a status push from paho's thread onto the event loop."""
        self.hass.loop.call_soon_threadsafe(self._apply_push_status, status, token)

    def _push_energy_threadsafe(
        self, energy_body: bytes, retain: bool = False, token: object | None = None
    ) -> None:
        """Marshal a subtype-0x04 energy push from paho's thread onto the event loop."""
        self.hass.loop.call_soon_threadsafe(
            self._apply_push_energy, energy_body, retain, token
        )

    def _push_frame_is_current(self, token: object | None, kind: str) -> bool:
        """Return False for a frame that must be dropped (#346).

        A frame that paho queued before a stop (unload, reload, dialect change
        or client restart) can run on the loop after it. Drop every frame after
        ``async_stop_push``, and a frame whose client ``token`` is not the
        current client's. None is accepted (callers that are not a push
        client), like ``_apply_push_connected``.
        """
        if self._push_closed or (
            token is not None and token is not self._push_link_token
        ):
            _LOGGER.debug("Ignoring an MQTT %s frame from a stopped push client", kind)
            return False
        return True

    def _push_connected_threadsafe(
        self, connected: bool, token: object | None = None
    ) -> None:
        self.hass.loop.call_soon_threadsafe(self._apply_push_connected, connected, token)

    def _apply_push_energy(
        self, energy_body: bytes, retain: bool = False, token: object | None = None
    ) -> None:
        """Handle an unsolicited MQTT 0x04 (C3EnergyBody) push frame (#129).

        A retained frame is a broker replay, not a new frame from the unit:
        its values are applied, but it does not set the receive time. A frame
        from a stopped client is dropped (#346).
        """
        if not self._push_frame_is_current(token, "energy"):
            return
        if not retain:
            self._last_live_push_at = time.monotonic()
        transition = self.health_machine.on_push_energy(
            energy_body,
            sn8=self.sn8,
            now=time.monotonic(),
            cached_state=self.data,
            received_at=None if retain else dt_util.utcnow(),
            retained=retain,
            observed_at=dt_util.utcnow(),
        )
        self._apply_transition(transition)
        self._store_counter_source()

    def _apply_push_status(self, status: ITSStatus, token: object | None = None) -> None:
        """Publish a pushed status to entities, reusing the last polled sensors.

        A frame from a stopped client is dropped (#346).
        """
        if not self._push_frame_is_current(token, "status"):
            return
        self._last_live_push_at = time.monotonic()
        transition, decoded_status = self.health_machine.on_push_status(
            status,
            sn8=self.sn8,
            now=time.monotonic(),
            cached_state=self.data,
            received_at=dt_util.utcnow(),
        )
        if transition.publish_state:
            self._observe_kjrh120l_zone1(decoded_status)
        self._apply_transition(transition)

    def _cancel_push_status_watchdog(self) -> None:
        if self._push_status_watchdog is not None:
            self._push_status_watchdog()
            self._push_status_watchdog = None

    @callback
    def _on_push_status_watchdog(self, _now: Any) -> None:
        """Run the MQTT status freshness check on the Home Assistant event loop."""
        self._check_push_status_freshness()

    def _push_status_heartbeat_expected(self) -> bool:
        """Return whether silence on a live MQTT link means status is stale."""
        return get_adapter(self.sn8).periodic_status_push

    def _schedule_push_status_watchdog(self) -> None:
        self._cancel_push_status_watchdog()
        if not self._push_status_heartbeat_expected():
            return
        self._push_status_watchdog = async_call_later(
            self.hass,
            MQTT_STATUS_STALE_AFTER,
            HassJob(
                self._on_push_status_watchdog,
                "iLetComfort MQTT status freshness",
                cancel_on_shutdown=True,
                job_type=HassJobType.Callback,
            ),
        )

    def _check_push_status_freshness(self) -> None:
        """Mark push unavailable when the connected device stops publishing status."""
        self._push_status_watchdog = None
        transition = self.health_machine.on_freshness_check(
            sn8=self.sn8,
            now=time.monotonic(),
            push_enabled=self._push_requested,
        )
        self._apply_transition(transition)

    def _apply_push_connected(self, connected: bool, token: object | None = None) -> None:
        """Expose transport and device-status freshness without account polling.

        ``token`` identifies the client that sent the event; an event from an
        older (stopped) client is dropped (#315). None is accepted (callers
        that are not a push client).
        """
        if token is not None and token is not self._push_link_token:
            _LOGGER.debug("Ignoring an MQTT link event from a stopped push client")
            return
        transition = self.health_machine.on_push_connected(
            connected,
            sn8=self.sn8,
            cached_state=self.data,
            last_update_success=self.last_update_success,
        )
        self._apply_transition(transition)
        if not self._phone_app:
            # Only the push-only entities follow the link in HA-primary mode,
            # after a grace period (#315): let them re-check their availability.
            self._track_push_link()
            self.async_update_listeners()
        if self._phone_app or self._push_client is None:
            return
        if connected:
            # Push runs again: a Repair from a failed start or renewal is done.
            if self._push_repair_active:
                self._clear_push_start_repair()
        elif self._push_certificate_expired() and getattr(
            self._push_client, "last_renewal_error", None
        ):
            self._raise_push_repair()

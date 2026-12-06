"""DataUpdateCoordinator for the iLetComfort integration."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import requests
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HassJob, HassJobType, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import const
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
from .capabilities import DeviceCapabilities
from .cloud import async_call_with_stale_retry, call_with_stale_retry
from .commands import HeatPumpCommand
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
    MQTT_STATUS_STALE_AFTER,
    OPERATION_MODE_PHONE_APP,
    REGION_URLS,
)
from .counter_source import counter_source_record, stored_counter_source
from .energy_cloud import (
    ENERGY_HOSTS,
    EnergyCloudClient,
    EnergyRegionError,
    EnergySignatureError,
)
from .energy_history import LatestEnergyPower, parse_energy_latest
from .health import (
    OFFLINE_REPAIR_THRESHOLD as OFFLINE_REPAIR_THRESHOLD,
)
from .health import (
    SUSTAINED_FAILURE_THRESHOLD as SUSTAINED_FAILURE_THRESHOLD,
)
from .health import (
    AcquisitionHealthStateMachine,
    AcquisitionTransition,
    HealthSnapshot,
    MergeSnapshot,
)
from .probe_runner import OptionalProbeRunner
from .protocols import (
    ClimateView,
    EntityCapabilities,
    HeatPumpState,
    ViewContext,
    WriteContext,
    WritePlan,
    WriteRefused,
    appliance_sn8,
    async_run_write_plan,
    dialect_label,
    get_adapter,
    project_climate_view,
    project_entity_capabilities,
    project_zone2_climate_view,
    run_write_plan,
)
from .push_supervisor import (
    PRIMARY_PUSH_RETRY_SECONDS as PRIMARY_PUSH_RETRY_SECONDS,
)
from .push_supervisor import (
    PUSH_OUTAGE_GRACE_SECONDS as PUSH_OUTAGE_GRACE_SECONDS,
)
from .push_supervisor import (
    PUSH_START_REPAIR_ID as PUSH_START_REPAIR_ID,
)
from .push_supervisor import (
    PrimaryPushSupervisor,
    PushSupervisorCallbacks,
    PushSupervisorConfig,
)
from .session import (
    DollinSessionManager,
    ReauthError,
    SessionPolicyError,
    is_login_auth_error_code,
    is_token_rejected_code,
)

if TYPE_CHECKING:
    from .energy_sync import EnergyHistorySync

_LOGGER = logging.getLogger(__name__)

OFFLINE_REPAIR_ID = "device_offline_{entry_id}"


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


def _try_get_clientsession(hass: HomeAssistant) -> aiohttp.ClientSession | None:
    """Return HA's shared aiohttp ClientSession when an event loop is running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    return async_get_clientsession(hass)


class ILetComfortCoordinator(DataUpdateCoordinator[HeatPumpState | None]):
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
        self.client = ILetComfortClient(
            api_base=api_base,
            websession=_try_get_clientsession(hass),
        )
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
        # ``PrimaryPushSupervisor.wanted``); phone app mode always listens.
        # ``const.PRIMARY_PUSH_AVAILABLE`` is a kill switch: when False, a
        # stored True counts as off.
        self._primary_push_requested = (
            const.PRIMARY_PUSH_AVAILABLE
            and not self._phone_app
            and bool(entry.options.get(CONF_HA_PRIMARY_PUSH, DEFAULT_HA_PRIMARY_PUSH))
        )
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
        # The MQTT push client, its retry, Repair, outage grace and link
        # token (#348). The frame handlers stay here. The supervisor sees this
        # coordinator only as a ``PushSupervisorHost`` (#358).
        self.push_supervisor = PrimaryPushSupervisor(
            self,
            hass=hass,
            entry=entry,
            health_machine=self.health_machine,
            config=PushSupervisorConfig(
                phone_app=self._phone_app,
                primary_push_requested=self._primary_push_requested,
                region=region,
            ),
            callbacks=PushSupervisorCallbacks(
                apply_transition=self._apply_transition,
                on_status=self._on_push_status,
                on_energy=self._on_push_energy,
                get_certificate=self._async_get_push_certificate,
            ),
        )
        # entity_capabilities cache: (data, sn8, view context, result).
        self._caps_cache: tuple[Any, str | None, ViewContext, EntityCapabilities] | None = None
        # In-memory redacted diagnostic probe captures (#377); cleared on reload.
        self.probe_captures: dict[str, Any] = {}
        # Centralized runtime probe / capability state (#171), and the runner
        # of the dialect's optional subtype probes (#348).
        self.capabilities = DeviceCapabilities()
        self.probe_runner = OptionalProbeRunner(
            self.capabilities, run_blocking=hass.async_add_executor_job
        )
        # Energy-history import (#278); None when the option is off.
        self.energy_sync: EnergyHistorySync | None = None
        # Optional cloud ``getEnergyLatest`` live power polling (#412).
        self._energy_latest_client: EnergyCloudClient | None = None
        self._energy_latest_disabled: bool = False
        self._energy_latest_confirmed: bool = False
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
        return self.push_supervisor.push_live

    @property
    def push_outage_exceeded(self) -> bool:
        """An HA-primary MQTT outage outlasted the grace period (#315, #345).

        It goes back to False when the link is up again; the 0x04 flags then
        stay unknown (``MergeSnapshot.energy_flags_stale``) until the next
        live 0x04 frame. The health machine owns it (#347).
        """
        return self.health_machine.push_outage_exceeded

    @property
    def atw_energy_notify(self) -> bytes | None:
        """Public accessor for the merged sentinel-filtered ATW 0x04 energy state."""
        return self.health_machine.atw_energy_notify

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
        self._phone_app = value == OPERATION_MODE_PHONE_APP
        self.push_supervisor.set_phone_app(self._phone_app)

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
            push_live=self.push_supervisor.push_live,
        )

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
        restored = stored_counter_source(stored, dialect_label(sn8))
        if restored is None:
            _LOGGER.debug("Clearing the stored energy counter source (dialect changed)")
            self._clear_stored_counter_source()
            return
        source, final = restored
        self._apply_transition(
            self.health_machine.on_counter_source_restored(source, final=final),
            publish=False,
        )

    def _store_counter_source(self) -> None:
        """Keep a newly latched counter source in entry.data (#347).

        Written only on a change; the entry update listener does not reload
        for a data-only change (as for the KJRH-120L Zone 1 latch).
        """
        if not self._stores_counter_source:
            return
        sn8 = self.sn8
        if sn8 is None:
            return
        record = counter_source_record(
            self.health_machine.counter_source_state, dialect_label(sn8)
        )
        if record is None:
            return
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
            if (
                not isinstance(err, ReauthError)
                and is_login_auth_error_code(err.code)
                and not is_token_rejected_code(err.code)
            ):
                raise ConfigEntryAuthFailed(
                    f"Re-auth failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="reauth_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            raise UpdateFailed(f"Re-auth failed: {err}") from err
        except Exception as err:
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
            self.data = None
            self.probe_runner.reset()

        if transition.disable_polling:
            self.disable_polling()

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

    def disable_polling(self) -> None:
        """Stop account polling (phone app mode; ``PushSupervisorHost``)."""
        self.update_interval = None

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
        use_async = getattr(self.client, "uses_async_transport", False) is True
        try:
            if use_async:
                status: ITSStatus = await self.client.async_query_status(
                    self.appliance_code, sn8
                )
            else:
                status = await self.hass.async_add_executor_job(
                    self.client.query_status, self.appliance_code, sn8,
                )
            status_received_at = dt_util.utcnow()
            self._apply_transition(
                self.health_machine.record_query_result("status", succeeded=True),
                publish=False,
            )
        except AuthError:
            raise  # bubble up for re-auth
        except (
            ApiError,
            aiohttp.ClientError,
            TimeoutError,
            requests.RequestException,
            ValueError,
            OSError,
        ) as err:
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
            if use_async:
                sensors: ITSSensors = await self.client.async_query_sensors(
                    self.appliance_code, sn8
                )
            else:
                sensors = await self.hass.async_add_executor_job(
                    self.client.query_sensors, self.appliance_code, sn8,
                )
            self._apply_transition(
                self.health_machine.record_query_result("sensors", succeeded=True),
                publish=False,
            )
        except AuthError:
            raise  # bubble up for re-auth
        except (
            ApiError,
            aiohttp.ClientError,
            TimeoutError,
            requests.RequestException,
            ValueError,
            OSError,
        ) as err:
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
        # status, #139/#188) and which confirmed ones a poll may reuse (#314);
        # the runner keeps the session probe state (#348).
        probes = await self.probe_runner.async_run(
            adapter,
            status,
            raw_frames,
            client=self.client,
            appliance_code=self.appliance_code,
            regular_polling=self.health_machine.policy.allows_background_polling,
            zone1_latched=self.kjrh120l_zone1_capable,
        )

        self._observe_kjrh120l_zone1(status)

        transition = self.health_machine.on_poll_complete(
            sn8=sn8,
            status=status,
            sensors=sensors,
            raw_frames=probes.raw_frames,
            status_received_at=status_received_at,
            probe_outcomes=probes.outcomes,
            reused_subtypes=probes.reused,
            poll_started_at=poll_started_at,
        )
        self._apply_transition(transition, publish=False)
        self._store_counter_source()
        assert transition.state is not None
        state = transition.state
        latest_power = await self._async_poll_energy_latest()
        if latest_power is not None:
            state = dataclasses.replace(
                state,
                cloud_instant_power_kw=latest_power.electrical_power_kw,
                cloud_thermal_power_kw=latest_power.thermal_power_kw,
            )
        # The dialect can settle or change on any poll: start or stop
        # HA-primary push to match (#313). No-op unless the owner enabled it.
        self.schedule_push_sync()
        # A push that is requested but not up starts the outage grace (#315).
        self.push_supervisor.track_link()
        return state

    async def _async_poll_energy_latest(self) -> LatestEnergyPower | None:
        """Query cloud ``getEnergyLatest`` for live electrical/thermal kW (#412).

        Runs only during HA-primary background polling (never in phone-app
        coexistence mode) and never fails the heat pump poll. Permanent cloud
        rejections (signature/region) or an initial empty response disable
        polling for the rest of the session.
        """
        if (
            self._energy_latest_disabled
            or not self.health_machine.policy.allows_background_polling
        ):
            return None
        meta = self.appliance_meta
        sn = meta.get("sn") if isinstance(meta, dict) else None
        if not isinstance(sn, str) or not sn:
            return None
        region = self._region
        if region not in ENERGY_HOSTS:
            self._energy_latest_disabled = True
            return None
        if self._energy_latest_client is None:
            self._energy_latest_client = EnergyCloudClient(
                None,
                region,
                token_provider=lambda: self.client.access_token,
                websession=async_get_clientsession(self.hass),
            )
        try:
            if getattr(self._energy_latest_client, "uses_async_transport", False) is True:
                data = await self.session.async_run_authenticated_coro(
                    partial(self._energy_latest_client.async_get_energy_latest, sn),
                    reason="energy latest power",
                )
            else:
                data = await self.session.async_run_authenticated(
                    partial(self._energy_latest_client.get_energy_latest, sn),
                    reason="energy latest power",
                )
        except (EnergySignatureError, EnergyRegionError) as err:
            self._energy_latest_disabled = True
            _LOGGER.info(
                "Cloud getEnergyLatest unavailable (%s); disabling for this session",
                type(err).__name__,
            )
            return None
        except Exception as err:
            _LOGGER.debug(
                "Cloud getEnergyLatest query failed (%s)", type(err).__name__
            )
            return None
        reading = parse_energy_latest(data)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            elec_dto = data.get("electricityDTO") if isinstance(data, dict) else None
            energy_dto = data.get("energyDTO") if isinstance(data, dict) else None
            _LOGGER.debug(
                "Cloud getEnergyLatest: electricity=(value=%r, unit=%r) "
                "energy=(allEnergyProduce=%r, energyReProduce=%r, unit=%r) -> parsed=%s",
                elec_dto.get("value") if isinstance(elec_dto, dict) else None,
                elec_dto.get("unit") if isinstance(elec_dto, dict) else None,
                energy_dto.get("allEnergyProduce") if isinstance(energy_dto, dict) else None,
                energy_dto.get("energyReProduce") if isinstance(energy_dto, dict) else None,
                energy_dto.get("unit") if isinstance(energy_dto, dict) else None,
                reading,
            )
        if reading is not None:
            self._energy_latest_confirmed = True
            return reading
        if not self._energy_latest_confirmed:
            self._energy_latest_disabled = True
            _LOGGER.info(
                "Cloud getEnergyLatest returned no live power data; "
                "disabling for this session"
            )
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
        except Exception as err:
            _LOGGER.debug("Could not fetch appliance metadata: %s", err)

    async def async_first_refresh_with_login(self) -> None:
        """Login first, then do the initial data refresh."""
        try:
            await self.session.async_load_or_login()
        except AuthError as err:
            if (
                not isinstance(err, ReauthError)
                and is_login_auth_error_code(err.code)
                and not is_token_rejected_code(err.code)
            ):
                raise ConfigEntryAuthFailed(
                    f"Re-auth failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="reauth_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            raise ConfigEntryNotReady(
                f"Could not connect to iLetComfort cloud: {err}",
                translation_domain=DOMAIN,
                translation_key="setup_connection_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except (ApiError, aiohttp.ClientError, TimeoutError, requests.RequestException) as err:
            raise ConfigEntryNotReady(
                f"Could not connect to iLetComfort cloud: {err}",
                translation_domain=DOMAIN,
                translation_key="setup_connection_failed",
                translation_placeholders={"error": str(err)},
            ) from err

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
            aiohttp.ClientError,
            TimeoutError,
            requests.RequestException,
        ) as err:
            raise HomeAssistantError(
                f"Heat pump command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self.async_request_refresh()
        return result

    def _require_writable(self) -> None:
        """Reject writes in read-only phone-app coexistence mode."""
        try:
            self.session.policy.require_writable()
        except SessionPolicyError as err:
            raise HomeAssistantError(
                str(err),
                translation_domain=DOMAIN,
                translation_key="write_not_allowed",
                translation_placeholders={"reason": str(err)},
            ) from err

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
            raise HomeAssistantError(
                str(err),
                translation_domain=DOMAIN,
                translation_key="write_refused",
                translation_placeholders={"reason": str(err)},
            ) from err
        except (ApiError, ValueError) as err:
            raise HomeAssistantError(
                f"Heat pump command failed: {err}",
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self.async_execute_plan(plan)

    async def async_execute_plan(self, plan: WritePlan) -> dict[str, Any]:
        """Run a dialect ``WritePlan`` (fresh read → encode → SET) in one transaction."""
        appliance_code = self.appliance_code
        warm_up = (
            get_adapter(self.sn8).plan_status_read().commands[0]
            if plan.fresh_read is None
            else None
        )

        if getattr(self.client, "uses_async_transport", False) is True:
            self._require_writable()

            async def _async_send(command_hex: str) -> str:
                return await self.client.async_send_hex_command(
                    appliance_code, command_hex
                )

            async def _async_read(command_hex: str) -> str:
                return await async_call_with_stale_retry(
                    lambda: _async_send(command_hex)
                )

            async def _async_run() -> dict[str, Any]:
                if warm_up is not None:
                    await _async_read(warm_up)
                res = await async_run_write_plan(plan, _async_send, read=_async_read)
                _LOGGER.debug("write %s -> %s", plan.description, res["sent"])
                return res

            try:
                async with self._write_lock:
                    async_result = await self.session.async_run_authenticated_coro(
                        _async_run, reason="set"
                    )
            except (
                ApiError,
                AuthError,
                ValueError,
                aiohttp.ClientError,
                TimeoutError,
                requests.RequestException,
            ) as err:
                raise HomeAssistantError(
                    f"Heat pump command failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            await self.async_request_refresh()
            return async_result

        def _send(command_hex: str) -> str:
            return self.client.send_hex_command(appliance_code, command_hex)

        def _read(command_hex: str) -> str:
            # The fresh read is a query: repeat it once after a stale keep-alive
            # connection (#306). The SET in ``_send`` is never repeated.
            return call_with_stale_retry(lambda: _send(command_hex))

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
        return self.push_supervisor.requested

    def push_diagnostics(self) -> dict[str, Any]:
        """MQTT push health for diagnostics (#316). No token, key or serial."""
        return self.push_supervisor.diagnostics()

    async def async_sync_push(self) -> None:
        """Start or stop the MQTT push listener to match the mode and dialect."""
        await self.push_supervisor.async_sync()

    @callback
    def schedule_push_sync(self) -> None:
        """Start or stop HA-primary push in the background after a poll (#313)."""
        self.push_supervisor.schedule_sync()

    async def _async_get_push_certificate(self) -> AppCert:
        """Mint a push certificate, re-authenticating only when required."""
        return await self.session.async_mint_mqtt_certificate()

    async def async_stop_push(self) -> None:
        """Stop push for good on unload: no later poll can start it again."""
        await self.push_supervisor.async_stop()

    async def async_shutdown(self) -> None:
        """Stop push, close auxiliary clients, and cancel coordinator timers."""
        await self.async_stop_push()
        if self._energy_latest_client is not None:
            client = self._energy_latest_client
            self._energy_latest_client = None
            await self.hass.async_add_executor_job(client.close)
        await super().async_shutdown()

    def _on_push_energy(self, energy_body: bytes, retain: bool) -> None:
        """Handle an unsolicited MQTT 0x04 (C3EnergyBody) push frame (#129).

        A retained frame is a broker replay, not a new frame from the unit:
        its values are applied, but it does not set the receive time. The
        push supervisor drops a frame from a stopped client first (#346).
        """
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

    def _on_push_status(self, status: ITSStatus) -> None:
        """Publish a pushed status to entities, reusing the last polled sensors.

        The push supervisor drops a frame from a stopped client first (#346).
        """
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

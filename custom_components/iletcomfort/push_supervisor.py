"""Lifecycle of the MQTT push client next to the coordinator (#348).

``PrimaryPushSupervisor`` owns the push client in both operation modes:

- phone app mode (#55): push is the only source; a failed start or an
  outage makes the entities unavailable (the health machine decides);
- HA-primary mode with "Also receive MQTT push" (#312): push runs next to
  polling on a dialect that allows it (``supports_primary_push``).

It owns the start, stop and sync of the client, the hourly retry after a
failed HA-primary start (#313), the push Repair issue (#316), the grace
timer of an HA-primary outage (#315), the phone-app status freshness
watchdog (#129), the link token that drops events and frames from a stopped
client (#315, #346), the certificate renewal-failed hook, frame dispatch
into the health machine, and the push diagnostics.

The supervisor does not know the coordinator (#358). It reads and asks its
owner only through the narrow :class:`PushSupervisorHost` protocol, and gets
the Home Assistant objects, the health machine and its two owner callbacks
at construction. ``tests/test_architecture.py`` keeps it from importing the
coordinator.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HassJob, HassJobType, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import AppCert, ILetComfortClient, ITSStatus, mask_identifier
from .const import DOMAIN, MQTT_STATUS_STALE_AFTER, PUSH_OUTAGE_GRACE_SECONDS
from .health import AcquisitionHealthStateMachine, AcquisitionTransition, WatchdogAction
from .mqtt import ILetComfortPushClient
from .mqtt_credentials import CERT_RENEW_RETRY, error_summary
from .protocols import HeatPumpState, ProtocolAdapter, get_adapter

_LOGGER = logging.getLogger(__name__)

# Wait between two HA-primary push starts after a failure (#313): the same
# hourly retry as a failed certificate rotation.
PRIMARY_PUSH_RETRY_SECONDS = CERT_RENEW_RETRY.total_seconds()

# HA-primary MQTT push could not start; polling continues (#316).
PUSH_START_REPAIR_ID = "push_start_failed_{entry_id}"

class ApplyTransition(Protocol):
    """Apply a state-machine transition onto Home Assistant."""

    def __call__(
        self, transition: AcquisitionTransition, *, publish: bool = True
    ) -> None: ...


@dataclass(frozen=True)
class PushSupervisorConfig:
    """Configuration for :class:`PrimaryPushSupervisor`."""

    primary_push_requested: bool
    region: str


@dataclass(frozen=True)
class PushSupervisorCallbacks:
    """Owner callbacks invoked by :class:`PrimaryPushSupervisor`."""

    apply_transition: ApplyTransition
    get_certificate: Callable[[], Awaitable[AppCert]]


class PushSupervisorHost(Protocol):
    """What the push supervisor reads from and asks of its owner (#358).

    Every member is read when it is used, never cached: ``sn8``, ``data``
    and ``last_update_success`` change on each poll, ``appliance_code`` can
    be set by the first login, and tests replace ``client``.
    """

    @property
    def sn8(self) -> str | None:
        """The model code that selects the dialect, or None while unknown."""

    @property
    def data(self) -> HeatPumpState | None:
        """The published snapshot, or None before the first one."""

    @property
    def last_update_success(self) -> bool:
        """Whether the last poll succeeded."""

    @property
    def appliance_code(self) -> str:
        """The appliance code of the push topic."""

    @property
    def client(self) -> ILetComfortClient:
        """The cloud client that mints the push certificate."""

    def async_update_listeners(self) -> None:
        """Let the entities re-check their state and availability."""

    def disable_polling(self) -> None:
        """Stop account polling (phone app mode, before push connects)."""


class PrimaryPushSupervisor:
    """Start, stop and watch the MQTT push client for one coordinator."""

    def __init__(
        self,
        host: PushSupervisorHost,
        *,
        hass: HomeAssistant,
        entry: ConfigEntry,
        health_machine: AcquisitionHealthStateMachine,
        config: PushSupervisorConfig,
        callbacks: PushSupervisorCallbacks,
    ) -> None:
        self._host = host
        self._hass = hass
        self._entry = entry
        self._machine = health_machine
        self._primary_push_requested = config.primary_push_requested
        self._region = config.region
        self._apply_transition = callbacks.apply_transition
        self._get_certificate = callbacks.get_certificate
        self._client: ILetComfortPushClient | None = None
        # After a failed start in HA-primary mode, polling continues and push
        # is tried again at most once an hour (on the next poll after that),
        # never on every poll. A dialect change starts a new attempt at once.
        self._failed_adapter: object | None = None
        self._retry_at: float | None = None
        self._retry_wall: datetime | None = None
        self._warned = False
        # Last push start failure, for diagnostics only (#316): the error class
        # and the vendor code. Never the message (it can carry a token).
        self._start_error: dict[str, Any] | None = None
        self._repair_active = False
        # Monotonic time of the last live push frame (#316); a retained 0x04
        # broker replay does not count. Diagnostics only.
        self._last_live_push_at: float | None = None
        self._sync_task: asyncio.Task[None] | None = None
        # Set on unload (async_stop): no poll that ends later can start
        # push again.
        self._closed = False
        # MQTT link timers: HA-primary outage grace (#315) and phone-app
        # status freshness watchdog (#129), plus the token of the current
        # client's callbacks (a late callback from an older client is dropped).
        self._outage_timer: Callable[[], None] | None = None
        self._status_watchdog: Callable[[], None] | None = None
        self._link_token: object | None = None

    # -- state ---------------------------------------------------------------

    @property
    def _phone_app(self) -> bool:
        """True in phone-app coexistence mode (derived from the health machine)."""
        return not self._machine.policy.allows_background_polling

    @property
    def watchdog_pending(self) -> bool:
        """The phone-app status freshness watchdog timer is armed."""
        return self._status_watchdog is not None

    @property
    def requested(self) -> bool:
        """Return whether the owner's options ask for MQTT push (any dialect)."""
        return self._phone_app or self._primary_push_requested

    @property
    def running(self) -> bool:
        """The push client runs (it may be connected or not)."""
        return self._client is not None

    @property
    def last_live_push_at(self) -> float | None:
        """Monotonic time of the last live push frame (#316), or None."""
        return self._last_live_push_at

    @property
    def grace_timer_pending(self) -> bool:
        """The HA-primary outage grace timer runs (#315)."""
        return self._outage_timer is not None

    @property
    def push_live(self) -> bool:
        """False while requested HA-primary push data cannot arrive (#315).

        True in phone app mode (an MQTT outage there makes every entity
        unavailable) and when HA-primary push is not requested.
        """
        if self._phone_app or not self._primary_push_requested:
            return True
        return self._link_up or self._machine.push_data_live

    @property
    def _link_up(self) -> bool:
        """The push client runs and its MQTT link is connected."""
        return (
            self._client is not None
            and self._machine.health.mqtt_transport_connected is True
        )

    def _adapter(self) -> ProtocolAdapter:
        return get_adapter(self._host.sn8)

    def wanted(self) -> bool:
        """Return whether the push listener should run now.

        Phone app mode always listens. HA-primary mode listens only when the
        owner enabled it and the selected dialect allows push next to polling
        (``supports_primary_push``); while ``sn8`` is unknown the STANDARD
        default does not allow it, so push waits until the dialect settles.
        """
        if self._closed:
            return False
        if self._phone_app:
            return True
        if not self._primary_push_requested:
            return False
        adapter = self._adapter()
        if not adapter.supports_primary_push:
            return False
        return not (
            self._failed_adapter is adapter
            and self._retry_at is not None
            and time.monotonic() < self._retry_at
        )

    def _primary_push_applies(self) -> bool:
        """Return True when HA-primary push is requested and the dialect allows it."""
        return self._primary_push_requested and self._adapter().supports_primary_push

    # -- frames and link events ----------------------------------------------

    def accept_frame(self, token: object | None, kind: str, *, live: bool) -> bool:
        """Return False for a frame that must be dropped (#346).

        A frame that paho queued before a stop (unload, reload, dialect change
        or client restart) can run on the loop after it. Drop every frame after
        ``async_stop``, and a frame whose client ``token`` is not the current
        client's. None is accepted (callers that are not a push client), like
        ``on_link``. A ``live`` frame (not a retained broker replay) sets the
        time of the last live push.
        """
        if self._closed or (token is not None and token is not self._link_token):
            _LOGGER.debug("Ignoring an MQTT %s frame from a stopped push client", kind)
            return False
        if live:
            self._last_live_push_at = time.monotonic()
        return True

    def handle_status(self, status: ITSStatus, token: object | None = None) -> None:
        """Apply a pushed 0x01 status on the event loop, unless dropped (#346).

        The push client's ``on_status`` callback runs this on the loop.
        ``token`` identifies the client that sent the frame (None: callers
        that are not a push client).
        """
        if not self.accept_frame(token, "status", live=True):
            return
        transition, _decoded_status = self._machine.on_push_status(
            status,
            sn8=self._host.sn8,
            now=time.monotonic(),
            cached_state=self._host.data,
            received_at=dt_util.utcnow(),
        )
        self._apply_transition(transition)

    def handle_energy(
        self, energy_body: bytes, retain: bool = False, token: object | None = None
    ) -> None:
        """Apply a push energy frame on the event loop, unless dropped (#346).

        ``retain`` is the MQTT retain flag: a retained frame is a broker
        replay and does not set the time of the last live push.
        """
        if not self.accept_frame(token, "energy", live=not retain):
            return
        now_utc = dt_util.utcnow()
        transition = self._machine.on_push_energy(
            energy_body,
            sn8=self._host.sn8,
            now=time.monotonic(),
            cached_state=self._host.data,
            received_at=None if retain else now_utc,
            retained=retain,
            observed_at=now_utc,
        )
        self._apply_transition(transition)

    def on_link(self, connected: bool, token: object | None = None) -> None:
        """Expose transport and device-status freshness without account polling.

        ``token`` identifies the client that sent the event; an event from an
        older (stopped) client is dropped (#315). None is accepted (callers
        that are not a push client).
        """
        if token is not None and token is not self._link_token:
            _LOGGER.debug("Ignoring an MQTT link event from a stopped push client")
            return
        host = self._host
        transition = self._machine.on_push_connected(
            connected,
            sn8=host.sn8,
            cached_state=host.data,
            last_update_success=host.last_update_success,
            now=time.monotonic(),
        )
        self._apply_transition(transition)
        if not self._phone_app:
            # Only the push-only entities follow the link in HA-primary mode,
            # after a grace period (#315): let them re-check their availability.
            self.track_link()
            host.async_update_listeners()
        if self._phone_app or self._client is None:
            return
        if connected:
            # Push runs again: a Repair from a failed start or renewal is done.
            if self._repair_active:
                self._clear_start_repair()
        elif self._certificate_expired() and getattr(
            self._client, "last_renewal_error", None
        ):
            self._raise_repair()

    def _status_threadsafe(self, status: ITSStatus, token: object | None = None) -> None:
        """Marshal a status push from paho's thread onto the event loop."""
        self._hass.loop.call_soon_threadsafe(self.handle_status, status, token)

    def _energy_threadsafe(
        self, energy_body: bytes, retain: bool = False, token: object | None = None
    ) -> None:
        """Marshal a subtype-0x04 energy push from paho's thread onto the event loop."""
        self._hass.loop.call_soon_threadsafe(
            self.handle_energy, energy_body, retain, token
        )

    def _connected_threadsafe(self, connected: bool, token: object | None = None) -> None:
        self._hass.loop.call_soon_threadsafe(self.on_link, connected, token)

    # -- outage grace (HA-primary) -------------------------------------------

    def track_link(self) -> None:
        """Follow the HA-primary push link with a grace period (#315).

        Link down (or push not running): start a timer of
        ``PUSH_OUTAGE_GRACE_SECONDS``; only when it ends with the link still
        down do the push-only entities go unavailable. Link up: cancel the
        timer. After an outage that outlasted the timer, the 0x04 status
        flags read unknown until the next 0x04 frame, because they may have
        changed while the link was down.

        The supervisor owns only the timer; the health machine owns the
        outage and the stale flags (#347): ``on_link_outage_exceeded``,
        ``on_link_restored`` and ``on_link_outage_cleared``.
        """
        machine = self._machine
        if self._phone_app or self._closed or not self._primary_push_applies():
            # Arm the outage only where push is wanted for the current dialect
            # (``_primary_push_applies``: requested and allowed). Not
            # ``wanted``: that is also False during the hourly retry after a
            # failed start, which is the outage this must catch.
            self._cancel_outage_timer()
            self._apply_transition(machine.on_link_outage_cleared())
            return
        if self._link_up:
            self._cancel_outage_timer()
            self._apply_transition(
                machine.on_link_restored(sn8=self._host.sn8, cached_state=self._host.data)
            )
            return
        if machine.push_outage_exceeded or self._outage_timer is not None:
            return
        self._outage_timer = async_call_later(
            self._hass,
            PUSH_OUTAGE_GRACE_SECONDS,
            HassJob(
                self._on_outage_grace_ended,
                "iLetComfort MQTT push outage grace",
                cancel_on_shutdown=True,
                job_type=HassJobType.Callback,
            ),
        )

    def _cancel_outage_timer(self) -> None:
        if self._outage_timer is not None:
            self._outage_timer()
            self._outage_timer = None

    @callback
    def _on_outage_grace_ended(self, _now: Any) -> None:
        """The grace period ended: still down means the push data is unavailable."""
        self._outage_timer = None
        if self._link_up or self._closed:
            return
        self._apply_transition(self._machine.on_link_outage_exceeded())
        self._host.async_update_listeners()

    # -- status freshness watchdog (phone-app mode) --------------------------

    def apply_watchdog_action(self, action: WatchdogAction | None) -> None:
        """Apply a state-machine watchdog directive onto the freshness timer."""
        if action == "schedule":
            self._schedule_status_watchdog()
        elif action == "cancel":
            self.cancel_status_watchdog()

    def cancel_status_watchdog(self) -> None:
        """Cancel any armed phone-app status freshness watchdog timer."""
        if self._status_watchdog is not None:
            self._status_watchdog()
            self._status_watchdog = None

    @callback
    def _on_status_watchdog(self, _now: Any) -> None:
        """Run the MQTT status freshness check on the Home Assistant event loop."""
        self.check_status_freshness()

    def _schedule_status_watchdog(self) -> None:
        self.cancel_status_watchdog()
        if self._closed or not self._adapter().periodic_status_push:
            return
        self._status_watchdog = async_call_later(
            self._hass,
            MQTT_STATUS_STALE_AFTER,
            HassJob(
                self._on_status_watchdog,
                "iLetComfort MQTT status freshness",
                cancel_on_shutdown=True,
                job_type=HassJobType.Callback,
            ),
        )

    def check_status_freshness(self) -> None:
        """Mark push unavailable when the connected device stops publishing status."""
        self._status_watchdog = None
        transition = self._machine.on_freshness_check(
            sn8=self._host.sn8,
            now=time.monotonic(),
            push_enabled=self.requested,
        )
        self._apply_transition(transition)

    @callback
    def on_poll_finished(self) -> None:
        """Reconcile HA-primary push lifecycle and outage grace after a poll."""
        self.schedule_sync()
        self.track_link()

    # -- Repair and diagnostics ----------------------------------------------

    def _raise_repair(self) -> None:
        """Create the push Repair issue once per failure streak (#316)."""
        if self._repair_active:
            return
        self._repair_active = True
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            PUSH_START_REPAIR_ID.format(entry_id=self._entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="push_start_failed",
            translation_placeholders={
                "appliance_code": mask_identifier(self._host.appliance_code),
            },
        )

    def _certificate_expired(self) -> bool:
        """Return True when the live MQTT certificate is past its expiry."""
        expires = getattr(self._client, "certificate_expires_at", None)
        return isinstance(expires, datetime) and expires <= dt_util.utcnow()

    @callback
    def on_renewal_failed(self) -> None:
        """A certificate renewal failed (#316).

        Diagnostics show it in every mode. In HA-primary mode an expired
        certificate means push has stopped until a renewal works, so the push
        Repair issue is raised. Phone app mode has its own unavailable state
        and gets no Repair.
        """
        if self._phone_app or self._client is None:
            return
        if self._certificate_expired():
            self._raise_repair()

    def _clear_start_repair(self) -> None:
        """Remove the push-start Repair issue and the stored failure (#316)."""
        self._start_error = None
        self._retry_wall = None
        self._repair_active = False
        ir.async_delete_issue(
            self._hass,
            DOMAIN,
            PUSH_START_REPAIR_ID.format(entry_id=self._entry.entry_id),
        )

    def diagnostics(self) -> dict[str, Any]:
        """MQTT push health for diagnostics (#316). No token, key or serial."""
        health = self._machine.health
        last_push = self._last_live_push_at
        client = self._client
        expires = getattr(client, "certificate_expires_at", None) if client else None
        renewal_error = getattr(client, "last_renewal_error", None) if client else None
        renewal_failed_at = (
            getattr(client, "last_renewal_failed_at", None) if client else None
        )
        retry_pending = (
            client is None
            and self._retry_wall is not None
            and self._retry_at is not None
            and self._failed_adapter is self._adapter()
        )
        return {
            "requested": self.requested,
            "wanted": self.wanted(),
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
                dict(self._start_error) if self._start_error else None
            ),
            "next_start_retry_at": (
                self._retry_wall.isoformat()
                if retry_pending and self._retry_wall is not None
                else None
            ),
            # True when the hourly retry time has passed, so the next poll
            # tries again. False with no pending retry (e.g. a dialect change).
            "retry_due": bool(
                retry_pending
                and self._retry_at is not None
                and time.monotonic() >= self._retry_at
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

    # -- start, stop and sync ------------------------------------------------

    async def async_sync(self) -> None:
        """Start or stop the MQTT push listener to match the mode and dialect."""
        if self._closed:
            return
        if not self._phone_app and not self._primary_push_applies():
            # Toggle off, or a dialect without HA-primary push: a Repair from
            # an earlier failure (also from an earlier run) no longer applies.
            self._clear_start_repair()
        if self.wanted():
            await self.async_start()
        elif self._client is not None and not self._phone_app:
            await self.async_stop_client()

    @callback
    def schedule_sync(self) -> None:
        """Start or stop HA-primary push in the background after a poll (#313).

        The dialect can settle or change on any poll (``sn8`` from metadata).
        Push start mints a certificate over the network, so it runs as an
        entry background task and never delays the poll.
        """
        if self._closed or not self._primary_push_requested:
            return
        if self._repair_active and not self._primary_push_applies():
            # The dialect changed away from one with HA-primary push (#316).
            self._clear_start_repair()
        running = self._client is not None
        if self.wanted() == running:
            return
        if self._sync_task is not None and not self._sync_task.done():
            return
        self._sync_task = self._entry.async_create_background_task(
            self._hass, self.async_sync(), "iletcomfort MQTT push sync"
        )

    @property
    def sync_task(self) -> asyncio.Task[None] | None:
        """The background push sync task, if one was started (#313)."""
        return self._sync_task

    async def async_start(self) -> None:
        """Start the MQTT push listener when the mode and dialect want it.

        Phone-app coexistence disables account polling before connecting; if
        push cannot start, entities are marked unavailable rather than
        silently restarting the login war. In HA-primary mode (#312) polling
        continues, and after a failed start push is tried again at most once
        an hour. A cancelled start (unload) keeps the client, so
        ``async_stop`` stops it.
        """
        if not self.wanted() or self._client is not None:
            return
        host = self._host
        if self._phone_app:
            host.disable_polling()
        token = object()
        self._link_token = token
        self._client = ILetComfortPushClient(
            self._hass,
            host.client,
            region=self._region,
            appliance_code=host.appliance_code,
            on_status=partial(self._status_threadsafe, token=token),
            on_energy=partial(self._energy_threadsafe, token=token),
            on_connected_change=partial(self._connected_threadsafe, token=token),
            get_certificate=self._get_certificate,
            on_renewal_failed=self.on_renewal_failed,
        )
        try:
            await self._client.async_start()
        except Exception as err:
            self._start_error = error_summary(err)
            if self._phone_app:
                _LOGGER.warning(
                    "MQTT push failed to start; phone app mode remains read-only "
                    "and unavailable: %s",
                    err,
                )
            else:
                self._record_primary_failure(err)
            self._client = None
            self._link_token = None
            self._apply_transition(
                self._machine.on_push_start_failed(sn8=self._host.sn8)
            )
            self.track_link()
        else:
            self._failed_adapter = None
            self._retry_at = None
            self._warned = False
            self._clear_start_repair()

    def _record_primary_failure(self, err: Exception) -> None:
        """Wait an hour before the next HA-primary push start; warn one time."""
        self._failed_adapter = self._adapter()
        self._retry_at = time.monotonic() + PRIMARY_PUSH_RETRY_SECONDS
        self._retry_wall = dt_util.utcnow() + timedelta(seconds=PRIMARY_PUSH_RETRY_SECONDS)
        self._raise_repair()
        if self._warned:
            _LOGGER.debug("MQTT push failed to start again; next try in 1 hour: %s", err)
            return
        self._warned = True
        _LOGGER.warning(
            "MQTT push failed to start; polling continues without push and push "
            "is tried again at most once an hour: %s",
            err,
        )

    async def async_stop(self) -> None:
        """Stop push for good on unload: no later poll can start it again.

        A push start that is still running (the background sync task) is
        cancelled and awaited first, so a transport that its executor
        finishes is retired and no client stays behind.
        """
        self._closed = True
        self._cancel_outage_timer()
        self.cancel_status_watchdog()
        task = self._sync_task
        self._sync_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])
        await self.async_stop_client()

    async def async_stop_client(self) -> None:
        """Stop the MQTT push listener, if running."""
        self._apply_transition(self._machine.on_push_stopped(), publish=False)
        if self._client is None:
            return
        self._link_token = None
        try:
            await self._client.async_stop()
        finally:
            self._client = None
            self.track_link()


__all__ = [
    "PRIMARY_PUSH_RETRY_SECONDS",
    "PUSH_OUTAGE_GRACE_SECONDS",
    "PUSH_START_REPAIR_ID",
    "ApplyTransition",
    "PrimaryPushSupervisor",
    "PushSupervisorCallbacks",
    "PushSupervisorConfig",
    "PushSupervisorHost",
]

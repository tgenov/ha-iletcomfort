"""Import the vendor energy history into long-term statistics (#278, part of #275).

This module is the orchestration layer. It uses the energy client
(``energy_cloud``), the parser (``energy_history``) and the planner
(``energy_statistics``), and writes external statistics to the recorder.

Flow of one sync run:

1. **Backfill** (one time, can resume). Read ``getStartDateForSn``. Then read
   ``getHourInfoList`` for one day per request, oldest day first, with
   ``REQUEST_DELAY_SECONDS`` between two requests. After each day is in the
   database, the day is stored in ``entry.data`` (``CONF_ENERGY_BACKFILL_DAY``),
   so that a restart continues after it. The backfill stops before the
   lookback window.
2. **Lookback** (each run). Read today and the ``LOOKBACK_DAYS - 1`` days
   before it again, parse them in date order, join them with
   ``merge_results`` and write them as one range.

Every write is a re-import of a range with ``plan_reimport``: a stored hour
without a new point keeps its state (unknown is not zero). The exception is a
fallback row of a day that v3 now supplies: it becomes 0 kWh (#577). The rows after
the range are moved with ``Recorder.async_adjust_statistics`` (one UPDATE in
the recorder, not a rewrite of every later row). So a second run, a crash
between a write and the progress save, and a manual re-import never make
duplicate rows or a sum that goes down.

Sessions (contract notes 1-4 in #278):

- The energy client reads the coordinator's token for each request. The sync
  never logs in on its own.
- HA primary mode: each request runs through
  ``coordinator.session.async_run_authenticated``. A rejected token
  (``EnergyAuthError``, 14005/12001) uses the coordinator's single-flight
  re-auth (its lock), so a poll and a sync that fail at the same time log in
  one time only. A ``500`` (``EnergyApiError``) never starts a login.
- Phone app coexistence mode: one run at setup, with direct client calls in
  the executor. There is no timer, and a ``14005`` stops the run without a login.
- The energy client has its own ``requests`` session. The requests of one sync
  are serialised by a lock.

Privacy: no log line, status field or diagnostics value contains the serial,
the token or an energy value. Parsed objects are never logged (note 10).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Protocol, TypeVar, cast

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .api import ApiError
from .const import (
    CONF_APPLIANCE_CODE,
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_HISTORY,
    CONF_REGION,
    DEFAULT_ENERGY_HISTORY,
    DEFAULT_REGION,
    DOMAIN,
)
from .energy_cloud import (
    ENERGY_HOSTS,
    EnergyCloudClient,
    EnergyCloudError,
    EnergyPeriod,
    EnergyRegionError,
    EnergySignatureError,
)
from .energy_history import (
    Category,
    EnergyPoint,
    IssueKind,
    Metric,
    ParseResult,
    RequestWindow,
    TimeRule,
    merge_results,
    parse_daily,
    parse_hourly,
    parse_thermal_analysis_hourly,
)
from .energy_policy import (
    CANDIDATE_RULE_EUROPE_WARSAW as CANDIDATE_RULE_EUROPE_WARSAW,
)
from .energy_policy import (
    CANDIDATE_RULE_FIXED_UTC1 as CANDIDATE_RULE_FIXED_UTC1,
)
from .energy_policy import (
    IMPORTED_STATISTICS as IMPORTED_STATISTICS,
)
from .energy_policy import (
    LOOKBACK_DAYS as LOOKBACK_DAYS,
)
from .energy_policy import (
    MAX_BACKFILL_DAYS as MAX_BACKFILL_DAYS,
)
from .energy_policy import (
    MAX_DAY_FAILURES as MAX_DAY_FAILURES,
)
from .energy_policy import (
    MAX_IMPORT_DAYS as MAX_IMPORT_DAYS,
)
from .energy_policy import (
    REPAIR_REGION as REPAIR_REGION,
)
from .energy_policy import (
    REPAIR_SIGNATURE as REPAIR_SIGNATURE,
)
from .energy_policy import (
    REPAIRS as _REPAIRS,
)
from .energy_policy import (
    REQUEST_DELAY_SECONDS as REQUEST_DELAY_SECONDS,
)
from .energy_policy import (
    RETRY_DELAYS_SECONDS as RETRY_DELAYS_SECONDS,
)
from .energy_policy import (
    SYNC_INTERVAL as SYNC_INTERVAL,
)
from .energy_policy import (
    SYNC_STATES as SYNC_STATES,
)
from .energy_policy import (
    SyncStatus as SyncStatus,
)
from .energy_policy import (
    advance_progress,
    backfill_bounds,
    build_diagnostics_block,
    build_sensor_attributes,
    classify_core_error,
    clear_progress,
    is_retryable_energy_error,
    lookback_days,
    next_day_failure,
)
from .energy_policy import (
    parse_start_date as parse_start_date,
)
from .energy_policy import (
    statistic_name as statistic_name,
)
from .energy_policy import (
    sync_state as sync_state,
)
from .energy_statistics import (
    build_mean_metadata,
    build_metadata,
    is_mean_metric,
    plan_mean_rows,
    plan_reimport,
    statistic_id,
)
from .energy_store import (
    RecorderStatisticsStore,
    RecorderTimeoutError,
    StatisticsStore,
)
from .session import AuthError, DollinSessionManager

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")

LABEL_TIME_RULE: TimeRule | None = CANDIDATE_RULE_FIXED_UTC1

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_IMPORTED: Final = frozenset(IMPORTED_STATISTICS)
_SUM_METRICS: Final = (Metric.ELECTRICITY, Metric.THERMAL_ALL_PRODUCE)


def _in_windows(start: datetime, windows: Iterable[tuple[datetime, datetime]]) -> bool:
    return any(begin <= start < end for begin, end in windows)


def _v3_total_starts(
    grouped: Mapping[tuple[Metric, Category], Mapping[datetime, EnergyPoint]],
    metric: Metric,
    bounds: tuple[datetime, datetime],
) -> set[datetime]:
    """Return the v3 hours of ``all`` in ``bounds`` if they can replace fallback rows.

    The result is empty if v3 sent no category: a stored fallback row then
    cannot be told from a v3 row. It is also empty if v3 sent only zeros. Some
    units get zeros from v3 for each hour, so zeros do not show that v3
    supplies the day.
    """
    has_category = any(
        other is metric
        and category is not Category.ALL
        and any(_in_windows(start, (bounds,)) for start in bucket)
        for (other, category), bucket in grouped.items()
    )
    if not has_category:
        return set()
    totals = grouped.get((metric, Category.ALL), {})
    supplied = {s: p.kwh for s, p in totals.items() if _in_windows(s, (bounds,))}
    return set(supplied) if any(supplied.values()) else set()


def _stale_daily_starts(
    supplied: Mapping[datetime, Decimal],
    stored_energy: set[datetime],
    windows: Iterable[tuple[datetime, datetime]],
) -> set[datetime]:
    """Return the daily fallback rows that v3 hourly data now replaces (#577).

    The daily fallback writes one row at the start of a past day. If that is
    the only stored row of the day with energy, and v3 supplies energy in other hours but
    does not supply that hour, the row is taken as the total of the day. A day where v3 really
    stored energy only in its first hour looks the same; that hour is then lost.
    """
    stale: set[datetime] = set()
    for begin, end in windows:
        bounds = ((begin, end),)
        if (
            begin not in supplied
            and any(kwh and _in_windows(start, bounds) for start, kwh in supplied.items())
            and {start for start in stored_energy if _in_windows(start, bounds)} == {begin}
        ):
            stale.add(begin)
    return stale

SERVICE_IMPORT_ENERGY_HISTORY: Final = "import_energy_history"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
ATTR_START: Final = "start"
ATTR_END: Final = "end"

SERVICE_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_START): cv.date,
        vol.Required(ATTR_END): cv.date,
    }
)


def energy_history_available(region: str) -> bool:
    """Return True when the import can be offered for an account in ``region``.

    The region must have energy hosts, and the vendor label rule must be set
    (it is not decided yet, #281).
    """
    return LABEL_TIME_RULE is not None and region in ENERGY_HOSTS


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

class _TokenHolder(Protocol):
    @property
    def access_token(self) -> str | None: ...


class SyncHost(Protocol):
    """The part of the coordinator that the sync uses."""

    @property
    def client(self) -> _TokenHolder: ...

    @property
    def session(self) -> DollinSessionManager: ...

    @property
    def appliance_code(self) -> str: ...

    @property
    def appliance_meta(self) -> Mapping[str, Any] | None: ...


class EnergyClient(Protocol):
    """The async calls of ``EnergyCloudClient`` that the sync uses."""

    @property
    def active_host(self) -> str | None: ...

    async def async_get_start_date(self, sn: str) -> Any: ...

    async def async_get_hour_info_list(self, sn: str, day: date) -> Any: ...

    async def async_get_all_info_list(
        self, sn: str, period: EnergyPeriod, start: date, end: date,
    ) -> Any: ...

    async def async_get_thermal_analysis(self, sn: str, day: date) -> Any: ...


class _StopSync(Exception):
    """Internal: a permanent error. ``repair`` is the repair issue to create."""

    def __init__(self, kind: str, code: int | None, repair: str) -> None:
        super().__init__(kind)
        self.kind = kind
        self.code = code
        self.repair = repair


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _recorder_loaded(hass: HomeAssistant) -> bool:
    return "recorder" in hass.config.components


#: Errors that end one pass; a later run can repair them.
_PASS_ERRORS: Final = (
    EnergyCloudError,
    ApiError,
    aiohttp.ClientError,
    TimeoutError,
    ValueError,
    HomeAssistantError,
)


def is_import_owner(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return True when ``entry`` may import the history of its appliance.

    Two entries (for example two accounts) for the same appliance would
    write the same statistic IDs. Only the first enabled entry with the
    option on (in entry order) imports.
    """
    code = entry.data.get(CONF_APPLIANCE_CODE)
    for other in hass.config_entries.async_entries(DOMAIN):
        if other.disabled_by is not None or other.data.get(CONF_APPLIANCE_CODE) != code:
            continue
        if other.options.get(CONF_ENERGY_HISTORY, DEFAULT_ENERGY_HISTORY):
            return other.entry_id == entry.entry_id
    return True


def _classify(err: Exception) -> tuple[str, int | None]:
    """Return ``(kind, code)`` of an error that a later run can repair."""
    classified = classify_core_error(err)
    if classified is not None:
        return classified
    if isinstance(err, aiohttp.ClientError):
        return "transport", None
    if isinstance(err, RecorderTimeoutError):
        return "recorder_timeout", None
    if isinstance(err, HomeAssistantError):
        return "recorder", None
    return "unexpected", None


class EnergyHistorySync:
    """Backfill and incremental sync of the vendor energy history for one entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        host: SyncHost,
        *,
        client: EnergyClient | None = None,
        store: StatisticsStore | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        now: Callable[[], datetime] | None = None,
        request_delay: float = REQUEST_DELAY_SECONDS,
        interval: timedelta = SYNC_INTERVAL,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._host = host
        if client is None:
            get_shared = getattr(host, "get_energy_client", None)
            if callable(get_shared):
                client = get_shared()
            else:
                region = entry.data.get(CONF_REGION, DEFAULT_REGION)
                client = EnergyCloudClient(
                    region,
                    token_provider=lambda: host.client.access_token,
                    websession=async_get_clientsession(hass),
                )
        self._client: EnergyClient = client
        self._store: StatisticsStore = store if store is not None else RecorderStatisticsStore(hass)
        self._sleep = sleep if sleep is not None else _default_sleep
        self._now = now if now is not None else dt_util.utcnow
        self._delay = request_delay
        self._interval = interval
        self._run_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._last_request_at: float | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._reauth_available = True
        self._start_checked = False
        self._start_day: date | None = None
        self._start_reason: str | None = None
        self._unsub_timer: Callable[[], None] | None = None
        self._listeners: list[Callable[[], None]] = []
        self._started = False
        self.status = SyncStatus()

    # -- properties ----------------------------------------------------------

    @property
    def entry(self) -> ConfigEntry:
        """Return the config entry of the sync."""
        return self._entry

    @property
    def enabled(self) -> bool:
        """Return True when the owner turned the import on."""
        return bool(self._entry.options.get(CONF_ENERGY_HISTORY, DEFAULT_ENERGY_HISTORY))

    @property
    def active_host(self) -> str | None:
        """Return the energy host of the last good response."""
        return self._client.active_host

    @property
    def backfill_day(self) -> date | None:
        """Return the last day that the backfill completed, or None."""
        raw = self._entry.data.get(CONF_ENERGY_BACKFILL_DAY)
        if not isinstance(raw, str):
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return None

    def today(self, rule: TimeRule) -> date:
        """Return today's date in the vendor label zone."""
        return self._now().astimezone(rule.tz).date()

    @property
    def started(self) -> bool:
        """Return True after ``async_start`` started the sync.

        The setup builds the sync before the platforms and starts it after
        them. Until then the service refuses (the recorder is not checked yet).
        """
        return self._started

    @property
    def scheduled(self) -> bool:
        """Return True when the sync runs every interval (HA primary mode).

        In phone app mode it runs one time, at setup.
        """
        return self._host.session.policy.allows_background_polling

    # -- listeners -----------------------------------------------------------

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        """Call ``update`` when the status changes. Return the function that removes it."""
        self._listeners.append(update)

        @callback
        def _remove() -> None:
            if update in self._listeners:
                self._listeners.remove(update)

        return _remove

    @property
    def listener_count(self) -> int:
        """Return the number of status listeners (for tests and leak checks)."""
        return len(self._listeners)

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    def _set_reason(self, reason: str | None) -> None:
        if self.status.reason != reason:
            self.status.reason = reason
            self._notify()

    def _set_backfilling(self, value: bool) -> None:
        if self.status.backfilling != value:
            self.status.backfilling = value
            self._notify()

    # -- lifecycle -----------------------------------------------------------

    async def async_start(self) -> None:
        """Start the sync: one run now, and in HA primary mode a run every interval."""
        if not self._may_run(initial=True):
            self._notify()
            return
        if not _recorder_loaded(self.hass):
            self._set_reason("recorder_not_loaded")
            return
        self._started = True
        self._spawn(self.async_run(initial=True), "iletcomfort energy history sync")
        if self._host.session.policy.allows_background_polling:
            self._unsub_timer = async_track_time_interval(
                self.hass, self._async_tick, self._interval, cancel_on_shutdown=True,
            )

    async def async_stop(self) -> None:
        """Stop the timer, cancel and wait for the running tasks, then close the client.

        Call it before the coordinator leaves ``hass.data``: a running backfill
        must not update the entry during the unload.
        """
        self._stopping = True
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        if self._stopping:
            coro.close()
            return
        task = self._entry.async_create_background_task(self.hass, coro, name)
        if not task.done():
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @callback
    def _async_tick(self, _now: datetime) -> None:
        self._spawn(self.async_run(), "iletcomfort energy history sync")

    def _may_run(self, *, initial: bool) -> bool:
        if self._stopping:
            return False
        if LABEL_TIME_RULE is None:
            self._set_reason("time_rule_unknown")
            return False
        if not self.enabled:
            self._set_reason("disabled")
            return False
        if self.status.stopped:
            return False
        if not is_import_owner(self.hass, self._entry):
            self._set_reason("duplicate_appliance")
            return False
        # Phone app mode: only the run at setup, never later (#278 note 1).
        return initial or self._host.session.policy.allows_background_polling

    def _serial(self) -> str | None:
        meta = self._host.appliance_meta
        serial = meta.get("sn") if meta is not None else None
        if isinstance(serial, str) and serial.strip():
            return serial
        self._set_reason("no_serial")
        return None

    # -- runs ----------------------------------------------------------------

    async def async_run(self, *, initial: bool = False) -> None:
        """Run one sync pass. A pass that finds another pass running is skipped."""
        if self._run_lock.locked():
            _LOGGER.debug("Energy history sync is already running; this run is skipped")
            return
        async with self._run_lock:
            rule = LABEL_TIME_RULE
            if not self._may_run(initial=initial) or rule is None:
                return
            serial = self._serial()
            if serial is None:
                return
            # This pass can import, so an old reason no longer applies. The pass
            # sets the start-date reasons again when they are still true.
            self._set_reason(None)
            await self._async_execute(functools.partial(self._async_pass, rule, serial))

    async def async_import_range(self, start: date, end: date) -> None:
        """Import ``start``..``end`` again (service). Waits for a running pass."""
        async with self._run_lock:
            rule = LABEL_TIME_RULE
            if rule is None or self.status.stopped or self._stopping:
                return
            serial = self._serial()
            if serial is None:
                return
            self._set_reason(None)
            await self._async_execute(
                functools.partial(self._async_import_each_day, rule, serial, start, end)
            )

    @callback
    def async_schedule_import(self, start: date, end: date) -> None:
        """Run ``async_import_range`` as a background task of the entry."""
        self._spawn(self.async_import_range(start, end), "iletcomfort energy history import")

    async def async_get_start_day(self) -> date | None:
        """Return the first day of the cloud history (read once per session)."""
        serial = self._serial()
        if serial is None:
            return None
        return await self._async_start_day(serial)

    async def _async_execute(self, work: Callable[[], Awaitable[None]]) -> None:
        self.status.running = True
        self._notify()
        # At most one re-auth per pass (review of #278): a backfill sends a
        # request every 2 s, so more would make the login war much faster.
        self._reauth_available = True
        try:
            await work()
        except _StopSync as err:
            self._stop(err)
        except (AuthError, *_PASS_ERRORS) as err:
            kind, code = _classify(err)
            self.status.last_error = (kind, code)
            _LOGGER.warning(
                "Energy history sync failed (%s, code=%s); the next run tries again", kind, code,
            )
        except Exception as err:
            self.status.last_error = ("unexpected", None)
            _LOGGER.error("Unexpected energy history sync error: %s", type(err).__name__)
        else:
            self.status.last_error = None
            self.status.last_success = self._now()
            self._delete_repairs()
        finally:
            self.status.running = False
            self.status.backfilling = False
            self.status.last_sync = self._now()
            self._notify()

    async def _async_pass(self, rule: TimeRule, serial: str) -> None:
        today = self.today(rule)
        backfill_error: Exception | None = None
        try:
            await self._async_backfill(rule, serial, today)
        except AuthError:
            raise  # the one re-auth of this pass is used; the next run or poll goes on
        except EnergyCloudError as err:
            # A bad day of the energy service must not stop the hourly sync:
            # run the lookback anyway. Recorder errors end the pass (above).
            backfill_error = err
        await self._async_import_days(lookback_days(today), rule, serial)
        if backfill_error is not None:
            raise backfill_error

    async def _async_backfill(self, rule: TimeRule, serial: str, today: date) -> None:
        done = self.backfill_day
        start = await self._async_start_day(serial) if done is None else None
        bounds = backfill_bounds(done, start, today)
        if bounds is None:
            return
        first, end = bounds
        try:
            await self._async_backfill_days(rule, serial, first, end)
        finally:
            self._set_backfilling(False)

    async def _async_backfill_days(self, rule: TimeRule, serial: str, day: date, end: date) -> None:
        while day <= end:
            self._set_backfilling(True)
            try:
                await self._async_import_days([day], rule, serial)
            except AuthError:
                raise
            except EnergyCloudError as err:
                count = self._record_day_failure(day)
                if count < MAX_DAY_FAILURES:
                    raise
                kind, code = _classify(err)
                _LOGGER.warning(
                    "One day of the energy history failed in %d runs (%s, code=%s); "
                    "the backfill skips it",
                    count,
                    kind,
                    code,
                )
                self.status.skipped_days += 1
                self._save_progress(day, skipped=True)
            else:
                # The rows are committed and read back (the store checks), so
                # a restart can skip this day.
                self._save_progress(day)
            day += _DAY

    def _record_day_failure(self, day: date) -> int:
        count, updated = next_day_failure(self._entry.data, day)
        self.hass.config_entries.async_update_entry(self._entry, data=updated)
        return count

    def _save_progress(self, day: date, *, skipped: bool = False) -> None:
        updated = advance_progress(self._entry.data, day, skipped=skipped)
        self.hass.config_entries.async_update_entry(self._entry, data=updated)
        self._notify()

    async def _async_import_each_day(
        self, rule: TimeRule, serial: str, start: date, end: date,
    ) -> None:
        day = start
        while day <= end:
            await self._async_import_days([day], rule, serial)
            day += _DAY

    async def _async_start_day(self, serial: str) -> date | None:
        if not self._start_checked:
            data = await self._async_request(self._client.async_get_start_date, serial)
            self._start_day = parse_start_date(data)
            self._start_checked = True
            if self._start_day is None:
                self._start_reason = "no_start_date" if data is None else "start_date_unparsable"
                if data is not None:
                    # Never log the value: its format is not known.
                    _LOGGER.warning(
                        "The energy history start date has an unknown format; "
                        "the backfill is skipped"
                    )
        if self._start_day is None:
            self._set_reason(self._start_reason)
        return self._start_day

    async def _async_request(
        self, func: Callable[..., Awaitable[T]], *args: Any
    ) -> T:
        """Send one energy request, with bounded retries (#278 note 5)."""
        attempt = 0
        while True:
            try:
                return await self._async_request_once(func, *args)
            except Exception as err:
                if attempt >= len(RETRY_DELAYS_SECONDS) or not is_retryable_energy_error(err):
                    raise
                delay = RETRY_DELAYS_SECONDS[attempt]
                attempt += 1
                kind, code = _classify(err)
                _LOGGER.debug(
                    "Energy request failed (%s, code=%s); retry %d in %.0f s",
                    kind, code, attempt, delay,
                )
                await self._sleep(delay)

    async def _async_request_once(
        self, func: Callable[..., Awaitable[T]], *args: Any
    ) -> T:
        """Send one energy request: rate limit, lock, and the session rules."""
        async with self._request_lock:
            # Rate limit: at least ``request_delay`` between two requests of
            # this entry, also across runs and service calls.
            if self._last_request_at is not None:
                wait = self._delay - (time.monotonic() - self._last_request_at)
                if wait > 0:
                    await self._sleep(wait)
            self._last_request_at = time.monotonic()
            self.status.requests += 1

            def _mark_reauth_used() -> None:
                self._reauth_available = False

            try:
                if (
                    self._host.session.policy.allows_background_polling
                    and self._reauth_available
                ):
                    # HA primary: the coordinator's single-flight re-auth on
                    # 14005/12001. A 500 is an EnergyApiError and never logs in.
                    return await self._host.session.async_run_authenticated_coro(
                        functools.partial(func, *args),
                        reason="energy history",
                        on_reauth_attempt=_mark_reauth_used,
                    )
                # Phone app mode (never log in, #278 note 1), or the one
                # re-auth of this pass is used: an auth error ends the pass.
                return await func(*args)
            except (EnergySignatureError, EnergyRegionError) as err:
                raise self._permanent(err) from None

    async def _async_request_thermal_fallback(self, serial: str, day: date) -> Any:
        """Best-effort rate-limited read from ``/thermal/analysis/result`` (#529).

        Never uses Dollin re-auth and never fails the sync pass on transport,
        HTTP, or JSON errors so unaffected models/regions are never impacted.
        """
        fetcher = getattr(self._client, "async_get_thermal_analysis", None)
        if fetcher is None or not getattr(self._client, "supports_thermal_analysis", True):
            return None
        async with self._request_lock:
            if self._last_request_at is not None:
                wait = self._delay - (time.monotonic() - self._last_request_at)
                if wait > 0:
                    await self._sleep(wait)
            self._last_request_at = time.monotonic()
            self.status.requests += 1
            try:
                return await fetcher(serial, day)
            except (EnergyCloudError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.debug(
                    "Thermal analysis fallback request failed (%s); ignoring",
                    type(err).__name__,
                )
                return None

    def _permanent(self, err: EnergyCloudError) -> _StopSync:
        if isinstance(err, EnergySignatureError):
            return _StopSync("signature", err.code, REPAIR_SIGNATURE)
        return _StopSync("region", err.code, REPAIR_REGION)

    async def _async_import_days(self, days: Sequence[date], rule: TimeRule, serial: str) -> None:
        """Read ``days`` in date order, join them and write them as one range."""
        results: list[ParseResult] = []
        windows: list[RequestWindow] = []
        for day in days:
            data = await self._async_request(self._client.async_get_hour_info_list, serial, day)
            window = RequestWindow.local_day(day, rule.tz)
            result = parse_hourly(data, window, rule)
            self.status.parse_issues.update(kind.value for kind in result.counts().elements())
            results.append(result)
            windows.append(window)
        merged = merge_results(results)
        range_start = windows[0].point_range(rule)[0]
        range_end = windows[-1].point_range(rule)[1]
        now = self._now()
        today = self.today(rule)

        # Past days whose hourly endpoint returned no imported energy (sum)
        # points fall back to getAllInfoList (DAY), writing one point at
        # first_instant_of_day without ever overwriting existing hourly rows (#529).
        # Filter on non-mean metrics so a COP-only response cannot mask missing
        # electricity/thermal history (#563).
        missing_past: list[tuple[date, RequestWindow]] = [
            (day, window)
            for day, window, result in zip(days, windows, results, strict=True)
            if day < today
            and not any(
                (p.metric, p.category) in _IMPORTED and not is_mean_metric(p.metric)
                for p in result.points
            )
        ]
        fallback_windows: dict[datetime, tuple[datetime, datetime]] = {}
        fallback_points: list[EnergyPoint] = []
        if missing_past:
            first_missing = missing_past[0][0]
            last_missing = missing_past[-1][0]
            daily_data = await self._async_request(
                self._client.async_get_all_info_list,
                serial,
                EnergyPeriod.DAY,
                first_missing,
                last_missing,
            )
            daily_result = parse_daily(daily_data, first_missing, last_missing, rule)
            self.status.parse_issues.update(kind.value for kind in daily_result.counts().elements())
            fallback_windows = {
                window.start_utc: (window.start_utc, window.end_utc)
                for _, window in missing_past
            }
            fallback_points = [
                point
                for point in daily_result.points
                if (point.metric, point.category) in _IMPORTED
                and point.start_utc in fallback_windows
                and point.start_utc + _HOUR <= now
            ]
            daily_ok_starts = {
                point.start_utc
                for point in fallback_points
                if not is_mean_metric(point.metric)
            }
            fallback_windows = {
                start: bounds
                for start, bounds in fallback_windows.items()
                if start in {point.start_utc for point in fallback_points}
            }
        else:
            daily_ok_starts = set()

        # Days where both v3 hourly and (for past days) v3 daily returned no
        # imported points fall back to /thermal/analysis/result (DAY) totals (#529).
        # Skip days whose first UTC hour has not ended yet (e.g. 23:00Z..01:00Z).
        hourly_ok_days = {
            day
            for day, result in zip(days, results, strict=True)
            if any(
                (p.metric, p.category) in _IMPORTED and not is_mean_metric(p.metric)
                for p in result.points
            )
        }
        still_missing_days = [
            day
            for day, window in zip(days, windows, strict=True)
            if day not in hourly_ok_days
            and window.start_utc not in daily_ok_starts
            and datetime(day.year, day.month, day.day, tzinfo=UTC) + _HOUR <= now
        ]
        thermal_points: list[EnergyPoint] = []
        for day in still_missing_days:
            thermal_data = await self._async_request_thermal_fallback(serial, day)
            if thermal_data is None:
                continue
            thermal_result = parse_thermal_analysis_hourly(thermal_data, day)
            self.status.parse_issues.update(
                kind.value
                for kind in thermal_result.counts().elements()
                if kind is not IssueKind.NO_DATA
            )
            eligible = [
                point
                for point in thermal_result.points
                if (point.metric, point.category) in _IMPORTED
                and point.start_utc + _HOUR <= now
            ]
            thermal_points.extend(eligible)

        # Deduplicate per statistic by start_utc with precedence:
        # v3 hourly > v3 daily > thermal analysis fallback.
        grouped: dict[tuple[Metric, Category], dict[datetime, EnergyPoint]] = {}
        for point in merged.points:
            key = (point.metric, point.category)
            # Provisional metrics and unknown pairs are never written; an hour
            # that has not ended yet is written by a later run.
            if key not in _IMPORTED or point.start_utc + _HOUR > now:
                continue
            grouped.setdefault(key, {})[point.start_utc] = point
        for point in fallback_points:
            key = (point.metric, point.category)
            grouped.setdefault(key, {}).setdefault(point.start_utc, point)
        # The days that v3 supplies in this run, for each metric (#577).
        hourly_windows: dict[Metric, list[tuple[datetime, datetime]]] = {}
        daily_windows: dict[Metric, list[tuple[datetime, datetime]]] = {}
        for metric in _SUM_METRICS:
            for day, window in zip(days, windows, strict=True):
                bounds = window.point_range(rule)
                if day in hourly_ok_days:
                    supplied = _v3_total_starts(grouped, metric, bounds)
                    if supplied:
                        # The newest hours of today arrive late: an hour after
                        # the last v3 hour is not yet known to be absent.
                        end = max(supplied) + _HOUR if day >= today else bounds[1]
                        hourly_windows.setdefault(metric, []).append((bounds[0], end))
                elif window.start_utc in daily_ok_starts and _v3_total_starts(
                    grouped, metric, bounds
                ):
                    daily_windows.setdefault(metric, []).append(bounds)

        stored_daily_windows: dict[Metric, list[tuple[datetime, datetime]]] = {}
        if thermal_points:
            all_past_windows = [
                window.point_range(rule)
                for day, window in zip(days, windows, strict=True)
                if day < today
            ]
            for metric in _SUM_METRICS:
                stored_daily_windows[metric] = await self._async_stored_daily_windows(
                    metric, all_past_windows, range_start, range_end
                )

        thermal_starts_by_key: dict[tuple[Metric, Category], set[datetime]] = {}
        for point in thermal_points:
            key = (point.metric, point.category)
            bucket = grouped.setdefault(key, {})
            if point.start_utc in bucket:
                continue
            # 23:00Z of a fallback day can be the first hour of a day that v3
            # supplies. Do not mix the two sources in one day (#577).
            if _in_windows(point.start_utc, hourly_windows.get(point.metric, ())):
                continue
            # The stored daily total already contains this hour.
            if _in_windows(point.start_utc, stored_daily_windows.get(point.metric, ())):
                continue
            bucket[point.start_utc] = point
            thermal_starts_by_key.setdefault(key, set()).add(point.start_utc)
            if point.start_utc < range_start:
                range_start = point.start_utc
            if point.start_utc >= range_end:
                range_end = point.start_utc + _HOUR

        past_windows = [
            window.point_range(rule)
            for day, window in zip(days, windows, strict=True)
            if day < today and day in hourly_ok_days
        ]

        # Read the categories before this run writes them: a stored total
        # without a category row at the same hour is a fallback row.
        stale_totals = {
            metric: await self._async_stale_total_starts(
                metric,
                {s: p.kwh for s, p in grouped.get((metric, Category.ALL), {}).items()},
                hourly_windows.get(metric, ()),
                daily_windows.get(metric, ()),
                past_windows,
                range_start,
                range_end,
            )
            for metric in _SUM_METRICS
        }
        used_fallback_starts: set[datetime] = set()
        used_thermal_days: set[date] = set()
        for key in IMPORTED_STATISTICS:
            stat_bucket = grouped.get(key)
            if stat_bucket:
                metric, category = key
                used_daily, used_thermal = await self._async_write(
                    key,
                    list(stat_bucket.values()),
                    range_start,
                    range_end,
                    fallback_windows=fallback_windows,
                    thermal_starts=thermal_starts_by_key.get(key),
                    stale_starts=(
                        stale_totals.get(metric, frozenset())
                        if category is Category.ALL
                        else frozenset()
                    ),
                    hourly_past_windows=past_windows,
                )
                used_fallback_starts.update(used_daily)
                used_thermal_days.update(used_thermal)
        self.status.daily_fallback_days += len(used_fallback_starts)
        self.status.thermal_fallback_days += len(used_thermal_days)
        self.status.days += len(days)

    async def _async_stored_daily_windows(
        self,
        metric: Metric,
        windows: Sequence[tuple[datetime, datetime]],
        range_start: datetime,
        range_end: datetime,
    ) -> list[tuple[datetime, datetime]]:
        """Return the past days that already have a v3 daily total (#577).

        A daily total is the only row of the day with energy, in ``all`` and
        in a category. Hourly fallback rows must not be added.
        """

        async def stored_rows(category: Category) -> dict[datetime, Decimal]:
            sid = statistic_id(self._host.appliance_code, metric, category)
            stored = await self._store.async_read(sid, range_start, range_end)
            return {row.start: row.state for row in stored.inside}

        with_energy = {start for start, kwh in (await stored_rows(Category.ALL)).items() if kwh}
        candidates = [
            bounds
            for bounds in windows
            if {start for start in with_energy if _in_windows(start, (bounds,))} == {bounds[0]}
        ]
        if not candidates:
            return []
        categories = [
            await stored_rows(category)
            for other, category in IMPORTED_STATISTICS
            if other is metric and category is not Category.ALL
        ]
        return [
            bounds
            for bounds in candidates
            if any(
                {s for s, kwh in rows.items() if kwh and _in_windows(s, (bounds,))} == {bounds[0]}
                for rows in categories
            )
        ]

    async def _async_stale_total_starts(
        self,
        metric: Metric,
        supplied: Mapping[datetime, Decimal],
        hourly_windows: Sequence[tuple[datetime, datetime]],
        daily_windows: Sequence[tuple[datetime, datetime]],
        past_windows: Sequence[tuple[datetime, datetime]],
        range_start: datetime,
        range_end: datetime,
    ) -> frozenset[datetime]:
        """Return the stored fallback hours of the total that v3 now replaces (#577).

        The thermal analysis fallback writes only ``all``. The v3 endpoints
        also supply the categories. So a stored ``all`` hour without a
        category row at the same hour comes from the fallback. A real v3 hour
        that a later response omits has category rows, and stays.

        This is an inference, because the recorder does not store the source
        of a row. A real v3 hour that v3 sent without any valid category value
        looks the same as a fallback hour.
        """
        if not hourly_windows and not daily_windows:
            return frozenset()

        async def stored_starts(category: Category) -> set[datetime]:
            sid = statistic_id(self._host.appliance_code, metric, category)
            stored = await self._store.async_read(sid, range_start, range_end)
            return {row.start for row in stored.inside}

        candidates = {
            start
            for start in await stored_starts(Category.ALL) - supplied.keys()
            if _in_windows(start, hourly_windows) or _in_windows(start, daily_windows)
        }
        if not candidates:
            return frozenset()
        v3_starts: set[datetime] = set()
        energy: set[datetime] = set()
        for other, category in IMPORTED_STATISTICS:
            if other is metric and category is not Category.ALL:
                sid = statistic_id(self._host.appliance_code, metric, category)
                got = await self._store.async_read(sid, range_start, range_end)
                v3_starts |= {row.start for row in got.inside}
                energy |= {row.start for row in got.inside if row.state}
        # Daily rows are not evidence of a v3 hour. Look at all categories
        # together: with hourly data, one category can have only one row
        # with energy.
        v3_starts -= _stale_daily_starts(supplied, energy, past_windows)
        stale = candidates - v3_starts
        for bounds in daily_windows:
            if any(_in_windows(start, (bounds,)) for start in candidates & v3_starts):
                # Real v3 hours are stored: the daily total is not written, so
                # the fallback hours must stay.
                stale = {start for start in stale if not _in_windows(start, (bounds,))}
        return frozenset(stale)

    async def _async_write(
        self,
        key: tuple[Metric, Category],
        points: Sequence[EnergyPoint],
        range_start: datetime,
        range_end: datetime,
        *,
        fallback_windows: Mapping[datetime, tuple[datetime, datetime]] | None = None,
        thermal_starts: set[datetime] | None = None,
        stale_starts: frozenset[datetime] = frozenset(),
        hourly_past_windows: Sequence[tuple[datetime, datetime]] = (),
    ) -> tuple[set[datetime], set[date]]:
        metric, category = key
        if is_mean_metric(metric):
            return await self._async_write_mean(
                key,
                points,
                range_start,
                range_end,
                fallback_windows=fallback_windows,
            )
        sid = statistic_id(self._host.appliance_code, metric, category)
        stored = await self._store.async_read(sid, range_start, range_end)
        used_fallback_starts: set[datetime] = set()
        used_thermal_days: set[date] = set()
        effective_points: Sequence[EnergyPoint] = points
        if fallback_windows or thermal_starts:
            stored_starts = {row.start for row in stored.inside}
            filtered: list[EnergyPoint] = []
            for point in points:
                if thermal_starts and point.start_utc in thermal_starts:
                    # Never overwrite pre-existing stored rows (e.g. v3 hourly)
                    # with thermal fallback values; only fill missing hours.
                    if point.start_utc in stored_starts:
                        continue
                    used_thermal_days.add(point.start_utc.date())
                    filtered.append(point)
                    continue
                day_window = fallback_windows.get(point.start_utc) if fallback_windows else None
                if day_window is not None:
                    day_start, day_end = day_window
                    if any(
                        day_start <= row.start < day_end
                        and row.start != point.start_utc
                        and row.start not in stale_starts
                        for row in stored.inside
                    ):
                        # Existing hourly rows are stored for this day: never
                        # overwrite midnight or double-count against them.
                        continue
                    used_fallback_starts.add(point.start_utc)
                filtered.append(point)
            if not filtered:
                return set(), set()
            effective_points = filtered
        stale = stale_starts | _stale_daily_starts(
            {point.start_utc: point.kwh for point in points},
            {row.start for row in stored.inside if row.state},
            hourly_past_windows,
        )
        if stale:
            # The recorder has no call to delete one row. A row of 0 kWh adds
            # nothing to the day, and plan_reimport moves the later sums.
            effective_points = [
                *effective_points,
                *(EnergyPoint(start, metric, category, Decimal(0)) for start in sorted(stale)),
            ]
        plan = plan_reimport(
            effective_points,
            stored.baseline,
            stored.inside,
            (stored.first_after,) if stored.first_after is not None else (),
            range_start=range_start,
            range_end=range_end,
        )
        if plan.adjust_from is None and stored.matches(plan.rows_in_range):
            return used_fallback_starts, used_thermal_days
        if stale:
            _LOGGER.debug("Replacing %d fallback rows of %s_%s", len(stale), metric, category)
        # Write the range and move the later rows with one adjust call. Do not
        # also write plan.rows_after: that would add the delta two times.
        await self._store.async_write(
            build_metadata(sid, statistic_name(self._entry.title, metric, category)),
            plan.rows_in_range,
            plan.adjust_from,
            plan.delta,
        )
        self.status.rows_written += len(plan.rows_in_range)
        self.status.statistics.add(sid)
        return used_fallback_starts, used_thermal_days

    async def _async_write_mean(
        self,
        key: tuple[Metric, Category],
        points: Sequence[EnergyPoint],
        range_start: datetime,
        range_end: datetime,
        *,
        fallback_windows: Mapping[datetime, tuple[datetime, datetime]] | None = None,
    ) -> tuple[set[datetime], set[date]]:
        """Write dimensionless ARITHMETIC mean rows (e.g. COP, #563)."""
        metric, category = key
        sid = statistic_id(self._host.appliance_code, metric, category)
        stored = await self._store.async_read_mean(sid, range_start, range_end)
        used_fallback_starts: set[datetime] = set()
        effective_points: Sequence[EnergyPoint] = points
        if fallback_windows:
            filtered: list[EnergyPoint] = []
            for point in points:
                day_window = fallback_windows.get(point.start_utc)
                if day_window is not None:
                    day_start, day_end = day_window
                    if any(
                        day_start <= row.start < day_end and row.start != point.start_utc
                        for row in stored
                    ):
                        # Existing hourly COP rows are stored for this day: never
                        # overwrite midnight with a daily fallback value.
                        continue
                    used_fallback_starts.add(point.start_utc)
                filtered.append(point)
            if not filtered:
                return set(), set()
            effective_points = filtered
        planned = plan_mean_rows(
            effective_points,
            range_start=range_start,
            range_end=range_end,
        )
        if not planned:
            return used_fallback_starts, set()
        stored_by_start = {row.start: row.mean for row in stored}
        if all(
            row.start in stored_by_start
            and abs(float(stored_by_start[row.start]) - float(row.mean)) < 1e-9
            for row in planned
        ):
            return used_fallback_starts, set()
        await self._store.async_write_mean(
            build_mean_metadata(sid, statistic_name(self._entry.title, metric, category)),
            planned,
        )
        self.status.rows_written += len(planned)
        self.status.statistics.add(sid)
        return used_fallback_starts, set()

    # -- repairs -------------------------------------------------------------

    @callback
    def async_stop_permanently(self, err: _StopSync) -> None:
        """Stop the sync after a permanent error found outside a run (service)."""
        self._stop(err)

    def _stop(self, err: _StopSync) -> None:
        self.status.stopped = True
        self.status.last_error = (err.kind, err.code)
        self._notify()
        _LOGGER.error(
            "The energy service refused the requests (%s, code=%s); "
            "the energy history sync stops until the next restart",
            err.kind,
            err.code,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{err.repair}_{self._entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=err.repair,
        )

    def _delete_repairs(self) -> None:
        async_delete_repairs(self.hass, self._entry.entry_id)


@callback
def async_delete_repairs(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the energy repair issues of an entry."""
    for key in _REPAIRS:
        ir.async_delete_issue(hass, DOMAIN, f"{key}_{entry_id}")


async def async_setup_entry_sync(
    hass: HomeAssistant, entry: ConfigEntry, host: SyncHost,
) -> EnergyHistorySync | None:
    """Build and start the sync of ``entry``, or return None when it is off."""
    sync = async_build_entry_sync(hass, entry, host)
    if sync is not None:
        await sync.async_start()
    return sync


@callback
def async_build_entry_sync(
    hass: HomeAssistant, entry: ConfigEntry, host: SyncHost,
) -> EnergyHistorySync | None:
    """Build the sync of ``entry`` without a start, or return None when it is off.

    The setup builds the sync before the platforms, so that the sensor
    platform can add the energy-history sensors, and starts it after them.
    """
    if not entry.options.get(CONF_ENERGY_HISTORY, DEFAULT_ENERGY_HISTORY):
        # Option off: forget the progress, so that turning it on again (for
        # example after the statistics were deleted) imports everything.
        cleared = clear_progress(entry.data)
        if cleared is not None:
            hass.config_entries.async_update_entry(entry, data=cleared)
        return None
    if not energy_history_available(entry.data.get(CONF_REGION, DEFAULT_REGION)):
        return None
    return EnergyHistorySync(hass, entry, host)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

def _refuse(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


async def _async_handle_import(call: ServiceCall) -> None:
    hass = call.hass
    rule = LABEL_TIME_RULE
    if rule is None:
        raise _refuse("time_rule_unknown")
    host = hass.data.get(DOMAIN, {}).get(call.data[ATTR_CONFIG_ENTRY_ID])
    if host is None:
        raise _refuse("entry_not_loaded")
    sync: EnergyHistorySync | None = getattr(host, "energy_sync", None)
    if not host.session.policy.allows_background_polling:
        # Phone app mode uses the account only at setup (#278 note 1).
        raise _refuse("phone_app_mode")
    if sync is None or not sync.enabled:
        raise _refuse("energy_history_disabled")
    if not sync.started:
        raise _refuse("energy_history_not_started")
    entry = hass.config_entries.async_get_entry(call.data[ATTR_CONFIG_ENTRY_ID])
    if entry is not None and not is_import_owner(hass, entry):
        raise _refuse("duplicate_appliance")
    if sync.status.stopped:
        raise _refuse("energy_history_stopped")
    start: date = call.data[ATTR_START]
    end: date = call.data[ATTR_END]
    if start > end:
        raise _refuse("invalid_range")
    if end >= sync.today(rule):
        raise _refuse("end_not_before_today")
    if (end - start).days + 1 > MAX_IMPORT_DAYS:
        raise _refuse("range_too_long")
    try:
        first = await sync.async_get_start_day()
    except _StopSync as err:
        sync.async_stop_permanently(err)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="start_date_failed",
        ) from err
    except (
        EnergyCloudError,
        AuthError,
        ApiError,
        aiohttp.ClientError,
        TimeoutError,
    ) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="start_date_failed",
        ) from err
    if first is not None and start < first:
        raise _refuse("before_start_date")
    sync.async_schedule_import(start, end)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register ``iletcomfort.import_energy_history`` (one time)."""
    if hass.services.has_service(DOMAIN, SERVICE_IMPORT_ENERGY_HISTORY):
        return
    # HA 2026.10+ types the schema as probatio.Schema; the integration supports
    # versions that need a voluptuous.Schema (see config_flow.py).
    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_ENERGY_HISTORY,
        _async_handle_import,
        schema=cast(Any, SERVICE_SCHEMA),
    )


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

def diagnostics_block(sync: EnergyHistorySync | None, entry: ConfigEntry) -> dict[str, Any]:
    """Return the ``energy_history`` diagnostics block.

    It has counts, codes, dates and the host. It never has an energy value,
    the serial or the token.
    """
    return build_diagnostics_block(
        status=sync.status if sync is not None else None,
        enabled=bool(entry.options.get(CONF_ENERGY_HISTORY, DEFAULT_ENERGY_HISTORY)),
        available=energy_history_available(entry.data.get(CONF_REGION, DEFAULT_REGION)),
        rule=LABEL_TIME_RULE,
        active_host=sync.active_host if sync is not None else None,
        entry_data=entry.data,
    )


def sensor_attributes(sync: EnergyHistorySync, entry: ConfigEntry) -> dict[str, Any]:
    """Return the attributes of the "Energy history status" sensor.

    Only dates, counts, codes, the host and fixed words. Never an energy
    value, the serial or the token.
    """
    return build_sensor_attributes(
        status=sync.status,
        active_host=sync.active_host,
        scheduled=sync.scheduled,
        entry_data=entry.data,
    )


__all__ = [
    "CANDIDATE_RULE_EUROPE_WARSAW",
    "CANDIDATE_RULE_FIXED_UTC1",
    "IMPORTED_STATISTICS",
    "LABEL_TIME_RULE",
    "LOOKBACK_DAYS",
    "MAX_IMPORT_DAYS",
    "REPAIR_REGION",
    "REPAIR_SIGNATURE",
    "REQUEST_DELAY_SECONDS",
    "SERVICE_IMPORT_ENERGY_HISTORY",
    "SYNC_INTERVAL",
    "SYNC_STATES",
    "RETRY_DELAYS_SECONDS",
    "MAX_DAY_FAILURES",
    "EnergyHistorySync",
    "SyncStatus",
    "async_delete_repairs",
    "async_build_entry_sync",
    "async_setup_entry_sync",
    "async_setup_services",
    "diagnostics_block",
    "is_import_owner",
    "energy_history_available",
    "parse_start_date",
    "sensor_attributes",
    "sync_state",
    "statistic_name",
]

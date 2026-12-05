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
without a new point keeps its state (unknown is not zero), and the rows after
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
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Protocol, TypeVar, cast
from zoneinfo import ZoneInfo

import requests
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
    CONF_ENERGY_BACKFILL_FAILURES,
    CONF_ENERGY_BACKFILL_SKIPPED,
    CONF_ENERGY_HISTORY,
    CONF_REGION,
    DEFAULT_ENERGY_HISTORY,
    DEFAULT_REGION,
    DOMAIN,
)
from .energy_cloud import (
    ENERGY_HOSTS,
    EnergyApiError,
    EnergyAuthError,
    EnergyCloudClient,
    EnergyCloudError,
    EnergyRegionError,
    EnergyResponseError,
    EnergySignatureError,
    EnergyTokenMissingError,
    EnergyTransportError,
)
from .energy_history import (
    Category,
    EnergyPoint,
    Metric,
    ParseResult,
    RequestWindow,
    TimeRule,
    merge_results,
    parse_hourly,
)
from .energy_statistics import (
    UNIT_KWH,
    Baseline,
    RowPlan,
    build_metadata,
    plan_reimport,
    statistic_id,
)
from .session import AuthError, DollinSessionManager

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticMetaData

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")

# The vendor label time zone (#281 / #265): winter active-hour check (12:00
# non-zero at 11:09 UTC), 24-hour 2026-10-25 day, and 7-day summer outdoor-temp
# profile (2026-09-15..21, Poland) rule out DST (UTC+2) and confirm fixed UTC+1
# start-of-hour.
#: UTC+1 all year. POSIX sign inversion: ``Etc/GMT-1`` is UTC+1.
CANDIDATE_RULE_FIXED_UTC1: Final[TimeRule] = TimeRule.local_start(ZoneInfo("Etc/GMT-1"))
#: CET in winter and CEST in summer (historical candidate before #281).
CANDIDATE_RULE_EUROPE_WARSAW: Final[TimeRule] = TimeRule.local_start(ZoneInfo("Europe/Warsaw"))

LABEL_TIME_RULE: TimeRule | None = CANDIDATE_RULE_FIXED_UTC1

#: Days that each run reads again: today and the days before it. The vendor's
#: late-change behaviour is not known yet (#281), so the window is safe and wide.
LOOKBACK_DAYS: Final = 3
#: Delay between two energy requests of one run (rate limit).
REQUEST_DELAY_SECONDS: Final = 2.0
#: Interval of the incremental sync in HA primary mode.
SYNC_INTERVAL: Final = timedelta(hours=1)
#: The backfill never starts more than this many days before today. A start
#: date that is older is a guard against a wrong value, not a known limit.
MAX_BACKFILL_DAYS: Final = 3660
#: Maximum number of days in one service call (about 12 minutes at 2 s each).
MAX_IMPORT_DAYS: Final = 366
#: A backfill day that fails in this many runs one after the other is skipped.
MAX_DAY_FAILURES: Final = 3
#: Waits before the retries of one request after a transport error, an HTTP
#: 5xx or ``errorCode 500`` (#278 note 5). Other errors are not retried.
RETRY_DELAYS_SECONDS: Final = (5.0, 15.0)
#: Longest wait for the recorder to commit one write.
RECORDER_TIMEOUT_SECONDS: Final = 300.0

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)

#: The statistics that are imported (#275, #281). The two parts of the thermal
#: total (``thermal_produce``, ``thermal_reproduce``) are provisional and are
#: never written (#278 note 8).
IMPORTED_STATISTICS: Final[tuple[tuple[Metric, Category], ...]] = (
    *(
        (Metric.ELECTRICITY, category)
        for category in (
            Category.ALL,
            Category.HEAT,
            Category.DHW,
            Category.COOL,
            Category.IBH,
            Category.TBH,
            Category.OTHERS,
        )
    ),
    *(
        (Metric.THERMAL_ALL_PRODUCE, category)
        for category in (Category.ALL, Category.HEAT, Category.DHW, Category.COOL)
    ),
)
_IMPORTED: Final = frozenset(IMPORTED_STATISTICS)

# Display names only. The statistic IDs come from energy_statistics and do not
# change when a name changes.
_METRIC_NAMES: Final[Mapping[Metric, str]] = {
    Metric.ELECTRICITY: "electricity",
    Metric.THERMAL_ALL_PRODUCE: "thermal energy",
}
_CATEGORY_NAMES: Final[Mapping[Category, str]] = {
    Category.ALL: "total",
    Category.HEAT: "heating",
    Category.DHW: "hot water",
    Category.COOL: "cooling",
    Category.IBH: "backup heater",
    Category.TBH: "tank heater",
    Category.OTHERS: "other",
}

_PROGRESS_KEYS: Final = (
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_BACKFILL_FAILURES,
    CONF_ENERGY_BACKFILL_SKIPPED,
)

REPAIR_SIGNATURE: Final = "energy_signature_rejected"
REPAIR_REGION: Final = "energy_region_rejected"
_REPAIRS: Final = (REPAIR_SIGNATURE, REPAIR_REGION)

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

_START_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:$|[ T])")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def energy_history_available(region: str) -> bool:
    """Return True when the import can be offered for an account in ``region``.

    The region must have energy hosts, and the vendor label rule must be set
    (it is not decided yet, #281).
    """
    return LABEL_TIME_RULE is not None and region in ENERGY_HOSTS


def parse_start_date(data: Any) -> date | None:
    """Return the date of a ``getStartDateForSn`` ``data`` value, or None.

    The #265 run shows that ``data`` is a string; its format is not known.
    Only a leading ``YYYY-MM-DD`` (alone, or before a space or ``T``) is
    accepted. Any other value gives None.
    """
    if not isinstance(data, str):
        return None
    match = _START_DATE.match(data.strip())
    if match is None:
        return None
    try:
        return date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return None


def statistic_name(title: str, metric: Metric, category: Category) -> str:
    """Return the display name of a statistic, for example "Heat pump electricity heating"."""
    return f"{title} {_METRIC_NAMES[metric]} {_CATEGORY_NAMES[category]}"


def _same_rows(new: Sequence[RowPlan], stored: Sequence[RowPlan]) -> bool:
    if len(new) != len(stored):
        return False
    return all(
        a.start == b.start
        and abs(float(a.state) - float(b.state)) < 1e-9
        and abs(float(a.sum) - float(b.sum)) < 1e-9
        for a, b in zip(new, stored, strict=True)
    )


# ---------------------------------------------------------------------------
# Statistics store (the recorder boundary)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class StoredRange:
    """The stored rows that a re-import of ``[range_start, range_end)`` needs.

    ``baseline`` is the ``sum`` before the range (None when no row is before
    it), ``inside`` the stored rows in the range, and ``first_after`` the
    first stored row after it. Values are not in the ``repr``.
    """

    baseline: Baseline | None
    inside: tuple[RowPlan, ...]
    first_after: RowPlan | None


class StatisticsStore(Protocol):
    """Reads and writes the rows of one external statistic."""

    async def async_read(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> StoredRange:
        """Return the stored rows around ``[range_start, range_end)``."""

    async def async_write(
        self,
        metadata: StatisticMetaData,
        rows: Sequence[RowPlan],
        adjust_from: datetime | None,
        delta: Decimal,
    ) -> None:
        """Write ``rows``, add ``delta`` to every row from ``adjust_from``, and wait."""


class StatisticsNotStoredError(HomeAssistantError):
    """The rows of a write are not in the database after the commit."""


class RecorderTimeoutError(HomeAssistantError):
    """The recorder did not commit a write in ``RECORDER_TIMEOUT_SECONDS``."""


def _row_from_recorder(row: Mapping[str, Any]) -> RowPlan:
    state, row_sum = row.get("state"), row.get("sum")
    if state is None or row_sum is None:
        raise ValueError("a stored statistics row has no state or sum")
    return RowPlan(
        datetime.fromtimestamp(row["start"], UTC),
        Decimal(repr(float(state))),
        Decimal(repr(float(row_sum))),
    )


class RecorderStatisticsStore:
    """The statistics store of the Home Assistant recorder.

    The reads run in the recorder executor. ``async_write`` waits until the
    recorder has committed the write, so that the next read sees it and the
    backfill progress is saved only after the rows are in the database.
    """

    _TYPES: Final = {"state", "sum"}

    def __init__(self, hass: HomeAssistant, *, timeout: float = RECORDER_TIMEOUT_SECONDS) -> None:
        self._hass = hass
        self._timeout = timeout

    async def async_read(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> StoredRange:
        from homeassistant.helpers.recorder import get_instance

        result: StoredRange = await get_instance(self._hass).async_add_executor_job(
            self._read, statistic_id, range_start, range_end,
        )
        return result

    def _during(
        self, statistic_id: str, start: datetime, end: datetime | None,
    ) -> list[RowPlan]:
        from homeassistant.components.recorder.statistics import statistics_during_period

        rows = statistics_during_period(
            self._hass, start, end, {statistic_id}, "hour", None, self._TYPES,  # type: ignore[arg-type]
        )
        return [_row_from_recorder(row) for row in rows.get(statistic_id, [])]

    def _read(self, statistic_id: str, range_start: datetime, range_end: datetime) -> StoredRange:
        from homeassistant.components.recorder.statistics import get_last_statistics

        last = get_last_statistics(
            self._hass, 1, statistic_id, False, self._TYPES,  # type: ignore[arg-type]
        ).get(statistic_id, [])
        if not last:
            return StoredRange(None, (), None)
        newest = _row_from_recorder(last[0])
        if newest.start < range_start:
            # The common case for a backfill: the range comes after every row.
            return StoredRange(Baseline(newest.start, newest.sum), (), None)
        inside = tuple(self._during(statistic_id, range_start, range_end))
        first_after: RowPlan | None = None
        if newest.start >= range_end:
            later = self._during(statistic_id, range_end, range_end + timedelta(days=31))
            if not later:
                later = self._during(statistic_id, range_end, None)
            first_after = later[0] if later else None
        anchor = inside[0] if inside else first_after
        if anchor is None:  # pragma: no cover - newest is at or after range_start
            raise ValueError("stored statistics changed during the read")
        # The recorder has no "last row before a time" query. The sum before
        # the range is the sum of the first stored row at or after the range
        # start, minus its own state.
        return StoredRange(
            Baseline(range_start - _HOUR, anchor.sum - anchor.state), inside, first_after,
        )

    async def async_write(
        self,
        metadata: StatisticMetaData,
        rows: Sequence[RowPlan],
        adjust_from: datetime | None,
        delta: Decimal,
    ) -> None:
        from homeassistant.helpers.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )

        data = [row.as_statistic_data() for row in rows]
        if data:
            async_add_external_statistics(self._hass, metadata, data)
        from homeassistant.components.recorder.tasks import SynchronizeTask

        instance = get_instance(self._hass)
        if adjust_from is not None:
            instance.async_adjust_statistics(
                metadata["statistic_id"], adjust_from, float(delta), UNIT_KWH,
            )
        # Do not use ``instance.async_block_till_done()``: it returns at once
        # when the queue is empty, and the recorder thread can have taken the
        # import task from the queue but not finished it. The queue is FIFO
        # and has one worker, so this task completes after the import and the
        # adjust tasks above.
        done: asyncio.Future[None] = self._hass.loop.create_future()
        instance.queue_task(SynchronizeTask(done))
        try:
            async with asyncio.timeout(self._timeout):
                await done
        except TimeoutError:
            raise RecorderTimeoutError(
                "The recorder did not commit the energy statistics in time"
            ) from None
        if rows:
            # Read the last row back before the caller saves any progress.
            last = max(rows, key=lambda row: row.start)
            stored = await instance.async_add_executor_job(
                self._stored_row, metadata["statistic_id"], last.start,
            )
            if stored is None or abs(float(stored.sum) - float(last.sum)) > 1e-6:
                raise StatisticsNotStoredError(
                    "The energy statistics are not in the database after the commit"
                )

    def _stored_row(self, statistic_id: str, start: datetime) -> RowPlan | None:
        rows = self._during(statistic_id, start, start + _HOUR)
        return rows[0] if rows else None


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
    """The calls of ``EnergyCloudClient`` that the sync uses (blocking)."""

    @property
    def active_host(self) -> str | None: ...

    def get_start_date(self, sn: str) -> Any: ...

    def get_hour_info_list(self, sn: str, day: date) -> Any: ...

    def close(self) -> None: ...


@dataclass
class SyncStatus:
    """What diagnostics show about the sync. It holds no value and no serial."""

    running: bool = False
    #: True while the backfill imports old days (a part of ``running``).
    backfilling: bool = False
    stopped: bool = False
    reason: str | None = None
    last_sync: datetime | None = None
    last_success: datetime | None = None
    last_error: tuple[str, int | None] | None = None
    requests: int = 0
    days: int = 0
    rows_written: int = 0
    skipped_days: int = 0
    statistics: set[str] = field(default_factory=set)
    parse_issues: Counter[str] = field(default_factory=Counter)


#: The states of the "Energy history status" sensor and of ``diagnostics_block``.
#: Permanent: they are the ENUM options and have translations (strings.json).
SYNC_STATES: Final = ("idle", "running", "backfilling", "error", "stopped", "not_running")

#: Reasons for which the sync does not run (until a restart, a reload or a change).
#: ``no_start_date`` and ``start_date_unparsable`` are not here: the lookback
#: still runs with them.
_NOT_RUNNING_REASONS: Final = frozenset(
    {"time_rule_unknown", "disabled", "duplicate_appliance", "recorder_not_loaded", "no_serial"}
)


def sync_state(status: SyncStatus | None) -> str:
    """Return the state of the sync (one of ``SYNC_STATES``). None: no sync."""
    if status is None:
        return "not_running"
    if status.stopped:
        return "stopped"
    if status.running:
        return "backfilling" if status.backfilling else "running"
    if status.reason in _NOT_RUNNING_REASONS:
        return "not_running"
    if status.last_error is not None:
        return "error"
    return "idle"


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
    requests.RequestException,
    ValueError,
    HomeAssistantError,
)
# Only an energy-service error (an EnergyCloudError that is not auth and not
# permanent) is a failure of one day: it counts toward MAX_DAY_FAILURES, and
# the lookback still runs after it. A recorder error or a ValueError ends the
# whole pass without a count: the stored rows can be partly written, so no
# day is skipped and the lookback does not read them in the same pass.


def _retryable(err: Exception) -> bool:
    """Return True for a transport error, an HTTP 5xx or ``errorCode 500`` only.

    Never for auth (14005/12001, no token), 3014, 3114016 or 3010.
    """
    if isinstance(
        err,
        EnergyAuthError | EnergySignatureError | EnergyRegionError | EnergyTokenMissingError,
    ):
        return False
    # Not a raw requests error: the energy client wraps its own transport
    # errors as EnergyTransportError. A raw one comes from the coordinator's
    # re-auth login, and a retry would log in again.
    if isinstance(err, EnergyTransportError):
        return True
    if isinstance(err, EnergyResponseError):
        return err.http_status is None or err.http_status >= 500
    if isinstance(err, EnergyApiError):
        return err.code == 500
    return False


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


def _classify_current() -> tuple[str, int | None]:
    """Classify the exception that is being handled."""
    err = sys.exc_info()[1]
    return _classify(err) if isinstance(err, Exception) else ("unexpected", None)


def _classify(err: Exception) -> tuple[str, int | None]:
    """Return ``(kind, code)`` of an error that a later run can repair.

    The subclasses of ``EnergyApiError`` come first (#278 note 3).
    """
    code = getattr(err, "code", None)
    code = code if isinstance(code, int) and not isinstance(code, bool) else None
    if isinstance(err, EnergyTokenMissingError):
        return "token_missing", code
    if isinstance(err, EnergyAuthError):
        return "auth", code
    if isinstance(err, EnergyApiError):
        return "api", code
    if isinstance(err, EnergyResponseError):
        return "response", None
    if isinstance(err, EnergyTransportError | requests.RequestException):
        return "transport", None
    if isinstance(err, AuthError):  # the re-auth login of the coordinator failed
        return "auth", None
    if isinstance(err, ApiError):
        return "api", None
    if isinstance(err, ValueError):
        return "plan", None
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
            region = entry.data.get(CONF_REGION, DEFAULT_REGION)
            client = EnergyCloudClient(
                None,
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
        # Held by the blocking client calls and by close(), so close() waits
        # for a request that is still running in the executor.
        self._client_lock = threading.Lock()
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
        await self.hass.async_add_executor_job(self._close_client)

    def _close_client(self) -> None:
        with self._client_lock:
            self._client.close()

    def _call_client(self, func: Callable[..., T], *args: Any) -> T:
        with self._client_lock:
            return func(*args)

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
        except Exception as err:  # noqa: BLE001 - keep the background task alive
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
        first = today - (LOOKBACK_DAYS - 1) * _DAY
        await self._async_import_days([first + i * _DAY for i in range(LOOKBACK_DAYS)], rule, serial)
        if backfill_error is not None:
            raise backfill_error

    async def _async_backfill(self, rule: TimeRule, serial: str, today: date) -> None:
        end = today - LOOKBACK_DAYS * _DAY  # the lookback window covers the rest
        done = self.backfill_day
        if done is None:
            start = await self._async_start_day(serial)
            if start is None:
                return
            first = max(start, today - MAX_BACKFILL_DAYS * _DAY)
        else:
            first = done + _DAY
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
            except EnergyCloudError:
                count = self._record_day_failure(day)
                if count < MAX_DAY_FAILURES:
                    raise
                kind, code = _classify_current()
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
        failures = self._entry.data.get(CONF_ENERGY_BACKFILL_FAILURES)
        count = 1
        if isinstance(failures, Mapping) and failures.get("day") == day.isoformat():
            previous = failures.get("count")
            count = (previous if isinstance(previous, int) else 0) + 1
        self.hass.config_entries.async_update_entry(
            self._entry,
            data={
                **self._entry.data,
                CONF_ENERGY_BACKFILL_FAILURES: {"day": day.isoformat(), "count": count},
            },
        )
        return count

    def _save_progress(self, day: date, *, skipped: bool = False) -> None:
        data = {k: v for k, v in self._entry.data.items() if k != CONF_ENERGY_BACKFILL_FAILURES}
        data[CONF_ENERGY_BACKFILL_DAY] = day.isoformat()
        if skipped:
            previous = data.get(CONF_ENERGY_BACKFILL_SKIPPED)
            data[CONF_ENERGY_BACKFILL_SKIPPED] = (previous if isinstance(previous, int) else 0) + 1
        self.hass.config_entries.async_update_entry(self._entry, data=data)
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
            data = await self._async_request(self._client.get_start_date, serial)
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

    async def _async_request(self, func: Callable[..., T], *args: Any) -> T:
        """Send one energy request, with bounded retries (#278 note 5)."""
        attempt = 0
        while True:
            try:
                return await self._async_request_once(func, *args)
            except Exception as err:
                if attempt >= len(RETRY_DELAYS_SECONDS) or not _retryable(err):
                    raise
                delay = RETRY_DELAYS_SECONDS[attempt]
                attempt += 1
                kind, code = _classify(err)
                _LOGGER.debug(
                    "Energy request failed (%s, code=%s); retry %d in %.0f s",
                    kind, code, attempt, delay,
                )
                await self._sleep(delay)

    async def _async_request_once(self, func: Callable[..., T], *args: Any) -> T:
        """Send one energy request: rate limit, lock, executor and the session rules."""
        async with self._request_lock:
            # Rate limit: at least ``request_delay`` between two requests of
            # this entry, also across runs and service calls.
            if self._last_request_at is not None:
                wait = self._delay - (time.monotonic() - self._last_request_at)
                if wait > 0:
                    await self._sleep(wait)
            self._last_request_at = time.monotonic()
            self.status.requests += 1
            use_async = getattr(self._client, "uses_async_transport", False) is True
            async_method: Callable[..., Awaitable[T]] | None = (
                getattr(self._client, f"async_{func.__name__}", None)
                if use_async
                else None
            )
            call = functools.partial(self._call_client, func, *args)
            try:
                if (
                    self._host.session.policy.allows_background_polling
                    and self._reauth_available
                ):
                    # HA primary: the coordinator's single-flight re-auth on
                    # 14005/12001. A 500 is an EnergyApiError and never logs in.
                    token_before = self._host.client.access_token
                    first_errors: list[BaseException] = []

                    def tracked() -> T:
                        try:
                            return call()
                        except BaseException as err:
                            first_errors.append(err)
                            raise

                    async def tracked_async() -> T:
                        assert async_method is not None
                        try:
                            return await async_method(*args)
                        except BaseException as err:
                            first_errors.append(err)
                            raise

                    try:
                        if async_method is not None:
                            return await self._host.session.async_run_authenticated_coro(
                                tracked_async, reason="energy history",
                            )
                        return await self._host.session.async_run_authenticated(
                            tracked, reason="energy history",
                        )
                    except BaseException:
                        # The first attempt was rejected, so the session tried
                        # a re-auth (it can have failed with a network error
                        # and an unchanged token). It is used for this pass.
                        if first_errors and isinstance(first_errors[0], AuthError):
                            self._reauth_available = False
                        raise
                    finally:
                        if self._host.client.access_token != token_before:
                            self._reauth_available = False
                # Phone app mode (never log in, #278 note 1), or the one
                # re-auth of this pass is used: an auth error ends the pass.
                if async_method is not None:
                    return await async_method(*args)
                result: T = await self.hass.async_add_executor_job(call)
                return result
            except (EnergySignatureError, EnergyRegionError) as err:
                raise self._permanent(err) from None

    def _permanent(self, err: EnergyCloudError) -> _StopSync:
        if isinstance(err, EnergySignatureError):
            return _StopSync("signature", err.code, REPAIR_SIGNATURE)
        return _StopSync("region", err.code, REPAIR_REGION)

    async def _async_import_days(self, days: Sequence[date], rule: TimeRule, serial: str) -> None:
        """Read ``days`` in date order, join them and write them as one range."""
        results: list[ParseResult] = []
        windows: list[RequestWindow] = []
        for day in days:
            data = await self._async_request(self._client.get_hour_info_list, serial, day)
            window = RequestWindow.local_day(day, rule.tz)
            result = parse_hourly(data, window, rule)
            self.status.parse_issues.update(kind.value for kind in result.counts().elements())
            results.append(result)
            windows.append(window)
        merged = merge_results(results)
        range_start = windows[0].point_range(rule)[0]
        range_end = windows[-1].point_range(rule)[1]
        now = self._now()
        grouped: dict[tuple[Metric, Category], list[EnergyPoint]] = {}
        for point in merged.points:
            key = (point.metric, point.category)
            # Provisional metrics and unknown pairs are never written; an hour
            # that has not ended yet is written by a later run.
            if key not in _IMPORTED or point.start_utc + _HOUR > now:
                continue
            grouped.setdefault(key, []).append(point)
        for key in IMPORTED_STATISTICS:
            points = grouped.get(key)
            if points:
                await self._async_write(key, points, range_start, range_end)
        self.status.days += len(days)

    async def _async_write(
        self,
        key: tuple[Metric, Category],
        points: Sequence[EnergyPoint],
        range_start: datetime,
        range_end: datetime,
    ) -> None:
        metric, category = key
        sid = statistic_id(self._host.appliance_code, metric, category)
        stored = await self._store.async_read(sid, range_start, range_end)
        plan = plan_reimport(
            points,
            stored.baseline,
            stored.inside,
            (stored.first_after,) if stored.first_after is not None else (),
            range_start=range_start,
            range_end=range_end,
        )
        if plan.adjust_from is None and _same_rows(plan.rows_in_range, stored.inside):
            return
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
        if any(key in entry.data for key in _PROGRESS_KEYS):
            hass.config_entries.async_update_entry(
                entry, data={k: v for k, v in entry.data.items() if k not in _PROGRESS_KEYS},
            )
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
    except (EnergyCloudError, AuthError, ApiError, requests.RequestException) as err:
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

def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def diagnostics_block(sync: EnergyHistorySync | None, entry: ConfigEntry) -> dict[str, Any]:
    """Return the ``energy_history`` diagnostics block.

    It has counts, codes, dates and the host. It never has an energy value,
    the serial or the token.
    """
    rule = LABEL_TIME_RULE
    status = sync.status if sync is not None else SyncStatus()
    state = sync_state(sync.status if sync is not None else None)
    return {
        "enabled": bool(entry.options.get(CONF_ENERGY_HISTORY, DEFAULT_ENERGY_HISTORY)),
        "available": energy_history_available(entry.data.get(CONF_REGION, DEFAULT_REGION)),
        "time_rule": rule.name if rule is not None else None,
        "time_zone": str(rule.tz) if rule is not None else None,
        "lookback_days": LOOKBACK_DAYS,
        "state": state,
        "stopped": status.stopped,
        "reason": status.reason,
        "host": sync.active_host if sync is not None else None,
        "last_sync": _iso(status.last_sync),
        "last_success": _iso(status.last_success),
        "last_backfill_day": entry.data.get(CONF_ENERGY_BACKFILL_DAY),
        "failed_backfill_day": entry.data.get(CONF_ENERGY_BACKFILL_FAILURES),
        "last_error": (
            {"kind": status.last_error[0], "code": status.last_error[1]}
            if status.last_error is not None
            else None
        ),
        "counts": {
            "requests": status.requests,
            "days": status.days,
            "rows_written": status.rows_written,
            "skipped_days": entry.data.get(CONF_ENERGY_BACKFILL_SKIPPED, 0),
            "statistics": len(status.statistics),
            "parse_issues": dict(sorted(status.parse_issues.items())),
        },
    }


def sensor_attributes(sync: EnergyHistorySync, entry: ConfigEntry) -> dict[str, Any]:
    """Return the attributes of the "Energy history status" sensor.

    Only dates, counts, codes, the host and fixed words. Never an energy
    value, the serial or the token.
    """
    status = sync.status
    skipped = entry.data.get(CONF_ENERGY_BACKFILL_SKIPPED, 0)
    backfill_day = entry.data.get(CONF_ENERGY_BACKFILL_DAY)
    kind, code = status.last_error if status.last_error is not None else (None, None)
    return {
        "last_backfill_day": backfill_day if isinstance(backfill_day, str) else None,
        "skipped_days": skipped if isinstance(skipped, int) else 0,
        "last_error_kind": kind,
        "last_error_code": code,
        "reason": status.reason,
        "host": sync.active_host,
        "schedule": "hourly" if sync.scheduled else "setup_only",
    }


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
    "RecorderTimeoutError",
    "StatisticsNotStoredError",
    "EnergyHistorySync",
    "RecorderStatisticsStore",
    "StatisticsStore",
    "StoredRange",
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

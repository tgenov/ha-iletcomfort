"""Framework-independent policy, cursor, progress, and retry rules for energy history sync (#500).

Holds all pure data-in / data-out logic separated from Home Assistant lifecycle,
timers, tasks, Repair issues, and service registration in :mod:`.energy_sync`.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from .const import (
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_BACKFILL_FAILURES,
    CONF_ENERGY_BACKFILL_SKIPPED,
)
from .dollin_protocol import ApiError
from .energy_cloud import (
    EnergyApiError,
    EnergyAuthError,
    EnergyRegionError,
    EnergyResponseError,
    EnergySignatureError,
    EnergyTokenMissingError,
    EnergyTransportError,
)
from .energy_history import Category, Metric, TimeRule
from .session import AuthError

# The vendor label time zone (#281 / #265): winter active-hour check (12:00
# non-zero at 11:09 UTC), 24-hour 2026-10-25 day, and 7-day summer outdoor-temp
# profile (2026-09-15..21, Poland) rule out DST (UTC+2) and confirm fixed UTC+1
# start-of-hour.
#: UTC+1 all year. POSIX sign inversion: ``Etc/GMT-1`` is UTC+1.
CANDIDATE_RULE_FIXED_UTC1: Final[TimeRule] = TimeRule.local_start(ZoneInfo("Etc/GMT-1"))
#: CET in winter and CEST in summer (historical candidate before #281).
CANDIDATE_RULE_EUROPE_WARSAW: Final[TimeRule] = TimeRule.local_start(ZoneInfo("Europe/Warsaw"))

#: Days that each run reads again: today and the days before it.
LOOKBACK_DAYS: Final = 3
#: Delay between two energy requests of one run (rate limit).
REQUEST_DELAY_SECONDS: Final = 2.0
#: Interval of the incremental sync in HA primary mode.
SYNC_INTERVAL: Final = timedelta(hours=1)
#: The backfill never starts more than this many days before today.
MAX_BACKFILL_DAYS: Final = 3660
#: Maximum number of days in one service call (about 12 minutes at 2 s each).
MAX_IMPORT_DAYS: Final = 366
#: A backfill day that fails in this many runs one after the other is skipped.
MAX_DAY_FAILURES: Final = 3
#: Waits before the retries of one request after a transport error, an HTTP
#: 5xx or ``errorCode 500`` (#278 note 5). Other errors are not retried.
RETRY_DELAYS_SECONDS: Final = (5.0, 15.0)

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
    *(
        (Metric.COP, category)
        for category in (Category.ALL, Category.HEAT, Category.DHW, Category.COOL)
    ),
)

_METRIC_NAMES: Final[Mapping[Metric, str]] = {
    Metric.ELECTRICITY: "electricity",
    Metric.THERMAL_ALL_PRODUCE: "thermal energy",
    Metric.COP: "COP",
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

PROGRESS_KEYS: Final = (
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_BACKFILL_FAILURES,
    CONF_ENERGY_BACKFILL_SKIPPED,
)

REPAIR_SIGNATURE: Final = "energy_signature_rejected"
REPAIR_REGION: Final = "energy_region_rejected"
REPAIRS: Final = (REPAIR_SIGNATURE, REPAIR_REGION)

#: The states of the "Energy history status" sensor and of ``diagnostics_block``.
#: Permanent: they are the ENUM options and have translations (strings.json).
SYNC_STATES: Final = ("idle", "running", "backfilling", "error", "stopped", "not_running")

#: Reasons for which the sync does not run (until a restart, a reload or a change).
#: ``no_start_date`` and ``start_date_unparsable`` are not here: the lookback
#: still runs with them.
_NOT_RUNNING_REASONS: Final = frozenset(
    {"time_rule_unknown", "disabled", "duplicate_appliance", "recorder_not_loaded", "no_serial"}
)

_START_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:$|[ T])")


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
    daily_fallback_days: int = 0
    thermal_fallback_days: int = 0
    rows_written: int = 0
    skipped_days: int = 0
    statistics: set[str] = field(default_factory=set)
    parse_issues: Counter[str] = field(default_factory=Counter)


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


def parse_start_date(data: Any) -> date | None:
    """Return the date of a ``getStartDateForSn`` ``data`` value, or None.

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
    """Return the display name of a statistic, for example 'Heat pump electricity heating'."""
    return f"{title} {_METRIC_NAMES[metric]} {_CATEGORY_NAMES[category]}"


def lookback_days(today: date) -> list[date]:
    """Return the ordered lookback days ending on ``today``."""
    first = today - (LOOKBACK_DAYS - 1) * _DAY
    return [first + i * _DAY for i in range(LOOKBACK_DAYS)]


def backfill_bounds(
    done: date | None, start_day: date | None, today: date
) -> tuple[date, date] | None:
    """Return ``(first, end)`` inclusive backfill bounds, or None if nothing to backfill."""
    end = today - LOOKBACK_DAYS * _DAY
    if done is None:
        if start_day is None:
            return None
        first = max(start_day, today - MAX_BACKFILL_DAYS * _DAY)
    else:
        first = done + _DAY
    if first > end:
        return None
    return first, end


def next_day_failure(
    entry_data: Mapping[str, Any], day: date
) -> tuple[int, dict[str, Any]]:
    """Compute the incremented consecutive failure count and updated entry data."""
    failures = entry_data.get(CONF_ENERGY_BACKFILL_FAILURES)
    count = 1
    if isinstance(failures, Mapping) and failures.get("day") == day.isoformat():
        previous = failures.get("count")
        count = (previous if isinstance(previous, int) else 0) + 1
    updated = {
        **entry_data,
        CONF_ENERGY_BACKFILL_FAILURES: {"day": day.isoformat(), "count": count},
    }
    return count, updated


def advance_progress(
    entry_data: Mapping[str, Any], day: date, *, skipped: bool = False
) -> dict[str, Any]:
    """Return updated entry data after completing or skipping ``day``."""
    data = {k: v for k, v in entry_data.items() if k != CONF_ENERGY_BACKFILL_FAILURES}
    data[CONF_ENERGY_BACKFILL_DAY] = day.isoformat()
    if skipped:
        previous = data.get(CONF_ENERGY_BACKFILL_SKIPPED)
        data[CONF_ENERGY_BACKFILL_SKIPPED] = (
            previous if isinstance(previous, int) else 0
        ) + 1
    return data


def clear_progress(entry_data: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return entry data with progress keys removed, or None if none were present."""
    if not any(key in entry_data for key in PROGRESS_KEYS):
        return None
    return {k: v for k, v in entry_data.items() if k not in PROGRESS_KEYS}


def is_retryable_energy_error(err: Exception) -> bool:
    """Return True for a transport error, an HTTP 5xx or ``errorCode 500`` only.

    Never for auth (14005/12001, no token), 3014, 3114016 or 3010.
    """
    if isinstance(
        err,
        EnergyAuthError | EnergySignatureError | EnergyRegionError | EnergyTokenMissingError,
    ):
        return False
    if isinstance(err, EnergyTransportError):
        return True
    if isinstance(err, EnergyResponseError):
        return err.http_status is None or err.http_status >= 500
    if isinstance(err, EnergyApiError):
        return err.code == 500
    return False


def classify_core_error(err: Exception) -> tuple[str, int | None] | None:
    """Classify framework-independent errors into ``(kind, code)``, or None if unknown."""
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
    if isinstance(err, EnergyTransportError | TimeoutError):
        return "transport", None
    if isinstance(err, AuthError):  # the re-auth login of the coordinator failed
        return "auth", None
    if isinstance(err, ApiError):
        return "api", code
    if isinstance(err, ValueError):
        return "plan", None
    return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def build_diagnostics_block(
    *,
    status: SyncStatus | None,
    enabled: bool,
    available: bool,
    rule: TimeRule | None,
    active_host: str | None,
    entry_data: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the ``energy_history`` diagnostics block (no values, serials, or tokens)."""
    effective = status if status is not None else SyncStatus()
    counts: dict[str, Any] = {
        "requests": effective.requests,
        "days": effective.days,
        "rows_written": effective.rows_written,
        "skipped_days": entry_data.get(CONF_ENERGY_BACKFILL_SKIPPED, 0),
        "statistics": len(effective.statistics),
        "parse_issues": dict(sorted(effective.parse_issues.items())),
    }
    if effective.daily_fallback_days:
        counts["daily_fallback_days"] = effective.daily_fallback_days
    if effective.thermal_fallback_days:
        counts["thermal_fallback_days"] = effective.thermal_fallback_days
    return {
        "enabled": enabled,
        "available": available,
        "time_rule": rule.name if rule is not None else None,
        "time_zone": str(rule.tz) if rule is not None else None,
        "lookback_days": LOOKBACK_DAYS,
        "state": sync_state(status),
        "stopped": effective.stopped,
        "reason": effective.reason,
        "host": active_host,
        "last_sync": _iso(effective.last_sync),
        "last_success": _iso(effective.last_success),
        "last_backfill_day": entry_data.get(CONF_ENERGY_BACKFILL_DAY),
        "failed_backfill_day": entry_data.get(CONF_ENERGY_BACKFILL_FAILURES),
        "last_error": (
            {"kind": effective.last_error[0], "code": effective.last_error[1]}
            if effective.last_error is not None
            else None
        ),
        "counts": counts,
    }


def build_sensor_attributes(
    *,
    status: SyncStatus,
    active_host: str | None,
    scheduled: bool,
    entry_data: Mapping[str, Any],
) -> dict[str, Any]:
    """Build attributes for the 'Energy history status' sensor (no secrets/values)."""
    skipped = entry_data.get(CONF_ENERGY_BACKFILL_SKIPPED, 0)
    backfill_day = entry_data.get(CONF_ENERGY_BACKFILL_DAY)
    kind, code = status.last_error if status.last_error is not None else (None, None)
    return {
        "last_backfill_day": backfill_day if isinstance(backfill_day, str) else None,
        "skipped_days": skipped if isinstance(skipped, int) else 0,
        "last_error_kind": kind,
        "last_error_code": code,
        "reason": status.reason,
        "host": active_host,
        "schedule": "hourly" if scheduled else "setup_only",
    }


__all__ = [
    "CANDIDATE_RULE_EUROPE_WARSAW",
    "CANDIDATE_RULE_FIXED_UTC1",
    "IMPORTED_STATISTICS",
    "LOOKBACK_DAYS",
    "MAX_BACKFILL_DAYS",
    "MAX_DAY_FAILURES",
    "MAX_IMPORT_DAYS",
    "PROGRESS_KEYS",
    "REPAIRS",
    "REPAIR_REGION",
    "REPAIR_SIGNATURE",
    "REQUEST_DELAY_SECONDS",
    "RETRY_DELAYS_SECONDS",
    "SYNC_INTERVAL",
    "SYNC_STATES",
    "SyncStatus",
    "advance_progress",
    "backfill_bounds",
    "build_diagnostics_block",
    "build_sensor_attributes",
    "classify_core_error",
    "clear_progress",
    "is_retryable_energy_error",
    "lookback_days",
    "next_day_failure",
    "parse_start_date",
    "statistic_name",
    "sync_state",
]

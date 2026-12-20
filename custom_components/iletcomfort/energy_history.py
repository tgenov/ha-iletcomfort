"""Pure parser for the vendor energy-statistics responses (#276).

This module converts the ``data`` object of a ``getHourInfoList`` or a
``getAllInfoList`` (``type: DAY``) response into typed ``EnergyPoint``
objects. It does no I/O and does not import Home Assistant, so that tests can
use it directly with captured or synthetic responses.

Rules (details in ``docs/ENERGY_HISTORY_DESIGN.md``):

- The parser never raises on bad data. It drops the bad item and records a
  typed ``ParseIssue``. An issue text contains no label and no value.
- ``null``, ``""`` and a missing field give no point. Unknown is not zero
  (AGENTS.md §4 "Unknown vs zero").
- Values are parsed as ``Decimal`` from the exact string. Negative values,
  values that are not finite (also as a float), sentinels and values above
  the plausibility limit are dropped.
- A point with a unit other than ``kWh`` is dropped (``UNEXPECTED_UNIT``).
- Two points for the same statistic and hour: the last one in the response
  wins, and the parser records a ``DUPLICATE`` issue.
- Unknown category types are dropped with an ``UNKNOWN_CATEGORY`` issue (one
  for each series). They never become statistics, because a statistic ID is
  permanent and must come from a known set.
- Unknown top-level keys (for example the outdoor-temperature series) give an
  ``UNKNOWN_KEY`` issue. COP (``copInfoListDTOS``) is parsed into ``Metric.COP``
  points (dimensionless ratio; idle ``0.00`` hours are omitted, P2).

The time-zone rule is not known yet (#281). The caller must give a
``TimeRule``; there is no default.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

_HOUR = timedelta(hours=1)
_MINUTE = timedelta(minutes=1)

ELECTRICITY_LIST = "electricityInfoDTOS"
ELECTRICITY_POINTS = "electricityInfoListDTOS"
ENERGY_LIST = "energyInfoListDTOS"
ENERGY_POINTS = "energyInfoListDTOS"  # The vendor uses the same key on both levels.
COP_LIST = "copInfoListDTOS"
COP_POINTS = "copInfoListDTOS"  # The vendor uses the same key on both levels.
_KNOWN_KEYS = frozenset({ELECTRICITY_LIST, ENERGY_LIST, COP_LIST})

LABEL_KEY = "statisticalTime"
UNIT_KEY = "unit"
EXPECTED_UNIT = "kwh"  # Compared without case.

# Plausibility limits. A residential heat pump cannot use or give 100 kWh in
# one hour, nor sustain a COP above 20. A larger value is a sentinel or a fault.
MAX_HOURLY_KWH = Decimal(100)
MAX_DAILY_KWH = MAX_HOURLY_KWH * 24
MAX_COP = Decimal(20)

# Integer "no value" markers (16/32-bit, signed and unsigned). They are refused
# for hourly and daily values.
_SENTINEL_RAW = (32767, 65535, 2147483647, 4294967295)
SENTINEL_VALUES: frozenset[Decimal] = frozenset(Decimal(raw) for raw in _SENTINEL_RAW)
# The same markers divided by 10, 100 and 1000 (the vendor scale is not known).
# They are refused for hourly values only: a daily value such as 327.67 or
# 655.35 kWh is plausible.
SCALED_SENTINEL_VALUES: frozenset[Decimal] = frozenset(
    Decimal(raw).scaleb(-shift) for raw in _SENTINEL_RAW for shift in (1, 2, 3)
)

_HOUR_LABEL = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_DAY_LABEL = re.compile(r"\d{4}-\d{2}-\d{2}")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_SAFE_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")


class Metric(StrEnum):
    """The energy quantity of a point.

    The three thermal metrics are the three fields of an ``energyInfoListDTOS``
    point. Which one the app shows as "thermal energy" is not known yet (#275
    question 4), so the parser keeps all three. The statistic ID tokens are in
    ``energy_statistics.METRIC_ID_TOKENS``, not here.
    """

    ELECTRICITY = "electricity"  # electricityInfoListDTOS[].value
    THERMAL_ALL_PRODUCE = "thermal_all_produce"  # allEnergyProduce
    THERMAL_PRODUCE = "thermal_produce"  # energyProduce
    THERMAL_REPRODUCE = "thermal_reproduce"  # energyReProduce (may be renewable heat)
    COP = "cop"  # copInfoListDTOS[].value (dimensionless ratio, #563)


THERMAL_FIELDS: tuple[tuple[str, Metric], ...] = (
    ("allEnergyProduce", Metric.THERMAL_ALL_PRODUCE),
    ("energyProduce", Metric.THERMAL_PRODUCE),
    ("energyReProduce", Metric.THERMAL_REPRODUCE),
)


class Category(StrEnum):
    """The vendor ``type`` of a series (compared without case)."""

    ALL = "all"
    HEAT = "heat"
    DHW = "dhw"
    COOL = "cool"
    IBH = "ibh"
    TBH = "tbh"
    OTHERS = "others"


class IssueKind(StrEnum):
    """Why the parser dropped or noted an item."""

    NO_DATA = "no_data"  # data is null, or has none of the known series keys
    MALFORMED = "malformed"  # an object or a list has the wrong JSON type
    UNKNOWN_KEY = "unknown_key"  # a top-level key that the parser does not know
    UNKNOWN_CATEGORY = "unknown_category"  # a series type that is not a Category
    BAD_LABEL = "bad_label"  # statisticalTime is missing, has a wrong format or is out of range
    WRONG_DAY = "wrong_day"  # a label outside the requested window or days
    NONEXISTENT_LOCAL_TIME = "nonexistent_local_time"  # a local time in a DST gap
    NOT_ON_UTC_HOUR = "not_on_utc_hour"  # the start is not on a UTC hour
    UNEXPECTED_UNIT = "unexpected_unit"  # a unit that is not kWh
    MISSING_VALUE = "missing_value"  # null, "" or no field: no point (not zero)
    INVALID_VALUE = "invalid_value"  # not finite, a sentinel, or above the limit
    NEGATIVE_VALUE = "negative_value"
    DUPLICATE = "duplicate"  # a second point for the same hour; the last one wins


@dataclass(frozen=True, slots=True)
class ParseIssue:
    """One parser finding. It holds no label and no value from the response."""

    kind: IssueKind
    metric: Metric | None = None
    category: Category | None = None
    index: int | None = None  # the position of the point in its series
    key: str | None = None  # a sanitised top-level key, or None if it is not safe

    def __str__(self) -> str:
        parts = [self.kind.value]
        if self.metric is not None:
            parts.append(f"metric={self.metric.value}")
        if self.category is not None:
            parts.append(f"category={self.category.value}")
        if self.index is not None:
            parts.append(f"index={self.index}")
        if self.key is not None:
            parts.append(f"key={self.key}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class EnergyPoint:
    """The energy of one statistic in one period that starts at ``start_utc``.

    ``kwh`` is not in the ``repr``, so that a log line never shows a value.
    """

    start_utc: datetime
    metric: Metric
    category: Category
    kwh: Decimal = field(repr=False)

    def __post_init__(self) -> None:
        start = self.start_utc
        if start.tzinfo is None or start.utcoffset() != timedelta(0):
            raise ValueError("start_utc must be an aware UTC datetime")
        if start.minute or start.second or start.microsecond:
            raise ValueError("start_utc must be on the hour")
        if self.metric is Metric.COP:
            if not self.kwh.is_finite() or self.kwh <= 0 or self.kwh > MAX_COP:
                raise ValueError("cop must be finite, positive and not above the limit")
        elif not self.kwh.is_finite() or self.kwh < 0 or self.kwh > MAX_DAILY_KWH:
            raise ValueError("kwh must be finite, not negative and not above the limit")

    @property
    def value(self) -> Decimal:
        """Return the numeric value (kWh for energy metrics, ratio for COP)."""
        return self.kwh


@dataclass(frozen=True, slots=True)
class ParseResult:
    """Points sorted by (metric, category, start_utc), and the issues in order."""

    points: tuple[EnergyPoint, ...] = ()
    issues: tuple[ParseIssue, ...] = ()

    def counts(self) -> Counter[IssueKind]:
        """Return the number of issues of each kind (for diagnostics)."""
        return Counter(issue.kind for issue in self.issues)


@dataclass(frozen=True, slots=True)
class TimeRule:
    """How to read a ``statisticalTime`` label (#281 decides which one is true).

    ``tz`` is the zone of the label: ``UTC`` or a local zone. When
    ``label_is_hour_end`` is True, an hourly label is the end of its hour, so
    the hour starts one hour (in UTC) before the label.

    Local times and DST (all deterministic):

    - A label in the spring gap (for example 02:00 in Europe/Warsaw on the
      last Sunday of March) does not exist. The point is dropped with a
      ``NONEXISTENT_LOCAL_TIME`` issue, for start and end rules.
    - A label in the repeated autumn hour is ambiguous. In one series, the
      first occurrence of the label is the earlier instant (``fold=0``,
      summer time) and the second occurrence is the later instant
      (``fold=1``). This uses the order of the response list. A third
      occurrence is a ``DUPLICATE`` of the second one. A label that occurs
      once is the earlier instant.
    - For an end-of-hour rule, the parser converts the label to UTC first and
      then subtracts one hour. This is correct only if the vendor repeats the
      true end label (02:00 twice in Warsaw). If the vendor labels "local
      start + 1 h" (03:00 twice), one hour is lost and the next hour gets the
      later value with a ``DUPLICATE`` issue. In spring, that layout has the
      nonexistent label 02:00, so the hour 01:00 CET is lost.
    - A zone with an offset that is not a whole hour (for example
      Asia/Kolkata) gives starts that are not on a UTC hour. Home Assistant
      refuses them, so they are dropped with a ``NOT_ON_UTC_HOUR`` issue.

    Daily labels (``YYYY-MM-DD``) always mean the local day in ``tz``. The
    daily point starts at the first instant of that day in ``tz`` (midnight,
    or the end of a DST gap at midnight, for example America/Santiago);
    ``label_is_hour_end`` has no effect on them.
    """

    name: str
    tz: tzinfo
    label_is_hour_end: bool

    @classmethod
    def local_start(cls, tz: tzinfo) -> TimeRule:
        """Labels are local wall-clock time in ``tz`` and mark the hour start."""
        return cls("LOCAL_START", tz, False)

    @classmethod
    def local_end(cls, tz: tzinfo) -> TimeRule:
        """Labels are local wall-clock time in ``tz`` and mark the hour end."""
        return cls("LOCAL_END", tz, True)


UTC_START = TimeRule("UTC_START", UTC, False)
UTC_END = TimeRule("UTC_END", UTC, True)


def candidate_rules(local_tz: tzinfo) -> dict[str, TimeRule]:
    """Return the four rule candidates by name, with ``local_tz`` for the local ones."""
    return {
        "LOCAL_START": TimeRule.local_start(local_tz),
        "LOCAL_END": TimeRule.local_end(local_tz),
        "UTC_START": UTC_START,
        "UTC_END": UTC_END,
    }


def first_instant_of_day(day: date, tz: tzinfo) -> datetime:
    """Return the first instant (UTC) of the local ``day`` in ``tz``.

    This is local midnight, or the end of the DST gap if midnight does not
    exist on that day (for example America/Santiago in September).
    """
    midnight = datetime.combine(day, time())
    if not _is_nonexistent(midnight, tz):
        return midnight.replace(tzinfo=tz).astimezone(UTC)
    # In a gap, fold=1 gives an instant before the transition and fold=0 an
    # instant at or after it. Search the first minute that is on ``day``.
    low = midnight.replace(tzinfo=tz, fold=1).astimezone(UTC)
    high = midnight.replace(tzinfo=tz, fold=0).astimezone(UTC)
    candidate = low
    while candidate < high and candidate.astimezone(tz).date() != day:
        candidate += _MINUTE
    return candidate


@dataclass(frozen=True, slots=True)
class RequestWindow:
    """The UTC interval ``[start_utc, end_utc)`` that one hourly request covers.

    The window is separate from the ``TimeRule``: the request day (in the zone
    that the cloud uses for the request) and the label zone can differ.
    """

    start_utc: datetime
    end_utc: datetime

    def __post_init__(self) -> None:
        for value in (self.start_utc, self.end_utc):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("window bounds must be timezone-aware")
        if self.end_utc <= self.start_utc:
            raise ValueError("window end must be after its start")

    def point_range(self, rule: TimeRule) -> tuple[datetime, datetime]:
        """Return ``(start, end)``: every point that ``parse_hourly`` keeps starts in it.

        For a start rule this is the window. For an end rule it starts one
        hour earlier, because a label at the window start ends the hour before
        the window. Use it as ``range_start`` / ``range_end`` of
        ``energy_statistics.plan_reimport``.
        """
        if rule.label_is_hour_end:
            return self.start_utc.astimezone(UTC) - _HOUR, self.end_utc.astimezone(UTC)
        return self.start_utc.astimezone(UTC), self.end_utc.astimezone(UTC)

    @classmethod
    def local_day(cls, day: date, tz: tzinfo) -> RequestWindow:
        """Return the window of the local ``day`` in ``tz`` (23, 24 or 25 hours)."""
        return cls(first_instant_of_day(day, tz), first_instant_of_day(day + timedelta(days=1), tz))


# --- Public parsers ------------------------------------------------------------


def parse_hourly(data: Any, window: RequestWindow, rule: TimeRule) -> ParseResult:
    """Parse the ``data`` object of a ``getHourInfoList`` response.

    A point is kept only if the instant of its label is in ``window``
    (``start <= label < end``). With an end-of-hour rule, a label at the
    window end is also kept (the end of the last hour). So with an end rule a
    label at the window start gives the hour before the window; the same hour
    can then also come from the response of the day before. Use
    ``merge_results`` to join days (the last one wins). All kept points start
    in ``window.point_range(rule)``; give that range to ``plan_reimport``.
    """
    return _Parser(rule, window=window).parse(data)


def parse_daily(data: Any, first_day: date, last_day: date, rule: TimeRule) -> ParseResult:
    """Parse the ``data`` object of a ``getAllInfoList`` ``DAY`` response.

    A label outside ``first_day``..``last_day`` (inclusive) is ``WRONG_DAY``.
    Each point starts at the first instant of its local day in ``rule.tz``.
    """
    return _Parser(rule, days=(first_day, last_day)).parse(data)


def merge_results(results: Iterable[ParseResult]) -> ParseResult:
    """Join parse results in order. For the same statistic and hour, the last one wins.

    A replaced point gives a ``DUPLICATE`` issue (without an index).
    """
    points: dict[tuple[Metric, Category, datetime], EnergyPoint] = {}
    issues: list[ParseIssue] = []
    for result in results:
        issues.extend(result.issues)
        for point in result.points:
            key = (point.metric, point.category, point.start_utc)
            if key in points:
                issues.append(ParseIssue(IssueKind.DUPLICATE, point.metric, point.category))
            points[key] = point
    return ParseResult(_sorted_points(points.values()), tuple(issues))


# --- Implementation ------------------------------------------------------------


def _sorted_points(points: Iterable[EnergyPoint]) -> tuple[EnergyPoint, ...]:
    return tuple(sorted(points, key=lambda p: (p.metric.value, p.category.value, p.start_utc)))


def _parse_value(raw: Any, limit: Decimal, sentinels: frozenset[Decimal]) -> Decimal | IssueKind:
    """Return the value, or the issue kind that drops it."""
    if raw is None:
        return IssueKind.MISSING_VALUE
    if isinstance(raw, bool):
        return IssueKind.INVALID_VALUE
    if isinstance(raw, int):
        value = Decimal(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            return IssueKind.INVALID_VALUE
        value = Decimal(repr(raw))
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return IssueKind.MISSING_VALUE
        if _NUMBER.fullmatch(text) is None:
            return IssueKind.INVALID_VALUE
        try:
            value = Decimal(text)
        except InvalidOperation:  # pragma: no cover - the pattern prevents it
            return IssueKind.INVALID_VALUE
    else:
        return IssueKind.INVALID_VALUE
    if not value.is_finite() or not math.isfinite(float(value)):
        return IssueKind.INVALID_VALUE
    if value < 0:
        return IssueKind.NEGATIVE_VALUE
    if value > limit or value in sentinels:
        return IssueKind.INVALID_VALUE
    return value.copy_abs()  # Makes "-0" a plain 0.


def _unit_ok(raw: Any) -> bool:
    if raw is None:
        return True
    return isinstance(raw, str) and raw.strip().lower() in ("", EXPECTED_UNIT)


def _cop_unit_ok(raw: Any) -> bool:
    """COP is dimensionless: accept absent, None, or blank unit only."""
    if raw is None:
        return True
    return isinstance(raw, str) and not raw.strip()


def _safe_key(key: Any) -> str | None:
    return key if isinstance(key, str) and _SAFE_KEY.fullmatch(key) else None


def _is_nonexistent(naive: datetime, tz: tzinfo) -> bool:
    aware = naive.replace(tzinfo=tz)
    return aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != naive


def _is_ambiguous(naive: datetime, tz: tzinfo) -> bool:
    return (
        naive.replace(tzinfo=tz, fold=0).utcoffset()
        != naive.replace(tzinfo=tz, fold=1).utcoffset()
    )


class _Parser:
    """One parse run. It collects points by key, so that the last one wins."""

    def __init__(
        self,
        rule: TimeRule,
        *,
        window: RequestWindow | None = None,
        days: tuple[date, date] | None = None,
    ) -> None:
        self._rule = rule
        self._window = window
        self._days = days
        self._limit = MAX_HOURLY_KWH if window is not None else MAX_DAILY_KWH
        self._sentinels = (
            SENTINEL_VALUES | SCALED_SENTINEL_VALUES if window is not None else SENTINEL_VALUES
        )
        self._points: dict[tuple[Metric, Category, datetime], EnergyPoint] = {}
        self._issues: list[ParseIssue] = []

    def parse(self, data: Any) -> ParseResult:
        if data is None:
            self._issue(IssueKind.NO_DATA)
            return self._result()
        if not isinstance(data, dict):
            self._issue(IssueKind.MALFORMED)
            return self._result()
        if not _KNOWN_KEYS & data.keys():
            self._issue(IssueKind.NO_DATA)
        for key in data:
            if key not in _KNOWN_KEYS:
                self._issue(IssueKind.UNKNOWN_KEY, key=_safe_key(key))
        if ELECTRICITY_LIST in data:
            self._parse_group(data[ELECTRICITY_LIST], ELECTRICITY_POINTS, Metric.ELECTRICITY)
        if ENERGY_LIST in data:
            self._parse_group(data[ENERGY_LIST], ENERGY_POINTS, None)
        if data.get(COP_LIST) is not None:
            self._parse_group(data[COP_LIST], COP_POINTS, Metric.COP)
        return self._result()

    def _result(self) -> ParseResult:
        return ParseResult(_sorted_points(self._points.values()), tuple(self._issues))

    def _issue(
        self,
        kind: IssueKind,
        metric: Metric | None = None,
        category: Category | None = None,
        index: int | None = None,
        key: str | None = None,
    ) -> None:
        self._issues.append(ParseIssue(kind, metric, category, index, key))

    def _parse_group(self, series_list: Any, points_key: str, metric: Metric | None) -> None:
        """Parse one group. ``metric`` is None for the thermal group (three metrics)."""
        if not isinstance(series_list, list):
            self._issue(IssueKind.MALFORMED, metric)
            return
        for series in series_list:
            if not isinstance(series, dict):
                self._issue(IssueKind.MALFORMED, metric)
                continue
            raw_type = series.get("type")
            try:
                category = Category(raw_type.strip().lower()) if isinstance(raw_type, str) else None
            except ValueError:
                category = None
            if category is None:
                self._issue(IssueKind.UNKNOWN_CATEGORY, metric)
                continue
            points = series.get(points_key)
            if not isinstance(points, list):
                self._issue(IssueKind.MALFORMED, metric, category)
                continue
            self._parse_series(points, metric, category)

    def _parse_series(self, points: list[Any], metric: Metric | None, category: Category) -> None:
        seen: Counter[datetime] = Counter()
        is_cop = metric is Metric.COP
        fields = (("value", metric),) if metric is not None else THERMAL_FIELDS
        limit = MAX_COP if is_cop else self._limit
        sentinels = SENTINEL_VALUES | SCALED_SENTINEL_VALUES if is_cop else self._sentinels
        unit_check = _cop_unit_ok if is_cop else _unit_ok
        for index, point in enumerate(points):
            if not isinstance(point, dict):
                self._issue(IssueKind.MALFORMED, metric, category, index)
                continue
            start = self._start(point.get(LABEL_KEY), seen, metric, category, index)
            if start is None:
                continue
            if not unit_check(point.get(UNIT_KEY)):
                self._issue(IssueKind.UNEXPECTED_UNIT, metric, category, index)
                continue
            for field_name, field_metric in fields:
                value = _parse_value(point.get(field_name), limit, sentinels)
                if isinstance(value, IssueKind):
                    self._issue(value, field_metric, category, index)
                    continue
                if is_cop and value == 0:
                    # Idle hour ("0.00"): omit row rather than writing mean=0 (P2, #563).
                    continue
                key = (field_metric, category, start)
                if key in self._points:
                    self._issue(IssueKind.DUPLICATE, field_metric, category, index)
                self._points[key] = EnergyPoint(start, field_metric, category, value)

    def _start(
        self,
        label: Any,
        seen: Counter[datetime],
        metric: Metric | None,
        category: Category,
        index: int,
    ) -> datetime | None:
        """Return the UTC start for ``label``, or None after recording an issue."""
        try:
            return self._resolve(label, seen, metric, category, index)
        except (OverflowError, ValueError):
            # A label at the edge of the datetime range (for example 0001-01-01
            # in a local zone) cannot be converted. Never raise on bad data.
            self._issue(IssueKind.BAD_LABEL, metric, category, index)
            return None

    def _resolve(
        self,
        label: Any,
        seen: Counter[datetime],
        metric: Metric | None,
        category: Category,
        index: int,
    ) -> datetime | None:
        tz = self._rule.tz
        naive = self._parse_label(label)
        if naive is None:
            self._issue(IssueKind.BAD_LABEL, metric, category, index)
            return None
        if self._days is not None:
            if not self._days[0] <= naive.date() <= self._days[1]:
                self._issue(IssueKind.WRONG_DAY, metric, category, index)
                return None
            start = first_instant_of_day(naive.date(), tz)
        else:
            if _is_nonexistent(naive, tz):
                self._issue(IssueKind.NONEXISTENT_LOCAL_TIME, metric, category, index)
                return None
            occurrence = seen[naive]
            seen[naive] += 1
            fold = 1 if occurrence >= 1 and _is_ambiguous(naive, tz) else 0
            instant = naive.replace(tzinfo=tz, fold=fold).astimezone(UTC)
            if not self._in_window(instant):
                self._issue(IssueKind.WRONG_DAY, metric, category, index)
                return None
            start = instant - _HOUR if self._rule.label_is_hour_end else instant
        if start.minute or start.second:
            self._issue(IssueKind.NOT_ON_UTC_HOUR, metric, category, index)
            return None
        return start

    def _in_window(self, instant: datetime) -> bool:
        window = self._window
        assert window is not None
        if window.start_utc <= instant < window.end_utc:
            return True
        return self._rule.label_is_hour_end and instant == window.end_utc

    def _parse_label(self, label: Any) -> datetime | None:
        if not isinstance(label, str):
            return None
        try:
            if self._days is not None:
                if _DAY_LABEL.fullmatch(label) is None:
                    return None
                return datetime.combine(date.fromisoformat(label), time())
            if _HOUR_LABEL.fullmatch(label) is None:
                return None
            parsed = datetime.strptime(label, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        if parsed.minute or parsed.second:
            return None
        return parsed


# Live power plausibility limit for ``getEnergyLatest`` (#412): a residential
# heat pump never draws or outputs >100 kW instantaneously.
MAX_INSTANT_POWER_KW = Decimal(100)
_EXPECTED_POWER_UNIT = "kw"
_POWER_SENTINELS: frozenset[Decimal] = SENTINEL_VALUES | SCALED_SENTINEL_VALUES


@dataclass(frozen=True)
class LatestEnergyPower:
    """Validated live electrical and thermal power from ``getEnergyLatest`` (#412).

    Both fields are in kW (verified on EU SOLIUS AEROBOX R290 ``17100003``
    against the Android app's Energy Usage Statistics → Real-time cards):
    - ``electrical_power_kw`` ← ``data.electricityDTO.value``
    - ``thermal_power_kw`` ← ``data.energyDTO.allEnergyProduce``
    """

    electrical_power_kw: float | None = None
    thermal_power_kw: float | None = None


def _parse_power_kw(raw: Any) -> float | None:
    """Parse one non-negative kW reading, returning None on sentinel/bad data."""
    parsed = _parse_value(raw, MAX_INSTANT_POWER_KW, _POWER_SENTINELS)
    if isinstance(parsed, IssueKind):
        return None
    return float(parsed)


def _parse_power_dto(dto: Any, field_name: str) -> float | None:
    """Parse ``field_name`` from a ``getEnergyLatest`` DTO when unit is ``kW``."""
    if not isinstance(dto, dict):
        return None
    unit = dto.get(UNIT_KEY)
    if not isinstance(unit, str) or unit.strip().lower() != _EXPECTED_POWER_UNIT:
        return None
    return _parse_power_kw(dto.get(field_name))


def parse_energy_latest(data: Any) -> LatestEnergyPower | None:
    """Parse ``data`` of a ``getEnergyLatest`` response into live kW readings (#412).

    Returns ``None`` when ``data`` is null/malformed or carries neither a valid
    electrical input power nor a valid total thermal output power in kW.
    """
    if not isinstance(data, dict):
        return None
    electrical = _parse_power_dto(data.get("electricityDTO"), "value")
    thermal = _parse_power_dto(data.get("energyDTO"), "allEnergyProduce")
    if electrical is None and thermal is None:
        return None
    return LatestEnergyPower(
        electrical_power_kw=electrical,
        thermal_power_kw=thermal,
    )


# ---------------------------------------------------------------------------
# Legacy /thermal/analysis/result hourly fallback parser (#529)
# ---------------------------------------------------------------------------

# Verified on EU Heiwa 171H120F across 2026-12-04 (with TBH) and 2026-12-07
# (without TBH):
# - Daily totals match v3 1.0000 for electricity (raw sum WITHOUT adding
#   auxiliaryRunningTimeReportList, which is already included in the raw sum)
#   and 1.0000 for thermal (including theNoPatternThermal).
# - Per-category heat/DHW splits diverge in opposite directions vs. v3 across
#   days, so only Category.ALL totals are emitted (AGENTS.md P1/P2).
# - Electricity hourly overlap aligns at shift = 0 (periodOfTime floored to
#   UTC hour start).
_THERMAL_ELEC_FIELDS: tuple[str, ...] = (
    "theHeatingPower",
    "theHotWaterPower",
    "theRefrigerationPower",
    "theNoPatternPower",
)
_THERMAL_HEAT_FIELDS: tuple[str, ...] = (
    "theHeatingThermal",
    "theHotWaterThermal",
    "theRefrigerationThermal",
    "theNoPatternThermal",
)
_THERMAL_HOURLY_SENTINELS: frozenset[Decimal] = SENTINEL_VALUES | SCALED_SENTINEL_VALUES


def _parse_thermal_hour_utc(raw: Any, day: date) -> tuple[datetime | None, IssueKind | None]:
    """Parse ``periodOfTime`` and floor to a UTC hour on ``day`` (shift = 0)."""
    if not isinstance(raw, str):
        return None, IssueKind.BAD_LABEL
    text = raw.strip()
    if not text:
        return None, IssueKind.BAD_LABEL
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if parsed.date() != day:
            return None, IssueKind.WRONG_DAY
        return datetime(day.year, day.month, day.day, parsed.hour, tzinfo=UTC), None
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return datetime(day.year, day.month, day.day, parsed.hour, tzinfo=UTC), None
    return None, IssueKind.BAD_LABEL


def _sum_thermal_components(
    entry: dict[str, Any], field_names: tuple[str, ...]
) -> Decimal | IssueKind | None:
    """Sum present non-negative kWh components; return None if all are missing."""
    total = Decimal(0)
    has_any = False
    for name in field_names:
        parsed = _parse_value(entry.get(name), MAX_HOURLY_KWH, _THERMAL_HOURLY_SENTINELS)
        if parsed is IssueKind.MISSING_VALUE:
            continue
        if isinstance(parsed, IssueKind):
            return parsed
        total += parsed
        has_any = True
    if not has_any:
        return None
    if total > MAX_HOURLY_KWH or total in _THERMAL_HOURLY_SENTINELS:
        return IssueKind.INVALID_VALUE
    return total


def parse_thermal_analysis_hourly(data: Any, day: date) -> ParseResult:
    """Parse a ``/thermal/analysis/result`` (``DAY``) payload into hourly total points (#529).

    Emits only ``(Metric.ELECTRICITY, Category.ALL)`` and
    ``(Metric.THERMAL_ALL_PRODUCE, Category.ALL)`` at UTC hour-start boundaries
    (``shift = 0``). Never raises on malformed data.
    """
    if data is None:
        return ParseResult((), (ParseIssue(IssueKind.NO_DATA),))
    if not isinstance(data, dict):
        return ParseResult((), (ParseIssue(IssueKind.MALFORMED),))
    if "totalPowerReport" not in data and isinstance(data.get("data"), dict):
        data = data["data"]
    if data.get("success") is False and "totalPowerReport" not in data:
        return ParseResult((), (ParseIssue(IssueKind.NO_DATA),))

    power_report = data.get("totalPowerReport")
    if power_report is None:
        return ParseResult((), (ParseIssue(IssueKind.NO_DATA),))
    if not isinstance(power_report, dict):
        return ParseResult((), (ParseIssue(IssueKind.MALFORMED),))

    raw_list = power_report.get("powerReportList")
    if raw_list is None:
        return ParseResult((), (ParseIssue(IssueKind.NO_DATA),))
    if not isinstance(raw_list, list):
        return ParseResult((), (ParseIssue(IssueKind.MALFORMED),))
    if not raw_list:
        return ParseResult((), (ParseIssue(IssueKind.NO_DATA),))

    points: dict[tuple[Metric, Category, datetime], EnergyPoint] = {}
    issues: list[ParseIssue] = []
    specs: tuple[tuple[Metric, tuple[str, ...]], ...] = (
        (Metric.ELECTRICITY, _THERMAL_ELEC_FIELDS),
        (Metric.THERMAL_ALL_PRODUCE, _THERMAL_HEAT_FIELDS),
    )

    for index, entry in enumerate(raw_list):
        if not isinstance(entry, dict):
            issues.append(ParseIssue(IssueKind.MALFORMED, index=index))
            continue
        start_utc, label_issue = _parse_thermal_hour_utc(entry.get("periodOfTime"), day)
        if label_issue is not None or start_utc is None:
            issues.append(ParseIssue(label_issue or IssueKind.BAD_LABEL, index=index))
            continue
        for metric, field_names in specs:
            total = _sum_thermal_components(entry, field_names)
            if total is None:
                continue
            if isinstance(total, IssueKind):
                issues.append(ParseIssue(total, metric, Category.ALL, index))
                continue
            key = (metric, Category.ALL, start_utc)
            if key in points:
                issues.append(ParseIssue(IssueKind.DUPLICATE, metric, Category.ALL, index))
            points[key] = EnergyPoint(start_utc, metric, Category.ALL, total)

    return ParseResult(_sorted_points(points.values()), tuple(issues))

"""Pure parser for the vendor energy-statistics responses (#276).

This module converts the ``data`` object of a ``getHourInfoList`` or a
``getAllInfoList`` (``type: DAY``) response into typed ``EnergyPoint``
objects. It does no I/O and does not import Home Assistant, so that tests can
use it directly with captured or synthetic responses.

Rules:

- The parser never raises on bad data. It drops the bad item and records a
  typed ``ParseIssue``. An issue text contains no label and no value.
- ``null``, ``""`` and a missing field give no point. Unknown is not zero
  (AGENTS.md §4 "Unknown vs zero").
- Values are parsed as ``Decimal`` from the exact string. Negative and
  non-finite values are dropped.
- Two points for the same statistic and hour: the last one in the response
  wins, and the parser records a ``DUPLICATE`` issue.
- Unknown category types are dropped with an ``UNKNOWN_CATEGORY`` issue (one
  for each series). They never become statistics, because a statistic ID is
  permanent and must come from a known set.
- Unknown top-level keys (for example the outdoor-temperature series) give an
  ``UNKNOWN_KEY`` issue. COP (``copInfoListDTOS``) is known and ignored.

The time-zone rule is not known yet (#281). The caller must give a
``TimeRule``; there is no default. See ``docs/ENERGY_HISTORY_DESIGN.md``.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

_HOUR = timedelta(hours=1)

ELECTRICITY_LIST = "electricityInfoDTOS"
ELECTRICITY_POINTS = "electricityInfoListDTOS"
ENERGY_LIST = "energyInfoListDTOS"
ENERGY_POINTS = "energyInfoListDTOS"  # The vendor uses the same key on both levels.
COP_LIST = "copInfoListDTOS"
_KNOWN_KEYS = frozenset({ELECTRICITY_LIST, ENERGY_LIST, COP_LIST})

LABEL_KEY = "statisticalTime"

_HOUR_LABEL = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_DAY_LABEL = re.compile(r"\d{4}-\d{2}-\d{2}")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_SAFE_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")


class Metric(StrEnum):
    """The energy quantity of a point.

    The three thermal metrics are the three fields of an ``energyInfoListDTOS``
    point. Which one the app shows as "thermal energy" is not known yet (#275
    question 4), so the parser keeps all three.
    """

    ELECTRICITY = "electricity"  # electricityInfoListDTOS[].value
    THERMAL_ALL_PRODUCE = "thermal_all_produce"  # allEnergyProduce
    THERMAL_PRODUCE = "thermal_produce"  # energyProduce
    THERMAL_REPRODUCE = "thermal_reproduce"  # energyReProduce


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
    BAD_LABEL = "bad_label"  # statisticalTime is missing or has a wrong format
    WRONG_DAY = "wrong_day"  # an hourly label that is not in the requested day
    NONEXISTENT_LOCAL_TIME = "nonexistent_local_time"  # a local time in a DST gap
    NOT_ON_UTC_HOUR = "not_on_utc_hour"  # the start is not on a UTC hour
    MISSING_VALUE = "missing_value"  # null, "" or no field: no point (not zero)
    INVALID_VALUE = "invalid_value"  # not a finite number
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
    """The energy of one statistic in one period that starts at ``start_utc``."""

    start_utc: datetime
    metric: Metric
    category: Category
    kwh: Decimal

    def __post_init__(self) -> None:
        start = self.start_utc
        if start.tzinfo is None or start.utcoffset() != timedelta(0):
            raise ValueError("start_utc must be an aware UTC datetime")
        if start.minute or start.second or start.microsecond:
            raise ValueError("start_utc must be on the hour")
        if not self.kwh.is_finite() or self.kwh < 0:
            raise ValueError("kwh must be finite and not negative")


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
      ``NONEXISTENT_LOCAL_TIME`` issue.
    - A label in the repeated autumn hour is ambiguous. In one series, the
      first occurrence of the label is the earlier hour (``fold=0``, summer
      time) and the second occurrence is the later hour (``fold=1``). This
      uses the order of the response list. A third occurrence is a
      ``DUPLICATE`` of the second one. A label that occurs once is the earlier
      hour; the later hour then has no point.
    - For an end-of-hour rule, the parser converts the label to UTC first and
      then subtracts one hour.
    - A zone with an offset that is not a whole hour (for example
      Asia/Kolkata) gives starts that are not on a UTC hour. Home Assistant
      refuses them, so they are dropped with a ``NOT_ON_UTC_HOUR`` issue.

    Daily labels (``YYYY-MM-DD``) always mean the local day in ``tz``. The
    daily point starts at midnight in ``tz``; ``label_is_hour_end`` has no
    effect on them.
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


# --- Public parsers ------------------------------------------------------------


def parse_hourly(data: Any, day: date, rule: TimeRule) -> ParseResult:
    """Parse the ``data`` object of a ``getHourInfoList`` response for ``day``.

    A point is kept only if the date of its label is ``day``. With an
    end-of-hour rule, the label ``day+1 00:00:00`` is also kept.
    """
    return _Parser(rule, hourly_day=day).parse(data)


def parse_daily(data: Any, rule: TimeRule) -> ParseResult:
    """Parse the ``data`` object of a ``getAllInfoList`` ``DAY`` response.

    Each point starts at midnight of its local day in ``rule.tz``.
    """
    return _Parser(rule, hourly_day=None).parse(data)


# --- Implementation ------------------------------------------------------------


def _parse_value(raw: Any) -> Decimal | IssueKind:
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
    if not value.is_finite():  # pragma: no cover - the inputs above are finite
        return IssueKind.INVALID_VALUE
    if value < 0:
        return IssueKind.NEGATIVE_VALUE
    return value.copy_abs()  # Makes "-0" a plain 0.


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

    def __init__(self, rule: TimeRule, hourly_day: date | None) -> None:
        self._rule = rule
        self._day = hourly_day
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
        return self._result()

    def _result(self) -> ParseResult:
        points = sorted(
            self._points.values(),
            key=lambda p: (p.metric.value, p.category.value, p.start_utc),
        )
        return ParseResult(tuple(points), tuple(self._issues))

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
        label_metric = metric  # The issue metric for a label problem (None for thermal).
        for index, point in enumerate(points):
            if not isinstance(point, dict):
                self._issue(IssueKind.MALFORMED, label_metric, category, index)
                continue
            start = self._start(point.get(LABEL_KEY), seen, label_metric, category, index)
            if start is None:
                continue
            fields = (
                (("value", Metric.ELECTRICITY),) if metric is not None else THERMAL_FIELDS
            )
            for field_name, field_metric in fields:
                value = _parse_value(point.get(field_name))
                if isinstance(value, IssueKind):
                    self._issue(value, field_metric, category, index)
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
        tz = self._rule.tz
        naive = self._parse_label(label)
        if naive is None:
            self._issue(IssueKind.BAD_LABEL, metric, category, index)
            return None
        if self._day is not None and not self._label_in_day(naive):
            self._issue(IssueKind.WRONG_DAY, metric, category, index)
            return None
        if _is_nonexistent(naive, tz):
            self._issue(IssueKind.NONEXISTENT_LOCAL_TIME, metric, category, index)
            return None
        occurrence = seen[naive]
        seen[naive] += 1
        fold = 1 if occurrence >= 1 and _is_ambiguous(naive, tz) else 0
        start = naive.replace(tzinfo=tz, fold=fold).astimezone(UTC)
        if self._day is not None and self._rule.label_is_hour_end:
            start -= _HOUR
        if start.minute or start.second:
            self._issue(IssueKind.NOT_ON_UTC_HOUR, metric, category, index)
            return None
        return start

    def _label_in_day(self, naive: datetime) -> bool:
        """Return True if an hourly label belongs to the requested day.

        The label date must be the requested day. With an end-of-hour rule,
        midnight of the next day is also accepted (the end of the last hour),
        so both layouts (D 00:00 to D 23:00, and D 01:00 to D+1 00:00) keep
        all hours of the day.
        """
        assert self._day is not None
        if naive.date() == self._day:
            return True
        return self._rule.label_is_hour_end and naive == datetime.combine(
            self._day + timedelta(days=1), time()
        )

    def _parse_label(self, label: Any) -> datetime | None:
        if not isinstance(label, str):
            return None
        try:
            if self._day is None:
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

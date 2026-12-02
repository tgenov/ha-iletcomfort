"""Evidence tests for the two vendor label time rules (#280, #281).

The #265 runs show that a vendor hourly label is the START of the hour in
UTC+1 in winter. It is not known if the vendor clock follows DST in summer.
Two candidate rules stay:

- ``CANDIDATE_RULE_FIXED_UTC1``: UTC+1 all year (``Etc/GMT-1``);
- ``CANDIDATE_RULE_EUROPE_WARSAW``: CET in winter, CEST in summer.

These tests run each candidate through the real parser with synthetic data
that has the shape of the #265 responses. The windows are built as the sync
builds them (``RequestWindow.local_day(day, rule.tz)``). The tests pin what
each candidate does, so they stay correct when #281 selects one.

A ``--day 2026-03-29`` run decides: 23 labels mean DST. 24 labels mean FIXED
only if the ``02:00`` value is real energy from a unit that ran that night
(a DST vendor can fill the missing hour with a zero); otherwise the run is
inconclusive.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.iletcomfort.energy_history import (
    Category,
    IssueKind,
    Metric,
    ParseResult,
    RequestWindow,
    TimeRule,
    parse_hourly,
)
from custom_components.iletcomfort.energy_sync import (
    CANDIDATE_RULE_EUROPE_WARSAW,
    CANDIDATE_RULE_FIXED_UTC1,
)

FIXED = CANDIDATE_RULE_FIXED_UTC1
DST = CANDIDATE_RULE_EUROPE_WARSAW
BOTH = pytest.mark.parametrize("rule", [FIXED, DST], ids=["fixed_utc1", "europe_warsaw"])

WINTER_DAY = date(2026, 11, 30)
AUTUMN_CHANGE = date(2026, 10, 25)  # 25 hours in Europe/Warsaw
SPRING_CHANGE = date(2026, 3, 29)  # 23 hours in Europe/Warsaw
SUMMER_DAY = date(2026, 7, 15)

_HOUR = timedelta(hours=1)


def _utc(year: int, month: int, day: int, hour: int) -> datetime:
    return datetime(year, month, day, hour, tzinfo=UTC)


def _consecutive(first: datetime, count: int) -> list[datetime]:
    return [first + _HOUR * i for i in range(count)]


def _labels(day: date, hours: list[int]) -> list[str]:
    return [f"{day.isoformat()} {hour:02d}:00:00" for hour in hours]


def _response(labels: list[str]) -> dict[str, Any]:
    """Return one electricity ``all`` series, in the #265 response shape."""
    return {
        "electricityInfoDTOS": [
            {
                "type": "all",
                "electricityInfoListDTOS": [
                    {"statisticalTime": label, "value": "0.5", "unit": "kWh", "type": "all"}
                    for label in labels
                ],
            }
        ]
    }


def _parse(labels: list[str], day: date, rule: TimeRule) -> ParseResult:
    return parse_hourly(_response(labels), RequestWindow.local_day(day, rule.tz), rule)


def _starts(result: ParseResult) -> list[datetime]:
    assert {(p.metric, p.category) for p in result.points} <= {(Metric.ELECTRICITY, Category.ALL)}
    return [p.start_utc for p in result.points]


def _kinds(result: ParseResult) -> list[IssueKind]:
    return [issue.kind for issue in result.issues]


# --- The candidates --------------------------------------------------------------


def test_the_fixed_candidate_is_utc_plus_one_all_year() -> None:
    """POSIX sign inversion: ``Etc/GMT-1`` is UTC+1, not UTC-1."""
    zone = ZoneInfo("Etc/GMT-1")
    assert FIXED.tz == zone
    for month in (1, 3, 7, 10, 12):
        assert zone.utcoffset(datetime(2026, month, 15)) == timedelta(hours=1)


def test_the_dst_candidate_is_cet_in_winter_and_cest_in_summer() -> None:
    zone = ZoneInfo("Europe/Warsaw")
    assert DST.tz == zone
    assert zone.utcoffset(datetime(2026, 11, 30)) == timedelta(hours=1)
    assert zone.utcoffset(datetime(2026, 7, 15)) == timedelta(hours=2)


@BOTH
def test_both_candidates_read_the_label_as_the_hour_start(rule: TimeRule) -> None:
    assert rule.label_is_hour_end is False
    assert rule.name == "LOCAL_START"


# --- Winter evidence (#281: both candidates agree) -------------------------------


@BOTH
def test_winter_label_noon_starts_at_eleven_utc(rule: TimeRule) -> None:
    """At 11:09 UTC the latest non-zero label was ``12:00`` (#265)."""
    result = _parse(_labels(WINTER_DAY, [12]), WINTER_DAY, rule)

    assert _starts(result) == [_utc(2026, 11, 30, 11)]
    assert result.issues == ()


@BOTH
def test_a_winter_day_is_24_hours_from_23_utc_the_day_before(rule: TimeRule) -> None:
    result = _parse(_labels(WINTER_DAY, list(range(24))), WINTER_DAY, rule)

    assert _starts(result) == _consecutive(_utc(2026, 11, 29, 23), 24)
    assert result.issues == ()


# --- 2026-10-25: the vendor returned 24 labels 00:00-23:00 (#265) ----------------

AUTUMN_LABELS = _labels(AUTUMN_CHANGE, list(range(24)))


def test_autumn_change_fixed_gives_24_consecutive_hours() -> None:
    result = _parse(AUTUMN_LABELS, AUTUMN_CHANGE, FIXED)

    assert _starts(result) == _consecutive(_utc(2026, 10, 24, 23), 24)
    assert result.issues == ()


def test_autumn_change_dst_loses_the_repeated_hour_without_an_issue() -> None:
    """The local day has 25 hours. The one ``02:00`` label is the CEST hour.

    So the CET hour ``02:00`` (01:00 UTC) gets no point, and the parser
    records no issue. This silent gap is the observable difference.
    """
    window = RequestWindow.local_day(AUTUMN_CHANGE, DST.tz)
    assert window.end_utc - window.start_utc == timedelta(hours=25)

    result = _parse(AUTUMN_LABELS, AUTUMN_CHANGE, DST)

    window_hours = _consecutive(_utc(2026, 10, 24, 22), 25)
    missing = _utc(2026, 10, 25, 1)
    assert _starts(result) == [hour for hour in window_hours if hour != missing]
    assert len(result.points) == 24
    assert result.issues == ()


# --- 2026-03-29: the deciding run (#281) -----------------------------------------

SPRING_24_LABELS = _labels(SPRING_CHANGE, list(range(24)))
SPRING_23_LABELS = _labels(SPRING_CHANGE, [h for h in range(24) if h != 2])


def test_spring_change_24_labels_fixed_parses_cleanly() -> None:
    result = _parse(SPRING_24_LABELS, SPRING_CHANGE, FIXED)

    assert _starts(result) == _consecutive(_utc(2026, 3, 28, 23), 24)
    assert result.issues == ()


def test_spring_change_24_labels_dst_drops_the_nonexistent_label() -> None:
    window = RequestWindow.local_day(SPRING_CHANGE, DST.tz)
    assert window.end_utc - window.start_utc == timedelta(hours=23)

    result = _parse(SPRING_24_LABELS, SPRING_CHANGE, DST)

    assert _starts(result) == _consecutive(_utc(2026, 3, 28, 23), 23)
    assert _kinds(result) == [IssueKind.NONEXISTENT_LOCAL_TIME]
    assert result.issues[0].index == 2


def test_spring_change_23_labels_dst_parses_cleanly() -> None:
    result = _parse(SPRING_23_LABELS, SPRING_CHANGE, DST)

    assert _starts(result) == _consecutive(_utc(2026, 3, 28, 23), 23)
    assert result.issues == ()


def test_spring_change_23_labels_fixed_has_a_silent_gap() -> None:
    """The label ``02:00`` is missing, so 01:00 UTC gets no point and no issue."""
    result = _parse(SPRING_23_LABELS, SPRING_CHANGE, FIXED)

    missing = _utc(2026, 3, 29, 1)
    expected = [h for h in _consecutive(_utc(2026, 3, 28, 23), 24) if h != missing]
    assert _starts(result) == expected
    assert result.issues == ()


# --- Summer: the one-hour difference that a backfill keeps -----------------------


@pytest.mark.parametrize(
    ("rule", "expected"),
    [(FIXED, _utc(2026, 7, 15, 11)), (DST, _utc(2026, 7, 15, 10))],
    ids=["fixed_utc1", "europe_warsaw"],
)
def test_summer_label_noon(rule: TimeRule, expected: datetime) -> None:
    result = _parse(_labels(SUMMER_DAY, [12]), SUMMER_DAY, rule)

    assert _starts(result) == [expected]
    assert result.issues == ()


def test_a_summer_day_is_one_hour_apart_between_the_candidates() -> None:
    labels = _labels(SUMMER_DAY, list(range(24)))

    fixed = _parse(labels, SUMMER_DAY, FIXED)
    dst = _parse(labels, SUMMER_DAY, DST)

    assert _starts(fixed) == _consecutive(_utc(2026, 7, 14, 23), 24)
    assert _starts(dst) == _consecutive(_utc(2026, 7, 14, 22), 24)
    assert fixed.issues == () and dst.issues == ()

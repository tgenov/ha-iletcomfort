"""Tests for the pure energy-history parser (#276).

The fixtures in ``tests/fixtures/energy_history/`` have the real response
shapes (#265) and synthetic values.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.iletcomfort.energy_history import (
    MAX_DAILY_KWH,
    UTC_END,
    UTC_START,
    Category,
    EnergyPoint,
    IssueKind,
    Metric,
    ParseResult,
    RequestWindow,
    TimeRule,
    candidate_rules,
    first_instant_of_day,
    merge_results,
    parse_daily,
    parse_hourly,
)

FIXTURES = Path(__file__).parent / "fixtures" / "energy_history"
WARSAW = ZoneInfo("Europe/Warsaw")
KOLKATA = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 6, 15)
JUNE_1 = date(2026, 6, 1)
JUNE_5 = date(2026, 6, 5)
SANTIAGO = ZoneInfo("America/Santiago")


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return data


def _series(result: ParseResult, metric: Metric, category: Category) -> list[EnergyPoint]:
    return [p for p in result.points if p.metric is metric and p.category is category]


def _hourly(data: Any, day: date, rule: TimeRule) -> ParseResult:
    """Parse with the window of ``day`` in the zone of the rule."""
    return parse_hourly(data, RequestWindow.local_day(day, rule.tz), rule)


def _kinds(result: ParseResult) -> list[IssueKind]:
    return [issue.kind for issue in result.issues]


def _one_point(label: str, value: Any = "1.5") -> dict[str, Any]:
    return {
        "electricityInfoDTOS": [
            {
                "type": "all",
                "electricityInfoListDTOS": [
                    {"statisticalTime": label, "value": value, "unit": "kWh", "type": "all"}
                ],
            }
        ]
    }


# --- TimeRule -----------------------------------------------------------------


def test_candidate_rules_have_the_four_named_candidates() -> None:
    rules = candidate_rules(WARSAW)
    assert set(rules) == {"LOCAL_START", "LOCAL_END", "UTC_START", "UTC_END"}
    assert rules["LOCAL_START"] == TimeRule.local_start(WARSAW)
    assert rules["LOCAL_END"] == TimeRule.local_end(WARSAW)
    assert rules["UTC_START"] is UTC_START
    assert rules["UTC_END"] is UTC_END
    assert not UTC_START.label_is_hour_end
    assert UTC_END.label_is_hour_end
    assert TimeRule.local_end(WARSAW).label_is_hour_end


def test_parse_hourly_requires_a_rule() -> None:
    with pytest.raises(TypeError):
        parse_hourly(_load("hourly_full_day.json"), RequestWindow.local_day(DAY, UTC))  # type: ignore[call-arg]


# --- Full day, each rule ------------------------------------------------------


def test_full_day_local_start_gives_24_points_per_series() -> None:
    result = _hourly(_load("hourly_full_day.json"), DAY, TimeRule.local_start(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert len(points) == 24
    # Summer time in Warsaw is UTC+2: local 00:00 is 22:00 UTC on the day before.
    assert points[0].start_utc == datetime(2026, 6, 14, 22, tzinfo=UTC)
    assert points[-1].start_utc == datetime(2026, 6, 15, 21, tzinfo=UTC)
    assert points[0].kwh == Decimal("0.01")
    assert points[23].kwh == Decimal("0.24")
    for category in Category:
        assert len(_series(result, Metric.ELECTRICITY, category)) == 24
    for metric in (Metric.THERMAL_ALL_PRODUCE, Metric.THERMAL_PRODUCE, Metric.THERMAL_REPRODUCE):
        for category in (Category.ALL, Category.COOL, Category.DHW, Category.HEAT):
            assert len(_series(result, metric, category)) == 24
        for category in (Category.IBH, Category.TBH, Category.OTHERS):
            assert _series(result, metric, category) == []


def test_full_day_thermal_fields_map_to_separate_metrics() -> None:
    result = _hourly(_load("hourly_full_day.json"), DAY, UTC_START)
    hour3 = datetime(2026, 6, 15, 3, tzinfo=UTC)

    def at(metric: Metric) -> Decimal:
        (point,) = [p for p in _series(result, metric, Category.HEAT) if p.start_utc == hour3]
        return point.kwh

    # heat is the fourth thermal type (index 3): values (h+1)*(c+1)*k/100.
    assert at(Metric.THERMAL_ALL_PRODUCE) == Decimal("0.48")
    assert at(Metric.THERMAL_PRODUCE) == Decimal("0.32")
    assert at(Metric.THERMAL_REPRODUCE) == Decimal("0.16")


def test_full_day_issues_only_report_the_unknown_extra_key() -> None:
    result = _hourly(_load("hourly_full_day.json"), DAY, UTC_START)
    assert _kinds(result) == [IssueKind.UNKNOWN_KEY]
    assert result.issues[0].key == "outdoorTemperatureDTOS"


def test_utc_start_rule() -> None:
    result = _hourly(_load("hourly_full_day.json"), DAY, UTC_START)
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert [p.start_utc.hour for p in points] == list(range(24))
    assert all(p.start_utc.date() == DAY for p in points)


def test_utc_end_rule_keeps_the_label_at_the_start_of_the_day() -> None:
    result = _hourly(_load("hourly_full_day.json"), DAY, UTC_END)
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    # Label 00:00 is the end of the hour 23:00 on the day before. The response
    # for the day before does not have it, so it is kept.
    assert len(points) == 24
    assert points[0].start_utc == datetime(2026, 6, 14, 23, tzinfo=UTC)
    assert points[0].kwh == Decimal("0.01")
    assert points[-1].start_utc == datetime(2026, 6, 15, 22, tzinfo=UTC)
    assert IssueKind.WRONG_DAY not in _kinds(result)


def test_end_rule_accepts_midnight_of_the_next_day_as_the_last_hour() -> None:
    result = _hourly(_one_point("2026-06-16 00:00:00"), DAY, TimeRule.local_end(WARSAW))
    (point,) = result.points
    # Local 23:00-24:00 on 15 June (UTC+2) starts at 21:00 UTC.
    assert point.start_utc == datetime(2026, 6, 15, 21, tzinfo=UTC)
    assert result.issues == ()


def test_local_end_rule_shifts_one_hour_back() -> None:
    result = _hourly(_one_point("2026-06-15 05:00:00"), DAY, TimeRule.local_end(WARSAW))
    (point,) = result.points
    assert point.start_utc == datetime(2026, 6, 15, 2, tzinfo=UTC)


# --- DST in Europe/Warsaw -----------------------------------------------------


SPRING = date(2026, 3, 29)
AUTUMN = date(2026, 10, 25)


def test_spring_local_start_skips_the_nonexistent_hour() -> None:
    result = _hourly(_load("hourly_dst_spring_warsaw.json"), SPRING, TimeRule.local_start(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert len(points) == 23
    starts = [p.start_utc for p in points]
    assert starts == sorted(set(starts))
    # Local 01:00 CET = 00:00 UTC, local 03:00 CEST = 01:00 UTC: consecutive hours.
    assert starts[1] == datetime(2026, 3, 29, 0, tzinfo=UTC)
    assert starts[2] == datetime(2026, 3, 29, 1, tzinfo=UTC)
    assert points[2].kwh == Decimal("0.04")  # the value of the label 03:00
    nonexistent = [i for i in result.issues if i.kind is IssueKind.NONEXISTENT_LOCAL_TIME]
    # One per series: 7 electricity + 4 thermal + 4 COP points (thermal fields share a label).
    assert len(nonexistent) == 7 + 4 + 4
    assert all(i.index == 2 for i in nonexistent)


def test_spring_local_end_rule() -> None:
    result = _hourly(_load("hourly_dst_spring_warsaw.json"), SPRING, TimeRule.local_end(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    # Label 02:00 does not exist; the other 23 labels give consecutive hours.
    assert len(points) == 23
    starts = [p.start_utc for p in points]
    assert starts == [datetime(2026, 3, 28, 22, tzinfo=UTC) + timedelta(hours=n) for n in range(23)]
    # Label 03:00 CEST (01:00 UTC) ends the hour that starts at 00:00 UTC.
    by_start = {p.start_utc: p.kwh for p in points}
    assert by_start[datetime(2026, 3, 29, 0, tzinfo=UTC)] == Decimal("0.04")


def test_autumn_repeated_label_maps_to_two_distinct_utc_hours() -> None:
    result = _hourly(_load("hourly_dst_autumn_warsaw.json"), AUTUMN, TimeRule.local_start(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert len(points) == 25
    starts = [p.start_utc for p in points]
    assert starts == [datetime(2026, 10, 24, 22, tzinfo=UTC) + timedelta(hours=n) for n in range(25)]
    # First 02:00 is CEST (00:00 UTC), the second is CET (01:00 UTC).
    assert points[2].start_utc == datetime(2026, 10, 25, 0, tzinfo=UTC)
    assert points[2].kwh == Decimal("0.03")
    assert points[3].start_utc == datetime(2026, 10, 25, 1, tzinfo=UTC)
    assert points[3].kwh == Decimal("0.04")
    assert IssueKind.DUPLICATE not in _kinds(result)


def test_autumn_single_ambiguous_label_uses_the_first_occurrence() -> None:
    result = _hourly(_one_point("2026-10-25 02:00:00"), AUTUMN, TimeRule.local_start(WARSAW))
    (point,) = result.points
    assert point.start_utc == datetime(2026, 10, 25, 0, tzinfo=UTC)


def test_third_occurrence_of_an_ambiguous_label_is_a_duplicate() -> None:
    data = _one_point("2026-10-25 02:00:00", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    series.append({**series[0], "value": "3"})
    result = _hourly(data, AUTUMN, TimeRule.local_start(WARSAW))
    assert [(p.start_utc.hour, p.kwh) for p in result.points] == [(0, Decimal(1)), (1, Decimal(3))]
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_repeated_label_under_a_utc_rule_is_a_duplicate_and_last_wins() -> None:
    data = _one_point("2026-06-15 04:00:00", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    result = _hourly(data, DAY, UTC_START)
    (point,) = result.points
    assert point.kwh == Decimal(2)
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_repeated_unambiguous_local_label_is_a_duplicate() -> None:
    data = _one_point("2026-06-15 04:00:00", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    result = _hourly(data, DAY, TimeRule.local_start(WARSAW))
    (point,) = result.points
    assert point.kwh == Decimal(2)
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_half_hour_offset_zone_drops_points_not_on_the_utc_hour() -> None:
    result = _hourly(_one_point("2026-06-15 04:00:00"), DAY, TimeRule.local_start(KOLKATA))
    assert result.points == ()
    assert _kinds(result) == [IssueKind.NOT_ON_UTC_HOUR]


# --- Values -------------------------------------------------------------------


def test_null_and_empty_values_give_no_point() -> None:
    result = _hourly(_load("hourly_null_values.json"), DAY, UTC_START)
    electricity = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert len(electricity) == 22
    assert {p.start_utc.hour for p in electricity}.isdisjoint({5, 6})
    assert all(p.kwh > 0 for p in electricity)
    assert {p.start_utc.hour for p in _series(result, Metric.THERMAL_PRODUCE, Category.ALL)} == (
        set(range(24)) - {7}
    )
    assert {
        p.start_utc.hour for p in _series(result, Metric.THERMAL_ALL_PRODUCE, Category.ALL)
    } == set(range(24)) - {8}
    assert {
        p.start_utc.hour for p in _series(result, Metric.THERMAL_REPRODUCE, Category.ALL)
    } == set(range(24)) - {9}
    missing = [i for i in result.issues if i.kind is IssueKind.MISSING_VALUE]
    assert [(i.metric, i.index) for i in missing] == [
        (Metric.ELECTRICITY, 5),
        (Metric.ELECTRICITY, 6),
        (Metric.THERMAL_PRODUCE, 7),
        (Metric.THERMAL_ALL_PRODUCE, 8),
        (Metric.THERMAL_REPRODUCE, 9),
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.35", Decimal("0.35")),
        ("  2.50 ", Decimal("2.50")),
        ("0", Decimal(0)),
        ("-0", Decimal(0)),
        ("1e-2", Decimal("0.01")),
        (3, Decimal(3)),
        (0.1, Decimal("0.1")),
    ],
)
def test_valid_values_are_parsed_exactly(raw: Any, expected: Decimal) -> None:
    result = _hourly(_one_point("2026-06-15 04:00:00", raw), DAY, UTC_START)
    (point,) = result.points
    assert point.kwh == expected
    assert not point.kwh.is_signed()
    assert result.issues == ()


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("-0.5", IssueKind.NEGATIVE_VALUE),
        (-1, IssueKind.NEGATIVE_VALUE),
        ("NaN", IssueKind.INVALID_VALUE),
        ("Infinity", IssueKind.INVALID_VALUE),
        (float("nan"), IssueKind.INVALID_VALUE),
        (float("inf"), IssueKind.INVALID_VALUE),
        ("1,5", IssueKind.INVALID_VALUE),
        ("1_000", IssueKind.INVALID_VALUE),
        ("abc", IssueKind.INVALID_VALUE),
        (True, IssueKind.INVALID_VALUE),
        ([1], IssueKind.INVALID_VALUE),
        ({"v": 1}, IssueKind.INVALID_VALUE),
        (None, IssueKind.MISSING_VALUE),
        ("", IssueKind.MISSING_VALUE),
        ("   ", IssueKind.MISSING_VALUE),
    ],
)
def test_bad_values_are_dropped_with_an_issue(raw: Any, kind: IssueKind) -> None:
    result = _hourly(_one_point("2026-06-15 04:00:00", raw), DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [kind]


def test_issue_text_never_contains_the_value_or_the_label() -> None:
    result = _hourly(_one_point("2026-06-15 04:00:00", "-987.654"), DAY, UTC_START)
    (issue,) = result.issues
    assert "987" not in str(issue)
    assert "2026" not in str(issue)
    bad_label = _hourly(_one_point("SECRET 04:00"), DAY, UTC_START)
    assert "SECRET" not in str(bad_label.issues[0])


# --- Labels -------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "2026-06-15",
        "2026-06-15 04:00",
        "2026-06-15T04:00:00",
        "2026-06-15 04:30:00",
        "2026-06-15 04:00:05",
        "2026-06-15 24:00:00",
        "2026-13-15 04:00:00",
        " 2026-06-15 04:00:00",
        "",
        None,
        1750000000,
    ],
)
def test_bad_hourly_labels_are_dropped(label: Any) -> None:
    result = _hourly(_one_point(label), DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.BAD_LABEL]


@pytest.mark.parametrize(
    ("label", "rule"),
    [
        ("2026-06-14 04:00:00", UTC_START),
        ("2026-06-16 00:00:00", UTC_START),
        ("2026-06-16 00:00:00", TimeRule.local_start(WARSAW)),
        ("2026-06-14 23:00:00", UTC_END),
        ("2026-06-14 23:00:00", TimeRule.local_end(WARSAW)),
        ("2026-06-16 01:00:00", UTC_END),
        ("2026-06-17 00:00:00", UTC_END),
    ],
)
def test_hourly_label_from_another_day_is_dropped(label: str, rule: TimeRule) -> None:
    result = _hourly(_one_point(label), DAY, rule)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.WRONG_DAY]


# --- Shape --------------------------------------------------------------------


@pytest.mark.parametrize("data", [None, {}])
def test_no_data(data: Any) -> None:
    result = _hourly(data, DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.NO_DATA]


@pytest.mark.parametrize("data", [[], "x", 3])
def test_malformed_data(data: Any) -> None:
    result = _hourly(data, DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.MALFORMED]


def test_malformed_series_and_points_do_not_raise() -> None:
    data = {
        "electricityInfoDTOS": [
            "x",
            {"type": "heat"},
            {"type": "dhw", "electricityInfoListDTOS": "x"},
            {"type": "all", "electricityInfoListDTOS": [None, 3]},
            {"electricityInfoListDTOS": []},
        ],
        "energyInfoListDTOS": {"type": "all"},
        "copInfoListDTOS": None,
    }
    result = _hourly(data, DAY, UTC_START)
    assert result.points == ()
    assert IssueKind.UNKNOWN_CATEGORY in _kinds(result)
    assert _kinds(result).count(IssueKind.MALFORMED) == 6


def test_unknown_type_and_extra_key() -> None:
    result = _hourly(_load("hourly_unknown_type_extra_key.json"), DAY, UTC_START)
    assert {p.category for p in result.points if p.metric is Metric.ELECTRICITY} == {Category.ALL}
    unknown_category = [i for i in result.issues if i.kind is IssueKind.UNKNOWN_CATEGORY]
    assert len(unknown_category) == 1
    assert unknown_category[0].metric is Metric.ELECTRICITY
    unknown_keys = sorted(i.key or "" for i in result.issues if i.kind is IssueKind.UNKNOWN_KEY)
    assert unknown_keys == ["mysterySeriesDTOS", "outdoorTemperatureDTOS"]
    assert result.counts()[IssueKind.UNKNOWN_CATEGORY] == 1


def test_category_type_is_case_insensitive() -> None:
    data = _one_point("2026-06-15 04:00:00")
    data["electricityInfoDTOS"][0]["type"] = "HEAT"
    (point,) = _hourly(data, DAY, UTC_START).points
    assert point.category is Category.HEAT


def test_parse_hourly_cop_series_and_omit_idle_zeros() -> None:
    """copInfoListDTOS parses positive COP values and omits idle 0.00 hours (#563)."""
    data = {
        "copInfoListDTOS": [
            {
                "type": "all",
                "copInfoListDTOS": [
                    {"statisticalTime": "2026-06-15 00:00:00", "value": "0.00", "type": "all"},
                    {"statisticalTime": "2026-06-15 01:00:00", "value": "3.45", "type": "all"},
                    {"statisticalTime": "2026-06-15 02:00:00", "value": "", "type": "all"},
                    {"statisticalTime": "2026-06-15 03:00:00", "value": None, "type": "all"},
                ],
            },
            {
                "type": "heat",
                "copInfoListDTOS": [
                    {"statisticalTime": "2026-06-15 01:00:00", "value": "3.80", "type": "heat"},
                ],
            },
            {
                "type": "dhw",
                "copInfoListDTOS": [
                    {"statisticalTime": "2026-06-15 01:00:00", "value": "2.60", "type": "dhw"},
                ],
            },
            {
                "type": "cool",
                "copInfoListDTOS": [
                    {"statisticalTime": "2026-06-15 01:00:00", "value": "4.10", "type": "cool"},
                ],
            },
        ]
    }
    result = _hourly(data, DAY, UTC_START)
    assert [(p.metric, p.category, p.start_utc.hour, p.value) for p in result.points] == [
        (Metric.COP, Category.ALL, 1, Decimal("3.45")),
        (Metric.COP, Category.COOL, 1, Decimal("4.10")),
        (Metric.COP, Category.DHW, 1, Decimal("2.60")),
        (Metric.COP, Category.HEAT, 1, Decimal("3.80")),
    ]
    # Idle 0.00 is omitted without an issue; "" and None record MISSING_VALUE.
    assert _kinds(result) == [IssueKind.MISSING_VALUE, IssueKind.MISSING_VALUE]


def test_parse_cop_rejects_negative_over_limit_sentinel_and_unexpected_unit() -> None:
    data = {
        "copInfoListDTOS": [
            {
                "type": "all",
                "copInfoListDTOS": [
                    {"statisticalTime": "2026-06-15 00:00:00", "value": "-1.5"},
                    {"statisticalTime": "2026-06-15 01:00:00", "value": "25.0"},
                    {"statisticalTime": "2026-06-15 02:00:00", "value": "32.767"},
                    {"statisticalTime": "2026-06-15 03:00:00", "value": "3.5", "unit": "kWh"},
                    {"statisticalTime": "2026-06-15 04:00:00", "value": "3.5", "unit": ""},
                ],
            }
        ]
    }
    result = _hourly(data, DAY, UTC_START)
    assert len(result.points) == 1
    assert result.points[0].start_utc.hour == 4
    assert result.points[0].value == Decimal("3.5")
    assert _kinds(result) == [
        IssueKind.NEGATIVE_VALUE,
        IssueKind.INVALID_VALUE,
        IssueKind.INVALID_VALUE,
        IssueKind.UNEXPECTED_UNIT,
    ]


def test_parse_daily_cop_series() -> None:
    data = {
        "copInfoListDTOS": [
            {
                "type": "all",
                "copInfoListDTOS": [
                    {"statisticalTime": "2026-06-15", "value": "0.00"},
                    {"statisticalTime": "2026-06-16", "value": "3.21"},
                ],
            }
        ]
    }
    result = parse_daily(data, date(2026, 6, 15), date(2026, 6, 16), UTC_START)
    assert len(result.points) == 1
    assert result.points[0].metric is Metric.COP
    assert result.points[0].category is Category.ALL
    assert result.points[0].start_utc == datetime(2026, 6, 16, 0, tzinfo=UTC)
    assert result.points[0].value == Decimal("3.21")


def test_parse_cop_null_is_ignored_and_non_list_is_malformed() -> None:
    null_result = _hourly({"copInfoListDTOS": None}, DAY, UTC_START)
    assert null_result.points == ()
    assert null_result.issues == ()

    bad_result = _hourly({"copInfoListDTOS": {"type": "all"}}, DAY, UTC_START)
    assert bad_result.points == ()
    assert len(bad_result.issues) == 1
    assert bad_result.issues[0].kind is IssueKind.MALFORMED
    assert bad_result.issues[0].metric is Metric.COP


def test_energy_point_rejects_zero_or_over_limit_cop() -> None:
    with pytest.raises(ValueError, match="cop"):
        EnergyPoint(datetime(2026, 6, 15, 0, tzinfo=UTC), Metric.COP, Category.ALL, Decimal("0"))
    with pytest.raises(ValueError, match="cop"):
        EnergyPoint(datetime(2026, 6, 15, 0, tzinfo=UTC), Metric.COP, Category.ALL, Decimal("21"))


def test_unsafe_unknown_key_is_not_echoed() -> None:
    data: dict[str, Any] = {"electricityInfoDTOS": [], "bad key<script>": [], "k" * 200: []}
    result = _hourly(data, DAY, UTC_START)
    keys = {i.key for i in result.issues if i.kind is IssueKind.UNKNOWN_KEY}
    assert keys == {None}


def test_points_are_sorted() -> None:
    result = _hourly(_load("hourly_full_day.json"), DAY, TimeRule.local_start(WARSAW))
    keys = [(p.metric.value, p.category.value, p.start_utc) for p in result.points]
    assert keys == sorted(keys)


# --- Daily --------------------------------------------------------------------


def test_daily_range_with_a_missing_day() -> None:
    result = parse_daily(_load("daily_range_missing_day.json"), JUNE_1, JUNE_5, TimeRule.local_start(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    # One row at local midnight (22:00 UTC the day before); 3 June is absent.
    assert [p.start_utc for p in points] == [
        datetime(2026, 5, 31, 22, tzinfo=UTC),
        datetime(2026, 6, 1, 22, tzinfo=UTC),
        datetime(2026, 6, 3, 22, tzinfo=UTC),
        datetime(2026, 6, 4, 22, tzinfo=UTC),
    ]
    assert [p.kwh for p in points] == [Decimal("0.01"), Decimal("0.02"), Decimal("0.03"), Decimal("0.04")]
    assert _kinds(result) == [IssueKind.UNKNOWN_KEY]


@pytest.mark.parametrize("rule", [UTC_START, UTC_END])
def test_daily_utc_rules_use_utc_midnight(rule: TimeRule) -> None:
    result = parse_daily(_load("daily_range_missing_day.json"), JUNE_1, JUNE_5, rule)
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert points[0].start_utc == datetime(2026, 6, 1, tzinfo=UTC)


def test_daily_local_end_rule_is_the_same_as_local_start() -> None:
    data = _load("daily_range_missing_day.json")
    assert parse_daily(data, JUNE_1, JUNE_5, TimeRule.local_end(WARSAW)) == parse_daily(
        data, JUNE_1, JUNE_5, TimeRule.local_start(WARSAW)
    )


@pytest.mark.parametrize("label", ["2026-06-15 00:00:00", "2026-6-15", "x", None])
def test_bad_daily_labels(label: Any) -> None:
    result = parse_daily(_one_point(label), DAY, DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.BAD_LABEL]


def test_daily_duplicate_last_wins() -> None:
    data = _one_point("2026-06-15", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    result = parse_daily(data, DAY, DAY, UTC_START)
    (point,) = result.points
    assert point.kwh == Decimal(2)
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_daily_half_hour_zone_is_dropped() -> None:
    result = parse_daily(_one_point("2026-06-15"), DAY, DAY, TimeRule.local_start(KOLKATA))
    assert result.points == ()
    assert _kinds(result) == [IssueKind.NOT_ON_UTC_HOUR]


# --- EnergyPoint invariants ---------------------------------------------------


@pytest.mark.parametrize(
    ("start", "kwh"),
    [
        (datetime(2026, 6, 15, 4), Decimal(1)),
        (datetime(2026, 6, 15, 4, tzinfo=WARSAW), Decimal(1)),
        (datetime(2026, 6, 15, 4, 30, tzinfo=UTC), Decimal(1)),
        (datetime(2026, 6, 15, 4, tzinfo=UTC), Decimal(-1)),
        (datetime(2026, 6, 15, 4, tzinfo=UTC), Decimal("NaN")),
    ],
)
def test_energy_point_rejects_invalid_values(start: datetime, kwh: Decimal) -> None:
    with pytest.raises(ValueError):
        EnergyPoint(start, Metric.ELECTRICITY, Category.ALL, kwh)


def test_energy_history_has_no_home_assistant_import() -> None:
    path = Path(__file__).parent.parent / "custom_components" / "iletcomfort" / "energy_history.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 or node.module is None, "no package-relative imports"
            assert not (node.module or "").startswith("homeassistant")
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("homeassistant") for a in node.names)


# --- Review fixes: request window separate from the rule ----------------------


def _utc_labels_for_warsaw_day() -> dict[str, Any]:
    start = datetime(2026, 6, 14, 22, tzinfo=UTC)
    labels = [(start + n * HOUR_TD).strftime("%Y-%m-%d %H:%M:%S") for n in range(24)]
    return {
        "electricityInfoDTOS": [
            {
                "type": "all",
                "electricityInfoListDTOS": [
                    {"statisticalTime": label, "value": "1", "unit": "kWh"} for label in labels
                ],
            }
        ]
    }


HOUR_TD = timedelta(hours=1)
WARSAW_DAY = RequestWindow.local_day(DAY, WARSAW)


def test_utc_labels_with_a_warsaw_request_day_keep_all_hours() -> None:
    result = parse_hourly(_utc_labels_for_warsaw_day(), WARSAW_DAY, UTC_START)
    assert len(result.points) == 24
    assert result.points[0].start_utc == datetime(2026, 6, 14, 22, tzinfo=UTC)
    assert result.issues == ()


def test_utc_end_labels_with_a_warsaw_request_day() -> None:
    result = parse_hourly(_utc_labels_for_warsaw_day(), WARSAW_DAY, UTC_END)
    # The label at the window start ends the hour before the window.
    assert len(result.points) == 24
    assert result.points[0].start_utc == datetime(2026, 6, 14, 21, tzinfo=UTC)


def test_local_labels_read_as_utc_in_a_warsaw_window_lose_two_hours() -> None:
    result = parse_hourly(_load("hourly_full_day.json"), WARSAW_DAY, UTC_START)
    assert len(_series(result, Metric.ELECTRICITY, Category.ALL)) == 22


def test_request_window_of_dst_days() -> None:
    spring = RequestWindow.local_day(SPRING, WARSAW)
    autumn = RequestWindow.local_day(AUTUMN, WARSAW)
    assert spring.end_utc - spring.start_utc == timedelta(hours=23)
    assert autumn.end_utc - autumn.start_utc == timedelta(hours=25)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (datetime(2026, 6, 15, tzinfo=UTC), datetime(2026, 6, 15, tzinfo=UTC)),
        (datetime(2026, 6, 15), datetime(2026, 6, 16, tzinfo=UTC)),
    ],
)
def test_request_window_validation(start: datetime, end: datetime) -> None:
    with pytest.raises(ValueError):
        RequestWindow(start, end)


# --- Review fixes: end-of-hour DST layouts ------------------------------------


def _starts(result: ParseResult) -> list[datetime]:
    return [p.start_utc for p in _series(result, Metric.ELECTRICITY, Category.ALL)]


def test_autumn_end_true_labels_give_25_consecutive_hours() -> None:
    result = _hourly(_load("hourly_dst_autumn_end_true_warsaw.json"), AUTUMN, TimeRule.local_end(WARSAW))
    assert _starts(result) == [datetime(2026, 10, 24, 22, tzinfo=UTC) + n * HOUR_TD for n in range(25)]
    assert result.issues == ()


def test_autumn_end_wallclock_labels_lose_one_hour_deterministically() -> None:
    result = _hourly(
        _load("hourly_dst_autumn_end_wallclock_warsaw.json"), AUTUMN, TimeRule.local_end(WARSAW)
    )
    starts = _starts(result)
    assert len(starts) == 24
    assert datetime(2026, 10, 25, 0, tzinfo=UTC) not in starts  # the lost hour
    by_start = {p.start_utc: p.kwh for p in _series(result, Metric.ELECTRICITY, Category.ALL)}
    # The repeated label 03 ends the same UTC hour twice; the later value wins.
    assert by_start[datetime(2026, 10, 25, 1, tzinfo=UTC)] == Decimal("0.04")
    duplicates = [i for i in result.issues if i.kind is IssueKind.DUPLICATE]
    assert {i.index for i in duplicates} == {3}
    assert set(_kinds(result)) == {IssueKind.DUPLICATE}


def test_spring_end_true_labels_give_23_consecutive_hours() -> None:
    result = _hourly(_load("hourly_dst_spring_end_true_warsaw.json"), SPRING, TimeRule.local_end(WARSAW))
    assert _starts(result) == [datetime(2026, 3, 28, 23, tzinfo=UTC) + n * HOUR_TD for n in range(23)]
    assert result.issues == ()


def test_spring_end_wallclock_labels_lose_the_hour_of_the_gap_label() -> None:
    result = _hourly(
        _load("hourly_dst_spring_end_wallclock_warsaw.json"), SPRING, TimeRule.local_end(WARSAW)
    )
    starts = _starts(result)
    assert len(starts) == 22
    assert datetime(2026, 3, 29, 0, tzinfo=UTC) not in starts
    assert set(_kinds(result)) == {IssueKind.NONEXISTENT_LOCAL_TIME}


def test_ambiguous_label_fold_follows_list_order_not_time_order() -> None:
    data = _one_point("2026-10-25 03:00:00", "3")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    for label, value in (("2026-10-25 02:00:00", "2b"), ("2026-10-25 02:00:00", "2a")):
        series.append({**series[0], "statisticalTime": label, "value": value})
    series[1]["value"] = "20"
    series[2]["value"] = "21"
    result = _hourly(data, AUTUMN, TimeRule.local_start(WARSAW))
    by_start = {p.start_utc: p.kwh for p in result.points}
    # A descending list still gives the first 02 to summer time (00:00 UTC).
    assert by_start[datetime(2026, 10, 25, 0, tzinfo=UTC)] == Decimal(20)
    assert by_start[datetime(2026, 10, 25, 1, tzinfo=UTC)] == Decimal(21)


def test_merge_results_joins_the_shared_hour_of_two_days() -> None:
    rule = TimeRule.local_end(WARSAW)
    day1 = _hourly(_one_point("2026-06-16 00:00:00", "1"), DAY, rule)
    day2 = _hourly(_one_point("2026-06-16 00:00:00", "2"), date(2026, 6, 16), rule)
    assert day1.points[0].start_utc == day2.points[0].start_utc
    merged = merge_results([day1, day2])
    (point,) = merged.points
    assert point.kwh == Decimal(2)
    assert _kinds(merged) == [IssueKind.DUPLICATE]


# --- Review fixes: never raise, ranges ----------------------------------------


@pytest.mark.parametrize("label", ["0001-01-01 00:00:00", "9999-12-31 23:00:00"])
def test_labels_at_the_edge_of_the_datetime_range_do_not_raise(label: str) -> None:
    rule = TimeRule.local_start(ZoneInfo("Asia/Tokyo"))
    result = parse_hourly(_one_point(label), RequestWindow.local_day(DAY, WARSAW), rule)
    assert result.points == ()
    assert len(result.issues) == 1
    assert result.issues[0].kind in (IssueKind.BAD_LABEL, IssueKind.WRONG_DAY)


def test_daily_edge_label_does_not_raise() -> None:
    first = date(1, 1, 1)
    result = parse_daily(_one_point("0001-01-01"), first, first, TimeRule.local_start(ZoneInfo("Asia/Tokyo")))
    assert result.points == ()
    assert _kinds(result) == [IssueKind.BAD_LABEL]


@pytest.mark.parametrize("label", ["2026-05-31", "2026-06-06"])
def test_daily_label_outside_the_range_is_wrong_day(label: str) -> None:
    result = parse_daily(_one_point(label), JUNE_1, JUNE_5, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.WRONG_DAY]


def test_daily_point_in_a_zone_without_local_midnight() -> None:
    day = date(2026, 9, 6)  # America/Santiago: 00:00 does not exist, 01:00 -03 is first.
    assert first_instant_of_day(day, SANTIAGO) == datetime(2026, 9, 6, 4, tzinfo=UTC)
    (point,) = parse_daily(_one_point("2026-09-06"), day, day, TimeRule.local_start(SANTIAGO)).points
    assert point.start_utc == datetime(2026, 9, 6, 4, tzinfo=UTC)
    window = RequestWindow.local_day(day, SANTIAGO)
    assert window.end_utc - window.start_utc == timedelta(hours=23)


# --- Review fixes: values and units -------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["1e400", "100.01", 65535, 4294967295, "4294967295", "65.535", "32.767", 2147483647],
)
def test_implausible_and_sentinel_hourly_values_are_invalid(raw: Any) -> None:
    result = _hourly(_one_point("2026-06-15 04:00:00", raw), DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.INVALID_VALUE]


def test_hourly_limit_is_inclusive() -> None:
    (point,) = _hourly(_one_point("2026-06-15 04:00:00", "100"), DAY, UTC_START).points
    assert point.kwh == Decimal(100)


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("2400", True),
        ("2400.01", False),
        ("655.35", True),  # scaled sentinels apply to hourly values only
        ("327.67", True),
        ("150", True),
        (65535, False),  # raw integer sentinels apply to both
        ("32767", False),
    ],
)
def test_daily_limit_and_scaled_sentinels(raw: str, kept: bool) -> None:
    result = parse_daily(_one_point("2026-06-15", raw), DAY, DAY, UTC_START)
    assert bool(result.points) is kept
    assert _kinds(result) == ([] if kept else [IssueKind.INVALID_VALUE])


@pytest.mark.parametrize("unit", ["kWh", "KWH", " kwh ", None, ""])
def test_kwh_or_missing_unit_is_accepted(unit: Any) -> None:
    data = _one_point("2026-06-15 04:00:00")
    data["electricityInfoDTOS"][0]["electricityInfoListDTOS"][0]["unit"] = unit
    assert len(_hourly(data, DAY, UTC_START).points) == 1


def test_missing_unit_key_is_accepted() -> None:
    data = _one_point("2026-06-15 04:00:00")
    del data["electricityInfoDTOS"][0]["electricityInfoListDTOS"][0]["unit"]
    assert len(_hourly(data, DAY, UTC_START).points) == 1


@pytest.mark.parametrize("unit", ["Wh", "MWh", "kW", 5, ["kWh"]])
def test_other_units_are_dropped(unit: Any) -> None:
    data = _one_point("2026-06-15 04:00:00")
    data["electricityInfoDTOS"][0]["electricityInfoListDTOS"][0]["unit"] = unit
    result = _hourly(data, DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.UNEXPECTED_UNIT]


def test_thermal_point_with_another_unit_drops_all_three_fields() -> None:
    data = _load("hourly_full_day.json")
    data["energyInfoListDTOS"][0]["energyInfoListDTOS"][4]["unit"] = "MJ"
    result = _hourly(data, DAY, UTC_START)
    for metric in (Metric.THERMAL_ALL_PRODUCE, Metric.THERMAL_PRODUCE, Metric.THERMAL_REPRODUCE):
        assert len(_series(result, metric, Category.ALL)) == 23
    assert result.counts()[IssueKind.UNEXPECTED_UNIT] == 1


def test_energy_point_repr_has_no_value() -> None:
    point = EnergyPoint(datetime(2026, 6, 15, tzinfo=UTC), Metric.ELECTRICITY, Category.ALL, Decimal("12.345"))
    assert "12.345" not in repr(point)


def test_energy_point_refuses_a_value_above_the_daily_limit() -> None:
    with pytest.raises(ValueError):
        EnergyPoint(
            datetime(2026, 6, 15, tzinfo=UTC), Metric.ELECTRICITY, Category.ALL, MAX_DAILY_KWH + 1
        )


# --- Parse window and re-import range -----------------------------------------


def test_point_range_of_start_and_end_rules() -> None:
    window = RequestWindow.local_day(DAY, WARSAW)
    assert window.point_range(TimeRule.local_start(WARSAW)) == (window.start_utc, window.end_utc)
    assert window.point_range(TimeRule.local_end(WARSAW)) == (
        window.start_utc - HOUR_TD,
        window.end_utc,
    )


@pytest.mark.parametrize(
    ("fixture", "day"),
    [
        ("hourly_full_day.json", DAY),
        ("hourly_dst_autumn_warsaw.json", AUTUMN),
        ("hourly_dst_autumn_end_true_warsaw.json", AUTUMN),
        ("hourly_dst_spring_warsaw.json", SPRING),
        ("hourly_dst_spring_end_true_warsaw.json", SPRING),
    ],
)
@pytest.mark.parametrize("make_rule", [TimeRule.local_start, TimeRule.local_end])
def test_parsed_points_fit_the_reimport_range(fixture: str, day: date, make_rule: Any) -> None:
    from custom_components.iletcomfort.energy_statistics import plan_reimport

    rule = make_rule(WARSAW)
    window = RequestWindow.local_day(day, WARSAW)
    result = parse_hourly(_load(fixture), window, rule)
    range_start, range_end = window.point_range(rule)
    for metric in Metric:
        for category in Category:
            points = _series(result, metric, category)
            if not points:
                continue
            assert all(range_start <= p.start_utc < range_end for p in points)
            plan = plan_reimport(
                points, None, [], [], range_start=range_start, range_end=range_end
            )
            assert len(plan.rows) == len(points)


# --- Thermal analysis (/thermal/analysis/result) parser (#529) -----------------


def test_parse_thermal_analysis_hourly_totals_only_and_utc_floor() -> None:
    from custom_components.iletcomfort.energy_history import parse_thermal_analysis_hourly

    payload = {
        "version": "v2",
        "totalPowerReport": {
            "powerReportList": [
                {
                    "periodOfTime": "2026-12-04 00:06:14",
                    "theHeatingPower": 1.25,
                    "theHotWaterPower": 0.50,
                    "theRefrigerationPower": 0.0,
                    "theNoPatternPower": 0.05,
                    "theHeatingThermal": 4.00,
                    "theHotWaterThermal": 1.50,
                    "theRefrigerationThermal": None,
                    "theNoPatternThermal": 0.10,
                },
                {
                    "periodOfTime": "2026-12-04 23:02:45",
                    "theHeatingPower": "0.80",
                    "theHotWaterPower": None,
                    "theRefrigerationPower": None,
                    "theNoPatternPower": None,
                    "theHeatingThermal": "2.40",
                    "theHotWaterThermal": None,
                    "theRefrigerationThermal": None,
                    "theNoPatternThermal": None,
                },
            ]
        },
        # TBH is already included in the raw power sum on Dec 4 (1.0000 vs 1.1664);
        # auxiliaryRunningTimeReportList must NOT be added on top or emitted as TBH.
        "totalAuxiliaryRunningReport": {
            "auxiliaryRunningTimeReportList": [
                {
                    "periodOfTime": "2026-12-04 00:06:14",
                    "tbhElectricity": 0.50,
                    "ibhElectricity": 0.25,
                }
            ]
        },
    }

    result = parse_thermal_analysis_hourly(payload, date(2026, 12, 4))

    assert result.issues == ()
    assert {(p.metric, p.category) for p in result.points} == {
        (Metric.ELECTRICITY, Category.ALL),
        (Metric.THERMAL_ALL_PRODUCE, Category.ALL),
    }
    elec = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert [(p.start_utc, p.kwh) for p in elec] == [
        (datetime(2026, 12, 4, 0, tzinfo=UTC), Decimal("1.80")),
        (datetime(2026, 12, 4, 23, tzinfo=UTC), Decimal("0.80")),
    ]
    thermal = _series(result, Metric.THERMAL_ALL_PRODUCE, Category.ALL)
    assert [(p.start_utc, p.kwh) for p in thermal] == [
        (datetime(2026, 12, 4, 0, tzinfo=UTC), Decimal("5.60")),
        (datetime(2026, 12, 4, 23, tzinfo=UTC), Decimal("2.40")),
    ]


def test_parse_thermal_analysis_hourly_unwraps_data_and_handles_edge_cases() -> None:
    from custom_components.iletcomfort.energy_history import parse_thermal_analysis_hourly

    # Nested under "data", time-only periodOfTime, wrong-day, bad-label, all-missing,
    # negative component, sentinel/over-limit, and duplicate hour (last wins).
    payload = {
        "data": {
            "totalPowerReport": {
                "powerReportList": [
                    {
                        "periodOfTime": "01:04:10",
                        "theHeatingPower": 1.0,
                        "theHeatingThermal": 3.0,
                    },
                    {
                        "periodOfTime": "2026-12-04 01:09:00",
                        "theHeatingPower": 1.5,
                        "theHeatingThermal": 4.5,
                    },
                    {
                        "periodOfTime": "2026-12-05 00:05:00",
                        "theHeatingPower": 2.0,
                    },
                    {
                        "periodOfTime": "not-a-time",
                        "theHeatingPower": 2.0,
                    },
                    {
                        # All electricity & thermal components missing -> no point (not zero)
                        "periodOfTime": "2026-12-04 02:05:00",
                    },
                    {
                        # Negative component drops the electricity total for this hour
                        "periodOfTime": "2026-12-04 03:05:00",
                        "theHeatingPower": 1.0,
                        "theHotWaterPower": -0.5,
                        "theHeatingThermal": 2.0,
                    },
                    {
                        # Sum exceeding MAX_HOURLY_KWH drops the hour total
                        "periodOfTime": "2026-12-04 04:05:00",
                        "theHeatingPower": 60.0,
                        "theHotWaterPower": 50.0,
                    },
                ]
            }
        }
    }

    result = parse_thermal_analysis_hourly(payload, date(2026, 12, 4))

    elec = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert [(p.start_utc, p.kwh) for p in elec] == [
        (datetime(2026, 12, 4, 1, tzinfo=UTC), Decimal("1.5")),
    ]
    thermal = _series(result, Metric.THERMAL_ALL_PRODUCE, Category.ALL)
    assert [(p.start_utc, p.kwh) for p in thermal] == [
        (datetime(2026, 12, 4, 1, tzinfo=UTC), Decimal("4.5")),
        (datetime(2026, 12, 4, 3, tzinfo=UTC), Decimal("2.0")),
    ]
    counts = result.counts()
    assert counts[IssueKind.DUPLICATE] == 2  # elec + thermal at 01:00
    assert counts[IssueKind.WRONG_DAY] == 1
    assert counts[IssueKind.BAD_LABEL] == 1
    assert counts[IssueKind.NEGATIVE_VALUE] == 1
    assert counts[IssueKind.INVALID_VALUE] == 1


@pytest.mark.parametrize(
    ("payload", "expected_issue"),
    [
        (None, IssueKind.NO_DATA),
        ([], IssueKind.MALFORMED),
        ({"success": False, "errorCode": 500}, IssueKind.NO_DATA),
        ({"totalPowerReport": {"powerReportList": []}}, IssueKind.NO_DATA),
        ({"totalPowerReport": {"powerReportList": "bad"}}, IssueKind.MALFORMED),
    ],
)
def test_parse_thermal_analysis_hourly_empty_or_malformed(
    payload: Any, expected_issue: IssueKind
) -> None:
    from custom_components.iletcomfort.energy_history import parse_thermal_analysis_hourly

    result = parse_thermal_analysis_hourly(payload, date(2026, 12, 4))
    assert result.points == ()
    assert expected_issue in _kinds(result)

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
    UTC_END,
    UTC_START,
    Category,
    EnergyPoint,
    IssueKind,
    Metric,
    ParseResult,
    TimeRule,
    candidate_rules,
    parse_daily,
    parse_hourly,
)

FIXTURES = Path(__file__).parent / "fixtures" / "energy_history"
WARSAW = ZoneInfo("Europe/Warsaw")
KOLKATA = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 6, 15)


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return data


def _series(result: ParseResult, metric: Metric, category: Category) -> list[EnergyPoint]:
    return [p for p in result.points if p.metric is metric and p.category is category]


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
        parse_hourly(_load("hourly_full_day.json"), DAY)  # type: ignore[call-arg]


# --- Full day, each rule ------------------------------------------------------


def test_full_day_local_start_gives_24_points_per_series() -> None:
    result = parse_hourly(_load("hourly_full_day.json"), DAY, TimeRule.local_start(WARSAW))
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
    result = parse_hourly(_load("hourly_full_day.json"), DAY, UTC_START)
    hour3 = datetime(2026, 6, 15, 3, tzinfo=UTC)

    def at(metric: Metric) -> Decimal:
        (point,) = [p for p in _series(result, metric, Category.HEAT) if p.start_utc == hour3]
        return point.kwh

    # heat is the fourth thermal type (index 3): values (h+1)*(c+1)*k/100.
    assert at(Metric.THERMAL_ALL_PRODUCE) == Decimal("0.48")
    assert at(Metric.THERMAL_PRODUCE) == Decimal("0.32")
    assert at(Metric.THERMAL_REPRODUCE) == Decimal("0.16")


def test_full_day_issues_only_report_the_unknown_extra_key() -> None:
    result = parse_hourly(_load("hourly_full_day.json"), DAY, UTC_START)
    assert _kinds(result) == [IssueKind.UNKNOWN_KEY]
    assert result.issues[0].key == "outdoorTemperatureDTOS"


def test_utc_start_rule() -> None:
    result = parse_hourly(_load("hourly_full_day.json"), DAY, UTC_START)
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert [p.start_utc.hour for p in points] == list(range(24))
    assert all(p.start_utc.date() == DAY for p in points)


def test_utc_end_rule_keeps_the_label_at_the_start_of_the_day() -> None:
    result = parse_hourly(_load("hourly_full_day.json"), DAY, UTC_END)
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    # Label 00:00 is the end of the hour 23:00 on the day before. The response
    # for the day before does not have it, so it is kept.
    assert len(points) == 24
    assert points[0].start_utc == datetime(2026, 6, 14, 23, tzinfo=UTC)
    assert points[0].kwh == Decimal("0.01")
    assert points[-1].start_utc == datetime(2026, 6, 15, 22, tzinfo=UTC)
    assert IssueKind.WRONG_DAY not in _kinds(result)


def test_end_rule_accepts_midnight_of_the_next_day_as_the_last_hour() -> None:
    result = parse_hourly(_one_point("2026-06-16 00:00:00"), DAY, TimeRule.local_end(WARSAW))
    (point,) = result.points
    # Local 23:00-24:00 on 15 June (UTC+2) starts at 21:00 UTC.
    assert point.start_utc == datetime(2026, 6, 15, 21, tzinfo=UTC)
    assert result.issues == ()


def test_local_end_rule_shifts_one_hour_back() -> None:
    result = parse_hourly(_one_point("2026-06-15 05:00:00"), DAY, TimeRule.local_end(WARSAW))
    (point,) = result.points
    assert point.start_utc == datetime(2026, 6, 15, 2, tzinfo=UTC)


# --- DST in Europe/Warsaw -----------------------------------------------------


SPRING = date(2026, 3, 29)
AUTUMN = date(2026, 10, 25)


def test_spring_local_start_skips_the_nonexistent_hour() -> None:
    result = parse_hourly(_load("hourly_dst_spring_warsaw.json"), SPRING, TimeRule.local_start(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert len(points) == 23
    starts = [p.start_utc for p in points]
    assert starts == sorted(set(starts))
    # Local 01:00 CET = 00:00 UTC, local 03:00 CEST = 01:00 UTC: consecutive hours.
    assert starts[1] == datetime(2026, 3, 29, 0, tzinfo=UTC)
    assert starts[2] == datetime(2026, 3, 29, 1, tzinfo=UTC)
    assert points[2].kwh == Decimal("0.04")  # the value of the label 03:00
    nonexistent = [i for i in result.issues if i.kind is IssueKind.NONEXISTENT_LOCAL_TIME]
    # One per series: 7 electricity + 4 thermal points (the three fields share a label).
    assert len(nonexistent) == 7 + 4
    assert all(i.index == 2 for i in nonexistent)


def test_spring_local_end_rule() -> None:
    result = parse_hourly(_load("hourly_dst_spring_warsaw.json"), SPRING, TimeRule.local_end(WARSAW))
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    # Label 02:00 does not exist; the other 23 labels give consecutive hours.
    assert len(points) == 23
    starts = [p.start_utc for p in points]
    assert starts == [datetime(2026, 3, 28, 22, tzinfo=UTC) + timedelta(hours=n) for n in range(23)]
    # Label 03:00 CEST (01:00 UTC) ends the hour that starts at 00:00 UTC.
    by_start = {p.start_utc: p.kwh for p in points}
    assert by_start[datetime(2026, 3, 29, 0, tzinfo=UTC)] == Decimal("0.04")


def test_autumn_repeated_label_maps_to_two_distinct_utc_hours() -> None:
    result = parse_hourly(_load("hourly_dst_autumn_warsaw.json"), AUTUMN, TimeRule.local_start(WARSAW))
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
    result = parse_hourly(_one_point("2026-10-25 02:00:00"), AUTUMN, TimeRule.local_start(WARSAW))
    (point,) = result.points
    assert point.start_utc == datetime(2026, 10, 25, 0, tzinfo=UTC)


def test_third_occurrence_of_an_ambiguous_label_is_a_duplicate() -> None:
    data = _one_point("2026-10-25 02:00:00", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    series.append({**series[0], "value": "3"})
    result = parse_hourly(data, AUTUMN, TimeRule.local_start(WARSAW))
    assert [(p.start_utc.hour, p.kwh) for p in result.points] == [(0, Decimal(1)), (1, Decimal(3))]
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_repeated_label_under_a_utc_rule_is_a_duplicate_and_last_wins() -> None:
    data = _one_point("2026-06-15 04:00:00", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    result = parse_hourly(data, DAY, UTC_START)
    (point,) = result.points
    assert point.kwh == Decimal(2)
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_repeated_unambiguous_local_label_is_a_duplicate() -> None:
    data = _one_point("2026-06-15 04:00:00", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    result = parse_hourly(data, DAY, TimeRule.local_start(WARSAW))
    (point,) = result.points
    assert point.kwh == Decimal(2)
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_half_hour_offset_zone_drops_points_not_on_the_utc_hour() -> None:
    result = parse_hourly(_one_point("2026-06-15 04:00:00"), DAY, TimeRule.local_start(KOLKATA))
    assert result.points == ()
    assert _kinds(result) == [IssueKind.NOT_ON_UTC_HOUR]


# --- Values -------------------------------------------------------------------


def test_null_and_empty_values_give_no_point() -> None:
    result = parse_hourly(_load("hourly_null_values.json"), DAY, UTC_START)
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
    result = parse_hourly(_one_point("2026-06-15 04:00:00", raw), DAY, UTC_START)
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
    result = parse_hourly(_one_point("2026-06-15 04:00:00", raw), DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [kind]


def test_issue_text_never_contains_the_value_or_the_label() -> None:
    result = parse_hourly(_one_point("2026-06-15 04:00:00", "-987.654"), DAY, UTC_START)
    (issue,) = result.issues
    assert "987" not in str(issue)
    assert "2026" not in str(issue)
    bad_label = parse_hourly(_one_point("SECRET 04:00"), DAY, UTC_START)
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
    result = parse_hourly(_one_point(label), DAY, UTC_START)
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
    result = parse_hourly(_one_point(label), DAY, rule)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.WRONG_DAY]


# --- Shape --------------------------------------------------------------------


@pytest.mark.parametrize("data", [None, {}])
def test_no_data(data: Any) -> None:
    result = parse_hourly(data, DAY, UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.NO_DATA]


@pytest.mark.parametrize("data", [[], "x", 3])
def test_malformed_data(data: Any) -> None:
    result = parse_hourly(data, DAY, UTC_START)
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
    result = parse_hourly(data, DAY, UTC_START)
    assert result.points == ()
    assert IssueKind.UNKNOWN_CATEGORY in _kinds(result)
    assert _kinds(result).count(IssueKind.MALFORMED) == 6


def test_unknown_type_and_extra_key() -> None:
    result = parse_hourly(_load("hourly_unknown_type_extra_key.json"), DAY, UTC_START)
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
    (point,) = parse_hourly(data, DAY, UTC_START).points
    assert point.category is Category.HEAT


def test_unsafe_unknown_key_is_not_echoed() -> None:
    data: dict[str, Any] = {"electricityInfoDTOS": [], "bad key<script>": [], "k" * 200: []}
    result = parse_hourly(data, DAY, UTC_START)
    keys = {i.key for i in result.issues if i.kind is IssueKind.UNKNOWN_KEY}
    assert keys == {None}


def test_points_are_sorted() -> None:
    result = parse_hourly(_load("hourly_full_day.json"), DAY, TimeRule.local_start(WARSAW))
    keys = [(p.metric.value, p.category.value, p.start_utc) for p in result.points]
    assert keys == sorted(keys)


# --- Daily --------------------------------------------------------------------


def test_daily_range_with_a_missing_day() -> None:
    result = parse_daily(_load("daily_range_missing_day.json"), TimeRule.local_start(WARSAW))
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
    result = parse_daily(_load("daily_range_missing_day.json"), rule)
    points = _series(result, Metric.ELECTRICITY, Category.ALL)
    assert points[0].start_utc == datetime(2026, 6, 1, tzinfo=UTC)


def test_daily_local_end_rule_is_the_same_as_local_start() -> None:
    data = _load("daily_range_missing_day.json")
    assert parse_daily(data, TimeRule.local_end(WARSAW)) == parse_daily(
        data, TimeRule.local_start(WARSAW)
    )


@pytest.mark.parametrize("label", ["2026-06-15 00:00:00", "2026-6-15", "x", None])
def test_bad_daily_labels(label: Any) -> None:
    result = parse_daily(_one_point(label), UTC_START)
    assert result.points == ()
    assert _kinds(result) == [IssueKind.BAD_LABEL]


def test_daily_duplicate_last_wins() -> None:
    data = _one_point("2026-06-15", "1")
    series = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    series.append({**series[0], "value": "2"})
    result = parse_daily(data, UTC_START)
    (point,) = result.points
    assert point.kwh == Decimal(2)
    assert _kinds(result) == [IssueKind.DUPLICATE]


def test_daily_half_hour_zone_is_dropped() -> None:
    result = parse_daily(_one_point("2026-06-15"), TimeRule.local_start(KOLKATA))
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

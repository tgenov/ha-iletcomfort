"""Tests for the pure energy-statistics planner and the metadata builder (#276)."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from homeassistant.components.recorder.db_schema import StatisticsMeta
from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import VALID_STATISTIC_ID, valid_statistic_id
from homeassistant.util.unit_conversion import EnergyConverter

from custom_components.iletcomfort.const import DOMAIN
from custom_components.iletcomfort.energy_history import Category, EnergyPoint, Metric
from custom_components.iletcomfort.energy_statistics import (
    STATISTIC_ID_PATTERN,
    Baseline,
    MetadataForm,
    RowPlan,
    build_metadata,
    detect_metadata_form,
    plan_rows,
    rebase_following,
    reimport_delta,
    statistic_id,
)

T0 = datetime(2026, 6, 15, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _points(hours_and_kwh: list[tuple[int, str]], metric: Metric = Metric.ELECTRICITY) -> list[EnergyPoint]:
    return [EnergyPoint(T0 + h * HOUR, metric, Category.ALL, Decimal(v)) for h, v in hours_and_kwh]


def _table(rows: list[RowPlan]) -> list[tuple[int, Decimal, Decimal]]:
    return [(int((r.start - T0) / HOUR), r.state, r.sum) for r in rows]


# --- statistic_id -------------------------------------------------------------


def test_local_pattern_matches_home_assistant() -> None:
    assert STATISTIC_ID_PATTERN.pattern == VALID_STATISTIC_ID.pattern


@pytest.mark.parametrize("metric", list(Metric))
@pytest.mark.parametrize("category", list(Category))
def test_every_statistic_id_is_valid_for_home_assistant(metric: Metric, category: Category) -> None:
    sid = statistic_id("1990123456789", metric, category)
    assert sid == f"iletcomfort:1990123456789_{metric.value}_{category.value}"
    assert valid_statistic_id(sid)
    assert sid.split(":", 1)[0] == DOMAIN


@pytest.mark.parametrize(
    ("code", "object_prefix"),
    [
        ("ABC123", "abc123"),
        ("a-b.c", "a_b_c"),
        ("__a__b__", "a_b"),
        (" 42 ", "42"),
    ],
)
def test_appliance_code_is_sanitised(code: str, object_prefix: str) -> None:
    sid = statistic_id(code, Metric.ELECTRICITY, Category.HEAT)
    assert sid == f"iletcomfort:{object_prefix}_electricity_heat"
    assert valid_statistic_id(sid)


@pytest.mark.parametrize("code", ["", "___", "-", "ü"])
def test_appliance_code_without_safe_characters_is_refused(code: str) -> None:
    with pytest.raises(ValueError):
        statistic_id(code, Metric.ELECTRICITY, Category.HEAT)


# --- plan_rows ----------------------------------------------------------------


def test_first_import_starts_the_sum_at_zero() -> None:
    rows = plan_rows(_points([(2, "1.5"), (0, "0.25"), (1, "0.25")]), None)
    assert _table(rows) == [
        (0, Decimal("0.25"), Decimal("0.25")),
        (1, Decimal("0.25"), Decimal("0.50")),
        (2, Decimal("1.5"), Decimal("2.00")),
    ]


def test_sum_continues_from_the_last_row_before() -> None:
    rows = plan_rows(_points([(5, "1"), (6, "2")]), Baseline(T0 + 4 * HOUR, Decimal("10.5")))
    assert _table(rows) == [(5, Decimal(1), Decimal("11.5")), (6, Decimal(2), Decimal("13.5"))]


def test_gaps_produce_no_rows_and_the_sum_continues() -> None:
    rows = plan_rows(_points([(0, "1"), (3, "2"), (7, "4")]), None)
    assert _table(rows) == [
        (0, Decimal(1), Decimal(1)),
        (3, Decimal(2), Decimal(3)),
        (7, Decimal(4), Decimal(7)),
    ]


def test_no_points_gives_no_rows() -> None:
    assert plan_rows([], Baseline(T0, Decimal(3))) == []


def test_baseline_accepts_a_recorder_float_sum_exactly() -> None:
    base = Baseline.from_recorder(T0, 0.1)
    assert base.sum == Decimal("0.1")
    rows = plan_rows(_points([(1, "0.2")]), base)
    assert rows[0].sum == Decimal("0.3")
    assert plan_rows(_points([(1, "0.2")]), (T0, 0.1))[0].sum == Decimal("0.3")


def test_decimal_internally_float_at_the_boundary() -> None:
    rows = plan_rows(_points([(h, "0.1") for h in range(10)]), None)
    assert rows[-1].sum == Decimal("1.0")
    data = dict(rows[-1].as_statistic_data())
    assert data == {"start": T0 + 9 * HOUR, "state": 0.1, "sum": 1.0}
    assert type(data["state"]) is float
    assert type(data["sum"]) is float


@pytest.mark.parametrize("offset_hours", [0, 1])
def test_baseline_at_or_after_the_first_point_is_a_caller_error(offset_hours: int) -> None:
    with pytest.raises(ValueError):
        plan_rows(_points([(3, "1")]), Baseline(T0 + (3 + offset_hours) * HOUR, Decimal(0)))


def test_mixed_statistics_are_a_caller_error() -> None:
    points = _points([(0, "1")]) + _points([(1, "1")], Metric.THERMAL_PRODUCE)
    with pytest.raises(ValueError):
        plan_rows(points, None)


def test_duplicate_hours_are_a_caller_error() -> None:
    with pytest.raises(ValueError):
        plan_rows(_points([(0, "1"), (0, "2")]), None)


@pytest.mark.parametrize(
    "start",
    [datetime(2026, 6, 15, 1), datetime(2026, 6, 15, 1, 30, tzinfo=UTC)],
)
def test_baseline_must_be_aware_and_on_the_hour(start: datetime) -> None:
    with pytest.raises(ValueError):
        Baseline(start, Decimal(0))


# --- Re-import in the middle of the history -----------------------------------


def test_mid_history_reimport_continues_and_rebases_the_rows_after() -> None:
    # Stored history: hours 0..9, 1 kWh each, sums 1..10.
    stored = plan_rows(_points([(h, "1") for h in range(10)]), None)
    assert stored[-1].sum == Decimal(10)

    # The cloud corrects hours 3..5: hour 4 is now 3 kWh, hour 5 is now unknown.
    before = stored[2]
    old_in_range = [r for r in stored if 3 <= (r.start - T0) / HOUR <= 5]
    after = [r for r in stored if (r.start - T0) / HOUR > 5]

    new_rows = plan_rows(
        _points([(3, "1"), (4, "3")]), Baseline(before.start, before.sum)
    )
    assert _table(new_rows) == [(3, Decimal(1), Decimal(4)), (4, Decimal(3), Decimal(7))]

    delta = reimport_delta(new_rows, Baseline(before.start, before.sum), old_in_range[-1].sum)
    assert delta == Decimal(1)  # new end 7 - old end 6

    rebased = rebase_following(after, delta)
    assert _table(rebased) == [(h, Decimal(1), Decimal(h + 2)) for h in range(6, 10)]

    # The full rewritten history is the same as a fresh import of the corrected data.
    fresh = plan_rows(
        _points([(0, "1"), (1, "1"), (2, "1"), (3, "1"), (4, "3"), *[(h, "1") for h in range(6, 10)]]),
        None,
    )
    kept = [r for r in stored if (r.start - T0) / HOUR < 3]
    assert _table(kept + new_rows + rebased) == _table(fresh)


def test_reimport_delta_with_no_new_rows_uses_the_baseline() -> None:
    assert reimport_delta([], Baseline(T0, Decimal(5)), Decimal(8)) == Decimal(-3)
    assert reimport_delta([], None, Decimal(8)) == Decimal(-8)


def test_rebase_with_zero_delta_keeps_the_rows() -> None:
    rows = plan_rows(_points([(0, "1"), (1, "2")]), None)
    assert rebase_following(rows, Decimal(0)) == rows


def test_rebase_keeps_order_and_states() -> None:
    rows = plan_rows(_points([(0, "1"), (1, "2")]), None)
    rebased = rebase_following(reversed(rows), Decimal("-0.5"))
    assert _table(rebased) == [(0, Decimal(1), Decimal("0.5")), (1, Decimal(2), Decimal("2.5"))]


# --- Metadata -----------------------------------------------------------------

SID = "iletcomfort:1990123456789_electricity_all"


def test_detect_metadata_form_on_the_installed_version() -> None:
    assert detect_metadata_form() is MetadataForm.MEAN_TYPE_UNIT_CLASS


def test_metadata_for_the_installed_version_matches_its_typed_dict() -> None:
    meta = build_metadata(SID, "Heat pump electricity")
    assert meta == {
        "statistic_id": SID,
        "source": DOMAIN,
        "name": "Heat pump electricity",
        "unit_of_measurement": "kWh",
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "unit_class": EnergyConverter.UNIT_CLASS,
    }
    keys = set(meta)
    assert StatisticMetaData.__required_keys__ <= keys
    assert keys <= StatisticMetaData.__required_keys__ | StatisticMetaData.__optional_keys__
    assert "has_mean" not in meta
    assert meta["unit_of_measurement"] in EnergyConverter.VALID_UNITS
    # The recorder builds the database row with StatisticsMeta(**meta); unknown keys raise.
    row = StatisticsMeta.from_meta(meta)
    assert row.statistic_id == SID


def test_metadata_mean_type_form_has_no_unit_class() -> None:
    meta = build_metadata(SID, None, form=MetadataForm.MEAN_TYPE)
    assert meta["mean_type"] == StatisticMeanType.NONE
    assert "unit_class" not in meta
    assert "has_mean" not in meta


def test_metadata_has_mean_form_for_old_versions() -> None:
    meta = build_metadata(SID, None, form=MetadataForm.HAS_MEAN)
    assert meta["has_mean"] is False
    assert "mean_type" not in meta
    assert "unit_class" not in meta
    assert meta["has_sum"] is True


def test_metadata_refuses_an_invalid_statistic_id() -> None:
    with pytest.raises(ValueError):
        build_metadata("sensor.not_external", None)


def test_planner_has_no_module_level_home_assistant_import() -> None:
    path = (
        Path(__file__).parent.parent / "custom_components" / "iletcomfort" / "energy_statistics.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("homeassistant")
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("homeassistant") for a in node.names)


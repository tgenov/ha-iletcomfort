"""Tests for the pure energy-statistics planner and the metadata builder (#276)."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.db_schema import StatisticsMeta
from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import VALID_STATISTIC_ID, valid_statistic_id
from homeassistant.util.unit_conversion import EnergyConverter

from custom_components.iletcomfort.const import DOMAIN
from custom_components.iletcomfort.energy_history import Category, EnergyPoint, Metric
from custom_components.iletcomfort.energy_statistics import (
    CATEGORY_ID_TOKENS,
    MEAN_METRICS,
    METRIC_ID_TOKENS,
    PROVISIONAL_METRICS,
    STATISTIC_ID_PATTERN,
    Baseline,
    MeanRowPlan,
    MetadataForm,
    ReimportPlan,
    RowPlan,
    build_mean_metadata,
    build_metadata,
    detect_metadata_form,
    is_mean_metric,
    plan_mean_rows,
    plan_reimport,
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


GOLDEN_IDS = [
    "iletcomfort:1990123456789_electricity_all",
    "iletcomfort:1990123456789_electricity_heat",
    "iletcomfort:1990123456789_electricity_dhw",
    "iletcomfort:1990123456789_electricity_cool",
    "iletcomfort:1990123456789_electricity_ibh",
    "iletcomfort:1990123456789_electricity_tbh",
    "iletcomfort:1990123456789_electricity_others",
]

# Thermal energy is allEnergyProduce (#281: it always equals energyProduce + energyReProduce).
THERMAL_GOLDEN_IDS = [
    "iletcomfort:1990123456789_thermal_all",
    "iletcomfort:1990123456789_thermal_heat",
    "iletcomfort:1990123456789_thermal_dhw",
    "iletcomfort:1990123456789_thermal_cool",
]

# COP statistics (#563): dimensionless ARITHMETIC mean, permanent IDs.
COP_GOLDEN_IDS = [
    "iletcomfort:1990123456789_cop_all",
    "iletcomfort:1990123456789_cop_heat",
    "iletcomfort:1990123456789_cop_dhw",
    "iletcomfort:1990123456789_cop_cool",
]

# PROVISIONAL: the two parts of the thermal total are not imported. Never write them.
PROVISIONAL_GOLDEN_IDS = [
    f"iletcomfort:1990123456789_{token}_{category}"
    for token in ("thermal_produce", "thermal_reproduce")
    for category in ("all", "heat", "dhw", "cool")
]


def test_golden_statistic_ids() -> None:
    """Statistic IDs are permanent. A change here breaks the users' history."""
    got = [statistic_id("1990123456789", Metric.ELECTRICITY, c) for c in Category]
    assert got == GOLDEN_IDS
    thermal = [
        statistic_id("1990123456789", Metric.THERMAL_ALL_PRODUCE, c)
        for c in (Category.ALL, Category.HEAT, Category.DHW, Category.COOL)
    ]
    assert thermal == THERMAL_GOLDEN_IDS
    cop = [
        statistic_id("1990123456789", Metric.COP, c)
        for c in (Category.ALL, Category.HEAT, Category.DHW, Category.COOL)
    ]
    assert cop == COP_GOLDEN_IDS
    provisional = [
        statistic_id("1990123456789", m, c, allow_provisional=True)
        for m in (Metric.THERMAL_PRODUCE, Metric.THERMAL_REPRODUCE)
        for c in (Category.ALL, Category.HEAT, Category.DHW, Category.COOL)
    ]
    assert provisional == PROVISIONAL_GOLDEN_IDS
    assert all(
        valid_statistic_id(sid)
        for sid in GOLDEN_IDS + THERMAL_GOLDEN_IDS + COP_GOLDEN_IDS + PROVISIONAL_GOLDEN_IDS
    )


def test_token_tables_cover_every_enum_member() -> None:
    assert set(METRIC_ID_TOKENS) == set(Metric)
    assert set(CATEGORY_ID_TOKENS) == set(Category)
    assert PROVISIONAL_METRICS == {Metric.THERMAL_PRODUCE, Metric.THERMAL_REPRODUCE}


@pytest.mark.parametrize("metric", [Metric.THERMAL_PRODUCE, Metric.THERMAL_REPRODUCE])
def test_provisional_metric_ids_are_refused_by_default(metric: Metric) -> None:
    with pytest.raises(ValueError):
        statistic_id("1990123456789", metric, Category.HEAT)


@pytest.mark.parametrize("metric", list(Metric))
@pytest.mark.parametrize("category", list(Category))
def test_every_statistic_id_is_valid_for_home_assistant(metric: Metric, category: Category) -> None:
    sid = statistic_id("1990123456789", metric, category, allow_provisional=True)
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
    [
        datetime(2026, 6, 15, 1),
        datetime(2026, 6, 15, 1, 30, tzinfo=UTC),
        datetime(2026, 6, 15, 1, tzinfo=ZoneInfo("Asia/Kolkata")),  # 19:30 UTC
    ],
)
def test_baseline_must_be_aware_and_on_the_hour(start: datetime) -> None:
    with pytest.raises(ValueError):
        Baseline(start, Decimal(0))


# --- Re-import in the middle of the history -----------------------------------


def _stored(hours_and_kwh: list[tuple[int, str]]) -> list[RowPlan]:
    return plan_rows(_points(hours_and_kwh), None)


def _overlay(db: list[RowPlan], rows: list[RowPlan]) -> list[RowPlan]:
    """Simulate the recorder: a row with the same start replaces the stored row."""
    by_start = {r.start: r for r in db}
    by_start.update({r.start: r for r in rows})
    return [by_start[k] for k in sorted(by_start)]


def _split(db: list[RowPlan], start: int, end: int) -> tuple[Baseline | None, list[RowPlan], list[RowPlan]]:
    before = [r for r in db if r.start < T0 + start * HOUR]
    inside = [r for r in db if T0 + start * HOUR <= r.start < T0 + end * HOUR]
    after = [r for r in db if r.start >= T0 + end * HOUR]
    base = Baseline(before[-1].start, before[-1].sum) if before else None
    return base, inside, after


def _reimport(db: list[RowPlan], start: int, end: int, new: list[tuple[int, str]]) -> ReimportPlan:
    base, inside, after = _split(db, start, end)
    return plan_reimport(
        _points(new),
        base,
        inside,
        after,
        range_start=T0 + start * HOUR,
        range_end=T0 + end * HOUR,
    )


def _assert_consistent(db: list[RowPlan]) -> None:
    sums = [r.sum for r in db]
    assert sums == sorted(sums), "sums must not go down"
    fresh = plan_rows(
        [EnergyPoint(r.start, Metric.ELECTRICITY, Category.ALL, r.state) for r in db], None
    )
    assert _table(db) == _table(fresh)


def test_mid_history_reimport_with_a_dropped_hour_keeps_its_old_state() -> None:
    db = _stored([(h, "1") for h in range(10)])
    # The cloud corrects hours 3..5: hour 4 is now 3 kWh, hour 5 is now null (no point).
    plan = _reimport(db, 3, 6, [(3, "1"), (4, "3")])
    db = _overlay(db, list(plan.rows))
    _assert_consistent(db)
    # Hour 5 keeps its old state (1 kWh, never 0) and gets a new sum.
    assert _table(db)[5] == (5, Decimal(1), Decimal(8))
    assert db[-1].sum == Decimal(12)
    assert plan.delta == Decimal(2)
    assert plan.adjust_from == T0 + 6 * HOUR


def test_reimport_fills_a_gap_and_rebases_the_rows_after() -> None:
    db = _stored([(0, "1"), (1, "1"), (4, "1"), (5, "1")])
    plan = _reimport(db, 2, 4, [(2, "2"), (3, "0.5")])
    db = _overlay(db, list(plan.rows))
    _assert_consistent(db)
    assert [r.sum for r in db] == [Decimal(1), Decimal(2), Decimal(4), Decimal("4.5"), Decimal("5.5"), Decimal("6.5")]


def test_reimport_at_the_start_of_the_history() -> None:
    db = _stored([(h, "1") for h in range(4)])
    plan = _reimport(db, 0, 2, [(0, "2")])
    db = _overlay(db, list(plan.rows))
    _assert_consistent(db)
    assert db[-1].sum == Decimal(5)


def test_reimport_with_no_change_writes_only_the_range() -> None:
    db = _stored([(h, "1") for h in range(6)])
    plan = _reimport(db, 2, 4, [(2, "1"), (3, "1")])
    assert plan.delta == Decimal(0)
    assert plan.rows_after == ()
    assert plan.adjust_from is None
    assert len(plan.rows) == 2


def test_reimport_repairs_a_lost_adjust_of_the_rows_after() -> None:
    """The delta is measured against the first row after the range (#278 review).

    A re-import wrote hours 2..3 but its adjust of the later rows was lost, so
    the rows after the range still continue from the old sum. The next
    re-import of the same range must move them to the new sum.
    """
    db = _stored([(h, "1") for h in range(6)])
    plan = _reimport(db, 2, 4, [(2, "2"), (3, "2")])
    db = _overlay(db, list(plan.rows_in_range))  # the adjust is lost
    assert db[4].sum == Decimal(5)  # still the old sum: inconsistent

    again = _reimport(db, 2, 4, [(2, "2"), (3, "2")])
    assert again.delta == Decimal(2)
    assert again.adjust_from == T0 + 4 * HOUR
    db = _overlay(db, list(again.rows))
    _assert_consistent(db)
    assert db[-1].sum == Decimal(8)


def test_reimport_delta_without_rows_after_is_not_used() -> None:
    db = _stored([(h, "1") for h in range(4)])
    plan = _reimport(db, 2, 4, [(2, "3")])
    assert plan.adjust_from is None
    assert plan.rows_after == ()


def test_reimport_with_no_stored_rows_in_the_range() -> None:
    db = _stored([(0, "1"), (5, "1")])
    plan = _reimport(db, 2, 4, [(3, "2")])
    db = _overlay(db, list(plan.rows))
    _assert_consistent(db)
    assert db[-1].sum == Decimal(4)


@pytest.mark.parametrize(
    ("base_hour", "new", "inside", "after"),
    [
        (3, [(3, "1")], [], []),  # baseline at the range start
        (1, [(5, "1")], [], []),  # point after the range
        (1, [(2, "1")], [(4, "1")], []),  # stored row after the range passed as inside
        (1, [(2, "1")], [], [(3, "1")]),  # stored row inside the range passed as after
        (1, [(2, "1")], [(2, "1"), (2, "1")], []),  # duplicate stored rows
    ],
)
def test_reimport_caller_errors(
    base_hour: int,
    new: list[tuple[int, str]],
    inside: list[tuple[int, str]],
    after: list[tuple[int, str]],
) -> None:
    def rows(spec: list[tuple[int, str]]) -> list[RowPlan]:
        return [RowPlan(T0 + h * HOUR, Decimal(v), Decimal(v)) for h, v in spec]

    with pytest.raises(ValueError):
        plan_reimport(
            _points(new),
            Baseline(T0 + base_hour * HOUR, Decimal(0)),
            rows(inside),
            rows(after),
            range_start=T0 + 2 * HOUR,
            range_end=T0 + 4 * HOUR,
        )


def test_reimport_refuses_points_of_two_statistics() -> None:
    with pytest.raises(ValueError):
        plan_reimport(
            _points([(2, "1")]) + _points([(3, "1")], Metric.THERMAL_PRODUCE),
            None,
            [],
            [],
            range_start=T0 + 2 * HOUR,
            range_end=T0 + 4 * HOUR,
        )


def test_plan_rows_checks_the_baseline_against_the_range_start() -> None:
    with pytest.raises(ValueError):
        plan_rows(_points([(5, "1")]), Baseline(T0 + 3 * HOUR, Decimal(0)), range_start=T0 + 2 * HOUR)
    with pytest.raises(ValueError):
        plan_rows(_points([(1, "1")]), None, range_start=T0 + 2 * HOUR)
    rows = plan_rows(_points([(5, "1")]), Baseline(T0 + HOUR, Decimal(0)), range_start=T0 + 2 * HOUR)
    assert rows[0].sum == Decimal(1)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), Decimal("NaN"), Decimal("-Infinity")])
def test_baseline_sum_must_be_finite(bad: Decimal | float) -> None:
    with pytest.raises(ValueError):
        Baseline.from_recorder(T0, bad)


def test_plan_rows_with_a_huge_baseline_raises_only_value_error_or_works() -> None:
    rows = plan_rows(_points([(1, "1")]), Baseline.from_recorder(T0, 1e308))
    assert rows[0].sum > 0


def test_row_and_baseline_repr_have_no_values() -> None:
    row = RowPlan(T0, Decimal("12.345"), Decimal("67.891"))
    base = Baseline(T0, Decimal("67.891"))
    assert "12.345" not in repr(row) and "67.891" not in repr(row)
    assert "67.891" not in repr(base)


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
    # HA 2025.11 still lists deprecated ``has_mean`` in __required_keys__ even
    # though ``mean_type`` replaced it and StatisticsMeta.from_meta() below
    # accepts omitting ``has_mean``.
    assert StatisticMetaData.__required_keys__ - {"has_mean"} <= keys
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


def test_detect_metadata_form_fails_loudly_without_typed_dict_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from homeassistant.components.recorder import models

    class NotATypedDict:
        pass

    monkeypatch.setattr(models, "StatisticMetaData", NotATypedDict)
    with pytest.raises(RuntimeError):
        detect_metadata_form()


def test_metadata_refuses_an_invalid_statistic_id() -> None:
    with pytest.raises(ValueError):
        build_metadata("sensor.not_external", None)


def test_mean_metric_classification() -> None:
    assert Metric.COP in MEAN_METRICS
    assert is_mean_metric(Metric.COP)
    assert not is_mean_metric(Metric.ELECTRICITY)
    assert not is_mean_metric(Metric.THERMAL_ALL_PRODUCE)


def test_plan_mean_rows_sorts_and_emits_mean_only_statistic_data() -> None:
    pts = [
        EnergyPoint(T0 + 3 * HOUR, Metric.COP, Category.ALL, Decimal("3.80")),
        EnergyPoint(T0 + 1 * HOUR, Metric.COP, Category.ALL, Decimal("3.25")),
    ]
    rows = plan_mean_rows(pts, range_start=T0, range_end=T0 + 4 * HOUR)
    assert rows == [
        MeanRowPlan(T0 + 1 * HOUR, Decimal("3.25")),
        MeanRowPlan(T0 + 3 * HOUR, Decimal("3.80")),
    ]
    assert rows[0].as_statistic_data() == {"start": T0 + 1 * HOUR, "mean": 3.25}
    # Values must never leak into repr.
    assert "3.25" not in repr(rows[0])


def test_plan_mean_rows_rejects_duplicate_hours_and_out_of_range() -> None:
    dup = [
        EnergyPoint(T0 + HOUR, Metric.COP, Category.ALL, Decimal("3.1")),
        EnergyPoint(T0 + HOUR, Metric.COP, Category.ALL, Decimal("3.2")),
    ]
    with pytest.raises(ValueError, match="unique hours"):
        plan_mean_rows(dup)
    with pytest.raises(ValueError, match="outside the range"):
        plan_mean_rows(
            [EnergyPoint(T0 + 5 * HOUR, Metric.COP, Category.ALL, Decimal("3.1"))],
            range_start=T0,
            range_end=T0 + 4 * HOUR,
        )


def test_build_mean_metadata_matches_recorder_schema() -> None:
    cop_sid = "iletcomfort:1990123456789_cop_all"
    meta = build_mean_metadata(cop_sid, "Heat pump COP (total)")
    assert meta == {
        "statistic_id": cop_sid,
        "source": DOMAIN,
        "name": "Heat pump COP (total)",
        "unit_of_measurement": None,
        "has_sum": False,
        "mean_type": StatisticMeanType.ARITHMETIC,
        "unit_class": None,
    }
    row = StatisticsMeta.from_meta(meta)
    assert row.statistic_id == cop_sid

    meta_mean_type = build_mean_metadata(cop_sid, None, form=MetadataForm.MEAN_TYPE)
    assert meta_mean_type["mean_type"] == StatisticMeanType.ARITHMETIC
    assert "unit_class" not in meta_mean_type
    assert meta_mean_type["has_sum"] is False

    meta_has_mean = build_mean_metadata(cop_sid, None, form=MetadataForm.HAS_MEAN)
    assert meta_has_mean["has_mean"] is True
    assert "mean_type" not in meta_has_mean
    assert meta_has_mean["has_sum"] is False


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


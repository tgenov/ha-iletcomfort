"""Pure planner for the energy-history long-term statistics (#276).

This module converts ``EnergyPoint`` objects of one statistic into hourly
rows with a continuous ``sum``, and builds the statistic metadata for
``recorder.statistics.async_add_external_statistics``.

The planner is pure and does not import Home Assistant. Only
``detect_metadata_form`` and ``_version_dependent_fields`` import Home
Assistant, inside the function, because the metadata keys depend on the
installed version (see ``docs/ENERGY_HISTORY_DESIGN.md``).

Arithmetic is ``Decimal``. Values become ``float`` only in
``RowPlan.as_statistic_data``, the boundary to the recorder. Values are not
in any ``repr``.

Re-import of a range ``[range_start, range_end)`` in the middle of the
history: call ``plan_reimport`` with the new points, the last stored row
before the range, the stored rows in the range and the stored rows after it.
It returns every row to write. A stored hour in the range without a new point
keeps its old ``state`` (unknown is not zero) and gets a new ``sum``. The
rows after the range get ``sum + delta``. Instead of rewriting them, the sync
can call ``Recorder.async_adjust_statistics(statistic_id,
plan.adjust_from, float(plan.delta), "kWh")``.

All caller errors raise ``ValueError`` (never another exception type).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

from .const import DOMAIN
from .energy_history import Category, EnergyPoint, Metric

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData

STATISTIC_SOURCE = DOMAIN
UNIT_KWH = "kWh"

# The same pattern as homeassistant.components.recorder.statistics.VALID_STATISTIC_ID
# (Home Assistant 2026.10.4). A test compares the two patterns.
STATISTIC_ID_PATTERN = re.compile(r"^(?!.+__)(?!_)[\da-z_]+(?<!_):(?!_)[\da-z_]+(?<!_)$")

# Statistic IDs are PERMANENT. These tables are separate from the enum values
# so that a rename in code never changes an ID. A golden test lists every ID.
METRIC_ID_TOKENS: Mapping[Metric, str] = {
    Metric.ELECTRICITY: "electricity",
    # Thermal energy is allEnergyProduce. #281 showed that it always equals
    # energyProduce + energyReProduce, so it is the thermal total.
    Metric.THERMAL_ALL_PRODUCE: "thermal",
    # PROVISIONAL: the two parts of the total. energyReProduce is probably the
    # renewable (ambient) heat. They are not imported; do not write these IDs.
    Metric.THERMAL_PRODUCE: "thermal_produce",
    Metric.THERMAL_REPRODUCE: "thermal_reproduce",
    Metric.COP: "cop",
}
CATEGORY_ID_TOKENS: Mapping[Category, str] = {
    Category.ALL: "all",
    Category.HEAT: "heat",
    Category.DHW: "dhw",
    Category.COOL: "cool",
    Category.IBH: "ibh",
    Category.TBH: "tbh",
    Category.OTHERS: "others",
}
PROVISIONAL_METRICS: frozenset[Metric] = frozenset(
    {Metric.THERMAL_PRODUCE, Metric.THERMAL_REPRODUCE}
)
MEAN_METRICS: frozenset[Metric] = frozenset({Metric.COP})


def is_mean_metric(metric: Metric) -> bool:
    """Return True when ``metric`` is stored as an ARITHMETIC mean (not a kWh sum)."""
    return metric in MEAN_METRICS

_UNSAFE = re.compile(r"[^a-z0-9]+")


def statistic_id(
    appliance_code: str,
    metric: Metric,
    category: Category,
    *,
    allow_provisional: bool = False,
) -> str:
    """Return ``iletcomfort:<appliance_code>_<metric token>_<category token>``.

    The appliance code is made lower-case. Each run of characters other than
    ``a-z`` and ``0-9`` becomes one ``_``, and ``_`` at the ends is removed.
    Raises ``ValueError`` if no safe character remains, or for a provisional
    metric unless ``allow_provisional`` is True (the parts of the thermal
    total, which are not imported).
    """
    if metric in PROVISIONAL_METRICS and not allow_provisional:
        raise ValueError("the statistic ID of this metric is provisional")
    code = _UNSAFE.sub("_", appliance_code.strip().lower()).strip("_")
    if not code:
        raise ValueError("appliance code has no characters that a statistic ID can use")
    result = f"{STATISTIC_SOURCE}:{code}_{METRIC_ID_TOKENS[metric]}_{CATEGORY_ID_TOKENS[category]}"
    if STATISTIC_ID_PATTERN.match(result) is None:  # pragma: no cover - defensive
        raise ValueError("statistic ID is not valid")
    return result


def _check_hour(start: datetime) -> None:
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    utc = start.astimezone(UTC)
    if utc.minute or utc.second or utc.microsecond:
        raise ValueError("start must be on a UTC hour")


def _decimal(value: Decimal | float | int) -> Decimal:
    try:
        if isinstance(value, Decimal):
            result = value
        elif isinstance(value, float):
            result = Decimal(repr(value))
        else:
            result = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as err:
        raise ValueError("not a number") from err
    if not result.is_finite():
        raise ValueError("value must be finite")
    return result


@dataclass(frozen=True, slots=True)
class Baseline:
    """The last stored row before the range: its start and its ``sum``."""

    start: datetime
    sum: Decimal = field(repr=False)

    def __post_init__(self) -> None:
        _check_hour(self.start)
        if not self.sum.is_finite():
            raise ValueError("sum must be finite")

    @classmethod
    def from_recorder(cls, start: datetime, sum_: Decimal | float | int) -> Baseline:
        """Make a baseline from a recorder row; a float sum is read from its repr."""
        return cls(start, _decimal(sum_))


@dataclass(frozen=True, slots=True)
class RowPlan:
    """One hourly statistics row: ``state`` is the hour's kWh, ``sum`` the running total."""

    start: datetime
    state: Decimal = field(repr=False)
    sum: Decimal = field(repr=False)

    def as_statistic_data(self) -> StatisticData:
        """Return a ``StatisticData`` dict with float values (the recorder boundary)."""
        return {"start": self.start, "state": float(self.state), "sum": float(self.sum)}


@dataclass(frozen=True, slots=True)
class MeanRowPlan:
    """One hourly mean-statistics row (e.g. COP): ``mean`` only, no ``sum`` (#563)."""

    start: datetime
    mean: Decimal = field(repr=False)

    def as_statistic_data(self) -> StatisticData:
        """Return a ``StatisticData`` dict with float ``mean`` (no ``sum`` or ``state``)."""
        return {"start": self.start, "mean": float(self.mean)}


@dataclass(frozen=True, slots=True)
class ReimportPlan:
    """The result of ``plan_reimport``.

    ``rows`` is every row to write. ``rows_after`` is empty when ``delta`` is
    zero. ``adjust_from`` is the start of the first stored row after the
    range (for ``Recorder.async_adjust_statistics``). It is None when
    ``delta`` is zero or no row follows: call ``async_adjust_statistics``
    only when ``adjust_from`` is not None.
    """

    rows_in_range: tuple[RowPlan, ...]
    rows_after: tuple[RowPlan, ...]
    delta: Decimal = field(repr=False)
    adjust_from: datetime | None

    @property
    def rows(self) -> tuple[RowPlan, ...]:
        """Return the rows in the range and the rebased rows after it."""
        return self.rows_in_range + self.rows_after


BaselineLike = Baseline | tuple[datetime, Decimal | float | int] | None


def _baseline(value: BaselineLike) -> Baseline | None:
    if value is None or isinstance(value, Baseline):
        return value
    start, sum_ = value
    return Baseline.from_recorder(start, sum_)


def _one_statistic(points: Sequence[EnergyPoint]) -> None:
    if len({(p.metric, p.category) for p in points}) > 1:
        raise ValueError("points must belong to one statistic")


def _unique_sorted(starts: Sequence[datetime], what: str) -> None:
    for earlier, later in zip(starts, starts[1:], strict=False):
        if later <= earlier:
            raise ValueError(f"{what} must have unique hours in ascending order")


def plan_rows(
    points: Iterable[EnergyPoint],
    last_row_before: BaselineLike,
    *,
    range_start: datetime | None = None,
) -> list[RowPlan]:
    """Plan the rows for the points of ONE statistic, sorted by start.

    ``sum`` continues from ``last_row_before`` (zero when it is None). A gap
    gives no row; the sum continues from the last real hour.

    Raises ``ValueError`` for caller errors: points of more than one
    statistic, two points for the same hour, a baseline that is not before
    ``range_start`` and the first point, or a point before ``range_start``.
    """
    ordered = sorted(points, key=lambda p: p.start_utc)
    _one_statistic(ordered)
    base = _baseline(last_row_before)
    if range_start is not None:
        _check_hour(range_start)
        if base is not None and base.start >= range_start:
            raise ValueError("last_row_before must be before the range start")
        if ordered and ordered[0].start_utc < range_start:
            raise ValueError("a point is before the range start")
    if not ordered:
        return []
    if base is not None and base.start >= ordered[0].start_utc:
        raise ValueError("last_row_before must be before the first point")
    _unique_sorted([p.start_utc for p in ordered], "points")
    running = base.sum if base is not None else Decimal(0)
    rows: list[RowPlan] = []
    try:
        for point in ordered:
            running += point.kwh
            rows.append(RowPlan(point.start_utc, point.kwh, running))
    except ArithmeticError as err:  # pragma: no cover - inputs are bounded
        raise ValueError("sum cannot be calculated") from err
    return rows


def plan_mean_rows(
    points: Iterable[EnergyPoint],
    *,
    range_start: datetime | None = None,
    range_end: datetime | None = None,
) -> list[MeanRowPlan]:
    """Plan ``MeanRowPlan`` rows for ONE mean statistic, sorted by start (#563).

    Unlike sum statistics, mean rows carry no running total so gaps or
    re-imports never require rebasing later hours.
    """
    ordered = sorted(points, key=lambda p: p.start_utc)
    _one_statistic(ordered)
    if range_start is not None:
        _check_hour(range_start)
    if range_end is not None:
        _check_hour(range_end)
    if range_start is not None and range_end is not None and range_end <= range_start:
        raise ValueError("range_end must be after range_start")
    _unique_sorted([p.start_utc for p in ordered], "points")
    for point in ordered:
        if range_start is not None and point.start_utc < range_start:
            raise ValueError("a point is outside the range")
        if range_end is not None and point.start_utc >= range_end:
            raise ValueError("a point is outside the range")
    return [MeanRowPlan(point.start_utc, point.value) for point in ordered]


def plan_reimport(
    points: Iterable[EnergyPoint],
    last_row_before: BaselineLike,
    stored_in_range: Iterable[RowPlan],
    stored_after: Iterable[RowPlan],
    *,
    range_start: datetime,
    range_end: datetime,
) -> ReimportPlan:
    """Plan every row to write for a re-import of ``[range_start, range_end)``.

    - ``points``: the new points of ONE statistic in the range. For points
      from ``parse_hourly``, use ``RequestWindow.point_range(rule)`` as the
      range (with an end rule it starts one hour before the window).
    - ``last_row_before``: the last stored row before the range, or None.
    - ``stored_in_range`` / ``stored_after``: the stored rows of that
      statistic in the range and after it (``state`` and ``sum`` as stored).

    A stored hour in the range without a new point keeps its old ``state``
    (never 0) and gets a new ``sum``. ``delta`` is the new sum at the range
    end minus the sum that the first row of ``stored_after`` continues from
    (its ``sum - state``), so a re-import also repairs later rows whose
    adjust was lost. Raises ``ValueError`` for caller errors.
    """
    _check_hour(range_start)
    _check_hour(range_end)
    if range_end <= range_start:
        raise ValueError("range_end must be after range_start")
    new = sorted(points, key=lambda p: p.start_utc)
    _one_statistic(new)
    inside = sorted(stored_in_range, key=lambda r: r.start)
    after = sorted(stored_after, key=lambda r: r.start)
    _unique_sorted([p.start_utc for p in new], "points")
    _unique_sorted([r.start for r in inside], "stored_in_range")
    _unique_sorted([r.start for r in after], "stored_after")
    if any(not range_start <= p.start_utc < range_end for p in new):
        raise ValueError("a point is outside the range")
    if any(not range_start <= r.start < range_end for r in inside):
        raise ValueError("a stored_in_range row is outside the range")
    if after and after[0].start < range_end:
        raise ValueError("a stored_after row is before the range end")
    base = _baseline(last_row_before)
    if base is not None and base.start >= range_start:
        raise ValueError("last_row_before must be before the range start")

    states: dict[datetime, Decimal] = {r.start: r.state for r in inside}
    states.update({p.start_utc: p.kwh for p in new})
    running = base.sum if base is not None else Decimal(0)
    rows_in_range: list[RowPlan] = []
    try:
        for start in sorted(states):
            running += states[start]
            rows_in_range.append(RowPlan(start, states[start], running))
        if after:
            # Measure against what the first later row continues from, not the
            # last stored row in the range. In a consistent table they are
            # equal; if an earlier adjust was lost, this repairs the later rows.
            old_end = after[0].sum - after[0].state
        else:
            old_end = inside[-1].sum if inside else (base.sum if base is not None else Decimal(0))
        delta = running - old_end
        rows_after = rebase_following(after, delta) if delta else []
    except ArithmeticError as err:  # pragma: no cover - inputs are bounded
        raise ValueError("sum cannot be calculated") from err
    return ReimportPlan(
        tuple(rows_in_range),
        tuple(rows_after),
        delta,
        after[0].start if after and delta else None,
    )


def reimport_delta(
    new_rows: Sequence[RowPlan],
    last_row_before: BaselineLike,
    old_sum_at_range_end: Decimal | float | int,
) -> Decimal:
    """Return how much the sum of the rows after a re-imported range must change.

    Low-level helper; prefer ``plan_reimport``. ``new_rows`` must include
    every row in the range (also stored hours without a new point).
    """
    base = _baseline(last_row_before)
    if new_rows:
        new_end = new_rows[-1].sum
    else:
        new_end = base.sum if base is not None else Decimal(0)
    return new_end - _decimal(old_sum_at_range_end)


def rebase_following(rows_after: Iterable[RowPlan], delta: Decimal) -> list[RowPlan]:
    """Return the rows after a re-imported range with ``sum + delta``, sorted by start.

    The ``state`` of each row does not change.
    """
    return [replace(row, sum=row.sum + delta) for row in sorted(rows_after, key=lambda r: r.start)]


# --- Metadata ------------------------------------------------------------------


class MetadataForm(Enum):
    """The form of ``StatisticMetaData`` that the installed Home Assistant accepts."""

    HAS_MEAN = "has_mean"  # recorder schema < 49: has_mean, no mean_type, no unit_class
    MEAN_TYPE = "mean_type"  # schema >= 49, before HA 2025.11.0: mean_type, no unit_class
    MEAN_TYPE_UNIT_CLASS = "mean_type_unit_class"  # HA 2025.11.0 and later


def detect_metadata_form() -> MetadataForm:
    """Detect the metadata form from the installed Home Assistant (feature test).

    The recorder creates the database row with ``StatisticsMeta(**metadata)``,
    so a key that the installed version does not know raises an error in the
    recorder thread. The form therefore comes from the keys of the installed
    ``StatisticMetaData`` TypedDict, not from a version number. Raises
    ``RuntimeError`` if the type has no TypedDict key sets.
    """
    from homeassistant.components.recorder import models

    meta_type = models.StatisticMetaData
    required = getattr(meta_type, "__required_keys__", None)
    optional = getattr(meta_type, "__optional_keys__", None)
    if required is None or optional is None:
        raise RuntimeError("StatisticMetaData has no TypedDict keys; the form is unknown")
    keys = set(required) | set(optional)
    if "mean_type" not in keys:
        return MetadataForm.HAS_MEAN
    if "unit_class" not in keys:
        return MetadataForm.MEAN_TYPE
    return MetadataForm.MEAN_TYPE_UNIT_CLASS


def _version_dependent_fields(form: MetadataForm) -> dict[str, Any]:
    """Return the metadata keys that depend on the Home Assistant version.

    This is the ONE place for version-dependent keys. Boundaries (from the
    Home Assistant 2026.10.4 source and the release tags checked in #278):

    - Recorder schema 49 (``CIRCULAR_MEAN_SCHEMA_VERSION``) added
      ``mean_type`` (``StatisticMeanType``). Earlier versions only know
      ``has_mean``; we expect them to raise on ``mean_type``.
    - Home Assistant 2025.11.0 added ``unit_class``; 2025.10.0 does not have
      it. The schema number changed between releases
      (``UNIT_CLASS_SCHEMA_VERSION`` is 51 in 2025.11.0 and 52 in 2026.10.4),
      so the release is the boundary. We expect earlier versions to raise on
      ``unit_class``. 2025.11.0 is the ``hacs.json`` minimum.
    - In 2026.10.4, ``has_mean`` is still an optional, deprecated key (a code
      comment says "will be removed in 2026.4"). A call without ``mean_type``
      or ``unit_class`` causes a ``report_usage`` with
      ``breaks_in_ha_version="2026.11"``. So the new forms never send
      ``has_mean``.
    """
    if form is MetadataForm.HAS_MEAN:
        return {"has_mean": False}
    from homeassistant.components.recorder.models import StatisticMeanType

    fields: dict[str, Any] = {"mean_type": StatisticMeanType.NONE}
    if form is MetadataForm.MEAN_TYPE_UNIT_CLASS:
        from homeassistant.util.unit_conversion import EnergyConverter

        fields["unit_class"] = EnergyConverter.UNIT_CLASS
    return fields


def _version_dependent_mean_fields(form: MetadataForm) -> dict[str, Any]:
    """Version-dependent metadata keys for dimensionless ARITHMETIC mean statistics (#563)."""
    if form is MetadataForm.HAS_MEAN:
        return {"has_mean": True}
    from homeassistant.components.recorder.models import StatisticMeanType

    fields: dict[str, Any] = {"mean_type": StatisticMeanType.ARITHMETIC}
    if form is MetadataForm.MEAN_TYPE_UNIT_CLASS:
        fields["unit_class"] = None
    return fields


def build_metadata(
    statistic_id_: str,
    name: str | None,
    *,
    form: MetadataForm | None = None,
) -> StatisticMetaData:
    """Build the ``StatisticMetaData`` dict of an external kWh sum statistic.

    ``form`` defaults to ``detect_metadata_form()``. Raises ``ValueError`` if
    the statistic ID is not a valid external statistic ID of this domain.

    The return type is the ``StatisticMetaData`` of the installed (type-check)
    version. With ``MetadataForm.HAS_MEAN`` the dict has the older keys.
    """
    if (
        STATISTIC_ID_PATTERN.match(statistic_id_) is None
        or statistic_id_.split(":", 1)[0] != STATISTIC_SOURCE
    ):
        raise ValueError("not a valid external statistic ID of this integration")
    metadata: dict[str, Any] = {
        "statistic_id": statistic_id_,
        "source": STATISTIC_SOURCE,
        "name": name,
        "unit_of_measurement": UNIT_KWH,
        "has_sum": True,
    }
    metadata.update(_version_dependent_fields(form or detect_metadata_form()))
    return cast("StatisticMetaData", metadata)


def build_mean_metadata(
    statistic_id_: str,
    name: str | None,
    *,
    form: MetadataForm | None = None,
) -> StatisticMetaData:
    """Build the ``StatisticMetaData`` dict of a dimensionless ARITHMETIC mean statistic (#563)."""
    if (
        STATISTIC_ID_PATTERN.match(statistic_id_) is None
        or statistic_id_.split(":", 1)[0] != STATISTIC_SOURCE
    ):
        raise ValueError("not a valid external statistic ID of this integration")
    metadata: dict[str, Any] = {
        "statistic_id": statistic_id_,
        "source": STATISTIC_SOURCE,
        "name": name,
        "unit_of_measurement": None,
        "has_sum": False,
    }
    metadata.update(_version_dependent_mean_fields(form or detect_metadata_form()))
    return cast("StatisticMetaData", metadata)


__all__ = [
    "CATEGORY_ID_TOKENS",
    "MEAN_METRICS",
    "METRIC_ID_TOKENS",
    "PROVISIONAL_METRICS",
    "STATISTIC_ID_PATTERN",
    "STATISTIC_SOURCE",
    "UNIT_KWH",
    "Baseline",
    "MeanRowPlan",
    "MetadataForm",
    "ReimportPlan",
    "RowPlan",
    "build_mean_metadata",
    "build_metadata",
    "detect_metadata_form",
    "is_mean_metric",
    "plan_mean_rows",
    "plan_reimport",
    "plan_rows",
    "rebase_following",
    "reimport_delta",
    "statistic_id",
]

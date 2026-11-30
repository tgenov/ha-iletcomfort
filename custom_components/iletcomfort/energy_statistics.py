"""Pure planner for the energy-history long-term statistics (#276).

This module converts ``EnergyPoint`` objects of one statistic into hourly
rows with a continuous ``sum``, and builds the statistic metadata for
``recorder.statistics.async_add_external_statistics``.

The planner is pure and does not import Home Assistant. Only
``detect_metadata_form`` and ``_version_dependent_fields`` import Home
Assistant, inside the function, because the metadata keys depend on the
installed version (see ``docs/ENERGY_HISTORY_DESIGN.md``).

Arithmetic is ``Decimal``. Values become ``float`` only in
``RowPlan.as_statistic_data``, the boundary to the recorder.

Re-import of a range in the middle of the history:

1. Read the last stored row before the range (``Baseline``).
2. ``plan_rows(points, baseline)`` gives the new rows of the range.
3. ``reimport_delta(new_rows, baseline, old_sum)``, where ``old_sum`` is the
   stored sum of the last old row at or before the range end (or the
   baseline sum if the range had no old rows), gives the change of the sum.
4. ``rebase_following(rows_after, delta)`` gives the corrected later rows.
   Write the new rows and the rebased rows.

Limit: the planner cannot delete rows. If a stored hour in the range has no
point in the re-import, its old row stays with an old ``sum``. The caller
must handle that case.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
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

_UNSAFE = re.compile(r"[^a-z0-9]+")


def statistic_id(appliance_code: str, metric: Metric, category: Category) -> str:
    """Return ``iletcomfort:<appliance_code>_<metric>_<category>``.

    The appliance code is made lower-case. Each run of characters other than
    ``a-z`` and ``0-9`` becomes one ``_``, and ``_`` at the ends is removed.
    Raises ``ValueError`` if no safe character remains.
    """
    code = _UNSAFE.sub("_", appliance_code.strip().lower()).strip("_")
    if not code:
        raise ValueError("appliance code has no characters that a statistic ID can use")
    result = f"{STATISTIC_SOURCE}:{code}_{metric.value}_{category.value}"
    if STATISTIC_ID_PATTERN.match(result) is None:  # pragma: no cover - defensive
        raise ValueError("statistic ID is not valid")
    return result


def _check_hour(start: datetime) -> None:
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    if start.minute or start.second or start.microsecond:
        raise ValueError("start must be on the hour")


def _decimal(value: Decimal | float | int) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(value)


@dataclass(frozen=True, slots=True)
class Baseline:
    """The last stored row before the range: its start and its ``sum``."""

    start: datetime
    sum: Decimal

    def __post_init__(self) -> None:
        _check_hour(self.start)

    @classmethod
    def from_recorder(cls, start: datetime, sum_: Decimal | float | int) -> Baseline:
        """Make a baseline from a recorder row; a float sum is read from its repr."""
        return cls(start, _decimal(sum_))


@dataclass(frozen=True, slots=True)
class RowPlan:
    """One hourly statistics row: ``state`` is the hour's kWh, ``sum`` the running total."""

    start: datetime
    state: Decimal
    sum: Decimal

    def as_statistic_data(self) -> StatisticData:
        """Return a ``StatisticData`` dict with float values (the recorder boundary)."""
        return {"start": self.start, "state": float(self.state), "sum": float(self.sum)}


def _baseline(value: Baseline | tuple[datetime, Decimal | float | int] | None) -> Baseline | None:
    if value is None or isinstance(value, Baseline):
        return value
    start, sum_ = value
    return Baseline.from_recorder(start, sum_)


def plan_rows(
    points: Iterable[EnergyPoint],
    last_row_before: Baseline | tuple[datetime, Decimal | float | int] | None,
) -> list[RowPlan]:
    """Plan the rows for the points of ONE statistic, sorted by start.

    ``sum`` continues from ``last_row_before`` (zero when it is None). A gap
    gives no row; the sum continues from the last real hour.

    Raises ``ValueError`` for caller errors: points of more than one
    statistic, two points for the same hour, or a baseline that is not before
    the first point.
    """
    ordered = sorted(points, key=lambda p: p.start_utc)
    if not ordered:
        return []
    if len({(p.metric, p.category) for p in ordered}) != 1:
        raise ValueError("points must belong to one statistic")
    base = _baseline(last_row_before)
    if base is not None and base.start >= ordered[0].start_utc:
        raise ValueError("last_row_before must be before the first point")
    running = base.sum if base is not None else Decimal(0)
    rows: list[RowPlan] = []
    previous: datetime | None = None
    for point in ordered:
        if point.start_utc == previous:
            raise ValueError("two points for the same hour")
        previous = point.start_utc
        running += point.kwh
        rows.append(RowPlan(point.start_utc, point.kwh, running))
    return rows


def reimport_delta(
    new_rows: Sequence[RowPlan],
    last_row_before: Baseline | tuple[datetime, Decimal | float | int] | None,
    old_sum_at_range_end: Decimal | float | int,
) -> Decimal:
    """Return how much the sum of the rows after a re-imported range must change.

    ``old_sum_at_range_end`` is the stored sum of the last old row at or before
    the range end, before the re-import.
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
    MEAN_TYPE = "mean_type"  # schema 49-51: mean_type, no unit_class
    MEAN_TYPE_UNIT_CLASS = "mean_type_unit_class"  # schema >= 52 (2026.10.4 and later)


def detect_metadata_form() -> MetadataForm:
    """Detect the metadata form from the installed Home Assistant (feature test).

    The recorder creates the database row with ``StatisticsMeta(**metadata)``,
    so a key that the installed version does not know raises an error in the
    recorder thread. The form therefore comes from the keys of the installed
    ``StatisticMetaData``, not from a version number.
    """
    from homeassistant.components.recorder import models

    keys = set(getattr(models.StatisticMetaData, "__annotations__", {}))
    if "mean_type" not in keys:
        return MetadataForm.HAS_MEAN
    if "unit_class" not in keys:
        return MetadataForm.MEAN_TYPE
    return MetadataForm.MEAN_TYPE_UNIT_CLASS


def _version_dependent_fields(form: MetadataForm) -> dict[str, Any]:
    """Return the metadata keys that depend on the Home Assistant version.

    This is the ONE place for version-dependent keys. Boundaries (from the
    Home Assistant 2026.10.4 source; the release of each schema is not
    verified):

    - Recorder schema 49 (``CIRCULAR_MEAN_SCHEMA_VERSION``) added
      ``mean_type`` (``StatisticMeanType``). Earlier versions only know
      ``has_mean`` and raise on ``mean_type``.
    - Recorder schema 52 (``UNIT_CLASS_SCHEMA_VERSION``) added
      ``unit_class``. Earlier versions raise on ``unit_class``.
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


__all__ = [
    "STATISTIC_ID_PATTERN",
    "STATISTIC_SOURCE",
    "UNIT_KWH",
    "Baseline",
    "MetadataForm",
    "RowPlan",
    "build_metadata",
    "detect_metadata_form",
    "plan_rows",
    "rebase_following",
    "reimport_delta",
    "statistic_id",
]

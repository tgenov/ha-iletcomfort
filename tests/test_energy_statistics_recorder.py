"""Round trip of planned energy statistics through the installed recorder (#276)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from custom_components.iletcomfort.energy_history import Category, EnergyPoint, Metric
from custom_components.iletcomfort.energy_statistics import (
    Baseline,
    build_metadata,
    plan_reimport,
    plan_rows,
    statistic_id,
)

T0 = datetime(2026, 6, 15, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> Any:
    """Override the shared autouse fixture: the recorder must start before hass."""
    yield


def _points(hours_and_kwh: list[tuple[int, str]]) -> list[EnergyPoint]:
    return [EnergyPoint(T0 + h * HOUR, Metric.ELECTRICITY, Category.ALL, Decimal(v)) for h, v in hours_and_kwh]


async def test_rows_round_trip_through_the_recorder(recorder_mock: Any, hass: Any) -> None:
    """The installed recorder accepts the metadata and rows without a usage report."""
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
        statistics_during_period,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    sid = statistic_id("1990123456789", Metric.ELECTRICITY, Category.ALL)
    rows = plan_rows(_points([(0, "0.5"), (1, "0.25"), (2, "0.5"), (3, "1")]), None)
    async_add_external_statistics(
        hass, build_metadata(sid, "Electricity"), [r.as_statistic_data() for r in rows]
    )
    await async_wait_recording_done(hass)

    # Re-import [1, 3): hour 1 changes, hour 2 has no new point and keeps its state.
    plan = plan_reimport(
        _points([(1, "0.75")]),
        Baseline(rows[0].start, rows[0].sum),
        rows[1:3],
        rows[3:],
        range_start=T0 + HOUR,
        range_end=T0 + 3 * HOUR,
    )
    async_add_external_statistics(
        hass,
        build_metadata(sid, "Electricity"),
        [r.as_statistic_data() for r in plan.rows],
    )
    await async_wait_recording_done(hass)

    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        T0 - HOUR,
        None,
        {sid},
        "hour",
        None,
        {"state", "sum"},
    )
    got = [(r["start"], r["state"], r["sum"]) for r in stats[sid]]
    assert got == [
        (T0.timestamp(), 0.5, 0.5),
        ((T0 + HOUR).timestamp(), 0.75, 1.25),
        ((T0 + 2 * HOUR).timestamp(), 0.5, 1.75),
        ((T0 + 3 * HOUR).timestamp(), 1.0, 2.75),
    ]

"""Energy-history sync against the installed recorder (#278).

``EnergyHistorySync`` runs with a fake energy client and the real
``RecorderStatisticsStore``. The checks read the rows back from the database.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.iletcomfort import energy_sync
from custom_components.iletcomfort.energy_history import Category, Metric
from custom_components.iletcomfort.energy_statistics import statistic_id
from custom_components.iletcomfort.energy_sync import EnergyHistorySync, RecorderStatisticsStore
from tests.energy_sync_helpers import (
    APPLIANCE_CODE,
    NOW,
    RULE,
    WARSAW,
    FakeEnergyClient,
    RecordingSleep,
    default_value,
    hourly_data,
    make_entry,
    make_host,
)

SID_ALL = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.ALL)
SID_HEAT = statistic_id(APPLIANCE_CODE, Metric.THERMAL_ALL_PRODUCE, Category.HEAT)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> Any:
    """Override the shared autouse fixture: the recorder must start before hass."""
    yield


@pytest.fixture(autouse=True)
def _time_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", RULE)


async def _rows(hass: HomeAssistant, sid: str) -> list[tuple[float, float, float]]:
    from homeassistant.components.recorder.statistics import statistics_during_period

    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 1, 1, tzinfo=WARSAW),
        None,
        {sid},
        "hour",
        None,
        {"state", "sum"},
    )
    return [(r["start"], r["state"], r["sum"]) for r in stats.get(sid, [])]


def _continuous(rows: list[tuple[float, float, float]]) -> bool:
    total = 0.0
    for _, state, row_sum in rows:
        total += state
        if abs(row_sum - total) > 1e-6:
            return False
    return True


async def test_sync_round_trip_through_the_recorder(recorder_mock: Any, hass: HomeAssistant) -> None:
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    entry = make_entry()
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    client = FakeEnergyClient(lambda: host.client.access_token, start_date="2026-06-14")
    # 15 June has no data: the baseline of 16 June must come from 14 June.
    client.days[date(2026, 6, 15)] = None
    sync = EnergyHistorySync(
        hass, entry, host, client=client,  # type: ignore[arg-type]
        store=RecorderStatisticsStore(hass), sleep=RecordingSleep(), now=lambda: NOW,
    )

    await sync.async_run(initial=True)
    await async_wait_recording_done(hass)

    first = await _rows(hass, SID_ALL)
    # 14, 16, 17, 18, 19 June are full days; 20 June has 12 complete hours (now 12:30).
    assert len(first) == 5 * 24 + 12
    assert _continuous(first)
    assert len(await _rows(hass, SID_HEAT)) == len(first)

    # A second run with the same data: no duplicate rows, the same sums.
    await sync.async_run()
    await async_wait_recording_done(hass)
    assert await _rows(hass, SID_ALL) == first

    # The cloud changes one hour and drops another one in the lookback window.
    changed = date(2026, 6, 19)

    def late(day: date, hour: int) -> str | None:
        if hour == 2:
            return "9.75"
        if hour == 6:
            return None
        return default_value(day, hour)

    client.days[changed] = hourly_data(changed, value=late)
    await sync.async_run()
    await async_wait_recording_done(hass)

    after = await _rows(hass, SID_ALL)
    assert len(after) == len(first)
    assert _continuous(after)
    by_start = {start: state for start, state, _ in after}
    old_by_start = {start: state for start, state, _ in first}
    hour2 = datetime(2026, 6, 19, 2, tzinfo=WARSAW).timestamp()
    hour6 = datetime(2026, 6, 19, 6, tzinfo=WARSAW).timestamp()
    assert by_start[hour2] == pytest.approx(9.75)
    assert by_start[hour6] == old_by_start[hour6]  # unknown is not zero: the stored hour stays

    # A service re-import of an old day moves the later sums with one adjust call.
    client.days[date(2026, 6, 14)] = hourly_data(date(2026, 6, 14), value=lambda d, h: "0.25")
    await sync.async_import_range(date(2026, 6, 14), date(2026, 6, 14))
    await async_wait_recording_done(hass)

    final = await _rows(hass, SID_ALL)
    assert len(final) == len(first)
    assert _continuous(final)
    assert final[0][1] == pytest.approx(0.25)
    sums = [row_sum for _, _, row_sum in final]
    assert sums == sorted(sums)


async def test_the_baseline_comes_from_a_stored_row_after_an_empty_day(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """Re-import of a day after a day without rows uses the right baseline."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    entry = make_entry()
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    client = FakeEnergyClient(lambda: host.client.access_token, start_date="2026-06-10")
    client.days[date(2026, 6, 12)] = None
    client.days[date(2026, 6, 13)] = None
    store = RecorderStatisticsStore(hass)
    sync = EnergyHistorySync(
        hass, entry, host, client=client,  # type: ignore[arg-type]
        store=store, sleep=RecordingSleep(), now=lambda: NOW,
    )
    await sync.async_run(initial=True)
    await async_wait_recording_done(hass)
    rows = await _rows(hass, SID_ALL)

    stored = await store.async_read(
        SID_ALL,
        datetime(2026, 6, 14, tzinfo=WARSAW),
        datetime(2026, 6, 15, tzinfo=WARSAW),
    )
    last_before = [r for r in rows if r[0] < datetime(2026, 6, 14, tzinfo=WARSAW).timestamp()][-1]
    assert stored.baseline is not None
    assert float(stored.baseline.sum) == pytest.approx(last_before[2])
    assert len(stored.inside) == 24
    assert stored.first_after is not None
    assert stored.first_after.start == datetime(2026, 6, 15, tzinfo=WARSAW)

    # A range with no stored row at or after it: the baseline is the last row.
    tail = await store.async_read(
        SID_ALL, datetime(2026, 7, 1, tzinfo=WARSAW), datetime(2026, 7, 2, tzinfo=WARSAW),
    )
    assert tail.inside == ()
    assert tail.first_after is None
    assert tail.baseline is not None and float(tail.baseline.sum) == pytest.approx(rows[-1][2])

    # A range in the gap (12 June): no stored rows inside; the baseline is 11 June 23:00.
    gap = await store.async_read(
        SID_ALL, datetime(2026, 6, 12, tzinfo=WARSAW), datetime(2026, 6, 13, tzinfo=WARSAW),
    )
    eleventh = [r for r in rows if r[0] < datetime(2026, 6, 12, tzinfo=WARSAW).timestamp()][-1]
    assert gap.inside == ()
    assert gap.baseline is not None and float(gap.baseline.sum) == pytest.approx(eleventh[2])
    assert gap.first_after is not None and gap.first_after.start == datetime(2026, 6, 14, tzinfo=WARSAW)
    assert timedelta(0) < datetime(2026, 6, 14, tzinfo=WARSAW) - datetime(2026, 6, 12, tzinfo=WARSAW)

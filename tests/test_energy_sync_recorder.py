"""Energy-history sync against the installed recorder (#278).

``EnergyHistorySync`` runs with a fake energy client and the real
``RecorderStatisticsStore``. The checks read the rows back from the database.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.iletcomfort import energy_store, energy_sync
from custom_components.iletcomfort.energy_history import Category, Metric
from custom_components.iletcomfort.energy_statistics import statistic_id
from custom_components.iletcomfort.energy_store import RecorderStatisticsStore
from custom_components.iletcomfort.energy_sync import EnergyHistorySync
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


def _labelled_data(labels: list[str], value: str = "0.5") -> dict[str, Any]:
    """A ``getHourInfoList`` data object with the given labels, in order."""
    from tests.energy_sync_helpers import ELECTRICITY_CATEGORIES, THERMAL_CATEGORIES

    return {
        "electricityInfoDTOS": [
            {
                "type": c,
                "electricityInfoListDTOS": [
                    {"statisticalTime": lb, "value": value, "unit": "kWh", "type": c} for lb in labels
                ],
            }
            for c in ELECTRICITY_CATEGORIES
        ],
        "energyInfoListDTOS": [
            {
                "type": c,
                "energyInfoListDTOS": [
                    {"statisticalTime": lb, "allEnergyProduce": value, "energyProduce": value,
                     "energyReProduce": "0", "type": c, "unit": "kWh"}
                    for lb in labels
                ],
            }
            for c in THERMAL_CATEGORIES
        ],
    }


async def test_a_warsaw_dst_day_has_25_hourly_rows(recorder_mock: Any, hass: HomeAssistant) -> None:
    """25 October 2026: 02:00 comes two times (summer, then winter time)."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    now = datetime(2026, 10, 28, 10, 30, tzinfo=WARSAW)
    dst_day = date(2026, 10, 25)
    hours = [0, 1, 2, 2, *range(3, 24)]
    labels = [f"2026-10-25 {h:02d}:00:00" for h in hours]
    entry = make_entry()
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    client = FakeEnergyClient(lambda: host.client.access_token, start_date="2026-10-25")
    client.days[dst_day] = _labelled_data(labels)
    sync = EnergyHistorySync(
        hass, entry, host, client=client,  # type: ignore[arg-type]
        store=RecorderStatisticsStore(hass), sleep=RecordingSleep(), now=lambda: now,
    )

    await sync.async_run(initial=True)
    await async_wait_recording_done(hass)

    rows = await _rows(hass, SID_ALL)
    day_start = datetime(2026, 10, 25, tzinfo=WARSAW).timestamp()
    day_end = datetime(2026, 10, 26, tzinfo=WARSAW).timestamp()
    dst_rows = [r for r in rows if day_start <= r[0] < day_end]
    assert len(dst_rows) == 25
    starts = [r[0] for r in rows]
    assert all(b - a == 3600 for a, b in zip(starts, starts[1:], strict=False))
    assert _continuous(rows)
    assert sync.status.last_error is None


async def test_the_store_refuses_rows_that_are_not_read_back(
    recorder_mock: Any, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.iletcomfort.energy_statistics import RowPlan, build_metadata

    store = RecorderStatisticsStore(hass)
    monkeypatch.setattr(store, "_stored_row", lambda sid, start: None)
    row = RowPlan(datetime(2026, 6, 15, tzinfo=WARSAW), Decimal("1"), Decimal("1"))

    with pytest.raises(energy_store.StatisticsNotStoredError):
        await store.async_write(build_metadata(SID_ALL, "x"), [row], None, Decimal(0))


async def test_the_store_gives_up_when_the_recorder_does_not_commit(
    recorder_mock: Any, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.tasks import SynchronizeTask

    from custom_components.iletcomfort.energy_statistics import RowPlan, build_metadata

    instance = get_instance(hass)
    original = instance.queue_task
    monkeypatch.setattr(
        instance, "queue_task",
        lambda task: None if isinstance(task, SynchronizeTask) else original(task),
    )
    store = RecorderStatisticsStore(hass, timeout=0.05)
    row = RowPlan(datetime(2026, 6, 15, tzinfo=WARSAW), Decimal("1"), Decimal("1"))

    with pytest.raises(energy_store.RecorderTimeoutError):
        await store.async_write(build_metadata(SID_ALL, "x"), [row], None, Decimal(0))


async def test_cop_mean_statistics_round_trip_in_real_recorder(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """COP ARITHMETIC mean rows round-trip through the real HA recorder (#563)."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    cop_sid = statistic_id(APPLIANCE_CODE, Metric.COP, Category.ALL)
    entry = make_entry()
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    day = date(2026, 6, 19)
    client = FakeEnergyClient(
        lambda: host.client.access_token,
        start_date="2026-06-19",
        days={
            day: hourly_data(
                day,
                cop_value=lambda _d, hour: "0.00" if hour % 2 == 0 else "3.45",
            ),
            date(2026, 6, 20): hourly_data(
                date(2026, 6, 20),
                cop_value=lambda _d, hour: "0.00" if hour == 0 else "4.10",
            ),
        },
    )
    store = RecorderStatisticsStore(hass)
    sync = EnergyHistorySync(
        hass, entry, host, client=client,  # type: ignore[arg-type]
        store=store, sleep=RecordingSleep(), now=lambda: NOW,
    )

    await sync.async_run(initial=True)
    await async_wait_recording_done(hass)

    async def _mean_rows() -> list[tuple[float, float]]:
        data = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(2026, 1, 1, tzinfo=WARSAW),
            None,
            {cop_sid},
            "hour",
            None,
            {"mean"},
        )
        return [(row["start"], float(row["mean"])) for row in data.get(cop_sid, [])]

    first = await _mean_rows()
    # 19 June has 12 odd hours; 20 June has 11 complete non-zero hours (1..11 before 12:30).
    assert len(first) == 23
    assert all(mean > 0 for _, mean in first)

    # Idempotent second run writes no duplicate or altered rows.
    await sync.async_run()
    await async_wait_recording_done(hass)
    assert await _mean_rows() == first

    # Late update on one hour updates that hour's mean cleanly.
    client.days[day] = hourly_data(
        day,
        cop_value=lambda _d, hour: "4.85" if hour == 3 else ("0.00" if hour % 2 == 0 else "3.45"),
    )
    await sync.async_run()
    await async_wait_recording_done(hass)

    updated = dict(await _mean_rows())
    hour3 = datetime(2026, 6, 19, 3, tzinfo=WARSAW).timestamp()
    assert updated[hour3] == pytest.approx(4.85)


async def test_recovered_v3_replaces_fallback_rows_in_the_recorder(
    recorder_mock: Any, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback hours become 0 kWh and the sums of the later day move (#577)."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    rule = energy_sync.CANDIDATE_RULE_FIXED_UTC1
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", rule)
    day = date(2026, 6, 19)
    entry = make_entry()
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    thermal = {
        "totalPowerReport": {
            "powerReportList": [
                {"periodOfTime": f"{day} {hour:02d}:04:15", "theHeatingPower": 1.0}
                for hour in range(23)
            ]
        }
    }
    client = FakeEnergyClient(
        lambda: host.client.access_token,
        start_date="2026-06-18",
        days={day: None},
        thermal={day: thermal},
    )
    sync = EnergyHistorySync(
        hass, entry, host, client=client,  # type: ignore[arg-type]
        store=RecorderStatisticsStore(hass), sleep=RecordingSleep(), now=lambda: NOW,
    )

    async def day_total() -> float:
        await async_wait_recording_done(hass)
        rows = await _rows(hass, SID_ALL)
        assert _continuous(rows)
        return sum(
            state for start, state, _ in rows if datetime.fromtimestamp(start, rule.tz).date() == day
        )

    await sync.async_run(initial=True)
    assert await day_total() == pytest.approx(23)

    client.days[day] = hourly_data(day, value=lambda d, h: "2", hours=range(12, 24))
    for _ in range(2):
        await sync.async_run()
        assert await day_total() == pytest.approx(24)

"""Energy-history sync: backfill, incremental sync, sessions and errors (#278).

The contract notes in #278 are the acceptance tests. The recorder is an
in-memory store here; ``tests/test_energy_sync_recorder.py`` uses the real one.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.iletcomfort import energy_store, energy_sync
from custom_components.iletcomfort.const import (
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_BACKFILL_FAILURES,
    CONF_ENERGY_BACKFILL_SKIPPED,
    DOMAIN,
    OPERATION_MODE_PHONE_APP,
)
from custom_components.iletcomfort.energy_cloud import (
    EnergyApiError,
    EnergyAuthError,
    EnergyRegionError,
    EnergyResponseError,
    EnergySignatureError,
    EnergyTokenMissingError,
    EnergyTransportError,
)
from custom_components.iletcomfort.energy_history import Category, Metric, TimeRule
from custom_components.iletcomfort.energy_statistics import RowPlan, statistic_id
from custom_components.iletcomfort.energy_sync import (
    IMPORTED_STATISTICS,
    LOOKBACK_DAYS,
    EnergyHistorySync,
    parse_start_date,
)
from custom_components.iletcomfort.session import AuthError
from tests.energy_sync_helpers import (
    APPLIANCE_CODE,
    HOUR,
    NOW,
    RULE,
    SERIAL,
    TODAY,
    WARSAW,
    FakeEnergyClient,
    FakeHost,
    MemoryStore,
    RecordingSleep,
    hourly_data,
    make_entry,
    make_host,
)

SID_ALL = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.ALL)
SID_THERMAL = statistic_id(APPLIANCE_CODE, Metric.THERMAL_ALL_PRODUCE, Category.ALL)
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def _time_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The vendor label zone is not decided (#281); the tests set one."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", RULE)


class Harness:
    def __init__(self, hass: HomeAssistant, host: FakeHost, client: FakeEnergyClient) -> None:
        self.hass = hass
        self.host = host
        self.client = client
        self.store = MemoryStore()
        self.sleep = RecordingSleep()
        self.now = NOW
        self.sync = self.build()

    def build(self) -> EnergyHistorySync:
        sync = EnergyHistorySync(
            self.hass,
            self.host.entry,
            self.host,  # type: ignore[arg-type]
            client=self.client,  # type: ignore[arg-type]
            store=self.store,
            sleep=self.sleep,
            now=lambda: self.now,
        )
        self.host.energy_sync = sync
        return sync


def _harness(hass: HomeAssistant, *, mode: str | None = None, data: dict[str, Any] | None = None, **client_kw: Any) -> Harness:
    entry = make_entry(**({"mode": mode} if mode else {}), data=data)
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    client = FakeEnergyClient(lambda: host.client.access_token, **client_kw)
    return Harness(hass, host, client)


def _sum_never_decreases(series: list[tuple[datetime, Decimal, Decimal]]) -> bool:
    sums = [total for _, _, total in series]
    return all(b >= a for a, b in zip(sums, sums[1:], strict=False))


# --- start date -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("2026-06-10", date(2026, 6, 10)),
        ("2026-06-10 00:00:00", date(2026, 6, 10)),
        ("2026-06-10T08:00:00", date(2026, 6, 10)),
        (None, None),
        ("", None),
        ("10.06.2026", None),
        ("2026-13-40", None),
        (1749513600000, None),
        ({"startDate": "2026-06-10"}, None),
    ],
)
def test_parse_start_date_accepts_only_a_leading_iso_date(data: Any, expected: date | None) -> None:
    assert parse_start_date(data) == expected


# --- backfill ---------------------------------------------------------------------


async def test_backfill_is_oldest_first_one_day_per_request_with_a_delay(hass: HomeAssistant) -> None:
    h = _harness(hass)

    await h.sync.async_run(initial=True)

    # Backfill 10..17 June (before the lookback window), then the lookback 18..20.
    backfill_end = TODAY - LOOKBACK_DAYS * DAY
    expected = [date(2026, 6, 10) + i * DAY for i in range((backfill_end - date(2026, 6, 10)).days + 1)]
    expected += [TODAY - (LOOKBACK_DAYS - 1 - i) * DAY for i in range(LOOKBACK_DAYS)]
    assert h.client.calls[0][0] == "start"
    assert h.client.hour_days == expected
    # One delay between two requests, never before the first one.
    assert len(h.sleep.delays) == len(h.client.calls) - 1
    assert all(1.5 < d <= energy_sync.REQUEST_DELAY_SECONDS for d in h.sleep.delays)
    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == backfill_end.isoformat()
    assert h.sync.status.last_error is None


async def test_backfill_writes_only_the_imported_statistics(hass: HomeAssistant) -> None:
    h = _harness(
        hass,
        days={
            date(2026, 6, d): hourly_data(
                date(2026, 6, d),
                cop_value=lambda _day, hour: "0.00" if hour == 0 else "3.50",
            )
            for d in range(10, 21)
        },
    )

    await h.sync.async_run(initial=True)

    expected = {statistic_id(APPLIANCE_CODE, m, c) for m, c in IMPORTED_STATISTICS}
    assert set(h.store.rows) | set(h.store.mean_rows) == expected
    assert len(expected) == 15
    assert len(h.store.rows) == 11
    assert len(h.store.mean_rows) == 4
    # The provisional thermal parts are never written (#278 note 8).
    assert not any("thermal_produce" in sid or "thermal_reproduce" in sid for sid in h.store.rows)
    meta = h.store.metadata[SID_THERMAL]
    assert meta["source"] == DOMAIN
    assert meta["unit_of_measurement"] == "kWh"
    assert meta["has_sum"] is True
    assert meta["name"] == "Heat pump thermal energy total"
    assert h.store.metadata[statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.HEAT)]["name"] == (
        "Heat pump electricity heating"
    )
    cop_sid = statistic_id(APPLIANCE_CODE, Metric.COP, Category.ALL)
    cop_meta = h.store.metadata[cop_sid]
    assert cop_meta["source"] == DOMAIN
    assert cop_meta["unit_of_measurement"] is None
    assert cop_meta["has_sum"] is False
    assert cop_meta["name"] == "Heat pump COP total"


async def test_rows_are_hourly_with_a_continuous_sum(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-18")

    await h.sync.async_run(initial=True)

    series = h.store.series(SID_ALL)
    starts = [s for s, _, _ in series]
    first = datetime(2026, 6, 18, tzinfo=WARSAW)
    assert starts[0] == first
    assert all(b - a == HOUR for a, b in zip(starts, starts[1:], strict=False))
    # Only complete hours: 12:30 local now, so the last row is 11:00 local.
    assert starts[-1] == datetime(2026, 6, 20, 11, tzinfo=WARSAW)
    running = Decimal(0)
    for _, state, total in series:
        running += state
        assert total == running


async def test_restart_resumes_after_the_last_completed_day(hass: HomeAssistant) -> None:
    h = _harness(hass, data={CONF_ENERGY_BACKFILL_DAY: "2026-06-14"})

    await h.sync.async_run(initial=True)

    # The start date is not asked again; the backfill continues at 15 June.
    assert all(name != "start" for name, _, _ in h.client.calls)
    assert h.client.hour_days[0] == date(2026, 6, 15)


async def test_a_failed_day_keeps_the_progress_and_the_lookback_still_runs(hass: HomeAssistant) -> None:
    h = _harness(hass, days={date(2026, 6, 13): EnergyApiError("Energy service error (code=500)", code=500)})

    await h.sync.async_run(initial=True)

    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-12"
    # Three attempts at 13 June (two retries), then the lookback of the same run.
    assert h.client.hour_days.count(date(2026, 6, 13)) == 1 + len(energy_sync.RETRY_DELAYS_SECONDS)
    assert h.client.hour_days[-3:] == [date(2026, 6, 18), date(2026, 6, 19), date(2026, 6, 20)]
    assert SID_ALL in h.store.rows and h.store.series(SID_ALL)[-1][0].date() == date(2026, 6, 20)
    assert h.sync.status.last_error == ("api", 500)
    assert h.host.client.logins == 0  # a 500 is never an auth error (note 2)
    assert h.host.entry.data[CONF_ENERGY_BACKFILL_FAILURES] == {"day": "2026-06-13", "count": 1}

    del h.client.days[date(2026, 6, 13)]
    h.client.calls.clear()
    await h.sync.async_run()

    assert h.client.hour_days[0] == date(2026, 6, 13)
    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-17"
    assert CONF_ENERGY_BACKFILL_FAILURES not in h.host.entry.data
    assert h.sync.status.last_error is None


async def test_a_day_that_always_fails_is_skipped_after_three_runs(hass: HomeAssistant) -> None:
    h = _harness(hass, days={date(2026, 6, 13): EnergyResponseError("HTTP 502", http_status=502)})

    for _ in range(energy_sync.MAX_DAY_FAILURES - 1):
        await h.sync.async_run()
        assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-12"
    await h.sync.async_run()

    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-17"
    assert h.host.entry.data[CONF_ENERGY_BACKFILL_SKIPPED] == 1
    assert h.sync.status.skipped_days == 1
    assert energy_sync.diagnostics_block(h.sync, h.host.entry)["counts"]["skipped_days"] == 1


async def test_a_transient_error_is_retried_inside_the_run(hass: HomeAssistant) -> None:
    flaky = date(2026, 6, 19)
    h = _harness(
        hass,
        start_date="2026-06-19",
        days={flaky: [EnergyTransportError("Energy request failed: Timeout"), hourly_data(flaky)]},
    )

    await h.sync.async_run(initial=True)

    assert h.client.hour_days.count(flaky) == 2
    assert energy_sync.RETRY_DELAYS_SECONDS[0] in h.sleep.delays
    assert h.sync.status.last_error is None


@pytest.mark.parametrize(
    "error",
    [
        EnergyTokenMissingError("no token (code=3010)", code=3010),
        EnergyApiError("Energy service error (code=1234)", code=1234),
        EnergyResponseError("Energy service returned HTTP 404", http_status=404),
    ],
)
async def test_errors_that_a_retry_cannot_repair_are_not_retried(hass: HomeAssistant, error: Exception) -> None:
    h = _harness(hass, start_date=error)

    await h.sync.async_run(initial=True)

    assert [name for name, _, _ in h.client.calls].count("start") == 1  # not retried
    assert h.sync.status.last_error is not None


async def test_only_one_re_auth_per_pass(hass: HomeAssistant) -> None:
    """A second rejected token in the same pass stops it; no second login (review item 4)."""
    h = _harness(
        hass,
        rejected_tokens={"token-1"},
        days={date(2026, 6, 12): EnergyAuthError("rejected (code=14005)", code=14005)},
    )

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 1
    assert h.sync.status.last_error == ("auth", 14005)
    assert h.client.hour_days[-1] == date(2026, 6, 12)  # no lookback after an auth error
    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-11"


async def test_progress_is_not_saved_when_the_rows_are_not_stored(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-16")
    original = h.store.async_write
    failed = False

    async def lossy_write(metadata: Any, rows: Any, adjust_from: Any, delta: Any) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise energy_store.StatisticsNotStoredError("rows not found after the commit")
        await original(metadata, rows, adjust_from, delta)

    h.store.async_write = lossy_write  # type: ignore[method-assign]
    await h.sync.async_run(initial=True)

    assert CONF_ENERGY_BACKFILL_DAY not in h.host.entry.data
    assert h.sync.status.last_error == ("recorder", None)
    assert h.client.hour_days == [date(2026, 6, 16)]  # no lookback after a recorder error


async def test_a_new_instance_after_a_crash_rewrites_a_day_without_double_counting(hass: HomeAssistant) -> None:
    """Rows were written but the progress was not saved: the re-run is idempotent."""
    h = _harness(hass, start_date="2026-06-16")
    await h.sync.async_run(initial=True)
    before = h.store.series(SID_ALL)

    hass.config_entries.async_update_entry(
        h.host.entry, data={k: v for k, v in h.host.entry.data.items() if k != CONF_ENERGY_BACKFILL_DAY}
    )
    h.sync = h.build()
    await h.sync.async_run(initial=True)

    assert h.store.series(SID_ALL) == before


async def test_data_null_creates_no_statistics_and_no_error(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date=None)
    h.client.days = {TODAY - i * DAY: None for i in range(LOOKBACK_DAYS)}

    await h.sync.async_run(initial=True)

    assert h.store.rows == {}
    assert h.store.writes == []
    assert h.sync.status.last_error is None
    assert h.sync.status.reason == "no_start_date"


async def test_an_unparsable_start_date_skips_the_backfill_without_the_value(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    h = _harness(hass, start_date="SECRET-START-1749513600")

    await h.sync.async_run(initial=True)

    assert h.client.hour_days == [TODAY - (LOOKBACK_DAYS - 1 - i) * DAY for i in range(LOOKBACK_DAYS)]
    assert h.sync.status.reason == "start_date_unparsable"
    assert "SECRET-START" not in caplog.text


async def test_no_serial_skips_the_sync(hass: HomeAssistant) -> None:
    h = _harness(hass)
    h.host.appliance_meta = None

    await h.sync.async_run(initial=True)

    assert h.client.calls == []
    assert h.sync.status.reason == "no_serial"


async def test_reason_is_cleared_when_a_later_run_imports(hass: HomeAssistant) -> None:
    """Diagnostics must not show an old reason while the import runs (#279 docs review)."""
    h = _harness(hass)
    meta = h.host.appliance_meta
    h.host.appliance_meta = None
    await h.sync.async_run(initial=True)
    assert h.sync.status.reason == "no_serial"

    h.host.appliance_meta = meta
    await h.sync.async_run(initial=True)

    assert h.client.calls != []
    assert h.sync.status.reason is None


async def test_a_start_date_reason_stays_over_later_runs(hass: HomeAssistant) -> None:
    """Each run clears the reason, so the cached start-date reason must be set again."""
    h = _harness(hass, start_date=None)
    h.client.days = {TODAY - i * DAY: None for i in range(LOOKBACK_DAYS)}

    await h.sync.async_run(initial=True)
    await h.sync.async_run(initial=True)

    assert h.sync.status.reason == "no_start_date"


# --- incremental sync and re-import ---------------------------------------------


async def test_incremental_sync_fetches_today_and_the_lookback_days(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-15")
    await h.sync.async_run(initial=True)
    h.client.calls.clear()

    h.now = NOW + 2 * HOUR
    await h.sync.async_run()

    assert h.client.hour_days == [date(2026, 6, 18), date(2026, 6, 19), date(2026, 6, 20)]
    # The new complete hours of today were added.
    assert h.store.series(SID_ALL)[-1][0] == datetime(2026, 6, 20, 13, tzinfo=WARSAW)


async def test_a_late_change_in_the_lookback_window_is_corrected(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-18")
    await h.sync.async_run(initial=True)
    old = {s: (st, su) for s, st, su in h.store.series(SID_ALL)}

    changed = date(2026, 6, 19)
    h.client.days[changed] = hourly_data(changed, value=lambda d, hr: "9.5" if hr == 3 else f"{(d.day % 7) + 1}.{hr:02d}")
    await h.sync.async_run()

    series = h.store.series(SID_ALL)
    moment = datetime(2026, 6, 19, 3, tzinfo=WARSAW)
    new = {s: (st, su) for s, st, su in series}
    assert new[moment][0] == Decimal("9.5")
    delta = Decimal("9.5") - old[moment][0]
    later = [s for s in new if s > moment]
    assert later and all(new[s][1] == old[s][1] + delta for s in later)
    assert _sum_never_decreases(series)


async def test_a_dropped_hour_keeps_the_stored_state_and_the_sum_never_decreases(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-18")
    await h.sync.async_run(initial=True)
    before = h.store.series(SID_ALL)

    dropped = date(2026, 6, 19)
    h.client.days[dropped] = hourly_data(dropped, value=lambda d, hr: None if hr == 5 else f"{(d.day % 7) + 1}.{hr:02d}")
    await h.sync.async_run()

    assert h.store.series(SID_ALL) == before
    assert _sum_never_decreases(h.store.series(SID_ALL))


async def test_a_second_run_writes_nothing_when_nothing_changed(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-18")
    await h.sync.async_run(initial=True)
    rows_before = {sid: dict(table) for sid, table in h.store.rows.items()}
    h.store.writes.clear()

    await h.sync.async_run()

    assert h.store.writes == []
    assert h.store.adjusts == []
    assert {sid: dict(table) for sid, table in h.store.rows.items()} == rows_before


async def test_an_end_of_hour_rule_merges_the_shared_hour_of_two_days(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With end labels, ``day 00:00`` ends the last hour of the day before (note 7)."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", TimeRule.local_end(WARSAW))
    h = _harness(hass, start_date="2026-06-18")
    for i in range(LOOKBACK_DAYS):
        day = TODAY - i * DAY
        # Labels 00:00 .. 23:00 of the day: 00:00 ends the hour of the day before.
        h.client.days[day] = hourly_data(day, value=lambda d, hr: f"{d.day}.{hr:02d}")
    h.client.days[date(2026, 6, 18)] = hourly_data(
        date(2026, 6, 18), value=lambda d, hr: f"{d.day}.{hr:02d}", hours=range(25)
    )

    await h.sync.async_run(initial=True)

    rows = {s: st for s, st, _ in h.store.series(SID_ALL)}
    shared = datetime(2026, 6, 18, 23, tzinfo=WARSAW)  # 19 June 00:00 is its end label
    # The 18 June response (hour 24 = 19 June 00:00) and the 19 June response
    # (00:00) both have it; the later day wins.
    assert rows[shared] == Decimal("19.00")
    assert len(rows) == len(set(rows))


# --- sessions (#278 notes 1-4) ----------------------------------------------------


async def test_ha_primary_re_authenticates_once_on_14005_and_retries(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-19", rejected_tokens={"token-1"})

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 1
    assert h.client.calls[0][2] == "token-1"
    assert h.client.calls[1][2] == "token-2"  # the coordinator's new token, read per request
    assert h.sync.status.last_error is None


async def test_ha_primary_stops_the_run_when_the_retry_is_rejected_again(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-19", rejected_tokens={"token-1", "token-2"})

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 1
    assert h.sync.status.last_error == ("auth", 14005)


async def test_ha_primary_never_logs_in_on_a_500(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date=EnergyApiError("Energy service error (code=500)", code=500))

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 0
    assert h.sync.status.last_error == ("api", 500)


async def test_poll_and_sync_share_the_single_flight_re_auth(hass: HomeAssistant) -> None:
    """A poll and a sync that fail auth with the same token log in one time only.

    Both blocking calls meet at a barrier before they fail, so both have seen
    the old token before any re-auth starts.
    """
    h = _harness(hass, start_date="2026-06-19")
    both_started = asyncio.Event()
    arrived = 0
    poll_calls = 0
    original_start = h.client.async_get_start_date
    first_start = True

    async def _wait_both() -> None:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_started.set()
        await both_started.wait()

    async def start_date(sn: str) -> Any:
        nonlocal first_start
        if first_start:
            first_start = False
            token = h.host.client.access_token
            await _wait_both()
            if token == "token-1":
                h.client.calls.append(("start", None, token))
                raise EnergyAuthError("Energy service rejected the access token (code=14005)", code=14005)
        return await original_start(sn)

    async def poll() -> str:
        nonlocal poll_calls
        poll_calls += 1
        token = h.host.client.access_token
        if poll_calls == 1:
            await _wait_both()
        if token == "token-1":
            raise AuthError("14005")
        return "ok"

    h.client.async_get_start_date = start_date  # type: ignore[method-assign]
    await asyncio.gather(
        h.host.session.async_run_authenticated_coro(poll, reason="poll"),
        h.sync.async_run(initial=True),
    )

    assert poll_calls == 2  # the poll failed one time, then succeeded
    assert h.client.calls[0][2] == "token-1"  # the sync failed with the old token too
    assert h.host.client.logins == 1
    assert h.sync.status.last_error is None


async def test_phone_app_mode_runs_one_pass_at_setup_and_never_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "_recorder_loaded", lambda hass: True)
    h = _harness(hass, mode=OPERATION_MODE_PHONE_APP, start_date="2026-06-19")

    await h.sync.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    first = len(h.client.calls)
    assert first > 0

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=3))
    await hass.async_block_till_done(wait_background_tasks=True)
    await h.sync.async_run()  # a later run is refused by the policy

    assert len(h.client.calls) == first
    await h.sync.async_stop()


async def test_phone_app_mode_never_logs_in_on_14005(hass: HomeAssistant) -> None:
    """A token from the store, then 14005 (the phone app logged in): no login (note 1)."""
    h = _harness(hass, mode=OPERATION_MODE_PHONE_APP, rejected_tokens={"token-1"})

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 0
    assert len(h.client.calls) == 1
    assert h.sync.status.last_error == ("auth", 14005)


async def test_ha_primary_schedules_the_hourly_sync(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "_recorder_loaded", lambda hass: True)
    h = _harness(hass, start_date="2026-06-19")

    await h.sync.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    h.client.calls.clear()

    async_fire_time_changed(hass, dt_util.utcnow() + energy_sync.SYNC_INTERVAL + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert h.client.hour_days == [date(2026, 6, 18), date(2026, 6, 19), date(2026, 6, 20)]
    await h.sync.async_stop()
    assert h.sync._stopping


async def test_a_tick_during_a_run_is_skipped(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-19")
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_sleep(seconds: float) -> None:
        started.set()
        await release.wait()

    h.sync._sleep = slow_sleep
    first = asyncio.create_task(h.sync.async_run(initial=True))
    await started.wait()
    await h.sync.async_run()  # skipped: the first run holds the lock
    calls_during = len(h.client.calls)
    release.set()
    await first

    assert calls_during == 1


# --- errors (#278 notes 3 and 5) ---------------------------------------------------


@pytest.mark.parametrize(
    ("error", "kind", "repair"),
    [
        (EnergySignatureError("signature (code=3014)", code=3014), "signature", energy_sync.REPAIR_SIGNATURE),
        (EnergyRegionError("region (code=3114016)", code=3114016), "region", energy_sync.REPAIR_REGION),
    ],
)
async def test_a_permanent_error_stops_the_sync_and_creates_a_repair(
    hass: HomeAssistant, error: Exception, kind: str, repair: str
) -> None:
    h = _harness(hass, start_date=error)

    await h.sync.async_run(initial=True)

    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, f"{repair}_{h.host.entry.entry_id}")
    assert issue is not None
    assert issue.translation_key == repair
    assert h.sync.status.last_error == (kind, error.code)  # type: ignore[attr-defined]
    assert h.sync.status.stopped
    assert len(h.client.calls) == 1  # never retried

    h.client.calls.clear()
    await h.sync.async_run()
    assert h.client.calls == []  # stopped until the next restart


@pytest.mark.parametrize(
    ("error", "kind", "code"),
    [
        (EnergyTransportError("Energy request failed: Timeout"), "transport", None),
        (EnergyResponseError("Energy service returned HTTP 502", http_status=502), "response", None),
        (EnergyApiError("Energy service error (code=500)", code=500), "api", 500),
    ],
)
async def test_a_transient_error_retries_at_the_next_run_without_a_repair(
    hass: HomeAssistant, error: Exception, kind: str, code: int | None
) -> None:
    h = _harness(hass, start_date=error)

    await h.sync.async_run(initial=True)

    assert h.sync.status.last_error == (kind, code)
    assert not h.sync.status.stopped
    assert not ir.async_get(hass).issues
    h.client.start_date = "2026-06-19"
    await h.sync.async_run()
    assert h.sync.status.last_error is None


async def test_a_successful_run_removes_an_old_repair(hass: HomeAssistant) -> None:
    h = _harness(hass, start_date="2026-06-19")
    issue_id = f"{energy_sync.REPAIR_SIGNATURE}_{h.host.entry.entry_id}"
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR,
        translation_key=energy_sync.REPAIR_SIGNATURE,
    )

    await h.sync.async_run(initial=True)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_errors_and_logs_contain_no_serial_token_or_value(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    h = _harness(hass, start_date="2026-06-19", rejected_tokens={"token-1"})
    secret_value = "7.31"
    h.client.days[TODAY] = hourly_data(TODAY, value=lambda d, hr: secret_value)

    await h.sync.async_run(initial=True)

    text = caplog.text + json.dumps(energy_sync.diagnostics_block(h.sync, h.host.entry), default=str)
    for secret in (SERIAL, "token-1", "token-2", secret_value):
        assert secret not in text


# --- LABEL_TIME_RULE is not set (#281) -------------------------------------------


async def test_no_time_rule_means_no_sync(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", None)
    h = _harness(hass)

    await h.sync.async_start()
    await h.sync.async_run(initial=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert h.client.calls == []
    assert h.sync.status.reason == "time_rule_unknown"
    assert not energy_sync.energy_history_available("eu")


def test_the_time_rule_is_fixed_utc1() -> None:
    """The vendor zone is confirmed as fixed UTC+1 start-of-hour (#281 / #265)."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(energy_sync))
    values = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "LABEL_TIME_RULE"
    ]
    assert len(values) == 1
    assert isinstance(values[0], ast.Name) and values[0].id == "CANDIDATE_RULE_FIXED_UTC1"

    # POSIX sign inversion: Etc/GMT-1 is UTC+1 all year (no DST), start-of-hour.
    from zoneinfo import ZoneInfo

    rule = energy_sync.CANDIDATE_RULE_FIXED_UTC1
    assert rule.tz == ZoneInfo("Etc/GMT-1")
    assert rule.label_is_hour_end is False
    for month in (1, 3, 7, 10, 12):
        assert rule.tz.utcoffset(datetime(2026, month, 15)) == timedelta(hours=1)


async def test_disabled_option_means_no_sync(hass: HomeAssistant) -> None:
    entry = make_entry(enabled=False)
    entry.add_to_hass(hass)
    host = make_host(hass, entry)
    client = FakeEnergyClient(lambda: host.client.access_token)
    sync = EnergyHistorySync(hass, entry, host, client=client, store=MemoryStore(), now=lambda: NOW)  # type: ignore[arg-type]

    await sync.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert client.calls == []
    assert sync.status.reason == "disabled"


async def test_no_recorder_means_no_sync(hass: HomeAssistant) -> None:
    h = _harness(hass)

    await h.sync.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert h.client.calls == []
    assert h.sync.status.reason == "recorder_not_loaded"


async def test_phone_app_mode_with_no_token_never_logs_in(hass: HomeAssistant) -> None:
    h = _harness(hass, mode=OPERATION_MODE_PHONE_APP)
    h.host.client.access_token = None

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 0
    assert len(h.client.calls) == 1
    assert h.sync.status.last_error == ("auth", None)


async def test_stop_cancels_a_running_backfill_before_it_closes_the_client(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "_recorder_loaded", lambda hass: True)
    h = _harness(hass)
    started = asyncio.Event()
    never = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        started.set()
        await never.wait()

    h.sync._sleep = blocking_sleep
    await h.sync.async_start()
    await started.wait()
    progress = h.host.entry.data.get(CONF_ENERGY_BACKFILL_DAY)

    await h.sync.async_stop()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert h.sync._stopping
    assert h.host.entry.data.get(CONF_ENERGY_BACKFILL_DAY) == progress
    calls = len(h.client.calls)
    await h.sync.async_run()  # a stopped sync never runs again
    assert len(h.client.calls) == calls


async def test_only_the_first_entry_of_an_appliance_imports(hass: HomeAssistant) -> None:
    first = make_entry(unique_id="a@example.com:x")
    first.add_to_hass(hass)
    h = _harness(hass, data=None)  # a second entry for the same appliance code
    h.host.entry  # noqa: B018

    await h.sync.async_run(initial=True)

    assert h.client.calls == []
    assert h.sync.status.reason == "duplicate_appliance"
    assert energy_sync.diagnostics_block(h.sync, h.host.entry)["reason"] == "duplicate_appliance"
    assert energy_sync.is_import_owner(hass, first)
    assert not energy_sync.is_import_owner(hass, h.host.entry)


async def test_turning_the_option_off_clears_the_backfill_progress(hass: HomeAssistant) -> None:
    entry = make_entry(
        enabled=False,
        data={
            CONF_ENERGY_BACKFILL_DAY: "2026-06-12",
            CONF_ENERGY_BACKFILL_FAILURES: {"day": "2026-06-13", "count": 1},
            CONF_ENERGY_BACKFILL_SKIPPED: 2,
        },
    )
    entry.add_to_hass(hass)
    host = make_host(hass, entry)

    assert await energy_sync.async_setup_entry_sync(hass, entry, host) is None  # type: ignore[arg-type]

    for key in (CONF_ENERGY_BACKFILL_DAY, CONF_ENERGY_BACKFILL_FAILURES, CONF_ENERGY_BACKFILL_SKIPPED):
        assert key not in entry.data


async def test_a_login_that_times_out_is_tried_one_time_only(hass: HomeAssistant) -> None:
    """14005, then the re-auth login raises a TimeoutError: no retry logs in again."""
    h = _harness(hass, rejected_tokens={"token-1"})
    h.host.client.login_error = TimeoutError("login timed out")

    await h.sync.async_run(initial=True)

    assert h.host.client.logins == 1
    assert h.sync.status.last_error == ("transport", None)
    assert h.client.hour_days == []  # the pass ended; no lookback


@pytest.mark.parametrize(
    "error",
    [
        energy_store.RecorderTimeoutError("the recorder did not commit in time"),
        energy_store.StatisticsNotStoredError("rows not found after the commit"),
        ValueError("a stored statistics row has no state or sum"),
    ],
)
async def test_recorder_errors_never_skip_a_backfill_day(hass: HomeAssistant, error: Exception) -> None:
    h = _harness(hass, start_date="2026-06-15")
    original = h.store.async_write

    async def failing_on_the_16th(metadata: Any, rows: Any, adjust_from: Any, delta: Any) -> None:
        rows = list(rows)
        if rows and rows[0].start.astimezone(WARSAW).date() == date(2026, 6, 16):
            raise error
        await original(metadata, rows, adjust_from, delta)

    h.store.async_write = failing_on_the_16th  # type: ignore[method-assign]
    for _ in range(energy_sync.MAX_DAY_FAILURES + 1):
        h.client.calls.clear()
        await h.sync.async_run()
        # The pass ends at the failed day: no lookback with stale stored rows.
        assert h.client.hour_days[-1] == date(2026, 6, 16)

    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-15"
    assert CONF_ENERGY_BACKFILL_FAILURES not in h.host.entry.data
    assert CONF_ENERGY_BACKFILL_SKIPPED not in h.host.entry.data
    assert h.sync.status.skipped_days == 0


# --- daily fallback (#529) -------------------------------------------------------


async def test_daily_fallback_imports_past_days_when_hourly_returns_null(
    hass: HomeAssistant,
) -> None:
    """When getHourInfoList returns data: null for past days, fall back to getAllInfoList (DAY)."""
    # Backfill 17 June, lookback 18..20 June (TODAY = 20 June).
    # 17, 18, 19 have hourly=None; 20 (today) has normal hourly data.
    h = _harness(
        hass,
        start_date="2026-06-17",
        days={
            date(2026, 6, 17): None,
            date(2026, 6, 18): None,
            date(2026, 6, 19): None,
        },
        daily={
            date(2026, 6, 17): "12.50",
            date(2026, 6, 18): "14.00",
            date(2026, 6, 19): "9.25",
            date(2026, 6, 20): "5.00",
        },
    )

    await h.sync.async_run(initial=True)

    # Backfill queried 17..17, lookback batched 18..19 in a single request.
    assert h.client.daily_ranges == [
        (date(2026, 6, 17), date(2026, 6, 17)),
        (date(2026, 6, 18), date(2026, 6, 19)),
    ]
    series = h.store.series(SID_ALL)
    # First three points are the daily fallback totals at local midnight (Warsaw).
    assert series[0] == (datetime(2026, 6, 17, 0, tzinfo=WARSAW), Decimal("12.50"), Decimal("12.50"))
    assert series[1] == (datetime(2026, 6, 18, 0, tzinfo=WARSAW), Decimal("14.00"), Decimal("26.50"))
    assert series[2] == (datetime(2026, 6, 19, 0, tzinfo=WARSAW), Decimal("9.25"), Decimal("35.75"))
    # Today (20 June) still has 12 complete hourly rows (00:00..11:00) continuing the sum.
    assert series[3][0] == datetime(2026, 6, 20, 0, tzinfo=WARSAW)
    assert series[-1][0] == datetime(2026, 6, 20, 11, tzinfo=WARSAW)
    assert len(series) == 3 + 12
    assert _sum_never_decreases(series)
    assert h.sync.status.last_error is None
    assert energy_sync.diagnostics_block(h.sync, h.host.entry)["counts"]["daily_fallback_days"] == 3


async def test_daily_fallback_is_not_called_when_hourly_data_is_present(
    hass: HomeAssistant,
) -> None:
    """Healthy hourly responses never issue extra getAllInfoList requests."""
    h = _harness(hass, start_date="2026-06-18")

    await h.sync.async_run(initial=True)

    assert h.client.daily_ranges == []
    assert h.sync.status.daily_fallback_days == 0
    assert "daily_fallback_days" not in energy_sync.diagnostics_block(h.sync, h.host.entry)["counts"]


async def test_daily_fallback_never_runs_for_today(hass: HomeAssistant) -> None:
    """Today is still in progress: null hourly for today never writes a daily point."""
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={TODAY: None},
        daily={TODAY: "8.00"},
    )

    await h.sync.async_run(initial=True)

    assert h.client.daily_ranges == []
    starts = [s for s, _, _ in h.store.series(SID_ALL)]
    assert all(s.astimezone(WARSAW).date() < TODAY for s in starts)


async def test_daily_fallback_never_overwrites_or_double_counts_existing_hourly_rows(
    hass: HomeAssistant,
) -> None:
    """When yesterday was synced hourly (as 'today') and hourly later turns null, keep hourly rows."""
    h = _harness(hass, start_date="2026-06-18")
    # Day 1: 18, 19, 20 June all return normal hourly data.
    await h.sync.async_run(initial=True)
    june_19_before = [
        (s, state)
        for s, state, _ in h.store.series(SID_ALL)
        if s.astimezone(WARSAW).date() == date(2026, 6, 19)
    ]
    assert len(june_19_before) == 24

    # Next run: hourly for 19 June disappears (vendor returns data: null),
    # while getAllInfoList still has a daily total for 19 June.
    h.client.days[date(2026, 6, 19)] = None
    h.client.daily = {date(2026, 6, 19): "99.99"}
    h.store.writes.clear()

    await h.sync.async_run()

    june_19_after = [
        (s, state)
        for s, state, _ in h.store.series(SID_ALL)
        if s.astimezone(WARSAW).date() == date(2026, 6, 19)
    ]
    # All 24 hourly rows for 19 June are preserved verbatim (no 99.99 overwrite or double-count).
    assert june_19_after == june_19_before
    assert h.store.writes == []
    assert h.sync.status.daily_fallback_days == 0
    assert _sum_never_decreases(h.store.series(SID_ALL))


async def test_daily_fallback_preserves_partial_hourly_day_after_midnight_rollover(
    hass: HomeAssistant,
) -> None:
    """If yesterday had partial hourly rows (e.g. 00:00..22:00), daily fallback never overwrites them."""
    h = _harness(
        hass,
        start_date="2026-06-19",
        days={date(2026, 6, 19): hourly_data(date(2026, 6, 19), hours=range(23))},
    )
    await h.sync.async_run(initial=True)
    june_19_before = [
        (s, state)
        for s, state, _ in h.store.series(SID_ALL)
        if s.astimezone(WARSAW).date() == date(2026, 6, 19)
    ]
    assert len(june_19_before) == 23

    h.client.days[date(2026, 6, 19)] = None
    h.client.daily = {date(2026, 6, 19): "99.99"}
    h.store.writes.clear()

    await h.sync.async_run()

    june_19_after = [
        (s, state)
        for s, state, _ in h.store.series(SID_ALL)
        if s.astimezone(WARSAW).date() == date(2026, 6, 19)
    ]
    assert june_19_after == june_19_before
    assert h.store.writes == []
    assert h.sync.status.daily_fallback_days == 0


async def test_daily_fallback_ignores_days_in_range_that_had_hourly_data(
    hass: HomeAssistant,
) -> None:
    """If lookback has [missing, hourly, missing], daily response for the middle day is ignored."""
    h = _harness(
        hass,
        start_date="2026-06-17",
        days={
            date(2026, 6, 17): None,
            date(2026, 6, 19): None,
        },
        daily={
            date(2026, 6, 17): "11.00",
            date(2026, 6, 18): "88.00",  # 18 June HAS hourly data — must not be overwritten!
            date(2026, 6, 19): "13.00",
        },
    )
    # Run lookback directly over 17..19 (pretend today is 20 June, import 17..19 together).
    await h.sync._async_import_days(
        [date(2026, 6, 17), date(2026, 6, 18), date(2026, 6, 19)],
        RULE,
        SERIAL,
    )

    series = h.store.series(SID_ALL)
    june_17 = [row for row in series if row[0].astimezone(WARSAW).date() == date(2026, 6, 17)]
    june_18 = [row for row in series if row[0].astimezone(WARSAW).date() == date(2026, 6, 18)]
    june_19 = [row for row in series if row[0].astimezone(WARSAW).date() == date(2026, 6, 19)]
    assert len(june_17) == 1
    assert june_17[0][1] == Decimal("11.00")
    assert len(june_18) == 24
    assert june_18[0][1] != Decimal("88.00")
    assert len(june_19) == 1
    assert june_19[0][1] == Decimal("13.00")
    assert _sum_never_decreases(series)


async def test_daily_fallback_reimport_is_idempotent_and_updates_changed_daily_total(
    hass: HomeAssistant,
) -> None:
    """Second run with unchanged daily total does no write; updated daily total adjusts cleanly."""
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={date(2026, 6, 18): None, date(2026, 6, 19): None},
        daily={date(2026, 6, 18): "10.00", date(2026, 6, 19): "12.00"},
    )
    await h.sync.async_run(initial=True)

    # Identical second run: no writes.
    h.store.writes.clear()
    await h.sync.async_run()
    assert h.store.writes == []

    # Vendor updates 18 June daily total from 10.00 to 11.50: updates cleanly and shifts sums.
    h.client.daily = {date(2026, 6, 18): "11.50", date(2026, 6, 19): "12.00"}
    await h.sync.async_run()
    series = h.store.series(SID_ALL)
    assert series[0] == (datetime(2026, 6, 18, 0, tzinfo=WARSAW), Decimal("11.50"), Decimal("11.50"))
    assert series[1] == (datetime(2026, 6, 19, 0, tzinfo=WARSAW), Decimal("12.00"), Decimal("23.50"))
    assert _sum_never_decreases(series)


async def test_daily_fallback_retryable_error_does_not_advance_backfill_progress(
    hass: HomeAssistant,
) -> None:
    """If getAllInfoList fails transiently during backfill, progress does not advance."""
    h = _harness(
        hass,
        start_date="2026-06-16",
        days={date(2026, 6, 16): None},
        daily=EnergyApiError("Energy service error (code=500)", code=500),
    )

    await h.sync.async_run(initial=True)

    assert CONF_ENERGY_BACKFILL_DAY not in h.host.entry.data
    assert h.sync.status.last_error == ("api", 500)


async def test_manual_import_range_uses_daily_fallback_for_null_hourly_days(
    hass: HomeAssistant,
) -> None:
    """Service-triggered import_range falls back to daily totals for past days with null hourly."""
    h = _harness(
        hass,
        start_date="2026-06-10",
        days={date(2026, 6, 14): None, date(2026, 6, 15): None},
        daily={date(2026, 6, 14): "15.00", date(2026, 6, 15): "16.00"},
    )

    await h.sync.async_import_range(date(2026, 6, 14), date(2026, 6, 15))

    series = h.store.series(SID_ALL)
    assert series == [
        (datetime(2026, 6, 14, 0, tzinfo=WARSAW), Decimal("15.00"), Decimal("15.00")),
        (datetime(2026, 6, 15, 0, tzinfo=WARSAW), Decimal("16.00"), Decimal("31.00")),
    ]


# --- Thermal analysis (/thermal/analysis/result) fallback (#529) ----------------


def _thermal_day_payload(
    day: date,
    hours: Iterable[int],
    *,
    heat_elec: float = 1.0,
    dhw_elec: float = 0.25,
    heat_thermal: float = 3.0,
    dhw_thermal: float = 0.75,
) -> dict[str, Any]:
    return {
        "version": "v2",
        "totalPowerReport": {
            "powerReportList": [
                {
                    "periodOfTime": f"{day.isoformat()} {hour:02d}:04:15",
                    "theHeatingPower": heat_elec,
                    "theHotWaterPower": dhw_elec,
                    "theRefrigerationPower": 0.0,
                    "theNoPatternPower": 0.0,
                    "theHeatingThermal": heat_thermal,
                    "theHotWaterThermal": dhw_thermal,
                    "theRefrigerationThermal": 0.0,
                    "theNoPatternThermal": 0.0,
                }
                for hour in hours
            ]
        },
        "totalAuxiliaryRunningReport": {
            "auxiliaryRunningTimeReportList": [
                {"periodOfTime": f"{day.isoformat()} 00:04:15", "tbhElectricity": 0.5}
            ]
        },
    }


async def test_thermal_fallback_imports_totals_only_when_v3_hourly_and_daily_are_null(
    hass: HomeAssistant,
) -> None:
    """When both v3 hourly and v3 daily return null, fall back to /thermal/analysis/result totals."""
    from custom_components.iletcomfort.energy_statistics import statistic_id
    from tests.energy_sync_helpers import APPLIANCE_CODE

    # Lookback: 18, 19, 20 June (TODAY = 20 June, NOW = 12:30 UTC+2 = 10:30 UTC).
    # 18 & 19 have null v3 hourly + null v3 daily; 20 (today) has null v3 hourly.
    # Include hour 23 UTC on 19 June to verify range_end expands cleanly for Etc/GMT-1 / Warsaw!
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={
            date(2026, 6, 18): None,
            date(2026, 6, 19): None,
            date(2026, 6, 20): None,
        },
        daily=None,
        thermal={
            date(2026, 6, 18): _thermal_day_payload(date(2026, 6, 18), [0, 1]),
            date(2026, 6, 19): _thermal_day_payload(date(2026, 6, 19), [0, 23]),
            # Today (20 June): hours 0..10 UTC; NOW is 10:30 UTC, so hour 10 is incomplete and skipped!
            date(2026, 6, 20): _thermal_day_payload(date(2026, 6, 20), [0, 9, 10]),
        },
    )

    await h.sync.async_run(initial=True)

    assert h.client.thermal_days == [date(2026, 6, 18), date(2026, 6, 19), date(2026, 6, 20)]
    sid_elec_all = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.ALL)
    sid_thermal_all = statistic_id(APPLIANCE_CODE, Metric.THERMAL_ALL_PRODUCE, Category.ALL)
    sid_elec_heat = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.HEAT)
    sid_elec_dhw = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.DHW)
    sid_elec_tbh = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.TBH)

    # Only ALL electricity and ALL thermal are written (no per-category series).
    assert h.store.series(sid_elec_heat) == []
    assert h.store.series(sid_elec_dhw) == []
    assert h.store.series(sid_elec_tbh) == []

    elec = h.store.series(sid_elec_all)
    assert [s for s, _, _ in elec] == [
        datetime(2026, 6, 18, 0, tzinfo=UTC),
        datetime(2026, 6, 18, 1, tzinfo=UTC),
        datetime(2026, 6, 19, 0, tzinfo=UTC),
        datetime(2026, 6, 19, 23, tzinfo=UTC),
        datetime(2026, 6, 20, 0, tzinfo=UTC),
        datetime(2026, 6, 20, 9, tzinfo=UTC),
    ]
    assert all(state == Decimal("1.25") for _, state, _ in elec)
    assert _sum_never_decreases(elec)

    thermal = h.store.series(sid_thermal_all)
    assert len(thermal) == 6
    assert all(state == Decimal("3.75") for _, state, _ in thermal)
    assert _sum_never_decreases(thermal)

    assert h.sync.status.last_error is None
    assert h.sync.status.thermal_fallback_days == 3
    diag = energy_sync.diagnostics_block(h.sync, h.host.entry)["counts"]
    assert diag["thermal_fallback_days"] == 3


async def test_thermal_fallback_is_not_called_when_v3_hourly_or_daily_succeeds(
    hass: HomeAssistant,
) -> None:
    """Healthy v3 hourly or daily responses never trigger /thermal/analysis/result."""
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={date(2026, 6, 18): None},
        daily={date(2026, 6, 18): "10.00"},
        thermal={date(2026, 6, 18): _thermal_day_payload(date(2026, 6, 18), [0, 1])},
    )

    await h.sync.async_run(initial=True)

    assert h.client.thermal_days == []

    assert h.sync.status.thermal_fallback_days == 0
    assert "thermal_fallback_days" not in energy_sync.diagnostics_block(h.sync, h.host.entry)["counts"]


async def test_thermal_fallback_error_is_best_effort_and_never_fails_sync(
    hass: HomeAssistant,
) -> None:
    """If /thermal/analysis/result fails (network/HTTP), sync still succeeds cleanly."""
    from custom_components.iletcomfort.energy_cloud import EnergyTransportError

    h = _harness(
        hass,
        start_date="2026-06-17",
        days={date(2026, 6, 17): None},
        daily=None,
        thermal=EnergyTransportError("thermal endpoint unreachable"),
    )

    await h.sync.async_run(initial=True)

    assert h.client.thermal_days == [date(2026, 6, 17)]
    assert h.sync.status.last_error is None
    assert h.host.entry.data[CONF_ENERGY_BACKFILL_DAY] == "2026-06-17"
    assert h.sync.status.thermal_fallback_days == 0


async def test_thermal_fallback_reimport_is_idempotent_and_handles_hour_23_on_last_day(
    hass: HomeAssistant,
) -> None:
    """Repeated runs with identical thermal data perform zero writes; hour 23 on last day works."""
    h = _harness(
        hass,
        start_date="2026-06-10",
        days={date(2026, 6, 15): None},
        daily=None,
        thermal={date(2026, 6, 15): _thermal_day_payload(date(2026, 6, 15), [0, 23])},
    )

    await h.sync.async_import_range(date(2026, 6, 15), date(2026, 6, 15))
    assert len(h.store.series(SID_ALL)) == 2
    assert h.store.series(SID_ALL)[-1][0] == datetime(2026, 6, 15, 23, tzinfo=UTC)

    h.store.writes.clear()
    await h.sync.async_import_range(date(2026, 6, 15), date(2026, 6, 15))
    assert h.store.writes == []


async def test_thermal_fallback_mixed_with_v3_deduplicates_hour_23_in_favor_of_v3(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Etc/GMT-1, day D's v3 00:00 (= D-1 23:00Z) wins over day D-1's thermal 23:00Z."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    # 19 June uses thermal fallback (including 23:00Z = 1.25 kWh);
    # 20 June has normal v3 hourly data (00:00 UTC+1 = 19 June 23:00Z = 0.01 kWh).
    h = _harness(
        hass,
        start_date="2026-06-19",
        days={date(2026, 6, 19): None},
        daily=None,
        thermal={date(2026, 6, 19): _thermal_day_payload(date(2026, 6, 19), [0, 23])},
    )

    await h.sync.async_run(initial=True)

    assert h.sync.status.last_error is None
    by_start = {s: state for s, state, _ in h.store.series(SID_ALL)}
    # 19 June 00:00Z comes from thermal (1.25); 19 June 23:00Z comes from v3 (7.00), no ValueError.
    assert by_start[datetime(2026, 6, 19, 0, tzinfo=UTC)] == Decimal("1.25")
    assert by_start[datetime(2026, 6, 19, 23, tzinfo=UTC)] == Decimal("7.00")


async def test_thermal_fallback_adjacent_missing_past_days_hour_23_does_not_collide_with_daily(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adjacent missing_past days with thermal 23:00Z never trigger daily_fallback_days or drops."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={date(2026, 6, 18): None, date(2026, 6, 19): None, date(2026, 6, 20): None},
        daily=None,
        thermal={
            date(2026, 6, 18): _thermal_day_payload(date(2026, 6, 18), [0, 23]),
            date(2026, 6, 19): _thermal_day_payload(date(2026, 6, 19), [0, 23]),
            date(2026, 6, 20): _thermal_day_payload(date(2026, 6, 20), [0]),
        },
    )

    await h.sync.async_run(initial=True)

    assert h.sync.status.daily_fallback_days == 0
    assert h.sync.status.thermal_fallback_days == 3
    starts = [s for s, _, _ in h.store.series(SID_ALL)]
    assert datetime(2026, 6, 18, 23, tzinfo=UTC) in starts
    assert datetime(2026, 6, 19, 23, tzinfo=UTC) in starts

    # Re-import must preserve 18 June 23:00Z and perform zero writes.
    h.store.writes.clear()
    await h.sync.async_run()
    assert h.store.writes == []
    assert datetime(2026, 6, 18, 23, tzinfo=UTC) in [s for s, _, _ in h.store.series(SID_ALL)]


async def test_thermal_fallback_does_not_overwrite_existing_v3_hourly_rows(
    hass: HomeAssistant,
) -> None:
    """If v3 hourly later turns null for a day already stored from v3, thermal never overwrites it."""
    h = _harness(hass, start_date="2026-06-18")
    await h.sync.async_run(initial=True)
    before = {s: state for s, state, _ in h.store.series(SID_ALL)}

    h.client.days[date(2026, 6, 19)] = None
    h.client.daily = None
    h.client.thermal = {
        date(2026, 6, 19): _thermal_day_payload(date(2026, 6, 19), range(24), heat_elec=9.99)
    }
    h.store.writes.clear()

    await h.sync.async_run()

    after = {s: state for s, state, _ in h.store.series(SID_ALL)}
    assert after == before
    assert h.store.writes == []
    assert h.sync.status.thermal_fallback_days == 0


async def test_thermal_fallback_skips_clients_without_support_or_method(
    hass: HomeAssistant,
) -> None:
    """Clients with supports_thermal_analysis=False or no method incur zero sleep or request bumps."""
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={date(2026, 6, 18): None},
        daily=None,
    )
    h.client.supports_thermal_analysis = False  # type: ignore[attr-defined]

    await h.sync.async_run(initial=True)

    assert h.client.thermal_days == []

    assert h.sync.status.last_error is None
    # Calls: start + 3 hourly + 1 daily = 5 (no thermal call)
    assert h.sync.status.requests == 5


async def test_thermal_fallback_skips_today_before_first_utc_hour_completes(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Between 23:00Z and 01:00Z, today has no complete UTC hour yet so thermal is not queried."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={date(2026, 6, 20): None},
        daily=None,
        thermal={date(2026, 6, 20): _thermal_day_payload(date(2026, 6, 20), [0])},
    )
    # 00:30 UTC on 20 June (= 01:30 UTC+1, so today is 20 June, but 00:00Z..01:00Z is not done).
    h.now = datetime(2026, 6, 20, 0, 30, tzinfo=UTC)

    await h.sync.async_run(initial=True)

    assert h.client.thermal_days == []


# --- COP mean statistics (#563) -------------------------------------------------


async def test_cop_backfill_omits_idle_hours_and_is_idempotent(hass: HomeAssistant) -> None:
    """COP imports positive hourly values as ARITHMETIC mean, omits 0.00, and skips unchanged reruns."""
    cop_sid = statistic_id(APPLIANCE_CODE, Metric.COP, Category.ALL)
    h = _harness(
        hass,
        start_date="2026-06-19",
        days={
            date(2026, 6, 19): hourly_data(
                date(2026, 6, 19),
                cop_value=lambda _day, hour: "0.00" if hour % 2 == 0 else "3.45",
            ),
            date(2026, 6, 20): hourly_data(
                date(2026, 6, 20),
                cop_value=lambda _day, hour: "0.00" if hour == 0 else "4.10",
            ),
        },
    )

    await h.sync.async_run(initial=True)

    series = h.store.mean_series(cop_sid)
    assert series
    # Every stored COP row is strictly positive (idle 0.00 hours omitted).
    assert all(mean > 0 for _, mean in series)
    # 19 June has 12 odd hours; 20 June has complete hours before NOW (12:30 local -> hours 1..11 = 11 hours).
    assert len(series) == 12 + 11
    assert h.store.adjusts == []

    # Second run with identical data writes nothing.
    h.store.writes.clear()
    await h.sync.async_run()
    assert h.store.writes == []


async def test_cop_daily_fallback_preserves_existing_hourly_rows(hass: HomeAssistant) -> None:
    """Two-pass check: daily COP fallback fills missing days but never overwrites stored hourly COP."""
    from tests.energy_sync_helpers import daily_data

    cop_sid = statistic_id(APPLIANCE_CODE, Metric.COP, Category.ALL)
    day_missing = date(2026, 6, 18)
    day_hourly = date(2026, 6, 19)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={
            day_missing: None,
            day_hourly: hourly_data(
                day_hourly,
                cop_value=lambda _d, hour: "3.60" if hour in (1, 2) else "0.00",
            ),
            date(2026, 6, 20): hourly_data(date(2026, 6, 20)),
        },
        daily=lambda _start, _end: daily_data(
            [day_missing, day_hourly],
            cop_value=lambda d: "3.15" if d == day_missing else "9.99",
        ),
    )

    # Pass 1: stores daily COP for day_missing and hourly COP (hours 1, 2) for day_hourly.
    await h.sync.async_run(initial=True)

    # Pass 2: hourly endpoint drops day_hourly (returns None), triggering daily fallback
    # for day_hourly — the guard must preserve existing hourly COP and refuse 9.99 at midnight.
    h.client.days[day_hourly] = None
    await h.sync.async_run()

    by_start = dict(h.store.mean_series(cop_sid))
    midnight_missing = datetime(2026, 6, 18, 0, tzinfo=WARSAW).astimezone(UTC)
    midnight_hourly = datetime(2026, 6, 19, 0, tzinfo=WARSAW).astimezone(UTC)
    hour1_hourly = datetime(2026, 6, 19, 1, tzinfo=WARSAW).astimezone(UTC)
    assert by_start[midnight_missing] == Decimal("3.15")
    assert by_start[hour1_hourly] == Decimal("3.60")
    assert midnight_hourly not in by_start
    assert Decimal("9.99") not in by_start.values()


async def test_cop_thermal_fallback_never_fabricates_cop_rows(hass: HomeAssistant) -> None:
    """/thermal/analysis/result carries only electricity, so it emits zero COP rows (P2)."""
    cop_sid = statistic_id(APPLIANCE_CODE, Metric.COP, Category.ALL)
    day = date(2026, 6, 18)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={day: None, date(2026, 6, 19): None, date(2026, 6, 20): None},
        daily=None,
        thermal={day: _thermal_day_payload(day, [0, 1])},
    )

    await h.sync.async_run(initial=True)

    assert h.store.mean_series(cop_sid) == []


# --- Fallback rows after the v3 data recovers (#577) --------------------------------

_D18 = date(2026, 6, 18)
_D19 = date(2026, 6, 19)
_SID_HEAT = statistic_id(APPLIANCE_CODE, Metric.ELECTRICITY, Category.HEAT)
_SID_THERMAL_ALL = statistic_id(APPLIANCE_CODE, Metric.THERMAL_ALL_PRODUCE, Category.ALL)


def _day_rows(h: Harness, sid: str, day: date) -> dict[datetime, Decimal]:
    tz = energy_sync.CANDIDATE_RULE_FIXED_UTC1.tz
    return {
        start: state
        for start, state, _ in h.store.series(sid)
        if start.astimezone(tz).date() == day
    }


def _day_total(h: Harness, sid: str, day: date) -> Decimal:
    return sum(_day_rows(h, sid, day).values(), Decimal(0))


def _assert_sums_continuous(h: Harness, sid: str) -> None:
    running = Decimal(0)
    for _, state, total in h.store.series(sid):
        running += state
        assert total == running


async def _outage_with_thermal_rows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hours: Iterable[int] = range(23)
) -> Harness:
    """19 June has only thermal-analysis rows (1 kWh/h); 18 and 20 June have v3 data."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={_D19: None},
        daily=None,
        thermal={
            _D19: _thermal_day_payload(
                _D19, hours, heat_elec=1.0, dhw_elec=0.0, heat_thermal=1.0, dhw_thermal=0.0
            )
        },
    )
    await h.sync.async_run(initial=True)
    assert _day_rows(h, SID_ALL, _D19)
    assert not _day_rows(h, _SID_HEAT, _D19)
    return h


@pytest.mark.parametrize("omitted", ["missing", "negative"])
async def test_recovered_v3_hourly_removes_fallback_rows_from_the_total(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, omitted: str
) -> None:
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    if omitted == "missing":
        h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "2", hours=range(12, 24))
    else:
        h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "2" if x >= 12 else "-1")

    await h.sync.async_run()

    for sid in (SID_ALL, _SID_THERMAL_ALL, _SID_HEAT):
        assert _day_total(h, sid, _D19) == Decimal("24")
        _assert_sums_continuous(h, sid)

    h.store.writes.clear()
    await h.sync.async_run()
    assert h.store.writes == []


async def test_recovered_v3_daily_replaces_fallback_rows_in_the_total(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    h.client.daily = {_D19: "24"}

    await h.sync.async_run()

    for sid in (SID_ALL, _SID_THERMAL_ALL, _SID_HEAT):
        assert _day_total(h, sid, _D19) == Decimal("24")
        _assert_sums_continuous(h, sid)

    h.store.writes.clear()
    await h.sync.async_run()
    assert h.store.writes == []


async def test_reimport_repairs_total_when_siblings_already_have_the_daily_row(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A day stored by 0.71.0: thermal rows in ``all`` and daily rows in the categories."""
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    midnight = datetime(2026, 6, 18, 23, tzinfo=UTC)
    for metric, category in IMPORTED_STATISTICS:
        if category is not Category.ALL and metric is not Metric.COP:
            table = h.store.rows[statistic_id(APPLIANCE_CODE, metric, category)]
            before = max(s for s in table if s < midnight)
            table[midnight] = (Decimal(24), table[before][1] + 24)
            for start in [s for s in table if s > midnight]:
                table[start] = (table[start][0], table[start][1] + 24)
    h.client.daily = {_D19: "24"}

    await h.sync.async_import_range(_D19, _D19)

    assert _day_total(h, SID_ALL, _D19) == Decimal("24")
    _assert_sums_continuous(h, SID_ALL)


async def test_recovered_v3_hourly_removes_the_daily_total_at_midnight(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18", days={_D19: None}, daily={_D19: "23"})
    await h.sync.async_run(initial=True)
    assert _day_total(h, SID_ALL, _D19) == Decimal("23")

    h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "1", hours=range(1, 24))
    await h.sync.async_run()

    for sid in (SID_ALL, _SID_HEAT):
        assert _day_total(h, sid, _D19) == Decimal("23")
        _assert_sums_continuous(h, sid)


@pytest.mark.parametrize("day", [_D19, TODAY])
async def test_partial_v3_response_keeps_stored_v3_rows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, day: date
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18")
    await h.sync.async_run(initial=True)
    before = h.store.series(SID_ALL)

    h.client.days[day] = hourly_data(day, hours=range(6, 9))
    await h.sync.async_run()

    assert h.store.series(SID_ALL) == before


async def test_daily_total_does_not_replace_a_day_with_some_v3_hourly_rows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "2", hours=range(12, 24))
    await h.sync.async_run()
    before = h.store.series(SID_ALL)

    h.client.days[_D19] = None
    h.client.daily = {_D19: "99"}
    await h.sync.async_run()

    assert h.store.series(SID_ALL) == before


async def test_v3_without_categories_keeps_the_fallback_rows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without category data, a fallback row cannot be told from a v3 row: keep it."""
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    data = hourly_data(_D19, value=lambda d, x: "2", hours=range(12, 24))
    data["electricityInfoDTOS"] = data["electricityInfoDTOS"][:1]
    h.client.days[_D19] = data

    await h.sync.async_run()

    rows = _day_rows(h, SID_ALL, _D19)
    assert rows[datetime(2026, 6, 19, 0, tzinfo=UTC)] == Decimal("1")


async def test_recovered_today_keeps_fallback_hours_after_the_last_v3_hour(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest v3 hours arrive late, so they are not yet known to be absent."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={TODAY: None},
        thermal={TODAY: _thermal_day_payload(TODAY, range(10), heat_elec=1.0, dhw_elec=0.0)},
    )
    await h.sync.async_run(initial=True)
    h.client.days[TODAY] = hourly_data(TODAY, value=lambda d, x: "2", hours=range(4, 8))

    await h.sync.async_run()

    rows = _day_rows(h, SID_ALL, TODAY)
    assert rows[datetime(2026, 6, 20, 1, tzinfo=UTC)] == 0  # before the v3 hours
    assert rows[datetime(2026, 6, 20, 5, tzinfo=UTC)] == 2  # v3
    assert rows[datetime(2026, 6, 20, 8, tzinfo=UTC)] == 1  # after the last v3 hour


async def test_thermal_hour_23_is_not_added_to_a_v3_day_without_midnight(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """23:00Z of day D is 00:00 of D+1 (UTC+1), and v3 supplies D+1."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(
        hass,
        start_date="2026-06-18",
        days={_D18: None, _D19: hourly_data(_D19, value=lambda d, x: "1", hours=range(1, 24))},
        thermal={_D18: _thermal_day_payload(_D18, range(24))},
    )

    await h.sync.async_run(initial=True)

    assert _day_total(h, SID_ALL, _D19) == Decimal("23")
    assert _day_total(h, SID_ALL, _D18) == Decimal("28.75")
    _assert_sums_continuous(h, SID_ALL)


_V3_WITHOUT_MIDNIGHT = hourly_data(_D19, value=lambda d, x: "1", hours=range(1, 24))


@pytest.mark.parametrize("previous_day_hour_23", [False, True])
async def test_thermal_then_daily_then_hourly_does_not_count_the_day_two_times(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, previous_day_hour_23: bool
) -> None:
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    midnight = datetime(2026, 6, 18, 23, tzinfo=UTC)
    if previous_day_hour_23:
        # Stored by 0.71.0: 23:00Z of the day before is in ``all``, and the
        # categories have only the daily row.
        await h.store.async_write(
            {"statistic_id": SID_ALL},
            [RowPlan(midnight, Decimal(1), h.store.rows[SID_ALL][midnight - HOUR][1] + 1)],
            midnight + HOUR,
            Decimal(1),
        )
        heat = h.store.rows[_SID_HEAT]
        await h.store.async_write(
            {"statistic_id": _SID_HEAT},
            [RowPlan(midnight, Decimal(23), heat[midnight - HOUR][1] + 23)],
            midnight + HOUR,
            Decimal(23),
        )
    else:
        h.client.daily = {_D19: "23"}
        await h.sync.async_run()
        assert _day_total(h, SID_ALL, _D19) == Decimal("23")

    h.client.days[_D19] = _V3_WITHOUT_MIDNIGHT
    for _ in range(2):
        await h.sync.async_run()
        for sid in (SID_ALL, _SID_HEAT):
            assert _day_total(h, sid, _D19) == Decimal("23")
            _assert_sums_continuous(h, sid)


async def test_thermal_rows_are_not_added_to_a_stored_daily_total(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18", days={_D19: None}, daily={_D19: "23"})
    await h.sync.async_run(initial=True)

    h.client.daily = None
    h.client.thermal = {_D19: _thermal_day_payload(_D19, range(23), heat_elec=1.0, dhw_elec=0.0)}
    await h.sync.async_run()

    for sid in (SID_ALL, _SID_THERMAL_ALL):
        assert _day_total(h, sid, _D19) == Decimal("23")
        _assert_sums_continuous(h, sid)
    assert h.sync.status.thermal_fallback_days == 0


@pytest.mark.parametrize("source", ["hourly", "daily"])
async def test_zero_v3_data_does_not_erase_the_thermal_rows(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """A v3 response with only zeros is not evidence that the day is supplied."""
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    if source == "hourly":
        h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "0", hours=[12])
    else:
        h.client.daily = {_D19: "0"}

    await h.sync.async_run()

    # A supplied hour is always written, so the one hourly 0 replaces 1 kWh.
    assert _day_total(h, SID_ALL, _D19) == Decimal("22" if source == "hourly" else "23")
    _assert_sums_continuous(h, SID_ALL)


async def test_zero_v3_hours_do_not_erase_the_daily_total(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18", days={_D19: None}, daily={_D19: "23"})
    await h.sync.async_run(initial=True)
    h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "0", hours=range(1, 24))

    await h.sync.async_run()

    for sid in (SID_ALL, _SID_HEAT):
        assert _day_total(h, sid, _D19) == Decimal("23")
        _assert_sums_continuous(h, sid)


async def test_partial_v3_keeps_a_real_midnight_hour_with_sparse_categories(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hot water has only 00:00 and heating has the other hours: 00:00 is a v3 hour."""
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    data = hourly_data(_D19, value=lambda d, x: "1")
    for series in data["electricityInfoDTOS"]:
        rows = series["electricityInfoListDTOS"]
        if series["type"] == "dhw":
            series["electricityInfoListDTOS"] = rows[:1]
        elif series["type"] != "all":
            series["electricityInfoListDTOS"] = rows[1:]
    h = _harness(hass, start_date="2026-06-18", days={_D19: data})
    await h.sync.async_run(initial=True)

    h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "1", hours=range(6, 10))
    await h.sync.async_run()

    assert _day_total(h, SID_ALL, _D19) == Decimal("24")


async def test_only_one_metric_recovers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    data = hourly_data(_D19, value=lambda d, x: "2", hours=range(12, 24))
    h.client.days[_D19] = {**data, "energyInfoListDTOS": []}
    await h.sync.async_run()
    assert _day_total(h, SID_ALL, _D19) == Decimal("24")
    assert _day_total(h, _SID_THERMAL_ALL, _D19) == Decimal("23")

    h.client.days[_D19] = data
    await h.sync.async_run()
    assert _day_total(h, _SID_THERMAL_ALL, _D19) == Decimal("24")


async def test_changed_daily_total_updates_after_a_thermal_recovery(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _outage_with_thermal_rows(hass, monkeypatch)
    for total in ("23", "25"):
        h.client.daily = {_D19: total}
        await h.sync.async_run()
        assert _day_total(h, SID_ALL, _D19) == Decimal(total)
        _assert_sums_continuous(h, SID_ALL)


@pytest.mark.parametrize("zero_hours", [range(1, 24), [8]])
async def test_zero_hours_do_not_hide_the_daily_total_from_later_v3_data(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, zero_hours: Iterable[int]
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18", days={_D19: None}, daily={_D19: "23"})
    await h.sync.async_run(initial=True)
    h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "0", hours=zero_hours)
    await h.sync.async_run()

    h.client.days[_D19] = _V3_WITHOUT_MIDNIGHT
    for _ in range(2):
        await h.sync.async_run()
        for sid in (SID_ALL, _SID_HEAT, _SID_THERMAL_ALL):
            assert _day_total(h, sid, _D19) == Decimal("23")
            _assert_sums_continuous(h, sid)


async def test_zero_hour_does_not_let_thermal_rows_add_to_the_daily_total(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18", days={_D19: None}, daily={_D19: "23"})
    await h.sync.async_run(initial=True)
    h.client.days[_D19] = hourly_data(_D19, value=lambda d, x: "0", hours=[12])
    await h.sync.async_run()

    h.client.days[_D19] = None
    h.client.daily = None
    h.client.thermal = {_D19: _thermal_day_payload(_D19, range(23), heat_elec=1.0, dhw_elec=0.0)}
    await h.sync.async_run()

    assert _day_total(h, SID_ALL, _D19) == Decimal("23")
    _assert_sums_continuous(h, SID_ALL)


async def test_total_recovers_after_the_categories(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(energy_sync, "LABEL_TIME_RULE", energy_sync.CANDIDATE_RULE_FIXED_UTC1)
    h = _harness(hass, start_date="2026-06-18", days={_D19: None}, daily={_D19: "23"})
    await h.sync.async_run(initial=True)
    electricity = [e for e in _V3_WITHOUT_MIDNIGHT["electricityInfoDTOS"] if e["type"] != "all"]
    h.client.days[_D19] = {**_V3_WITHOUT_MIDNIGHT, "electricityInfoDTOS": electricity}
    await h.sync.async_run()
    h.client.days[_D19] = _V3_WITHOUT_MIDNIGHT
    await h.sync.async_run()

    for sid in (SID_ALL, _SID_HEAT):
        assert _day_total(h, sid, _D19) == Decimal("23")

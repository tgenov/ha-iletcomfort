"""Pure unit tests for framework-independent energy sync policy (#500)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from custom_components.iletcomfort.const import (
    CONF_ENERGY_BACKFILL_DAY,
    CONF_ENERGY_BACKFILL_FAILURES,
    CONF_ENERGY_BACKFILL_SKIPPED,
)
from custom_components.iletcomfort.dollin_protocol import ApiError
from custom_components.iletcomfort.energy_cloud import (
    EnergyApiError,
    EnergyAuthError,
    EnergyRegionError,
    EnergyResponseError,
    EnergySignatureError,
    EnergyTokenMissingError,
    EnergyTransportError,
)
from custom_components.iletcomfort.energy_policy import (
    MAX_BACKFILL_DAYS,
    advance_progress,
    backfill_bounds,
    classify_core_error,
    clear_progress,
    is_retryable_energy_error,
    lookback_days,
    next_day_failure,
)
from custom_components.iletcomfort.energy_statistics import RowPlan
from custom_components.iletcomfort.energy_store import StoredRange
from custom_components.iletcomfort.session import AuthError


def test_lookback_days_returns_three_days_ending_today() -> None:
    assert lookback_days(date(2026, 6, 20)) == [
        date(2026, 6, 18),
        date(2026, 6, 19),
        date(2026, 6, 20),
    ]


def test_backfill_bounds_handles_start_resume_cap_and_caught_up() -> None:
    today = date(2026, 6, 20)
    # Initial run from start_day stops before the 3-day lookback window (2026-06-17).
    assert backfill_bounds(None, date(2026, 6, 10), today) == (
        date(2026, 6, 10),
        date(2026, 6, 17),
    )
    # Missing start_day when done is None -> nothing to backfill.
    assert backfill_bounds(None, None, today) is None
    # Resuming after 2026-06-15 -> 2026-06-16..2026-06-17.
    assert backfill_bounds(date(2026, 6, 15), None, today) == (
        date(2026, 6, 16),
        date(2026, 6, 17),
    )
    # Already caught up -> None.
    assert backfill_bounds(date(2026, 6, 17), None, today) is None
    # Ancient start date is clamped to MAX_BACKFILL_DAYS before today.
    first, end = backfill_bounds(None, date(2000, 1, 1), today) or (date.min, date.min)
    assert (today - first).days == MAX_BACKFILL_DAYS
    assert end == date(2026, 6, 17)


def test_progress_transitions_and_clear() -> None:
    day = date(2026, 6, 15)
    c1, d1 = next_day_failure({"other": 1}, day)
    assert c1 == 1
    assert d1[CONF_ENERGY_BACKFILL_FAILURES] == {"day": "2026-06-15", "count": 1}

    c2, d2 = next_day_failure(d1, day)
    assert c2 == 2
    assert d2[CONF_ENERGY_BACKFILL_FAILURES] == {"day": "2026-06-15", "count": 2}

    # A different day resets the counter to 1.
    c3, d3 = next_day_failure(d2, date(2026, 6, 16))
    assert c3 == 1
    assert d3[CONF_ENERGY_BACKFILL_FAILURES] == {"day": "2026-06-16", "count": 1}

    # Advancing progress clears failures and optionally increments skipped count.
    adv = advance_progress(d2, day, skipped=True)
    assert CONF_ENERGY_BACKFILL_FAILURES not in adv
    assert adv[CONF_ENERGY_BACKFILL_DAY] == "2026-06-15"
    assert adv[CONF_ENERGY_BACKFILL_SKIPPED] == 1

    # Clearing progress returns None when nothing to clear, else strips progress keys.
    assert clear_progress({"other": 1}) is None
    assert clear_progress(adv) == {"other": 1}


@pytest.mark.parametrize(
    ("err", "retryable", "classified"),
    [
        (EnergyTransportError("down"), True, ("transport", None)),
        (EnergyResponseError("502", http_status=502), True, ("response", None)),
        (EnergyResponseError("400", http_status=400), False, ("response", None)),
        (EnergyApiError("500", code=500), True, ("api", 500)),
        (EnergyApiError("400", code=400), False, ("api", 400)),
        (EnergyAuthError("14005", code=14005), False, ("auth", 14005)),
        (EnergySignatureError("3014", code=3014), False, ("api", 3014)),
        (EnergyRegionError("3114016", code=3114016), False, ("api", 3114016)),
        (EnergyTokenMissingError("3010", code=3010), False, ("token_missing", 3010)),
        (AuthError("login"), False, ("auth", None)),
        (ApiError("dollin"), False, ("api", None)),
        (ApiError("dollin", code=1214), False, ("api", 1214)),
        (ValueError("bad"), False, ("plan", None)),
        (TimeoutError("slow"), False, ("transport", None)),
    ],
)
def test_error_retry_and_classification_policy(
    err: Exception, retryable: bool, classified: tuple[str, int | None]
) -> None:
    assert is_retryable_energy_error(err) is retryable
    assert classify_core_error(err) == classified


def test_stored_range_matches_elides_noop_writes() -> None:
    ts = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    row = RowPlan(ts, Decimal("1.5"), Decimal("10.5"))
    stored = StoredRange(baseline=None, inside=(row,), first_after=None)
    assert stored.matches([RowPlan(ts, Decimal("1.5"), Decimal("10.5"))]) is True
    assert stored.matches([RowPlan(ts, Decimal("1.6"), Decimal("10.6"))]) is False
    assert stored.matches([]) is False

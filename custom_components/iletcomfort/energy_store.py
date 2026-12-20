"""Home Assistant Recorder persistence adapter for energy-history statistics (#278, #432).

This module isolates the recorder boundary from the orchestration logic in
``energy_sync.py``. Reads run in the recorder executor; writes queue external
statistics and optional post-range adjustments, then wait on a
``SynchronizeTask`` barrier and read back the latest written row before
returning.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .energy_statistics import UNIT_KWH, Baseline, MeanRowPlan, RowPlan

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticMetaData

#: Longest wait for the recorder to commit one write.
RECORDER_TIMEOUT_SECONDS: Final = 300.0

_HOUR = timedelta(hours=1)


def _same_rows(new: Sequence[RowPlan], stored: Sequence[RowPlan]) -> bool:
    if len(new) != len(stored):
        return False
    return all(
        a.start == b.start
        and abs(float(a.state) - float(b.state)) < 1e-9
        and abs(float(a.sum) - float(b.sum)) < 1e-9
        for a, b in zip(new, stored, strict=True)
    )


@dataclass(frozen=True, slots=True)
class StoredRange:
    """The stored rows that a re-import of ``[range_start, range_end)`` needs.

    ``baseline`` is the ``sum`` before the range (None when no row is before
    it), ``inside`` the stored rows in the range, and ``first_after`` the
    first stored row after it. Values are not in the ``repr``.
    """

    baseline: Baseline | None
    inside: tuple[RowPlan, ...]
    first_after: RowPlan | None

    def matches(self, rows: Sequence[RowPlan]) -> bool:
        """Return True when ``rows`` are identical to the already-stored ``inside`` rows."""
        return _same_rows(rows, self.inside)


class StatisticsStore(Protocol):
    """Reads and writes the rows of one external statistic."""

    async def async_read(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> StoredRange:
        """Return the stored rows around ``[range_start, range_end)``."""

    async def async_write(
        self,
        metadata: StatisticMetaData,
        rows: Sequence[RowPlan],
        adjust_from: datetime | None,
        delta: Decimal,
    ) -> None:
        """Write ``rows``, add ``delta`` to every row from ``adjust_from``, and wait."""

    async def async_read_mean(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> tuple[MeanRowPlan, ...]:
        """Return stored mean rows in ``[range_start, range_end)`` (#563)."""

    async def async_write_mean(
        self,
        metadata: StatisticMetaData,
        rows: Sequence[MeanRowPlan],
    ) -> None:
        """Write mean ``rows`` and wait for commit (#563)."""


class StatisticsNotStoredError(HomeAssistantError):
    """The rows of a write are not in the database after the commit."""


class RecorderTimeoutError(HomeAssistantError):
    """The recorder did not commit a write in ``RECORDER_TIMEOUT_SECONDS``."""


def _row_from_recorder(row: Mapping[str, Any]) -> RowPlan:
    state, row_sum = row.get("state"), row.get("sum")
    if state is None or row_sum is None:
        raise ValueError("a stored statistics row has no state or sum")
    return RowPlan(
        datetime.fromtimestamp(row["start"], UTC),
        Decimal(repr(float(state))),
        Decimal(repr(float(row_sum))),
    )


def _mean_row_from_recorder(row: Mapping[str, Any]) -> MeanRowPlan:
    mean = row.get("mean")
    if mean is None:
        raise ValueError("a stored mean statistics row has no mean")
    return MeanRowPlan(
        datetime.fromtimestamp(row["start"], UTC),
        Decimal(repr(float(mean))),
    )


class RecorderStatisticsStore:
    """The statistics store of the Home Assistant recorder.

    The reads run in the recorder executor. ``async_write`` waits until the
    recorder has committed the write, so that the next read sees it and the
    backfill progress is saved only after the rows are in the database.
    """

    _DURING_TYPES: Final[
        set[Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]]
    ] = {"state", "sum"}
    _LAST_TYPES: Final[
        set[Literal["last_reset", "max", "mean", "min", "state", "sum"]]
    ] = {"state", "sum"}
    _MEAN_TYPES: Final[
        set[Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]]
    ] = {"mean"}

    def __init__(self, hass: HomeAssistant, *, timeout: float = RECORDER_TIMEOUT_SECONDS) -> None:
        self._hass = hass
        self._timeout = timeout

    async def async_read(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> StoredRange:
        from homeassistant.helpers.recorder import get_instance

        result: StoredRange = await get_instance(self._hass).async_add_executor_job(
            self._read, statistic_id, range_start, range_end,
        )
        return result

    def _during(
        self, statistic_id: str, start: datetime, end: datetime | None,
    ) -> list[RowPlan]:
        from homeassistant.components.recorder.statistics import statistics_during_period

        rows = statistics_during_period(
            self._hass, start, end, {statistic_id}, "hour", None, self._DURING_TYPES,
        )
        return [_row_from_recorder(row) for row in rows.get(statistic_id, [])]

    def _read(self, statistic_id: str, range_start: datetime, range_end: datetime) -> StoredRange:
        from homeassistant.components.recorder.statistics import get_last_statistics

        last = get_last_statistics(
            self._hass, 1, statistic_id, False, self._LAST_TYPES,
        ).get(statistic_id, [])
        if not last:
            return StoredRange(None, (), None)
        newest = _row_from_recorder(last[0])
        if newest.start < range_start:
            # The common case for a backfill: the range comes after every row.
            return StoredRange(Baseline(newest.start, newest.sum), (), None)
        inside = tuple(self._during(statistic_id, range_start, range_end))
        first_after: RowPlan | None = None
        if newest.start >= range_end:
            later = self._during(statistic_id, range_end, range_end + timedelta(days=31))
            if not later:
                later = self._during(statistic_id, range_end, None)
            first_after = later[0] if later else None
        anchor = inside[0] if inside else first_after
        if anchor is None:  # pragma: no cover - newest is at or after range_start
            raise ValueError("stored statistics changed during the read")
        # The recorder has no "last row before a time" query. The sum before
        # the range is the sum of the first stored row at or after the range
        # start, minus its own state.
        return StoredRange(
            Baseline(range_start - _HOUR, anchor.sum - anchor.state), inside, first_after,
        )

    async def async_write(
        self,
        metadata: StatisticMetaData,
        rows: Sequence[RowPlan],
        adjust_from: datetime | None,
        delta: Decimal,
    ) -> None:
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )
        from homeassistant.helpers.recorder import get_instance

        data = [row.as_statistic_data() for row in rows]
        if data:
            async_add_external_statistics(self._hass, metadata, data)
        from homeassistant.components.recorder.tasks import SynchronizeTask

        instance = get_instance(self._hass)
        if adjust_from is not None:
            instance.async_adjust_statistics(
                metadata["statistic_id"], adjust_from, float(delta), UNIT_KWH,
            )
        # Do not use ``instance.async_block_till_done()``: it returns at once
        # when the queue is empty, and the recorder thread can have taken the
        # import task from the queue but not finished it. The queue is FIFO
        # and has one worker, so this task completes after the import and the
        # adjust tasks above.
        done: asyncio.Future[None] = self._hass.loop.create_future()
        instance.queue_task(SynchronizeTask(done))
        try:
            async with asyncio.timeout(self._timeout):
                await done
        except TimeoutError:
            raise RecorderTimeoutError(
                "The recorder did not commit the energy statistics in time"
            ) from None
        if rows:
            # Read the last row back before the caller saves any progress.
            last = max(rows, key=lambda row: row.start)
            stored = await instance.async_add_executor_job(
                self._stored_row, metadata["statistic_id"], last.start,
            )
            if stored is None or abs(float(stored.sum) - float(last.sum)) > 1e-6:
                raise StatisticsNotStoredError(
                    "The energy statistics are not in the database after the commit"
                )

    def _stored_row(self, statistic_id: str, start: datetime) -> RowPlan | None:
        rows = self._during(statistic_id, start, start + _HOUR)
        return rows[0] if rows else None

    async def async_read_mean(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> tuple[MeanRowPlan, ...]:
        from homeassistant.helpers.recorder import get_instance

        result: tuple[MeanRowPlan, ...] = await get_instance(self._hass).async_add_executor_job(
            self._during_mean, statistic_id, range_start, range_end,
        )
        return result

    def _during_mean(
        self, statistic_id: str, start: datetime, end: datetime | None,
    ) -> tuple[MeanRowPlan, ...]:
        from homeassistant.components.recorder.statistics import statistics_during_period

        rows = statistics_during_period(
            self._hass, start, end, {statistic_id}, "hour", None, self._MEAN_TYPES,
        )
        return tuple(_mean_row_from_recorder(row) for row in rows.get(statistic_id, []))

    async def async_write_mean(
        self,
        metadata: StatisticMetaData,
        rows: Sequence[MeanRowPlan],
    ) -> None:
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )
        from homeassistant.components.recorder.tasks import SynchronizeTask
        from homeassistant.helpers.recorder import get_instance

        data = [row.as_statistic_data() for row in rows]
        if not data:
            return
        async_add_external_statistics(self._hass, metadata, data)
        instance = get_instance(self._hass)
        done: asyncio.Future[None] = self._hass.loop.create_future()
        instance.queue_task(SynchronizeTask(done))
        try:
            async with asyncio.timeout(self._timeout):
                await done
        except TimeoutError:
            raise RecorderTimeoutError(
                "The recorder did not commit the energy statistics in time"
            ) from None
        last = max(rows, key=lambda row: row.start)
        stored = await instance.async_add_executor_job(
            self._stored_mean_row, metadata["statistic_id"], last.start,
        )
        if stored is None or abs(float(stored.mean) - float(last.mean)) > 1e-6:
            raise StatisticsNotStoredError(
                "The energy statistics are not in the database after the commit"
            )

    def _stored_mean_row(self, statistic_id: str, start: datetime) -> MeanRowPlan | None:
        rows = self._during_mean(statistic_id, start, start + _HOUR)
        return rows[0] if rows else None


__all__ = [
    "RECORDER_TIMEOUT_SECONDS",
    "RecorderStatisticsStore",
    "RecorderTimeoutError",
    "StatisticsNotStoredError",
    "StatisticsStore",
    "StoredRange",
]

"""Test doubles for the energy-history sync (#278).

The values are synthetic. The response shape is the real ``getHourInfoList``
shape (#265), the same as ``tests/fixtures/energy_history``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_ENERGY_HISTORY,
    CONF_OPERATION_MODE,
    CONF_REGION,
    DOMAIN,
    OPERATION_MODE_HA_PRIMARY,
    REGION_EU,
)
from custom_components.iletcomfort.energy_cloud import EnergyAuthError, EnergyPeriod
from custom_components.iletcomfort.energy_history import TimeRule
from custom_components.iletcomfort.energy_statistics import Baseline, MeanRowPlan, RowPlan
from custom_components.iletcomfort.energy_store import StoredRange
from custom_components.iletcomfort.session import DollinSessionManager

WARSAW = ZoneInfo("Europe/Warsaw")
RULE = TimeRule.local_start(WARSAW)
APPLIANCE_CODE = "1990123456789"
SERIAL = "SECRETSERIAL000C3XYZ171H120F0000"
EMAIL = "user@example.com"
PASSWORD = "secret-password"
#: 2026-06-20 10:30 UTC is 12:30 in Warsaw (CEST). Today is 20 June.
NOW = datetime(2026, 6, 20, 10, 30, tzinfo=UTC)
TODAY = date(2026, 6, 20)
HOUR = timedelta(hours=1)

ELECTRICITY_CATEGORIES = ("all", "heat", "dhw", "cool", "ibh", "tbh", "others")
THERMAL_CATEGORIES = ("all", "heat", "dhw", "cool")


def default_value(day: date, hour: int) -> str:
    """A small, distinct, synthetic kWh value for one hour."""
    return f"{(day.day % 7) + 1}.{hour:02d}"


def hourly_data(
    day: date,
    *,
    value: Callable[[date, int], str | None] = default_value,
    hours: Iterable[int] = range(24),
    label_shift_hours: int = 0,
    cop_value: Callable[[date, int], str | None] | None = None,
) -> dict[str, Any]:
    """Return a ``getHourInfoList`` ``data`` object with local labels of ``day``.

    ``label_shift_hours`` moves every label (1 gives end-of-hour labels
    ``01:00`` .. next day ``00:00``).
    """
    hour_list = list(hours)

    def label(hour: int) -> str:
        moment = datetime(day.year, day.month, day.day) + timedelta(hours=hour + label_shift_hours)
        return moment.strftime("%Y-%m-%d %H:%M:%S")

    electricity = [
        {
            "type": category,
            "electricityInfoListDTOS": [
                {"statisticalTime": label(h), "value": value(day, h), "unit": "kWh", "type": category}
                for h in hour_list
            ],
        }
        for category in ELECTRICITY_CATEGORIES
    ]
    thermal = [
        {
            "type": category,
            "energyInfoListDTOS": [
                {
                    "statisticalTime": label(h),
                    "allEnergyProduce": value(day, h),
                    "energyProduce": value(day, h),
                    "energyReProduce": "0",
                    "type": category,
                    "unit": "kWh",
                }
                for h in hour_list
            ],
        }
        for category in THERMAL_CATEGORIES
    ]
    cop = (
        [
            {
                "type": category,
                "copInfoListDTOS": [
                    {"statisticalTime": label(h), "value": cop_value(day, h), "type": category}
                    for h in hour_list
                ],
            }
            for category in THERMAL_CATEGORIES
        ]
        if cop_value is not None
        else []
    )
    return {"electricityInfoDTOS": electricity, "energyInfoListDTOS": thermal, "copInfoListDTOS": cop}


def default_daily_value(day: date) -> str:
    """A small, distinct, synthetic daily kWh value for ``day``."""
    return f"{(day.day % 7) + 10}.50"


def daily_data(
    days: Iterable[date],
    *,
    value: Callable[[date], str | None] = default_daily_value,
    cop_value: Callable[[date], str | None] | None = None,
) -> dict[str, Any]:
    """Return a ``getAllInfoList`` (``DAY``) ``data`` object for ``days``."""
    day_list = list(days)
    electricity = [
        {
            "type": category,
            "electricityInfoListDTOS": [
                {
                    "statisticalTime": day.isoformat(),
                    "value": value(day),
                    "unit": "kWh",
                    "type": category,
                }
                for day in day_list
            ],
        }
        for category in ELECTRICITY_CATEGORIES
    ]
    thermal = [
        {
            "type": category,
            "energyInfoListDTOS": [
                {
                    "statisticalTime": day.isoformat(),
                    "allEnergyProduce": value(day),
                    "energyProduce": value(day),
                    "energyReProduce": "0",
                    "type": category,
                    "unit": "kWh",
                }
                for day in day_list
            ],
        }
        for category in THERMAL_CATEGORIES
    ]
    cop = (
        [
            {
                "type": category,
                "copInfoListDTOS": [
                    {"statisticalTime": day.isoformat(), "value": cop_value(day), "type": category}
                    for day in day_list
                ],
            }
            for category in THERMAL_CATEGORIES
        ]
        if cop_value is not None
        else []
    )
    return {"electricityInfoDTOS": electricity, "energyInfoListDTOS": thermal, "copInfoListDTOS": cop}


class FakeDollinClient:
    """The account client of the coordinator: a token and a login counter."""

    def __init__(self, token: str = "token-1") -> None:
        self.access_token: str | None = token
        self.logins = 0
        self.login_error: Exception | None = None

    async def async_login(self, email: str, password: str) -> dict[str, Any]:
        self.logins += 1
        if self.login_error is not None:
            raise self.login_error
        self.access_token = f"token-{self.logins + 1}"
        return {}

    async def async_list_appliances(self) -> list[dict[str, Any]]:
        return []


class FakeEnergyClient:
    """A scripted energy client. It records each call and the token it saw.

    ``days`` maps a day to its ``data`` or to an exception. A day that is not
    in ``days`` gives the default synthetic data. ``rejected_tokens`` gives
    ``EnergyAuthError`` (14005) for a request with one of those tokens.
    """

    def __init__(
        self,
        token_provider: Callable[[], str | None],
        *,
        start_date: Any = "2026-06-10",
        days: Mapping[date, Any] | None = None,
        daily: Mapping[date, str | None] | Callable[[date, date], Any] | Exception | None = None,
        thermal: Mapping[date, Any] | Exception | None = None,
        rejected_tokens: Iterable[str] = (),
    ) -> None:
        self._token_provider = token_provider
        self.start_date: Any = start_date
        self.days: dict[date, Any] = dict(days or {})
        self.daily: Mapping[date, str | None] | Callable[[date, date], Any] | Exception | None = daily
        self.thermal: Mapping[date, Any] | Exception | None = thermal
        self.rejected_tokens = set(rejected_tokens)
        self.calls: list[tuple[str, Any, str | None]] = []
        self.active_host: str | None = None
        self.closed = False

    def _check(self, name: str, arg: Any) -> None:
        token = self._token_provider()
        self.calls.append((name, arg, token))
        if not token:
            raise EnergyAuthError("No access token for the energy service")
        if token in self.rejected_tokens:
            raise EnergyAuthError("Energy service rejected the access token (code=14005)", code=14005)

    async def async_get_start_date(self, sn: str) -> Any:
        return self.get_start_date(sn)

    async def async_get_hour_info_list(self, sn: str, day: date) -> Any:
        return self.get_hour_info_list(sn, day)

    async def async_get_all_info_list(
        self, sn: str, period: EnergyPeriod, start: date, end: date,
    ) -> Any:
        return self.get_all_info_list(sn, period, start, end)

    async def async_get_thermal_analysis(self, sn: str, day: date) -> Any:
        assert sn == SERIAL
        self.calls.append(("thermal", day, None))
        if isinstance(self.thermal, Exception):
            raise self.thermal
        if self.thermal is None:
            return None
        result = self.thermal.get(day)
        if isinstance(result, Exception):
            raise result
        return result

    def get_start_date(self, sn: str) -> Any:
        assert sn == SERIAL
        self._check("start", None)
        if isinstance(self.start_date, Exception):
            raise self.start_date
        self.active_host = "https://eu.ibuildinghvac.com"
        return self.start_date

    def get_hour_info_list(self, sn: str, day: date) -> Any:
        assert sn == SERIAL
        self._check("hour", day)
        result = self.days.get(day, None) if day in self.days else hourly_data(day)
        if isinstance(result, list):
            result = result.pop(0) if len(result) > 1 else result[0]
        if isinstance(result, Exception):
            raise result
        self.active_host = "https://eu.ibuildinghvac.com"
        return result

    def get_all_info_list(
        self, sn: str, period: EnergyPeriod, start: date, end: date,
    ) -> Any:
        assert sn == SERIAL
        assert period is EnergyPeriod.DAY
        self._check("all_info", (start, end))
        if self.daily is None:
            self.active_host = "https://eu.ibuildinghvac.com"
            return None
        if isinstance(self.daily, Exception):
            raise self.daily
        if callable(self.daily):
            result = self.daily(start, end)
            if isinstance(result, Exception):
                raise result
            self.active_host = "https://eu.ibuildinghvac.com"
            return result
        matching = [
            day
            for day in sorted(self.daily)
            if start <= day <= end
        ]
        self.active_host = "https://eu.ibuildinghvac.com"
        if not matching:
            return None
        daily_map = self.daily
        return daily_data(matching, value=lambda d: daily_map[d])

    def close(self) -> None:
        self.closed = True

    @property
    def hour_days(self) -> list[date]:
        return [arg for name, arg, _ in self.calls if name == "hour"]

    @property
    def daily_ranges(self) -> list[tuple[date, date]]:
        return [arg for name, arg, _ in self.calls if name == "all_info"]

    @property
    def thermal_days(self) -> list[date]:
        return [arg for name, arg, _ in self.calls if name == "thermal"]


@dataclass
class FakeHost:
    """The part of the coordinator that the sync uses."""

    entry: MockConfigEntry
    client: FakeDollinClient
    session: DollinSessionManager
    appliance_code: str = APPLIANCE_CODE
    appliance_meta: dict[str, Any] | None = field(
        default_factory=lambda: {"sn": SERIAL, "sn8": "171H120F", "applianceCode": APPLIANCE_CODE}
    )
    energy_sync: Any = None


def make_entry(
    *,
    mode: str = OPERATION_MODE_HA_PRIMARY,
    enabled: bool = True,
    region: str = REGION_EU,
    data: Mapping[str, Any] | None = None,
    unique_id: str = f"{EMAIL}:{APPLIANCE_CODE}",
) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Heat pump",
        unique_id=unique_id,
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_APPLIANCE_CODE: APPLIANCE_CODE,
            CONF_REGION: region,
            **(data or {}),
        },
        options={CONF_OPERATION_MODE: mode, CONF_ENERGY_HISTORY: enabled},
        version=2,
    )


def make_host(hass: HomeAssistant, entry: MockConfigEntry, *, token: str = "token-1") -> FakeHost:
    client = FakeDollinClient(token)
    session = DollinSessionManager(
        client,  # type: ignore[arg-type]
        email=EMAIL,
        password=PASSWORD,
        operation_mode=entry.options[CONF_OPERATION_MODE],
        run_blocking=hass.async_add_executor_job,
    )
    return FakeHost(entry=entry, client=client, session=session)


class RecordingSleep:
    """An injected sleep that records each delay and returns at once."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


class MemoryStore:
    """An in-memory statistics store with the recorder semantics.

    A row has the key ``(statistic_id, start)``; a write replaces it. The
    adjust call adds ``delta`` to the ``sum`` of every row at or after
    ``adjust_from`` (``statistics._adjust_sum_statistics``).
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict[datetime, tuple[Decimal, Decimal]]] = {}
        self.mean_rows: dict[str, dict[datetime, Decimal]] = {}
        self.metadata: dict[str, Mapping[str, Any]] = {}
        self.writes: list[tuple[str, int]] = []
        self.adjusts: list[tuple[str, datetime, Decimal]] = []

    async def async_read(self, statistic_id: str, range_start: datetime, range_end: datetime) -> StoredRange:
        rows = self.rows.get(statistic_id, {})
        before = [s for s in rows if s < range_start]
        inside = tuple(RowPlan(s, *rows[s]) for s in sorted(rows) if range_start <= s < range_end)
        after = [s for s in sorted(rows) if s >= range_end]
        baseline = Baseline(max(before), rows[max(before)][1]) if before else None
        first_after = RowPlan(after[0], *rows[after[0]]) if after else None
        return StoredRange(baseline, inside, first_after)

    async def async_write(
        self,
        metadata: Mapping[str, Any],
        rows: Iterable[RowPlan],
        adjust_from: datetime | None,
        delta: Decimal,
    ) -> None:
        sid = metadata["statistic_id"]
        self.metadata[sid] = metadata
        table = self.rows.setdefault(sid, {})
        written = list(rows)
        for row in written:
            table[row.start] = (row.state, row.sum)
        self.writes.append((sid, len(written)))
        if adjust_from is not None:
            self.adjusts.append((sid, adjust_from, delta))
            for start in list(table):
                if start >= adjust_from:
                    state, total = table[start]
                    table[start] = (state, total + delta)

    async def async_read_mean(
        self, statistic_id: str, range_start: datetime, range_end: datetime,
    ) -> tuple[MeanRowPlan, ...]:
        rows = self.mean_rows.get(statistic_id, {})
        return tuple(
            MeanRowPlan(s, rows[s]) for s in sorted(rows) if range_start <= s < range_end
        )

    async def async_write_mean(
        self,
        metadata: Mapping[str, Any],
        rows: Iterable[MeanRowPlan],
    ) -> None:
        sid = metadata["statistic_id"]
        self.metadata[sid] = metadata
        table = self.mean_rows.setdefault(sid, {})
        written = list(rows)
        for row in written:
            table[row.start] = row.mean
        self.writes.append((sid, len(written)))

    def series(self, statistic_id: str) -> list[tuple[datetime, Decimal, Decimal]]:
        table = self.rows.get(statistic_id, {})
        return [(s, *table[s]) for s in sorted(table)]

    def mean_series(self, statistic_id: str) -> list[tuple[datetime, Decimal]]:
        table = self.mean_rows.get(statistic_id, {})
        return [(s, table[s]) for s in sorted(table)]

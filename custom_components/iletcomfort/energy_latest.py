"""Live electrical/thermal power poller over cloud ``getEnergyLatest`` (#412).

Owns the lazy ``EnergyCloudClient`` lifecycle, session-disable latched state on
permanent rejections (unsupported region, signature error, or initial empty
payload), allowlisted DEBUG logging, and clean shutdown.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial

import aiohttp

from .energy_cloud import (
    ENERGY_HOSTS,
    EnergyCloudClient,
    EnergyRegionError,
    EnergySignatureError,
)
from .energy_history import LatestEnergyPower, parse_energy_latest
from .session import DollinSessionManager

_LOGGER = logging.getLogger(__name__)


class EnergyLatestPoller:
    """Polls cloud ``getEnergyLatest`` during HA-primary background polls."""

    def __init__(
        self,
        *,
        session: DollinSessionManager,
        token_provider: Callable[[], str | None],
        websession_provider: Callable[[], aiohttp.ClientSession],
    ) -> None:
        self._session = session
        self._token_provider = token_provider
        self._websession_provider = websession_provider
        self._client: EnergyCloudClient | None = None
        self._disabled: bool = False
        self._confirmed: bool = False

    @property
    def disabled(self) -> bool:
        """Whether live-power polling has been permanently disabled this session."""
        return self._disabled

    @property
    def client(self) -> EnergyCloudClient | None:
        """The lazily created cloud client, or None if never initialized/closed."""
        return self._client

    async def async_poll(
        self,
        *,
        region: str,
        sn: str | None,
        allows_background_polling: bool,
    ) -> LatestEnergyPower | None:
        """Query cloud ``getEnergyLatest`` for live electrical/thermal kW.

        Runs only when background polling is allowed (never in phone-app
        coexistence mode) and never fails the heat pump poll. Permanent cloud
        rejections (signature/region) or an initial empty response disable
        polling for the rest of the session.
        """
        if self._disabled or not allows_background_polling:
            return None
        if not sn:
            return None
        if region not in ENERGY_HOSTS:
            self._disabled = True
            return None
        if self._client is None:
            self._client = EnergyCloudClient(
                None,
                region,
                token_provider=self._token_provider,
                websession=self._websession_provider(),
            )
        try:
            data = await self._session.async_run_authenticated_coro(
                partial(self._client.async_get_energy_latest, sn),
                reason="energy latest power",
            )
        except (EnergySignatureError, EnergyRegionError) as err:
            self._disabled = True
            _LOGGER.info(
                "Cloud getEnergyLatest unavailable (%s); disabling for this session",
                type(err).__name__,
            )
            return None
        except Exception as err:
            _LOGGER.debug(
                "Cloud getEnergyLatest query failed (%s)", type(err).__name__
            )
            return None

        reading = parse_energy_latest(data)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            elec_dto = data.get("electricityDTO") if isinstance(data, dict) else None
            energy_dto = data.get("energyDTO") if isinstance(data, dict) else None
            _LOGGER.debug(
                "Cloud getEnergyLatest: electricity=(value=%r, unit=%r, statisticalTime=%r) "
                "energy=(allEnergyProduce=%r, energyReProduce=%r, unit=%r, statisticalTime=%r) "
                "-> parsed=%s",
                elec_dto.get("value") if isinstance(elec_dto, dict) else None,
                elec_dto.get("unit") if isinstance(elec_dto, dict) else None,
                elec_dto.get("statisticalTime") if isinstance(elec_dto, dict) else None,
                energy_dto.get("allEnergyProduce") if isinstance(energy_dto, dict) else None,
                energy_dto.get("energyReProduce") if isinstance(energy_dto, dict) else None,
                energy_dto.get("unit") if isinstance(energy_dto, dict) else None,
                energy_dto.get("statisticalTime") if isinstance(energy_dto, dict) else None,
                reading,
            )
        if reading is not None:
            self._confirmed = True
            return reading
        if not self._confirmed:
            self._disabled = True
            _LOGGER.info(
                "Cloud getEnergyLatest returned no live power data; "
                "disabling for this session"
            )
        return None

    def close(self) -> None:
        """Close the lazily created energy cloud client if open."""
        if self._client is not None:
            client = self._client
            self._client = None
            client.close()

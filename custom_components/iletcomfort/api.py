"""iLetComfort / ITS/BTRI Heat Pump Cloud API Client.

Transport client for the Midea Dollin cloud C3 layer. Pure ITS models,
constants, and C3 wire codecs live under ``protocols/`` and are re-exported
here for compatibility with tests and dev scripts (#511).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .cloud import (
    APP_SECRET,
    IOT_KEY,
    ApiError,
    AppCert,
    AuthError,
    DollinCloudClient,
    mask_identifier,
)
from .protocols.codecs import (
    SENSOR_DISCONNECTED,
    TEMP_OFFSET,
    build_c3_query,
    extract_c3_body,
    parse_hex_response,
)
from .protocols.its import (
    MODE_COOL,
    MODE_HEAT,
    MODE_MAP,
    MODE_OFF,
    MODE_WATERPUMP,
    QUERY_TO_SET_MODE,
    SENSORS_MIN_BODY_LEN,
    STATUS_MIN_BODY_LEN,
    STATUS_MODE_COOL,
    STATUS_MODE_HEAT,
    STATUS_MODE_OFF,
    TEMP_RANGES,
    DialectStatus,
    ITSSensors,
    ITSStatus,
    decode_its_sensors,
    decode_its_status,
    valid_u16_counter,
)

if TYPE_CHECKING:
    from .protocols.probes import OptionalProbe
    from .protocols.read import ReadPlan

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "APP_SECRET",
    "IOT_KEY",
    "MODE_COOL",
    "MODE_HEAT",
    "MODE_MAP",
    "MODE_OFF",
    "MODE_WATERPUMP",
    "QUERY_TO_SET_MODE",
    "SENSORS_MIN_BODY_LEN",
    "SENSOR_DISCONNECTED",
    "STATUS_MIN_BODY_LEN",
    "STATUS_MODE_COOL",
    "STATUS_MODE_HEAT",
    "STATUS_MODE_OFF",
    "TEMP_OFFSET",
    "TEMP_RANGES",
    "ApiError",
    "AppCert",
    "AuthError",
    "DialectStatus",
    "ILetComfortClient",
    "ITSSensors",
    "ITSStatus",
    "build_c3_query",
    "decode_its_sensors",
    "decode_its_status",
    "extract_c3_body",
    "mask_identifier",
    "parse_hex_response",
    "valid_u16_counter",
]


class ILetComfortClient(DollinCloudClient):
    """Transport client for the iLetComfort / Midea Dollin cloud API (C3 layer).

    The client is dialect-agnostic transport: the caller resolves the protocol
    dialect adapter from ``sn8`` and passes its ``ReadPlan`` / ``OptionalProbe``
    (or runs ``WritePlan`` over ``async_send_hex_command``).
    """

    def __init__(
        self,
        *args: Any,
        log_redactor: Callable[[str], str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._log_redactor = log_redactor

    def _debug_log_raw_response(self, label: str, response_hex: str) -> None:
        """Log a raw C3 response at DEBUG, never emitting unredacted hex."""
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        formatted = (
            self._log_redactor(response_hex)
            if self._log_redactor is not None
            else f"<{len(response_hex) // 2} bytes>"
        )
        _LOGGER.debug("%s raw response: %s", label, formatted)

    @staticmethod
    def _finalize_optional_probe(
        body: bytes, spec: OptionalProbe, label: str
    ) -> bytes:
        if spec.validate is not None:
            try:
                spec.validate(body)
            except ValueError as err:
                raise ApiError(
                    f"{label} returned a reply that is not valid "
                    f"({len(body)} body bytes)"
                ) from err
        return spec.sanitize(body) if spec.sanitize is not None else body

    # -- native async aiohttp C3 queries (injected websession) ---------------

    async def async_query_status(
        self, appliance_code: str, plan: ReadPlan[ITSStatus],
    ) -> ITSStatus:
        """Execute a dialect-planned status read over ``async_query_hex_command``."""
        replies = tuple(
            [
                await self.async_query_hex_command(appliance_code, command)
                for command in plan.commands
            ]
        )
        return plan.decode(replies)

    async def async_query_sensors(
        self, appliance_code: str, plan: ReadPlan[ITSSensors],
    ) -> ITSSensors:
        """Execute a dialect-planned sensors read over ``async_query_hex_command``."""
        replies = tuple(
            [
                await self.async_query_hex_command(appliance_code, command)
                for command in plan.commands
            ]
        )
        return plan.decode(replies)

    async def _async_query_c3_subtype(
        self,
        appliance_code: str,
        subtype: int,
        *,
        expected_types: tuple[int, ...],
        min_len: int,
        label: str,
        command: str | None = None,
    ) -> bytes:
        """Query a C3 extended subtype and validate its response header and length.

        ``command`` is the wire query; None sends the standard C3 query.
        """
        if command is None:
            command = build_c3_query(subtype)
        response_hex = await self.async_query_hex_command(appliance_code, command)
        self._debug_log_raw_response(label, response_hex)
        raw = parse_hex_response(response_hex)
        body_type, body = extract_c3_body(raw)
        if body_type not in expected_types or len(body) < min_len:
            raise ApiError(
                f"{label} returned unexpected or truncated frame "
                f"(type=0x{body_type:02x}, {len(body)} body bytes)"
            )
        return bytes(body)

    async def async_query_optional_probe(
        self, appliance_code: str, spec: OptionalProbe
    ) -> bytes:
        """Query one dialect-specified optional C3 subtype (#430).

        Applies any dialect-provided wire command, expected body types, reply
        validator, and serial sanitizer without coupling ``api.py`` to dialect
        modules.
        """
        label = spec.query_label or spec.label
        body = await self._async_query_c3_subtype(
            appliance_code,
            spec.subtype,
            expected_types=spec.expected_types or (spec.subtype,),
            min_len=spec.min_len,
            label=label,
            command=spec.command,
        )
        return self._finalize_optional_probe(body, spec, label)

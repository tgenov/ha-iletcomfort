"""Shared test helpers for mocking ``ILetComfortClient.query_optional_probe`` (#430)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock

from custom_components.iletcomfort.protocols import OptionalProbe


def bind_optional_probes(
    client: Any,
    replies: Mapping[int, bytes | BaseException],
    *,
    default: bytes | BaseException = b"",
) -> None:
    """Configure ``client.async_query_optional_probe`` to dispatch by ``spec.subtype``."""

    async def _query(_appliance_code: str, spec: OptionalProbe) -> bytes:
        outcome = replies.get(spec.subtype, default)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client.async_query_optional_probe = AsyncMock(side_effect=_query)

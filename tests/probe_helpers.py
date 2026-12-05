"""Shared test helpers for mocking ``ILetComfortClient.query_optional_probe`` (#430)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from custom_components.iletcomfort.protocols import OptionalProbe


def bind_optional_probes(
    client: Any,
    replies: Mapping[int, bytes | BaseException],
    *,
    default: bytes | BaseException = b"",
) -> None:
    """Configure ``client.query_optional_probe`` to dispatch by ``spec.subtype``."""

    def _query(_appliance_code: str, spec: OptionalProbe) -> bytes:
        outcome = replies.get(spec.subtype, default)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client.query_optional_probe.side_effect = _query

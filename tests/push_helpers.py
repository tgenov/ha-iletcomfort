"""A fake MQTT push client for coordinator tests (#348).

Tests drive push behaviour through the push-client callback seam: the
``on_status``, ``on_energy``, ``on_connected_change`` and
``on_renewal_failed`` callbacks that ``PrimaryPushSupervisor`` gives the
client, not through private coordinator fields.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import patch

PUSH_CLIENT = "custom_components.iletcomfort.push_supervisor.ILetComfortPushClient"


def fake_push_client() -> tuple[dict[str, Any], AbstractContextManager[Any]]:
    """Return the captured client kwargs and a patch that installs the fake client.

    Every client the supervisor builds while the patch is active writes its
    callbacks into the returned dict (a later client overwrites them).
    """
    captured: dict[str, Any] = {}

    class _FakeClient:
        certificate_expires_at = None
        last_renewal_error = None
        last_renewal_failed_at = None

        def __init__(self, *args: object, **kwargs: object) -> None:
            captured.update(kwargs)

        async def async_start(self) -> None:
            return None

        async def async_stop(self) -> None:
            return None

    return captured, patch(PUSH_CLIENT, _FakeClient)


async def start_fake_push(coordinator: Any) -> dict[str, Any]:
    """Start push on ``coordinator`` with a fake client; return its callbacks."""
    captured, fake = fake_push_client()
    with fake:
        await coordinator.push_supervisor.async_start()
    return captured

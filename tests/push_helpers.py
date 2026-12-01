"""Drive coordinator push behaviour through the push-client seam (#348, #358).

Tests never call the coordinator's frame handlers. They use one of two
entry points:

- the real client callbacks (:func:`start_push_callbacks`): the
  ``on_status``, ``on_energy`` and ``on_connected_change`` callbacks that
  ``PrimaryPushSupervisor`` gives the (here fake) push client, with the
  thread hop to the event loop and the client token. Push must be wanted
  (phone app mode, or HA-primary mode with push on an ATW unit);
- the loop side of those callbacks (:func:`push_status`,
  :func:`push_energy`, :func:`push_link`): the supervisor entry points that
  the callbacks schedule on the event loop, without a client token, like a
  caller that is not a push client. They also work where push is not
  running, for example to check that a dialect ignores a frame.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import patch

from custom_components.iletcomfort.api import ITSStatus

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


class PushCallbacks:
    """The callbacks of a started fake push client (paho thread side)."""

    def __init__(self, hass: Any, captured: dict[str, Any]) -> None:
        self._hass = hass
        self._captured = captured

    async def status(self, status: ITSStatus) -> None:
        """Deliver a 0x01 status push and let the event loop apply it."""
        self._captured["on_status"](status)
        await self._hass.async_block_till_done()

    async def energy(self, energy_body: bytes, retain: bool = False) -> None:
        """Deliver a push energy frame and let the event loop apply it."""
        self._captured["on_energy"](energy_body, retain)
        await self._hass.async_block_till_done()

    async def link(self, connected: bool) -> None:
        """Deliver an MQTT link event and let the event loop apply it."""
        self._captured["on_connected_change"](connected)
        await self._hass.async_block_till_done()


async def start_push_callbacks(coordinator: Any) -> PushCallbacks:
    """Start push with a fake client; return its callbacks.

    Fails when push did not start (the mode or the dialect does not want it).
    """
    captured = await start_fake_push(coordinator)
    assert captured, "push did not start: the mode or the dialect does not want it"
    return PushCallbacks(coordinator.hass, captured)


def push_status(coordinator: Any, status: ITSStatus) -> None:
    """Apply a 0x01 status push as the loop side of ``on_status``."""
    coordinator.push_supervisor.handle_status(status)


def push_energy(coordinator: Any, energy_body: bytes, retain: bool = False) -> None:
    """Apply a push energy frame as the loop side of ``on_energy``."""
    coordinator.push_supervisor.handle_energy(energy_body, retain)


def push_link(coordinator: Any, connected: bool) -> None:
    """Apply an MQTT link event as the loop side of ``on_connected_change``."""
    coordinator.push_supervisor.on_link(connected)

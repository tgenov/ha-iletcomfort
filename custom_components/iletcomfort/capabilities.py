"""Runtime capability & probe tracking for iLetComfort heat pumps (#171)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .protocols.probes import OptionalProbe


@dataclass
class ProbeState:
    """Session-scoped state of an optional C3 subtype probe.

    ``supported`` is ``None`` until probed, ``True`` once a valid response is
    received, and ``False`` after the first ``ApiError`` (e.g. ``code=1214``),
    preventing repeated cloud rejections on unsupported firmwares.
    """

    supported: bool | None = None
    error: str | None = None

    @property
    def should_probe(self) -> bool:
        """Return True unless this probe has already been disabled."""
        return self.supported is not False

    def mark_supported(self) -> None:
        self.supported = True
        self.error = None

    def mark_unsupported(self, error: str) -> None:
        self.supported = False
        self.error = error

    def reset(self) -> None:
        self.supported = None
        self.error = None

    def as_dict(self) -> dict[str, Any]:
        return {"supported": self.supported, "error": self.error}


class DeviceCapabilities:
    """Centralized capability & probe state owned by the coordinator.

    One session ``ProbeState`` per optional probe of every dialect, keyed by
    ``OptionalProbe.capability`` (#360). The map is filled once from
    ``protocols.all_probe_specs()``, so the diagnostics ``probes`` block has
    the same keys, in the same order, for every dialect. This module names
    no dialect probe.
    """

    def __init__(self, specs: Iterable[OptionalProbe] | None = None) -> None:
        if specs is None:
            # Lazy: protocols imports api, and this module stays import-light.
            from .protocols import all_probe_specs

            specs = all_probe_specs()
        self._probes: dict[str, ProbeState] = {}
        self._diagnostics_keys: dict[str, str] = {}
        for spec in specs:
            self._probes[spec.capability] = ProbeState()
            self._diagnostics_keys[spec.capability] = spec.diagnostics_key

    def probe(self, capability: str) -> ProbeState:
        """Return the session ``ProbeState`` for ``capability`` (KeyError if unknown)."""
        return self._probes[capability]

    def reset_probes(self) -> None:
        """Reset all session-scoped probes (e.g. when the resolved profile changes)."""
        for probe in self._probes.values():
            probe.reset()

    def probes_as_dict(self) -> dict[str, dict[str, Any]]:
        """Return JSON-serializable probe diagnostics, keyed by ``diagnostics_key``."""
        return {
            self._diagnostics_keys[capability]: probe.as_dict()
            for capability, probe in self._probes.items()
        }

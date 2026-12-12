"""Tests for OptionalProbeRunner probe state and async_add_supported (#171, #517)."""

from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.iletcomfort.entity import async_add_supported
from custom_components.iletcomfort.probe_runner import OptionalProbeRunner, ProbeState
from custom_components.iletcomfort.protocols import EntitySupport


def test_probe_state_lifecycle() -> None:
    probe = ProbeState()
    assert probe.supported is None
    assert probe.should_probe is True

    probe.mark_unsupported("code=1214")
    assert probe.supported is False
    assert probe.error == "code=1214"
    assert probe.should_probe is False

    probe.mark_supported()
    assert probe.supported is True
    assert probe.error is None
    assert probe.should_probe is True

    probe.reset()
    assert probe.supported is None
    assert probe.error is None


def test_device_capabilities_reset_and_diagnostics() -> None:
    runner = OptionalProbeRunner()
    runner.probe("atw_unit_params").mark_supported()
    runner.probe("atw_hmi_params").mark_unsupported("code=1214")
    runner.probe("kjrh120l_silent").mark_supported()

    assert runner.probes_as_dict() == {
        "0x10_unit_params": {"supported": True, "error": None},
        "0x0a_hmi_params": {"supported": False, "error": "code=1214"},
        "0x05_silent": {"supported": None, "error": None},
        "0x07_eco": {"supported": None, "error": None},
        "0x05_kjrh120l_silent": {"supported": True, "error": None},
        "0x10_kjrh120l_unit_params": {"supported": None, "error": None},
        "0x0a_kjrh120l_hmi_params": {"supported": None, "error": None},
    }

    runner.reset()
    assert runner.probes_as_dict() == {
        "0x10_unit_params": {"supported": None, "error": None},
        "0x0a_hmi_params": {"supported": None, "error": None},
        "0x05_silent": {"supported": None, "error": None},
        "0x07_eco": {"supported": None, "error": None},
        "0x05_kjrh120l_silent": {"supported": None, "error": None},
        "0x10_kjrh120l_unit_params": {"supported": None, "error": None},
        "0x0a_kjrh120l_hmi_params": {"supported": None, "error": None},
    }


def test_probe_diagnostics_keys_and_order_are_a_contract() -> None:
    """The diagnostics ``probes`` keys and their order do not change (#360).

    ``OptionalProbeRunner`` builds them from the ``probe_catalogue`` of every
    dialect, so every dialect shows the same probe keys.
    """
    assert list(OptionalProbeRunner().probes_as_dict()) == [
        "0x10_unit_params",
        "0x0a_hmi_params",
        "0x05_silent",
        "0x07_eco",
        "0x05_kjrh120l_silent",
        "0x10_kjrh120l_unit_params",
        "0x0a_kjrh120l_hmi_params",
    ]


def test_probe_capabilities_and_diagnostics_keys_are_unique() -> None:
    """One ``ProbeState`` per capability and one diagnostics key per state (#360)."""
    from custom_components.iletcomfort.protocols import all_probe_specs

    specs = all_probe_specs()
    assert len({spec.capability for spec in specs}) == len(specs)
    assert len({spec.diagnostics_key for spec in specs}) == len(specs)


def test_all_probe_specs_refuses_two_diagnostics_keys_for_one_capability() -> None:
    """Two dialects that share a capability must agree on its diagnostics key (#360)."""
    import dataclasses
    from unittest.mock import patch

    import pytest

    from custom_components.iletcomfort import protocols

    atw = protocols._ADAPTERS[protocols.ModelProfile.ATW]
    spec = atw.probe_catalogue[0]
    other = MagicMock()
    other.probe_catalogue = (dataclasses.replace(spec, diagnostics_key="other"),)
    with (
        patch.dict(protocols._ADAPTERS, {protocols.ModelProfile.STANDARD: other}),
        pytest.raises(ValueError, match=spec.capability),
    ):
        protocols.all_probe_specs()


def test_device_capabilities_from_explicit_specs() -> None:
    """The probe map follows the given specs; an unknown key raises KeyError (#360)."""
    import pytest

    from custom_components.iletcomfort.protocols import OptionalProbe

    spec = OptionalProbe(
        subtype=0x42,
        label="test",
        min_len=1,
        capability="test_probe",
        diagnostics_key="0x42_test",
    )
    runner = OptionalProbeRunner([spec])
    runner.probe("test_probe").mark_unsupported("code=1214")
    assert runner.probes_as_dict() == {"0x42_test": {"supported": False, "error": "code=1214"}}
    with pytest.raises(KeyError):
        runner.probe("atw_unit_params")


def test_async_add_supported_skips_listener_when_cannot_become_capable() -> None:
    coord = MagicMock()
    entry = MagicMock()
    added: list[object] = []

    async_add_supported(
        coord,
        entry,
        added.extend,
        lambda _caps: EntitySupport(exists=False, possible=False),
        lambda: [object()],
    )

    assert added == []
    coord.async_add_listener.assert_not_called()
    entry.async_on_unload.assert_not_called()


def test_async_add_supported_unsubscribes_after_late_discovery() -> None:
    coord = MagicMock()
    unsub = MagicMock()
    coord.async_add_listener.return_value = unsub
    entry = MagicMock()
    added: list[object] = []
    ready = False

    async_add_supported(
        coord,
        entry,
        added.extend,
        lambda _caps: EntitySupport(exists=ready, possible=True),
        lambda: ["entity"],
    )

    assert added == []
    listener = coord.async_add_listener.call_args.args[0]

    # Update while still not ready does nothing.
    listener()
    assert added == []
    unsub.assert_not_called()

    # Once ready, entities are added once and the listener unsubscribes.
    ready = True
    listener()
    assert added == ["entity"]
    unsub.assert_called_once()

    # Subsequent calls are no-ops.
    listener()
    assert added == ["entity"]


def test_async_add_supported_unsubscribes_when_profile_becomes_incompatible() -> None:
    coord = MagicMock()
    unsub = MagicMock()
    coord.async_add_listener.return_value = unsub
    entry = MagicMock()
    added: list[object] = []
    compatible = True

    async_add_supported(
        coord,
        entry,
        added.extend,
        lambda _caps: EntitySupport(exists=False, possible=compatible),
        lambda: ["entity"],
    )

    listener = coord.async_add_listener.call_args.args[0]
    compatible = False
    listener()

    assert added == []
    unsub.assert_called_once()
    # Unload callback is idempotent after listener already unsubscribed.
    unload_cb = entry.async_on_unload.call_args.args[0]
    unload_cb()
    unsub.assert_called_once()

"""The push energy ledger and the dialect's push energy rules (#348)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from custom_components.iletcomfort.api import ITSStatus
from custom_components.iletcomfort.protocols import _ADAPTERS, get_adapter
from custom_components.iletcomfort.protocols.push_energy import EnergyLedger

ATW_SN8 = "171H120F"
_AT = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _energy(total_kwh: int, thermal_kwh: int, *, flags: int = 0, outdoor: int = 2) -> bytes:
    return bytes(
        [0x04, flags, *total_kwh.to_bytes(4, "big"), *thermal_kwh.to_bytes(4, "big"), outdoor]
    )


def test_only_the_atw_dialect_has_push_energy_rules() -> None:
    """``push_energy`` is the one fact "this dialect overlays push energy" (#358)."""
    atw = get_adapter(ATW_SN8)
    for adapter in _ADAPTERS.values():
        assert (adapter.push_energy is not None) is (adapter is atw)
    rules = get_adapter(ATW_SN8).push_energy
    assert rules is not None and rules.subtype == 0x04


def test_the_ledger_merges_keeps_the_last_frame_and_resets() -> None:
    rules = get_adapter(ATW_SN8).push_energy
    assert rules is not None
    ledger = EnergyLedger()
    assert ledger.with_last_frame({0x01: b"\x01"}) == {0x01: b"\x01"}

    first = _energy(100, 200)
    assert ledger.record(rules, first, guard_with=None, observed_at=_AT) == ()
    # A sentinel counter keeps the earlier valid value in the merged frame.
    sentinel = _energy(0xFFFFFFFF, 300)
    ledger.record(rules, sentinel, guard_with=None, observed_at=_AT)
    assert ledger.merged == _energy(100, 300)
    # The literal last frame is re-added to a poll's frames, under its subtype.
    assert ledger.with_last_frame({0x01: b"\x01"}) == {0x01: b"\x01", 0x04: sentinel}
    assert ledger.with_last_frame({0x04: first})[0x04] == first

    ledger.forget_frames()
    assert ledger.merged is None
    assert ledger.with_last_frame({}) == {}
    ledger.record(rules, first, guard_with=None, observed_at=_AT)
    ledger.reset()
    assert ledger.merged is None and ledger.guard is None


def test_a_guarded_replay_keeps_the_counter_in_use_and_logs_it() -> None:
    rules = get_adapter(ATW_SN8).push_energy
    assert rules is not None
    ledger = EnergyLedger()
    ledger.record(rules, _energy(7000, 30000), guard_with=None, observed_at=_AT)
    published = ITSStatus(total_kwh=7000, total_thermal_kwh=30000)

    logs = ledger.record(
        rules, _energy(6990, 31000), guard_with=published, observed_at=_AT
    )
    assert logs == (
        (
            logging.DEBUG,
            "MQTT 0x04 frame retain=True: ignored lower total_kwh 6990, kept 7000",
        ),
    )
    assert ledger.guard == (("total_kwh",), _AT)
    assert ledger.merged == _energy(7000, 31000)


def test_the_push_client_routes_energy_frames_by_the_dialect_rules() -> None:
    """``is_push_energy_frame`` asks the dialects, so mqtt.py names no subtype (#358)."""
    from custom_components.iletcomfort.protocols import is_push_energy_frame

    rules = get_adapter(ATW_SN8).push_energy
    assert rules is not None and rules.min_len == 11
    assert is_push_energy_frame(0x04, _energy(1, 2)) is True
    assert is_push_energy_frame(0x04, _energy(1, 2)[:10]) is False
    assert is_push_energy_frame(0x01, bytes([0x01]) + bytes(24)) is False


def test_push_energy_routing_takes_the_union_of_every_dialect() -> None:
    """Pin the routing rule when two dialects have push energy rules (#360).

    ``is_push_energy_frame`` takes no ``sn8``: the push client starts before
    ``sn8`` is known and is not restarted on a dialect change. So a frame is
    routed to the energy callback when *any* registered dialect has rules
    for its subtype and its body is long enough for those rules, also when
    another dialect is selected. Each dialect's ``min_len`` applies only to
    its own subtype, and a dialect without rules adds nothing.

    The health machine then applies the body with the *selected* dialect's
    rules (``on_push_energy`` stores it under ``rules.subtype``). It does not
    compare the frame subtype with those rules; that is safe only while one
    dialect has rules. A second dialect with rules must add that check.
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    from custom_components.iletcomfort.protocols import ModelProfile, is_push_energy_frame

    other = SimpleNamespace(push_energy=SimpleNamespace(subtype=0x09, min_len=3))
    assert is_push_energy_frame(0x09, bytes([0x09, 0, 0])) is False
    with patch.dict(_ADAPTERS, {ModelProfile.KJRH120L: other}):
        assert is_push_energy_frame(0x09, bytes([0x09, 0, 0])) is True
        assert is_push_energy_frame(0x09, bytes([0x09, 0])) is False
        # The ATW rules still route 0x04 frames, with their own min_len.
        assert is_push_energy_frame(0x04, _energy(1, 2)) is True
        assert is_push_energy_frame(0x04, _energy(1, 2)[:10]) is False
        # The other dialect's min_len does not apply to the ATW subtype.
        assert is_push_energy_frame(0x04, bytes([0x04, 0, 0])) is False

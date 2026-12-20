"""Characterization tests for model selection side effects outside the dialects (#110).

These pin, per corpus capture, everything the coordinator / options flow /
diagnostics decide from the resolved dialect, so moving those decisions behind
``ProtocolAdapter`` cannot change behaviour:

- which optional C3 subtypes a poll queries, in which order, under which
  conditions (0x10 then 0x0A on an ATW 0x02 placeholder, 0x05 / 0x07 on a C3
  basic ATW status), including session-disable after a first ``ApiError``;
- whether a KJRH-120L Zone-1 observation is latched;
- whether the options flow offers C3 basic control;
- the diagnostics ``atw_0x02_placeholder`` flag;
- whether an MQTT 0x04 energy push changes the snapshot.

The tests drive only public entry points (``_poll``, the push energy seam
``push_helpers.push_energy``,
the options flow helper and diagnostics), never the adapter API under test.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import (
    ApiError,
    decode_its_sensors,
    decode_its_status,
)
from custom_components.iletcomfort.config_flow import ILetComfortOptionsFlow
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_KJRH120L_ZONE1_CAPABLE,
    CONF_REGION,
    DOMAIN,
    REGION_EU,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.iletcomfort.protocols import OptionalProbe, get_adapter
from tests.push_helpers import push_energy

CORPUS_DIR = Path(__file__).parent / "corpus"
CASES: list[dict[str, Any]] = [
    case
    for path in sorted(CORPUS_DIR.glob("*.json"))
    for case in json.loads(path.read_text())
    if "frames" in case
]
CASE_IDS = [case["id"] for case in CASES]

# Optional-subtype capability keys for the ATW corpus probes.
ATW_CAPABILITIES = {
    0x10: "atw_unit_params",
    0x0A: "atw_hmi_params",
    0x05: "atw_silent",
    0x07: "atw_eco",
}
# The KJRH-120L asks for 0x05 with its own short query and session state.
KJRH120L_CAPABILITY = "kjrh120l_silent"
# The KJRH-120L unit's real 0x05 reply body of 2026-12-01 (Silent off, Super
# silent, timers off, 12:00-15:00 and 22:00-07:00).
KJRH120L_SILENT_REPLY = bytes.fromhex(
    "05 fe 02 3a 02 45 00 0c 00 01 00 0c 00 0f 00 00 16 00 07 00 ff"
)


def _hx(csv: str) -> bytes:
    return bytes(int(part, 16) for part in csv.split(","))


def _frames(case: dict[str, Any]) -> dict[int, bytes]:
    return {int(key, 16): _hx(value) for key, value in case["frames"].items()}


def _first_frame(subtype: int) -> bytes:
    for case in CASES:
        frame = _frames(case).get(subtype)
        if frame is not None:
            return frame
    raise AssertionError(f"no corpus frame for subtype 0x{subtype:02x}")


# Valid replies for every optional subtype, keyed by probe capability.
REPLIES: dict[str, bytes] = {
    **{cap: _first_frame(subtype) for subtype, cap in ATW_CAPABILITIES.items()},
    KJRH120L_CAPABILITY: KJRH120L_SILENT_REPLY,
}
ENERGY_0X04 = bytes([0x04, 0x00, 0, 0, 0x03, 0xE8, 0, 0, 0x0B, 0xB8, 0x0A])

# Probe call order per poll with every optional subtype answering, captured on
# main @ 67082de before the #110 close-out refactor.
EXPECTED_ALL_OK: dict[str, list[str]] = {
    "atw_italtherm_25byte_issue22": ["silent", "eco"],
    "atw_hyundai_25byte_e8_fault_push_issue129": ["silent", "eco"],
    "atw_hyundai_25byte_e8_cleared_push_issue129": ["silent", "eco"],
    "atw_galmet_27byte_placeholder_issue38": ["unit", "hmi", "silent", "eco"],
    "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132": [
        "unit", "hmi", "silent", "eco",
    ],
    # 75-byte active-schedule 0x02 template (#120): 0x10/0x0A are probed.
    "atw_nordis_75byte_active_schedule_issue120": [
        "unit", "hmi", "silent", "eco",
    ],
    "atw_rotenso_25byte_issue124": ["unit", "hmi", "silent", "eco"],
    "atw_airwell_active_schedule_issue128": ["unit", "hmi", "silent", "eco"],
    "atw_airwell_split_silent_eco_issue139": ["silent", "eco"],
    "atw_italtherm_hydrablock_no_dhw_issue138": ["unit", "hmi", "silent", "eco"],
    "atw_inventor_room_mode_issue125": ["unit", "hmi", "silent", "eco"],
    "atw_kosner_water_mode_issue134": ["unit", "hmi", "silent", "eco"],
    "atw_kaisai_dual_zone_water_mode_issue151": ["unit", "hmi", "silent", "eco"],
    "atw_galmet_prima_8gt_0x10_issue118": ["unit", "hmi", "silent", "eco"],
    "atw_hyundai_25byte_disinfection_0x04_issue129": ["unit", "hmi", "silent", "eco"],
    "atw_mixed_idle_schedule_issue419": ["unit", "hmi", "silent", "eco"],
    "atw_inventor_ats04s_25byte_zone1_off_gerocash": ["unit", "hmi", "silent", "eco"],
    "atw_inventor_ats04s_25byte_zone1_on_gerocash": ["unit", "hmi", "silent", "eco"],
    "atw_kanion_ecospar_25byte_empty_slot_schedule_mitestojanov": [
        "unit", "hmi", "silent", "eco",
    ],
    "atw_york_27byte_75byte_idle_three_temps_issue508": [
        "unit", "hmi", "silent", "eco",
    ],
    "atw_aiwa_25byte_38byte_idle_05_schedule_issue530": [
        "unit", "hmi", "silent", "eco",
    ],
    "atw_kaisai_000h120f_25byte_active_schedule_issue556": [
        "unit", "hmi", "silent", "eco",
    ],
    "atw_171h120f_25byte_tbh_off_issue190": [
        "unit", "hmi", "silent", "eco",
    ],
    "atw_171h120f_25byte_tbh_on_issue190": [
        "unit", "hmi", "silent", "eco",
    ],
    "standard_issue11_msc70d2n8a": [],
    "aquapura_issue12_tank_temp_in_box_bottom": [],
    "aquapura_issue12_real_capture_v060": [],
    "aquapura_null_fill_tank_live_inlet_outlet": [],
    # 0x05 Silent level with the KJRH short query (#69), only with the Zone 1
    # evidence of the Silent entities: Zone 1 in this frame or the latch. These
    # coordinators start unlatched, so the pure-DHW frame and the dual frame
    # with Zone 1 off are never probed.
    "kjrh120l_pure_dhw_off_issue5": [],
    "kjrh120l_dual_snapshot_a_issue148": ["kjrh_silent"],
    "kjrh120l_dual_snapshot_b_zone1_off_issue148": [],
    "kjrh120l_dual_issue142_keramys_v0183": ["kjrh_silent"],
    "kjrh120l_dual_inventor_0x10_0x0a_issue131": ["kjrh_silent"],
    "kjrh120l_dual_inventor_0x10_0x0a_dec16_issue131": ["kjrh_silent"],
}

_SHORT = {
    "atw_unit_params": "unit",
    "atw_hmi_params": "hmi",
    "atw_silent": "silent",
    "atw_eco": "eco",
    KJRH120L_CAPABILITY: "kjrh_silent",
}
_PROBED_SUBTYPES = {
    "unit": 0x10, "hmi": 0x0A, "silent": 0x05, "eco": 0x07, "kjrh_silent": 0x05,
}


def _make_coordinator(
    hass: HomeAssistant, case: dict[str, Any], sn8: str | None = "__case__"
) -> tuple[ILetComfortCoordinator, MagicMock, dict[str, bytes | BaseException]]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HP",
        unique_id=f"user@example.com:{case['id']}",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_EU,
        },
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls:
        coord = ILetComfortCoordinator(hass, entry)
    case_sn8 = case["sn8"] if sn8 == "__case__" else sn8
    coord.appliance_meta = {"applianceCode": "APPL1", "sn8": case_sn8}
    frames = _frames(case)
    adapter = get_adapter(case_sn8)
    client = cls.return_value
    client.async_query_status = AsyncMock(
        return_value=adapter.decode_status(
            decode_its_status(bytearray(frames[0x01]))
        )
    )
    client.async_query_sensors = AsyncMock(
        return_value=(
            decode_its_sensors(bytearray(frames[0x02]))
            if 0x02 in frames
            else decode_its_sensors(bytearray())
        )
    )
    replies: dict[str, bytes | BaseException] = dict(REPLIES)

    async def _query_optional_probe(_appliance_code: str, spec: OptionalProbe) -> bytes:
        outcome = replies[spec.capability]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client.async_query_optional_probe = AsyncMock(side_effect=_query_optional_probe)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coord
    return coord, client, replies


def _probe_calls(client: MagicMock) -> list[str]:
    return [
        _SHORT[call.args[1].capability]
        for call in client.async_query_optional_probe.call_args_list
        if call.args[1].capability in _SHORT
    ]


async def _poll(coord: ILetComfortCoordinator) -> Any:
    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
    ):
        return await coord._poll()


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_probe_sequence_with_every_subtype_answering(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, client, _replies = _make_coordinator(hass, case)

    state = await _poll(coord)
    first = _probe_calls(client)
    client.async_query_optional_probe.reset_mock()
    await _poll(coord)
    second = _probe_calls(client)

    expected = EXPECTED_ALL_OK[case["id"]]
    assert first == expected
    # Supported probes keep being queried every poll.
    assert second == expected
    for name in expected:
        assert _PROBED_SUBTYPES[name] in state.raw_frames


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_rejected_0x10_disables_it_and_never_queries_0x0a(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, client, replies = _make_coordinator(hass, case)
    replies["atw_unit_params"] = ApiError("code=1214")

    await _poll(coord)
    first = _probe_calls(client)
    client.async_query_optional_probe.reset_mock()
    await _poll(coord)
    second = _probe_calls(client)

    expected = EXPECTED_ALL_OK[case["id"]]
    assert "hmi" not in first + second
    assert first == [name for name in expected if name != "hmi"]
    assert second == [name for name in expected if name not in ("unit", "hmi")]
    if "unit" in expected:
        assert coord.probe_runner.probe("atw_unit_params").supported is False
    else:
        assert coord.probe_runner.probe("atw_unit_params").supported is None


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_every_probe_rejected_disables_all_for_the_session(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, client, replies = _make_coordinator(hass, case)
    for key in replies:
        replies[key] = ApiError("code=1214")

    await _poll(coord)
    first = _probe_calls(client)
    client.async_query_optional_probe.reset_mock()
    await _poll(coord)

    expected = EXPECTED_ALL_OK[case["id"]]
    assert first == [name for name in expected if name != "hmi"]
    assert _probe_calls(client) == []
    probes = coord.probe_runner.probes_as_dict()
    assert probes["0x0a_hmi_params"]["supported"] is None
    for key, names in (
        ("0x10_unit_params", ("unit",)),
        ("0x05_silent", ("silent",)),
        ("0x05_kjrh120l_silent", ("kjrh_silent",)),
        ("0x07_eco", ("eco",)),
    ):
        probed = any(name in expected for name in names)
        assert probes[key]["supported"] is (False if probed else None)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_transient_error_after_support_keeps_cached_frame(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, client, replies = _make_coordinator(hass, case)
    first = await _poll(coord)
    coord.data = first
    for key in replies:
        replies[key] = ApiError("transient")
    client.async_query_optional_probe.reset_mock()

    second = await _poll(coord)

    expected = EXPECTED_ALL_OK[case["id"]]
    # A transient error on a confirmed probe falls back to the last frame, so
    # 0x0A (gated on a 0x10 frame in this poll) is still queried.
    assert _probe_calls(client) == expected
    for subtype in (0x10, 0x0A, 0x05, 0x07):
        if any(_PROBED_SUBTYPES[name] == subtype for name in expected):
            assert second.raw_frames[subtype] == first.raw_frames[subtype]
        else:
            assert subtype not in second.raw_frames
    probes = coord.probe_runner.probes_as_dict()
    for key, names in (
        ("0x10_unit_params", ("unit",)),
        ("0x0a_hmi_params", ("hmi",)),
        ("0x05_silent", ("silent",)),
        ("0x05_kjrh120l_silent", ("kjrh_silent",)),
        ("0x07_eco", ("eco",)),
    ):
        probed = any(name in expected for name in names)
        assert probes[key]["supported"] is (True if probed else None)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_unknown_sn8_never_probes(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, client, _replies = _make_coordinator(hass, case, sn8=None)
    await _poll(coord)
    assert _probe_calls(client) == []


# Latched KJRH-120L Zone-1 capability after one poll, per corpus capture.
EXPECTED_LATCH = {
    "kjrh120l_dual_snapshot_a_issue148": True,
    "kjrh120l_dual_issue142_keramys_v0183": True,
    "kjrh120l_dual_inventor_0x10_0x0a_issue131": True,
    "kjrh120l_dual_inventor_0x10_0x0a_dec16_issue131": True,
}


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_kjrh120l_zone1_latch(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, _client, _manager = _make_coordinator(hass, case)
    assert coord.kjrh120l_zone1_capable is False
    await _poll(coord)
    expected = EXPECTED_LATCH.get(case["id"], False)
    assert (coord.entry.data.get(CONF_KJRH120L_ZONE1_CAPABLE) is True) is expected
    assert coord.kjrh120l_zone1_capable is expected


async def test_kjrh120l_latch_flag_ignored_on_other_models(
    hass: HomeAssistant,
) -> None:
    for case in CASES:
        coord, _client, _manager = _make_coordinator(hass, case)
        hass.config_entries.async_update_entry(
            coord.entry,
            data={**coord.entry.data, CONF_KJRH120L_ZONE1_CAPABLE: True},
        )
        assert coord.kjrh120l_zone1_capable is (case["sn8"] == "17100003")


@pytest.mark.parametrize(
    ("sn8", "offered"),
    [
        ("171H120F", True),
        ("000H120F", True),
        ("17100003", False),
        ("17100007", False),
        ("171000AU", False),
        ("XXXXXXXX", False),
        (None, False),
    ],
)
def test_options_flow_offers_c3_basic_control(
    sn8: str | None, offered: bool
) -> None:
    entry = SimpleNamespace(entry_id="e")
    hass = SimpleNamespace(data={DOMAIN: {"e": SimpleNamespace(sn8=sn8)}})
    fake = SimpleNamespace(hass=hass, config_entry=entry)
    assert ILetComfortOptionsFlow._offers_c3_basic_control(fake) is offered  # type: ignore[arg-type]


def test_options_flow_without_loaded_coordinator_does_not_offer() -> None:
    fake = SimpleNamespace(
        hass=SimpleNamespace(data={}), config_entry=SimpleNamespace(entry_id="e")
    )
    assert ILetComfortOptionsFlow._offers_c3_basic_control(fake) is False  # type: ignore[arg-type]


# Diagnostics atw_0x02_placeholder per corpus capture (None = not applicable).
EXPECTED_PLACEHOLDER_FLAG: dict[str, bool | None] = {
    "atw_italtherm_25byte_issue22": None,
    "atw_hyundai_25byte_e8_fault_push_issue129": None,
    "atw_hyundai_25byte_e8_cleared_push_issue129": None,
    "atw_galmet_27byte_placeholder_issue38": True,
    "atw_nordis_27byte_with_0x10_and_0x0a_issue120_132": True,
    "atw_nordis_75byte_active_schedule_issue120": True,
    "atw_rotenso_25byte_issue124": True,
    "atw_airwell_active_schedule_issue128": True,
    "atw_airwell_split_silent_eco_issue139": None,
    "atw_italtherm_hydrablock_no_dhw_issue138": True,
    "atw_inventor_room_mode_issue125": True,
    "atw_kosner_water_mode_issue134": True,
    "atw_kaisai_dual_zone_water_mode_issue151": True,
    "atw_galmet_prima_8gt_0x10_issue118": True,
    "atw_hyundai_25byte_disinfection_0x04_issue129": True,
    "atw_mixed_idle_schedule_issue419": True,
    "atw_inventor_ats04s_25byte_zone1_off_gerocash": True,
    "atw_inventor_ats04s_25byte_zone1_on_gerocash": True,
    "atw_kanion_ecospar_25byte_empty_slot_schedule_mitestojanov": True,
    "atw_york_27byte_75byte_idle_three_temps_issue508": True,
    "atw_aiwa_25byte_38byte_idle_05_schedule_issue530": True,
    "atw_kaisai_000h120f_25byte_active_schedule_issue556": True,
    "atw_171h120f_25byte_tbh_off_issue190": True,
    "atw_171h120f_25byte_tbh_on_issue190": True,
    "standard_issue11_msc70d2n8a": None,
    "aquapura_issue12_tank_temp_in_box_bottom": None,
    "aquapura_issue12_real_capture_v060": None,
    "aquapura_null_fill_tank_live_inlet_outlet": None,
    "kjrh120l_pure_dhw_off_issue5": None,
    "kjrh120l_dual_snapshot_a_issue148": None,
    "kjrh120l_dual_snapshot_b_zone1_off_issue148": None,
    "kjrh120l_dual_issue142_keramys_v0183": None,
    "kjrh120l_dual_inventor_0x10_0x0a_issue131": None,
    "kjrh120l_dual_inventor_0x10_0x0a_dec16_issue131": None,
}


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_diagnostics_placeholder_flag(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, _client, _manager = _make_coordinator(hass, case)
    coord.data = await _poll(coord)
    diag = await async_get_config_entry_diagnostics(hass, coord.entry)
    assert (
        diag["protocol"]["atw_0x02_placeholder"]
        is EXPECTED_PLACEHOLDER_FLAG[case["id"]]
    )


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_energy_push_only_overlays_on_energy_notify_dialects(
    hass: HomeAssistant, case: dict[str, Any]
) -> None:
    coord, _client, _manager = _make_coordinator(hass, case)
    coord.data = await _poll(coord)
    before = coord.data

    push_energy(coord, ENERGY_0X04)

    accepts = case["expected_profile"] == "atw"
    assert coord._last_push_status_at is not None
    if accepts:
        assert coord.data is not before
        assert coord.data.raw_frames[0x04] == ENERGY_0X04
        assert coord.atw_energy_notify == ENERGY_0X04
    else:
        assert coord.data is before
        assert coord.atw_energy_notify is None


@pytest.mark.parametrize(
    ("before", "after", "invalidated"),
    [
        (None, "171H120F", True),
        (None, "000H120F", True),
        ("171H120F", None, True),
        (None, "XXXXXXXX", False),  # both resolve to the default dialect
        ("171H120F", "171H120F", False),
        ("171H120F", "000H120F", False),  # both resolve to the ATW dialect
        (None, "17100003", True),
    ],
)
async def test_dialect_change_after_metadata_fetch_invalidates_caches(
    hass: HomeAssistant, before: str | None, after: str | None, invalidated: bool
) -> None:
    case = next(
        c for c in CASES if c["id"] == "atw_galmet_27byte_placeholder_issue38"
    )
    coord, client, _manager = _make_coordinator(hass, case, sn8=before)
    sentinel = MagicMock()
    coord.data = sentinel
    coord.probe_runner.probe("atw_unit_params").mark_unsupported("earlier")
    coord.probe_runner.last_frames[0x10] = b"\x10stale"

    async def _fetch_meta() -> None:
        coord.appliance_meta = {"applianceCode": "APPL1", "sn8": after}

    seen: dict[str, Any] = {}
    status = client.async_query_status.return_value

    async def _query_status(*_args: Any) -> Any:
        seen["data_at_query"] = coord.data
        return status

    client.async_query_status.side_effect = _query_status
    with patch.object(coord, "_ensure_appliance_meta", new=_fetch_meta):
        await _poll(coord)

    if invalidated:
        assert seen["data_at_query"] is None
        assert coord.probe_runner.last_frames.get(0x10) != b"\x10stale"
        assert coord.probe_runner.probe("atw_unit_params").error != "earlier"
    else:
        assert seen["data_at_query"] is sentinel
        assert coord.probe_runner.last_frames[0x10] == b"\x10stale"
        assert coord.probe_runner.probe("atw_unit_params").supported is False


def test_every_optional_probe_names_a_client_fetcher_and_a_probe_state() -> None:
    """Guard the probe keys the coordinator resolves (#110 review, #348).

    A dialect decides *which* optional subtypes to probe and names the client
    method (``fetcher``) and the ``OptionalProbeRunner`` key (``capability``)
    for each. A wrong name would raise AttributeError or KeyError in ``_poll`` and fail
    every poll, so every probe any registered adapter can return for any
    corpus capture must name a real client method and a ``ProbeState``, must
    be in the dialect's ``probe_catalogue``, and every ``requires`` must name
    a probe returned earlier in the same tuple. Every reusable subtype is in
    the catalogue too.
    """
    from custom_components.iletcomfort.api import ILetComfortClient
    from custom_components.iletcomfort.probe_runner import (
        OptionalProbeRunner,
        ProbeState,
    )
    from custom_components.iletcomfort.protocols import _ADAPTERS

    assert callable(ILetComfortClient.async_query_optional_probe)
    runner = OptionalProbeRunner()
    seen: set[int] = set()
    for adapter in _ADAPTERS.values():
        catalogue = set(adapter.probe_catalogue)
        catalogued = {spec.subtype for spec in catalogue}
        for regular in (False, True):
            assert set(adapter.reusable_subtypes(regular_polling=regular)) <= catalogued
        for spec in catalogue:
            assert isinstance(runner.probe(spec.capability), ProbeState)
            if spec.validate is not None:
                assert callable(spec.validate)
            if spec.sanitize is not None:
                assert callable(spec.sanitize)
        for case in CASES:
            frames = _frames(case)
            status = adapter.decode_status(decode_its_status(bytearray(frames[0x01])))
            probes = adapter.optional_probes(status, frames, zone1_latched=False)
            earlier: set[int] = set()
            for spec in probes:
                assert spec in catalogue
                if spec.requires is not None:
                    assert spec.requires in earlier, (
                        f"{adapter.profile}: 0x{spec.subtype:02x} requires "
                        f"0x{spec.requires:02x}, which is not probed before it"
                    )
                earlier.add(spec.subtype)
                seen.add(spec.subtype)
    # The corpus exercises every optional subtype the coordinator maps.
    assert seen == set(ATW_CAPABILITIES)

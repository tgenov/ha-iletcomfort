"""KJRH-120L weather curve, Auto, Fast DHW, TBH and Silent entities (#69).

Expected command strings come from the iOS app capture of 2026-12-01
(``docs/KJRH120L_CONTROL_PROTOCOL.md``, PR #353). Status fixtures are the real
snapshots in ``tests/kjrh120l_snapshots.py`` with single bytes set to the
read-back values of that capture. The subtype 0x05 bodies are the unit's real
reply to ``ffff050505ff`` of that day with only body[8..19] changed.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, STATE_OFF, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.iletcomfort.api import (
    ApiError,
    ILetComfortClient,
    ITSSensors,
    decode_its_status,
)
from custom_components.iletcomfort.commands import SetSilentLevelCommand
from custom_components.iletcomfort.const import (
    CONF_APPLIANCE_CODE,
    CONF_KJRH120L_ZONE1_CAPABLE,
    CONF_REGION,
    DOMAIN,
    REGION_US,
)
from custom_components.iletcomfort.number import ILetComfortKjrh120lZone1Setpoint
from custom_components.iletcomfort.protocols import build_snapshot, get_adapter
from custom_components.iletcomfort.protocols.kjrh120l import (
    KJRH120L_PROBE_CATALOGUE,
    KJRH120L_RUN_MODE_CURVE_ACTIVE,
    KJRH120L_ZONE1_CURVE_UNKNOWN,
    build_kjrh120l_query,
    decode_kjrh120l_status,
    kjrh120l_status,
)
from custom_components.iletcomfort.protocols.profile import KJRH120L_SN8
from custom_components.iletcomfort.protocols.views import PHONE_APP_READ_ONLY, ViewContext
from custom_components.iletcomfort.select import (
    KJRH120L_MODE_SELECT_DESCRIPTION,
    KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION,
    ILetComfortSelect,
)
from custom_components.iletcomfort.switch import (
    KJRH120L_FAST_DHW_SWITCH_DESCRIPTION,
    KJRH120L_SILENT_SWITCH_DESCRIPTION,
    KJRH120L_TBH_SWITCH_DESCRIPTION,
    KJRH120L_ZONE1_CURVE_SWITCH_DESCRIPTION,
    ILetComfortSwitch,
)
from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A, KJRH120L_SNAPSHOT_B
from tests.probe_helpers import bind_optional_probes
from tests.snapshot_helpers import make_state
from tests.write_helpers import bind_write_path, sent_commands

# The app's whole-block Silent writes, verbatim from the 2026-12-01 capture.
SET_SILENT_ON = (
    "023a0101ff023b0100ff023c0100ff023d010cff023e0100ff023f010fff"
    "02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff"
)
SET_SUPER_SILENT = (
    "023a0101ff023b0101ff023c0100ff023d010cff023e0100ff023f010fff"
    "02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff"
)
SET_SILENT_OFF_SUPER = (
    "023a0100ff023b0101ff023c0100ff023d010cff023e0100ff023f010fff"
    "02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff"
)
SILENT_QUERY = build_kjrh120l_query(0x05)
# The app's Silent off with timer 1 enabled (iOS capture 2026-12-01, third
# session): 0x3a = 0 together with 0x3c = 0, the times copied.
SET_SILENT_OFF_APP_TIMER1 = (
    "023a0100ff023b0100ff023c0100ff023d010cff023e0100ff023f010fff"
    "02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff"
)


def _with(body: bytes, **index_values: int) -> bytes:
    out = bytearray(body)
    for key, value in index_values.items():
        out[int(key.lstrip("b"))] = value
    return bytes(out)


# The unit's reply to ffff050505ff on 2026-12-01: Silent off, Super silent,
# timers off, 12:00-15:00 and 22:00-07:00. body = raw[10:-1] is 21 bytes:
# header 05 fe 02 3a 02 45 00 0c, the twelve values, then ff. No serial.
SILENT_RAW = (
    "aa,1f,c3,00,00,00,00,00,00,03,05,fe,02,3a,02,45,00,0c,00,01,00,0c,00,0f,"
    "00,00,16,00,07,00,ff,51"
)
SILENT_REAL_BODY = bytes(int(x, 16) for x in SILENT_RAW.split(","))[10:-1]


def _silent_body(enable: int, level: int, timer1: int = 0, timer2: int = 0) -> bytes:
    block = bytes([enable, level, timer1, 12, 0, 15, 0, timer2, 22, 0, 7, 0])
    return SILENT_REAL_BODY[:8] + block + SILENT_REAL_BODY[20:]


def _state(body: bytes, silent: bytes | None = None, *, retained: bool = False):
    status = decode_kjrh120l_status(body)
    frames = {0x01: bytes(body)}
    if silent is not None:
        frames[0x05] = silent
    return build_snapshot(
        get_adapter(KJRH120L_SN8),
        status,
        ITSSensors(),
        frames,
        retained_subtypes=retained,
    )


def _coordinator(body: bytes, silent: bytes | None = None) -> MagicMock:
    coordinator = MagicMock()
    coordinator.appliance_code = "APPL1"
    coordinator.sn8 = KJRH120L_SN8
    coordinator.last_update_success = True
    coordinator.data = _state(body, silent)
    return bind_write_path(coordinator, kjrh120l_zone1_latched=True)


# --- Decode -------------------------------------------------------------------


def test_snapshot_flags_decode_off():
    state = make_state(decode_kjrh120l_status(KJRH120L_SNAPSHOT_A), ITSSensors(), sn8=KJRH120L_SN8)

    assert state.zone1_curve_enabled is False
    assert state.fast_dhw_enabled is False
    assert state.tbh_enabled is False
    assert state.silent_enabled is False
    assert state.super_silent_selected is None


@pytest.mark.parametrize(
    ("index", "prop"),
    [
        (16, "zone1_curve_enabled"),
        (18, "tbh_enabled"),
        (19, "fast_dhw_enabled"),
        (21, "silent_enabled"),
    ],
)
def test_captured_read_back_bytes(index, prop):
    """Capture offsets 26, 28, 29, 31 are body[16], [18], [19], [21]."""
    on = make_state(
        decode_kjrh120l_status(_with(KJRH120L_SNAPSHOT_A, **{f"b{index}": 1})),
        ITSSensors(),
        sn8=KJRH120L_SN8,
    )
    unknown = make_state(
        decode_kjrh120l_status(_with(KJRH120L_SNAPSHOT_A, **{f"b{index}": 7})),
        ITSSensors(),
        sn8=KJRH120L_SN8,
    )

    assert getattr(on, prop) is True
    assert getattr(unknown, prop) is None


@pytest.mark.parametrize(("level", "expected"), [(0, False), (1, True)])
def test_super_silent_comes_from_0x05_body9(level, expected):
    assert _state(KJRH120L_SNAPSHOT_A, _silent_body(0, level)).super_silent_selected is expected


@pytest.mark.parametrize(
    "silent",
    [
        _silent_body(1, 0)[:19],  # field 0x45 missing
        bytes([0x07]) + _silent_body(1, 0)[1:],  # not a 0x05 body
        _silent_body(1, 2),  # level outside 0/1
    ],
)
def test_invalid_0x05_body_leaves_level_unknown(silent):
    assert _state(KJRH120L_SNAPSHOT_A, silent).super_silent_selected is None


def test_retained_0x05_keeps_level_only_while_enable_agrees_with_0x01():
    silent_on = _with(KJRH120L_SNAPSHOT_A, b21=1)

    agree = _state(silent_on, _silent_body(1, 1), retained=True)
    disagree = _state(KJRH120L_SNAPSHOT_A, _silent_body(1, 1), retained=True)
    polled = _state(KJRH120L_SNAPSHOT_A, _silent_body(1, 1))

    assert agree.super_silent_selected is True
    assert disagree.super_silent_selected is None
    assert polled.super_silent_selected is True


async def test_real_0x05_reply_passes_the_client_extract_path():
    client = ILetComfortClient()
    with patch.object(
        client, "async_query_hex_command", new_callable=AsyncMock, return_value=SILENT_RAW
    ) as query:
        body = await client.async_query_optional_probe("APPL1", KJRH120L_PROBE_CATALOGUE[0])

    query.assert_called_once_with("APPL1", "ffff050505ff")
    assert body == SILENT_REAL_BODY
    assert len(body) == 21
    assert body.hex(" ") == "05 fe 02 3a 02 45 00 0c 00 01 00 0c 00 0f 00 00 16 00 07 00 ff"
    assert _silent_body(0, 1) == SILENT_REAL_BODY
    state = _state(KJRH120L_SNAPSHOT_A, body)
    assert state.super_silent_selected is True


def test_0x05_reply_with_other_field_header_leaves_level_unknown():
    other = _with(SILENT_REAL_BODY, b3=0x26, b5=0x31)

    assert _state(KJRH120L_SNAPSHOT_A, other).super_silent_selected is None


@pytest.mark.parametrize("index", range(8))
async def test_client_rejects_a_0x05_reply_without_the_full_header(index):
    """Every byte of 05 fe 02 3a 02 45 00 0c is checked, not only body[3]/[5].
    The ApiError makes the probe runner disable 0x05 for the session."""
    raw = bytearray(int(x, 16) for x in SILENT_RAW.split(","))
    raw[10 + index] ^= 0x40
    client = ILetComfortClient()

    with (
        patch.object(
            client, "async_query_hex_command", new_callable=AsyncMock, return_value=raw.hex(",")
        ),
        pytest.raises(ApiError) as err,
    ):
        await client.async_query_optional_probe("APPL1", KJRH120L_PROBE_CATALOGUE[0])

    assert "21 body bytes" in str(err.value) or "unexpected" in str(err.value)
    assert raw[10:-1].hex() not in str(err.value).replace(",", "")
    assert _state(KJRH120L_SNAPSHOT_A, bytes(raw[10:-1])).super_silent_selected is None


def test_one_query_builder_for_the_probe_the_reads_and_the_write():
    adapter = get_adapter(KJRH120L_SN8)

    assert SILENT_QUERY == "ffff050505ff"
    assert [adapter.build_query(subtype) for subtype in (0x01, 0x02, 0x05)] == [
        "ffff010101ff",
        "ffff020202ff",
        SILENT_QUERY,
    ]
    with pytest.raises(ValueError):
        build_kjrh120l_query(0x100)


def test_silent_probe_has_its_own_fetcher_and_session_state():
    adapter = get_adapter(KJRH120L_SN8)
    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)

    silent_probe, unit_probe, hmi_probe = adapter.optional_probes(
        status, {}, zone1_latched=False
    )

    assert silent_probe.subtype == 0x05
    assert silent_probe.command == SILENT_QUERY
    assert silent_probe.validate is not None
    assert silent_probe.capability == "kjrh120l_silent"
    assert silent_probe.min_len == 20
    assert unit_probe.subtype == 0x10
    assert unit_probe.command == "ffff101010ff"
    assert unit_probe.validate is not None
    assert unit_probe.sanitize is not None
    assert unit_probe.capability == "kjrh120l_unit_params"
    assert hmi_probe.subtype == 0x0A
    assert hmi_probe.command == "ffff0a0a0aff"
    assert hmi_probe.requires == 0x10
    assert hmi_probe.validate is not None
    assert hmi_probe.capability == "kjrh120l_hmi_params"
    assert adapter.probe_catalogue == (silent_probe, unit_probe, hmi_probe)
    # A frame too short to carry body[21] omits the Silent probe but still asks for 0x10/0x0A.
    assert adapter.optional_probes(
        decode_kjrh120l_status(KJRH120L_SNAPSHOT_A[:20]), {}, zone1_latched=False
    ) == (unit_probe, hmi_probe)


def test_silent_probe_follows_the_zone1_gate():
    """Same evidence as the Silent entities: the latched Zone 1, or Zone 1 in
    this frame. A unit never seen with a Zone 1 is never asked for 0x05, 0x10 or 0x0A."""
    adapter = get_adapter(KJRH120L_SN8)
    zone1_on = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)
    zone1_off = decode_kjrh120l_status(KJRH120L_SNAPSHOT_B)

    assert len(adapter.optional_probes(zone1_on, {}, zone1_latched=False)) == 3
    assert adapter.optional_probes(zone1_off, {}, zone1_latched=False) == ()
    assert len(adapter.optional_probes(zone1_off, {}, zone1_latched=True)) == 3


def test_silent_level_command_needs_a_bool():
    with pytest.raises(ValueError, match="must be a bool"):
        SetSilentLevelCommand(super_silent=1)  # type: ignore[arg-type]


# --- Mode select: Auto --------------------------------------------------------


async def test_mode_select_auto_sends_captured_frame():
    entity = ILetComfortSelect(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b12=35)),
        KJRH120L_MODE_SELECT_DESCRIPTION,
    )

    await entity.async_select_option("auto")

    assert sent_commands(entity.coordinator) == ["00030105ff00040123ff"]


async def test_mode_select_auto_refused_without_setpoint():
    entity = ILetComfortSelect(
        _coordinator(KJRH120L_SNAPSHOT_A[:12]),
        KJRH120L_MODE_SELECT_DESCRIPTION,
    )

    with pytest.raises(HomeAssistantError):
        await entity.async_select_option("auto")

    entity.coordinator.async_execute_plan.assert_not_awaited()


@pytest.mark.parametrize("option", ["heat", "cool", "auto"])
async def test_mode_select_refused_while_curve_is_on(option):
    """body[12] holds the curve's target (52 against a fixed 35); a paired
    0x04 write would store it as the fixed setpoint."""
    entity = ILetComfortSelect(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b16=1, b12=52)),
        KJRH120L_MODE_SELECT_DESCRIPTION,
    )

    assert entity.current_option == "heat"
    with pytest.raises(HomeAssistantError, match="Turn Zone 1 Weather Curve off first"):
        await entity.async_select_option(option)

    entity.coordinator.async_execute_plan.assert_not_awaited()


@pytest.mark.parametrize(
    ("changes", "available", "reason"),
    [
        ({}, True, None),
        ({"b16": 1}, False, KJRH120L_RUN_MODE_CURVE_ACTIVE),
        ({"b16": 2}, False, KJRH120L_ZONE1_CURVE_UNKNOWN),
    ],
)
def test_curve_state_is_projected_for_zone1_target_and_mode(changes, available, reason):
    coordinator = _coordinator(_with(KJRH120L_SNAPSHOT_A, **changes))

    support = coordinator.entity_capabilities.kjrh120l_zone1_target

    assert support.exists is True
    assert support.available is available
    assert support.writable is available
    assert support.read_only_reason == reason
    assert ILetComfortKjrh120lZone1Setpoint(coordinator).available is available


def test_curve_reason_becomes_the_phone_app_reason_in_phone_app_mode():
    caps = get_adapter(KJRH120L_SN8).entity_capabilities(
        decode_kjrh120l_status(_with(KJRH120L_SNAPSHOT_A, b16=1)),
        ViewContext(kjrh120l_zone1_latched=True),
    )
    from custom_components.iletcomfort.protocols.views import read_only_capabilities

    read_only = read_only_capabilities(caps, ViewContext(writes_allowed=False))

    assert read_only.kjrh120l_zone1_target.read_only_reason == PHONE_APP_READ_ONLY
    assert read_only.kjrh120l_zone1_target.available is False
    assert read_only.kjrh120l_zone1.read_only_reason is None


def test_zone1_number_unavailable_in_auto_without_range():
    entity = ILetComfortKjrh120lZone1Setpoint(_coordinator(_with(KJRH120L_SNAPSHOT_A, b11=5)))

    assert entity.available is False


# --- Zone 1 weather curve -----------------------------------------------------


async def test_curve_switch_reads_body16_and_writes_field_36():
    off = ILetComfortSwitch(
        _coordinator(KJRH120L_SNAPSHOT_A), KJRH120L_ZONE1_CURVE_SWITCH_DESCRIPTION
    )
    on = ILetComfortSwitch(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b16=1)),
        KJRH120L_ZONE1_CURVE_SWITCH_DESCRIPTION,
    )

    await on.async_turn_off()
    await off.async_turn_on()

    assert off.is_on is False
    assert on.is_on is True
    assert sent_commands(on.coordinator) == ["00360100ff"]
    assert sent_commands(off.coordinator) == ["00360101ff"]
    assert on.unique_id == "APPL1_kjrh120l_zone1_curve"
    assert on.translation_key == "kjrh120l_zone1_curve"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, False),  # both bytes 0
        ({"b16": 1}, True),
        ({"b80": 1}, True),  # body[16] = 0, body[80] = 1
        ({"b16": 1, "b80": 1}, True),
        ({"b16": 2}, None),  # unknown value
        ({"b80": 2}, None),
    ],
)
def test_curve_state_reads_body16_and_body80(changes, expected):
    body = _with(KJRH120L_SNAPSHOT_A, **changes)

    assert len(KJRH120L_SNAPSHOT_A) == 94  # the captured 105-byte 0x01 frame
    assert _state(body).zone1_curve_enabled is expected
    assert (
        ILetComfortSwitch(_coordinator(body), KJRH120L_ZONE1_CURVE_SWITCH_DESCRIPTION).is_on
        is expected
    )


def test_curve_state_unknown_on_a_body_without_body80():
    assert _state(KJRH120L_SNAPSHOT_A[:80]).zone1_curve_enabled is None
    assert _state(KJRH120L_SNAPSHOT_A[:81]).zone1_curve_enabled is False


@pytest.mark.parametrize(
    "body",
    [
        _with(KJRH120L_SNAPSHOT_A, b16=2, b12=52),  # unknown curve byte
        _with(KJRH120L_SNAPSHOT_A, b80=1, b12=52),  # curve on in body[80] only
        KJRH120L_SNAPSHOT_A[:80],  # body[80] missing
    ],
)
@pytest.mark.parametrize("option", ["heat", "cool", "auto"])
async def test_mode_select_refused_unless_curve_known_off(body, option):
    """Fail closed: b16=2, b12=52 used to plan 00030103ff00040134ff."""
    entity = ILetComfortSelect(_coordinator(body), KJRH120L_MODE_SELECT_DESCRIPTION)

    with pytest.raises(HomeAssistantError, match="weather curve"):
        await entity.async_select_option(option)

    entity.coordinator.async_execute_plan.assert_not_awaited()


async def test_zone1_target_refused_while_curve_state_unknown():
    entity = ILetComfortKjrh120lZone1Setpoint(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b16=2, b12=52))
    )

    assert entity.available is False
    assert entity.native_value == 52.0
    with pytest.raises(HomeAssistantError, match="write refused"):
        await entity.async_set_native_value(50)

    entity.coordinator.async_execute_plan.assert_not_awaited()


@pytest.mark.parametrize("length", [6, 8, 21])
def test_silent_unknown_on_short_body_never_legacy_flag(length):
    """A KJRH-120L body without body[21] has no Silent state; the legacy
    ctrl_flag fallback (False) must not apply."""
    state = make_state(
        decode_kjrh120l_status(KJRH120L_SNAPSHOT_A[:length]), ITSSensors(), sn8=KJRH120L_SN8
    )

    assert state.silent_enabled is None
    switch = ILetComfortSwitch(
        _coordinator(KJRH120L_SNAPSHOT_A[:length]), KJRH120L_SILENT_SWITCH_DESCRIPTION
    )
    assert switch.is_on is None


async def test_zone1_target_unavailable_and_refused_while_curve_is_on():
    """The capture: curve 6 at -5 °C gave 52 on a fixed setpoint of 35. The
    entity is unavailable; the dialect still refuses a direct write."""
    entity = ILetComfortKjrh120lZone1Setpoint(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b16=1, b12=52))
    )

    assert entity.available is False
    assert entity.native_value == 52.0
    with pytest.raises(HomeAssistantError, match="weather curve is on"):
        await entity.async_set_native_value(50)

    entity.coordinator.async_execute_plan.assert_not_awaited()


# --- Fast DHW and TBH -----------------------------------------------------------


async def test_fast_dhw_switch_reads_body19_and_writes_field_0b():
    entity = ILetComfortSwitch(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b19=1)),
        KJRH120L_FAST_DHW_SWITCH_DESCRIPTION,
    )

    await entity.async_turn_on()
    await entity.async_turn_off()

    assert entity.is_on is True
    assert sent_commands(entity.coordinator) == ["000b0101ff", "000b0100ff"]
    assert entity.unique_id == "APPL1_kjrh120l_fast_dhw"
    assert entity.translation_key == "kjrh120l_fast_dhw"


async def test_tbh_switch_reads_body18_and_writes_field_0a():
    entity = ILetComfortSwitch(
        _coordinator(_with(KJRH120L_SNAPSHOT_A, b18=1)),
        KJRH120L_TBH_SWITCH_DESCRIPTION,
    )

    await entity.async_turn_on()
    await entity.async_turn_off()

    assert entity.is_on is True
    assert sent_commands(entity.coordinator) == ["000a0101ff", "000a0100ff"]
    assert entity.unique_id == "APPL1_kjrh120l_tbh"
    assert entity.translation_key == "kjrh120l_tbh"


async def test_dropped_fast_dhw_request_stays_off():
    """The unit acks 000b0101ff but drops it when the tank is not below the
    setpoint; the switch shows the read-back state, never an optimistic one."""
    coordinator = _coordinator(KJRH120L_SNAPSHOT_A)
    entity = ILetComfortSwitch(coordinator, KJRH120L_FAST_DHW_SWITCH_DESCRIPTION)

    await entity.async_turn_on()

    assert sent_commands(coordinator) == ["000b0101ff"]
    assert entity.is_on is False
    assert entity.assumed_state is False


# --- Silent -------------------------------------------------------------------


async def test_silent_switch_reads_body21_and_sends_whole_block():
    coordinator = _coordinator(_with(KJRH120L_SNAPSHOT_A, b21=1), _silent_body(1, 1))
    entity = ILetComfortSwitch(coordinator, KJRH120L_SILENT_SWITCH_DESCRIPTION)

    await entity.async_turn_off()
    await entity.async_turn_on()

    assert entity.is_on is True
    plans = [call.args[0] for call in coordinator.async_execute_plan.await_args_list]
    assert all(plan.fresh_read.command == SILENT_QUERY for plan in plans)
    assert sent_commands(coordinator, _silent_body(1, 1)) == [
        SET_SILENT_OFF_SUPER,
        SET_SUPER_SILENT,
    ]
    assert sent_commands(coordinator, _silent_body(0, 0)) == [
        # Off from an off state: 0x3a and both timer enables are already 0.
        "023a0100ff023b0100ff023c0100ff023d010cff023e0100ff023f010fff"
        "02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff",
        SET_SILENT_ON,
    ]
    assert entity.unique_id == "APPL1_kjrh120l_silent"
    assert entity.translation_key == "kjrh120l_silent"


async def test_silent_off_matches_the_app_capture_with_timer1_armed():
    """Third session of 2026-12-01: block 1,0,1,12,0,15,0,0,22,0,7,0 and the
    app's main Silent switch off sent 0x3a = 0 with 0x3c = 0."""
    coordinator = _coordinator(_with(KJRH120L_SNAPSHOT_A, b21=1))
    entity = ILetComfortSwitch(coordinator, KJRH120L_SILENT_SWITCH_DESCRIPTION)

    await entity.async_turn_off()

    assert sent_commands(coordinator, _silent_body(1, 0, timer1=1)) == [
        SET_SILENT_OFF_APP_TIMER1
    ]


@pytest.mark.parametrize(("timer1", "timer2"), [(1, 0), (0, 1), (1, 1)])
async def test_silent_off_clears_both_timer_enables_and_keeps_times(timer1, timer2):
    """The unit holds 0x3a at 1 while 0x3c or 0x41 is 1, so off clears both."""
    coordinator = _coordinator(_with(KJRH120L_SNAPSHOT_A, b21=1))
    entity = ILetComfortSwitch(coordinator, KJRH120L_SILENT_SWITCH_DESCRIPTION)

    await entity.async_turn_off()

    (sent,) = sent_commands(coordinator, _silent_body(1, 0, timer1=timer1, timer2=timer2))
    assert "023a0100ff" in sent
    assert "023c0100ff" in sent
    assert "02410100ff" in sent
    assert sent.endswith(SET_SILENT_ON[60:])  # times 12:00-15:00, 22:00-07:00 kept


async def test_silent_on_keeps_armed_timers():
    coordinator = _coordinator(KJRH120L_SNAPSHOT_A)
    entity = ILetComfortSwitch(coordinator, KJRH120L_SILENT_SWITCH_DESCRIPTION)

    await entity.async_turn_on()

    (sent,) = sent_commands(coordinator, _silent_body(0, 0, timer1=1, timer2=1))
    assert sent == (
        "023a0101ff023b0100ff023c0101ff023d010cff023e0100ff023f010fff"
        "02400100ff02410101ff02420116ff02430100ff02440107ff02450100ff"
    )


async def test_silent_write_refused_on_short_0x05_reply():
    coordinator = _coordinator(KJRH120L_SNAPSHOT_A)
    entity = ILetComfortSwitch(coordinator, KJRH120L_SILENT_SWITCH_DESCRIPTION)
    await entity.async_turn_on()

    with pytest.raises(ValueError, match="did not report its Silent settings"):
        sent_commands(coordinator, _silent_body(1, 0)[:19])


async def test_silent_level_select_reads_0x05_and_writes_level_only():
    coordinator = _coordinator(KJRH120L_SNAPSHOT_A, _silent_body(1, 0))
    entity = ILetComfortSelect(coordinator, KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION)

    assert entity.available is True
    assert entity.options == ["Silent", "Super silent"]
    assert entity.current_option == "Silent"

    await entity.async_select_option("Super silent")
    await entity.async_select_option("Silent")

    assert sent_commands(coordinator, _silent_body(1, 0)) == [
        SET_SUPER_SILENT,
        SET_SILENT_ON,
    ]
    assert entity.unique_id == "APPL1_kjrh120l_silent_level"
    assert entity.translation_key == "kjrh120l_silent_level"


async def test_silent_level_select_unavailable_without_0x05():
    """Without a polled 0x05 the level is unknown, but a write still reads
    0x05 fresh and is built only from that reply, never from a guess."""
    coordinator = _coordinator(KJRH120L_SNAPSHOT_A)
    entity = ILetComfortSelect(coordinator, KJRH120L_SILENT_LEVEL_SELECT_DESCRIPTION)

    assert entity.available is False
    assert entity.current_option is None

    await entity.async_select_option("Silent")

    (call,) = coordinator.async_execute_plan.await_args_list
    plan = call.args[0]
    assert plan.command is None
    assert plan.fresh_read.command == SILENT_QUERY
    with pytest.raises(ValueError, match="fresh device read"):
        plan.resolve(None)
    with pytest.raises(ValueError, match="did not report its Silent settings"):
        plan.resolve(SILENT_REAL_BODY[:19])
    # From the real reply (Silent off, Super silent) only 0x3b changes.
    assert plan.resolve(SILENT_REAL_BODY) == (
        "023a0100ff023b0100ff023c0100ff023d010cff023e0100ff023f010fff"
        "02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff"
    )


# --- Platform setup and the 0x05 probe ----------------------------------------

_NEW_ENTITIES = (
    ("switch", "APPL1_kjrh120l_zone1_curve"),
    ("switch", "APPL1_kjrh120l_fast_dhw"),
    ("switch", "APPL1_kjrh120l_tbh"),
    ("switch", "APPL1_kjrh120l_silent"),
    ("select", "APPL1_kjrh120l_silent_level"),
)


@pytest.fixture
def mock_client():
    with (
        patch("custom_components.iletcomfort.coordinator.ILetComfortClient") as cls,
        patch(
            "custom_components.iletcomfort.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        client = cls.return_value
        client.access_token = "tok"
        client.async_login = AsyncMock(return_value={"accessToken": "tok"})
        client.async_query_sensors = AsyncMock(return_value=ITSSensors())
        bind_optional_probes(client, {0x05: SILENT_REAL_BODY})
        yield client


async def _setup(hass: HomeAssistant, client: MagicMock, body: bytes, *, latched: bool):
    data = {
        CONF_EMAIL: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_APPLIANCE_CODE: "APPL1",
        CONF_REGION: REGION_US,
    }
    if latched:
        data[CONF_KJRH120L_ZONE1_CAPABLE] = True
    entry = MockConfigEntry(domain=DOMAIN, unique_id="user@example.com:APPL1", data=data, version=2)
    entry.add_to_hass(hass)
    client.async_list_appliances = AsyncMock(
        return_value=[{"applianceCode": "APPL1", "sn8": KJRH120L_SN8}]
    )
    client.async_query_status = AsyncMock(
        return_value=get_adapter(KJRH120L_SN8).decode_status(
            decode_its_status(bytearray(body))
        )
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _entity_ids(hass: HomeAssistant) -> dict[str, str | None]:
    registry = er.async_get(hass)
    return {
        unique_id: registry.async_get_entity_id(platform, DOMAIN, unique_id)
        for platform, unique_id in _NEW_ENTITIES
    }


async def test_latched_dual_unit_gets_new_entities_and_probes_0x05(
    hass: HomeAssistant, mock_client
):
    await _setup(hass, mock_client, KJRH120L_SNAPSHOT_B, latched=True)

    ids = _entity_ids(hass)
    assert all(ids.values())
    for unique_id in (
        "APPL1_kjrh120l_zone1_curve",
        "APPL1_kjrh120l_fast_dhw",
        "APPL1_kjrh120l_tbh",
        "APPL1_kjrh120l_silent",
    ):
        assert hass.states.get(ids[unique_id]).state == STATE_OFF
    assert hass.states.get(ids["APPL1_kjrh120l_silent_level"]).state == "Super silent"
    probed_caps = [
        call.args[1].capability
        for call in mock_client.async_query_optional_probe.call_args_list
    ]
    assert probed_caps == ["kjrh120l_silent", "kjrh120l_unit_params"]
    mock_client.async_send_hex_command.assert_not_called()


async def test_rejected_0x05_leaves_level_unavailable(hass: HomeAssistant, mock_client):
    from custom_components.iletcomfort.api import ApiError

    bind_optional_probes(
        mock_client,
        {0x05: ApiError("code=1214"), 0x10: ApiError("code=1214")},
    )
    entry = await _setup(hass, mock_client, KJRH120L_SNAPSHOT_B, latched=True)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    ids = _entity_ids(hass)
    assert hass.states.get(ids["APPL1_kjrh120l_silent_level"]).state == STATE_UNAVAILABLE
    assert hass.states.get(ids["APPL1_kjrh120l_silent"]).state == STATE_OFF
    # Both probes disabled for the session after their first rejection.
    assert mock_client.async_query_optional_probe.call_count == 2
    assert coordinator.probe_runner.probe("kjrh120l_silent").supported is False
    assert coordinator.probe_runner.probe("kjrh120l_unit_params").supported is False
    assert coordinator.probe_runner.probe("atw_silent").supported is None


# Real SOLIUS AEROBOX R290 (17100003) 0x10 body from issue #413 (2026-12-05,
# serial bytes body[140:] zeroed; app screenshot 11s later: 48 °C outlet).
SOLIUS_413_0X10_BODY = bytes.fromhex(
    "10fe0438050800ee2903350601c4c809eff47f030000000700e3000d0a01"
    + "00" * 20
    + "01000000000000000000010000000000000000000000000001010001000000"
    + "f4dded057f7f7f7f00078001e0c906013825e030ff008d0c020f000400ff"
    + "00ff3a0000382200010a8700001037000049d800a7019b0000e2e61921"
    + "00" * 107
)

# Real Inventor MX290-10S (17100003) 248-byte 0x10 and 202-byte 0x0A bodies
# from issue #131 (2026-12-08, serial bytes body[140:] zeroed, paired with
# wired controller readout).
INVENTOR_131_0X10_BODY = bytes.fromhex(
    "10fe0438050900ef2103370601c2c40ef5f87f030000000500e0000a0a01"
    + "00" * 20
    + "01000000000000000000010000000000000000000000000001010001000000"
    + "f8ddf409dd7ff77f00079401a4c506013825dcffff006f0c014f000000ff"
    + "00ff2d000113050003299c000113050003299c008800f000026eec3028"
    + "00" * 108
)
INVENTOR_131_0X0A_BODY = bytes.fromhex(
    "0afe050a056300c10100c421fb01750173017b"
    + "00" * 38
    + "0c3634ffffff0016241a0b173634ffffff0016241a0b173634ffffff0016"
    + "1c1a0b173634ffffff00161c1a0b173634ffffff0016161a0b173634ffff"
    + "ff0016161a0b174533ffffffffffffffffffff4533ffffffffffffffffffff"
    + "4533ffffffffffffffffffff4533ffffffffffffffffffff4533ffffffffff"
    + "ffffffffff4533ffffffffffffffffffff0000000002ff"
)


def test_kjrh120l_0x10_decodes_solius_413_water_outlet_and_guards():
    from custom_components.iletcomfort.protocols import OverlayContext
    from custom_components.iletcomfort.protocols.kjrh120l import (
        apply_kjrh120l_unit_params,
        validate_kjrh120l_unit_params,
    )

    assert len(SOLIUS_413_0X10_BODY) == 247
    validate_kjrh120l_unit_params(SOLIUS_413_0X10_BODY)

    base_status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)
    base_sensors = ITSSensors(t4_temp=4.0)
    up_status, updated = apply_kjrh120l_unit_params(
        base_status, base_sensors, SOLIUS_413_0X10_BODY, retained=False
    )
    assert updated is not None
    assert up_status.comp_frq == 41
    assert up_status.comp_running is True
    assert up_status.fan_speed_rpm == 530
    assert up_status.comp_current == 7
    assert up_status.exv_drg == 104
    assert up_status.pressure_h == 1920
    assert up_status.pressure_l == 480
    assert up_status.unit_capacity_kw == 5.27
    assert up_status.total_kwh == 143.7
    assert up_status.total_thermal_kwh == 682
    assert updated.t3_temp == 0.0
    assert updated.t4_temp == 4.0
    assert updated.tp_temp == 69.0
    assert updated.twin_temp == 43.0
    assert updated.twout_temp == 48.0
    assert updated.odu_voltage == 227
    assert updated.t1_temp == 48.0
    assert updated.t2_temp == 41.0
    assert updated.t2b_temp == 65.0
    assert updated.buffer_tank_temp is None  # 0x7F sentinel (no buffer tank)
    assert updated.suction_temp == 5.0
    assert updated.dc_voltage == 370
    assert updated.tf_temp == 28.0
    assert updated.water_flow == 141

    # t4_temp falls back to 0x10 body[14] only when 0x01 left t4_temp None.
    _, fallback_sensors = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), SOLIUS_413_0X10_BODY, retained=False
    )
    assert fallback_sensors is not None and fallback_sensors.t4_temp == 4.0
    _, keep_t4 = apply_kjrh120l_unit_params(
        base_status, ITSSensors(t4_temp=12.0), SOLIUS_413_0X10_BODY, retained=False
    )
    assert keep_t4 is not None and keep_t4.t4_temp == 12.0

    # Retained push rebuild in phone-app mode clears already-populated live 0x10
    # telemetry (P2, #366, #372), while HA-primary regular polling keeps it.
    ret_status, retained = apply_kjrh120l_unit_params(
        up_status, updated, SOLIUS_413_0X10_BODY, retained=True
    )
    assert ret_status.comp_frq is None
    assert ret_status.comp_running is None
    assert ret_status.fan_speed_rpm is None
    assert ret_status.comp_current is None
    assert ret_status.exv_drg is None
    assert ret_status.pressure_h is None
    assert ret_status.pressure_l is None
    assert ret_status.unit_capacity_kw is None
    # Cumulative lifetime energy counters survive retained push rebuilds (P2),
    # including when rebuilding from a fresh base_status with None counters.
    assert ret_status.total_kwh == 143.7
    assert ret_status.total_thermal_kwh == 682
    fresh_ret, _ = apply_kjrh120l_unit_params(
        base_status, base_sensors, SOLIUS_413_0X10_BODY, retained=True
    )
    assert fresh_ret.comp_frq is None
    assert fresh_ret.exv_drg is None
    assert fresh_ret.total_kwh == 143.7
    assert fresh_ret.total_thermal_kwh == 682
    # Retained rebuild with an invalid 0x10 frame still clears live fields.
    bad_ret, bad_ret_s = apply_kjrh120l_unit_params(
        up_status, updated, b"\x10\xfe\x99\x99", retained=True
    )
    assert bad_ret.comp_frq is None and bad_ret.exv_drg is None
    assert bad_ret_s is not None and bad_ret_s.twout_temp is None
    assert retained is not None
    assert retained.twout_temp is None
    assert retained.twin_temp is None
    assert retained.t3_temp is None
    assert retained.tp_temp is None
    assert retained.odu_voltage is None
    assert retained.water_flow is None
    assert retained.t4_temp == 4.0  # preserved from 0x01

    adapter = get_adapter(KJRH120L_SN8)
    phone_status, phone_sensors = adapter.apply_overlays(
        up_status,
        updated,
        {0x10: SOLIUS_413_0X10_BODY, 0x0A: INVENTOR_131_0X0A_BODY},
        retained_subtypes=True,
        energy_notify=None,
        context=None,
    )
    assert phone_status.comp_frq is None
    assert phone_status.exv_drg is None
    assert phone_status.total_kwh == 143.7
    assert phone_status.total_thermal_kwh == 682
    assert phone_status.comp_run_minutes is None
    assert phone_status.comp_total_run_hours == 373  # cumulative survives retained
    assert phone_sensors is not None and phone_sensors.twout_temp is None
    reg_status, regular_sensors = adapter.apply_overlays(
        base_status,
        base_sensors,
        {0x10: SOLIUS_413_0X10_BODY, 0x0A: INVENTOR_131_0X0A_BODY},
        retained_subtypes=True,
        energy_notify=None,
        context=OverlayContext(regular_polling=True),
    )
    assert reg_status.comp_frq == 41
    assert reg_status.comp_run_minutes == 8699
    assert reg_status.comp_total_run_hours == 373
    assert regular_sensors is not None and regular_sensors.twout_temp == 48.0
    assert adapter.project_state(reg_status, regular_sensors).climate_current_temperature == 48.0
    assert adapter.project_state(reg_status, ITSSensors(twin_temp=43.0)).climate_current_temperature == 43.0
    assert adapter.project_state(reg_status, None).climate_current_temperature is None

    # None sensors still updates status without crashing.
    none_status, none_sensors = apply_kjrh120l_unit_params(
        base_status, None, SOLIUS_413_0X10_BODY, retained=False
    )
    assert none_status.comp_frq == 41
    assert none_sensors is None

    # Short body, wrong start register, end < start, and bad payload length fail.
    with pytest.raises(ValueError, match="unit-parameters layout"):
        validate_kjrh120l_unit_params(SOLIUS_413_0X10_BODY[:17])
    for idx, val in ((2, 0x99), (4, 0x03), (7, 0xEF)):
        bad = bytearray(SOLIUS_413_0X10_BODY)
        bad[idx] = val
        with pytest.raises(ValueError, match="unit-parameters layout"):
            validate_kjrh120l_unit_params(bytes(bad))
        bad_st, bad_out = apply_kjrh120l_unit_params(
            base_status, base_sensors, bytes(bad), retained=False
        )
        assert bad_st.comp_frq is None
        assert bad_out is not None and bad_out.twout_temp is None

    # Out-of-range temps, 0x7F/0xFF/0xFFFF sentinels, and 0 Hz compressor idle.
    for raw_oob in (0xAF, 0x29):  # -21 °C, 101 °C
        oob_body = bytearray(SOLIUS_413_0X10_BODY)
        oob_body[17] = raw_oob
        _, oob_out = apply_kjrh120l_unit_params(
            base_status, base_sensors, bytes(oob_body), retained=False
        )
        assert oob_out is not None and oob_out.twout_temp is None

    sent_body = bytearray(SOLIUS_413_0X10_BODY)
    sent_body[8] = 0xFF
    sent_body[10] = 0xFF
    sent_body[17] = 0x7F
    sent_body[23] = 0xFF
    sent_body[24:26] = b"\xff\xff"
    sent_body[26:28] = b"\xff\xff"
    sent_body[90:94] = b"\xff\xff\xff\xff"
    sent_body[98] = 0xFF
    sent_body[102:104] = b"\xff\xff"
    sent_body[105:107] = b"\xff\xff"
    sent_body[114:118] = b"\xff\xff\xff\xff"
    sent_body[118:122] = b"\x00\x00\x00\x00"
    sent_st, sent_out = apply_kjrh120l_unit_params(
        base_status, base_sensors, bytes(sent_body), retained=False
    )
    assert sent_st.comp_frq is None
    assert sent_st.comp_running is None
    assert sent_st.fan_speed_rpm is None
    assert sent_st.comp_current is None
    assert sent_st.exv_drg is None
    assert sent_st.pressure_h is None
    assert sent_st.pressure_l is None
    assert sent_st.unit_capacity_kw is None
    assert sent_st.total_kwh is None
    assert sent_st.total_thermal_kwh is None
    # Symmetric zero / 0xFFFFFFFF sentinels on energy counters stay None.
    sym_body = bytearray(SOLIUS_413_0X10_BODY)
    sym_body[114:118] = b"\x00\x00\x00\x00"
    sym_body[118:122] = b"\xff\xff\xff\xff"
    sym_st, _ = apply_kjrh120l_unit_params(
        base_status, base_sensors, bytes(sym_body), retained=False
    )
    assert sym_st.total_kwh is None
    assert sym_st.total_thermal_kwh is None
    assert sent_out is not None
    assert sent_out.twout_temp is None
    assert sent_out.odu_voltage is None
    assert sent_out.dc_voltage is None
    assert sent_out.water_flow is None

    idle_body = bytearray(SOLIUS_413_0X10_BODY)
    idle_body[8] = 0
    idle_st, _ = apply_kjrh120l_unit_params(
        base_status, base_sensors, bytes(idle_body), retained=False
    )
    assert idle_st.comp_frq == 0
    assert idle_st.comp_running is False


def test_kjrh120l_0x10_248byte_inventor_and_0x0a_hmi_params():
    from custom_components.iletcomfort.protocols.kjrh120l import (
        apply_kjrh120l_hmi_params,
        apply_kjrh120l_unit_params,
        validate_kjrh120l_hmi_params,
        validate_kjrh120l_unit_params,
    )

    assert len(INVENTOR_131_0X10_BODY) == 248
    assert len(INVENTOR_131_0X0A_BODY) == 202
    validate_kjrh120l_unit_params(INVENTOR_131_0X10_BODY)
    validate_kjrh120l_hmi_params(INVENTOR_131_0X0A_BODY)

    base_status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)
    status, sensors = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), INVENTOR_131_0X10_BODY, retained=False
    )
    assert sensors is not None
    assert status.comp_frq == 33
    assert status.comp_running is True
    assert status.fan_speed_rpm == 550
    assert status.comp_current == 5
    assert status.exv_drg == 80
    assert status.pressure_h == 1940
    assert status.pressure_l == 420
    assert status.unit_capacity_kw == 3.35
    assert status.total_kwh == 704.05
    assert status.total_thermal_kwh == 2072
    assert sensors.t3_temp == -2.0
    assert sensors.t4_temp == 0.0
    assert sensors.tp_temp == 74.0
    assert sensors.twin_temp == 49.0
    assert sensors.twout_temp == 52.0
    assert sensors.odu_voltage == 224
    assert sensors.t1_temp == 52.0
    assert sensors.t2_temp == 48.0
    assert sensors.t2b_temp == 69.0
    assert sensors.buffer_tank_temp == 51.0
    assert sensors.suction_temp == 1.0
    assert sensors.dc_voltage == 370
    assert sensors.tf_temp == 24.0
    assert sensors.water_flow == 111

    # Trailer byte (0xFF) is never read as payload on shorter valid 0x10/0x0A frames.
    def _framed_0x10(payload_len: int) -> bytes:
        body = bytearray(8 + payload_len + 1)
        body[:4] = bytes.fromhex("10fe0438")
        body[4:6] = (0x0438 + payload_len).to_bytes(2, "big")
        body[6:8] = payload_len.to_bytes(2, "big")
        copy_n = min(payload_len, len(INVENTOR_131_0X10_BODY) - 9)
        body[8 : 8 + copy_n] = INVENTOR_131_0X10_BODY[8 : 8 + copy_n]
        body[-1] = 0xFF
        return bytes(body)

    # 18-byte 0x10 (payload_len=9, body[17]==0xFF trailer) must be rejected;
    # 19-byte 0x10 (payload_len=10, body[17]=twout, body[18]=0xFF) is valid.
    with pytest.raises(ValueError, match="unit-parameters layout"):
        validate_kjrh120l_unit_params(_framed_0x10(9))
    short_19 = _framed_0x10(10)
    validate_kjrh120l_unit_params(short_19)
    st_19, sens_19 = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), short_19, retained=False
    )
    assert st_19.comp_frq == 33
    assert st_19.comp_current is None
    assert st_19.pressure_h is None
    assert st_19.unit_capacity_kw is None
    assert sens_19 is not None and sens_19.twout_temp == 52.0
    assert sens_19.odu_voltage is None and sens_19.t1_temp is None

    # 82-byte 0x10 (body[81]==0xFF trailer) must not decode 0xFF as t1_temp=59 C;
    # 107-byte 0x10 (body[106]==0xFF trailer) must not fold 0xFF into capacity.
    _, sens_82 = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), _framed_0x10(73), retained=False
    )
    assert sens_82 is not None and sens_82.t1_temp is None
    st_107, _ = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), _framed_0x10(98), retained=False
    )
    assert st_107.unit_capacity_kw is None
    # Trailer byte boundaries for exv_drg (body[27]), total_kwh (body[117]),
    # and total_thermal_kwh (body[121]) must never fold the 0xFF trailer in.
    st_28, _ = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), _framed_0x10(19), retained=False
    )
    assert st_28.exv_drg is None
    st_118, _ = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), _framed_0x10(109), retained=False
    )
    assert st_118.total_kwh is None
    st_122, _ = apply_kjrh120l_unit_params(
        base_status, ITSSensors(), _framed_0x10(113), retained=False
    )
    assert st_122.total_kwh == 704.05
    assert st_122.total_thermal_kwh is None

    def _framed_0x0a(payload_len: int) -> bytes:
        body = bytearray(8 + payload_len + 1)
        body[:4] = bytes.fromhex("0afe050a")
        body[4:6] = (0x050A + payload_len).to_bytes(2, "big")
        body[6:8] = payload_len.to_bytes(2, "big")
        copy_n = min(payload_len, len(INVENTOR_131_0X0A_BODY) - 9)
        body[8 : 8 + copy_n] = INVENTOR_131_0X0A_BODY[8 : 8 + copy_n]
        body[-1] = 0xFF
        return bytes(body)

    # 17-byte 0x0A (body[16]==0xFF trailer) rejected; 18-byte 0x0A accepted.
    with pytest.raises(ValueError, match="HMI-parameters layout"):
        validate_kjrh120l_hmi_params(_framed_0x0a(8))
    short_18_0a = _framed_0x0a(9)
    validate_kjrh120l_hmi_params(short_18_0a)
    hmi_18 = apply_kjrh120l_hmi_params(status, short_18_0a, live=True)
    assert hmi_18.comp_run_minutes == 8699
    assert hmi_18.comp_total_run_hours == 373
    assert hmi_18.fan_total_run_hours == 371

    # 0x0A HMI parameters: live populates run minutes + cumulative hours;
    # retained rebuild from an already-populated snapshot clears run minutes (P2).
    hmi_live = apply_kjrh120l_hmi_params(status, INVENTOR_131_0X0A_BODY, live=True)
    assert hmi_live.comp_run_minutes == 8699
    assert hmi_live.comp_total_run_hours == 373
    assert hmi_live.fan_total_run_hours == 371

    hmi_retained = apply_kjrh120l_hmi_params(hmi_live, INVENTOR_131_0X0A_BODY, live=False)
    assert hmi_retained.comp_run_minutes is None
    assert hmi_retained.comp_total_run_hours == 373
    assert hmi_retained.fan_total_run_hours == 371

    # 0 and 0xFFFF sentinels never overwrite TOTAL_INCREASING run hours;
    # comp_run_minutes accepts 0 and clears 0xFFFF.
    zero_hmi = bytearray(INVENTOR_131_0X0A_BODY)
    zero_hmi[11:17] = b"\x00\x00\x00\x00\x00\x00"
    z_out = apply_kjrh120l_hmi_params(hmi_live, bytes(zero_hmi), live=True)
    assert z_out.comp_run_minutes == 0
    assert z_out.comp_total_run_hours == 373
    assert z_out.fan_total_run_hours == 371

    ff_hmi = bytearray(INVENTOR_131_0X0A_BODY)
    ff_hmi[11:17] = b"\xff\xff\xff\xff\xff\xff"
    ff_out = apply_kjrh120l_hmi_params(hmi_live, bytes(ff_hmi), live=True)
    assert ff_out.comp_run_minutes is None
    assert ff_out.comp_total_run_hours == 373
    assert ff_out.fan_total_run_hours == 371

    # Invalid 0x0A headers/lengths are rejected cleanly.
    with pytest.raises(ValueError, match="HMI-parameters layout"):
        validate_kjrh120l_hmi_params(INVENTOR_131_0X0A_BODY[:16])
    for idx, val in ((2, 0x99), (4, 0x04), (7, 0xC2)):
        bad = bytearray(INVENTOR_131_0X0A_BODY)
        bad[idx] = val
        with pytest.raises(ValueError, match="HMI-parameters layout"):
            validate_kjrh120l_hmi_params(bytes(bad))
        assert apply_kjrh120l_hmi_params(status, bytes(bad), live=True) is status


async def test_kjrh120l_0x10_populates_water_outlet_and_masks_serial(
    hass: HomeAssistant, mock_client
):
    body_with_serial = bytearray(INVENTOR_131_0X10_BODY)
    body_with_serial[140:150] = b"SECRET1234"
    bind_optional_probes(
        mock_client,
        {
            0x05: SILENT_REAL_BODY,
            0x10: bytes(body_with_serial),
            0x0A: INVENTOR_131_0X0A_BODY,
        },
    )
    entry = await _setup(hass, mock_client, KJRH120L_SNAPSHOT_A, latched=True)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    assert coordinator.data is not None
    assert coordinator.data.sensors is not None
    assert coordinator.data.sensors.twout_temp == 52.0
    assert coordinator.data.sensors.twin_temp == 49.0
    assert coordinator.data.compressor_frequency == 33
    assert coordinator.data.compressor_running is True
    assert coordinator.data.compressor_run_hours == 373
    assert coordinator.data.compressor_run_minutes == 8699
    assert coordinator.data.fan_speed_rpm == 550
    assert coordinator.data.compressor_current == 5
    assert coordinator.data.buffer_tank_temp == 51.0
    assert coordinator.data.suction_temp == 1.0
    assert coordinator.data.dc_bus_voltage == 370
    assert coordinator.data.water_flow_m3h == 1.11
    assert coordinator.data.heat_pump_capacity_kw == 3.35
    # Serial tail body[140:] must be zeroed before storage/diagnostics.
    stored_0x10 = coordinator.data.raw_frames[0x10]
    assert b"SECRET1234" not in stored_0x10
    assert stored_0x10[140:] == bytes(len(stored_0x10) - 140)
    registry = er.async_get(hass)
    for key, expected_state in (
        ("APPL1_water_outlet", "52.0"),
        ("APPL1_water_inlet", "49.0"),
        ("APPL1_condenser", "-2.0"),
        ("APPL1_evaporator", "48.0"),
        ("APPL1_plate_hx", "74.0"),
        ("APPL1_refrigerant", "24.0"),
        ("APPL1_compressor_freq", "33"),
        ("APPL1_pressure_high", "1940"),
        ("APPL1_pressure_low", "420"),
        ("APPL1_odu_voltage", "224"),
        ("APPL1_comp_run_hours", "373"),
    ):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, key)
        assert entity_id is not None, f"missing sensor {key}"
        assert hass.states.get(entity_id).state == expected_state
    comp_running_id = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, "APPL1_compressor_running"
    )
    assert comp_running_id is not None
    assert hass.states.get(comp_running_id).state == "on"


async def test_kjrh120l_0x0a_not_queried_when_0x10_rejected(
    hass: HomeAssistant, mock_client
):
    from custom_components.iletcomfort.api import ApiError

    bind_optional_probes(
        mock_client,
        {
            0x05: SILENT_REAL_BODY,
            0x10: ApiError("code=1214"),
            0x0A: INVENTOR_131_0X0A_BODY,
        },
    )
    entry = await _setup(hass, mock_client, KJRH120L_SNAPSHOT_A, latched=True)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    probed = [call.args[1].subtype for call in mock_client.async_query_optional_probe.call_args_list]
    assert 0x10 in probed
    assert 0x0A not in probed
    assert coordinator.probe_runner.probe("kjrh120l_unit_params").supported is False
    assert coordinator.probe_runner.probe("kjrh120l_hmi_params").supported is None


async def test_kjrh120l_0x0a_rejection_keeps_0x10_telemetry(
    hass: HomeAssistant, mock_client
):
    from custom_components.iletcomfort.api import ApiError

    bind_optional_probes(
        mock_client,
        {
            0x05: SILENT_REAL_BODY,
            0x10: INVENTOR_131_0X10_BODY,
            0x0A: ApiError("code=1214"),
        },
    )
    entry = await _setup(hass, mock_client, KJRH120L_SNAPSHOT_A, latched=True)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    assert coordinator.probe_runner.probe("kjrh120l_unit_params").supported is True
    assert coordinator.probe_runner.probe("kjrh120l_hmi_params").supported is False
    assert coordinator.data is not None
    assert coordinator.data.water_outlet_temp == 52.0
    assert coordinator.data.compressor_frequency == 33
    assert coordinator.data.compressor_run_hours is None
    assert coordinator.data.compressor_run_minutes is None


async def test_never_dual_unit_gets_no_new_entities(hass: HomeAssistant, mock_client):
    await _setup(hass, mock_client, KJRH120L_SNAPSHOT_B, latched=False)

    assert not any(_entity_ids(hass).values())
    mock_client.async_query_optional_probe.assert_not_called()


def test_cool_mode_zone1_curve_reads_body79_and_writes_0x35():
    """Cool mode uses body[79] / field 0x35 (Lua L1116), not heat curve body[80]."""
    from custom_components.iletcomfort.commands import SetZoneCurveCommand
    from custom_components.iletcomfort.protocols.write import WriteContext

    body = bytearray(KJRH120L_SNAPSHOT_A)
    body[11] = 2  # Cool mode
    body[16] = 0  # zone1_curve_state
    body[79] = 0  # zone1_cool_curve_state = OFF
    body[80] = 1  # zone1_heat_curve_state = ON (must NOT bleed into Cool mode)

    status = decode_kjrh120l_status(body)
    kjrh = kjrh120l_status(status)
    assert kjrh.zone1_curve is False

    adapter = get_adapter(KJRH120L_SN8)
    plan_on = adapter.plan_write(
        SetZoneCurveCommand(zone=1, enabled=True),
        WriteContext(status=status, kjrh120l_zone1_latched=True),
    )
    assert plan_on.command == "00350101ff"

    body[79] = 1  # zone1_cool_curve_state = ON
    status_on = decode_kjrh120l_status(body)
    assert kjrh120l_status(status_on).zone1_curve is True


def test_silent_0x05_accepts_level_3_without_disabling_probe():
    """Lua L6158 allows level_3 (0x02); do not reject the block or fake super_silent."""
    from custom_components.iletcomfort.protocols.kjrh120l import (
        apply_kjrh120l_silent,
        kjrh120l_silent_block,
        kjrh120l_status,
    )

    level3_body = _silent_body(1, 2)
    block = kjrh120l_silent_block(level3_body)
    assert block[0x3B] == 2

    status = decode_kjrh120l_status(KJRH120L_SNAPSHOT_A)
    overlaid = apply_kjrh120l_silent(status, level3_body, retained=False)
    assert kjrh120l_status(overlaid).super_silent is None


def test_dhw_power_invalid_sentinel_is_unknown():
    """body[10] == 0xFF must not decode as dhw_power=True."""
    body = bytearray(KJRH120L_SNAPSHOT_A)
    body[10] = 0xFF
    status = decode_kjrh120l_status(body)
    assert kjrh120l_status(status).dhw_power is None

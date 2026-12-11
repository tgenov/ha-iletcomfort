"""The ATW subtype 0x10 reply holds the unit serial; it must never be kept.

The 0x10 body has the unit serial in ASCII at body[160..191] and another
string block at body[96..159]. No decoded field is at or after body[96]. The
integration zeroes body[96:] before the frame is stored, and every log line
or error text shows only the masked form. The serial in these tests is fake.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.iletcomfort.api import (
    ApiError,
    ILetComfortClient,
    ITSSensors,
    decode_its_sensors,
)
from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
from custom_components.iletcomfort.protocols import get_adapter
from custom_components.iletcomfort.protocols.atw import (
    ATW_PROBE_CATALOGUE,
    ATW_UNIT_PARAMS_MASK_START,
    apply_atw_unit_params,
    decode_atw_status,
    mask_atw_unit_params_serial,
)
from custom_components.iletcomfort.protocols.profile import ATW_SN8, ModelProfile
from custom_components.iletcomfort.protocols.read import c3_sensors_read_plan
from custom_components.iletcomfort.protocols.redact import (
    redact_frame_for_log,
    redact_frame_hex_for_log,
)
from custom_components.iletcomfort.protocols.write import FreshRead, read_fresh_body
from tests.probe_helpers import bind_optional_probes
from tests.test_atw_unit_params import (
    FAKE_ATW_SERIAL,
    NORDIS_HMI_PARAMS_0X0A,
    NORDIS_UNIT_PARAMS_0X10,
    NORDIS_UNIT_PARAMS_0X10_FULL,
)
from tests.test_dialect_profiles import (
    ATW_PLACEHOLDER_SENSORS_BODY,
    NORDIS_ATW_STATUS_FRAMES,
)
from tests.test_kjr86t3 import FAKE_SERIAL as FAKE_KJR_SERIAL
from tests.test_kjr86t3 import ISSUE130_TABLE_1000


def _frame(body: bytes) -> bytes:
    frame = bytes([0xAA, (len(body) + 10) & 0xFF, 0xC3, 0, 0, 0, 0, 0, 0, 0x03])
    frame += body
    return frame + bytes([(~sum(frame[1:]) + 1) & 0xFF])


def _assert_no_serial(text: str) -> None:
    flat = text.replace(",", "").replace(" ", "").lower()
    assert FAKE_ATW_SERIAL.decode() not in text
    assert FAKE_ATW_SERIAL.hex() not in flat


def test_mask_zeroes_the_string_area_and_keeps_the_length() -> None:
    masked = mask_atw_unit_params_serial(NORDIS_UNIT_PARAMS_0X10_FULL)
    assert ATW_UNIT_PARAMS_MASK_START == 96
    assert len(masked) == len(NORDIS_UNIT_PARAMS_0X10_FULL)
    assert masked[:96] == NORDIS_UNIT_PARAMS_0X10_FULL[:96]
    assert masked[96:] == bytes(len(masked) - 96)
    assert FAKE_ATW_SERIAL not in masked
    # A short body (all corpus frames are 96 bytes or fewer) is not changed.
    assert mask_atw_unit_params_serial(NORDIS_UNIT_PARAMS_0X10) == (
        NORDIS_UNIT_PARAMS_0X10
    )


def _atw_base() -> tuple:
    status = decode_atw_status(NORDIS_ATW_STATUS_FRAMES["issue132"])
    sensors = get_adapter(ModelProfile.ATW).decode_sensors(
        decode_its_sensors(ATW_PLACEHOLDER_SENSORS_BODY), status
    )
    return status, sensors


def test_full_frame_decodes_the_same_values_and_keeps_no_serial() -> None:
    status, sensors = _atw_base()
    short_status, short_sensors = apply_atw_unit_params(
        NORDIS_UNIT_PARAMS_0X10, status, sensors
    )
    full_status, full_sensors = apply_atw_unit_params(
        NORDIS_UNIT_PARAMS_0X10_FULL, status, sensors
    )
    assert full_status == short_status
    assert {
        k: v for k, v in vars(full_sensors).items() if k != "raw_body"
    } == {k: v for k, v in vars(short_sensors).items() if k != "raw_body"}
    raw = bytes(full_sensors.raw_body)
    assert len(raw) == 200
    assert FAKE_ATW_SERIAL not in raw


def test_redact_frame_for_log_masks_0x10_and_kjr_table_1000() -> None:
    frame = _frame(NORDIS_UNIT_PARAMS_0X10_FULL)
    redacted = redact_frame_for_log(frame)
    assert FAKE_ATW_SERIAL in frame
    assert FAKE_ATW_SERIAL not in redacted
    assert len(redacted) == len(frame)
    kjr = _frame(ISSUE130_TABLE_1000)
    assert FAKE_KJR_SERIAL not in redact_frame_for_log(kjr)
    # Other frames are returned unchanged (the same object).
    other = _frame(NORDIS_HMI_PARAMS_0X0A)
    assert redact_frame_for_log(other) is other
    assert redact_frame_for_log(b"\xaa\x0b") == b"\xaa\x0b"
    _assert_no_serial(redact_frame_hex_for_log(frame.hex()))
    assert redact_frame_hex_for_log(other.hex().upper()) == other.hex()
    assert redact_frame_hex_for_log("NOT-HEX") == "not-hex"


async def test_client_masks_the_0x10_reply_and_its_debug_log(caplog) -> None:
    from unittest.mock import AsyncMock

    client = ILetComfortClient(api_base="https://eu.dollin.net")
    unit_probe = next(p for p in ATW_PROBE_CATALOGUE if p.subtype == 0x10)
    with (
        caplog.at_level(logging.DEBUG),
        patch.object(
            client,
            "async_send_hex_command",
            new_callable=AsyncMock,
            return_value=_frame(NORDIS_UNIT_PARAMS_0X10_FULL).hex(),
        ),
    ):
        body = await client.async_query_optional_probe("APPL1", unit_probe)
    assert "ATW unit_params (0x10) raw response" in caplog.text
    _assert_no_serial(caplog.text)
    assert len(body) == 200
    assert FAKE_ATW_SERIAL not in body
    assert body[:96] == NORDIS_UNIT_PARAMS_0X10


async def test_client_masks_a_comma_separated_0x10_reply(caplog) -> None:
    """The cloud sends comma-separated hex; the log and result stay masked."""
    from unittest.mock import AsyncMock

    client = ILetComfortClient(api_base="https://eu.dollin.net")
    unit_probe = next(p for p in ATW_PROBE_CATALOGUE if p.subtype == 0x10)
    comma_hex = ",".join(f"{b:02x}" for b in _frame(NORDIS_UNIT_PARAMS_0X10_FULL))
    with (
        caplog.at_level(logging.DEBUG),
        patch.object(
            client, "async_send_hex_command", new_callable=AsyncMock, return_value=comma_hex
        ),
    ):
        body = await client.async_query_optional_probe("APPL1", unit_probe)
    _assert_no_serial(caplog.text)
    assert FAKE_ATW_SERIAL not in body
    assert body[:96] == NORDIS_UNIT_PARAMS_0X10


@pytest.mark.parametrize("retained", [False, True])
def test_snapshot_never_keeps_an_unmasked_0x10_frame(retained: bool) -> None:
    """Second line of defence: build_snapshot masks raw_frames[0x10] again.

    A poll overlay puts the 0x10 body into sensors.raw_body (masked). A
    retained push overlay applies the counters only and keeps the 0x02 body.
    """
    from custom_components.iletcomfort.protocols import build_snapshot

    status, sensors = _atw_base()
    state = build_snapshot(
        get_adapter(ATW_SN8),
        status,
        sensors,
        {0x02: ATW_PLACEHOLDER_SENSORS_BODY, 0x10: NORDIS_UNIT_PARAMS_0X10_FULL},
        retained_subtypes=retained,
    )
    assert state.sensors is not None
    raw = bytes(state.sensors.raw_body)
    assert raw[:1] == (b"\x02" if retained else b"\x10")
    assert FAKE_ATW_SERIAL not in raw


def test_fresh_read_mismatch_error_does_not_contain_the_reply() -> None:
    response_hex = _frame(NORDIS_UNIT_PARAMS_0X10_FULL).hex()
    with pytest.raises(ApiError) as err:
        read_fresh_body(FreshRead(0x01, "unused"), response_hex)
    message = str(err.value)
    _assert_no_serial(message)
    assert response_hex not in message
    assert "200 body bytes, starting 10,00,03" in message


def test_short_sensors_error_does_not_contain_the_reply() -> None:
    plan = c3_sensors_read_plan(get_adapter(ATW_SN8))
    response_hex = _frame(bytes([0x02, 0x00, 0x03, 0x1E, 0x33])).hex()
    with pytest.raises(ApiError) as err:
        plan.decode((response_hex,))
    message = str(err.value)
    assert response_hex not in message
    assert "Raw:" not in message
    assert "5 body bytes, starting 02,00,03" in message


def test_sensors_debug_log_masks_a_0x10_reply(caplog) -> None:
    """A 0x10 reply to the 0x02 query must not put the serial in the log."""
    plan = c3_sensors_read_plan(get_adapter(ATW_SN8))
    with caplog.at_level(logging.DEBUG):
        plan.decode((_frame(NORDIS_UNIT_PARAMS_0X10_FULL).hex(),))
    assert "query_sensors raw response" in caplog.text
    _assert_no_serial(caplog.text)


async def test_coordinator_stores_only_the_masked_0x10_frame(
    hass: HomeAssistant,
) -> None:
    """The client is mocked: the coordinator itself must mask the body."""
    from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.iletcomfort.const import (
        CONF_APPLIANCE_CODE,
        CONF_REGION,
        DOMAIN,
        REGION_EU,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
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
    coord.appliance_meta = {"applianceCode": "APPL1", "sn8": ATW_SN8}
    client = cls.return_value
    client.async_query_status = AsyncMock(
        return_value=decode_atw_status(NORDIS_ATW_STATUS_FRAMES["issue132"])
    )
    client.async_query_sensors = AsyncMock(
        return_value=decode_its_sensors(ATW_PLACEHOLDER_SENSORS_BODY)
    )
    bind_optional_probes(
        client,
        {0x10: NORDIS_UNIT_PARAMS_0X10_FULL, 0x0A: NORDIS_HMI_PARAMS_0X0A},
    )

    with patch(
        "custom_components.iletcomfort.coordinator.asyncio.sleep", new=AsyncMock()
    ):
        data = await coord._poll()

    stored = data.raw_frames[0x10]
    assert len(stored) == 200
    assert FAKE_ATW_SERIAL not in stored
    assert FAKE_ATW_SERIAL not in coord.probe_runner.last_frames[0x10]
    assert isinstance(data.sensors, ITSSensors)
    assert FAKE_ATW_SERIAL not in bytes(data.sensors.raw_body)
    assert data.sensors.t4_temp == 14.0
    assert data.status.total_kwh == 6463


def test_redact_frame_for_log_preserves_kjrh120l_0x10_telemetry_and_masks_serials() -> None:
    """KJRH-120L 0x10 (10 fe ...) keeps body[96..139] power/energy and zeroes body[140:]."""
    body = bytearray(247)
    body[0] = 0x10
    body[1] = 0xFE
    body[102:104] = bytes([0x01, 0x23])  # waterFlow
    body[130:134] = bytes([0x00, 0xA9, 0x04, 0x0A])  # instantPower0 / instantRenewPower0
    body[140 : 140 + len(FAKE_ATW_SERIAL)] = FAKE_ATW_SERIAL

    frame = _frame(bytes(body))
    redacted = redact_frame_for_log(frame)
    assert len(redacted) == len(frame)
    assert FAKE_ATW_SERIAL not in redacted
    redacted_body = redacted[10:-1]
    assert redacted_body[:140] == bytes(body[:140])
    assert redacted_body[140:] == bytes(247 - 140)

    short_kjrh = _frame(bytes([0x10, 0xFE] + [0x11] * 138))
    assert redact_frame_for_log(short_kjrh) is short_kjrh


def test_per_adapter_redact_frame_has_no_dialect_overlap() -> None:
    """Each dialect redactor ignores frames belonging to other dialects (#499)."""
    from custom_components.iletcomfort.protocols import (
        AtwAdapter,
        Kjrh120lAdapter,
        StandardAdapter,
    )

    atw_frame = _frame(NORDIS_UNIT_PARAMS_0X10_FULL)
    kjrh_body = bytearray(200)
    kjrh_body[0] = 0x10
    kjrh_body[1] = 0xFE
    kjrh_body[140:160] = b"0000C317100003TEST01"
    kjrh_frame = _frame(bytes(kjrh_body))

    assert AtwAdapter().redact_frame(kjrh_frame) is kjrh_frame
    assert Kjrh120lAdapter().redact_frame(atw_frame) is atw_frame
    assert StandardAdapter().redact_frame(atw_frame) is atw_frame
    assert StandardAdapter().redact_frame(kjrh_frame) is kjrh_frame


def test_is_scannable_sensors_frame_skips_atw_0x10() -> None:
    """ATW rejects 0x10 bodies from -35 offset scanning; other dialects scan non-empty bodies."""
    from custom_components.iletcomfort.protocols import AtwAdapter, StandardAdapter

    atw = AtwAdapter()
    std = StandardAdapter()

    assert atw.is_scannable_sensors_frame(b"") is False
    assert atw.is_scannable_sensors_frame(b"\x02\x00\x01") is True
    assert atw.is_scannable_sensors_frame(NORDIS_UNIT_PARAMS_0X10) is False
    assert std.is_scannable_sensors_frame(b"") is False
    assert std.is_scannable_sensors_frame(b"\x02\x00\x01") is True
    assert std.is_scannable_sensors_frame(NORDIS_UNIT_PARAMS_0X10) is True

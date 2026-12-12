"""Shared pure wire framing, checksums, and decode primitives for C3 dialects (#429, #511)."""

from __future__ import annotations

from collections.abc import Callable

from ..dollin_protocol import ApiError

DEVICE_TYPE_C3 = 0xC3
TEMP_OFFSET = 35
SENSOR_DISCONNECTED = 204

# Standard trailing bytes for KJRH-120L2 / C3 message-type 0x03 page queries.
PAGE_QUERY_TAIL: tuple[int, ...] = (0xFF, 0x1C, 0xFF, 0xFF, 0x00, 0xFF, 0xFF)
MIN_PAGE_BODY_LEN = 20


def build_c3_frame(message_type: int, body: bytes) -> str:
    """Build an AA-framed C3 message: header, ``body`` and checksum.

    Shared by the status query (message type 0x03) and the standard Midea C3
    SET (message type 0x02) used for sn8 171H120F (see ``atw.c3_basic``).
    """
    header = [
        0xAA,
        0x00,
        DEVICE_TYPE_C3,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        message_type,
    ]
    frame = header + list(body)
    frame[1] = len(frame)
    checksum = (~sum(frame[1:]) + 1) & 0xFF
    frame.append(checksum)
    return bytes(frame).hex()


def build_c3_query(subtype: int) -> str:
    """Build a C3 query command frame."""
    return build_c3_frame(0x03, bytes([subtype]))


def build_c3_set(
    mode: int,
    temperature: int,
    status_body: bytearray,
    mute_level: int = 0,
    ctrl_flag: int = 0,
) -> str:
    """Build a C3 SET command frame (62 bytes)."""
    d = 1
    frame = bytearray(62)

    frame[0] = 0xAA
    frame[1] = 0x3D
    frame[2] = DEVICE_TYPE_C3
    frame[9] = 0x02
    frame[10] = 0x01
    frame[11] = 0x01
    frame[12] = mode
    frame[13] = temperature + TEMP_OFFSET

    if len(status_body) > d + 18:
        frame[14] = status_body[d + 4]
        frame[15] = status_body[d + 5]
        frame[16] = status_body[d + 6]
        frame[18] = status_body[d + 8]
        frame[19] = status_body[d + 9]
        frame[23] = status_body[d + 13]
        frame[28] = status_body[d + 18]

    frame[25] = mute_level
    frame[26] = ctrl_flag
    frame[61] = (~sum(frame[1:61]) + 1) & 0xFF

    return frame.hex()


def parse_hex_response(hex_data: str) -> bytearray:
    """Parse a hex response string into bytes."""
    hex_data = hex_data.strip()
    if "," in hex_data:
        return bytearray(int(x.strip(), 16) for x in hex_data.split(","))
    return bytearray(bytes.fromhex(hex_data))


def extract_c3_body(raw: bytearray) -> tuple[int, bytearray]:
    """Extract the body from a C3 response frame."""
    if len(raw) < 12:
        raise ValueError(f"Response too short: {len(raw)} bytes")
    if raw[0] != 0xAA:
        raise ValueError(f"Invalid header byte: 0x{raw[0]:02x}")
    if raw[2] != DEVICE_TYPE_C3:
        raise ValueError(f"Not a C3 device response: 0x{raw[2]:02x}")

    body = raw[10:-1]
    body_type = body[0] if body else 0
    return body_type, body


def _temp_offset(raw_byte: int) -> float | None:
    """Decode a temperature byte using the ITS +35 offset encoding."""
    value = raw_byte - TEMP_OFFSET
    if value == SENSOR_DISCONNECTED:
        return None
    return float(value)


def decode_signed_i8(raw: int, *, sentinel: int | None = None) -> int | None:
    """Decode one unsigned byte as signed int8; return None on ``sentinel``."""
    if sentinel is not None and raw == sentinel:
        return None
    return raw - 256 if raw > 127 else raw


def mask_tail_bytes(body: bytes | bytearray, start: int) -> bytes:
    """Return ``body`` with bytes from ``start`` onward zeroed (serial masking)."""
    data = bytes(body)
    if len(data) <= start:
        return data
    return data[:start] + bytes(len(data) - start)


def build_page_query(page: int, tail: tuple[int, ...] = PAGE_QUERY_TAIL) -> str:
    """Build a C3 message-type 0x03 page query frame for a 16-bit ``page``."""
    body = bytes([0x00, (page >> 8) & 0xFF, page & 0xFF, *tail])
    return build_c3_frame(0x03, body)


def page_reply_matches(
    body: bytes | bytearray, page: int, *, min_len: int = MIN_PAGE_BODY_LEN
) -> bool:
    """Return whether ``body`` is a real reply for 16-bit ``page`` (not an echo)."""
    return (
        len(body) >= min_len
        and body[0] == 0x00
        and body[1] == (page >> 8) & 0xFF
        and body[2] == page & 0xFF
    )


def parse_addressed_reply(
    response_hex: str,
    address: int,
    matcher: Callable[[bytes | bytearray, int], bool],
    *,
    kind: str,
    format_address: Callable[[int], str] = str,
) -> bytes:
    """Parse and validate an addressed table/page reply; raise ``ApiError`` on mismatch."""
    _body_type, body = extract_c3_body(parse_hex_response(response_hex))
    if not matcher(body, address):
        # Never include the full reply payload in the message: a table/page
        # reply may hold the unit serial (#130, #320).
        raise ApiError(
            f"{kind} {format_address(address)} query returned no device data; device may be "
            f"offline or unsupported ({len(body)} body bytes, "
            f"starting {bytes(body[:3]).hex(',') or 'empty'})"
        )
    return bytes(body)


def verify_addressed_write(
    command_hex: str,
    response_hex: str,
    expected_address: int,
    matcher: Callable[[bytes | bytearray, int], bool],
    *,
    dialect_name: str,
    expected_desc: str,
) -> None:
    """Raise ``ApiError`` when a write was echoed or returned no expected reply."""
    try:
        raw_reply = parse_hex_response(response_hex)
    except ValueError as err:
        raise ApiError(f"The {dialect_name} write returned invalid hex: {err}") from err
    if bytes(raw_reply) == bytes.fromhex(command_hex):
        raise ApiError(f"The {dialect_name} rejected the write (command echoed back)")
    try:
        _body_type, body = extract_c3_body(raw_reply)
    except ValueError as err:
        raise ApiError(
            f"The {dialect_name} write returned an invalid reply: {err}"
        ) from err
    if not matcher(body, expected_address):
        raise ApiError(
            f"The {dialect_name} write did not return an updated {expected_desc} reply"
        )

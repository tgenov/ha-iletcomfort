"""Shared pure wire/decode primitives for C3 protocol dialects (#429)."""

from __future__ import annotations

from collections.abc import Callable

from ..c3_frame import build_c3_frame, extract_c3_body, parse_hex_response
from ..cloud import ApiError

# Standard trailing bytes for KJRH-120L2 / C3 message-type 0x03 page queries.
PAGE_QUERY_TAIL: tuple[int, ...] = (0xFF, 0x1C, 0xFF, 0xFF, 0x00, 0xFF, 0xFF)
MIN_PAGE_BODY_LEN = 20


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

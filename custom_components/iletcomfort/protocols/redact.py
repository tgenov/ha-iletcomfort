"""Mask unit serials in C3 frames before a frame goes into a log line.

Three replies hold the unit serial in ASCII:

- the KJR-86T3 table 1000 reply (#130, ``kjr86t3.redact_kjr86t3_frame``);
- the ATW subtype 0x10 reply, from body[96] (``atw.mask_atw_unit_params_serial``);
- the KJRH-120L subtype 0x10 reply (``10 fe ...``), from body[140]
  (``kjrh120l.mask_kjrh120l_unit_params_serial``), preserving the live
  power/energy fields at body[102..137] (#413).

Use :func:`redact_frame_hex_for_log` for every frame hex that goes into a log
line. The result is for log text only: the checksum byte is not recalculated.
"""

from __future__ import annotations

from ..c3_frame import DEVICE_TYPE_C3, parse_hex_response
from .atw import (
    ATW_UNIT_PARAMS_MASK_START,
    ATW_UNIT_PARAMS_SUBTYPE,
    mask_atw_unit_params_serial,
)
from .kjr86t3 import redact_kjr86t3_frame
from .kjrh120l import (
    KJRH120L_HEADER_MARKER,
    KJRH120L_UNIT_PARAMS_MASK_START,
    mask_kjrh120l_unit_params_serial,
)

_C3_HEADER_LEN = 10


def redact_frame_for_log(frame: bytes) -> bytes:
    """Return ``frame`` with every known serial area set to zero.

    A frame without a serial area is returned unchanged (the same object).
    """
    if len(frame) < 12 or frame[0] != 0xAA or frame[2] != DEVICE_TYPE_C3:
        return frame
    body = frame[_C3_HEADER_LEN:-1]
    if body[:1] == bytes([ATW_UNIT_PARAMS_SUBTYPE]):
        if body[1:2] == bytes([KJRH120L_HEADER_MARKER]):
            if len(body) > KJRH120L_UNIT_PARAMS_MASK_START:
                return (
                    frame[:_C3_HEADER_LEN]
                    + mask_kjrh120l_unit_params_serial(body)
                    + frame[-1:]
                )
            return frame
        if len(body) > ATW_UNIT_PARAMS_MASK_START:
            return frame[:_C3_HEADER_LEN] + mask_atw_unit_params_serial(body) + frame[-1:]
    return redact_kjr86t3_frame(frame)


def redact_frame_hex_for_log(command_hex: str) -> str:
    """Return ``command_hex`` for a log line, with every serial area masked.

    The result is lower case. A frame with no serial area keeps its form; a
    masked frame is given as plain hex. Text that does not parse is returned
    in lower case, as received.
    """
    try:
        frame = bytes(parse_hex_response(command_hex))
    except (TypeError, ValueError):
        return command_hex.lower()
    redacted = redact_frame_for_log(frame)
    return command_hex.lower() if redacted is frame else redacted.hex()


__all__ = ["redact_frame_for_log", "redact_frame_hex_for_log"]

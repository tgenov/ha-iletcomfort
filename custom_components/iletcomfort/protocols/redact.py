"""Unified C3 frame serial redaction and hex formatting (#499).

Each registered :class:`ProtocolAdapter` owns its dialect-specific serial
masking via ``adapter.redact_frame(frame)``; ``protocols/__init__.py`` registers
those hooks here once so this module has zero imports of concrete dialect
modules (breaking the ``read.py`` <-> ``redact.py`` cycle).

Also provides:
- :func:`format_hex` — canonical comma-separated lowercase hex rendering used
  by ``diagnostics.py`` and ``probe_capture.py``.
- :func:`scrub_ascii_serials` — defense-in-depth scrubbing of contiguous
  ``>=16``-byte uppercase alphanumeric ASCII runs in unknown probe frames.
- :func:`redact_probe_frame` / :func:`redact_probe_body` — probe-capture
  redaction combining dialect redactors + ASCII serial scrubbing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from ..c3_frame import parse_hex_response

_C3_HEADER_LEN = 10
# Any contiguous run of >=16 uppercase alphanumeric ASCII bytes in an unknown
# frame body looks like a Midea serial and is zeroed out for defense in depth.
_ASCII_SERIAL_RE = re.compile(rb"[0-9A-Z]{16,}")

_FRAME_REDACTORS: tuple[Callable[[bytes], bytes], ...] = ()


def register_frame_redactors(
    redactors: Iterable[Callable[[bytes], bytes]],
) -> None:
    """Register dialect ``ProtocolAdapter.redact_frame`` hooks from the registry."""
    global _FRAME_REDACTORS
    _FRAME_REDACTORS = tuple(redactors)


def format_hex(raw: bytes) -> str:
    """Render raw frame bytes as comma-separated lowercase hex."""
    return ",".join(f"{b:02x}" for b in raw)


def scrub_ascii_serials(body: bytes) -> bytes:
    """Zero out any >=16-byte uppercase alphanumeric ASCII run in ``body``."""
    if not _ASCII_SERIAL_RE.search(body):
        return body
    buf = bytearray(body)
    for match in _ASCII_SERIAL_RE.finditer(body):
        start, end = match.span()
        buf[start:end] = bytes(end - start)
    return bytes(buf)


def redact_frame_for_log(frame: bytes) -> bytes:
    """Return ``frame`` with every registered dialect serial area set to zero.

    A frame without a serial area is returned unchanged (the same object).
    Fails closed if dialect redactors have not been registered yet.
    """
    if not _FRAME_REDACTORS:
        raise RuntimeError(
            "Frame redactors have not been registered; import protocols first"
        )
    redacted = frame
    for redactor in _FRAME_REDACTORS:
        redacted = redactor(redacted)
    return redacted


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


def redact_probe_frame(raw_hex: str) -> str:
    """Redact known serial areas and any ASCII serial runs from a C3 frame hex."""
    try:
        frame = bytes(parse_hex_response(raw_hex))
    except (TypeError, ValueError):
        return ""
    redacted = redact_frame_for_log(frame)
    if len(redacted) >= 12 and redacted[0] == 0xAA:
        body = redacted[_C3_HEADER_LEN:-1]
        scrubbed = scrub_ascii_serials(body)
        if scrubbed != body:
            redacted = redacted[:_C3_HEADER_LEN] + scrubbed + redacted[-1:]
    return format_hex(redacted)


def redact_probe_body(body: bytes) -> str:
    """Redact ASCII serial runs from an already-extracted C3 body."""
    return format_hex(scrub_ascii_serials(bytes(body)))


__all__ = [
    "format_hex",
    "redact_frame_for_log",
    "redact_frame_hex_for_log",
    "redact_probe_body",
    "redact_probe_frame",
    "register_frame_redactors",
    "scrub_ascii_serials",
]

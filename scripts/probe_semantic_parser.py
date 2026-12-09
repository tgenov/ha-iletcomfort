#!/usr/bin/env python3
"""Safely probe an undocumented model-aware semantic parser (development only).

The tool talks only to the explicitly configured semantic parser. It has no
Dollin appliance-control transport and never forwards a generated frame.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import requests

DEFAULT_TIMEOUT = 10.0
DEVICE_TYPE = "0xC3"
DEVICE_SUBTYPE = "0"
DEFAULT_ENCODE_PATH = "/api/mibp-connector-mo-parser/mibp/sys/mg_iot/encode"
DEFAULT_DECODE_PATH = "/api/mibp-connector-mo-parser/mibp/sys/mg_iot/decode"

Signer = Callable[..., tuple[str, str]]


class SemanticParserError(Exception):
    """Base class for a safely classified semantic-parser failure."""


class ParserTransportError(SemanticParserError):
    def __init__(self, category: Literal["timeout", "transport"]) -> None:
        self.category = category
        super().__init__(category)


class ParserHttpError(SemanticParserError):
    """The parser returned a non-success HTTP status."""


class ParserVendorError(SemanticParserError):
    """The parser returned a nonzero vendor result code."""


class ParserMalformedResponse(SemanticParserError):
    """The parser response was not the expected JSON shape."""


class FrameValidationError(SemanticParserError):
    """A raw or generated frame failed local C3 validation."""


def _frame_bytes(frame: str) -> bytes:
    compact = frame.strip().replace(",", "").replace(" ", "")
    if not compact or len(compact) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", compact):
        raise FrameValidationError("frame is not valid hexadecimal")
    return bytes.fromhex(compact)


def validate_c3_frame(frame: str) -> str:
    """Validate and return a normalized C3 frame without interpreting fields."""
    raw = _frame_bytes(frame)
    if len(raw) < 12:
        raise FrameValidationError("invalid C3 response shape: fewer than 12 bytes")
    if raw[0] != 0xAA:
        raise FrameValidationError("invalid C3 response shape: missing AA header")
    if raw[2] != 0xC3:
        raise FrameValidationError("frame is not for C3 device type")
    if raw[1] != len(raw) - 1:
        raise FrameValidationError(
            f"declared length {raw[1]} does not match frame length {len(raw) - 1}"
        )
    if sum(raw[1:]) & 0xFF:
        raise FrameValidationError("C3 checksum mismatch")
    if not raw[10:-1]:
        raise FrameValidationError("invalid C3 response shape: empty body")
    return raw.hex()


def build_envelope(
    *,
    sn8: str,
    direction: Literal["query", "control", "msg"],
    operation: dict[str, Any],
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9]{8}", sn8):
        raise ValueError("sn8 must be exactly eight alphanumeric characters")
    envelope: dict[str, Any] = {
        "deviceinfo": {
            "deviceSubType": DEVICE_SUBTYPE,
            "deviceType": DEVICE_TYPE,
            "modelSN8": sn8,
        },
        direction: operation,
    }
    if status is not None:
        envelope["status"] = status
    return envelope


_SHIM = "_iletcomfort_semantic_probe_shim"


def _default_signer() -> tuple[Signer, str]:
    package_dir = (
        Path(__file__).resolve().parents[1] / "custom_components" / "iletcomfort"
    )
    if _SHIM not in sys.modules:
        shim = types.ModuleType(_SHIM)
        shim.__path__ = [str(package_dir)]
        shim.__package__ = _SHIM
        sys.modules[_SHIM] = shim
    cloud = importlib.import_module(f"{_SHIM}.cloud")
    return cloud.sign_v1, str(cloud.APP_ID)


class SemanticParserClient:
    """Small interface around parser transport, response checks, and frame validation."""

    def __init__(
        self,
        base_url: str,
        *,
        encode_path: str = DEFAULT_ENCODE_PATH,
        decode_path: str = DEFAULT_DECODE_PATH,
        timeout: float = DEFAULT_TIMEOUT,
        access_token: str | None = None,
        register_region: str | None = None,
        signer: Signer | None = None,
        app_id: str | None = None,
        session: requests.Session | None = None,
    ) -> None:
        parsed_url = urlsplit(base_url)
        if (
            parsed_url.scheme != "https"
            or not parsed_url.hostname
            or parsed_url.username
            or parsed_url.password
            or parsed_url.query
            or parsed_url.fragment
        ):
            raise ValueError("base URL must be a credential-free HTTPS URL")
        if timeout <= 0 or timeout > 60:
            raise ValueError("timeout must be greater than zero and at most 60 seconds")
        self._base_url = base_url.rstrip("/")
        self._encode_path = "/" + encode_path.lstrip("/")
        self._decode_path = "/" + decode_path.lstrip("/")
        self._timeout = timeout
        self._access_token = access_token
        self._register_region = register_region
        self._signer = signer
        self._app_id = app_id
        self._session = session or requests.Session()

    def _build_headers(self, body_text: str) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._access_token:
            signer = self._signer
            app_id = self._app_id
            if signer is None or app_id is None:
                default_signer, default_app_id = _default_signer()
                signer = signer or default_signer
                app_id = app_id or default_app_id
            signature, random_value = signer(body_text, use_iot_key=False)
            headers["appId"] = app_id
            headers["accessToken"] = self._access_token
            headers["random"] = random_value
            headers["sign"] = signature
        if self._register_region:
            headers["registerRegion"] = self._register_region
        return headers

    def _post(self, path: str, envelope: dict[str, Any]) -> Any:
        body_text = json.dumps(envelope, separators=(",", ":"))
        headers = self._build_headers(body_text)
        try:
            response = self._session.post(
                self._base_url + path,
                data=body_text,
                headers=headers,
                timeout=self._timeout,
                allow_redirects=False,
            )
        except requests.Timeout as err:
            raise ParserTransportError("timeout") from err
        except requests.RequestException as err:
            raise ParserTransportError("transport") from err
        if not 200 <= response.status_code < 300:
            raise ParserHttpError(f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as err:
            raise ParserMalformedResponse("response is not JSON") from err
        if not isinstance(payload, dict):
            raise ParserMalformedResponse("response root is not an object")
        if (
            "code" not in payload
            or isinstance(payload["code"], bool)
            or not isinstance(payload["code"], int)
        ):
            raise ParserMalformedResponse("response has no numeric vendor code")
        code = payload["code"]
        if code != 0:
            raise ParserVendorError(f"vendor code {code!r}")
        if "data" not in payload or payload["data"] is None:
            raise ParserMalformedResponse("response data is empty")
        return payload["data"]

    def encode(
        self,
        *,
        sn8: str,
        direction: Literal["query", "control"],
        operation: dict[str, Any],
        status: dict[str, Any] | None = None,
    ) -> str:
        envelope = build_envelope(
            sn8=sn8,
            direction=direction,
            operation=operation,
            status=status,
        )
        data = self._post(self._encode_path, envelope)
        if not isinstance(data, str) or not data.strip():
            raise ParserMalformedResponse("encode data is not a nonempty hex string")
        return validate_c3_frame(data)

    def decode(self, *, sn8: str, frame: str) -> dict[str, Any]:
        normalized = validate_c3_frame(frame)
        envelope = build_envelope(
            sn8=sn8, direction="msg", operation={"data": normalized}
        )
        data = self._post(self._decode_path, envelope)
        if not isinstance(data, dict) or not data:
            raise ParserMalformedResponse("decode data is not a nonempty object")
        status = data.get("status")
        if not isinstance(status, dict) or not status:
            raise ParserMalformedResponse("decode data has no nonempty status object")
        return status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate an authorized semantic encode/decode probe without appliance transport."
    )
    parser.add_argument("operation", choices=("encode-query", "encode-control", "decode"))
    parser.add_argument("--sn8", required=True, help="eight-character model code")
    parser.add_argument("--base-url", required=True, help="parser base URL")
    parser.add_argument("--encode-path", default=DEFAULT_ENCODE_PATH)
    parser.add_argument("--decode-path", default=DEFAULT_DECODE_PATH)
    parser.add_argument("--input", required=True, type=Path, help="authorized local JSON input")
    parser.add_argument(
        "--status",
        type=Path,
        default=None,
        help="optional current-status JSON file for encode-control",
    )
    parser.add_argument(
        "--register-region",
        default=None,
        help="optional registerRegion header value (e.g. US or EU)",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    return parser


def _load_input(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as err:
        raise ValueError("input is not readable JSON") from err


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        value = _load_input(args.input)
        status_value: dict[str, Any] | None = None
        if args.status is not None:
            if args.operation == "decode":
                raise ValueError("--status is only valid for encode operations")
            loaded_status = _load_input(args.status)
            if not isinstance(loaded_status, dict):
                raise ValueError("status input must be a JSON object")
            status_value = loaded_status
        client = SemanticParserClient(
            args.base_url,
            encode_path=args.encode_path,
            decode_path=args.decode_path,
            timeout=args.timeout,
            access_token=os.environ.get("ILETCOMFORT_ACCESS_TOKEN", "").strip() or None,
            register_region=args.register_region,
        )
        if args.operation == "decode":
            raw_frame = (
                value.get("data") or value.get("commandHex")
                if isinstance(value, dict)
                else None
            )
            if not isinstance(raw_frame, str):
                raise ValueError("decode input must be an object containing data or commandHex")
            status = client.decode(sn8=args.sn8, frame=raw_frame)
            names = sorted(str(name) for name in status)
            digest = hashlib.sha256("\n".join(names).encode()).hexdigest()[:12]
            print(f"Validated semantic status shape: {len(names)} fields (schema {digest})")
        else:
            if not isinstance(value, dict) or not value:
                raise ValueError("encode input must be a nonempty semantic object")
            direction: Literal["query", "control"] = (
                "query" if args.operation == "encode-query" else "control"
            )
            frame = client.encode(
                sn8=args.sn8,
                direction=direction,
                operation=value,
                status=status_value,
            )
            print(f"Received validated C3 frame ({len(bytes.fromhex(frame))} bytes)")
        return 0
    except (SemanticParserError, ValueError) as err:
        category = (
            f"transport:{err.category}"
            if isinstance(err, ParserTransportError)
            else type(err).__name__
        )
        print(f"Probe failed safely: {category}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

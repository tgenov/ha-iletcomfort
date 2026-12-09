"""Tests for scripts/probe_semantic_parser.py wire contract."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "probe_semantic_parser.py"
_SPEC = importlib.util.spec_from_file_location("probe_semantic_parser", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

# Valid 12-byte C3 frame: AA 0B C3 00 00 00 00 00 00 03 01 <chk>
# sum(0B, C3, 03, 01) = 0xD2 -> chk = (256 - 0xD2) & 0xFF = 0x2E
VALID_C3_HEX = "aa0bc300000000000003012e"


def _fake_session(payload: dict[str, Any], status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    session = MagicMock()
    session.post.return_value = resp
    return session


def test_build_envelope_encode_with_optional_status() -> None:
    env = _MOD.build_envelope(
        sn8="171H120F",
        direction="control",
        operation={"power": "on"},
        status={"power": "off", "mode": "heat"},
    )
    assert env == {
        "deviceinfo": {
            "deviceSubType": "0",
            "deviceType": "0xC3",
            "modelSN8": "171H120F",
        },
        "control": {"power": "on"},
        "status": {"power": "off", "mode": "heat"},
    }


def test_build_envelope_decode_uses_msg_key() -> None:
    env = _MOD.build_envelope(
        sn8="171H120F",
        direction="msg",
        operation={"data": VALID_C3_HEX},
    )
    assert env["msg"] == {"data": VALID_C3_HEX}
    assert "query" not in env


def test_encode_accepts_string_data_and_forwards_status() -> None:
    session = _fake_session({"code": 0, "data": VALID_C3_HEX})
    client = _MOD.SemanticParserClient(
        "https://eu.ibuildinghvac.com",
        session=session,
    )
    frame = client.encode(
        sn8="171H120F",
        direction="control",
        operation={"power": "on"},
        status={"power": "off"},
    )
    assert frame == VALID_C3_HEX
    call_kwargs = session.post.call_args.kwargs
    sent_body = json.loads(call_kwargs["data"])
    assert sent_body["control"] == {"power": "on"}
    assert sent_body["status"] == {"power": "off"}


def test_decode_posts_msg_data_envelope() -> None:
    session = _fake_session({"code": 0, "data": {"status": {"power": "on"}}})
    client = _MOD.SemanticParserClient(
        "https://eu.ibuildinghvac.com",
        session=session,
    )
    status = client.decode(sn8="171H120F", frame=VALID_C3_HEX.upper())
    assert status == {"power": "on"}
    call_kwargs = session.post.call_args.kwargs
    sent_body = json.loads(call_kwargs["data"])
    assert sent_body["msg"] == {"data": VALID_C3_HEX}
    assert "query" not in sent_body


def test_signed_headers_attached_when_access_token_provided() -> None:
    session = _fake_session({"code": 0, "data": VALID_C3_HEX})
    seen_bodies: list[str] = []

    def fake_signer(body_text: str, *, use_iot_key: bool = False) -> tuple[str, str]:
        assert use_iot_key is False
        seen_bodies.append(body_text)
        return "deadbeefsig", "202612091200001234"

    client = _MOD.SemanticParserClient(
        "https://eu.ibuildinghvac.com",
        access_token="tok-123",
        register_region="EU",
        signer=fake_signer,
        session=session,
    )
    client.encode(sn8="171H120F", direction="query", operation={})
    call_kwargs = session.post.call_args.kwargs
    assert seen_bodies == [call_kwargs["data"]]
    headers = call_kwargs["headers"]
    assert headers["accessToken"] == "tok-123"
    assert headers["sign"] == "deadbeefsig"
    assert headers["random"] == "202612091200001234"
    assert headers["registerRegion"] == "EU"
    assert headers["Content-Type"] == "application/json"
    assert "appId" in headers


def test_encode_rejects_non_string_data() -> None:
    session = _fake_session({"code": 0, "data": {"unexpected": 1}})
    client = _MOD.SemanticParserClient("https://eu.ibuildinghvac.com", session=session)
    with pytest.raises(_MOD.ParserMalformedResponse):
        client.encode(sn8="171H120F", direction="query", operation={})


def test_default_urls_and_unauthenticated_headers() -> None:
    session = _fake_session({"code": 0, "data": VALID_C3_HEX})
    client = _MOD.SemanticParserClient("https://eu.ibuildinghvac.com", session=session)
    client.encode(sn8="171H120F", direction="query", operation={})
    url = session.post.call_args.args[0]
    kwargs = session.post.call_args.kwargs
    assert url == "https://eu.ibuildinghvac.com/api/mibp-connector-mo-parser/mibp/sys/mg_iot/encode"
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"] == {"Content-Type": "application/json"}

    decode_session = _fake_session({"code": 0, "data": {"status": {"power": "on"}}})
    decode_client = _MOD.SemanticParserClient(
        "https://eu.ibuildinghvac.com", session=decode_session
    )
    decode_client.decode(sn8="171H120F", frame=VALID_C3_HEX)
    assert (
        decode_session.post.call_args.args[0]
        == "https://eu.ibuildinghvac.com/api/mibp-connector-mo-parser/mibp/sys/mg_iot/decode"
    )


def test_bool_vendor_code_is_rejected() -> None:
    session = _fake_session({"code": False, "data": VALID_C3_HEX})
    client = _MOD.SemanticParserClient("https://eu.ibuildinghvac.com", session=session)
    with pytest.raises(_MOD.ParserMalformedResponse):
        client.encode(sn8="171H120F", direction="query", operation={})


def test_decode_rejects_malformed_data() -> None:
    for payload in (
        {"code": 0, "data": "not-a-dict"},
        {"code": 0, "data": {}},
        {"code": 0, "data": {"status": {}}},
    ):
        session = _fake_session(payload)
        client = _MOD.SemanticParserClient("https://eu.ibuildinghvac.com", session=session)
        with pytest.raises(_MOD.ParserMalformedResponse):
            client.decode(sn8="171H120F", frame=VALID_C3_HEX)


def test_cli_decode_rejects_status_flag(tmp_path: Path) -> None:
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps({"data": VALID_C3_HEX}), encoding="utf-8")
    st = tmp_path / "status.json"
    st.write_text(json.dumps({"power": "on"}), encoding="utf-8")
    rc = _MOD.main(
        [
            "decode",
            "--sn8",
            "171H120F",
            "--base-url",
            "https://eu.ibuildinghvac.com",
            "--input",
            str(inp),
            "--status",
            str(st),
        ]
    )
    assert rc == 1

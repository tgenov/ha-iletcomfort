"""Tests for the dev-only, read-only C3 probe (``scripts/c3_probe.py``).

``scripts/`` is not a package; the module is loaded by path.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "c3_probe.py"


@pytest.fixture
def probe(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("c3_probe", _PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module


def _write_env(root: Path, text: str) -> None:
    (root / ".env").write_text(text, encoding="utf-8")


def test_reads_only_the_documented_keys(probe, tmp_path):
    _write_env(
        tmp_path,
        "DB_USER=dbuser\nDB_PASSWORD=dbsecret\nMAIL_LOGIN=other\n"
        "ILET_EMAIL=owner@example.com\nILET_PASSWORD=pw\nILET_REGION=EU\n",
    )
    assert probe.load_env() == ("owner@example.com", "pw", "eu")


@pytest.mark.parametrize(
    "text",
    [
        # Unrelated credentials must never be picked up as a fallback.
        "DB_USER=dbuser\nDB_PASSWORD=dbsecret\nREGION=eu\n",
        "ILET_EMAIL=owner@example.com\nILET_REGION=eu\n",
        "ILET_EMAIL=owner@example.com\nILET_PASSWORD=pw\n",
        "ILET_EMAIL=owner@example.com\nILET_PASSWORD=pw\nILET_REGION=mars\n",
    ],
)
def test_missing_or_invalid_keys_exit(probe, tmp_path, text):
    _write_env(tmp_path, text)
    with pytest.raises(SystemExit) as exc:
        probe.load_env()
    # The message names keys but never echoes a value.
    assert "dbsecret" not in str(exc.value)
    assert "pw" not in str(exc.value).replace("ILET_PASSWORD", "")


def test_probe_cannot_send_control_frames(probe):
    """The probe only sends the integration's own query frames."""
    from custom_components.iletcomfort.api import build_c3_query

    assert not hasattr(probe, "cmd_set")
    assert not hasattr(probe, "build_c3_frame")
    assert probe.build_c3_query is build_c3_query


def _unit_params_frame_hex() -> str:
    from tests.test_atw_unit_params import NORDIS_UNIT_PARAMS_0X10_FULL

    body = NORDIS_UNIT_PARAMS_0X10_FULL
    frame = bytes([0xAA, len(body) + 10, 0xC3, 0, 0, 0, 0, 0, 0, 0x03]) + body
    return (frame + bytes([(~sum(frame[1:]) + 1) & 0xFF])).hex()


def test_describe_response_checks_the_received_checksum(probe) -> None:
    """Masking the serial must not make a good frame look corrupt."""
    from tests.test_atw_unit_params import FAKE_ATW_SERIAL

    frame_hex = _unit_params_frame_hex()
    decoded = probe.describe_response(frame_hex)
    assert decoded["checksum_ok"] is True
    assert FAKE_ATW_SERIAL.hex() not in str(decoded)
    broken = frame_hex[:-2] + f"{(int(frame_hex[-2:], 16) ^ 0xFF):02x}"
    assert probe.describe_response(broken)["checksum_ok"] is False


def test_probe_output_and_capture_do_not_contain_the_0x10_serial(
    probe, tmp_path, capsys, monkeypatch
):
    """Reporters paste the probe output: the 0x10 unit serial must be masked."""
    from unittest.mock import MagicMock

    from tests.test_atw_unit_params import FAKE_ATW_SERIAL

    capture = tmp_path / "captures" / "c3_probe.jsonl"
    monkeypatch.setattr(probe, "CAPTURE_FILE", capture)
    client = MagicMock()
    client.send_hex_command.return_value = _unit_params_frame_hex()

    probe.run_query(client, "APPL1", 0x10, "test")
    decoded = probe.describe_response(_unit_params_frame_hex())

    out = capsys.readouterr().out + capture.read_text("utf-8") + str(decoded)
    flat = out.replace(" ", "").replace(",", "").lower()
    assert FAKE_ATW_SERIAL.hex() not in flat
    assert FAKE_ATW_SERIAL.decode() not in out
    assert decoded["body_len"] == 200
    assert decoded["decoded"]["T4_outdoor_C"] == 14


# ---------------------------------------------------------------------------
# pages subcommand (#129): KJRH-120L2 page queries on a 171H120F unit
# ---------------------------------------------------------------------------

# Synthetic, not a real unit serial.
_SERIAL = b"0000C3000171H120FPAGETEST0000001"


def _frame_hex(body: bytes, message_type: int = 0x03) -> str:
    frame = bytes([0xAA, len(body) + 10, 0xC3, 0, 0, 0, 0, 0, 0, message_type]) + body
    frame += bytes([(~sum(frame[1:]) + 1) & 0xFF])
    return ",".join(f"{b:02x}" for b in frame)


def _page_body(page: int, *, serial: bytes = b"", length: int = 120) -> bytearray:
    body = bytearray(length)
    body[0:3] = bytes([0x00, page >> 8, page & 0xFF])
    body[3:10] = bytes([0xFF, 0x1C, 0xFF, 0xFF, 0x00, 0xFF, 0xFF])
    if serial:
        body[80:80 + len(serial)] = serial
    return body


def _telemetry_body(serial: bytes = _SERIAL) -> bytes:
    body = _page_body(0x2F10, serial=serial)
    body[10] = 47  # compressor Hz
    body[15:17] = (-52).to_bytes(2, "big", signed=True)  # T4 -5.2 C
    body[19:21] = (318).to_bytes(2, "big")  # water inlet 31.8 C
    body[21:23] = (352).to_bytes(2, "big")  # water outlet 35.2 C
    body[25:27] = (230).to_bytes(2, "big")  # ODU voltage
    body[52:54] = (148).to_bytes(2, "big")  # water flow 1.48 m3/h
    return bytes(body)


class _FakeClient:
    """Return one scripted answer (str or exception) for each send."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent: list[str] = []
        self.logins = 0

    def send_hex_command(self, code, command):
        self.sent.append(command)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def query_hex_command(self, code, command):
        from custom_components.iletcomfort.cloud import call_with_stale_retry

        return call_with_stale_retry(lambda: self.send_hex_command(code, command))

    def login(self, account, password):
        self.logins += 1


@pytest.fixture
def page_probe(probe, tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "CAPTURE_FILE", tmp_path / "captures" / "c3_probe.jsonl")
    monkeypatch.setattr(probe, "load_env", lambda: ("a@example.com", "pw", "eu"))
    return probe


def _records(probe) -> list[dict]:
    import json

    lines = probe.CAPTURE_FILE.read_text("utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_mask_ascii_runs_masks_a_serial_and_keeps_the_length(probe) -> None:
    body = bytes([0x00, 0x2F, 0x10, 0x01]) + _SERIAL + bytes([0x02, 0xFF])
    masked = probe.mask_ascii_runs(body)
    assert len(masked) == len(body)
    assert _SERIAL not in masked
    assert b"171H120F" not in masked
    assert masked[4:4 + len(_SERIAL)] == bytes(len(_SERIAL))
    assert masked[:4] == body[:4]
    assert masked[-2:] == body[-2:]


def test_mask_ascii_runs_masks_a_bare_sn8_at_both_ends(probe) -> None:
    assert probe.mask_ascii_runs(b"171H120F") == bytes(8)
    assert probe.mask_ascii_runs(b"\x01171H120F") == b"\x01" + bytes(8)
    # The first character replaced by a non-printable byte: still masked.
    assert probe.mask_ascii_runs(b"\x0171H120F")[1:] == bytes(7)


def test_mask_ascii_runs_keeps_short_runs_and_binary_data(probe) -> None:
    # "/" is a run of 1; ">ABCD" is a run of 5 (less than 6): both stay.
    body = bytes([0x00, 0x2F, 0x10, 0x01, 0x3E, 0x41, 0x42, 0x43, 0x44, 0x00])
    assert probe.mask_ascii_runs(body) == body
    binary = bytes(range(0x00, 0x20)) + bytes(range(0x7F, 0x100))
    assert probe.mask_ascii_runs(binary) == binary
    assert probe.mask_ascii_runs(b"") == b""


def test_mask_ascii_runs_keeps_the_captured_kjrh120l2_pages(probe) -> None:
    """The real #272 pages have no long ASCII run: the mask changes nothing."""
    from tests.test_kjrh120l2 import CONFIG, ENERGY, TELEMETRY

    for body in (CONFIG, TELEMETRY, ENERGY):
        assert probe.mask_ascii_runs(body) == body


def test_default_pages_are_read_only_page_queries(probe) -> None:
    from custom_components.iletcomfort.api import parse_hex_response

    assert probe.DEFAULT_PAGES == (0x2010, 0x2F10, 0x2F12, 0x2F17)
    for page in probe.DEFAULT_PAGES:
        frame = parse_hex_response(probe.build_kjrh120l2_page_query(page))
        assert frame[9] == 0x03  # a query, never a SET (0x02)
        assert frame[10:13] == bytes([0x00, page >> 8, page & 0xFF])


def test_parse_pages(probe) -> None:
    import argparse

    assert probe.parse_pages("2010, 2F10,2f12") == [0x2010, 0x2F10, 0x2F12]
    for bad in ("", "xyz", "10000"):
        with pytest.raises(argparse.ArgumentTypeError):
            probe.parse_pages(bad)


def test_page_reply_is_decoded_with_candidate_offsets(page_probe, capsys) -> None:
    client = _FakeClient(_frame_hex(_telemetry_body()))
    row = page_probe.run_page_query(client, "APPL1", 0x2F10, "t")
    out = capsys.readouterr().out
    assert row["outcome"] == "reply"
    assert row["masked_bytes"] == len(_SERIAL)
    assert "NOT validated on 171H120F" in out
    assert '"compressor_Hz [10]": 47' in out
    decoded = page_probe.decode_page_candidate(
        0x2F10, _telemetry_body(), page_probe.mask_ascii_runs(_telemetry_body())
    )
    assert decoded["compressor_Hz [10]"] == 47
    assert decoded["T4_outdoor_C [15]"] == -5.2
    assert decoded["water_inlet_C [19]"] == 31.8
    assert decoded["water_outlet_C [21]"] == 35.2
    assert decoded["odu_voltage_V [25]"] == 230
    assert decoded["water_flow_m3h [52]"] == 1.48
    (entry,) = _records(page_probe)
    assert entry["query_page"] == "0x2f10"
    assert entry["outcome"] == "reply"
    assert entry["masked_bytes"] == len(_SERIAL)
    assert "query_body_type" not in entry


def test_c3_query_record_keeps_its_format(page_probe) -> None:
    page_probe.record("t", 0x01, "cmd", "resp", None)
    (entry,) = _records(page_probe)
    assert list(entry) == [
        "ts", "label", "sn8", "query_body_type", "command", "response", "error",
    ]


def test_decode_shows_masked_for_a_field_the_mask_touched(probe) -> None:
    body = _page_body(0x2F12)
    body[25:33] = b"ABCDEFGH"  # an ASCII run over the thermal counter
    body[37:41] = (123456).to_bytes(4, "big")
    decoded = probe.decode_page_candidate(
        0x2F12, bytes(body), probe.mask_ascii_runs(bytes(body))
    )
    assert decoded["thermal_produced_kWh [25..28] (floored)"] == "masked"
    assert decoded["electric_consumed_kWh [37..40]"] == 1234.56


def test_page_config_decode(probe) -> None:
    from tests.test_kjrh120l2 import CONFIG

    decoded = probe.decode_page_candidate(0x2010, CONFIG, CONFIG)
    assert decoded["zone1_power [10]"] is True
    assert decoded["run_mode [13] (1 auto, 2 cool, 3 heat)"] == 3


@pytest.mark.parametrize(
    "answer",
    [
        "aa,0b,c3,00,00,00,00,00,00,03,01,2e",  # 1-byte echo
        _frame_hex(bytes(_page_body(0x2F12, serial=_SERIAL))),  # another page
        "",  # empty data
        "not hex",
        None,  # "data": null with code 0
    ],
)
def test_echo_outcome(page_probe, capsys, answer) -> None:
    row = page_probe.run_page_query(_FakeClient(answer), "APPL1", 0x2F10, "t")
    assert row["outcome"] == "echo"
    assert _records(page_probe)[0]["outcome"] == "echo"
    assert "NOT validated" not in capsys.readouterr().out


def test_rejected_outcome_prints_the_code(page_probe, capsys) -> None:
    error = page_probe.ApiError("Send command failed: code=1214, msg=System error")
    row = page_probe.run_page_query(_FakeClient(error), "APPL1", 0x2F17, "t")
    assert row == {"page": 0x2F17, "outcome": "rejected", "detail": "code=1214",
                   "masked_bytes": 0}
    assert "1214" in capsys.readouterr().out
    (entry,) = _records(page_probe)
    assert entry["outcome"] == "rejected"
    assert entry["response"] is None


def test_auth_error_relogs_in_once_then_succeeds(page_probe) -> None:
    client = _FakeClient(page_probe.AuthError("x", code=14005),
                         _frame_hex(_telemetry_body()))
    row = page_probe.run_page_query(client, "APPL1", 0x2F10, "t")
    assert row["outcome"] == "reply"
    assert client.logins == 1


def test_auth_error_after_relogin_is_auth_not_unsupported(page_probe) -> None:
    client = _FakeClient(page_probe.AuthError("x", code=14005),
                         page_probe.AuthError("y", code=14005))
    row = page_probe.run_page_query(client, "APPL1", 0x2F10, "t")
    assert row["outcome"] == "auth"
    assert client.logins == 1


def test_failed_relogin_is_auth_not_rejected(page_probe) -> None:
    client = _FakeClient(page_probe.AuthError("x", code=14005))

    def login(account, password):
        raise page_probe.ApiError("Login failed: code=1, msg=x")

    client.login = login
    row = page_probe.run_page_query(client, "APPL1", 0x2F10, "t")
    assert row["outcome"] == "auth"


def test_transport_error_does_not_stop_the_run(page_probe, capsys) -> None:
    import requests

    client = _FakeClient(
        requests.ConnectionError("reset"),
        requests.ConnectionError("reset"),  # the one stale-retry fails too
        page_probe.ApiError("Send command failed: code=1214, msg=System error"),
        _frame_hex(_telemetry_body()),
    )
    rows = [page_probe.run_page_query(client, "APPL1", p, "t")
            for p in (0x2010, 0x2F17, 0x2F10)]
    page_probe.print_page_summary(rows)
    assert [r["outcome"] for r in rows] == ["transport", "rejected", "reply"]
    summary = capsys.readouterr().out.split("=== summary")[1]
    assert "0x2010  transport" in summary
    assert "0x2f17  rejected" in summary
    assert "0x2f10  reply" in summary


def test_page_output_and_capture_do_not_contain_a_serial(page_probe, capsys) -> None:
    """The reporter attaches the output to a public issue."""
    client = _FakeClient(
        _frame_hex(_telemetry_body()),
        _frame_hex(bytes(_page_body(0x2F12, serial=_SERIAL))),  # another page
        _frame_hex(bytes(_page_body(0x2F17, serial=_SERIAL))),
    )
    rows = [page_probe.run_page_query(client, "APPL1", p, "t")
            for p in (0x2F10, 0x2F10, 0x2F17)]
    page_probe.print_page_summary(rows)
    out = capsys.readouterr().out + page_probe.CAPTURE_FILE.read_text("utf-8")
    flat = out.replace(" ", "").replace(",", "").lower()
    assert _SERIAL.decode() not in out
    assert "PAGETEST" not in out
    assert _SERIAL.hex() not in flat
    assert b"171H120F".hex() not in flat
    assert [r["masked_bytes"] for r in rows] == [len(_SERIAL)] * 3


def test_page_query_repeats_once_after_stale_connection(page_probe):
    """A stale keep-alive socket (#306) must not give a false transport result."""
    import requests

    reply = page_probe.build_kjrh120l2_page_query(0x2F10)  # any valid string
    client = _FakeClient(requests.ConnectionError("RemoteDisconnected"), reply)
    outcome, response, _err = page_probe.send_page_query(client, "code", reply)
    assert outcome == page_probe.OUTCOME_REPLY
    assert response == reply
    assert len(client.sent) == 2


def test_network_error_during_relogin_is_transport_not_auth(page_probe) -> None:
    import requests

    client = _FakeClient(page_probe.AuthError("x", code=14005))

    def login(account, password):
        raise requests.ConnectionError("reset")

    client.login = login
    row = page_probe.run_page_query(client, "APPL1", 0x2F10, "t")
    assert row["outcome"] == "transport"


def test_page_with_printable_page_bytes_is_still_a_reply(page_probe, capsys) -> None:
    """The mask may zero the page bytes; the match must use the received body."""
    body = bytearray(_page_body(0x4142, length=40))
    body[3:20] = b"CDEFGHIJKLMNOPQRS"
    client = _FakeClient(_frame_hex(bytes(body)))
    row = page_probe.run_page_query(client, "APPL1", 0x4142, "t")
    assert row["outcome"] == "reply"
    assert "CDEFGH" not in capsys.readouterr().out


def test_rejected_error_text_holds_only_code_and_message(page_probe) -> None:
    client = _FakeClient(page_probe.ApiError("Send command failed: code=1214, msg=System error"))
    row = page_probe.run_page_query(client, "APPL1", 0x2F10, "t")
    assert row["outcome"] == "rejected"
    rec = _records(page_probe)[-1]
    assert rec["error"] == "Send command failed: code=1214, msg=System error"
    assert rec["response"] is None

"""Tests for the dev-only energy-statistics probe (``scripts/energy_probe.py``).

The script is intentionally NOT part of the shipped integration. A reporter runs
it once (#265) and pastes the printed summary into a public issue, so most of
these tests prove that the summary never contains a serial, a token, an energy
value or a name.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import stat
import subprocess
import sys
import textwrap
from datetime import date
from pathlib import Path

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "energy_probe.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("energy_probe", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["energy_probe"] = module
    spec.loader.exec_module(module)
    return module


energy_probe = _load_script()

TODAY = date(2026, 11, 28)

# Planted secrets. None of them may reach stdout/stderr.
SERIAL_1 = "0000C3110171H120F00000AB12345678"  # 32 chars, plain C3 serial form
SERIAL_2 = "0000C3110171H120F00000ZZ99999999"
APPLIANCE_CODE_1 = "199011234567890"
APPLIANCE_CODE_2 = "199019876543210"
TOKEN = "SECRET-TOKEN-0123456789abcdef"
ACCOUNT = "user@example.invalid"
PASSWORD = "hunter2"
UID = "SECRET-UID-42"
NAME = "Grandmas Heat Pump"
ENERGY_VALUE = 987654.321
ENERGY_STRING = "123456.789"

LIST_PATH = "/midea/open/business/v1/appliance/list"
LOGIN_PATH = "/v1/user/login"


def _appliance(serial: str, code: str, sn8: str = "171H120F") -> dict:
    return {
        "applianceCode": code,
        "sn": serial,
        "sn8": sn8,
        "name": NAME,
        "owner": "owner@example.invalid",
        "applianceType": "0xC3",
        "modelNumber": "0",
    }


def _envelope(data, *, success=True, code=200, msg="success") -> dict:
    return {"success": success, "errorCode": code, "errorMsg": msg, "data": data}


def _all_info_list(value) -> dict:
    return {
        "electricityInfoDTOS": [
            {
                "type": "heat",
                "unit": "kWh",
                "electricityInfoListDTOS": [
                    {"statisticalTime": "2026-11-01", "value": value, "name": NAME},
                    {"statisticalTime": "2026-11-02", "value": 0},
                ],
            },
            {
                "type": "dhw",
                "unit": "kWh",
                "electricityInfoListDTOS": [],
            },
        ],
        "energyInfoListDTOS": [],
        "copInfoListDTOS": None,
    }


def _rich_responses() -> dict[str, dict]:
    """Responses keyed by endpoint path suffix; full of planted secrets."""
    return {
        "getEnergyLatest": _envelope(
            {
                "sn": SERIAL_1,
                "applianceCode": APPLIANCE_CODE_1,
                "uid": UID,
                "totalElectricity": ENERGY_VALUE,
                "echoToken": TOKEN,
                SERIAL_1: "serial used as a key",
                "type": SERIAL_1,  # a serial planted in an enum field
            }
        ),
        "getTotalDetail": _envelope({"total": ENERGY_STRING, "unit": "kWh"}),
        "getSummaryDetail": _envelope(
            None, success=False, code=3114016,
            msg="Please choose your country again and retry to login.",
        ),
        "getHourInfoList": _envelope(
            {"list": [{"time": "2026-11-27 13:00", "value": 0.0}, {"time": "2026-11-27 14:00", "value": None}]}
        ),
        "getAllInfoList": _envelope(_all_info_list(ENERGY_VALUE)),
        "getStartDateForSn": _envelope(
            None, success=False, code=500, msg=f"device {SERIAL_1} not found",
        ),
    }


class _FakeResponse:
    def __init__(self, payload=None, *, content: bytes | None = None, status: int = 200):
        self._payload = payload
        if content is None:
            content = json.dumps(payload).encode("utf-8")
        self.content = content
        self.status_code = status
        self.headers: dict[str, str] = {}

    def json(self):
        if self._payload is None:
            return json.loads(self.content.decode("utf-8"))
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """Hard guard: a request that bypasses the fakes must fail, not go out."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("real network access attempted")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", refuse)


@pytest.fixture
def cloud(monkeypatch):
    """Fake Dollin login/list and the energy host. Records every POST."""
    state: dict = {
        "calls": [],
        "appliances": [_appliance(SERIAL_1, APPLIANCE_CODE_1)],
        "energy": _rich_responses(),
        "list_code": 0,
        "list_http_status": 0,
        "list_reply": None,
        "login_reply": None,
    }

    def fake_post(self, url, **kwargs):
        state["calls"].append((url, kwargs))
        if url.endswith(LOGIN_PATH):
            if state["login_reply"] is not None:
                return _FakeResponse(state["login_reply"])
            return _FakeResponse({"code": 0, "data": {"accessToken": TOKEN, "uid": UID}})
        if url.endswith(LIST_PATH):
            if state["list_http_status"]:
                status, state["list_http_status"] = state["list_http_status"], 0
                return _FakeResponse({"msg": "unauthorized"}, status=status)
            if state["list_reply"] is not None:
                return _FakeResponse(state["list_reply"])
            if state["list_code"]:
                code, state["list_code"] = state["list_code"], 0
                return _FakeResponse({"code": code, "msg": "token rejected"})
            return _FakeResponse({"code": 0, "data": state["appliances"]})
        name = url.rsplit("/", 1)[-1]
        reply = state["energy"].get(name)
        if isinstance(reply, _FakeResponse):
            return reply
        if isinstance(reply, Exception):
            raise reply
        return _FakeResponse(reply)

    monkeypatch.setattr(requests.Session, "post", fake_post, raising=True)
    return state


def _env() -> dict[str, str]:
    return {"ILETCOMFORT_ACCOUNT": ACCOUNT, "ILETCOMFORT_PASSWORD": PASSWORD}


def _run(tmp_path, *extra, env=None) -> int:
    argv = ["--token-file", str(tmp_path / "token.json"), *extra]
    return energy_probe.main(argv, env=_env() if env is None else env, today=TODAY)


def _energy_calls(state) -> list:
    return [(u, k) for u, k in state["calls"] if "/api/apps-oem/" in u]


def _summary(text: str) -> str:
    begin = text.index(energy_probe.SUMMARY_BEGIN)
    end = text.index(energy_probe.SUMMARY_END)
    return text[begin:end]


# --- request construction ----------------------------------------------------

def test_default_dates_are_yesterday_and_the_last_thirty_days() -> None:
    dates = energy_probe.default_dates(TODAY)

    assert dates.day == date(2026, 11, 27)
    assert dates.end == date(2026, 11, 27)
    assert dates.start == date(2026, 10, 29)
    assert (dates.end - dates.start).days + 1 == 30


def test_build_requests_match_the_app_calls() -> None:
    requests_ = energy_probe.build_requests("SN", energy_probe.default_dates(TODAY))
    by_name = {r.name: r for r in requests_}

    assert [r.name for r in requests_] == [
        "getEnergyLatest",
        "getTotalDetail",
        "getSummaryDetail",
        "getHourInfoList",
        "getAllInfoList",
        "getStartDateForSn",
    ]
    assert by_name["getEnergyLatest"].path == "/api/apps-oem/v3/energy/getEnergyLatest"
    assert by_name["getEnergyLatest"].body == {"sn": "SN", "app": "iLetComfort"}
    assert by_name["getTotalDetail"].body == {"sn": "SN", "app": "iLetComfort"}
    assert by_name["getSummaryDetail"].body == {"sn": "SN", "app": "iLetComfort"}
    assert by_name["getHourInfoList"].body == {"sn": "SN", "day": "2026-11-27", "app": "iLetComfort"}
    assert by_name["getAllInfoList"].body == {
        "sn": "SN",
        "type": "DAY",
        "startTime": "2026-10-29",
        "endTime": "2026-11-27",
        "app": "iLetComfort",
    }
    assert by_name["getStartDateForSn"].path == (
        "/api/apps-oem/energyStatistics/check/getStartDateForSn"
    )
    assert by_name["getStartDateForSn"].body == {"sn": "SN", "nid": "SN", "app": "iLetComfort"}


SIGNED_HEADER_NAMES = {
    "random", "src", "appid", "language", "clienttype", "appvnum", "stamp",
    "deviceid", "sign", "reqid", "accessToken", "Content-Type", "User-Agent",
}
EU_HOSTS = ("https://eu.ibuildinghvac.com", "https://hbtapp-prod.mideaibp.com")
US_HOST = "https://us.ibuildinghvac.com"


def _v1_sign(prefix: str, body: str, random_value: str) -> str:
    cloud_module = energy_probe._cloud
    return hmac.new(
        cloud_module.APP_SECRET.encode("ascii"),
        (prefix + body + random_value).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def test_headers_are_the_v1_app_key_set_with_the_access_token() -> None:
    headers = energy_probe.build_headers('{"sn":"SN","app":"iLetComfort"}', "TOK")

    assert set(headers) == SIGNED_HEADER_NAMES
    assert headers["accessToken"] == "TOK"
    assert headers["Content-Type"] == "application/json"
    assert headers["src"] == "20"
    assert headers["appid"] == energy_probe._cloud.APP_ID
    assert headers["language"] == "en_US"
    assert headers["clienttype"] == "2"
    assert headers["appvnum"] == "1.6.4"
    assert len(headers["stamp"]) == 14 and headers["stamp"].isdigit()
    assert len(headers["deviceid"]) == 32
    assert len(headers["reqid"]) == 32
    assert headers["User-Agent"] == energy_probe._cloud.APP_USER_AGENT
    assert headers["User-Agent"].startswith("iLetComfort/")


def test_integration_client_session_uses_the_shared_user_agent() -> None:
    client = energy_probe.DollinCloudClient(api_base="https://x.invalid")

    assert client._session.headers["User-Agent"] == energy_probe._cloud.APP_USER_AGENT


def test_headers_use_the_shared_sign_v1_with_the_app_key(monkeypatch) -> None:
    seen: list = []

    def spy(json_body, *, use_iot_key=False):
        seen.append((json_body, use_iot_key))
        return "SIG", "RND"

    monkeypatch.setattr(energy_probe._cloud, "sign_v1", spy)

    headers = energy_probe.build_headers("{}", "TOK")

    assert seen == [("{}", False)]
    assert headers["sign"] == "SIG"
    assert headers["random"] == "RND"


def test_headers_match_the_integration_v1_static_values(monkeypatch) -> None:
    """Guard against drift from DollinCloudClient._v1_request.

    Compare what goes on the wire: the session headers merged with the
    request headers, for the integration client and for the probe.
    """
    sent: list[dict[str, str]] = []

    def fake_post(self, url, **kwargs):
        merged = {k.lower(): v for k, v in self.headers.items()}
        merged.update({k.lower(): v for k, v in kwargs["headers"].items()})
        sent.append(merged)
        return _FakeResponse({"code": 0})

    monkeypatch.setattr(requests.Session, "post", fake_post)
    client = energy_probe.DollinCloudClient(api_base="https://x.invalid", access_token="TOK")
    client._v1_request("/p", {}, include_access_token=True)
    request = energy_probe.EndpointRequest("x", "/p", {})
    with requests.Session() as http:
        energy_probe.post_endpoint(http, "https://x.invalid", request, "TOK", timeout=5)

    theirs, ours = sent
    assert set(ours) == set(theirs)
    dynamic = {"random", "stamp", "deviceid", "sign", "reqid"}
    for name in set(ours) - dynamic:
        assert ours[name] == theirs[name], name
    assert ours["user-agent"] == energy_probe._cloud.APP_USER_AGENT


def test_sent_body_is_the_signed_bytes_with_the_app_key(tmp_path, cloud) -> None:
    assert _run(tmp_path) == 0

    calls = _energy_calls(cloud)
    assert calls
    cloud_module = energy_probe._cloud
    for _url, kwargs in calls:
        data = kwargs["data"]
        headers = kwargs["headers"]
        assert type(data) is bytes
        assert data == json.dumps(json.loads(data), separators=(",", ":")).encode("utf-8")
        text = data.decode("utf-8")
        assert headers["sign"] == _v1_sign(cloud_module.APP_KEY, text, headers["random"])
        assert headers["sign"] != _v1_sign(cloud_module.IOT_KEY, text, headers["random"])
        assert set(headers) == SIGNED_HEADER_NAMES


def test_main_posts_every_endpoint_with_token_header_and_app_field(tmp_path, cloud) -> None:
    assert _run(tmp_path) == 0

    calls = _energy_calls(cloud)
    assert len(calls) == 12  # 6 endpoints on each of the two EU hosts
    for url, kwargs in calls:
        assert url.startswith(EU_HOSTS)
        assert kwargs["headers"]["accessToken"] == TOKEN
        assert kwargs["headers"]["Content-Type"] == "application/json"
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] > 0
        body = json.loads(kwargs["data"])
        assert body["app"] == "iLetComfort"
        assert body["sn"] == SERIAL_1
    hour = json.loads(next(k for u, k in calls if u.endswith("getHourInfoList"))["data"])
    assert hour["day"] == "2026-11-27"


def test_main_honours_date_overrides(tmp_path, cloud) -> None:
    _run(tmp_path, "--day", "2026-11-01", "--start", "2026-10-01", "--end", "2026-10-31")

    calls = {u.rsplit("/", 1)[-1]: json.loads(k["data"]) for u, k in _energy_calls(cloud)}
    assert calls["getHourInfoList"]["day"] == "2026-11-01"
    assert calls["getAllInfoList"]["startTime"] == "2026-10-01"
    assert calls["getAllInfoList"]["endTime"] == "2026-10-31"


def test_main_rejects_a_start_after_the_end(tmp_path, cloud) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(tmp_path, "--start", "2026-11-02", "--end", "2026-11-01")
    assert excinfo.value.code != 0


def test_main_uses_the_host_override(tmp_path, cloud, capsys) -> None:
    _run(tmp_path, "--host", "https://energy.example.invalid/")

    calls = _energy_calls(cloud)
    assert len(calls) == 6
    assert all(u.startswith("https://energy.example.invalid/api/apps-oem/") for u, _ in calls)
    summary = _summary(capsys.readouterr().out)
    assert [ln for ln in summary.splitlines() if ln.startswith("host ")] == [
        "host #1 energy.example.invalid",
    ]


def test_region_eu_probes_both_hosts_in_order(tmp_path, cloud, capsys) -> None:
    assert _run(tmp_path, "--region", "eu") == 0

    hosts = []
    for url, _ in _energy_calls(cloud):
        host = url.split("/api/apps-oem/")[0]
        if not hosts or hosts[-1] != host:
            hosts.append(host)
    assert hosts == list(EU_HOSTS)
    summary = _summary(capsys.readouterr().out)
    assert [ln for ln in summary.splitlines() if ln.startswith("host ")] == [
        "host #1 eu.ibuildinghvac.com",
        "host #2 hbtapp-prod.mideaibp.com",
    ]
    # Each host block has its own appliance block and endpoint lines.
    assert summary.count("appliance #1 (sn8 171H120F)") == 2
    assert summary.count("getStartDateForSn:") == 2


def test_main_refuses_a_host_that_is_not_https(tmp_path, cloud) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(tmp_path, "--host", "http://energy.example.invalid")
    assert excinfo.value.code != 0
    assert _energy_calls(cloud) == []


def test_default_region_is_eu(tmp_path, cloud) -> None:
    _run(tmp_path)

    login_url = next(u for u, _ in cloud["calls"] if u.endswith(LOGIN_PATH))
    assert login_url.startswith("https://eu.dollin.net")


def test_region_us_probes_the_us_ibuilding_host(tmp_path, cloud, capsys) -> None:
    assert _run(tmp_path, "--region", "us") == 0

    out = capsys.readouterr().out
    assert "no US energy host is known" not in out
    calls = _energy_calls(cloud)
    assert len(calls) == 6
    assert all(u.startswith(US_HOST + "/api/apps-oem/") for u, _ in calls)
    assert [ln for ln in _summary(out).splitlines() if ln.startswith("host ")] == [
        "host #1 us.ibuildinghvac.com",
    ]


# --- redaction ----------------------------------------------------------------

def test_summary_never_leaks_planted_secrets_or_values(tmp_path, cloud, capsys) -> None:
    cloud["appliances"] = [
        _appliance(SERIAL_1, APPLIANCE_CODE_1),
        _appliance(SERIAL_2, APPLIANCE_CODE_2),
    ]

    assert _run(tmp_path) == 0

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    for secret in (
        SERIAL_1, SERIAL_2, SERIAL_1[:16], APPLIANCE_CODE_1, APPLIANCE_CODE_2,
        TOKEN, ACCOUNT, PASSWORD, UID, NAME, "owner@example.invalid",
        "987654", "123456.789", "serial used as a key", "hbtapp-prod.mideaibp.com/api",
    ):
        assert secret not in combined, secret


def test_summary_prints_the_shape_enums_and_date_patterns(tmp_path, cloud, capsys) -> None:
    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    assert "appliance #1 (sn8 171H120F)" in summary
    assert "getAllInfoList" in summary
    assert "electricityInfoDTOS: list[2]" in summary
    assert "electricityInfoListDTOS: list[0..2]" in summary
    assert '"dhw"' in summary and '"heat"' in summary
    assert '"kWh"' in summary
    assert '"9999-99-99"' in summary
    assert '"9999-99-99 99:99"' in summary
    assert "copInfoListDTOS: null" in summary


def test_summary_flags_whether_numbers_are_all_zero(tmp_path, cloud, capsys) -> None:
    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    hour_block = summary.split("getHourInfoList")[1].split("getAllInfoList")[0]
    assert "all zero/null: yes" in hour_block
    all_block = summary.split("getAllInfoList")[1].split("getStartDateForSn")[0]
    assert "all zero/null: no" in all_block
    total_block = summary.split("getTotalDetail")[1].split("getSummaryDetail")[0]
    assert "numeric str" in total_block
    assert "all zero/null: no" in total_block


def test_enum_field_with_a_serial_value_is_not_printed() -> None:
    lines = energy_probe.describe_shape({"type": SERIAL_1, "unit": "kWh"}, secrets=frozenset())
    text = "\n".join(lines)

    assert SERIAL_1 not in text
    assert "<other>" in text
    assert '"kWh"' in text


def test_data_keys_that_look_like_values_are_collapsed() -> None:
    lines = energy_probe.describe_shape(
        {"2026-11-01": 1.5, SERIAL_1: 2, "goodKey": 3}, secrets=frozenset({SERIAL_1}),
    )
    text = "\n".join(lines)

    assert "2026-11-01" not in text
    assert SERIAL_1 not in text
    assert "goodKey" in text
    assert energy_probe.OTHER_KEY in text


def test_bool_is_not_counted_as_a_number() -> None:
    text = "\n".join(energy_probe.describe_shape({"flag": True}, secrets=frozenset()))

    assert "flag: bool" in text


def test_shape_depth_and_size_are_capped() -> None:
    deep: object = 1
    for _ in range(100):
        deep = {"k": deep}
    wide = {f"key{i}": i for i in range(1000)}

    deep_lines = energy_probe.describe_shape(deep, secrets=frozenset())
    wide_lines = energy_probe.describe_shape(wide, secrets=frozenset())

    assert len(deep_lines) <= energy_probe.MAX_SHAPE_LINES + 1
    assert any("depth limit" in line for line in deep_lines)
    assert len(wide_lines) <= energy_probe.MAX_SHAPE_LINES + 1


def test_error_message_is_redacted_and_truncated(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = _envelope(
        None, success=False, code=500, msg=f"bad {SERIAL_1} {TOKEN} " + "x" * 500,
    )

    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    line = next(ln for ln in summary.splitlines() if "errorMsg" in ln and "bad" in ln)
    assert SERIAL_1 not in line and TOKEN not in line
    assert energy_probe.REDACTED in line
    assert len(line.split("errorMsg=", 1)[1]) <= 130


def test_region_mismatch_code_is_explained(tmp_path, cloud, capsys) -> None:
    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    block = summary.split("getSummaryDetail")[1].split("getHourInfoList")[0]
    assert "errorCode=3114016" in block
    assert (
        "note: this host does not accept a token from this account's region; "
        "with two EU hosts, one of them can be the wrong host"
    ) in block
    assert "ok=no" in block


def test_echoed_signature_is_redacted_in_the_summary(tmp_path, cloud, monkeypatch, capsys) -> None:
    # A short signature is not caught by the long-id pattern, so only the
    # signature secret can remove it.
    monkeypatch.setattr(
        energy_probe._cloud, "sign_v1", lambda _body, *, use_iot_key=False: ("zqsig", "1"),
    )
    cloud["energy"]["getEnergyLatest"] = _envelope(
        {"zqsig": 1}, success=False, code=3014, msg="bad zqsig",
    )

    _run(tmp_path)

    captured = capsys.readouterr()
    assert "zqsig" not in captured.out + captured.err
    block = _summary(captured.out).split("getEnergyLatest")[1].split("getTotalDetail")[0]
    assert energy_probe.REDACTED in block
    assert energy_probe.OTHER_KEY in block


def test_unexpected_endpoint_error_does_not_stop_the_run(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = UnicodeEncodeError("latin-1", SERIAL_1, 0, 1, SERIAL_1)
    raw = tmp_path / "raw.json"

    assert _run(tmp_path, "--save-raw", str(raw)) == 0

    out = capsys.readouterr().out
    assert SERIAL_1 not in _summary(out)
    summary = _summary(out)
    assert summary.count("getEnergyLatest: request failed: UnicodeEncodeError") == 2
    assert "host #2 hbtapp-prod.mideaibp.com" in summary
    assert summary.count("getStartDateForSn:") == 2
    entries = json.loads(raw.read_text(encoding="utf-8"))["responses"]
    assert len(entries) == 12
    assert entries[0]["error"] == "request failed: UnicodeEncodeError"


def test_signature_rejection_code_is_explained(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = {"success": False, "errorCode": 3014, "errorMsg": None}

    _run(tmp_path)

    block = _summary(capsys.readouterr().out).split("getEnergyLatest")[1].split("getTotalDetail")[0]
    assert "errorCode=3014" in block
    assert "note: request signature rejected (missing or wrong signing)" in block


def test_ok_verdict_needs_success_and_code_200(tmp_path, cloud, capsys) -> None:
    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    block = summary.split("getTotalDetail")[1].split("getSummaryDetail")[0]
    assert "ok=yes" in block


def test_non_json_and_http_errors_print_only_status_and_size(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = _FakeResponse(content=f"<html>{SERIAL_1}</html>".encode())
    cloud["energy"]["getTotalDetail"] = _FakeResponse(content=f"oops {SERIAL_1}".encode(), status=502)
    cloud["energy"]["getSummaryDetail"] = requests.Timeout(f"timed out {SERIAL_1}")

    assert _run(tmp_path) == 0

    out = capsys.readouterr().out
    summary = _summary(out)
    assert SERIAL_1 not in out
    latest = summary.split("getEnergyLatest")[1].split("getTotalDetail")[0]
    assert "HTTP 200" in latest and "not JSON" in latest and "bytes" in latest
    total = summary.split("getTotalDetail")[1].split("getSummaryDetail")[0]
    assert "HTTP 502" in total
    timeout = summary.split("getSummaryDetail")[1].split("getHourInfoList")[0]
    assert "Timeout" in timeout
    # The probe keeps going after a failed endpoint.
    assert "getStartDateForSn" in summary


def test_json_that_is_not_an_envelope_is_handled(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = [1, 2, 3]

    assert _run(tmp_path) == 0

    block = _summary(capsys.readouterr().out).split("getEnergyLatest")[1].split("getTotalDetail")[0]
    assert "not an envelope" in block


def test_serial_form_is_described_without_the_serial(tmp_path, cloud, capsys) -> None:
    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    assert "sn: 32 chars, plain C3 serial form: yes" in summary


def test_untrusted_sn8_is_not_printed(tmp_path, cloud, capsys) -> None:
    cloud["appliances"] = [_appliance("x" * 32, APPLIANCE_CODE_1, sn8="<script>alert(1)</script>")]

    _run(tmp_path)

    out = capsys.readouterr().out
    assert "<script>" not in out
    assert "appliance #1 (sn8 unknown)" in out


def test_multiple_appliances_are_probed_and_labelled(tmp_path, cloud, capsys) -> None:
    cloud["appliances"] = [
        _appliance(SERIAL_1, APPLIANCE_CODE_1),
        _appliance(SERIAL_2, APPLIANCE_CODE_2, sn8="17100003"),
    ]

    assert _run(tmp_path) == 0

    out = capsys.readouterr().out
    assert "appliance #1 (sn8 171H120F)" in out
    assert "appliance #2 (sn8 17100003)" in out
    serials = {json.loads(k["data"])["sn"] for _, k in _energy_calls(cloud)}
    assert serials == {SERIAL_1, SERIAL_2}
    assert len(_energy_calls(cloud)) == 24  # 2 appliances x 6 endpoints x 2 EU hosts


def test_no_appliances_is_reported_with_success(tmp_path, cloud, capsys) -> None:
    cloud["appliances"] = []

    assert _run(tmp_path) == 0
    assert "No appliances" in capsys.readouterr().out
    assert _energy_calls(cloud) == []


# --- --save-raw -----------------------------------------------------------------

def test_save_raw_writes_full_responses_without_the_token(tmp_path, cloud, capsys) -> None:
    raw = tmp_path / "raw.json"

    assert _run(tmp_path, "--save-raw", str(raw)) == 0

    blob = raw.read_text(encoding="utf-8")
    assert TOKEN not in blob
    assert PASSWORD not in blob
    assert ACCOUNT not in blob
    assert SERIAL_1 in blob  # the user's own file keeps the full data
    assert "987654.321" in blob
    assert energy_probe.REDACTED in blob  # the echoed token was replaced
    data = json.loads(blob)
    assert {entry["endpoint"] for entry in data["responses"]} >= {"getAllInfoList"}
    assert stat.S_IMODE(raw.stat().st_mode) == 0o600

    out = capsys.readouterr().out
    assert "Do NOT post" in out
    # The path is outside the pasteable summary block.
    assert str(raw) not in _summary(out)


def test_echoed_signature_is_removed_from_the_raw_file(tmp_path, cloud, monkeypatch, capsys) -> None:
    fake_post = requests.Session.post

    def echo_post(self, url, **kwargs):
        response = fake_post(self, url, **kwargs)
        if "/api/apps-oem/" in url:
            sign = kwargs["headers"]["sign"]
            return _FakeResponse(_envelope({"echo": sign}, success=False, code=3014, msg=f"bad {sign}"))
        return response

    monkeypatch.setattr(requests.Session, "post", echo_post)
    raw = tmp_path / "raw.json"

    assert _run(tmp_path, "--save-raw", str(raw)) == 0

    signs = {k["headers"]["sign"] for _, k in _energy_calls(cloud)}
    blob = raw.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert signs
    for sign in signs:
        assert sign not in blob
        assert sign not in captured.out + captured.err
    assert energy_probe.REDACTED in blob


def test_token_and_signature_never_reach_output_or_raw_file(tmp_path, cloud, capsys) -> None:
    raw = tmp_path / "raw.json"

    assert _run(tmp_path, "--save-raw", str(raw)) == 0

    calls = _energy_calls(cloud)
    signs = {k["headers"]["sign"] for _, k in calls}
    randoms = {k["headers"]["random"] for _, k in calls}
    assert signs and randoms
    captured = capsys.readouterr()
    blob = raw.read_text(encoding="utf-8")
    for text in (captured.out, captured.err, blob):
        assert TOKEN not in text
        for value in signs | randoms:
            assert value not in text
        assert "accessToken" not in text
    hosts = [entry["host"] for entry in json.loads(blob)["responses"]]
    assert hosts[0] == "eu.ibuildinghvac.com"
    assert hosts[-1] == "hbtapp-prod.mideaibp.com"


# --- credentials and login ----------------------------------------------------------

def test_missing_credentials_exits_non_zero(tmp_path, cloud, capsys) -> None:
    rc = _run(tmp_path, env={})

    assert rc != 0
    assert "ILETCOMFORT_ACCOUNT" in capsys.readouterr().err
    assert cloud["calls"] == []


def test_there_is_no_credentials_or_serial_option() -> None:
    parser_help = energy_probe.build_parser().format_help()

    assert "--password" not in parser_help
    assert "--account" not in parser_help
    assert "--sn" not in parser_help
    assert "--serial" not in parser_help
    assert "--appliance" not in parser_help


def test_credentials_on_argv_are_rejected(tmp_path, cloud) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(tmp_path, "--password", PASSWORD, env={})
    assert excinfo.value.code != 0
    assert cloud["calls"] == []


def test_login_war_warning_is_printed_before_login(tmp_path, cloud, capsys) -> None:
    _run(tmp_path)

    out = capsys.readouterr().out
    assert "one active session" in out
    assert "Logged in" in out
    assert out.index("one active session") < out.index("Logged in")


def test_login_failure_exits_non_zero(tmp_path, monkeypatch, capsys) -> None:
    def fake_post(self, url, **kwargs):
        return _FakeResponse({"code": 14001, "msg": "bad password"})

    monkeypatch.setattr(requests.Session, "post", fake_post, raising=True)

    rc = _run(tmp_path)

    assert rc != 0
    assert "Login failed" in capsys.readouterr().err


def test_cached_token_is_reused(tmp_path, cloud) -> None:
    (tmp_path / "token.json").write_text(json.dumps({"access_token": TOKEN}), encoding="utf-8")

    assert _run(tmp_path) == 0

    assert not any(u.endswith(LOGIN_PATH) for u, _ in cloud["calls"])


def test_rejected_cached_token_logs_in_again(tmp_path, cloud) -> None:
    (tmp_path / "token.json").write_text(json.dumps({"access_token": "STALE"}), encoding="utf-8")
    cloud["list_code"] = 14005

    assert _run(tmp_path) == 0

    assert any(u.endswith(LOGIN_PATH) for u, _ in cloud["calls"])
    assert len(_energy_calls(cloud)) == 6 * len(EU_HOSTS)


def test_rejected_cached_token_without_credentials_exits_non_zero(tmp_path, cloud, capsys) -> None:
    (tmp_path / "token.json").write_text(json.dumps({"access_token": "STALE"}), encoding="utf-8")
    cloud["list_code"] = 14005

    rc = _run(tmp_path, env={})

    assert rc != 0
    assert _energy_calls(cloud) == []


def test_token_file_is_private(tmp_path, cloud) -> None:
    _run(tmp_path)

    token_file = tmp_path / "token.json"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600


# --- runs without Home Assistant -------------------------------------------------------

_BOOTSTRAP = textwrap.dedent(
    """
    import importlib.abc, runpy, sys

    class _Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name == "homeassistant" or name.startswith("homeassistant."):
                raise ModuleNotFoundError(f"No module named {name!r}")
            return None

    sys.meta_path.insert(0, _Block())
    try:
        import custom_components.iletcomfort  # noqa: F401
    except ModuleNotFoundError:
        pass
    else:
        raise SystemExit("blocker failed: the integration package imported")
    for mod in list(sys.modules):
        if mod.startswith("custom_components"):
            del sys.modules[mod]
    sys.argv = [sys.argv[1], *sys.argv[2:]]
    runpy.run_path(sys.argv[0], run_name="__main__")
    """
)


def _run_without_homeassistant(tmp_path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ILETCOMFORT_")}
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["HOME"] = str(tmp_path)
    # No network: every request goes to a closed local port.
    for key in ("NO_PROXY", "no_proxy"):
        env.pop(key, None)
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY"):
        env[key] = "http://127.0.0.1:9"
    return subprocess.run(
        [sys.executable, "-c", _BOOTSTRAP, str(SCRIPT), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_help_works_without_home_assistant(tmp_path) -> None:
    result = _run_without_homeassistant(tmp_path, "--help")

    assert result.returncode == 0, result.stderr
    assert "energy" in result.stdout.lower()


def test_missing_credentials_without_home_assistant(tmp_path) -> None:
    result = _run_without_homeassistant(
        tmp_path, "--token-file", str(tmp_path / "none.json"),
    )

    assert result.returncode == 2, result.stderr
    assert "ILETCOMFORT_ACCOUNT" in result.stderr
    assert "Traceback" not in result.stderr


# --- robustness ----------------------------------------------------------------

def test_a_summary_crash_does_not_stop_the_other_endpoints(tmp_path, cloud, capsys, monkeypatch) -> None:
    real = energy_probe.summarize_result

    def flaky(name, result, secrets):
        if name == "getTotalDetail":
            raise RuntimeError(SERIAL_1)
        return real(name, result, secrets)

    monkeypatch.setattr(energy_probe, "summarize_result", flaky)

    assert _run(tmp_path) == 0

    out = capsys.readouterr().out
    summary = _summary(out)
    assert "getTotalDetail: summary failed (RuntimeError)" in summary
    assert "getStartDateForSn" in summary
    assert SERIAL_1 not in out


def test_cached_token_from_the_other_region_logs_in_again(tmp_path, cloud) -> None:
    """A US token on eu.dollin.net gives a non-auth code (an ApiError)."""
    (tmp_path / "token.json").write_text(json.dumps({"access_token": "US-TOKEN"}), encoding="utf-8")
    cloud["list_code"] = 9999

    assert _run(tmp_path) == 0

    assert any(u.endswith(LOGIN_PATH) for u, _ in cloud["calls"])
    assert len(_energy_calls(cloud)) == 6 * len(EU_HOSTS)


def test_default_token_file_is_per_region(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    args, _dates = energy_probe._parse_args(["--region", "us"], TODAY)

    assert args.token_file == tmp_path / ".iletcomfort_energy_token_us.json"
    assert energy_probe.default_token_file("eu").name == ".iletcomfort_energy_token_eu.json"


# --- review hardening -------------------------------------------------------------

EMAIL = "John.Doe@Example.com"


def _assert_no_email(text: str) -> None:
    lowered = text.lower()
    assert "john.doe" not in lowered
    assert "example.com" not in lowered


def test_login_failure_message_does_not_leak_the_account(tmp_path, cloud, capsys) -> None:
    cloud["login_reply"] = {
        "code": 14001,
        "msg": "account John.Doe@Example.com / john.doe%40example.com / JOHN.DOE@EXAMPLE.COM not exist",
    }

    rc = _run(tmp_path, env={"ILETCOMFORT_ACCOUNT": "john.doe@example.com", "ILETCOMFORT_PASSWORD": PASSWORD})

    assert rc == 1
    captured = capsys.readouterr()
    _assert_no_email(captured.out + captured.err)
    assert "Login failed" in captured.err


def test_error_message_secrets_match_case_and_url_encoding(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = _envelope(
        None, success=False, code=500,
        msg=(
            f"{SERIAL_1.lower()} {NAME.upper()} {EMAIL.upper()} "
            "john.doe%40example.com"
        ),
    )

    _run(tmp_path, env={"ILETCOMFORT_ACCOUNT": EMAIL, "ILETCOMFORT_PASSWORD": PASSWORD})

    out = capsys.readouterr().out
    assert SERIAL_1.lower() not in out.lower()
    assert NAME.lower() not in out.lower()
    _assert_no_email(out)


def test_error_message_hides_every_number(tmp_path, cloud, capsys) -> None:
    cloud["energy"]["getEnergyLatest"] = _envelope(
        None, success=False, code=500,
        msg=f"total 1234.56 kWh exceeds 999.9 for {SERIAL_1[-12:]}",
    )

    _run(tmp_path)

    summary = _summary(capsys.readouterr().out)
    line = next(ln for ln in summary.splitlines() if "exceeds" in ln)
    message = line.split("errorMsg=", 1)[1]
    assert not any(ch.isdigit() for ch in message)
    assert "<n>" in message


def test_enum_values_with_digits_or_secrets_in_any_case_are_hidden() -> None:
    lines = energy_probe.describe_shape(
        [{"type": NAME.lower()}, {"type": "heat"}, {"unit": "kWh 12.5"}, {"unit": "kWh"}],
        secrets=frozenset({NAME}),
    )
    text = "\n".join(lines)

    assert NAME.lower() not in text.lower()
    assert "12.5" not in text
    assert '"heat"' in text and '"kWh"' in text
    assert energy_probe.OTHER_ENUM in text


def test_keys_that_look_like_identifiers_or_secrets_are_collapsed() -> None:
    hex_uid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    lines = energy_probe.describe_shape(
        {hex_uid: 1, "abc1234": 2, "grandmas_pump": 3, "totalElectricity": 4, "dhw2": 5},
        secrets=frozenset({"Grandmas_Pump"}),
    )
    text = "\n".join(lines)

    assert hex_uid not in text
    assert "abc1234" not in text
    assert "grandmas_pump" not in text
    assert "totalElectricity" in text
    assert "dhw2" in text


def test_fractional_timeout_is_passed_as_a_float(tmp_path, cloud) -> None:
    assert _run(tmp_path, "--timeout", "0.5") == 0

    for _url, kwargs in cloud["calls"]:
        assert kwargs["timeout"] == 0.5


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "0.0"])
def test_bad_timeout_is_refused(tmp_path, cloud, value) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(tmp_path, "--timeout", value)
    assert excinfo.value.code != 0
    assert cloud["calls"] == []


@pytest.mark.parametrize(
    ("login_reply", "list_reply", "error_name"),
    [
        ({"code": 0, "data": None}, None, "TypeError"),
        ({"code": 0, "data": {}}, None, "KeyError"),
        (None, ["not", "an", "envelope"], "AttributeError"),
    ],
)
def test_malformed_login_or_list_reply_exits_cleanly(
    tmp_path, cloud, capsys, login_reply, list_reply, error_name,
) -> None:
    cloud["login_reply"] = login_reply
    cloud["list_reply"] = list_reply

    rc = _run(tmp_path)

    assert rc == 1
    err = capsys.readouterr().err
    assert error_name in err
    assert "Traceback" not in err
    assert _energy_calls(cloud) == []


def test_list_reply_without_a_list_exits_cleanly(tmp_path, cloud, capsys) -> None:
    cloud["list_reply"] = {"code": 0, "data": None}

    assert _run(tmp_path) == 1
    assert "unknown format" in capsys.readouterr().err


@pytest.mark.parametrize("status", [401, 403])
def test_http_auth_error_on_a_cached_token_logs_in_again(tmp_path, cloud, status) -> None:
    (tmp_path / "token.json").write_text(json.dumps({"access_token": "STALE"}), encoding="utf-8")
    cloud["list_http_status"] = status

    assert _run(tmp_path) == 0

    assert any(u.endswith(LOGIN_PATH) for u, _ in cloud["calls"])
    assert len(_energy_calls(cloud)) == 6 * len(EU_HOSTS)


def test_http_server_error_on_a_cached_token_does_not_log_in(tmp_path, cloud, capsys) -> None:
    (tmp_path / "token.json").write_text(json.dumps({"access_token": "STALE"}), encoding="utf-8")
    cloud["list_http_status"] = 500

    assert _run(tmp_path) == 1
    assert not any(u.endswith(LOGIN_PATH) for u, _ in cloud["calls"])


def test_save_raw_redacts_the_account_in_any_case(tmp_path, cloud) -> None:
    cloud["energy"]["getTotalDetail"] = _envelope({"owner": EMAIL.upper(), "token": TOKEN.lower()})
    raw = tmp_path / "raw.json"

    _run(tmp_path, "--save-raw", str(raw), env={"ILETCOMFORT_ACCOUNT": EMAIL, "ILETCOMFORT_PASSWORD": PASSWORD})

    blob = raw.read_text(encoding="utf-8").lower()
    assert EMAIL.lower() not in blob
    assert TOKEN.lower() not in blob


def test_redact_text_is_fast_on_a_long_message_without_spaces() -> None:
    """A long server message (stack trace, base64) must not stall the probe."""
    import time

    text = "x" * 100_000
    started = time.monotonic()
    energy_probe.redact_text(text, [ACCOUNT])
    energy_probe.redact_text(text, [ACCOUNT], keep_numbers=True)
    assert time.monotonic() - started < 1.0


def test_redact_text_cut_does_not_leave_part_of_an_email() -> None:
    """The input cut must not split an address so that the regex misses it."""
    cut = energy_probe.MAX_REDACT_INPUT
    for offset in range(1, 30):
        text = "x " * ((cut - offset) // 2) + "john.doe@example.com tail"
        cleaned = energy_probe.redact_text(text, [], keep_numbers=True)
        assert "john" not in cleaned
        assert "example" not in cleaned

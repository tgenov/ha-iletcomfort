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
        if callable(reply):
            # Dispatch on the request body (for example the ``day`` field).
            reply = reply(json.loads(kwargs["data"]))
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
    request = energy_probe.EndpointRequest(energy_probe._energy.EnergyQuery.energy_latest("SN"))
    with requests.Session() as http:
        energy_probe.post_endpoint(http, "https://x.invalid", request, "TOK", timeout=5)

    theirs, ours = sent
    assert set(ours) == set(theirs)
    dynamic = {"random", "stamp", "deviceid", "sign", "reqid"}
    for name in set(ours) - dynamic:
        assert ours[name] == theirs[name], name
    assert ours["user-agent"] == energy_probe._cloud.APP_USER_AGENT


def test_probe_loads_energy_cloud_with_the_shared_cloud_module() -> None:
    energy = energy_probe._energy

    assert energy is sys.modules[f"{energy_probe._SHIM}.energy_cloud"]
    assert energy.cloud is energy_probe._cloud
    assert energy_probe.ENERGY_HOSTS is energy.ENERGY_HOSTS
    assert energy_probe.build_headers is energy.build_headers


def test_requests_and_headers_come_from_energy_cloud(tmp_path, cloud, monkeypatch) -> None:
    energy = energy_probe._energy
    built: list[tuple[str, str]] = []
    signed: list[tuple[str, str, dict[str, str]]] = []
    real_build_request = energy.build_request
    real_build_headers = energy.build_headers

    def spy_request(query):
        path, body_text = real_build_request(query)
        built.append((path, body_text))
        return path, body_text

    def spy_headers(body_text, token, **kwargs):
        headers = real_build_headers(body_text, token, **kwargs)
        signed.append((body_text, token, headers))
        return headers

    monkeypatch.setattr(energy, "build_request", spy_request)
    monkeypatch.setattr(energy, "build_headers", spy_headers)

    assert _run(tmp_path) == 0

    calls = _energy_calls(cloud)
    assert len(calls) == len(built) == len(signed) == 12
    for (url, kwargs), (path, body_text), (signed_body, token, headers) in zip(
        calls, built, signed, strict=True,
    ):
        assert url.endswith(path)
        assert kwargs["data"] == body_text.encode("utf-8")
        assert signed_body == body_text
        assert token == TOKEN
        assert kwargs["headers"] is headers
    paths = [path for path, _body in built[:6]]
    assert paths == [
        energy.EnergyEndpoint.ENERGY_LATEST.path,
        energy.EnergyEndpoint.TOTAL_DETAIL.path,
        energy.EnergyEndpoint.SUMMARY_DETAIL.path,
        energy.EnergyEndpoint.HOUR_INFO_LIST.path,
        energy.EnergyEndpoint.ALL_INFO_LIST.path,
        energy.EnergyEndpoint.START_DATE_FOR_SN.path,
    ]


def test_region_hosts_come_from_energy_cloud() -> None:
    energy = energy_probe._energy
    for region in energy.ENERGY_HOSTS:
        args = energy_probe.build_parser().parse_args(["--region", region])
        assert energy_probe.energy_hosts(args) == list(energy.energy_hosts(region))


def test_blank_serial_is_skipped_and_the_run_goes_on(tmp_path, cloud, capsys) -> None:
    """energy_cloud.EnergyQuery refuses a blank serial; the probe skips it first."""
    cloud["appliances"] = [
        _appliance("   ", APPLIANCE_CODE_2),
        _appliance(SERIAL_1, APPLIANCE_CODE_1),
    ]

    assert _run(tmp_path) == 0

    out = capsys.readouterr().out
    assert "skipped: the appliance has no serial" in out
    serials = {json.loads(k["data"])["sn"] for _, k in _energy_calls(cloud)}
    assert serials == {SERIAL_1}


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


# --- --checks -------------------------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

REQ_DAY = date(2026, 11, 27)  # default --day for TODAY
PLUS_ONE = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 28, 14, 30, tzinfo=PLUS_ONE)  # 13:30 UTC
ELEC_COMPONENTS = ("cool", "dhw", "heat", "ibh", "others", "tbh")

# Planted energy values. None of them (or their sums) may reach the output.
HEAT_HOUR = 4321.987
DHW_HOUR = "0.50"  # 2 places: the rounding tolerance of 24 values is 0.12
HEAT_ENERGY = "9876.543"
DHW_ENERGY_ALL, DHW_ENERGY_PRODUCE, DHW_ENERGY_REPRODUCE = "8765.25", "8000.125", "765.125"
COP_VALUE = "3.141"
HIDDEN_VALUE = "5432.109"
LATEST_KW = "6543.21"
PLANTED_VALUES = (
    "4321.987", "4321", "103727", "8765.25", "8000.125", "765.125", "9876.543", "9876",
    "3.141", "5432.109", "6543.21", "18641", "28764",
)


def _stamp(day: date, hour: int) -> str:
    return f"{day.isoformat()} {hour:02d}:00:00"


def _elec_hour_series(day: date, *, broken_hour: int | None = 5, null_from: int | None = None,
                      zero_hour: int | None = None) -> list[dict]:
    """Hourly electricity series: ``all`` is heat + dhw, except at ``broken_hour``."""
    groups: dict[str, list[dict]] = {t: [] for t in ("all", *ELEC_COMPONENTS)}
    for hour in range(24):
        label = _stamp(day, hour)
        values = {t: "0" for t in ELEC_COMPONENTS}
        values["heat"] = HEAT_HOUR  # a number, not a string
        values["dhw"] = DHW_HOUR
        total = f"{HEAT_HOUR + 0.5 + (1 if hour == broken_hour else 0):.3f}"
        values["all"] = total
        if hour == zero_hour:
            values = {t: "0" for t in values}
        if null_from is not None and hour >= null_from:
            values = {t: (None if t == "all" else "") for t in values}
        for t, v in values.items():
            groups[t].append({"statisticalTime": label, "value": v, "unit": "kWh", "type": t})
    return [{"type": t, "electricityInfoListDTOS": pts} for t, pts in groups.items()]


def _energy_points(labels: list[str], *, broken_index: int | None) -> list[dict]:
    rows = {
        "heat": (HEAT_ENERGY, HEAT_ENERGY, "0"),
        "dhw": (DHW_ENERGY_ALL, DHW_ENERGY_PRODUCE, DHW_ENERGY_REPRODUCE),
        "cool": ("0", "0", "0"),
    }
    all_value = f"{float(HEAT_ENERGY) + float(DHW_ENERGY_ALL):.3f}"
    out = []
    for t, (total, produce, reproduce) in {**rows, "all": (all_value, all_value, "0")}.items():
        pts = []
        for i, label in enumerate(labels):
            p = produce
            if t == "heat" and i == broken_index:
                p = "1.0"  # allEnergyProduce != energyProduce + energyReProduce
            pts.append({
                "statisticalTime": label, "allEnergyProduce": total, "energyProduce": p,
                "energyReProduce": reproduce, "type": t, "unit": "kWh",
            })
        out.append({"type": t, "energyInfoListDTOS": pts})
    return out


def _cop(labels: list[str]) -> list[dict]:
    return [{"type": "all", "copInfoListDTOS": [
        {"statisticalTime": label, "value": COP_VALUE, "type": "all"} for label in labels
    ]}]


HIDDEN_KEY = "outdoorTemperatureDTOS"


def _hour_data(day: date, **kwargs) -> dict:
    labels = [_stamp(day, h) for h in range(24)]
    return {
        "electricityInfoDTOS": _elec_hour_series(day, **kwargs),
        "energyInfoListDTOS": _energy_points(labels, broken_index=3),
        "copInfoListDTOS": _cop(labels),
        HIDDEN_KEY: [{"statisticalTime": label, "value": HIDDEN_VALUE, "unit": "℃"} for label in labels],
    }


def _daily_data(start: date, end: date, *, skip_start: bool = True, dhw_factor: float = 13 / 12,
                heat_override: str | None = None) -> dict:
    days = []
    current = start + timedelta(days=1) if skip_start else start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    labels = [d.isoformat() for d in days]
    heat = heat_override or f"{HEAT_HOUR * 24:.3f}"
    dhw = f"{0.5 * 24 * dhw_factor:.3f}"
    all_value = f"{HEAT_HOUR * 24 + 24 * 0.5 + 1:.3f}"  # the hourly sum incl. the broken hour
    groups: dict[str, list[dict]] = {}
    for t in ("all", *ELEC_COMPONENTS):
        value = {"all": all_value, "heat": heat, "dhw": dhw}.get(t, "0")
        groups[t] = [{"statisticalTime": label, "value": value, "unit": "kWh", "type": t} for label in labels]
    # One day where `all` != sum of the components.
    groups["all"][0]["value"] = "1.0"
    return {
        "electricityInfoDTOS": [{"type": t, "electricityInfoListDTOS": p} for t, p in groups.items()],
        "energyInfoListDTOS": _energy_points(labels, broken_index=None),
        "copInfoListDTOS": _cop(labels),
    }


def _checks_responses(*, recheck_changes: int = 0) -> dict:
    defaults = energy_probe.default_dates(TODAY)
    state = {"requested_calls": 0, "today_calls": 0}

    def hourly(body: dict):
        day = date.fromisoformat(body["day"])
        if day == NOW.date():
            state["today_calls"] += 1
            data = _hour_data(day, broken_hour=None, null_from=14, zero_hour=13)
            if state["today_calls"] > 1:
                points = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
                points[14]["value"] = "2.5"  # a new value
                points[3]["value"] = "3.5"  # a changed value
                points[0]["value"] = None  # a removed value
            return _envelope(data)
        state["requested_calls"] += 1
        data = _hour_data(day)
        if state["requested_calls"] > 1:
            for point in data["electricityInfoDTOS"][0]["electricityInfoListDTOS"][:recheck_changes]:
                point["value"] = "777.777"
        return _envelope(data)

    responses = _rich_responses()
    responses["getHourInfoList"] = hourly
    responses["getAllInfoList"] = _envelope(_daily_data(defaults.start, defaults.end))
    responses["getEnergyLatest"] = _envelope({
        "electricityDTO": {"statisticalTime": "2026-11-28 14:00:00", "value": LATEST_KW, "unit": "kW"},
        "energyDTO": {"statisticalTime": "2026-11-28 14:00:00", "value": LATEST_KW, "unit": "kW"},
        "copDTO": {"statisticalTime": "2026-11-28 14:00:00", "value": COP_VALUE},
        "sn": SERIAL_1,
    })
    return responses


class _Sleeper:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _run_checks(tmp_path, *extra, now=NOW, sleep=None, env=None) -> int:
    argv = ["--token-file", str(tmp_path / "token.json"), *extra]
    return energy_probe.main(
        argv, env=_env() if env is None else env, today=TODAY, now=lambda: now,
        sleep=sleep or _Sleeper(),
    )


def _checks_lines(out: str, block: int = 0) -> list[str]:
    summary = _summary(out).splitlines()
    starts = [i for i, ln in enumerate(summary) if ln.strip() == "checks:"]
    start = starts[block] + 1
    lines = []
    for line in summary[start:]:
        if not line.startswith("    "):
            break
        lines.append(line.strip())
    return lines


def _assert_no_planted_values(text: str) -> None:
    for value in (*PLANTED_VALUES, SERIAL_1, TOKEN, ACCOUNT, PASSWORD, APPLIANCE_CODE_1, NAME):
        assert value not in text, value
    # No calendar date other than the requested day and range.
    assert "2026-11-28" not in text
    assert "2026-11-26" not in text


def test_checks_off_keeps_the_summary_and_makes_no_extra_calls(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()
    sleeper = _Sleeper()

    assert _run_checks(tmp_path, sleep=sleeper) == 0

    out = capsys.readouterr().out
    assert "checks:" not in out
    assert len(_energy_calls(cloud)) == 6 * len(EU_HOSTS)
    assert sleeper.calls == []


def test_checks_block_is_printed_for_each_host_and_appliance(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    assert _run_checks(tmp_path, "--checks") == 0

    out = capsys.readouterr().out
    assert _summary(out).count("  checks:") == len(EU_HOSTS)
    # One extra call (today) for each host x appliance.
    assert len(_energy_calls(cloud)) == 7 * len(EU_HOSTS)
    today_days = [
        json.loads(k["data"])["day"] for u, k in _energy_calls(cloud) if u.endswith("getHourInfoList")
    ]
    assert today_days == ["2026-11-27", "2026-11-28"] * len(EU_HOSTS)


def test_checks_hour_labels(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    assert (
        "hour labels (electricity all): points 24, first 00:00:00, last 23:00:00, "
        "1-hour steps: yes, all on the requested day: yes"
    ) in lines


def test_checks_hour_labels_detect_gaps_and_other_days(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    data = _hour_data(REQ_DAY)
    points = data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]
    points[10]["statisticalTime"] = "2026-11-26 10:00:00"
    responses["getHourInfoList"] = lambda body: _envelope(data)
    cloud["energy"] = responses

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    assert any("1-hour steps: no, all on the requested day: no" in ln for ln in lines)


def test_checks_time_zone_hints(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    out = capsys.readouterr().out
    lines = _checks_lines(out)
    assert "time zone: machine UTC offset +01:00" in lines
    # 14:30 local / 13:30 UTC; latest non-null label 13:00, latest non-zero 12:00.
    assert (
        "time zone: today hourly, latest label with a value 13:00:00, "
        "now local minus label 1 h, now UTC minus label 0 h"
    ) in lines
    assert (
        "time zone: today hourly, latest label with a non-zero value 12:00:00, "
        "now local minus label 2 h, now UTC minus label 1 h"
    ) in lines
    assert (
        "time zone: getEnergyLatest electricity time, now local minus time 30 min, "
        "now UTC minus time -30 min"
    ) in lines
    _assert_no_planted_values(out)


def test_checks_time_zone_negative_offset(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()
    now = datetime(2026, 11, 28, 14, 30, tzinfo=timezone(timedelta(hours=-5, minutes=-30)))

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid", now=now)

    lines = _checks_lines(capsys.readouterr().out)
    assert "time zone: machine UTC offset -05:30" in lines


def test_checks_hourly_vs_daily(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    out = capsys.readouterr().out
    lines = _checks_lines(out)
    assert "hourly vs daily electricity heat: equal: yes" in lines
    assert "hourly vs daily electricity all: equal: yes" in lines
    assert "hourly vs daily electricity dhw: equal: no, difference -8%" in lines
    assert "hourly vs daily electricity cool: equal: yes" in lines
    assert "hourly vs daily energy all: equal: no, difference >999%" in lines
    assert "hourly vs daily energy heat: equal: no, difference >999%" in lines
    assert "hourly vs daily COP: skipped (ratio)" in lines
    _assert_no_planted_values(out)


def test_checks_hourly_vs_daily_tiny_denominator_does_not_echo_a_value(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    defaults = energy_probe.default_dates(TODAY)
    responses["getAllInfoList"] = _envelope(
        _daily_data(defaults.start, defaults.end, heat_override="1")
    )
    cloud["energy"] = responses

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    out = capsys.readouterr().out
    lines = _checks_lines(out)
    assert "hourly vs daily electricity heat: equal: no, difference >999%" in lines
    _assert_no_planted_values(out)


def test_checks_hourly_vs_daily_zero_daily_value_is_unknown(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    defaults = energy_probe.default_dates(TODAY)
    responses["getAllInfoList"] = _envelope(
        _daily_data(defaults.start, defaults.end, heat_override="0")
    )
    cloud["energy"] = responses

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    assert (
        "hourly vs daily electricity heat: equal: no, difference unknown (daily value is zero)"
    ) in lines


def test_checks_hourly_vs_daily_unknown_when_the_range_misses_the_day(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(
        tmp_path, "--checks", "--host", "https://energy.example.invalid",
        "--start", "2026-10-01", "--end", "2026-10-31",
    )

    lines = _checks_lines(capsys.readouterr().out)
    assert "hourly vs daily: unknown (the daily range does not include the requested day)" in lines


def test_checks_thermal_fields(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    # 4 types x 24 points; heat hour 3 is broken; reProduce is zero for all but dhw.
    assert (
        "thermal fields hourly (allEnergyProduce = energyProduce + energyReProduce): "
        "yes 95, within rounding 0, no 1, not checked 0, energyReProduce zero 72"
    ) in lines
    assert (
        "thermal fields daily (allEnergyProduce = energyProduce + energyReProduce): "
        "yes 116, within rounding 0, no 0, not checked 0, energyReProduce zero 87"
    ) in lines


def test_checks_category_sums(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    assert "category sums hourly electricity (all = sum of 6 other types): yes 23, within rounding 0, no 1, not checked 0" in lines
    assert "category sums daily electricity (all = sum of 6 other types): yes 28, within rounding 0, no 1, not checked 0" in lines
    assert "category sums hourly energy (all = sum of 3 parts: heat, dhw, cool): yes 24, within rounding 0, no 0, not checked 0" in lines
    assert "category sums daily energy (all = sum of 3 parts: heat, dhw, cool): yes 29, within rounding 0, no 0, not checked 0" in lines


def test_checks_daily_range(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    assert "daily range: requested days 30, points 29, end date present: yes, start date present: no" in lines


def test_checks_hidden_key_name_and_unit(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    lines = _checks_lines(capsys.readouterr().out)
    assert f'other data key: {HIDDEN_KEY}, items 24, points 24, units ["℃"]' in lines


def test_checks_hidden_key_that_looks_like_an_id_is_not_printed(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    data = _hour_data(REQ_DAY)
    data["a1b2c3d4e5f6a7b8"] = data.pop(HIDDEN_KEY)
    for point in data["a1b2c3d4e5f6a7b8"]:
        point["unit"] = "x9z"
    data[SERIAL_1] = [{"unit": "kWh"}]
    responses["getHourInfoList"] = lambda body: _envelope(data)
    cloud["energy"] = responses

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    out = capsys.readouterr().out
    lines = _checks_lines(out)
    assert 'other data key: <data key>, items 24, points 24, units ["<other>"]' in lines
    assert 'other data key: <data key>, items 1, points 1, units ["kWh"]' in lines
    assert "a1b2c3d4e5f6a7b8" not in out
    assert "x9z" not in out
    assert SERIAL_1 not in out


def test_checks_unknown_paths_do_not_stop_the_run(tmp_path, cloud, capsys) -> None:
    # The rich responses have none of the expected structure.
    assert _run_checks(tmp_path, "--checks") == 0

    captured = capsys.readouterr()
    lines = _checks_lines(captured.out)
    assert lines
    allowed = ("time zone: machine UTC offset", "other data key", "hourly vs daily COP: skipped")
    assert all("unknown (" in ln or ln.startswith(allowed) for ln in lines), lines
    assert captured.out.count(energy_probe.SUMMARY_END) == 1
    _assert_no_planted_values(captured.out + captured.err)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "not a dict",
        {"electricityInfoDTOS": "x"},
        {"electricityInfoDTOS": [{"type": "all", "electricityInfoListDTOS": [{"statisticalTime": 5}]}]},
        {"electricityInfoDTOS": [{"type": "all", "electricityInfoListDTOS": [
            {"statisticalTime": "garbage 123456.789", "value": "123.4x"}]}]},
    ],
)
def test_checks_odd_structures_print_unknown(tmp_path, cloud, capsys, payload) -> None:
    responses = _checks_responses()
    responses["getHourInfoList"] = lambda body: _envelope(payload)
    responses["getAllInfoList"] = _envelope(payload)
    responses["getEnergyLatest"] = _envelope(payload)
    cloud["energy"] = responses

    assert _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid") == 0

    captured = capsys.readouterr()
    lines = _checks_lines(captured.out)
    assert any("unknown (" in ln for ln in lines)
    assert "123456.789" not in captured.out
    assert "123.4x" not in captured.out
    assert "garbage" not in captured.out


def test_checks_crash_in_one_check_prints_unknown(tmp_path, cloud, capsys, monkeypatch) -> None:
    cloud["energy"] = _checks_responses()

    def boom(*_args, **_kwargs):
        raise ValueError(f"could not convert {ENERGY_STRING}")

    monkeypatch.setattr(energy_probe, "check_daily_range", boom)

    assert _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid") == 0

    out = capsys.readouterr().out
    lines = _checks_lines(out)
    assert "daily range: unknown (check failed: ValueError)" in lines
    assert ENERGY_STRING not in out
    assert any(ln.startswith("hour labels") for ln in lines)


def test_checks_extra_calls_go_to_the_raw_file_not_the_summary(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()
    raw = tmp_path / "raw.json"

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid", "--save-raw", str(raw))

    entries = json.loads(raw.read_text(encoding="utf-8"))["responses"]
    assert "getHourInfoList (today)" in {e["endpoint"] for e in entries}
    out = capsys.readouterr().out
    assert "getHourInfoList (today)" not in out
    _assert_no_planted_values(out)


def test_recheck_waits_once_and_counts_changed_points(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses(recheck_changes=3)
    sleeper = _Sleeper()

    assert _run_checks(tmp_path, "--checks", "--recheck-minutes", "7", sleep=sleeper) == 0

    captured = capsys.readouterr()
    out = captured.out
    assert sleeper.calls == [7 * 60]
    # The progress line is not part of the pasteable summary.
    assert "Waiting 7 minutes" in captured.err
    assert "Waiting" not in out
    summary = _summary(out)
    assert (
        "recheck after 7 min, host #1 appliance #1, requested day: labels before 24, now 24, "
        "new values 0, changed values 3, removed values 0"
    ) in summary
    # The fixture changes every requested-day reply after the first one, so
    # host #2 compares two changed replies.
    assert "recheck after 7 min, host #2 appliance #1, requested day:" in summary
    # 6 + today + two rechecks (requested day and today) for each host.
    assert len(_energy_calls(cloud)) == 9 * len(EU_HOSTS)
    _assert_no_planted_values(out)


def test_recheck_without_changes_counts_zero(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses(recheck_changes=0)

    _run_checks(tmp_path, "--checks", "--recheck-minutes", "1", "--host", "https://energy.example.invalid")

    assert (
        "recheck after 1 min, host #1 appliance #1, requested day: labels before 24, now 24, "
        "new values 0, changed values 0, removed values 0"
    ) in capsys.readouterr().out


def test_recheck_with_a_failed_refetch_prints_unknown(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    hourly = responses["getHourInfoList"]
    calls = {"n": 0}

    def flaky(body):
        if body["day"] == REQ_DAY.isoformat():
            calls["n"] += 1
            if calls["n"] > 1:
                return _FakeResponse(None, content=b"<html>", status=502)
        return hourly(body)

    responses["getHourInfoList"] = flaky
    cloud["energy"] = responses

    _run_checks(tmp_path, "--checks", "--recheck-minutes", "1", "--host", "https://energy.example.invalid")

    out = capsys.readouterr().out
    assert "recheck after 1 min, host #1 appliance #1, requested day: unknown (" in out


@pytest.mark.parametrize("value", ["31", "-1", "x", "1.5"])
def test_recheck_minutes_is_limited(tmp_path, cloud, value) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run_checks(tmp_path, "--checks", "--recheck-minutes", value)
    assert excinfo.value.code != 0
    assert cloud["calls"] == []


def test_recheck_minutes_needs_checks(tmp_path, cloud) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run_checks(tmp_path, "--recheck-minutes", "5")
    assert excinfo.value.code != 0


def test_recheck_zero_does_not_wait(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()
    sleeper = _Sleeper()

    _run_checks(tmp_path, "--checks", "--recheck-minutes", "0", sleep=sleeper)

    assert sleeper.calls == []
    assert "recheck" not in capsys.readouterr().out


# --- file paths are not printed ------------------------------------------------

PLANTED_USER = "PlantedUserName"


def test_token_file_folder_is_not_printed_after_login(tmp_path, cloud, capsys) -> None:
    folder = tmp_path / PLANTED_USER
    folder.mkdir()
    token_file = folder / "token.json"

    energy_probe.main(["--token-file", str(token_file)], env=_env(), today=TODAY)

    captured = capsys.readouterr()
    assert PLANTED_USER not in captured.out + captured.err
    assert "cached the access token in token.json" in captured.out


def test_token_file_folder_is_not_printed_for_a_cached_token(tmp_path, cloud, capsys) -> None:
    folder = tmp_path / PLANTED_USER
    folder.mkdir()
    token_file = folder / "token.json"
    token_file.write_text(json.dumps({"access_token": TOKEN}), encoding="utf-8")

    energy_probe.main(["--token-file", str(token_file)], env=_env(), today=TODAY)

    captured = capsys.readouterr()
    assert PLANTED_USER not in captured.out + captured.err
    assert "Using the cached access token from token.json" in captured.out


def test_raw_file_folder_is_not_printed(tmp_path, cloud, capsys) -> None:
    folder = tmp_path / PLANTED_USER
    folder.mkdir()
    raw = folder / "raw.json"

    _run(tmp_path, "--save-raw", str(raw))

    captured = capsys.readouterr()
    assert PLANTED_USER not in captured.out + captured.err
    assert "Wrote the raw responses to raw.json" in captured.out


def test_raw_file_write_error_does_not_print_the_folder(tmp_path, cloud, capsys) -> None:
    raw = tmp_path / PLANTED_USER / "missing-dir" / "raw.json"

    _run(tmp_path, "--save-raw", str(raw))

    captured = capsys.readouterr()
    assert PLANTED_USER not in captured.out + captured.err
    assert "raw.json" in captured.err


def test_checks_type_name_that_is_a_secret_is_not_printed(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    hourly = responses["getHourInfoList"]

    def rename(body):
        reply = hourly(body)
        reply["data"]["electricityInfoDTOS"][1]["type"] = NAME
        return reply

    daily = responses["getAllInfoList"]
    daily["data"]["electricityInfoDTOS"][1]["type"] = NAME
    responses["getHourInfoList"] = rename
    cloud["energy"] = responses

    _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid")

    out = capsys.readouterr().out
    assert NAME not in out
    assert "hourly vs daily electricity <other>: " in out


def test_broken_token_file_logs_in_without_printing_the_folder(tmp_path, cloud, capsys) -> None:
    folder = tmp_path / PLANTED_USER
    folder.mkdir()
    token_file = folder / "token.json"
    token_file.write_bytes(b"\xff\xfe not utf-8")

    assert energy_probe.main(["--token-file", str(token_file)], env=_env(), today=TODAY) == 0

    captured = capsys.readouterr()
    assert PLANTED_USER not in captured.out + captured.err
    assert any(u.endswith(LOGIN_PATH) for u, _ in cloud["calls"])



# --- review hardening ------------------------------------------------------------

def _single(tmp_path, *extra, **kwargs) -> int:
    return _run_checks(tmp_path, "--checks", "--host", "https://energy.example.invalid", *extra, **kwargs)


def test_recheck_also_counts_the_today_list(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()

    _single(tmp_path, "--recheck-minutes", "2")

    assert (
        "recheck after 2 min, host #1 appliance #1, today: labels before 24, now 24, "
        "new values 1, changed values 1, removed values 1"
    ) in _summary(capsys.readouterr().out)


def test_recheck_denominator_counts_labels_before_and_now(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    calls = {"n": 0}

    def hourly(body):
        if body["day"] != REQ_DAY.isoformat():
            return _envelope(_hour_data(NOW.date()))
        calls["n"] += 1
        points = [{"statisticalTime": _stamp(REQ_DAY, h), "value": "1.0"} for h in range(2 if calls["n"] == 1 else 5)]
        return _envelope({"electricityInfoDTOS": [{"type": "all", "electricityInfoListDTOS": points}]})

    responses["getHourInfoList"] = hourly
    cloud["energy"] = responses

    _single(tmp_path, "--recheck-minutes", "1")

    assert (
        "requested day: labels before 2, now 5, new values 3, changed values 0, removed values 0"
    ) in capsys.readouterr().out


def test_time_differences_are_clamped_and_hide_the_date(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    hourly = responses["getHourInfoList"]

    def old_today(body):
        if body["day"] == NOW.date().isoformat():
            return _envelope(_hour_data(date(2025, 1, 1)))
        return hourly(body)

    responses["getHourInfoList"] = old_today
    responses["getEnergyLatest"] = _envelope({"electricityDTO": {"statisticalTime": "2025-01-01 00:00:00"}})
    cloud["energy"] = responses

    _single(tmp_path)

    out = capsys.readouterr().out
    lines = _checks_lines(out)
    assert (
        "time zone: today hourly, latest label with a value 23:00:00, "
        "now local minus label >48 h, now UTC minus label >48 h"
    ) in lines
    assert (
        "time zone: getEnergyLatest electricity time, now local minus time >1440 min, "
        "now UTC minus time >1440 min"
    ) in lines
    assert "1002" not in out


def test_time_differences_clamp_in_the_future(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    responses["getEnergyLatest"] = _envelope({"electricityDTO": {"statisticalTime": "2027-06-01 00:00:00"}})
    cloud["energy"] = responses

    _single(tmp_path)

    lines = _checks_lines(capsys.readouterr().out)
    assert (
        "time zone: getEnergyLatest electricity time, now local minus time <-1440 min, "
        "now UTC minus time <-1440 min"
    ) in lines


def test_latest_label_reports_a_bad_label_format(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    hourly = responses["getHourInfoList"]

    def bad_today(body):
        if body["day"] == NOW.date().isoformat():
            return _envelope({"electricityInfoDTOS": [{"type": "all", "electricityInfoListDTOS": [
                {"statisticalTime": "28.11.2026 13h", "value": "1.0"}]}]})
        return hourly(body)

    responses["getHourInfoList"] = bad_today
    cloud["energy"] = responses

    _single(tmp_path)

    lines = _checks_lines(capsys.readouterr().out)
    assert (
        "time zone: today hourly, latest label with a value: unknown (a label is not YYYY-MM-DD HH:MM:SS)"
    ) in lines


def _sum_case(hourly_values: list[str], daily_value) -> dict:
    hourly = {"electricityInfoDTOS": [{"type": "heat", "electricityInfoListDTOS": [
        {"statisticalTime": _stamp(REQ_DAY, h), "value": v} for h, v in enumerate(hourly_values)
    ]}]}
    daily = {"electricityInfoDTOS": [{"type": "heat", "electricityInfoListDTOS": [
        {"statisticalTime": REQ_DAY.isoformat(), "value": daily_value},
    ]}]}
    return {"hourly": hourly, "daily": daily}


@pytest.mark.parametrize(
    ("hourly_values", "daily_value", "expected"),
    [
        (["0.01"] * 24, "0.30", "equal: within rounding"),
        (["0.01"] * 24, "0.24", "equal: yes"),
        (["0.01"] * 24, "0.40", "equal: no, difference -40%"),
        (["0.1"] * 3, "0.3", "equal: yes"),
        (["0.25", "0.25"], "0.5", "equal: yes"),
        (["0.25", "0.25"], "0.51", "equal: within rounding"),
        (["0.25", "0.25"], "0.52", "equal: no, difference -4%"),
        ([0.1, 0.2], "0.3", "equal: yes"),  # float noise must not count
    ],
)
def test_hourly_vs_daily_rounding(hourly_values, daily_value, expected) -> None:
    case = _sum_case(hourly_values, daily_value)
    dates = energy_probe.ProbeDates(REQ_DAY, REQ_DAY, REQ_DAY)

    lines = energy_probe.check_hourly_vs_daily(case["hourly"], case["daily"], dates)

    assert f"electricity heat: {expected}" in lines


@pytest.mark.parametrize(
    ("daily_value", "expected"),
    [
        (1e-310, ">999%"),  # subnormal float
        ("1e-310", ">999%"),
        ("-1e-310", ">999%"),  # the base is the absolute daily value
        ("1e999999999", "-100%"),  # no Decimal overflow
    ],
)
def test_percent_handles_subnormal_and_huge_values(daily_value, expected) -> None:
    case = _sum_case(["1.0"], daily_value)
    dates = energy_probe.ProbeDates(REQ_DAY, REQ_DAY, REQ_DAY)

    lines = energy_probe.check_hourly_vs_daily(case["hourly"], case["daily"], dates)

    assert f"electricity heat: equal: no, difference {expected}" in lines


def test_overflow_in_one_type_does_not_stop_the_other_types() -> None:
    case = _sum_case(["1.0"], "1.0")
    for container in (case["hourly"], case["daily"]):
        group = json.loads(json.dumps(container["electricityInfoDTOS"][0]))
        group["type"] = "dhw"
        container["electricityInfoDTOS"].insert(0, group)
    case["hourly"]["electricityInfoDTOS"][0]["electricityInfoListDTOS"][0]["value"] = "1e999999999"
    case["daily"]["electricityInfoDTOS"][0]["electricityInfoListDTOS"][0]["value"] = "-1e999999999"
    dates = energy_probe.ProbeDates(REQ_DAY, REQ_DAY, REQ_DAY)

    lines = energy_probe.check_hourly_vs_daily(case["hourly"], case["daily"], dates)

    assert "electricity heat: equal: yes" in lines
    assert any(ln.startswith("electricity dhw: ") for ln in lines)


def test_category_and_thermal_sums_accept_rounding() -> None:
    hourly = {
        "electricityInfoDTOS": [
            {"type": "all", "electricityInfoListDTOS": [{"statisticalTime": "t", "value": "0.07"}]},
            {"type": "heat", "electricityInfoListDTOS": [{"statisticalTime": "t", "value": "0.03"}]},
            {"type": "dhw", "electricityInfoListDTOS": [{"statisticalTime": "t", "value": "0.03"}]},
        ],
        "energyInfoListDTOS": [
            {"type": t, "energyInfoListDTOS": [{
                "statisticalTime": "t", "allEnergyProduce": "0.07",
                "energyProduce": "0.03", "energyReProduce": "0.03",
            }]} for t in ("all", "heat", "dhw")
        ],
    }

    category = energy_probe.check_category_sums(hourly, "hourly")
    thermal = energy_probe.check_thermal_fields(hourly)

    assert (
        "hourly electricity (all = sum of 2 other types): yes 0, within rounding 1, no 0, not checked 0"
    ) in category
    # L3: `cool` is missing; the parts that are present are summed.
    assert (
        "hourly energy (all = sum of 2 parts: heat, dhw): yes 0, within rounding 0, no 1, not checked 0"
    ) in category
    assert thermal.startswith("yes 0, within rounding 3, no 0, not checked 0")


def test_empty_strings_in_the_all_series_are_no_value(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    data = _hour_data(REQ_DAY)
    for point in data["electricityInfoDTOS"][0]["electricityInfoListDTOS"]:
        point["value"] = ""
    responses["getHourInfoList"] = lambda body: _envelope(data)
    cloud["energy"] = responses

    _single(tmp_path)

    lines = _checks_lines(capsys.readouterr().out)
    assert "hourly vs daily electricity all: unknown (no hourly values)" in lines
    assert (
        "category sums hourly electricity (all = sum of 6 other types): "
        "yes 0, within rounding 0, no 0, not checked 24"
    ) in lines


def test_other_key_units_are_read_one_level_deeper(tmp_path, cloud, capsys) -> None:
    responses = _checks_responses()
    data = _hour_data(REQ_DAY)
    data["outdoorTemp"] = [
        {"type": "all", "points": [{"statisticalTime": "x", "value": "1", "unit": "°C"}] * 3},
        {"type": "heat", "points": [{"statisticalTime": "x", "value": "1", "unit": "q7"}] * 2},
    ]
    responses["getHourInfoList"] = lambda body: _envelope(data)
    cloud["energy"] = responses

    _single(tmp_path)

    lines = _checks_lines(capsys.readouterr().out)
    assert 'other data key: outdoorTemp, items 2, points 5, units ["<other>", "°C"]' in lines


def test_clock_is_read_after_the_today_fetch(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()
    reads: list[int] = []

    def clock():
        reads.append(len(_energy_calls(cloud)))
        return NOW

    energy_probe.main(
        ["--token-file", str(tmp_path / "token.json"), "--checks", "--host", "https://energy.example.invalid"],
        env=_env(), today=TODAY, now=clock, sleep=_Sleeper(),
    )

    # The clock used for the differences is read after the 7th call (today).
    assert reads[-1] == 7


def test_ctrl_c_during_the_wait_exits_130_without_a_traceback(tmp_path, cloud, capsys) -> None:
    cloud["energy"] = _checks_responses()
    folder = tmp_path / PLANTED_USER
    folder.mkdir()

    def interrupted(_seconds):
        raise KeyboardInterrupt

    rc = energy_probe.main(
        ["--token-file", str(folder / "token.json"), "--checks", "--recheck-minutes", "5",
         "--host", "https://energy.example.invalid"],
        env=_env(), today=TODAY, now=lambda: NOW, sleep=interrupted,
    )

    captured = capsys.readouterr()
    assert rc == 130
    assert "Stopped" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert PLANTED_USER not in captured.out + captured.err


def test_unexpected_error_exits_1_with_the_class_name_only(tmp_path, cloud, capsys, monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise RuntimeError(f"/home/{PLANTED_USER}/x {SERIAL_1}")

    monkeypatch.setattr(energy_probe, "_probe_appliance", boom)

    rc = _run(tmp_path)

    captured = capsys.readouterr()
    assert rc == 1
    assert "RuntimeError" in captured.err
    assert PLANTED_USER not in captured.out + captured.err
    assert SERIAL_1 not in captured.out + captured.err


def test_unreadable_token_file_is_reported_by_name(tmp_path, cloud, capsys) -> None:
    folder = tmp_path / PLANTED_USER
    folder.mkdir()
    token_file = folder / "token.json"
    token_file.write_bytes(b"\xff\xfe not utf-8")

    energy_probe.main(["--token-file", str(token_file)], env=_env(), today=TODAY)

    out = capsys.readouterr().out
    assert "could not read the cached token in token.json (UnicodeDecodeError); logging in again" in out
    assert out.index("could not read") < out.index("Logged in")


def test_a_crash_in_one_type_does_not_stop_the_other_types(monkeypatch) -> None:
    case = _sum_case(["1.0"], "1.0")
    group = json.loads(json.dumps(case["daily"]["electricityInfoDTOS"][0]))
    group["type"] = "dhw"
    group["electricityInfoListDTOS"][0]["value"] = "9.0"
    case["daily"]["electricityInfoDTOS"].insert(0, group)
    hgroup = json.loads(json.dumps(case["hourly"]["electricityInfoDTOS"][0]))
    hgroup["type"] = "dhw"
    case["hourly"]["electricityInfoDTOS"].insert(0, hgroup)

    def overflow(*_args, **_kwargs):
        raise OverflowError("1.0e308")

    monkeypatch.setattr(energy_probe, "_percent", overflow)
    dates = energy_probe.ProbeDates(REQ_DAY, REQ_DAY, REQ_DAY)

    lines = energy_probe.check_hourly_vs_daily(case["hourly"], case["daily"], dates)

    assert "electricity dhw: unknown (check failed: OverflowError)" in lines
    assert "electricity heat: equal: yes" in lines


def test_extract_hourly_temperatures_reads_only_temperature_unit_series() -> None:
    day = date(2026, 7, 15)
    data = _hour_data(day)
    # Replace the hidden outdoor temp series with a realistic diurnal curve.
    data[HIDDEN_KEY] = [
        {"statisticalTime": _stamp(day, h), "value": f"{14.0 + (h if h <= 15 else 30 - h):.1f}", "unit": "℃"}
        for h in range(24)
    ]
    temps = energy_probe.extract_hourly_temperatures(data)
    assert len(temps) == 24
    assert temps[0] == 14.0
    assert temps[15] == 29.0
    # Ignores non-temperature series (e.g. kWh) and out-of-range values.
    no_temp = {k: v for k, v in data.items() if k != HIDDEN_KEY}
    assert energy_probe.extract_hourly_temperatures(no_temp) == {}
    data[HIDDEN_KEY][0]["value"] = "999.0"
    assert 0 not in energy_probe.extract_hourly_temperatures(data)


def test_summarize_temp_profile_formats_days_and_mean_curve() -> None:
    d1, d2 = date(2026, 7, 15), date(2026, 7, 16)
    h1 = {
        "t4DTOS": [
            {"statisticalTime": _stamp(d1, 4), "value": "12.0", "unit": "℃"},
            {"statisticalTime": _stamp(d1, 15), "value": "26.0", "unit": "℃"},
        ]
    }
    h2 = {
        "t4DTOS": [
            {"statisticalTime": _stamp(d2, 4), "value": "14.0", "unit": "℃"},
            {"statisticalTime": _stamp(d2, 15), "value": "28.0", "unit": "℃"},
        ]
    }
    lines = energy_probe.summarize_temp_profile([(d1, h1), (d2, h2), (date(2026, 7, 17), None)])
    assert lines[0] == "2026-07-15 (2 pts, min 12.0@04:00, max 26.0@15:00): 04=12.0 15=26.0"
    assert lines[1] == "2026-07-16 (2 pts, min 14.0@04:00, max 28.0@15:00): 04=14.0 15=28.0"
    assert lines[2] == "2026-07-17: no temperature series"
    assert lines[3] == "mean by hour (trough 13.0@04:00, peak 27.0@15:00): 04=13.0 15=27.0"


def test_temp_days_cli_validation_and_run(tmp_path, cloud, capsys) -> None:
    with pytest.raises(SystemExit):
        energy_probe._parse_args(["--temp-days", "15"], TODAY)
    with pytest.raises(SystemExit):
        energy_probe._parse_args(["--temp-days", "-1"], TODAY)

    token_file = tmp_path / "tok.json"
    rc = energy_probe.main(
        ["--host", "https://eu.ibuildinghvac.com", "--day", "2026-07-15", "--temp-days", "2", "--token-file", str(token_file)],
        env=_env(),
        today=TODAY,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "temperature profile (2 days from 2026-07-15):" in out
    assert "2026-07-15" in out
    assert "2026-07-16" in out
    assert PLANTED_USER not in out
    assert SERIAL_1 not in out

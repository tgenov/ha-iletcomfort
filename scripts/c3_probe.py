#!/usr/bin/env python3
"""Read-only C3 probe for sn8 171H120F units via the iLetComfort cloud.

Diagnostics tool. It only sends *queries* (message type 0x03): C3 subtype
queries and KJRH-120L2 page queries. It cannot send control (SET) frames. Every request/response pair is appended to
``captures/c3_probe.jsonl`` (git-ignored) without account data, tokens or the
full appliance code.

Credentials are read from ``.env`` in the repository root (git-ignored), using
exactly these keys (no other key is ever read or sent anywhere)::

    ILET_EMAIL=...
    ILET_PASSWORD=...
    ILET_REGION=eu        # or us

Values are never printed. The script exits if a key is missing.

Usage (the Home Assistant integration must be disabled meanwhile: the cloud
allows one active session per account):
    python scripts/c3_probe.py status --label "heating on, dhw on"
    python scripts/c3_probe.py probe  --label "baseline"
    python scripts/c3_probe.py pages  --label "heating on" [--pages 2010,2f10,2f12,2f17]
    python scripts/c3_probe.py decode "<hex frame>"      # offline, no login
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_FILE = ROOT / "captures" / "c3_probe.jsonl"

sys.path.insert(0, str(ROOT))
# Import the protocol modules without Home Assistant (same trick as
# scripts/capture_mqtt.py).
_components = types.ModuleType("custom_components")
_components.__path__ = [str(ROOT / "custom_components")]
_iletcomfort = types.ModuleType("custom_components.iletcomfort")
_iletcomfort.__path__ = [str(ROOT / "custom_components" / "iletcomfort")]
sys.modules.setdefault("custom_components", _components)
sys.modules.setdefault("custom_components.iletcomfort", _iletcomfort)

from custom_components.iletcomfort.api import (
    ApiError,
    AuthError,
    ILetComfortClient,
    ITSStatus,
    build_c3_query,
    extract_c3_body,
    mask_identifier,
    parse_hex_response,
)
from custom_components.iletcomfort.const import REGION_URLS
from custom_components.iletcomfort.protocols.kjrh120l2 import (
    apply_kjrh120l2_telemetry,
    build_kjrh120l2_page_query,
    decode_kjrh120l2_sensors,
    decode_kjrh120l2_status,
    kjrh120l2_page_matches,
)
from custom_components.iletcomfort.protocols.redact import (
    redact_frame_hex_for_log,
)

TARGET_SN8 = "171H120F"

# Query body types from midea-local (midealocal/devices/c3/message.py).
# 0x02 is the subtype the integration polls today (placeholder on this model);
# 0x04 is a notify1 body (energy) in midea-local — tried as a query out of
# curiosity, the cloud may reject it.
PROBE_BODY_TYPES: dict[int, str] = {
    0x01: "basic",
    0x02: "its_sensors",
    0x04: "energy",
    0x05: "silence",
    0x07: "eco",
    0x08: "install",
    0x09: "disinfect",
    0x0A: "hmi_para",
    0x10: "unit_para",
}


# ---------------------------------------------------------------------------
# Frame helpers
# ---------------------------------------------------------------------------

def split_frame(raw: bytearray) -> dict[str, Any]:
    """Split an AA frame into header fields and body (body[0] = body type)."""
    if len(raw) < 12 or raw[0] != 0xAA:
        return {"valid": False}
    checksum_ok = ((~sum(raw[1:-1]) + 1) & 0xFF) == raw[-1]
    return {
        "valid": True,
        "length": raw[1],
        "device_type": raw[2],
        "protocol_version": raw[8],
        "message_type": raw[9],
        "body": raw[10:-1],
        "checksum_ok": checksum_ok,
    }


def _s8(value: int) -> int:
    return value - 256 if value > 127 else value


def _u32(b: bytearray, i: int) -> int:
    return (b[i] << 24) | (b[i + 1] << 16) | (b[i + 2] << 8) | b[i + 3]


# ---------------------------------------------------------------------------
# Decoders (midea-local layouts, data_offset = 1)
# ---------------------------------------------------------------------------

def decode_basic(body: bytearray) -> dict[str, Any]:
    """C3BasicBody, data_offset=1."""
    d = 1
    if len(body) < d + 23:
        return {"error": f"body too short for basic layout ({len(body)} bytes)"}
    b1, b2, b3 = body[d], body[d + 1], body[d + 2]
    out: dict[str, Any] = {
        "zone1_power (heating switch)": bool(b1 & 0x01),
        "zone2_power": bool(b1 & 0x02),
        "dhw_power (DHW switch)": bool(b1 & 0x04),
        "zone1_curve": bool(b1 & 0x08),
        "zone2_curve": bool(b1 & 0x10),
        "tbh": bool(b1 & 0x20),
        "fast_dhw": bool(b1 & 0x40),
        "remote_onoff": bool(b1 & 0x80),
        "cap_heat": bool(b2 & 0x01),
        "cap_cool": bool(b2 & 0x02),
        "cap_dhw": bool(b2 & 0x04),
        "cap_double_zone": bool(b2 & 0x08),
        "zone1_temp_type_water": bool(b2 & 0x10),
        "zone2_temp_type_water": bool(b2 & 0x20),
        "room_thermostat_support": bool(b2 & 0x40),
        "room_thermostat_state": bool(b2 & 0x80),
        "time_set": bool(b3 & 0x01),
        "silent_mode": bool(b3 & 0x02),
        "holiday_on": bool(b3 & 0x04),
        "eco_mode": bool(b3 & 0x08),
        "byte3_raw": f"0x{b3:02x}",
        "mode": {2: "COOL", 3: "HEAT"}.get(body[d + 3], f"raw {body[d + 3]}"),
        "mode_auto": body[d + 4],
        "zone1_target_C": body[d + 5],
        "zone2_target_C": body[d + 6],
        "dhw_target_C": body[d + 7],
        "room_target_C": body[d + 8] / 2,
        "zone1_heat_max/min_C": (body[d + 9], body[d + 10]),
        "zone1_cool_max/min_C": (body[d + 11], body[d + 12]),
        "zone2_heat_max/min_C": (body[d + 13], body[d + 14]),
        "zone2_cool_max/min_C": (body[d + 15], body[d + 16]),
        "room_max/min_C": (body[d + 17] / 2, body[d + 18] / 2),
        "dhw_max/min_C": (body[d + 19], body[d + 20]),
        "dhw_tank_actual_C": body[d + 21],
        "error_code": body[d + 22],
    }
    if len(body) > d + 23:
        b = body[d + 23]
        out["tbh_control"] = bool(b & 0x80)
        out["sys_energy_ana_en"] = bool(b & 0x20)
        out["hmi_energy_ana_set_en"] = bool(b & 0x40)
    return out


def decode_energy(body: bytearray) -> dict[str, Any]:
    d = 1
    if len(body) < d + 14:
        return {"error": f"body too short for energy layout ({len(body)} bytes)"}
    s = body[d]
    return {
        "status_heating": bool(s & 0x01),
        "status_cool": bool(s & 0x02),
        "status_dhw": bool(s & 0x04),
        "status_tbh": bool(s & 0x08),
        "status_ibh": bool(s & 0x10),
        "total_energy_consumption": _u32(body, d + 1),
        "total_produced_energy": _u32(body, d + 5),
        "outdoor_temp_C": _s8(body[d + 9]),
        "zone1_temp_set": body[d + 10],
        "zone2_temp_set": body[d + 11],
        "t5s": body[d + 12],
        "tas": body[d + 13],
    }


def decode_silence(body: bytearray) -> dict[str, Any]:
    d = 1
    if len(body) < d + 1:
        return {"error": "empty"}
    b = body[d]
    return {
        "silent_on": bool(b & 0x01),
        "timer1_on": bool(b & 0x02),
        "timer2_on": bool(b & 0x04),
        "super_silent_level": bool(b & 0x08),
        "raw_tail": body[d + 1:].hex(" "),
    }


def decode_eco(body: bytearray) -> dict[str, Any]:
    d = 1
    if len(body) < d + 1:
        return {"error": "empty"}
    return {
        "eco_on": bool(body[d] & 0x01),
        "eco_timer_on": bool(body[d] & 0x02),
        "raw_tail": body[d + 1:].hex(" "),
    }


def decode_disinfect(body: bytearray) -> dict[str, Any]:
    d = 1
    if len(body) < d + 4:
        return {"error": f"body too short ({len(body)} bytes)"}
    return {
        "disinfect_on": bool(body[d] & 0x01),
        "disinfect_running": bool(body[d] & 0x02),
        "weekday": body[d + 1],
        "start": f"{body[d + 2]:02d}:{body[d + 3]:02d}",
    }


def decode_unit_para(body: bytearray) -> dict[str, Any]:
    d = 1
    if len(body) < d + 64:
        return {"error": f"body too short for unit_para layout ({len(body)} bytes)"}
    out: dict[str, Any] = {
        "comp_freq_Hz": body[d],
        "unit_mode_run": body[d + 1],
        "fan_speed_rpm": body[d + 2] * 10,
        "capacity_need": body[d + 5],
        "T3_coil_C": _s8(body[d + 6]),
        "T4_outdoor_C": _s8(body[d + 7]),
        "Tp_discharge_C": body[d + 8],
        "Tw_in_C": _s8(body[d + 9]),
        "Tw_out_C": _s8(body[d + 10]),
        "Tsolar_C": _s8(body[d + 11]),
        "odu_voltage_V": body[d + 17] * 256 + body[d + 18],
        "exv": body[d + 19] * 256 + body[d + 20],
        "T1_C": _s8(body[d + 33]),
        "Tw2_C": _s8(body[d + 34]),
        "T2_C": _s8(body[d + 35]),
        "T2B_C": _s8(body[d + 36]),
        "T5_tank_C": _s8(body[d + 37]),
        "Ta_room_C": _s8(body[d + 38]),
        "pressure_high": body[d + 42] * 256 + body[d + 43],
        "pressure_low": body[d + 44] * 256 + body[d + 45],
        "Th_suction_C": _s8(body[d + 46]),
        "dc_current": body[d + 49],
        "Tf_module_C": _s8(body[d + 51]),
        "water_flow": body[d + 54] * 256 + body[d + 55],
        "water_pressure": body[d + 61] * 256 + body[d + 62],
    }
    if len(body) > d + 85:
        out.update({
            "total_electricity": _u32(body, d + 66),
            "total_thermal": _u32(body, d + 70),
            "heat_elec_total_consum": _u32(body, d + 74),
            "heat_elec_total_capacity": _u32(body, d + 78),
            "instant_power": (body[d + 82] << 8) | body[d + 83],
            "instant_renew_power": (body[d + 84] << 8) | body[d + 85],
        })
    return out


DECODERS = {
    0x01: decode_basic,
    0x04: decode_energy,
    0x05: decode_silence,
    0x07: decode_eco,
    0x09: decode_disinfect,
    0x10: decode_unit_para,
}


def describe_response(response_hex: str) -> dict[str, Any]:
    """Parse a cloud response hex into header info + decoded body.

    The 0x10 unit serial is masked first: reporters paste this output.
    """
    try:
        original = parse_hex_response(response_hex)
        raw = parse_hex_response(redact_frame_hex_for_log(response_hex))
    except ValueError as err:
        return {"parse_error": str(err)}
    info = split_frame(raw)
    if not info.get("valid"):
        return {"parse_error": "not an AA frame", "len": len(raw)}
    # The mask does not recalculate the checksum: check the received frame.
    info["checksum_ok"] = split_frame(original)["checksum_ok"]
    body: bytearray = info["body"]
    body_type = body[0] if body else None
    result: dict[str, Any] = {
        "message_type": f"0x{info['message_type']:02x}",
        "protocol_version": info["protocol_version"],
        "checksum_ok": info["checksum_ok"],
        "body_type": f"0x{body_type:02x}" if body_type is not None else None,
        "body_len": len(body),
        "body_hex": body.hex(" "),
    }
    decoder = DECODERS.get(body_type) if body_type is not None else None
    if decoder:
        result["decoded"] = decoder(body)
    return result


# ---------------------------------------------------------------------------
# Credentials / session
# ---------------------------------------------------------------------------

ENV_ACCOUNT = "ILET_EMAIL"
ENV_PASSWORD = "ILET_PASSWORD"
ENV_REGION = "ILET_REGION"


def load_env() -> tuple[str, str, str]:
    """Read the three documented keys from ``.env``; nothing else is used."""
    env_path = ROOT / ".env"
    if not env_path.exists():
        sys.exit("Missing .env in the repository root.")
    wanted = {ENV_ACCOUNT, ENV_PASSWORD, ENV_REGION}
    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if key in wanted:
            values[key] = value.strip().strip('"').strip("'")
    missing = sorted(k for k in (ENV_ACCOUNT, ENV_PASSWORD, ENV_REGION) if not values.get(k))
    if missing:
        sys.exit(
            f".env is missing {', '.join(missing)} "
            f"(expected {ENV_ACCOUNT}, {ENV_PASSWORD}, {ENV_REGION}=eu|us). "
            "Values are never printed."
        )
    region = values[ENV_REGION].lower()
    if region not in REGION_URLS:
        sys.exit(f"Unknown {ENV_REGION} {region!r}; use one of {sorted(REGION_URLS)}.")
    return values[ENV_ACCOUNT], values[ENV_PASSWORD], region


def connect() -> tuple[ILetComfortClient, str, dict[str, Any]]:
    account, password, region = load_env()
    client = ILetComfortClient(api_base=REGION_URLS[region])
    client.login(account, password)
    appliances = client.list_appliances()
    print(f"Logged in (region={region}); {len(appliances)} appliance(s):")
    chosen: dict[str, Any] | None = None
    for app in appliances:
        print(
            f"  type={app.get('applianceType')} sn8={app.get('sn8')} "
            f"online={app.get('onlineStatus')} "
            f"code={mask_identifier(str(app.get('applianceCode', '')))}"
        )
        if chosen is None and app.get("sn8") == TARGET_SN8:
            chosen = app
    if chosen is None:
        sys.exit(f"No appliance with sn8 {TARGET_SN8} on this account.")
    return client, str(chosen["applianceCode"]), chosen


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

def record(label: str, body_type: int | None, command: str, response: str | None,
           error: str | None, *, query_page: int | None = None,
           outcome: str | None = None, masked_bytes: int | None = None) -> None:
    """Append one request/response pair to the capture file.

    A C3 subtype query gives ``query_body_type``. A page query gives
    ``query_page``, ``outcome`` and ``masked_bytes`` instead. The keys of the
    C3 subtype records do not change.
    """
    CAPTURE_FILE.parent.mkdir(exist_ok=True)
    entry: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "label": label,
        "sn8": TARGET_SN8,
    }
    if body_type is not None:
        entry["query_body_type"] = f"0x{body_type:02x}"
    if query_page is not None:
        entry["query_page"] = f"0x{query_page:04x}"
        entry["outcome"] = outcome
        entry["masked_bytes"] = masked_bytes
    entry.update({"command": command, "response": response, "error": error})
    with CAPTURE_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def run_query(client: ILetComfortClient, code: str, body_type: int,
              label: str) -> None:
    name = PROBE_BODY_TYPES.get(body_type, "?")
    command = build_c3_query(body_type)
    print(f"\n=== query 0x{body_type:02x} ({name}) -> {command}")
    try:
        try:
            response = client.send_hex_command(code, command)
        except AuthError:
            # Another login (HA, phone app) evicted our session; re-auth once.
            print("  session evicted (14005/12001) - logging in again")
            account, password, _region = load_env()
            client.login(account, password)
            response = client.send_hex_command(code, command)
    except (ApiError, AuthError) as err:
        print(f"  REJECTED: {err}")
        record(label, body_type, command, None, str(err))
        return
    # A 0x10 reply holds the unit serial: never print or store it.
    response = redact_frame_hex_for_log(response)
    record(label, body_type, command, response, None)
    print(f"  raw: {response}")
    print(json.dumps(describe_response(response), indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Page queries (KJRH-120L2 dialect, #272), tried on 171H120F for #129
# ---------------------------------------------------------------------------

DEFAULT_PAGES: tuple[int, ...] = (0x2010, 0x2F10, 0x2F12, 0x2F17)

OUTCOME_REPLY = "reply"  # a real reply for the queried page
OUTCOME_ECHO = "echo"  # the cloud answered, but not with this page
OUTCOME_REJECTED = "rejected"  # the cloud refused the query (ApiError, e.g. 1214)
OUTCOME_AUTH = "auth"  # the session failed after one new login: NOT "unsupported"
# A network failure: the cloud gave no answer. This tells nothing about page
# support, so it has its own name and the run continues.
OUTCOME_TRANSPORT = "transport"

# Minimum length of a printable-ASCII run that the mask removes.
# - A unit serial is ASCII: the ATW 0x10 reply holds a 32-character serial,
#   which contains the 8-character sn8. Any page can hold one too, and the
#   reporter attaches this output to a PUBLIC issue.
# - 6 is less than 8, so an sn8 is masked also when a non-printable byte
#   replaces one or two of its characters at the start or the end.
# - Real numeric data seldom makes a run of 6: the captured KJRH-120L2 pages
#   0x2010, 0x2F10 and 0x2F12 (#272) and the ATW 0x10 data bytes 0..95 have
#   no printable run of 3 or more. For random bytes, the chance of a run of 6
#   at a given position is about (95/256)**6, that is 0.3 %.
# The script prints the number of masked bytes, and a decoded field that the
# mask touched shows "masked", so a masked data value is never silent.
MASK_MIN_RUN = 6
_PRINTABLE_FIRST = 0x20
_PRINTABLE_LAST = 0x7E
_CODE_RE = re.compile(r"code=([^,\s]+)")


def mask_ascii_runs(body: bytes | bytearray, min_run: int = MASK_MIN_RUN) -> bytes:
    """Set to 0x00 each run of ``min_run`` or more printable ASCII bytes.

    The length does not change, so the byte offsets stay the same.
    """
    out = bytearray(body)
    start = 0
    for index in range(len(out) + 1):
        if index < len(out) and _PRINTABLE_FIRST <= out[index] <= _PRINTABLE_LAST:
            continue
        if index - start >= min_run:
            out[start:index] = bytes(index - start)
        start = index + 1
    return bytes(out)


def _masked_count(original: bytes, masked: bytes) -> int:
    """Count the bytes that the mask changed (every masked byte was non-zero)."""
    return sum(1 for old, new in zip(original, masked, strict=True) if old != new)


def decode_page_candidate(page: int, original: bytes, masked: bytes) -> dict[str, Any]:
    """Decode a page reply with the KJRH-120L2 offsets (best effort).

    The values come from the masked body. A field that the mask touched shows
    ``"masked"``, because a value made from zeros would be false.
    """
    def pick(value: Any, index: int, size: int) -> Any:
        if original[index:index + size] != masked[index:index + size]:
            return "masked"
        return value

    if page == 0x2F10:
        sensors = decode_kjrh120l2_sensors(masked)
        comp = apply_kjrh120l2_telemetry(ITSStatus(), sensors).comp_frq
        flow = sensors.water_flow
        return {
            "compressor_Hz [10]": pick(comp, 10, 1),
            "T3_C [13]": pick(sensors.t3_temp, 13, 2),
            "T4_outdoor_C [15]": pick(sensors.t4_temp, 15, 2),
            "water_inlet_C [19]": pick(sensors.twin_temp, 19, 2),
            "water_outlet_C [21]": pick(sensors.twout_temp, 21, 2),
            "odu_voltage_V [25]": pick(sensors.odu_voltage, 25, 2),
            "water_flow_m3h [52]": pick(None if flow is None else flow / 100, 52, 2),
        }
    if page == 0x2F12:
        status = decode_kjrh120l2_status(b"", masked)
        return {
            "thermal_produced_kWh [25..28] (floored)": pick(
                status.total_thermal_kwh, 25, 4
            ),
            "electric_consumed_kWh [37..40]": pick(status.total_kwh, 37, 4),
        }
    if page == 0x2010:
        from custom_components.iletcomfort.protocols.kjrh120l2 import kjrh120l2_status

        decoded = decode_kjrh120l2_status(masked, None)
        if decoded.dialect_status is None:
            return {}
        fields = kjrh120l2_status(decoded)
        return {
            "zone1_power [10]": pick(fields.zone1_power, 10, 1),
            "run_mode [13] (1 auto, 2 cool, 3 heat)": pick(fields.run_mode, 13, 1),
            "zone1_target_C [14..15]": pick(fields.zone1_target, 14, 2),
        }
    return {}


def mask_page_response(response: str) -> tuple[bytes, bytes, str] | None:
    """Parse and mask a page response.

    Return ``(original_body, masked_body, masked_frame_hex)``, or ``None``
    when the response is not a C3 frame (then it is never shown: it can hold
    anything). The frame keeps the checksum of the received frame, so the
    checksum can be stale after the mask.
    """
    try:
        raw = parse_hex_response(response)
        _body_type, body = extract_c3_body(raw)
    except ValueError:
        return None
    original = bytes(body)
    masked = mask_ascii_runs(original)
    frame = bytes(raw[:10]) + masked + bytes(raw[-1:])
    return original, masked, ",".join(f"{b:02x}" for b in frame)


def send_page_query(client: ILetComfortClient, code: str,
                    command: str) -> tuple[str, str | None, str | None]:
    """Send one page query. Return ``(outcome, response, error_text)``.

    On ``AuthError`` the script logs in again one time. An error during that
    login, or a second ``AuthError``, gives ``auth``, never "unsupported".
    Only an ``ApiError`` of the query gives ``rejected``. The query goes
    through ``query_hex_command``, which sends it again one time after a stale
    keep-alive connection (#306). The ``ApiError`` text of
    ``send_hex_command`` holds only the cloud code and message, never
    a reply body.
    """
    try:
        try:
            return OUTCOME_REPLY, client.query_hex_command(code, command), None
        except AuthError:
            print("  session evicted (14005/12001) - logging in again")
            try:
                account, password, _region = load_env()
                client.login(account, password)
            except OSError as err:
                # A network error during the login says nothing about the account.
                return OUTCOME_TRANSPORT, None, f"re-login: {type(err).__name__}"
            except (Exception, SystemExit) as err:  # any other re-login failure is auth
                return OUTCOME_AUTH, None, f"re-login failed: {type(err).__name__}"
            return OUTCOME_REPLY, client.query_hex_command(code, command), None
    except AuthError as err:
        return OUTCOME_AUTH, None, str(err)
    except ApiError as err:
        return OUTCOME_REJECTED, None, str(err)
    except OSError as err:
        # requests.RequestException is an OSError (IOError).
        return OUTCOME_TRANSPORT, None, type(err).__name__


def run_page_query(client: ILetComfortClient, code: str, page: int,
                   label: str) -> dict[str, Any]:
    """Query one page, print the masked result and record it.

    Return a summary row. A failure on one page never stops the run.
    """
    command = build_kjrh120l2_page_query(page)
    print(f"\n=== page 0x{page:04x} -> {command}")
    outcome, response, error = send_page_query(client, code, command)
    row: dict[str, Any] = {"page": page, "outcome": outcome, "detail": error or "",
                           "masked_bytes": 0}
    if outcome != OUTCOME_REPLY:
        if outcome == OUTCOME_REJECTED and error:
            match = _CODE_RE.search(error)
            if match:
                row["detail"] = f"code={match.group(1)}"
        print(f"  {outcome.upper()}: {error}")
        record(label, None, command, None, error, query_page=page, outcome=outcome,
               masked_bytes=0)
        return row

    # The cloud can send "data": null with code 0: that is not a frame either.
    masked_reply = mask_page_response(response) if isinstance(response, str) else None
    if masked_reply is None:
        row.update(outcome=OUTCOME_ECHO, detail="not a C3 frame")
        size = len(response) if isinstance(response, str) else 0
        print(f"  ECHO: the answer is not a C3 frame ({size} characters, not shown)")
        record(label, None, command, None, "not a C3 frame", query_page=page,
               outcome=OUTCOME_ECHO, masked_bytes=0)
        return row

    original, masked, masked_hex = masked_reply
    masked_bytes = _masked_count(original, masked)
    # Match on the received body: the mask can set printable page bytes to zero.
    outcome = OUTCOME_REPLY if kjrh120l2_page_matches(original, page) else OUTCOME_ECHO
    row.update(
        outcome=outcome,
        masked_bytes=masked_bytes,
        detail=f"{len(masked)} body bytes, starts {masked[:3].hex(',') or 'empty'}",
    )
    print(f"  {outcome.upper()}: {row['detail']}")
    print(f"  masked ASCII bytes: {masked_bytes} "
          f"(runs of {MASK_MIN_RUN} or more set to 00)")
    print(f"  raw (masked; checksum of the received frame): {masked_hex}")
    record(label, None, command, masked_hex, None, query_page=page, outcome=outcome,
           masked_bytes=masked_bytes)
    if outcome == OUTCOME_REPLY:
        decoded = decode_page_candidate(page, original, masked)
        if decoded:
            print("  KJRH-120L2 candidate offsets, NOT validated on 171H120F:")
            print(json.dumps(decoded, indent=2, ensure_ascii=False))
    return row


def print_page_summary(rows: list[dict[str, Any]]) -> None:
    """Print one line for each page."""
    print("\n=== summary")
    for row in rows:
        print(f"  0x{row['page']:04x}  {row['outcome']:<9}  "
              f"masked={row['masked_bytes']:<4}  {row['detail']}")


def parse_pages(text: str) -> list[int]:
    """Parse a comma-separated list of hex page numbers, e.g. ``2010,2f10``."""
    pages: list[int] = []
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            page = int(item, 16)
        except ValueError as err:
            raise argparse.ArgumentTypeError(f"page {item!r} is not hex") from err
        if not 0 <= page <= 0xFFFF:
            raise argparse.ArgumentTypeError(f"page {item!r} is not a u16")
        pages.append(page)
    if not pages:
        raise argparse.ArgumentTypeError("no page given")
    return pages


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_status = sub.add_parser("status", help="query 0x01 and decode")
    p_status.add_argument("--label", default="")
    p_probe = sub.add_parser("probe", help="query every known body type")
    p_probe.add_argument("--label", default="")
    p_probe.add_argument(
        "--types", default=",".join(f"{t:02x}" for t in PROBE_BODY_TYPES),
        help="comma-separated hex body types (default: all known)",
    )
    p_pages = sub.add_parser(
        "pages", help="send KJRH-120L2 page queries (read-only, message type 0x03)"
    )
    p_pages.add_argument("--label", default="")
    p_pages.add_argument(
        "--pages", type=parse_pages,
        default=list(DEFAULT_PAGES),
        help="comma-separated hex pages (default: 2010,2f10,2f12,2f17)",
    )
    p_decode = sub.add_parser("decode", help="decode a hex frame offline")
    p_decode.add_argument("hex")
    args = parser.parse_args()

    if args.cmd == "decode":
        print(json.dumps(describe_response(args.hex), indent=2, ensure_ascii=False))
        return

    client, code, _meta = connect()
    if args.cmd == "status":
        run_query(client, code, 0x01, args.label)
    elif args.cmd == "pages":
        rows = [run_page_query(client, code, page, args.label) for page in args.pages]
        print_page_summary(rows)
    else:
        for t in (int(x, 16) for x in args.types.split(",")):
            run_query(client, code, t, args.label)
    print(f"\nSaved to {CAPTURE_FILE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

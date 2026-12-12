"""Tests for the MQTT real-time push transport (issue #55)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from custom_components.iletcomfort.api import AppCert, ITSStatus
from custom_components.iletcomfort.mqtt import (
    ILetComfortPushClient,
    certificate_expiry,
    decode_push_payload,
    push_topics,
)
from custom_components.iletcomfort.protocols import HeatPumpState, flatten_status
from custom_components.iletcomfort.protocols.atw import atw_c3_basic, atw_features
from tests.push_helpers import push_energy, push_status
from tests.snapshot_helpers import make_state

# A real C3 subtype-0x01 status push captured on hardware (issue #55). The
# device publishes on us/midea/dev/<code>; the payload wraps the C3 frame hex
# in a `commandHex` field.
LIVE_C3_COMMAND_HEX = (
    "aa3dc300000000000004010104556e3255370f23372528c00000002332553700233700"
    "550000000000000000000001e005be05be0000000001c400000142"
)


def _push_payload(command_hex: str = LIVE_C3_COMMAND_HEX, code: str = "APPL1") -> str:
    return json.dumps({
        "messageType": "status",
        "data": {
            "applianceCode": code,
            "commandHex": command_hex,
            "msgType": "64",
            "msgVersion": "v1",
            "timeStamp": "1788900837716",
        },
    })


# --- topic construction ------------------------------------------------------

def test_push_topics_scoped_to_own_code_only():
    """Never a wildcard across appliances -- the broker has no tenant ACL."""
    topics = push_topics("us", "APPL1")

    assert "us/midea/dev/APPL1" in topics
    for t in topics:
        assert "APPL1" in t
        assert not t.endswith("/#/#")
        assert "+" not in t


def test_push_topics_respects_region():
    assert all(t.startswith("eu/") for t in push_topics("eu", "APPL1"))


# --- payload decode ----------------------------------------------------------

def test_decode_push_payload_returns_status_from_command_hex():
    status = decode_push_payload(_push_payload())

    assert isinstance(status, ITSStatus)
    # The captured frame is mode 4 (Water Pump), set_temperature 50.
    assert status.mode == 4
    assert status.set_temperature == 50


def test_decode_push_payload_ignores_non_status_messages():
    control = json.dumps({"messageType": "control", "data": {"foo": "bar"}})

    assert decode_push_payload(control) is None


def test_decode_push_payload_tolerates_missing_command_hex():
    assert decode_push_payload(json.dumps({"messageType": "status", "data": {}})) is None


def test_decode_push_payload_tolerates_garbage():
    assert decode_push_payload("not json") is None
    assert decode_push_payload(json.dumps({"data": {"commandHex": "zzzz"}})) is None


# --- lifecycle with an injected paho client ----------------------------------


def test_certificate_expiry_reads_x509_not_after():
    """The rotation deadline comes from the issued certificate itself."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC).replace(microsecond=0)
    expected = now + timedelta(days=30)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(expected)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()

    assert certificate_expiry(pem) == expected

def _cert() -> AppCert:
    return AppCert(
        private_key="-----BEGIN RSA PRIVATE KEY-----\nk\n-----END RSA PRIVATE KEY-----",
        certificate_pem="-----BEGIN CERTIFICATE-----\nc\n-----END CERTIFICATE-----",
        endpoint="broker.invalid",
        port=8883,
    )


@pytest.fixture
def fake_paho(monkeypatch):
    """Replace paho's Client with a fake that records calls and drives callbacks."""
    created = {}

    class FakeClient:
        def __init__(self, *a, **k):
            self.subscriptions = []
            self.tls_args = None
            self.connected = False
            self.loop_started = False
            self.on_connect = self.on_subscribe = None
            self.on_disconnect = self.on_message = None
            created["client"] = self

        def tls_set_context(self, context):
            self.tls_args = context

        def tls_set(self, **kw):
            self.tls_args = kw

        def connect_async(self, host, port, keepalive):
            self.host, self.port, self.keepalive = host, port, keepalive

        def connect(self, host, port, keepalive):
            self.host, self.port, self.keepalive = host, port, keepalive

        def loop_start(self):
            self.loop_started = True

        def loop_stop(self):
            self.loop_started = False

        def subscribe(self, topic, qos=0):
            self.subscriptions.append(topic)
            return (0, len(self.subscriptions))

        def disconnect(self):
            self.connected = False

        # helpers for the test to simulate broker events
        def fire_connect(self, rc=0):
            self.connected = rc == 0
            self.on_connect(self, None, {}, rc)

        def fire_subscribe(self, mid, granted_qos):
            if self.on_subscribe is not None:
                self.on_subscribe(self, None, mid, granted_qos)

        def fire_message(self, topic, payload):
            msg = MagicMock()
            msg.topic = topic
            msg.payload = payload.encode()
            self.on_message(self, None, msg)

        def fire_disconnect(self, rc=1):
            self.connected = False
            self.on_disconnect(self, None, rc)

    import custom_components.iletcomfort.mqtt as mod
    monkeypatch.setattr(mod.mqtt, "Client", FakeClient)

    # The fake credentials are not real PEM, so the context builder is
    # replaced; test_build_tls_context_* covers the real builder.
    def fake_build_tls_context(cert_path, key_path):
        created["tls_paths"] = (cert_path, key_path)
        return created.setdefault("tls_context", object())

    monkeypatch.setattr(mod, "build_tls_context", fake_build_tls_context)
    return created


def _write_self_signed_credentials(tmp_path) -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "client.crt"
    key_path = tmp_path / "client.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return str(cert_path), str(key_path)


def test_build_tls_context_verifies_server_and_requires_tls12(tmp_path):
    """The broker context works without ssl.PROTOCOL_TLSv1_2 (Python 3.14).

    It must keep server verification, the hostname check and TLS 1.2 only.
    TLS 1.3 would report a rejected client certificate after connect()
    returns, which breaks the certificate rotation rollback.
    """
    import ssl

    from custom_components.iletcomfort.mqtt import build_tls_context

    cert_path, key_path = _write_self_signed_credentials(tmp_path)

    context = build_tls_context(cert_path, key_path)

    assert context.protocol == ssl.PROTOCOL_TLS_CLIENT
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.maximum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    # The system CA store is loaded (the broker certificate must verify).
    assert context.cert_store_stats()["x509_ca"] > 0


def test_real_paho_client_keeps_the_hostname_check(tmp_path):
    """paho must not turn the hostname check off after tls_set_context."""
    import paho.mqtt.client as paho_client

    from custom_components.iletcomfort.mqtt import build_tls_context

    cert_path, key_path = _write_self_signed_credentials(tmp_path)
    context = build_tls_context(cert_path, key_path)
    api_version = getattr(paho_client, "CallbackAPIVersion", None)
    client = (
        paho_client.Client(api_version.VERSION2)
        if api_version is not None
        else paho_client.Client()  # paho 1.6
    )

    client.tls_set_context(context)

    assert context.check_hostname is True


def test_build_tls_context_does_not_use_removed_tls12_constant(
    tmp_path, monkeypatch
):
    """Regression: no dependency on the deprecated per-version constant."""
    import ssl

    from custom_components.iletcomfort.mqtt import build_tls_context

    monkeypatch.delattr(ssl, "PROTOCOL_TLSv1_2", raising=False)
    cert_path, key_path = _write_self_signed_credentials(tmp_path)

    assert build_tls_context(cert_path, key_path).check_hostname is True


def test_build_tls_context_loads_the_client_certificate(tmp_path):
    """An invalid client certificate is an error, not ignored."""
    import ssl

    from custom_components.iletcomfort.mqtt import build_tls_context

    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate", encoding="utf-8")

    with pytest.raises(ssl.SSLError):
        build_tls_context(str(bad), str(bad))


async def test_push_client_connects_with_the_built_tls_context(hass, fake_paho):
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda status: None, on_connected_change=lambda up: None,
    )

    await client.async_start()

    fake = fake_paho["client"]
    assert fake.tls_args is fake_paho["tls_context"]
    cert_path, key_path = fake_paho["tls_paths"]
    assert cert_path.endswith("client.crt")
    assert key_path.endswith("client.key")
    await client.async_stop()


async def test_push_client_subscribes_to_own_topics_on_connect(hass, fake_paho):
    statuses, conn = [], []
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())

    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=statuses.append, on_connected_change=conn.append,
    )
    await client.async_start()
    fake = fake_paho["client"]
    assert fake.loop_started

    fake.fire_connect(rc=0)
    assert "us/midea/dev/APPL1" in fake.subscriptions
    assert conn == [True]


async def test_push_client_logs_subscribe_acknowledgement_and_rejection(
    hass, fake_paho, caplog
):
    """Broker SUBACK codes are logged (DEBUG on grant, WARNING on rejection) without raw IDs."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    code = "153931629840310"

    client = ILetComfortPushClient(
        hass, api, region="eu", appliance_code=code,
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    fake = fake_paho["client"]

    with caplog.at_level(logging.DEBUG, logger="custom_components.iletcomfort.mqtt"):
        fake.fire_connect(rc=0)
        fake.fire_subscribe(1, [0])

    assert any(
        r.levelno == logging.DEBUG and "subscription acknowledged" in r.message and "[0]" in r.message
        for r in caplog.records
    )
    assert all(code not in r.message for r in caplog.records)

    # Rejection (QoS 128 or paho 2.x ReasonCode with .value == 128) logs WARNING.
    caplog.clear()

    class _ReasonCode:
        def __init__(self, value: int) -> None:
            self.value = value

    with caplog.at_level(logging.DEBUG, logger="custom_components.iletcomfort.mqtt"):
        fake.fire_connect(rc=0)
        fake.fire_subscribe(2, [_ReasonCode(128)])
        # Unknown message ID is ignored silently.
        fake.fire_subscribe(999, [128])

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "subscription rejected" in warnings[0].message
    assert "[128]" in warnings[0].message
    assert code not in warnings[0].message
    await client.async_stop()


async def test_push_client_logs_warning_when_subscribe_call_fails(
    hass, fake_paho, caplog
):
    """A non-zero return code from paho subscribe() logs a redacted WARNING."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    code = "153931629840310"

    client = ILetComfortPushClient(
        hass, api, region="eu", appliance_code=code,
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    fake = fake_paho["client"]
    fake.subscribe = lambda topic, qos=0: (4, None)  # MQTT_ERR_NO_CONN

    with caplog.at_level(logging.WARNING, logger="custom_components.iletcomfort.mqtt"):
        fake.fire_connect(rc=0)

    assert any(
        "subscribe request failed" in r.message and code not in r.message
        for r in caplog.records
    )
    await client.async_stop()


async def test_push_client_subscribe_ack_handles_reconnect_v5_and_malformed_codes(
    hass, fake_paho, caplog
):
    """Reconnect clears stale mids; 5-arg MQTTv5 and malformed codes are handled safely."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    code = "153931629840310"

    client = ILetComfortPushClient(
        hass, api, region="eu", appliance_code=code,
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    fake = fake_paho["client"]

    # First connect registers mid=1 without ack; second connect clears it and registers mid=2.
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.iletcomfort.mqtt"):
        fake.fire_connect(rc=0)
        fake.fire_connect(rc=0)
        fake.fire_subscribe(1, [128])  # stale mid from previous session — ignored
        # 5-arg MQTTv5 / paho 2.x callback with extra properties arg.
        fake.on_subscribe(fake, None, 2, [0], {"properties": None})

    assert not any(r.levelno == logging.WARNING for r in caplog.records)
    assert any(
        r.levelno == logging.DEBUG and "subscription acknowledged" in r.message
        for r in caplog.records
    )

    # Empty, None, bool, and non-numeric codes all log WARNING.
    for mid_idx, bad_codes in enumerate(([], None, [True], ["bad"]), start=3):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="custom_components.iletcomfort.mqtt"):
            fake.fire_connect(rc=0)
            fake.fire_subscribe(mid_idx, bad_codes)
        assert any(
            "subscription rejected" in r.message and code not in r.message
            for r in caplog.records
        )

    await client.async_stop()


async def test_push_client_delivers_decoded_status(hass, fake_paho):
    statuses = []
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())

    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=statuses.append, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    fake = fake_paho["client"]
    fake.fire_connect()
    fake.fire_message("us/midea/dev/APPL1", _push_payload())

    assert len(statuses) == 1
    assert statuses[0].mode == 4


async def test_push_client_debug_logs_unhandled_scoped_command_frame(
    hass, fake_paho, caplog
):
    """Keep an evidence trail for phone-app commands on the appliance topic."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="us",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_connected_change=lambda *_: None,
    )
    payload = json.dumps(
        {
            "messageType": "control",
            "data": {
                "applianceCode": "APPL1",
                "commandHex": "aa0bc3000000000000020101",
            },
        }
    )

    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        fake_paho["client"].fire_connect()
        fake_paho["client"].fire_message("us/midea/dev/APPL1", payload)

    assert "message_type='control'" in caplog.text
    assert "command_hex=aa0bc3000000000000020101" in caplog.text
    assert "APPL1" not in caplog.text


async def test_push_client_masks_the_atw_0x10_serial_in_debug_log(
    hass, fake_paho, caplog
):
    """An ATW 0x10 reply on the push topic must not log the unit serial."""
    import logging

    from tests.test_atw_unit_params import (
        FAKE_ATW_SERIAL,
        NORDIS_UNIT_PARAMS_0X10_FULL,
    )

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="eu",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_connected_change=lambda *_: None,
    )
    body = NORDIS_UNIT_PARAMS_0X10_FULL
    frame = bytes([0xAA, len(body) + 10, 0xC3, 0, 0, 0, 0, 0, 0, 0x03]) + body
    frame += bytes([(~sum(frame[1:]) + 1) & 0xFF])
    payload = json.dumps(
        {"messageType": "status", "data": {"commandHex": frame.hex()}}
    )

    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        fake_paho["client"].fire_connect()
        fake_paho["client"].fire_message("eu/midea/dev/APPL1", payload)

    assert "unhandled scoped frame" in caplog.text
    assert FAKE_ATW_SERIAL.hex() not in caplog.text
    assert body[:96].hex() in caplog.text
    await client.async_stop()


async def test_push_client_masks_the_kjr86t3_serial_in_debug_log(
    hass, fake_paho, caplog
):
    """#130: a table 1000 reply on the push topic must not log the unit serial."""
    import logging

    from tests.test_kjr86t3 import FAKE_SERIAL, ISSUE130_TABLE_1000

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="eu",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_connected_change=lambda *_: None,
    )
    frame = bytes([0xAA, 0xEB, 0xC3, 0, 0, 0, 0, 0, 0, 0x03]) + ISSUE130_TABLE_1000
    frame += bytes([(~sum(frame[1:]) + 1) & 0xFF])
    payload = json.dumps(
        {"messageType": "status", "data": {"commandHex": frame.hex()}}
    )

    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        fake_paho["client"].fire_connect()
        fake_paho["client"].fire_message("eu/midea/dev/APPL1", payload)

    assert "unhandled scoped frame" in caplog.text
    assert FAKE_SERIAL.hex() not in caplog.text
    assert b"V10".hex() in caplog.text
    await client.async_stop()


def _issue129_real_energy_frame_hex() -> str:
    """Real 0x04 push body from the #129 diagnostics (v0.33.3), as a full frame.

    The body is 175 bytes, so the frame is 186 bytes and the length byte 0xb9
    is correct. (``HYUNDAI_MQTT_0X04_HEX`` was copied from an issue comment
    and has a longer zero run, so it is not byte-exact.)
    """
    body = bytes.fromhex(
        "04000000374a00007e0b012f1e3230ffff01"
        + "00" * 138
        + "ed" + "00" * 15 + "1e0000"
    )
    assert len(body) == 175
    frame = bytes([0xAA, 0xB9, 0xC3, 0, 0, 0, 0, 0, 0, 0x04]) + body
    return (frame + bytes([(~sum(frame[1:]) + 1) & 0xFF])).hex()


async def test_push_client_debug_logs_handled_frames_with_retain_flag(
    hass, fake_paho, caplog
):
    """Each applied push frame is logged with the MQTT retain flag (#129)."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="eu",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_energy=lambda *_: None,
        on_connected_change=lambda *_: None,
    )
    energy_hex = _issue129_real_energy_frame_hex()

    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        transport = fake_paho["client"]
        transport.fire_connect()
        retained = MagicMock()
        retained.payload = json.dumps(
            {"messageType": "status", "data": {"commandHex": energy_hex}}
        ).encode()
        retained.retain = True
        transport.on_message(transport, None, retained)
        live = MagicMock()
        live.payload = _push_payload().encode()
        live.retain = False
        transport.on_message(transport, None, live)

    assert f"kind=energy retain=True command_hex={energy_hex}" in caplog.text
    assert (
        f"kind=status retain=False command_hex={LIVE_C3_COMMAND_HEX.lower()}"
        in caplog.text
    )
    assert "unhandled scoped frame" not in caplog.text
    assert "APPL1" not in caplog.text
    await client.async_stop()


async def test_push_frame_log_normalises_paho16_int_retain_and_comma_hex(
    hass, fake_paho, caplog
):
    """paho 1.6 gives retain as an int; a comma-separated frame is still logged."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="eu",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_connected_change=lambda *_: None,
    )
    comma_hex = ",".join(
        LIVE_C3_COMMAND_HEX[i : i + 2] for i in range(0, len(LIVE_C3_COMMAND_HEX), 2)
    )
    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        transport = fake_paho["client"]
        transport.fire_connect()
        msg = MagicMock()
        msg.payload = _push_payload(comma_hex).encode()
        msg.retain = 1
        transport.on_message(transport, None, msg)

    assert (
        f"kind=status retain=True command_hex={LIVE_C3_COMMAND_HEX.lower()}"
        in caplog.text
    )
    await client.async_stop()


async def test_push_frame_log_does_not_invent_a_retain_flag(hass, fake_paho, caplog):
    """A message object without a real retain flag logs retain=None."""
    import logging

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="eu",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_connected_change=lambda *_: None,
    )
    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        fake_paho["client"].fire_connect()
        fake_paho["client"].fire_message("eu/midea/dev/APPL1", _push_payload())

    assert "kind=status retain=None command_hex=aa" in caplog.text
    await client.async_stop()


async def test_push_client_reports_disconnect(hass, fake_paho):
    conn = []
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())

    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=conn.append,
    )
    await client.async_start()
    fake = fake_paho["client"]
    fake.fire_connect()
    fake.fire_disconnect(rc=1)

    assert conn == [True, False]
    assert client.connected is False


async def test_push_client_stop_is_clean(hass, fake_paho):
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    fake = fake_paho["client"]
    await client.async_stop()
    assert fake.loop_started is False


async def test_push_client_removes_cert_files_on_stop(hass, fake_paho):
    """The private key/cert must not outlive the connection (AC: no keys kept)."""
    import os

    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    tmpdir = client._tmpdir.name
    assert os.path.isdir(tmpdir)

    await client.async_stop()
    assert not os.path.exists(tmpdir)


async def test_push_client_never_logs_key_material(hass, fake_paho, caplog):
    import logging
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    with caplog.at_level(logging.DEBUG):
        await client.async_start()
        fake = fake_paho["client"]
        fake.fire_connect()
        fake.fire_message("us/midea/dev/APPL1", _push_payload())
    assert "BEGIN RSA PRIVATE KEY" not in caplog.text
    assert "APPL1" not in caplog.text  # appliance code is masked in logs


async def test_push_client_schedules_renewal_from_certificate_expiry(
    hass, fake_paho, monkeypatch
):
    """Rotation is driven by X.509 validity rather than an arbitrary cadence."""
    import custom_components.iletcomfort.mqtt as mod

    monkeypatch.setattr(
        mod,
        "certificate_expiry",
        lambda _: datetime.now(UTC) + timedelta(days=30),
    )
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )

    await client.async_start()

    assert client._renewal_handle is not None
    await client.async_stop()


async def test_failed_certificate_renewal_keeps_current_connection(
    hass, fake_paho, monkeypatch
):
    """A minting failure must not tear down a still-valid connection."""
    import custom_components.iletcomfort.mqtt as mod

    monkeypatch.setattr(
        mod,
        "certificate_expiry",
        lambda _: datetime.now(UTC) + timedelta(days=30),
    )
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(side_effect=[_cert(), RuntimeError("mint failed")])
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    original_mqtt = client._mqtt
    original_tmpdir = client._tmpdir

    await client.async_renew_certificate()

    assert client._mqtt is original_mqtt
    assert client._tmpdir is original_tmpdir
    assert client._renewal_handle is not None
    await client.async_stop()


async def test_successful_certificate_renewal_retires_old_transport_and_files(
    hass, fake_paho, monkeypatch
):
    """A replacement starts before the old transport and credentials are removed."""
    import os

    import custom_components.iletcomfort.mqtt as mod

    monkeypatch.setattr(
        mod,
        "certificate_expiry",
        lambda _: datetime.now(UTC) + timedelta(days=30),
    )
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(side_effect=[_cert(), _cert()])
    client = ILetComfortPushClient(
        hass, api, region="us", appliance_code="APPL1",
        on_status=lambda *_: None, on_connected_change=lambda *_: None,
    )
    await client.async_start()
    old_mqtt = client._mqtt
    old_tmpdir = client._tmpdir.name

    await client.async_renew_certificate()

    assert client._mqtt is not old_mqtt
    assert old_mqtt.loop_started is False
    assert not os.path.exists(old_tmpdir)
    assert client._renewal_handle is not None
    await client.async_stop()


# Real Hyundai ATW (sn8 171H120F, #129) unsolicited MQTT 0x04 C3EnergyBody push.
HYUNDAI_MQTT_0X04_HEX = (
    "aab9c30000000000000404010000372e00007db5002f1e3230ffff01"
    + "00" * 145
    + "e80000000000000000000000000000001e000030"
)


def test_decode_push_energy_payload_hyundai_issue129():
    from custom_components.iletcomfort.mqtt import decode_push_energy_payload

    payload = json.dumps(
        {"messageType": "status", "data": {"commandHex": HYUNDAI_MQTT_0X04_HEX}}
    )
    assert decode_push_payload(payload) is None
    body = decode_push_energy_payload(payload)
    assert body is not None
    assert body[0] == 0x04
    assert body[1] == 0x01
    assert int.from_bytes(body[2:6], "big") == 14126
    assert int.from_bytes(body[6:10], "big") == 32181
    assert body[10] == 0x00


async def test_push_client_dispatches_0x04_energy_callback(hass, fake_paho):
    received_energy: list[tuple[bytes, bool]] = []
    api = MagicMock()
    api.async_create_app_cert = AsyncMock(return_value=_cert())
    client = ILetComfortPushClient(
        hass,
        api,
        region="eu",
        appliance_code="APPL1",
        on_status=lambda *_: None,
        on_energy=lambda body, retain: received_energy.append((body, retain)),
        on_connected_change=lambda *_: None,
    )
    await client.async_start()

    msg = MagicMock()
    msg.payload = json.dumps(
        {"messageType": "status", "data": {"commandHex": HYUNDAI_MQTT_0X04_HEX}}
    ).encode()
    msg.retain = False
    client._on_message(client._mqtt, None, msg)
    # paho 1.6 gives the retain flag as an int.
    msg.retain = 1
    client._on_message(client._mqtt, None, msg)
    # An unknown flag counts as not retained.
    msg.retain = None
    client._on_message(client._mqtt, None, msg)

    assert [retain for _, retain in received_energy] == [False, True, False]
    assert received_energy[0][0][0] == 0x04
    await client.async_stop()


async def test_coordinator_push_energy_records_push_and_overlays_atw(
    hass,
):
    from unittest.mock import patch

    from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.iletcomfort.api import ITSSensors
    from custom_components.iletcomfort.const import (
        CONF_APPLIANCE_CODE,
        CONF_OPERATION_MODE,
        CONF_REGION,
        DOMAIN,
        OPERATION_MODE_PHONE_APP,
        REGION_EU,
    )
    from custom_components.iletcomfort.coordinator import ILetComfortCoordinator
    from custom_components.iletcomfort.mqtt import decode_push_energy_payload
    from custom_components.iletcomfort.protocols.atw import decode_atw_status
    from custom_components.iletcomfort.protocols.profile import ATW_SN8
    from custom_components.iletcomfort.sensor import SENSOR_DESCRIPTIONS

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "u@example.com",
            CONF_PASSWORD: "p",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_EU,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient"):
        coord = ILetComfortCoordinator(hass, entry)

    coord.appliance_meta = {"sn8": ATW_SN8}
    initial_status = decode_atw_status(
        bytes.fromhex(
            "01 0d 15 90 03 03 28 1e 32 30 41 23 19 05 37 19 19 05 3c 22 3c 14 32 00 80"
        )
    )
    coord.data = make_state(initial_status, ITSSensors(), {0x01: initial_status.raw_body}, sn8=coord.sn8)

    energy_body = decode_push_energy_payload(
        json.dumps({"messageType": "status", "data": {"commandHex": HYUNDAI_MQTT_0X04_HEX}})
    )
    assert energy_body is not None
    push_energy(coord, energy_body)

    assert coord._last_push_status_at is not None
    # ATW has no periodic status cadence, so no heartbeat watchdog is armed (#129).
    assert not coord.push_supervisor.watchdog_pending
    assert coord.data.status.total_kwh == 14126
    assert coord.data.status.total_thermal_kwh == 32181
    assert coord.data.sensors.t4_temp == 0.0
    assert 0x04 in coord.data.raw_frames

    by_key = {desc.key: desc for desc in SENSOR_DESCRIPTIONS}
    assert by_key["total_thermal_energy"].value_fn(coord.data) == 32181

    # A subsequent 0x01 status push must NOT clobber 0x04 energy fields back to None.
    next_0x01 = decode_atw_status(
        bytes.fromhex(
            "01 0c 15 90 03 03 28 1e 32 30 41 23 19 05 37 19 19 05 3c 22 3c 14 32 00 80"
        )
    )
    push_status(coord, next_0x01)
    assert coord.data.status.total_kwh == 14126
    assert coord.data.status.total_thermal_kwh == 32181
    assert coord.data.sensors.t4_temp == 0.0

    # Negative outdoor temp (0xFB -> -5.0 °C) and 0x7F disconnected sentinel / 0xFFFFFFFF guard.
    neg_body = bytearray(energy_body)
    neg_body[10] = 0xFB
    push_energy(coord, bytes(neg_body))
    assert coord.data.sensors.t4_temp == -5.0

    sentinel_body = bytearray(energy_body)
    sentinel_body[2:6] = b"\xff\xff\xff\xff"
    sentinel_body[6:10] = b"\x00\x00\x00\x00"
    sentinel_body[10] = 0x7F
    push_energy(coord, bytes(sentinel_body))
    assert coord.data.status.total_kwh == 14126
    assert coord.data.status.total_thermal_kwh == 32181
    assert coord.data.sensors.t4_temp == -5.0

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


# --- Issue #225: MQTT status push must keep ATW subtype overlays -------------

_HYUNDAI_ATW_STATUS = bytes.fromhex(
    "01 0d 15 90 03 03 28 1e 32 30 41 23 19 05 37 19 19 05 3c 22 3c 14 32 00 80"
)


def _corpus_frame(case_id: str, key: str) -> bytes:
    from pathlib import Path

    path = Path(__file__).parent / "corpus" / "atw_171H120F.json"
    case = next(
        c for c in json.loads(path.read_text(encoding="utf-8")) if c["id"] == case_id
    )
    return bytes(int(part, 16) for part in case["frames"][key].split(","))


def _atw_phone_app_coordinator(hass, sn8: str | None = "171H120F"):
    from unittest.mock import patch

    from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.iletcomfort.const import (
        CONF_APPLIANCE_CODE,
        CONF_OPERATION_MODE,
        CONF_REGION,
        DOMAIN,
        OPERATION_MODE_PHONE_APP,
        REGION_EU,
    )
    from custom_components.iletcomfort.coordinator import ILetComfortCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "u@example.com",
            CONF_PASSWORD: "p",
            CONF_APPLIANCE_CODE: "APPL1",
            CONF_REGION: REGION_EU,
        },
        options={CONF_OPERATION_MODE: OPERATION_MODE_PHONE_APP},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.iletcomfort.coordinator.ILetComfortClient"):
        coord = ILetComfortCoordinator(hass, entry)
    coord.appliance_meta = {"sn8": sn8}
    return coord


def _polled_atw_snapshot(
    status_frame: bytes | None = None, silent_frame: bytes | None = None
) -> HeatPumpState:
    """Return coordinator data as an ATW poll with 0x10/0x0A/0x05/0x07 leaves it.

    Built by hand (not via the production builder) so the regression tests
    pin the overlay values independently of the code under test. The default
    0x01 frame has the Silent bit (body[3] & 0x02) set, matching the default
    0x05 frame (Silent Level 1 on), as one real poll would see them.
    """
    from custom_components.iletcomfort.api import decode_its_sensors
    from custom_components.iletcomfort.protocols import get_adapter
    from custom_components.iletcomfort.protocols.atw import (
        apply_atw_eco,
        apply_atw_hmi_params,
        apply_atw_silent,
        apply_atw_unit_params,
        decode_atw_status,
    )

    frames = {
        0x01: status_frame if status_frame is not None else _ATW_STATUS_SILENT_ON,
        0x02: _corpus_frame("atw_galmet_prima_8gt_0x10_issue118", "0x02"),
        0x10: _corpus_frame("atw_galmet_prima_8gt_0x10_issue118", "0x10"),
        0x0A: _corpus_frame("atw_galmet_prima_8gt_0x10_issue118", "0x0a"),
        0x05: (
            silent_frame
            if silent_frame is not None
            else _corpus_frame("atw_airwell_split_silent_eco_issue139", "0x05")
        ),
        0x07: _corpus_frame("atw_airwell_split_silent_eco_issue139", "0x07"),
    }
    status = decode_atw_status(frames[0x01])
    assert atw_c3_basic(status) is not None
    adapter = get_adapter("171H120F")
    sensors = adapter.decode_sensors(decode_its_sensors(frames[0x02]), status)
    status, sensors = apply_atw_unit_params(frames[0x10], status, sensors)
    status = apply_atw_hmi_params(frames[0x0A], status)
    status = apply_atw_silent(frames[0x05], status)
    status = apply_atw_eco(frames[0x07], status)
    return HeatPumpState(
        profile=adapter.profile,
        variant=adapter.describe_variant(status),
        status=status,
        sensors=sensors,
        raw_frames=dict(frames),
    )


def _with_silent_bit(frame: bytes, on: bool) -> bytes:
    body = bytearray(frame)
    if on:
        body[3] |= 0x02
    else:
        body[3] &= ~0x02 & 0xFF
    return bytes(body)


_ATW_STATUS_SILENT_ON = _with_silent_bit(_HYUNDAI_ATW_STATUS, True)

# Values that cannot change between polls in a way a push could contradict:
# cumulative counters (TOTAL_INCREASING) and ECO (no push frame carries it).
_RETAINED_STATUS_FIELDS = (
    "total_kwh",
    "total_thermal_kwh",
    "comp_total_run_hours",
    "atw_eco_mode",
    "atw_eco_timer",
)
# Instantaneous 0x10 values: the setup poll's reading must not freeze.
_INSTANT_0X10_STATUS_FIELDS = ("comp_frq", "comp_running", "exv_drg", "pressure_h")
_OVERLAY_SENSOR_FIELDS = (
    "t3_temp",
    "t4_temp",
    "twin_temp",
    "twout_temp",
    "odu_voltage",
)


async def test_atw_status_push_keeps_subtype_overlays_issue225(hass):
    """A 0x01 push keeps counters, run hours, Silent and ECO from retained frames."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()
    before_status = coord.data.status
    before_flat = flatten_status(before_status)
    for field in _RETAINED_STATUS_FIELDS + _INSTANT_0X10_STATUS_FIELDS:
        assert before_flat[field] is not None, field
    assert atw_features(before_status).silent_level == 1

    push_status(coord, decode_atw_status(_ATW_STATUS_SILENT_ON))

    after = coord.data
    after_flat = flatten_status(after.status)
    for field in _RETAINED_STATUS_FIELDS:
        assert after_flat[field] == before_flat[field], field
    assert atw_features(after.status).silent_mode is True
    assert atw_features(after.status).silent_level == 1
    assert atw_features(after.status).silent_super_selected is False
    # Live 0x10 sensor fields from the setup poll go unknown on push (#372).
    for field in _OVERLAY_SENSOR_FIELDS:
        assert getattr(after.sensors, field) is None, field
    assert after.has_extended_telemetry is True

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_status_push_does_not_freeze_instant_0x10_values_issue225(hass):
    """Compressor/pressure values from the setup poll go unknown on push (as main)."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()

    polled = coord.data.status
    pushed = decode_atw_status(_ATW_STATUS_SILENT_ON)
    push_status(coord, pushed)

    # Instantaneous fields are exactly what the pushed 0x01 decode produces
    # (None: not in the frame), never the poll's value.
    for field in _INSTANT_0X10_STATUS_FIELDS:
        assert getattr(coord.data.status, field) == getattr(pushed, field), field
        assert getattr(coord.data.status, field) != getattr(polled, field), field
    assert coord.data.status.comp_frq is None
    assert coord.data.status.comp_running is None
    assert coord.data.status.pressure_h is None
    assert coord.data.status.exv_drg is None
    assert coord.data.compressor_frequency is None
    # The 0x10 frame is still retained, but the EXV sensor goes unknown
    # rather than reporting the not-decoded 0 (#111).
    assert coord.data.has_extended_telemetry is True
    assert coord.data.exv_opening is None
    assert coord.data.high_pressure is None

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_status_push_updates_status_fields_and_keeps_overlays_issue225(
    hass,
):
    """Pushed 0x01 values win while counter/ECO overlays persist."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()
    before = coord.data.status

    pushed = bytearray(_ATW_STATUS_SILENT_ON)
    pushed[1] = 0x0C  # Zone-1 power off
    push_status(coord, decode_atw_status(bytes(pushed)))

    after = coord.data.status
    assert after.raw_body == bytes(pushed)
    assert coord.data.raw_frames[0x01] == bytes(pushed)
    assert after.mode != before.mode
    assert after.total_kwh == before.total_kwh
    assert after.comp_total_run_hours == before.comp_total_run_hours
    assert atw_features(after).silent_level == atw_features(before).silent_level
    assert atw_features(after).eco_mode == atw_features(before).eco_mode

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_status_push_silent_off_overrides_retained_0x05_issue225(hass):
    """Silent turned off in the app: the 0x01 bit wins over the setup 0x05."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()
    assert atw_features(coord.data.status).silent_level == 1

    off = _with_silent_bit(_ATW_STATUS_SILENT_ON, False)
    push_status(coord, decode_atw_status(off))
    status = coord.data.status
    basic = atw_c3_basic(status)
    assert basic is not None and basic.silent_mode is False
    assert atw_features(status).silent_mode is False
    assert atw_features(status).silent_level == 0
    assert atw_features(status).silent_super_selected is False

    # Turned back on in the app: the retained 0x05 level applies again.
    push_status(coord, decode_atw_status(_ATW_STATUS_SILENT_ON))
    assert atw_features(coord.data.status).silent_mode is True
    assert atw_features(coord.data.status).silent_level == 1

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_status_push_silent_off_keeps_super_selected_issue225(hass):
    """0x05 bit 3 (Super Silent selected) is retained even when Silent is off."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    super_on = bytearray(_corpus_frame("atw_airwell_split_silent_eco_issue139", "0x05"))
    super_on[1] = 0x09  # on + Super Silent
    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot(silent_frame=bytes(super_on))
    assert atw_features(coord.data.status).silent_level == 2

    push_status(coord,
        decode_atw_status(_with_silent_bit(_ATW_STATUS_SILENT_ON, False))
    )
    status = coord.data.status
    assert atw_features(status).silent_mode is False
    assert atw_features(status).silent_level == 0
    assert atw_features(status).silent_super_selected is True

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_status_push_silent_on_with_stale_off_0x05_falls_back_issue225(
    hass,
):
    """Silent on in 0x01 but off in the retained 0x05: level is unknown (None)."""
    from custom_components.iletcomfort.protocols.atw import decode_atw_status
    from custom_components.iletcomfort.select import (
        MUTE_SELECT_DESCRIPTION,
        ILetComfortSelect,
    )

    silent_off = bytearray(
        _corpus_frame("atw_airwell_split_silent_eco_issue139", "0x05")
    )
    silent_off[1] = 0x02  # off, timer 1 kept
    off_status = _with_silent_bit(_ATW_STATUS_SILENT_ON, False)
    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot(
        status_frame=off_status, silent_frame=bytes(silent_off)
    )
    assert atw_features(coord.data.status).silent_level == 0

    push_status(coord, decode_atw_status(_ATW_STATUS_SILENT_ON))
    status = coord.data.status
    assert atw_features(status).silent_mode is None
    assert atw_features(status).silent_level is None
    assert atw_features(status).silent_super_selected is None

    select = ILetComfortSelect.__new__(ILetComfortSelect)
    select.coordinator = coord
    select.entity_description = MUTE_SELECT_DESCRIPTION
    assert select.current_option == "Level 1"

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_energy_push_keeps_subtype_overlays_issue225(hass):
    """A 0x04 push overlays energy without dropping the other subtype overlays."""
    from custom_components.iletcomfort.mqtt import decode_push_energy_payload

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()
    before = coord.data.status

    energy_body = decode_push_energy_payload(
        json.dumps(
            {"messageType": "status", "data": {"commandHex": HYUNDAI_MQTT_0X04_HEX}}
        )
    )
    assert energy_body is not None
    push_energy(coord, energy_body)

    after = coord.data.status
    assert after.total_kwh == 14126
    assert after.total_thermal_kwh == 32181
    assert coord.data.sensors.t4_temp == 0.0
    after_flat, before_flat = flatten_status(after), flatten_status(before)
    for field in ("comp_total_run_hours", "atw_silent_level", "atw_eco_mode"):
        assert after_flat[field] == before_flat[field], field

    # A later 0x01 push re-derives the snapshot from all retained frames:
    # the 0x04 energy (applied last) and the retained overlays both survive.
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    push_status(coord, decode_atw_status(_ATW_STATUS_SILENT_ON))
    after = coord.data.status
    assert after.total_kwh == 14126
    assert after.total_thermal_kwh == 32181
    assert coord.data.sensors.t4_temp == 0.0
    assert after.comp_total_run_hours == before.comp_total_run_hours
    assert atw_features(after).eco_mode == atw_features(before).eco_mode

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_atw_energy_push_keeps_literal_0x04_in_raw_frames_issue225(hass):
    """raw_frames[0x04] is the device's literal frame; the merged state is separate."""
    from custom_components.iletcomfort.const import DOMAIN
    from custom_components.iletcomfort.diagnostics import (
        async_get_config_entry_diagnostics,
    )
    from custom_components.iletcomfort.mqtt import decode_push_energy_payload

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()
    energy_body = decode_push_energy_payload(
        json.dumps(
            {"messageType": "status", "data": {"commandHex": HYUNDAI_MQTT_0X04_HEX}}
        )
    )
    assert energy_body is not None
    push_energy(coord, energy_body)

    sentinel = bytearray(energy_body)
    sentinel[2:6] = b"\xff\xff\xff\xff"
    sentinel[6:10] = b"\x00\x00\x00\x00"
    sentinel[10] = 0x7F
    push_energy(coord, bytes(sentinel))

    assert coord.data.raw_frames[0x04] == bytes(sentinel)
    assert coord.data.status.total_kwh == 14126
    assert coord.data.status.total_thermal_kwh == 32181
    assert coord.data.sensors.t4_temp == 0.0

    hass.data.setdefault(DOMAIN, {})[coord.entry.entry_id] = coord
    diag = await async_get_config_entry_diagnostics(hass, coord.entry)
    protocol = diag["protocol"]
    assert protocol["raw_frames"]["0x04"] == bytes(sentinel).hex(",")
    assert protocol["atw_energy_notify_merged"] == bytes(energy_body).hex(",")

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


# --- Push re-runs the profile sensors decode on the retained sensors ---------


async def test_atw_status_push_th_temp_follows_pushed_tank_temp_issue225(hass):
    from custom_components.iletcomfort.protocols.atw import decode_atw_status

    coord = _atw_phone_app_coordinator(hass)
    coord.data = _polled_atw_snapshot()
    assert coord.data.sensors.th_temp == 50.0

    pushed = bytearray(_ATW_STATUS_SILENT_ON)
    pushed[22] = 47  # DHW tank °C
    push_status(coord, decode_atw_status(bytes(pushed)))
    assert coord.data.sensors.th_temp == 47.0

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_aquapura_status_push_th_temp_follows_box_bottom_issue225(hass):
    from custom_components.iletcomfort.api import ITSSensors, decode_its_status
    from custom_components.iletcomfort.protocols.profile import AQUAPURA_SN8

    frame = bytearray(bytes.fromhex(
        "0123232323232323232323232323232323" "4b" + "23" * 32
    ))
    coord = _atw_phone_app_coordinator(hass, AQUAPURA_SN8)
    coord.data = make_state(decode_its_status(bytes(frame)), ITSSensors(th_temp=40.0, twin_temp=0.0), {0x01: bytes(frame)}, sn8=coord.sn8)

    frame[17] = 0x50  # 80 - 35 = 45 °C
    push_status(coord, decode_its_status(bytes(frame)))
    assert coord.data.status.box_bottom_temp == 45.0
    assert coord.data.sensors.th_temp == 45.0
    assert coord.data.sensors.twin_temp == 0.0

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_kjrh120l_status_push_t4_follows_pushed_outdoor_issue225(hass):
    from custom_components.iletcomfort.api import ITSSensors, decode_its_status
    from custom_components.iletcomfort.protocols.kjrh120l import decode_kjrh120l_status
    from custom_components.iletcomfort.protocols.profile import KJRH120L_SN8
    from tests.kjrh120l_snapshots import KJRH120L_SNAPSHOT_A

    coord = _atw_phone_app_coordinator(hass, KJRH120L_SN8)
    coord.data = make_state(
        decode_kjrh120l_status(KJRH120L_SNAPSHOT_A),
        ITSSensors(t4_temp=12.0),
        {0x01: KJRH120L_SNAPSHOT_A},
        sn8=coord.sn8,
    )
    assert coord.data.outdoor_temp == 12.0  # seeded as the KJRH poll decodes it

    pushed = bytearray(KJRH120L_SNAPSHOT_A)
    pushed[57] = 0xCA  # 202 - 196 = 6 °C
    push_status(coord, decode_its_status(bytes(pushed)))
    assert coord.data.sensors.t4_temp == 6.0

    pushed[57] = 0xFF  # missing
    push_status(coord, decode_its_status(bytes(pushed)))
    assert coord.data.sensors.t4_temp is None

    pushed[57] = 0x00  # far out of the valid range
    push_status(coord, decode_its_status(bytes(pushed)))
    assert coord.data.sensors.t4_temp is None

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


async def test_standard_status_push_leaves_sensors_unchanged_issue225(hass):
    from custom_components.iletcomfort.api import ITSSensors, ITSStatus

    coord = _atw_phone_app_coordinator(hass, None)
    sensors = ITSSensors(twin_temp=21.0, th_temp=48.0, t4_temp=3.0)
    coord.data = make_state(ITSStatus(mode=0), sensors, {}, sn8=coord.sn8)

    push_status(coord, ITSStatus(mode=1, box_bottom_temp=99.0))
    assert coord.data.sensors is sensors
    assert coord.data.status.mode == 1

    coord.push_supervisor.cancel_status_watchdog()
    await coord.async_shutdown()


def test_transport_cleans_up_credentials_on_connect_and_teardown_errors() -> None:
    """MqttBrokerTransport owns its temp cert dir and wipes it on any error (#515)."""
    import os
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from custom_components.iletcomfort import mqtt as mqtt_mod
    from custom_components.iletcomfort.api import AppCert
    from custom_components.iletcomfort.mqtt import MqttBrokerTransport
    from custom_components.iletcomfort.mqtt_credentials import MaterializedCredentials

    cert = AppCert(private_key="KEY", certificate_pem="CERT", endpoint="broker", port=8883)

    # 1) Failure during connect() wipes the materialized temp directory.
    created_dirs: list[str] = []
    real_mat = MaterializedCredentials

    def _track_mat(c: AppCert) -> MaterializedCredentials:
        creds = real_mat(c)
        created_dirs.append(creds.tmpdir.name)
        return creds

    transport = MqttBrokerTransport(
        region="eu",
        appliance_code="APPL1",
        on_status=lambda _s: None,
        on_connected_change=lambda _c: None,
    )
    fake_client = MagicMock()
    fake_client.connect.side_effect = OSError("broker unreachable")
    with (
        patch(
            "custom_components.iletcomfort.mqtt.MaterializedCredentials",
            side_effect=_track_mat,
        ),
        patch("custom_components.iletcomfort.mqtt.build_tls_context", return_value=object()),
        patch("custom_components.iletcomfort.mqtt.mqtt.Client", return_value=fake_client),
        pytest.raises(OSError, match="broker unreachable"),
    ):
        transport.connect(cert)
    assert len(created_dirs) == 1
    assert not os.path.exists(created_dirs[0])
    assert transport.credentials is None

    # 2) Failure during teardown() still wipes the owned temp directory.
    fake_ok = MagicMock()
    fake_ok.disconnect.side_effect = RuntimeError("disconnect boom")
    with (
        patch(
            "custom_components.iletcomfort.mqtt.MaterializedCredentials",
            side_effect=_track_mat,
        ),
        patch("custom_components.iletcomfort.mqtt.build_tls_context", return_value=object()),
        patch("custom_components.iletcomfort.mqtt.mqtt.Client", return_value=fake_ok),
    ):
        transport.connect(cert)
    assert len(created_dirs) == 2
    assert os.path.exists(created_dirs[1])
    with pytest.raises(RuntimeError, match="disconnect boom"):
        transport.teardown()
    assert not os.path.exists(created_dirs[1])
    assert transport.credentials is None

    # 3) _on_message parses JSON and hex at most once per incoming message.
    from custom_components.iletcomfort.protocols.codecs import build_c3_frame

    energy_payload = json.dumps(
        {"messageType": "status", "data": {"commandHex": build_c3_frame(0x03, bytes([0x04] + [0] * 14))}}
    ).encode("utf-8")
    seen_energy: list[bytes] = []
    t_msg = MqttBrokerTransport(
        region="eu",
        appliance_code="APPL1",
        on_status=lambda _s: None,
        on_energy=lambda body, _ret: seen_energy.append(body),
        on_connected_change=lambda _c: None,
    )
    with (
        patch.object(mqtt_mod.json, "loads", wraps=mqtt_mod.json.loads) as spy_loads,
        patch.object(
            mqtt_mod, "parse_hex_response", wraps=mqtt_mod.parse_hex_response
        ) as spy_hex,
    ):
        t_msg._on_message(None, None, SimpleNamespace(payload=energy_payload, retain=False))
    assert len(seen_energy) == 1
    assert spy_loads.call_count == 1
    assert spy_hex.call_count == 1

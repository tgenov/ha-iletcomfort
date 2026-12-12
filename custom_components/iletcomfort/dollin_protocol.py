"""Pure sans-I/O Dollin cloud v1/v2 request assembly, signing, and response parsing.

Both the synchronous CLI transport (``scripts/``) and Home Assistant's native
``aiohttp`` transport in :mod:`.cloud` delegate protocol framing, HMAC signing,
password encryption, and vendor error-code classification here so there is a
single source of truth for Dollin cloud semantics.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random as random_module
import time
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .session import (
    AuthError,
    is_login_auth_error_code,
    is_token_rejected_code,
)

# ---------------------------------------------------------------------------
# App constants extracted from the iLetComfort iOS binary
# ---------------------------------------------------------------------------
APP_SECRET = "SIT_4VjZdg19laDoIrut"
APP_KEY = "btri"
IOT_KEY = "meicloud"
CLIENT_ID = "d056337d77334ecc95aca4bff6025533"
CLIENT_SECRET = "35b965531383ce9f37f829a19712bf3a"
ENCRYPT_KEY = "4dbc9ff6c15944d78eebb581c2b23de3"
APP_ID = "8010"
API_BASE = "https://us.dollin.net"
#: User-Agent of the iLetComfort iOS app. The energy probe script uses it too.
APP_USER_AGENT = (
    "iLetComfort/1.6.4 (com.btri.OEMPlus; build:308; iOS 26.3.0) "
    "Alamofire/5.5.0"
)

LOGIN_PATH = "/v1/user/login"
LIST_APPLIANCES_PATH = "/midea/open/business/v1/appliance/list"
HEX_CONTROL_PATH = "/midea/open/business/v1/appliance/control/hexadecimal"
CREATE_APP_CERT_PATH = "/v1/certificate/create/app/cert"


def _int_code(raw: Any) -> int | None:
    """Return ``raw`` when it is an integer vendor code (excluding bool), else None."""
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


class ApiError(Exception):
    """API request error with optional structured vendor ``code`` (#516)."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class AppCert:
    """An app-issued client certificate for the vendor's AWS IoT MQTT broker.

    Minted per session-independent of the account token, so MQTT push keeps
    working while the phone app holds the single active account session (the
    login-war fix, see issue #55). ``private_key`` is secret and is kept out of
    ``repr`` so it never lands in logs.
    """

    private_key: str = field(repr=False)
    certificate_pem: str = field(repr=False)
    endpoint: str
    port: int


@dataclass(frozen=True)
class DollinRequest:
    """A fully signed Dollin HTTP POST request ready for any HTTP transport."""

    url: str
    headers: dict[str, str] = field(repr=False)
    body: str = field(repr=False)


def mask_identifier(value: str | None, *, keep: int = 5) -> str:
    """Suffix-mask a device identifier for safe display/logging.

    Keeps the first ``keep`` characters and replaces the remainder with ``…`` so
    a value can still be loosely correlated without exposing the full ID. Short
    or empty values are fully masked.
    """
    if not value:
        return ""
    if len(value) <= keep:
        return "…"
    return value[:keep] + "…"


def sign_v1(json_body: str, *, use_iot_key: bool = False) -> tuple[str, str]:
    """Compute the v1 API signature."""
    timestamp_fmt = time.strftime("%Y%m%d%H%M%S")
    random_suffix = str(random_module.randint(0, 65535))
    random_value = timestamp_fmt + random_suffix

    prefix = IOT_KEY if use_iot_key else APP_KEY
    message = prefix + json_body + random_value
    signature = hmac.new(
        APP_SECRET.encode("ascii"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return signature, random_value


def build_v1_headers(
    sign_hex: str,
    random_value: str,
    *,
    now: float | None = None,
    rand: float | None = None,
) -> dict[str, str]:
    """Return the Dollin v1 request headers for a signature from :func:`sign_v1`.

    The v1 client and the energy client (``energy_cloud.py``) use this one
    header set. ``now`` (epoch seconds) and ``rand`` set the clock and the
    random value for tests; the defaults are the current time and a new
    random value.
    """
    timestamp = time.time() if now is None else now
    rand_value = random_module.random() if rand is None else rand
    return {
        "random": random_value,
        "src": "20",
        "appid": APP_ID,
        "language": "en_US",
        "clienttype": "2",
        "appvnum": "1.6.4",
        "stamp": time.strftime("%Y%m%d%H%M%S", time.localtime(timestamp)),
        "deviceid": hashlib.sha256(
            f"iletcomfort-py-{int(timestamp)}".encode()
        ).hexdigest()[:32].upper(),
        "sign": sign_hex,
        "reqid": hashlib.md5(
            f"{timestamp}-{rand_value}".encode()
        ).hexdigest(),
    }


def encrypt_password(plaintext_password: str) -> str:
    """Encrypt a plaintext password for the Dollin v1 login API."""
    password_hash_hex = hashlib.sha256(plaintext_password.encode("utf-8")).hexdigest()

    key_material = hashlib.sha256(ENCRYPT_KEY.encode("utf-8")).hexdigest()
    aes_key = key_material[0:16].encode("ascii")
    aes_iv = key_material[16:32].encode("ascii")

    padder = crypto_padding.PKCS7(128).padder()
    padded_data = padder.update(password_hash_hex.encode("utf-8")) + padder.finalize()

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_iv))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded_data) + encryptor.finalize()

    return ciphertext.hex()


def sign_v2(method: str, path: str, body: str) -> str:
    """Compute the v2.0 business API signature."""
    message = method + path + body
    sig_bytes = hmac.new(
        CLIENT_SECRET.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(sig_bytes).decode("utf-8")


# ---------------------------------------------------------------------------
# Pure request builders
# ---------------------------------------------------------------------------


def build_v1_request(
    api_base: str,
    path: str,
    body_dict: dict[str, Any],
    *,
    use_iot_key: bool = False,
    include_access_token: bool = False,
    access_token: str | None = None,
) -> DollinRequest:
    """Build a signed Dollin v1 POST request."""
    json_body = json.dumps(body_dict, separators=(",", ":"))
    sign_hex, random_value = sign_v1(json_body, use_iot_key=use_iot_key)
    headers = build_v1_headers(sign_hex, random_value)
    headers["Content-Type"] = "application/json"
    headers["User-Agent"] = APP_USER_AGENT
    if include_access_token:
        headers["accessToken"] = access_token or ""
    return DollinRequest(url=api_base.rstrip("/") + path, headers=headers, body=json_body)


def build_v2_request(
    api_base: str,
    path: str,
    body_dict: dict[str, Any],
    *,
    access_token: str | None,
) -> DollinRequest:
    """Build a signed Dollin v2.0 business API POST request."""
    if not access_token:
        raise AuthError("No access token available.")

    json_body = json.dumps(body_dict, separators=(",", ":"))
    signature = sign_v2("POST", path, json_body)
    headers = {
        "Content-Type": "application/json",
        "User-Agent": APP_USER_AGENT,
        "language": "en_US",
        "authorization": f"Bearer {access_token}",
        "clientId": CLIENT_ID,
        "signature": signature,
        "signatureversion": "2.0",
        "reqid": hashlib.md5(
            f"{time.time()}-{random_module.random()}".encode()
        ).hexdigest(),
    }
    return DollinRequest(url=api_base.rstrip("/") + path, headers=headers, body=json_body)


def build_login_request(
    api_base: str,
    account: str,
    password: str,
    *,
    pre_encrypted: bool = False,
) -> DollinRequest:
    """Build the Dollin v1 login request."""
    encrypted_pw = password if pre_encrypted else encrypt_password(password)
    body = {
        "loginAccount": account,
        "password": encrypted_pw,
        "encryptVersion": "1",
    }
    return build_v1_request(api_base, LOGIN_PATH, body, use_iot_key=True)


def build_list_appliances_request(
    api_base: str, access_token: str | None
) -> DollinRequest:
    """Build the Dollin v2 appliance-list request."""
    return build_v2_request(
        api_base,
        LIST_APPLIANCES_PATH,
        {"queryAuth": True},
        access_token=access_token,
    )


def build_send_hex_request(
    api_base: str,
    access_token: str | None,
    appliance_code: str,
    command_hex: str,
) -> DollinRequest:
    """Build the Dollin v2 hexadecimal control/query request."""
    return build_v2_request(
        api_base,
        HEX_CONTROL_PATH,
        {
            "applianceCode": appliance_code,
            "command": command_hex,
        },
        access_token=access_token,
    )


def build_create_app_cert_request(
    api_base: str, access_token: str | None
) -> DollinRequest:
    """Build the Dollin v1 AWS IoT app-certificate mint request."""
    return build_v1_request(
        api_base,
        CREATE_APP_CERT_PATH,
        {},
        use_iot_key=True,
        include_access_token=True,
        access_token=access_token,
    )


# ---------------------------------------------------------------------------
# Pure response parsers
# ---------------------------------------------------------------------------


def check_v2_auth(result: dict[str, Any]) -> dict[str, Any]:
    """Raise ``AuthError`` when a v2 response indicates a rejected/expired token."""
    code = result.get("code")
    if is_token_rejected_code(code):
        raise AuthError("Access token expired or invalid.", code=code)
    return result


def parse_login_response(result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Parse a login envelope into ``(access_token, data)`` or raise AuthError/ApiError."""
    if result.get("code") == 0 and "data" in result:
        data: dict[str, Any] = result["data"]
        return str(data["accessToken"]), data

    code = result.get("code")
    msg = f"Login failed: code={code}, msg={result.get('msg')}"
    if is_login_auth_error_code(code):
        raise AuthError(msg, code=code)
    raise ApiError(msg, code=_int_code(code))


def parse_list_appliances_response(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse an appliance-list envelope or raise AuthError/ApiError."""
    check_v2_auth(result)
    if result.get("code") == 0:
        appliances: list[dict[str, Any]] = result.get("data", [])
        return appliances
    code = result.get("code")
    raise ApiError(
        f"List appliances failed: code={code}, "
        f"msg={result.get('msg')}",
        code=_int_code(code),
    )


def parse_send_hex_response(result: dict[str, Any]) -> str:
    """Parse a hexadecimal control/query envelope or raise AuthError/ApiError."""
    check_v2_auth(result)
    if result.get("code") == 0:
        return str(result.get("data", ""))
    code = result.get("code")
    raise ApiError(
        f"Send command failed: code={code}, "
        f"msg={result.get('msg')}",
        code=_int_code(code),
    )


def parse_create_app_cert_response(result: dict[str, Any]) -> AppCert:
    """Parse an app-certificate mint envelope or raise AuthError/ApiError."""
    if result.get("code") == 0 and isinstance(result.get("data"), dict):
        data = result["data"]
        return AppCert(
            private_key=str(data["privateKey"]),
            certificate_pem=str(data["certificatePem"]),
            endpoint=str(data["endpoint"]),
            port=int(data["port"]),
        )
    code = result.get("code")
    if is_token_rejected_code(code):
        raise AuthError("Access token expired or invalid.", code=code)
    raise ApiError(
        f"Certificate request failed: code={code}, "
        f"msg={result.get('msg')}",
        code=_int_code(code),
    )


__all__ = [
    "API_BASE",
    "APP_ID",
    "APP_KEY",
    "APP_SECRET",
    "APP_USER_AGENT",
    "CLIENT_ID",
    "CLIENT_SECRET",
    "CREATE_APP_CERT_PATH",
    "ENCRYPT_KEY",
    "HEX_CONTROL_PATH",
    "IOT_KEY",
    "LIST_APPLIANCES_PATH",
    "LOGIN_PATH",
    "ApiError",
    "AppCert",
    "DollinRequest",
    "build_create_app_cert_request",
    "build_list_appliances_request",
    "build_login_request",
    "build_send_hex_request",
    "build_v1_headers",
    "build_v1_request",
    "build_v2_request",
    "check_v2_auth",
    "encrypt_password",
    "mask_identifier",
    "parse_create_app_cert_response",
    "parse_list_appliances_response",
    "parse_login_response",
    "parse_send_hex_response",
    "sign_v1",
    "sign_v2",
]

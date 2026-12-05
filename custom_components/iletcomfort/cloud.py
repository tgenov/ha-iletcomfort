"""Dollin cloud HTTP transport, request signing, auth, and certificate minting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import random as random_module
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, TypeVar

import requests
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

if TYPE_CHECKING:
    import aiohttp

from .session import (
    AuthError as AuthError,
    FileTokenStore,
    is_login_auth_error_code,
    is_token_rejected_code,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


def call_with_stale_retry(action: Callable[[], _T]) -> _T:
    """Run a read ``action``; repeat it once after a stale keep-alive connection (#306).

    The cloud closes an idle keep-alive connection after about 60 s, and the
    poll interval is also about 60 s. The first request of a cycle then
    sometimes goes out on a closed socket and fails with ``RemoteDisconnected``
    or ``ConnectionResetError`` (``requests.ConnectionError``). ``requests``
    drops that connection, so the second attempt opens a new one.

    Use this only for reads. A SET is never repeated. A timeout is not
    repeated either: the request can have reached the server, and a second
    full timeout would only make the poll slower (``requests.ConnectTimeout``
    is also a ``ConnectionError``, so it is excluded explicitly).
    """
    try:
        return action()
    except requests.Timeout:
        raise
    except requests.ConnectionError as err:
        _LOGGER.debug(
            "Stale connection on a read (%s), retrying once", type(err).__name__
        )
        return action()


async def async_call_with_stale_retry(action: Callable[[], Awaitable[_T]]) -> _T:
    """Async counterpart to :func:`call_with_stale_retry` for ``aiohttp`` reads (#306).

    Repeats a read-only request once on ``aiohttp.ClientConnectionError`` /
    ``aiohttp.ServerDisconnectedError``, never on timeouts or writes.
    """
    import aiohttp

    try:
        return await action()
    except TimeoutError:
        raise
    except (aiohttp.ClientConnectionError, aiohttp.ServerDisconnectedError) as err:
        _LOGGER.debug(
            "Stale async connection on a read (%s), retrying once",
            type(err).__name__,
        )
        return await action()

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


class ApiError(Exception):
    """API request error."""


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


class DollinCloudClient:
    """Pure Dollin cloud transport client (login, appliance list, hex RPC, certs)."""

    def __init__(
        self,
        api_base: str = API_BASE,
        access_token: str | None = None,
        timeout: int = 15,
        session: requests.Session | None = None,
        websession: aiohttp.ClientSession | None = None,
    ) -> None:
        self._api_base = api_base.rstrip("/")
        self._access_token = access_token
        self._timeout = timeout
        self._websession = websession
        self._owns_session = session is None and websession is None
        self._session: requests.Session | None = (
            session
            if session is not None
            else (None if websession is not None else requests.Session())
        )
        if self._session is not None:
            self._configure_sync_session(self._session)

    @staticmethod
    def _configure_sync_session(session: requests.Session) -> None:
        session.headers.update({
            "Content-Type": "application/json",
            "User-Agent": APP_USER_AGENT,
            "language": "en_US",
        })

    def _get_sync_session(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
            self._owns_session = True
            self._configure_sync_session(self._session)
        return self._session

    @property
    def uses_async_transport(self) -> bool:
        """Return True when an injected ``aiohttp.ClientSession`` is active."""
        return self._websession is not None

    def close(self) -> None:
        """Close the synchronous HTTP session if this client created it."""
        if self._owns_session and self._session is not None:
            self._session.close()

    @property
    def access_token(self) -> str | None:
        return self._access_token

    @access_token.setter
    def access_token(self, value: str | None) -> None:
        self._access_token = value

    def _v1_request(
        self,
        path: str,
        body_dict: dict[str, Any],
        *,
        use_iot_key: bool = False,
        include_access_token: bool = False,
    ) -> dict[str, Any]:
        """Send a v1 API request with Scheme 1 signing.

        Some v1 endpoints (e.g. the app-certificate mint used for MQTT push) are
        additionally gated on a bearer-style ``accessToken`` header on top of the
        iot-key signing; set ``include_access_token`` for those.
        """
        url = self._api_base + path
        json_body = json.dumps(body_dict, separators=(",", ":"))
        sign_hex, random_value = sign_v1(json_body, use_iot_key=use_iot_key)

        headers = build_v1_headers(sign_hex, random_value)

        if include_access_token:
            headers["accessToken"] = self._access_token or ""

        response = self._get_sync_session().post(
            url, data=json_body, headers=headers, timeout=self._timeout,
        )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def _v2_request(self, path: str, body_dict: dict[str, Any]) -> dict[str, Any]:
        """Send a v2.0 business API request with Scheme 2 signing."""
        if not self._access_token:
            raise AuthError("No access token available.")

        url = self._api_base + path
        json_body = json.dumps(body_dict, separators=(",", ":"))
        signature = sign_v2("POST", path, json_body)

        headers = {
            "authorization": f"Bearer {self._access_token}",
            "clientId": CLIENT_ID,
            "signature": signature,
            "signatureversion": "2.0",
            "reqid": hashlib.md5(
                f"{time.time()}-{random_module.random()}".encode()
            ).hexdigest(),
        }

        response = self._get_sync_session().post(
            url, data=json_body, headers=headers, timeout=self._timeout,
        )
        response.raise_for_status()
        result: dict[str, Any] = response.json()

        code = result.get("code")
        if is_token_rejected_code(code):
            raise AuthError("Access token expired or invalid.", code=code)

        return result

    def save_token(self, filepath: Path | None = None) -> None:
        """Save the access token to a JSON file."""
        if filepath is None:
            return
        FileTokenStore(filepath).save(self._access_token)

    def load_token(self, filepath: Path | None = None) -> bool:
        """Load access token from a saved file."""
        if filepath is None:
            return False
        token = FileTokenStore(filepath).load()
        if token is not None:
            self._access_token = token
            return True
        return False

    def login(
        self, account: str, password: str, *, pre_encrypted: bool = False,
    ) -> dict[str, Any]:
        """Authenticate with the Dollin cloud."""
        encrypted_pw = password if pre_encrypted else encrypt_password(password)

        body = {
            "loginAccount": account,
            "password": encrypted_pw,
            "encryptVersion": "1",
        }

        result = self._v1_request("/v1/user/login", body, use_iot_key=True)

        if result.get("code") == 0 and "data" in result:
            data: dict[str, Any] = result["data"]
            self._access_token = data["accessToken"]
            return data

        code = result.get("code")
        msg = f"Login failed: code={code}, msg={result.get('msg')}"
        if is_login_auth_error_code(code):
            raise AuthError(msg, code=code)
        raise ApiError(msg)

    def list_appliances(self) -> list[dict[str, Any]]:
        """List all appliances linked to the account."""
        # A read on the shared session: repeat once after a stale connection (#306).
        result = call_with_stale_retry(
            lambda: self._v2_request(
                "/midea/open/business/v1/appliance/list",
                {"queryAuth": True},
            )
        )
        if result.get("code") == 0:
            appliances: list[dict[str, Any]] = result.get("data", [])
            return appliances
        raise ApiError(
            f"List appliances failed: code={result.get('code')}, "
            f"msg={result.get('msg')}"
        )

    def query_hex_command(
        self, appliance_code: str, command_hex: str,
    ) -> str:
        """Send a read-only query; repeat it once after a stale connection (#306).

        Only queries go through this method. Writes use
        :meth:`send_hex_command`, which is never repeated.
        """
        return call_with_stale_retry(
            lambda: self.send_hex_command(appliance_code, command_hex)
        )

    def send_hex_command(
        self, appliance_code: str, command_hex: str,
    ) -> str:
        """Send a raw hex command to an appliance and return the response hex.

        No retry: a SET must reach the device at most once. Reads use
        :meth:`query_hex_command`.
        """
        result = self._v2_request(
            "/midea/open/business/v1/appliance/control/hexadecimal",
            {
                "applianceCode": appliance_code,
                "command": command_hex,
            },
        )
        if result.get("code") == 0:
            return str(result.get("data", ""))
        raise ApiError(
            f"Send command failed: code={result.get('code')}, "
            f"msg={result.get('msg')}"
        )

    def create_app_cert(self) -> AppCert:
        """Mint an app client certificate for the vendor's AWS IoT MQTT broker."""
        result = self._v1_request(
            "/v1/certificate/create/app/cert",
            {},
            use_iot_key=True,
            include_access_token=True,
        )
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
            f"msg={result.get('msg')}"
        )

    # -- native async aiohttp transport (injected websession) ----------------

    async def _async_v1_request(
        self,
        path: str,
        body_dict: dict[str, Any],
        *,
        use_iot_key: bool = False,
        include_access_token: bool = False,
    ) -> dict[str, Any]:
        """Send a v1 API request asynchronously over the injected ``aiohttp`` session."""
        import aiohttp

        if self._websession is None:
            raise RuntimeError("No aiohttp.ClientSession injected")

        url = self._api_base + path
        json_body = json.dumps(body_dict, separators=(",", ":"))
        sign_hex, random_value = sign_v1(json_body, use_iot_key=use_iot_key)

        headers = build_v1_headers(sign_hex, random_value)
        headers["Content-Type"] = "application/json"
        headers["User-Agent"] = APP_USER_AGENT
        if include_access_token:
            headers["accessToken"] = self._access_token or ""

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with self._websession.post(
            url, data=json_body, headers=headers, timeout=timeout,
        ) as response:
            response.raise_for_status()
            result: dict[str, Any] = await response.json(content_type=None)
            return result

    async def _async_v2_request(
        self, path: str, body_dict: dict[str, Any]
    ) -> dict[str, Any]:
        """Send a v2.0 business API request asynchronously over the injected ``aiohttp`` session."""
        import aiohttp

        if not self._access_token:
            raise AuthError("No access token available.")
        if self._websession is None:
            raise RuntimeError("No aiohttp.ClientSession injected")

        url = self._api_base + path
        json_body = json.dumps(body_dict, separators=(",", ":"))
        signature = sign_v2("POST", path, json_body)

        headers = {
            "Content-Type": "application/json",
            "User-Agent": APP_USER_AGENT,
            "language": "en_US",
            "authorization": f"Bearer {self._access_token}",
            "clientId": CLIENT_ID,
            "signature": signature,
            "signatureversion": "2.0",
            "reqid": hashlib.md5(
                f"{time.time()}-{random_module.random()}".encode()
            ).hexdigest(),
        }

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with self._websession.post(
            url, data=json_body, headers=headers, timeout=timeout,
        ) as response:
            response.raise_for_status()
            result: dict[str, Any] = await response.json(content_type=None)

        code = result.get("code")
        if is_token_rejected_code(code):
            raise AuthError("Access token expired or invalid.", code=code)

        return result

    async def async_login(
        self, account: str, password: str, *, pre_encrypted: bool = False,
    ) -> dict[str, Any]:
        """Authenticate with the Dollin cloud asynchronously."""
        encrypted_pw = password if pre_encrypted else encrypt_password(password)
        body = {
            "loginAccount": account,
            "password": encrypted_pw,
            "encryptVersion": "1",
        }
        result = await self._async_v1_request("/v1/user/login", body, use_iot_key=True)
        if result.get("code") == 0 and "data" in result:
            data: dict[str, Any] = result["data"]
            self._access_token = data["accessToken"]
            return data

        code = result.get("code")
        msg = f"Login failed: code={code}, msg={result.get('msg')}"
        if is_login_auth_error_code(code):
            raise AuthError(msg, code=code)
        raise ApiError(msg)

    async def async_list_appliances(self) -> list[dict[str, Any]]:
        """List all appliances linked to the account asynchronously."""
        result = await async_call_with_stale_retry(
            lambda: self._async_v2_request(
                "/midea/open/business/v1/appliance/list",
                {"queryAuth": True},
            )
        )
        if result.get("code") == 0:
            appliances: list[dict[str, Any]] = result.get("data", [])
            return appliances
        raise ApiError(
            f"List appliances failed: code={result.get('code')}, "
            f"msg={result.get('msg')}"
        )

    async def async_query_hex_command(
        self, appliance_code: str, command_hex: str,
    ) -> str:
        """Send a read-only query asynchronously; repeat once after a stale connection."""
        return await async_call_with_stale_retry(
            lambda: self.async_send_hex_command(appliance_code, command_hex)
        )

    async def async_send_hex_command(
        self, appliance_code: str, command_hex: str,
    ) -> str:
        """Send a raw hex command asynchronously without retry."""
        result = await self._async_v2_request(
            "/midea/open/business/v1/appliance/control/hexadecimal",
            {
                "applianceCode": appliance_code,
                "command": command_hex,
            },
        )
        if result.get("code") == 0:
            return str(result.get("data", ""))
        raise ApiError(
            f"Send command failed: code={result.get('code')}, "
            f"msg={result.get('msg')}"
        )

    async def async_create_app_cert(self) -> AppCert:
        """Mint an AWS IoT MQTT client certificate asynchronously."""
        result = await self._async_v1_request(
            "/v1/certificate/create/app/cert",
            {},
            use_iot_key=True,
            include_access_token=True,
        )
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
            f"msg={result.get('msg')}"
        )

"""Dollin cloud HTTP transport (sync ``requests`` for CLI scripts, native ``aiohttp`` for HA).

Protocol request assembly, HMAC signing, password encryption, and response
parsing live in the pure sans-I/O :mod:`.dollin_protocol` module; this module
provides only HTTP execution, stale-connection read retries, and token-file
helpers.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests

from .dollin_protocol import (
    API_BASE as API_BASE,
)
from .dollin_protocol import (
    APP_ID as APP_ID,
)
from .dollin_protocol import (
    APP_KEY as APP_KEY,
)
from .dollin_protocol import (
    APP_SECRET as APP_SECRET,
)
from .dollin_protocol import (
    APP_USER_AGENT as APP_USER_AGENT,
)
from .dollin_protocol import (
    CLIENT_ID as CLIENT_ID,
)
from .dollin_protocol import (
    CLIENT_SECRET as CLIENT_SECRET,
)
from .dollin_protocol import (
    ENCRYPT_KEY as ENCRYPT_KEY,
)
from .dollin_protocol import (
    IOT_KEY as IOT_KEY,
)
from .dollin_protocol import (
    ApiError as ApiError,
)
from .dollin_protocol import (
    AppCert as AppCert,
)
from .dollin_protocol import (
    DollinRequest,
    build_create_app_cert_request,
    build_list_appliances_request,
    build_login_request,
    build_send_hex_request,
    parse_create_app_cert_response,
    parse_list_appliances_response,
    parse_login_response,
    parse_send_hex_response,
)
from .dollin_protocol import (
    build_v1_headers as build_v1_headers,
)
from .dollin_protocol import (
    encrypt_password as encrypt_password,
)
from .dollin_protocol import (
    mask_identifier as mask_identifier,
)
from .dollin_protocol import (
    sign_v1 as sign_v1,
)
from .dollin_protocol import (
    sign_v2 as sign_v2,
)
from .session import (
    AuthError as AuthError,
)
from .session import (
    FileTokenStore,
)

if TYPE_CHECKING:
    import aiohttp

_LOGGER = logging.getLogger(__name__)


def call_with_stale_retry[T](action: Callable[[], T]) -> T:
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


async def async_call_with_stale_retry[T](action: Callable[[], Awaitable[T]]) -> T:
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


class DollinCloudClient:
    """Dollin cloud transport client (login, appliance list, hex RPC, certs)."""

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

    def _get_sync_session(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
            self._owns_session = True
        return self._session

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

    # -- HTTP transport primitives -------------------------------------------

    def _post_sync(self, req: DollinRequest) -> dict[str, Any]:
        response = self._get_sync_session().post(
            req.url, data=req.body, headers=req.headers, timeout=self._timeout,
        )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def _post_async(self, req: DollinRequest) -> dict[str, Any]:
        import aiohttp

        if self._websession is None:
            raise RuntimeError("No aiohttp.ClientSession injected")
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with self._websession.post(
            req.url, data=req.body, headers=req.headers, timeout=timeout,
        ) as response:
            response.raise_for_status()
            result: dict[str, Any] = await response.json(content_type=None)
            return result

    # -- sync transport (used by standalone CLI scripts under scripts/) ------

    def login(
        self, account: str, password: str, *, pre_encrypted: bool = False,
    ) -> dict[str, Any]:
        """Authenticate with the Dollin cloud."""
        req = build_login_request(
            self._api_base, account, password, pre_encrypted=pre_encrypted
        )
        token, data = parse_login_response(self._post_sync(req))
        self._access_token = token
        return data

    def list_appliances(self) -> list[dict[str, Any]]:
        """List all appliances linked to the account."""
        result = call_with_stale_retry(
            lambda: self._post_sync(
                build_list_appliances_request(self._api_base, self._access_token)
            )
        )
        return parse_list_appliances_response(result)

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
        req = build_send_hex_request(
            self._api_base, self._access_token, appliance_code, command_hex
        )
        return parse_send_hex_response(self._post_sync(req))

    def create_app_cert(self) -> AppCert:
        """Mint an app client certificate for the vendor's AWS IoT MQTT broker."""
        req = build_create_app_cert_request(self._api_base, self._access_token)
        return parse_create_app_cert_response(self._post_sync(req))

    # -- native async aiohttp transport (Home Assistant runtime) -------------

    async def async_login(
        self, account: str, password: str, *, pre_encrypted: bool = False,
    ) -> dict[str, Any]:
        """Authenticate with the Dollin cloud asynchronously."""
        req = build_login_request(
            self._api_base, account, password, pre_encrypted=pre_encrypted
        )
        token, data = parse_login_response(await self._post_async(req))
        self._access_token = token
        return data

    async def async_list_appliances(self) -> list[dict[str, Any]]:
        """List all appliances linked to the account asynchronously."""
        result = await async_call_with_stale_retry(
            lambda: self._post_async(
                build_list_appliances_request(self._api_base, self._access_token)
            )
        )
        return parse_list_appliances_response(result)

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
        req = build_send_hex_request(
            self._api_base, self._access_token, appliance_code, command_hex
        )
        return parse_send_hex_response(await self._post_async(req))

    async def async_create_app_cert(self) -> AppCert:
        """Mint an AWS IoT MQTT client certificate asynchronously."""
        req = build_create_app_cert_request(self._api_base, self._access_token)
        return parse_create_app_cert_response(await self._post_async(req))

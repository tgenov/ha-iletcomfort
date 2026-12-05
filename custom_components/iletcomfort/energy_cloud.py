"""Signed client for the vendor energy-statistics service (#277, part of #275).

The iLetComfort app reads its energy history from a separate vendor service
(``/api/apps-oem/...``), not from the Dollin cloud. That service accepts the
Dollin v1 header set, signed with the **app** key, plus the account token in
an ``accessToken`` header.

This module does not import Home Assistant. It uses only the standard library,
``requests`` and the HA-free sibling modules ``cloud``, ``session`` and
``const``, so a development script can load it without Home Assistant.

Structure:

* A pure (sans-I/O) core: :class:`EnergyQuery` and :func:`build_request` make
  the request, :func:`build_headers` signs it, and :func:`parse_envelope`
  examines the response.
* A thin blocking transport, :class:`EnergyCloudClient`. It selects the host,
  sends the request and returns the raw ``data`` value. Run it in an executor,
  as the coordinator does with ``DollinCloudClient``.

The client returns ``data`` unchanged (a dict, a list or ``None``). Parsing it
into energy points is a different module (#276).

Privacy: no log line and no exception text contains the token, the
signature, the serial number or an energy value.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NoReturn

import requests

from . import cloud
from .const import REGION_EU, REGION_US
from .session import AuthError, is_token_rejected_code

if TYPE_CHECKING:
    import aiohttp

_LOGGER = logging.getLogger(__name__)

#: Hosts of the energy service for each account region, in the order to try.
#: Both EU hosts accept an EU token (live probe, 2026-11-29).
ENERGY_HOSTS: Mapping[str, tuple[str, ...]] = {
    REGION_US: ("https://us.ibuildinghvac.com",),
    REGION_EU: ("https://eu.ibuildinghvac.com", "https://hbtapp-prod.mideaibp.com"),
}

API_PREFIX = "/api/apps-oem"
#: Every request body has ``"app": APP_NAME``, as the app sends it.
APP_NAME = "iLetComfort"

#: The app accepts a response only when ``success`` is true and ``errorCode`` is 200.
OK_ERROR_CODE = 200
#: The request had no token.
CODE_TOKEN_EMPTY = 3010
#: The service rejected the request signature.
CODE_SIGNATURE_REJECTED = 3014
#: The host does not accept a token from this account's region.
CODE_WRONG_REGION = 3114016

DEFAULT_TIMEOUT = 15.0
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

#: The signer contract of :func:`cloud.sign_v1`: ``(body, use_iot_key=...) -> (sign, random)``.
Signer = Callable[..., tuple[str, str]]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class EnergyCloudError(Exception):
    """Base class of all energy-service errors.

    ``code`` is the vendor ``errorCode`` when the service sent one. The
    message never contains the server ``errorMsg``, because the server can
    echo the serial number in it.
    """

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class EnergyApiError(EnergyCloudError):
    """The service answered with an error code that has no special meaning."""


class EnergyTokenMissingError(EnergyApiError):
    """``3010``: the service did not receive a token.

    The client never sends an empty token, so this code means a malformed
    request. It is not an auth error: a new login does not repair it.
    """


class EnergySignatureError(EnergyApiError):
    """``3014``: the service rejected the request signature."""


class EnergyRegionError(EnergyApiError):
    """``3114016``: no host of the region accepts the token."""


class EnergyAuthError(AuthError, EnergyCloudError):
    """The token is missing or rejected (``14005``/``12001``).

    It is a :class:`session.AuthError`, so the re-auth path of the session
    manager logs in again and repeats the call once. The service sends
    ``14005`` for a token that another login replaced (#265). A bogus token
    gives ``errorCode 500`` (an :class:`EnergyApiError`, which must not start
    a login).
    """


class EnergyResponseError(EnergyCloudError):
    """The response is not a valid envelope (HTTP status, size, JSON or shape)."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class EnergyTransportError(EnergyCloudError):
    """The request did not get a complete response (network or timeout)."""


# ---------------------------------------------------------------------------
# Requests (pure)
# ---------------------------------------------------------------------------

class EnergyEndpoint(StrEnum):
    """The energy-service calls that the iLetComfort app makes."""

    ENERGY_LATEST = "getEnergyLatest"
    TOTAL_DETAIL = "getTotalDetail"
    SUMMARY_DETAIL = "getSummaryDetail"
    HOUR_INFO_LIST = "getHourInfoList"
    ALL_INFO_LIST = "getAllInfoList"
    START_DATE_FOR_SN = "getStartDateForSn"

    @property
    def path(self) -> str:
        """Return the URL path of the endpoint."""
        if self is EnergyEndpoint.START_DATE_FOR_SN:
            return f"{API_PREFIX}/energyStatistics/check/{self.value}"
        return f"{API_PREFIX}/v3/energy/{self.value}"


class EnergyPeriod(StrEnum):
    """The ``type`` value of ``getAllInfoList``."""

    DAY = "DAY"
    WEEK = "WEEK"
    MONTH = "MONTH"
    YEAR = "YEAR"


def _is_plain_date(value: object) -> bool:
    # datetime is a subclass of date; a time part has no meaning here.
    return isinstance(value, date) and not isinstance(value, datetime)


@dataclass(frozen=True)
class EnergyQuery:
    """One validated energy-service call. Use the class-method constructors.

    ``sn`` is the full serial number. It is kept out of ``repr``.
    """

    endpoint: EnergyEndpoint
    sn: str = field(repr=False)
    day: date | None = None
    period: EnergyPeriod | None = None
    start: date | None = None
    end: date | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.endpoint, EnergyEndpoint):
            raise ValueError("endpoint must be an EnergyEndpoint")
        if not isinstance(self.sn, str) or not self.sn.strip():
            raise ValueError("sn must be a non-empty string")
        if self.endpoint is EnergyEndpoint.HOUR_INFO_LIST:
            if not _is_plain_date(self.day):
                raise ValueError("getHourInfoList needs day as a datetime.date")
        elif self.day is not None:
            raise ValueError(f"{self.endpoint.value} takes no day")
        if self.endpoint is EnergyEndpoint.ALL_INFO_LIST:
            if not isinstance(self.period, EnergyPeriod):
                raise ValueError("getAllInfoList needs period as an EnergyPeriod")
            if not _is_plain_date(self.start) or not _is_plain_date(self.end):
                raise ValueError("getAllInfoList needs start and end as datetime.date")
            assert self.start is not None and self.end is not None  # for mypy
            if self.start > self.end:
                raise ValueError("getAllInfoList start is after end")
        elif self.period is not None or self.start is not None or self.end is not None:
            raise ValueError(f"{self.endpoint.value} takes no period, start or end")

    @classmethod
    def energy_latest(cls, sn: str) -> EnergyQuery:
        return cls(EnergyEndpoint.ENERGY_LATEST, sn)

    @classmethod
    def total_detail(cls, sn: str) -> EnergyQuery:
        return cls(EnergyEndpoint.TOTAL_DETAIL, sn)

    @classmethod
    def summary_detail(cls, sn: str) -> EnergyQuery:
        return cls(EnergyEndpoint.SUMMARY_DETAIL, sn)

    @classmethod
    def hour_info(cls, sn: str, day: date) -> EnergyQuery:
        return cls(EnergyEndpoint.HOUR_INFO_LIST, sn, day=day)

    @classmethod
    def all_info(
        cls, sn: str, period: EnergyPeriod, start: date, end: date,
    ) -> EnergyQuery:
        return cls(EnergyEndpoint.ALL_INFO_LIST, sn, period=period, start=start, end=end)

    @classmethod
    def start_date(cls, sn: str) -> EnergyQuery:
        return cls(EnergyEndpoint.START_DATE_FOR_SN, sn)

    def body(self) -> dict[str, str]:
        """Return the request body, with the keys in the order that the app uses."""
        fields: dict[str, str] = {"sn": self.sn}
        if self.day is not None:
            fields["day"] = self.day.isoformat()
        if self.period is not None and self.start is not None and self.end is not None:
            fields["type"] = self.period.value
            fields["startTime"] = self.start.isoformat()
            fields["endTime"] = self.end.isoformat()
        if self.endpoint is EnergyEndpoint.START_DATE_FOR_SN:
            fields["nid"] = self.sn
        fields["app"] = APP_NAME
        return fields


def build_request(query: EnergyQuery) -> tuple[str, str]:
    """Return ``(path, body_text)``. Sign and send exactly ``body_text``."""
    return query.endpoint.path, json.dumps(query.body(), separators=(",", ":"))


def build_headers(
    body_text: str,
    token: str,
    *,
    signer: Signer | None = None,
    now: float | None = None,
    rand: float | None = None,
) -> dict[str, str]:
    """Return the signed request headers for ``body_text``.

    This is the ``DollinCloudClient._v1_request`` header set, signed with the
    app key (not the iot key), plus ``accessToken``, ``Content-Type`` and
    ``User-Agent``. ``signer`` defaults to :func:`cloud.sign_v1`, looked up
    at call time. ``now`` and ``rand`` set the clock and random value for
    tests.
    """
    sign = signer if signer is not None else cloud.sign_v1
    signature, random_value = sign(body_text, use_iot_key=False)
    headers = cloud.build_v1_headers(signature, random_value, now=now, rand=rand)
    headers["accessToken"] = token
    headers["Content-Type"] = "application/json"
    headers["User-Agent"] = cloud.APP_USER_AGENT
    return headers


# ---------------------------------------------------------------------------
# Responses (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EnergyResponse:
    """A good envelope. ``data`` is the raw value; it can be ``None``.

    ``data`` holds energy values, so it is kept out of ``repr``.
    """

    data: Any = field(repr=False)


def _error_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _raise_for_code(code: int) -> NoReturn:
    if is_token_rejected_code(code):
        raise EnergyAuthError(
            f"Energy service rejected the access token (code={code})", code=code,
        )
    if code == CODE_SIGNATURE_REJECTED:
        raise EnergySignatureError(
            f"Energy service rejected the request signature (code={code})", code=code,
        )
    if code == CODE_TOKEN_EMPTY:
        raise EnergyTokenMissingError(
            f"Energy service received no access token (code={code})", code=code,
        )
    if code == CODE_WRONG_REGION:
        raise EnergyRegionError(
            f"Energy host does not accept a token from this region (code={code})",
            code=code,
        )
    raise EnergyApiError(f"Energy service error (code={code})", code=code)


def parse_envelope(
    status: int, body: bytes, *, max_bytes: int = MAX_RESPONSE_BYTES,
) -> EnergyResponse:
    """Return the ``data`` of a good envelope, or raise an :class:`EnergyCloudError`.

    A good envelope has ``success`` true and ``errorCode`` 200. ``data`` can
    be ``None`` (the unit has no statistics); that is not an error.
    """
    if not 200 <= status < 300:
        raise EnergyResponseError(
            f"Energy service returned HTTP {status}", http_status=status,
        )
    if len(body) > max_bytes:
        raise EnergyResponseError("Energy service response is too large", http_status=status)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise EnergyResponseError(
            "Energy service response is not JSON", http_status=status,
        ) from None
    if not isinstance(payload, dict):
        raise EnergyResponseError(
            "Energy service response is not an envelope", http_status=status,
        )
    code = _error_code(payload.get("errorCode"))
    if code is None:
        raise EnergyResponseError(
            "Energy service response has no valid errorCode", http_status=status,
        )
    success = payload.get("success")
    if not isinstance(success, bool):
        raise EnergyResponseError(
            "Energy service response has no valid success flag", http_status=status,
        )
    if success and code == OK_ERROR_CODE:
        return EnergyResponse(data=payload.get("data"))
    _raise_for_code(code)


def energy_hosts(region: str) -> tuple[str, ...]:
    """Return the energy hosts of ``region`` in the order to try."""
    try:
        return ENERGY_HOSTS[region]
    except KeyError:
        raise ValueError(f"No energy hosts for region {region!r}") from None


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

#: Errors after which the client tries the next host. A read-only POST is
#: safe to send again. The same errors can occur when the client reads the
#: streamed body; a cut chunked body is a ``ChunkedEncodingError``.
_FALLBACK_TRANSPORT_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


class EnergyCloudClient:
    """Blocking client for the energy service. Run its calls in an executor.

    ``token_provider`` returns the current account token. The client calls it
    for each request, so a token from a new login is used at once.

    Host selection: the client tries the region hosts in order. It moves to
    the next host only on ``3114016`` or on a connection error or timeout.
    It keeps the host that worked and tries it first the next time. Each
    call makes at most one pass over the hosts.
    """

    def __init__(
        self,
        session: requests.Session | None,
        region: str,
        token_provider: Callable[[], str | None],
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        websession: aiohttp.ClientSession | None = None,
    ) -> None:
        self._hosts = energy_hosts(region)
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self._websession = websession
        self._owns_session = session is None and websession is None
        self._session: requests.Session | None = (
            session
            if session is not None
            else (None if websession is not None else requests.Session())
        )
        self._token_provider = token_provider
        self._timeout = float(timeout)
        self._max_bytes = max_response_bytes
        self._active_host: str | None = None

    def _get_sync_session(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
            self._owns_session = True
        return self._session

    @property
    def uses_async_transport(self) -> bool:
        """Return True when an injected ``aiohttp.ClientSession`` is active."""
        return self._websession is not None

    @property
    def hosts(self) -> tuple[str, ...]:
        """Return the hosts of the region, in the configured order."""
        return self._hosts

    @property
    def active_host(self) -> str | None:
        """Return the host of the last good response, or ``None``."""
        return self._active_host

    def close(self) -> None:
        """Close the HTTP session if the client made it."""
        if self._owns_session and self._session is not None:
            self._session.close()

    # -- typed calls ---------------------------------------------------------

    def get_energy_latest(self, sn: str) -> Any:
        return self.fetch(EnergyQuery.energy_latest(sn)).data

    def get_total_detail(self, sn: str) -> Any:
        return self.fetch(EnergyQuery.total_detail(sn)).data

    def get_summary_detail(self, sn: str) -> Any:
        return self.fetch(EnergyQuery.summary_detail(sn)).data

    def get_hour_info_list(self, sn: str, day: date) -> Any:
        return self.fetch(EnergyQuery.hour_info(sn, day)).data

    def get_all_info_list(
        self, sn: str, period: EnergyPeriod, start: date, end: date,
    ) -> Any:
        return self.fetch(EnergyQuery.all_info(sn, period, start, end)).data

    def get_start_date(self, sn: str) -> Any:
        return self.fetch(EnergyQuery.start_date(sn)).data

    # -- core ----------------------------------------------------------------

    def _host_order(self) -> list[str]:
        if self._active_host is None:
            return list(self._hosts)
        return [self._active_host, *(h for h in self._hosts if h != self._active_host)]

    def fetch(self, query: EnergyQuery) -> EnergyResponse:
        """Send ``query`` and return the good envelope.

        Raises an :class:`EnergyCloudError` subclass. :class:`EnergyAuthError`
        is also a :class:`session.AuthError`.
        """
        path, body_text = build_request(query)
        name = query.endpoint.value
        last_transport: EnergyTransportError | None = None
        hosts = self._host_order()
        for host in hosts:
            try:
                response = self._post_once(host, path, body_text, name)
            except EnergyRegionError:
                _LOGGER.debug(
                    "Energy host %s does not accept this region's token for %s",
                    host, name,
                )
                continue
            except _RetryableTransportError as err:
                last_transport = err.error
                _LOGGER.debug("Energy host %s is not reachable for %s", host, name)
                continue
            if self._active_host != host:
                _LOGGER.debug("Energy host %s selected", host)
            self._active_host = host
            return response
        if last_transport is not None:
            raise last_transport
        raise EnergyRegionError(
            "No energy host of this region accepts the token "
            f"(code={CODE_WRONG_REGION})",
            code=CODE_WRONG_REGION,
        )

    def _post_once(self, host: str, path: str, body_text: str, name: str) -> EnergyResponse:
        token = self._token_provider()
        if not token:
            raise EnergyAuthError("No access token for the energy service")
        headers = build_headers(body_text, token)
        _LOGGER.debug("Energy request %s to %s", name, host)
        try:
            response = self._get_sync_session().post(
                host + path,
                data=body_text.encode("utf-8"),
                headers=headers,
                timeout=self._timeout,
                # requests sends custom headers (the token) to a redirect target.
                allow_redirects=False,
                stream=True,
            )
        # The text of a requests exception can contain the URL or data from
        # the server, so the chain is cut (``from None``) and only the class
        # name is kept.
        except _FALLBACK_TRANSPORT_ERRORS as err:
            raise _RetryableTransportError(
                EnergyTransportError(f"Energy request failed: {type(err).__name__}")
            ) from None
        except requests.RequestException as err:
            raise EnergyTransportError(
                f"Energy request failed: {type(err).__name__}"
            ) from None
        try:
            status = int(response.status_code)
            body = _read_capped(response, self._max_bytes, status)
        finally:
            response.close()
        result = parse_envelope(status, body, max_bytes=self._max_bytes)
        _LOGGER.debug("Energy response %s from %s: ok", name, host)
        return result

    # -- native async aiohttp transport (injected websession) ----------------

    async def async_get_energy_latest(self, sn: str) -> Any:
        return (await self.async_fetch(EnergyQuery.energy_latest(sn))).data

    async def async_get_hour_info_list(self, sn: str, day: date) -> Any:
        return (await self.async_fetch(EnergyQuery.hour_info(sn, day))).data

    async def async_get_start_date(self, sn: str) -> Any:
        return (await self.async_fetch(EnergyQuery.start_date(sn))).data

    async def async_fetch(self, query: EnergyQuery) -> EnergyResponse:
        """Async counterpart to :meth:`fetch` over the injected ``aiohttp`` session."""
        path, body_text = build_request(query)
        name = query.endpoint.value
        last_transport: EnergyTransportError | None = None
        hosts = self._host_order()
        for host in hosts:
            try:
                response = await self._async_post_once(host, path, body_text, name)
            except EnergyRegionError:
                _LOGGER.debug(
                    "Energy host %s does not accept this region's token for %s",
                    host, name,
                )
                continue
            except _RetryableTransportError as err:
                last_transport = err.error
                _LOGGER.debug("Energy host %s is not reachable for %s", host, name)
                continue
            if self._active_host != host:
                _LOGGER.debug("Energy host %s selected", host)
            self._active_host = host
            return response
        if last_transport is not None:
            raise last_transport
        raise EnergyRegionError(
            "No energy host of this region accepts the token "
            f"(code={CODE_WRONG_REGION})",
            code=CODE_WRONG_REGION,
        )

    async def _async_post_once(
        self, host: str, path: str, body_text: str, name: str
    ) -> EnergyResponse:
        import aiohttp

        if self._websession is None:
            raise RuntimeError("No aiohttp.ClientSession injected")
        token = self._token_provider()
        if not token:
            raise EnergyAuthError("No access token for the energy service")
        headers = build_headers(body_text, token)
        _LOGGER.debug("Energy request %s to %s", name, host)
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        try:
            async with self._websession.post(
                host + path,
                data=body_text.encode("utf-8"),
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            ) as response:
                status = int(response.status)
                length = _content_length(response.headers.get("Content-Length"))
                if length is not None and length > self._max_bytes:
                    raise EnergyResponseError(
                        "Energy service response is too large", http_status=status
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.content.iter_chunked(_READ_CHUNK_BYTES):
                    total += len(chunk)
                    if total > self._max_bytes:
                        raise EnergyResponseError(
                            "Energy service response is too large",
                            http_status=status,
                        )
                    chunks.append(chunk)
                body = b"".join(chunks)
        except (EnergyCloudError, _RetryableTransportError):
            raise
        except (
            aiohttp.ClientConnectionError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ClientPayloadError,
            TimeoutError,
        ) as err:
            raise _RetryableTransportError(
                EnergyTransportError(f"Energy request failed: {type(err).__name__}")
            ) from None
        except aiohttp.ClientError as err:
            raise EnergyTransportError(
                f"Energy request failed: {type(err).__name__}"
            ) from None
        result = parse_envelope(status, body, max_bytes=self._max_bytes)
        _LOGGER.debug("Energy response %s from %s: ok", name, host)
        return result


class _RetryableTransportError(Exception):
    """Internal: a connection error or timeout (also while reading the body).

    The client then tries the next host.
    """

    def __init__(self, error: EnergyTransportError) -> None:
        super().__init__(str(error))
        self.error = error


def _read_capped(response: requests.Response, max_bytes: int, status: int) -> bytes:
    """Read at most ``max_bytes`` of a streamed body, or raise."""
    length = _content_length(response.headers.get("Content-Length"))
    if length is not None and length > max_bytes:
        raise EnergyResponseError("Energy service response is too large", http_status=status)
    chunks: list[bytes] = []
    total = 0
    try:
        iterator: Iterator[bytes] = response.iter_content(chunk_size=_READ_CHUNK_BYTES)
        for chunk in iterator:
            total += len(chunk)
            if total > max_bytes:
                raise EnergyResponseError(
                    "Energy service response is too large", http_status=status,
                )
            chunks.append(chunk)
    except _FALLBACK_TRANSPORT_ERRORS as err:
        raise _RetryableTransportError(
            EnergyTransportError(f"Energy response read failed: {type(err).__name__}")
        ) from None
    except requests.RequestException as err:
        raise EnergyTransportError(
            f"Energy response read failed: {type(err).__name__}"
        ) from None
    return b"".join(chunks)


def _content_length(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


__all__ = [
    "API_PREFIX",
    "APP_NAME",
    "CODE_SIGNATURE_REJECTED",
    "CODE_TOKEN_EMPTY",
    "CODE_WRONG_REGION",
    "DEFAULT_TIMEOUT",
    "ENERGY_HOSTS",
    "MAX_RESPONSE_BYTES",
    "OK_ERROR_CODE",
    "EnergyApiError",
    "EnergyAuthError",
    "EnergyCloudClient",
    "EnergyCloudError",
    "EnergyEndpoint",
    "EnergyPeriod",
    "EnergyQuery",
    "EnergyRegionError",
    "EnergyResponse",
    "EnergyResponseError",
    "EnergySignatureError",
    "EnergyTokenMissingError",
    "EnergyTransportError",
    "build_headers",
    "build_request",
    "energy_hosts",
    "parse_envelope",
]

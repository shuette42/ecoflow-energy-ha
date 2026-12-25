"""EcoFlow IoT Developer API client (async).

Provides MQTT credentials via /iot-open/sign/certification
and device listing via /iot-open/sign/device/list.
Uses aiohttp for async HTTP - HA provides the ClientSession.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import random
import time
from collections.abc import Callable
from typing import Any, NamedTuple

import aiohttp

from .const import (
    IOT_API_BASE,
    IOT_API_BASES,
    IOT_CERT_PATH,
    IOT_DEVICE_LIST_PATH,
    IOT_MIN_FETCH_INTERVAL_S,
)

_LOGGER = logging.getLogger(__name__)

_Credentials = dict[str, Any]


async def read_answer(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    """Return the body of an answer that judged the request, else ValueError.

    One rule for the key service, the app sign-in and the app certificate:
    only an answer that judged the credentials is a refusal. HTTP 401 is one
    and comes back as ``{"code": "401"}``, whatever its body. A 429, a 5xx, a
    body that is not a JSON object and the transient code 8521 ("signature is
    wrong", sent now and then to a correct request) judged nothing: they raise
    ValueError, which the callers treat like a timeout. A body that cannot be
    read raises a ``ClientError`` or ``ValueError`` of its own (an HTML 403 from
    a proxy is one), and counts the same.
    """
    if resp.status == 401:
        return {"code": "401"}
    if resp.status == 429 or resp.status >= 500:
        raise ValueError(f"HTTP {resp.status}")
    body = await resp.json()
    if not isinstance(body, dict):
        raise ValueError("answer is not a JSON object")
    if str(body.get("code")) == "8521":
        raise ValueError("code=8521")
    return body


class IoTApiClient:
    """IoT Developer API - HMAC-SHA256 signed async client.

    Uses /iot-open/sign/certification to fetch MQTT credentials.
    Memory cache with rate-limit guard (max 1 fetch / 60 s).
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        access_key: str,
        secret_key: str,
        base_url: str = IOT_API_BASE,
        *,
        log_failures: bool = True,
    ) -> None:
        self._session = session
        self._log_failures = log_failures
        self._access_key = access_key
        self._secret_key = secret_key
        self._base_url = base_url.rstrip("/")

        self._cached: _Credentials | None = None
        self._last_fetch_ts: float | None = None
        self._failing_class: str | None = None
        self._unreachable: bool = False

    @property
    def unreachable(self) -> bool:
        """True when the last fetch got no usable answer from EcoFlow.

        Only a refusal is an answer that judged the key: HTTP 401, or an error
        code other than 0 and 8521. No usable answer means it was not judged:
        a timeout, a lost connection, a 429 or 5xx, an unreadable or wrongly
        shaped body (an HTML 403 from a proxy included), code 8521, or an
        answer without account and password.
        """
        return self._unreachable

    async def get_mqtt_credentials(self) -> _Credentials | None:
        """Return cached credentials or fetch on-demand.

        Returns:
            dict with certificateAccount, certificatePassword,
            url, port, protocol - or None on error.
        """
        if self._cached is not None:
            return self._cached
        return await self._fetch()

    async def refresh_credentials(self) -> _Credentials | None:
        """Force a new fetch (e.g. after AUTH error rc=5).

        Bypasses the rate-limit guard - forced refreshes only happen on
        auth failure or age-based rotation, both rare. The previous cache
        is kept until a fetch succeeds, so a failed refresh does not
        destroy working credentials.
        """
        return await self._fetch(force=True)

    async def get_device_list(self) -> list | None:
        """Fetch the list of bound devices.

        Returns:
            list of device dicts or None on error.
        """
        url = f"{self._base_url}{IOT_DEVICE_LIST_PATH}"
        headers = self._make_signed_headers()
        try:
            async with self._session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                resp.raise_for_status()
                body = await resp.json()
                data = body.get("data")
                if data is None:
                    _LOGGER.warning(
                        "IoT API device list: empty response - code=%s",
                        body.get("code"),
                    )
                    return None
                # data == [] is a legitimate account with no bound devices
                return data
        except (aiohttp.ClientError, TimeoutError) as exc:
            _LOGGER.warning("IoT API device list failed - %s", exc)
            return None

    @staticmethod
    def sign(params: dict[str, str], secret_key: str) -> str:
        """HMAC-SHA256 signature over alphabetically sorted parameters."""
        sorted_params = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        return hmac.new(
            secret_key.encode(),
            sorted_params.encode(),
            hashlib.sha256,
        ).hexdigest()

    def _make_signed_headers(self) -> dict[str, str]:
        """Build signed request headers."""
        nonce = str(random.randint(100000, 999999))
        timestamp = str(int(time.time() * 1000))
        params = {
            "accessKey": self._access_key,
            "nonce": nonce,
            "timestamp": timestamp,
        }
        sig = self.sign(params, self._secret_key)
        return {
            "accessKey": self._access_key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": sig,
        }

    async def _fetch(self, force: bool = False) -> _Credentials | None:
        """Fetch credentials from the API (with rate-limit guard).

        ``force=True`` bypasses the rate-limit guard (forced refresh after
        an auth failure must not be answered from the stale cache).
        """
        now = time.monotonic()
        if (
            not force
            and self._last_fetch_ts is not None
            and (now - self._last_fetch_ts) < IOT_MIN_FETCH_INTERVAL_S
        ):
            _LOGGER.debug(
                "IoT API: rate-limited - next fetch in %.0f s",
                IOT_MIN_FETCH_INTERVAL_S - (now - self._last_fetch_ts),
            )
            return self._cached

        if not self._access_key or not self._secret_key:
            _LOGGER.warning("IoT API: access_key / secret_key not set")
            return None

        self._last_fetch_ts = now
        headers = self._make_signed_headers()
        url = f"{self._base_url}{IOT_CERT_PATH}"

        self._unreachable = False
        try:
            async with self._session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                body = await read_answer(resp)
                code = body.get("code")
                if code is not None and str(code) != "0":
                    self._warn_once(
                        "refused", "IoT API: credentials refused - code=%s", code
                    )
                    return None
                data = body.get("data")
                if (
                    not isinstance(data, dict)
                    or not data.get("certificateAccount")
                    or not data.get("certificatePassword")
                ):
                    # Nothing is cached from an answer the broker could not
                    # use: the next fetch asks again.
                    raise ValueError("answer without credentials")
                self._failing_class = None
                self._cached = data
                _LOGGER.debug(
                    "IoT API: credentials obtained (account=%s..., keys=%s)",
                    str(data.get("certificateAccount", ""))[:6],
                    sorted(data.keys()) if isinstance(data, dict) else "n/a",
                )
                return data
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            self._unreachable = True
            self._warn_once("unreachable", "IoT API: fetch failed - %s", exc)
            return None

    def _warn_once(self, failure: str, msg: str, *args: object) -> None:
        """Warn on the first failure of a class, debug on every repeat.

        A Standard Mode poll retries the credential fetch about once a minute
        while the first attempt at setup is missing; the same line every
        minute would only be noise. A refusal that turns into an unreachable
        server (or the other way round) is a different outage and is warned
        once again. A success clears the class.

        A client built with ``log_failures=False`` (a host probe) logs every
        failure at DEBUG: its caller decides what the user sees.
        """
        if not self._log_failures:
            self._failing_class = failure
            _LOGGER.debug(msg, *args)
            return
        if self._failing_class == failure:
            _LOGGER.debug(msg, *args)
            return
        self._failing_class = failure
        _LOGGER.warning(msg, *args)


class IoTApiResolution(NamedTuple):
    """Outcome of finding the Developer API host that holds a key pair."""

    client: IoTApiClient  # bound to the host that answered, else the last one tried
    credentials: _Credentials | None
    base_url: str  # the host `client` is bound to
    unreachable: bool  # no credentials and at least one host gave no usable answer


async def resolve_iot_api(
    session: aiohttp.ClientSession,
    access_key: str,
    secret_key: str,
    *,
    client_cls: Callable[..., IoTApiClient] = IoTApiClient,
) -> IoTApiResolution:
    """Find the Developer API host that accepts a key pair.

    Tries every host in ``IOT_API_BASES`` in order and stops at the first one
    that hands out MQTT credentials, so a European key costs one request. A
    refusal from one host proves nothing while another host stayed silent:
    ``unreachable`` is True when no host accepted and at least one gave no
    usable answer. Nothing is caught here, exceptions reach the caller.
    """
    if not access_key or not secret_key:
        client = client_cls(
            session,
            access_key,
            secret_key,
            base_url=IOT_API_BASE,
            log_failures=False,
        )
        return IoTApiResolution(client, None, IOT_API_BASE, False)

    unreachable_hosts: list[str] = []
    for base_url in IOT_API_BASES:
        client = client_cls(
            session,
            access_key,
            secret_key,
            base_url=base_url,
            log_failures=False,
        )
        creds = await client.get_mqtt_credentials()
        if creds is not None:
            if base_url != IOT_API_BASE:
                _LOGGER.debug("IoT API: Developer keys accepted by %s", base_url)
            return IoTApiResolution(client, creds, base_url, False)
        # Identity, not truthiness: only a real True counts as no answer.
        no_answer = client.unreachable is True
        if no_answer:
            unreachable_hosts.append(base_url)
        _LOGGER.debug(
            "IoT API: %s gave no credentials (%s)",
            base_url,
            "no answer" if no_answer else "refused",
        )

    hosts = ", ".join(IOT_API_BASES)
    unreachable = bool(unreachable_hosts)
    if unreachable:
        if len(unreachable_hosts) == len(IOT_API_BASES):
            _LOGGER.warning(
                "IoT API: no EcoFlow Developer API host answered (%s)", hosts
            )
        else:
            _LOGGER.warning(
                "IoT API: could not complete Developer API key check,"
                " no answer from %s",
                ", ".join(unreachable_hosts),
            )
    else:
        _LOGGER.warning(
            "IoT API: Developer API keys refused by every EcoFlow host (%s)", hosts
        )
    return IoTApiResolution(client, None, base_url, unreachable)

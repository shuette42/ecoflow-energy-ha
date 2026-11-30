"""Enhanced Mode authentication - login + optional AES-CFB credential decryption.

Primary path: IoT Developer API provides MQTT credentials directly.
Fallback path: Portal login → JWT → AES-encrypted credentials → decrypt.

The login is always needed to obtain the userId for WSS ClientID generation.
Tries multiple API base URLs (EU + global) for resilience.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:
    from cryptography.hazmat.decrepit.ciphers.modes import CFB
except ImportError:  # cryptography < 43.0
    from cryptography.hazmat.primitives.ciphers.modes import CFB

from .const import IOT_API_BASE

_LOGGER = logging.getLogger(__name__)

_AUTH_LOGIN_PATH = "/auth/login"
_ENHANCED_CERT_PATH = "/iot-auth/enterprise-development/user/certification"
# Constant IV extracted from EcoFlow Portal JS bundle (module 78829)
_AES_IV = b"ojsajkqjwk1w2dfg"

# EcoFlow has regional API endpoints - try EU first, then global fallback
_AUTH_BASE_URLS = [
    IOT_API_BASE,  # https://api-e.ecoflow.com (EU)
    "https://api.ecoflow.com",  # global fallback
]


class EnhancedAuthUnreachable(Exception):
    """No EcoFlow endpoint answered at all (DNS, connection or timeout).

    Distinct from a refusal: the credentials were never judged, so the caller
    retries later instead of asking the user to sign in again (#531).
    """


@dataclass
class SignInBudget:
    """Refused sign-in answers allowed before no further password is sent.

    Counted per answered request, not per ``enhanced_login`` call: one call
    can post the password to every regional endpoint. Only a successful
    sign-in resets the count; an unanswered request leaves it untouched.
    """

    limit: int
    refusals: int = 0

    @property
    def exhausted(self) -> bool:
        """True once no further password may be sent."""
        return self.refusals >= self.limit


def _describe(exc: Exception) -> str:
    """Name the exception type too: a timeout has an empty message."""
    return f"{type(exc).__name__}: {exc}".rstrip(": ")


async def enhanced_login(
    session: aiohttp.ClientSession,
    email: str,
    password: str,
    *,
    raise_if_unreachable: bool = False,
    budget: SignInBudget | None = None,
    log_failures: bool = True,
) -> dict[str, Any] | None:
    """Login to EcoFlow and return JWT token + userId.

    Tries multiple API base URLs for resilience. With ``budget`` no password
    is posted once the budget is exhausted. ``log_failures=False`` keeps a
    failure at debug level, for callers the user cannot act on.

    Returns:
        dict with ``token``, ``user_id`` and ``base_url`` (the host that
        accepted the login), or None when the servers refused the login.

    Raises:
        EnhancedAuthUnreachable: only with ``raise_if_unreachable`` and only
            when no endpoint answered at all.
    """
    payload = {
        "email": email,
        "password": base64.b64encode(password.encode()).decode(),
        "scene": "IOT_APP",
        "userType": "ECOFLOW",
    }

    last_error = ""
    answered = False
    for base_url in _AUTH_BASE_URLS:
        if budget is not None and budget.exhausted:
            break
        url = f"{base_url.rstrip('/')}{_AUTH_LOGIN_PATH}"
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.post(url, json=payload, timeout=timeout) as resp:
                body = await resp.json()
                answered = True
                if str(body.get("code")) != "0":
                    last_error = f"code={body.get('code')} msg={body.get('message')}"
                    if budget is not None:
                        budget.refusals += 1
                    _LOGGER.debug("Login attempt %s: %s", base_url, last_error)
                    continue
                data = body.get("data", {})
                token = data.get("token", "")
                user = data.get("user", {})
                user_id = str(user.get("userId", ""))
                if not token or not user_id:
                    last_error = "missing token or userId in response"
                    _LOGGER.debug("Login attempt %s: %s", base_url, last_error)
                    continue
                _LOGGER.debug("Enhanced login OK via %s", base_url)
                if budget is not None:
                    budget.refusals = 0
                return {"token": token, "user_id": user_id, "base_url": base_url}
        except (aiohttp.ClientError, TimeoutError) as exc:
            last_error = _describe(exc)
            _LOGGER.debug("Login attempt %s failed: %s", base_url, last_error)
            continue

    if raise_if_unreachable and not answered:
        raise EnhancedAuthUnreachable(last_error)
    log_failure = _LOGGER.warning if log_failures else _LOGGER.debug
    log_failure("Enhanced login failed on all endpoints: %s", last_error)
    return None


async def get_enhanced_credentials(
    session: aiohttp.ClientSession,
    token: str,
    base_url: str = IOT_API_BASE,
    *,
    raise_if_unreachable: bool = False,
    log_failures: bool = True,
) -> dict[str, Any] | None:
    """Fetch and decrypt Enhanced Mode MQTT credentials (Portal path).

    This is a fallback - the primary path uses IoT Developer API credentials.

    Returns:
        dict with ``certificateAccount``, ``certificatePassword``, etc.

    Raises:
        EnhancedAuthUnreachable: only with ``raise_if_unreachable`` and only
            when the endpoint did not answer at all.
    """
    url = f"{base_url.rstrip('/')}{_ENHANCED_CERT_PATH}"
    headers = {"Authorization": f"Bearer {token}"}
    log_failure = _LOGGER.warning if log_failures else _LOGGER.debug
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            body = await resp.json()
            if str(body.get("code")) != "0":
                log_failure(
                    "Enhanced certification failed: code=%s msg=%s",
                    body.get("code"),
                    body.get("message"),
                )
                return None
            encrypted_data = body.get("data")
            if not encrypted_data or not isinstance(encrypted_data, str):
                log_failure("Enhanced certification: empty or invalid response")
                return None
            return _decrypt_certification(token, encrypted_data, log_failures)
    except (aiohttp.ClientError, TimeoutError) as exc:
        if raise_if_unreachable:
            raise EnhancedAuthUnreachable(_describe(exc)) from exc
        log_failure("Enhanced certification request failed: %s", _describe(exc))
        return None


def _decrypt_certification(
    token: str, encrypted_data: str, log_failures: bool = True
) -> dict[str, Any] | None:
    """Decrypt AES-CFB encrypted certification data.

    Algorithm (from EcoFlow Portal JS, module 78829):
      key = SHA256(JWT_token)           -> 32-byte AES key
      iv  = b"ojsajkqjwk1w2dfg"        -> constant 16-byte IV
      cipher = AES-CFB128              (cryptography.modes.CFB = 128-bit segments)
      plaintext = decrypt(base64_decode(encrypted_data))
      remove PKCS7 padding
      parse as JSON
    """
    try:
        key = hashlib.sha256(token.encode()).digest()
        cipher = Cipher(algorithms.AES(key), CFB(_AES_IV))
        decryptor = cipher.decryptor()
        plaintext = (
            decryptor.update(base64.b64decode(encrypted_data)) + decryptor.finalize()
        )

        # Remove PKCS7 padding (validate all padding bytes)
        if plaintext:
            pad_len = plaintext[-1]
            if 0 < pad_len <= 16 and all(b == pad_len for b in plaintext[-pad_len:]):
                plaintext = plaintext[:-pad_len]

        return json.loads(plaintext)
    except (ValueError, json.JSONDecodeError) as exc:
        log_failure = _LOGGER.warning if log_failures else _LOGGER.debug
        log_failure("Enhanced certification decryption failed: %s", exc)
        return None


_DEVICE_LIST_PATH = "/iot-service/user/device"


async def get_app_device_list(
    session: aiohttp.ClientSession,
    token: str,
    base_url: str = IOT_API_BASE,
) -> list[dict] | None:
    """Fetch device list using app-auth Bearer token (no Developer Keys needed).

    Uses /iot-service/user/device which returns ALL devices bound to the
    user's EcoFlow account, regardless of IoT Developer API key binding.

    Tries multiple API base URLs for resilience (same pattern as enhanced_login).

    Returns:
        list of dicts with sn, device_name, product_type, online, or None on failure.
    """
    last_error = ""
    for try_url in _AUTH_BASE_URLS:
        url = f"{try_url.rstrip('/')}{_DEVICE_LIST_PATH}"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                body = await resp.json()
                if str(body.get("code")) != "0":
                    last_error = f"code={body.get('code')} msg={body.get('message')}"
                    _LOGGER.debug("Device list attempt %s: %s", try_url, last_error)
                    continue
                data = body.get("data", {})
                return _normalize_device_list(data)
        except (aiohttp.ClientError, TimeoutError) as exc:
            last_error = str(exc)
            _LOGGER.debug("Device list attempt %s failed: %s", try_url, exc)
            continue

    _LOGGER.warning("Device list fetch failed on all endpoints: %s", last_error)
    return None


def _normalize_device_list(data: dict) -> list[dict]:
    """Normalize the nested bound/share device dict into a flat list.

    Delegates to app_api._parse_device_response for robust parsing
    (handles both dict and list formats, deduplicates, classifies devices).
    """
    # Lazy import to avoid circular dependency (app_api imports enhanced_auth)
    from .app_api import _parse_device_response  # noqa: C0415

    return _parse_device_response(data)

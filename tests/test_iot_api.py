"""Tests for IoTApiClient - signature, caching, rate-limit, device list."""

import hashlib
import hmac
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from ecoflow_energy.ecoflow.iot_api import IoTApiClient

pytestmark = pytest.mark.usefixtures("long_running_host")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_client(access_key="test_ak", secret_key="test_sk", base_url=None):
    session = MagicMock()
    kwargs = {"session": session, "access_key": access_key, "secret_key": secret_key}
    if base_url:
        kwargs["base_url"] = base_url
    return IoTApiClient(**kwargs), session


def _mock_response(json_data, status=200):
    """Create an async context-manager mock for aiohttp response."""
    resp = AsyncMock()
    resp.status = status
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(return_value=json_data)

    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


# ===========================================================================
# Signature
# ===========================================================================


class TestSign:
    def test_sign_deterministic(self):
        sig = IoTApiClient.sign({"a": "1", "b": "2"}, "secret")
        expected = hmac.new(b"secret", b"a=1&b=2", hashlib.sha256).hexdigest()
        assert sig == expected

    def test_sign_sorted_keys(self):
        """Parameters must be sorted alphabetically before signing."""
        sig1 = IoTApiClient.sign({"z": "1", "a": "2"}, "key")
        sig2 = IoTApiClient.sign({"a": "2", "z": "1"}, "key")
        assert sig1 == sig2

    def test_sign_different_secret_differs(self):
        sig1 = IoTApiClient.sign({"a": "1"}, "key1")
        sig2 = IoTApiClient.sign({"a": "1"}, "key2")
        assert sig1 != sig2

    def test_sign_empty_params(self):
        sig = IoTApiClient.sign({}, "secret")
        expected = hmac.new(b"secret", b"", hashlib.sha256).hexdigest()
        assert sig == expected


# ===========================================================================
# Signed Headers
# ===========================================================================


class TestSignedHeaders:
    def test_headers_contain_required_fields(self):
        client, _ = _make_client()
        headers = client._make_signed_headers()
        assert "accessKey" in headers
        assert "nonce" in headers
        assert "timestamp" in headers
        assert "sign" in headers

    def test_access_key_in_headers(self):
        client, _ = _make_client(access_key="my_key")
        headers = client._make_signed_headers()
        assert headers["accessKey"] == "my_key"

    def test_nonce_length(self):
        client, _ = _make_client()
        headers = client._make_signed_headers()
        assert len(headers["nonce"]) == 6

    def test_timestamp_is_millis(self):
        client, _ = _make_client()
        headers = client._make_signed_headers()
        ts = int(headers["timestamp"])
        # Should be in milliseconds (13+ digits)
        assert ts > 1_000_000_000_000


# ===========================================================================
# Base URL
# ===========================================================================


class TestBaseURL:
    def test_default_base_url(self):
        from ecoflow_energy.ecoflow.const import IOT_API_BASE

        client, _ = _make_client()
        assert client._base_url == IOT_API_BASE

    def test_trailing_slash_stripped(self):
        client, _ = _make_client(base_url="https://example.com/")
        assert client._base_url == "https://example.com"


# ===========================================================================
# Credential Caching
# ===========================================================================


class TestCredentialCaching:
    @pytest.mark.asyncio
    async def test_get_returns_cached(self):
        client, session = _make_client()
        creds = {"certificateAccount": "user", "certificatePassword": "pass"}
        session.get = MagicMock(return_value=_mock_response({"data": creds}))

        result1 = await client.get_mqtt_credentials()
        assert result1 == creds

        # Second call should return cache, not hit API again
        result2 = await client.get_mqtt_credentials()
        assert result2 == creds
        assert session.get.call_count == 1

    @pytest.mark.asyncio
    async def test_refresh_clears_cache(self):
        client, session = _make_client()
        creds1 = {"certificateAccount": "user1", "certificatePassword": "test_pw1"}
        creds2 = {"certificateAccount": "user2", "certificatePassword": "test_pw2"}

        call_count = 0

        def _side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _mock_response({"data": creds1})
            return _mock_response({"data": creds2})

        session.get = MagicMock(side_effect=_side_effect)

        result1 = await client.get_mqtt_credentials()
        assert result1 == creds1

        # Force refresh - but rate-limit will block (< 60s)
        # Reset _last_fetch_ts to bypass rate limit
        client._last_fetch_ts = 0.0
        result2 = await client.refresh_credentials()
        assert result2 == creds2

    @pytest.mark.asyncio
    async def test_forced_refresh_bypasses_rate_limit(self):
        """refresh_credentials must fetch even inside the 60 s rate-limit window."""
        client, session = _make_client()
        creds1 = {"certificateAccount": "user1", "certificatePassword": "test_pw1"}
        creds2 = {"certificateAccount": "user2", "certificatePassword": "test_pw2"}

        responses = [_mock_response({"data": creds1}), _mock_response({"data": creds2})]
        session.get = MagicMock(side_effect=lambda *a, **kw: responses.pop(0))

        result1 = await client.get_mqtt_credentials()
        assert result1 == creds1

        # Still inside the rate-limit window - forced refresh must fetch anyway
        result2 = await client.refresh_credentials()
        assert result2 == creds2
        assert session.get.call_count == 2
        assert client._cached == creds2

    @pytest.mark.asyncio
    async def test_failed_forced_refresh_keeps_previous_cache(self):
        """A failed forced refresh must not destroy the working cache."""
        import aiohttp

        client, session = _make_client()
        creds = {"certificateAccount": "user1", "certificatePassword": "test_pw1"}

        calls = [_mock_response({"data": creds}), aiohttp.ClientError("boom")]

        def _side_effect(*args, **kwargs):
            item = calls.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        session.get = MagicMock(side_effect=_side_effect)

        result1 = await client.get_mqtt_credentials()
        assert result1 == creds

        result2 = await client.refresh_credentials()
        assert result2 is None
        # Old credentials survive the failed refresh
        assert client._cached == creds
        assert await client.get_mqtt_credentials() == creds


# ===========================================================================
# Rate Limit
# ===========================================================================


class TestRateLimit:
    @pytest.mark.asyncio
    async def test_rate_limit_blocks_rapid_refetch(self):
        client, session = _make_client()
        creds = {"certificateAccount": "user"}
        session.get = MagicMock(return_value=_mock_response({"data": creds}))

        await client.get_mqtt_credentials()

        # Clear cache but don't reset timestamp
        client._cached = None
        result = await client._fetch()
        # Should return None (cached was cleared, rate-limit blocks new fetch)
        assert result is None
        assert session.get.call_count == 1

    @pytest.mark.asyncio
    async def test_rate_limit_allows_after_interval(self):
        client, session = _make_client()
        creds = {"certificateAccount": "user", "certificatePassword": "test_pw"}
        session.get = MagicMock(return_value=_mock_response({"data": creds}))

        await client.get_mqtt_credentials()
        client._cached = None

        # Pretend 61 seconds have passed
        client._last_fetch_ts = time.monotonic() - 61
        result = await client._fetch()
        assert result == creds
        assert session.get.call_count == 2


# ===========================================================================
# Empty / Missing Keys
# ===========================================================================


class TestEmptyKeyGuard:
    @pytest.mark.asyncio
    async def test_empty_access_key_returns_none(self):
        client, session = _make_client(access_key="", secret_key="sk")
        result = await client._fetch()
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_secret_key_returns_none(self):
        client, session = _make_client(access_key="ak", secret_key="")
        result = await client._fetch()
        assert result is None


# ===========================================================================
# Error Handling
# ===========================================================================


class TestErrorHandling:
    @pytest.mark.asyncio
    async def test_empty_api_response_returns_none(self):
        client, session = _make_client()
        session.get = MagicMock(
            return_value=_mock_response({"code": "1234", "data": None})
        )
        result = await client.get_mqtt_credentials()
        assert result is None

    @pytest.mark.asyncio
    async def test_network_error_returns_none(self):
        import aiohttp

        client, session = _make_client()
        session.get = MagicMock(side_effect=aiohttp.ClientError("connection lost"))
        result = await client.get_mqtt_credentials()
        assert result is None

    @pytest.mark.asyncio
    async def test_unreadable_answer_returns_none(self):
        """A body that is not JSON must not escape into the poll."""
        client, session = _make_client()
        ctx = _mock_response({})
        ctx.__aenter__.return_value.json = AsyncMock(side_effect=ValueError("bad"))
        session.get = MagicMock(return_value=ctx)
        assert await client.refresh_credentials() is None

    @pytest.mark.asyncio
    async def test_credential_fetch_warns_once_per_outage(self, caplog):
        """A retry about once a minute must not repeat the same warning."""
        import aiohttp

        def warnings():
            return [r for r in caplog.records if r.levelname == "WARNING"]

        client, session = _make_client()
        creds = {"certificateAccount": "user", "certificatePassword": "pass"}
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")

        session.get = MagicMock(side_effect=aiohttp.ClientError("connection lost"))
        assert await client.refresh_credentials() is None
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 1

        # An answer without credentials is the same outage: still silent.
        session.get = MagicMock(return_value=_mock_response({"data": None}))
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 1

        session.get = MagicMock(return_value=_mock_response({"data": creds}))
        assert await client.refresh_credentials() == creds

        session.get = MagicMock(side_effect=aiohttp.ClientError("connection lost"))
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 2

    @pytest.mark.asyncio
    async def test_a_refusal_and_an_unreachable_server_warn_once_each(self, caplog):
        """A refusal that turns into a timeout is a new outage and is said once."""

        def warnings():
            return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

        client, session = _make_client()
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        refused = MagicMock(return_value=_mock_response({"code": "1234", "data": None}))
        timed_out = MagicMock(side_effect=TimeoutError())

        session.get = refused
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 1
        assert "refused" in warnings()[0]

        session.get = timed_out
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 2
        assert "fetch failed" in warnings()[1]

        # The same class again stays silent, in both directions.
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 2
        session.get = refused
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 3
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 3

    @pytest.mark.asyncio
    async def test_a_refusal_after_a_success_warns_again(self, caplog):
        """Refused, then fine, then refused again is two outages and two warnings."""

        def warnings():
            return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

        client, session = _make_client()
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        creds = {"certificateAccount": "test_acct", "certificatePassword": "test_pw"}
        refused = MagicMock(return_value=_mock_response({"code": "1234", "data": None}))

        session.get = refused
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 1

        session.get = MagicMock(return_value=_mock_response({"data": creds}))
        assert await client.refresh_credentials() == creds

        session.get = refused
        assert await client.refresh_credentials() is None
        assert len(warnings()) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case", "expected"),
        [
            ("timeout", True),
            ("connection_lost", True),
            ("status_429", True),
            ("status_503", True),
            ("status_503_json", True),
            ("unreadable_body", True),
            ("html_403", True),
            ("null_body", True),
            ("list_body", True),
            ("code_8521", True),
            ("code_0_without_data", True),
            ("answer_without_password", True),
            ("status_401", False),
            ("status_401_html", False),
            ("json_403_with_code", False),
            ("status_400_with_code", False),
            ("code_8513", False),
            ("error_code_without_data", False),
            ("success", False),
        ],
    )
    async def test_unreachable_tells_no_answer_from_a_refusal(self, case, expected):
        """No answer means the key was not judged. Only a 401 or an error code
        other than 8521 is a judgement. Every case starts from an earlier
        outage, so a fetch that got an answer must also clear the flag."""
        import aiohttp

        def answer(status, body=None, html=False):
            ctx = _mock_response(body, status=status)
            if html:
                ctx.__aenter__.return_value.json = AsyncMock(
                    side_effect=aiohttp.ContentTypeError(MagicMock(), ())
                )
            return ctx

        client, session = _make_client()
        session.get = MagicMock(side_effect=TimeoutError())
        assert await client.refresh_credentials() is None
        assert client.unreachable is True

        garbled = answer(200)
        garbled.__aenter__.return_value.json = AsyncMock(side_effect=ValueError("x"))
        creds = {"certificateAccount": "user", "certificatePassword": "test_pw"}
        session.get = {
            "timeout": MagicMock(side_effect=TimeoutError()),
            "connection_lost": MagicMock(
                side_effect=aiohttp.ClientConnectionError("lost")
            ),
            "status_429": MagicMock(return_value=answer(429, {"code": "429"})),
            "status_503": MagicMock(return_value=answer(503, {})),
            "status_503_json": MagicMock(
                return_value=answer(503, {"code": "1234", "message": "busy"})
            ),
            "unreadable_body": MagicMock(return_value=garbled),
            "html_403": MagicMock(return_value=answer(403, html=True)),
            "null_body": MagicMock(return_value=answer(200, None)),
            "list_body": MagicMock(return_value=answer(200, [])),
            "code_8521": MagicMock(
                return_value=answer(200, {"code": "8521", "data": None})
            ),
            "code_0_without_data": MagicMock(
                return_value=answer(200, {"code": "0", "data": None})
            ),
            "answer_without_password": MagicMock(
                return_value=answer(
                    200, {"code": "0", "data": {"certificateAccount": "user"}}
                )
            ),
            "status_401": MagicMock(return_value=answer(401, {"code": "401"})),
            "status_401_html": MagicMock(return_value=answer(401, html=True)),
            "json_403_with_code": MagicMock(
                return_value=answer(403, {"code": "8513", "message": "invalid"})
            ),
            "status_400_with_code": MagicMock(
                return_value=answer(400, {"code": "2026", "message": "bad"})
            ),
            "code_8513": MagicMock(
                return_value=answer(200, {"code": "8513", "data": None})
            ),
            "error_code_without_data": MagicMock(
                return_value=answer(200, {"code": "1234", "data": None})
            ),
            "success": MagicMock(
                return_value=answer(200, {"code": "0", "data": creds})
            ),
        }[case]
        await client.refresh_credentials()
        assert client.unreachable is expected

    @pytest.mark.asyncio
    async def test_an_answer_without_a_password_is_not_stored(self):
        """Credentials missing their password are no answer: not cached, so the
        next fetch asks again, and a later good answer replaces them."""
        client, session = _make_client()
        partial = {"certificateAccount": "user"}
        good = {"certificateAccount": "user", "certificatePassword": "test_pw"}

        session.get = MagicMock(return_value=_mock_response({"data": partial}))
        assert await client.refresh_credentials() is None
        assert client._cached is None
        assert client.unreachable is True

        session.get = MagicMock(return_value=_mock_response({"data": good}))
        assert await client.refresh_credentials() == good
        assert client._cached == good
        assert client.unreachable is False


# ===========================================================================
# Device List
# ===========================================================================


class TestDeviceList:
    @pytest.mark.asyncio
    async def test_device_list_returns_data(self):
        client, session = _make_client()
        devices = [{"sn": "SN001", "productName": "Delta 2 Max"}]
        session.get = MagicMock(return_value=_mock_response({"data": devices}))
        result = await client.get_device_list()
        assert result == devices

    @pytest.mark.asyncio
    async def test_device_list_empty_returns_none(self):
        client, session = _make_client()
        session.get = MagicMock(
            return_value=_mock_response({"data": None, "code": "0"})
        )
        result = await client.get_device_list()
        assert result is None

    @pytest.mark.asyncio
    async def test_device_list_empty_list_returns_empty_list(self):
        """An account with no bound devices returns [], not None (error)."""
        client, session = _make_client()
        session.get = MagicMock(return_value=_mock_response({"data": [], "code": "0"}))
        result = await client.get_device_list()
        assert result == []

    @pytest.mark.asyncio
    async def test_device_list_network_error_returns_none(self):
        import aiohttp

        client, session = _make_client()
        session.get = MagicMock(side_effect=aiohttp.ClientError("timeout"))
        result = await client.get_device_list()
        assert result is None


# ===========================================================================
# Developer API host allowlist and resolver (#890, #8)
# ===========================================================================

from ecoflow_energy.ecoflow.const import (  # noqa: E402
    IOT_API_BASE,
    IOT_API_BASE_AMERICAS,
    IOT_API_BASE_GLOBAL,
    IOT_API_BASES,
    normalize_iot_api_base,
)
from ecoflow_energy.ecoflow.iot_api import resolve_iot_api  # noqa: E402

_CREDS = {"certificateAccount": "user", "certificatePassword": "pass"}
_ACCEPT = "accept"
_REFUSE = "refuse"
_TIMEOUT = "timeout"


def _host_session(answers: dict[str, str]) -> MagicMock:
    """A session whose answer depends on the host the request goes to."""
    session = MagicMock()
    session.calls = []

    def get(url, **_kwargs):
        host = next(h for h in IOT_API_BASES if url.startswith(h + "/"))
        session.calls.append(host)
        answer = answers[host]
        if answer == _TIMEOUT:
            raise TimeoutError()
        if answer == _REFUSE:
            return _mock_response({"code": "1001", "data": None})
        return _mock_response({"code": "0", "data": _CREDS})

    session.get = MagicMock(side_effect=get)
    return session


class TestIoTApiHosts:
    def test_probe_order_starts_in_europe(self):
        assert IOT_API_BASES == (
            "https://api-e.ecoflow.com",
            "https://api-a.ecoflow.com",
            "https://api.ecoflow.com",
        )
        assert IOT_API_BASES[0] == IOT_API_BASE

    @pytest.mark.parametrize("member", IOT_API_BASES)
    @pytest.mark.parametrize(
        "spelling",
        [lambda m: m, lambda m: m + "/", lambda m: m.upper(), lambda m: f"  {m}  "],
    )
    def test_members_normalize_to_themselves(self, member, spelling):
        assert normalize_iot_api_base(spelling(member)) == member

    @pytest.mark.parametrize(
        "value",
        [
            None,
            123,
            "",
            "http://api-a.ecoflow.com",
            "https://api-a.ecoflow.com/x",
            "https://evil.example",
        ],
    )
    def test_anything_else_reads_as_europe(self, value):
        assert normalize_iot_api_base(value) == IOT_API_BASE


class TestResolveIoTApi:
    @staticmethod
    def _answers(eu, us, gl):
        return {IOT_API_BASE: eu, IOT_API_BASE_AMERICAS: us, IOT_API_BASE_GLOBAL: gl}

    @pytest.mark.asyncio
    async def test_european_key_costs_one_request(self):
        session = _host_session(self._answers(_ACCEPT, _ACCEPT, _ACCEPT))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.credentials == _CREDS
        assert res.base_url == IOT_API_BASE
        assert res.client._base_url == IOT_API_BASE
        assert res.unreachable is False
        assert session.calls == [IOT_API_BASE]

    @pytest.mark.asyncio
    async def test_americas_key_after_a_european_refusal(self, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        session = _host_session(self._answers(_REFUSE, _ACCEPT, _ACCEPT))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.credentials == _CREDS
        assert res.base_url == IOT_API_BASE_AMERICAS
        assert res.client._base_url == IOT_API_BASE_AMERICAS
        assert session.calls == [IOT_API_BASE, IOT_API_BASE_AMERICAS]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    @pytest.mark.asyncio
    async def test_global_key_after_two_refusals(self):
        session = _host_session(self._answers(_REFUSE, _REFUSE, _ACCEPT))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.base_url == IOT_API_BASE_GLOBAL
        assert res.credentials == _CREDS

    @pytest.mark.asyncio
    async def test_european_timeout_then_americas(self):
        session = _host_session(self._answers(_TIMEOUT, _ACCEPT, _ACCEPT))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.base_url == IOT_API_BASE_AMERICAS
        assert res.unreachable is False

    @pytest.mark.asyncio
    async def test_first_probe_works_within_60s_of_host_boot(self, monkeypatch):
        """A newly booted host (monotonic < 60 s) must not rate-limit fresh probes."""
        monkeypatch.setattr(time, "monotonic", lambda: 5.0)
        session = _host_session(self._answers(_REFUSE, _ACCEPT, _ACCEPT))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.credentials == _CREDS
        assert res.base_url == IOT_API_BASE_AMERICAS
        assert res.unreachable is False
        assert session.calls == [IOT_API_BASE, IOT_API_BASE_AMERICAS]

    @pytest.mark.asyncio
    async def test_one_silent_host_makes_it_unreachable(self, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        session = _host_session(self._answers(_REFUSE, _TIMEOUT, _REFUSE))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.credentials is None
        assert res.unreachable is True
        assert res.base_url == IOT_API_BASE_GLOBAL
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "could not complete" in message
        assert IOT_API_BASE_AMERICAS in message
        assert "no EcoFlow Developer API host answered" not in message

    @pytest.mark.asyncio
    async def test_all_silent_hosts_warn_no_host_answered(self, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        session = _host_session(self._answers(_TIMEOUT, _TIMEOUT, _TIMEOUT))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.credentials is None
        assert res.unreachable is True
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "no EcoFlow Developer API host answered" in warnings[0].getMessage()

    @pytest.mark.asyncio
    async def test_three_refusals_warn_once(self, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        session = _host_session(self._answers(_REFUSE, _REFUSE, _REFUSE))
        res = await resolve_iot_api(session, "test_ak", "test_sk")
        assert res.credentials is None
        assert res.unreachable is False
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "refused" in message
        assert "test_ak" not in message and "test_sk" not in message

    @pytest.mark.asyncio
    @pytest.mark.parametrize("keys", [("", "test_sk"), ("test_ak", "")])
    async def test_empty_key_makes_no_request(self, keys, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        session = _host_session(self._answers(_ACCEPT, _ACCEPT, _ACCEPT))
        res = await resolve_iot_api(session, *keys)
        assert res.credentials is None
        assert res.base_url == IOT_API_BASE
        assert res.unreachable is False
        assert session.calls == []
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    @pytest.mark.asyncio
    async def test_a_mock_unreachable_attribute_is_not_no_answer(self):
        """Only a real True counts: a bare mock attribute stays a refusal."""
        client = MagicMock()
        client.get_mqtt_credentials = AsyncMock(return_value=None)
        res = await resolve_iot_api(
            MagicMock(), "test_ak", "test_sk", client_cls=lambda *a, **k: client
        )
        assert res.credentials is None
        assert res.unreachable is False


class TestProbeLogging:
    @pytest.mark.asyncio
    async def test_a_probe_client_logs_a_refusal_at_debug(self, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        session = MagicMock()
        session.get = MagicMock(
            return_value=_mock_response({"code": "1001", "data": None})
        )
        client = IoTApiClient(session, "test_ak", "test_sk", log_failures=False)
        assert await client.get_mqtt_credentials() is None
        assert not [r for r in caplog.records if r.levelname == "WARNING"]
        assert any("refused" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_a_runtime_client_still_warns(self, caplog):
        caplog.set_level("DEBUG", logger="ecoflow_energy.ecoflow.iot_api")
        client, session = _make_client()
        session.get = MagicMock(
            return_value=_mock_response({"code": "1001", "data": None})
        )
        assert await client.get_mqtt_credentials() is None
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1

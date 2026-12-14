"""Tests for Enhanced Mode AES-CFB credential decryption."""

import base64
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:
    from cryptography.hazmat.decrepit.ciphers.modes import CFB
except ImportError:  # cryptography < 43.0
    from cryptography.hazmat.primitives.ciphers.modes import CFB

from ecoflow_energy.ecoflow.enhanced_auth import (
    _AES_IV,
    EnhancedAuthUnreachable,
    _decrypt_certification,
    enhanced_login,
    get_enhanced_credentials,
)


def _encrypt_test_data(token: str, data: dict) -> str:
    """Encrypt test data using the same algorithm as EcoFlow Portal."""
    plaintext = json.dumps(data).encode()
    # PKCS7 padding
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len] * pad_len)
    key = hashlib.sha256(token.encode()).digest()
    cipher = Cipher(algorithms.AES(key), CFB(_AES_IV))
    encryptor = cipher.encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


class TestDecryptCertification:
    """Tests for _decrypt_certification."""

    def test_roundtrip(self):
        """Encrypt → decrypt must return the original data."""
        token = "test_jwt_payload"
        data = {
            "certificateAccount": "open-abc123",
            "certificatePassword": "secret-xyz",
            "url": "mqtt-e.ecoflow.com",
            "port": "8883",
        }
        encrypted = _encrypt_test_data(token, data)
        result = _decrypt_certification(token, encrypted)

        assert result is not None
        assert result["certificateAccount"] == "open-abc123"
        assert result["certificatePassword"] == "secret-xyz"
        assert result["url"] == "mqtt-e.ecoflow.com"

    def test_different_tokens_fail(self):
        """Decryption with a different token must fail."""
        data = {"certificateAccount": "test"}
        encrypted = _encrypt_test_data("token_A", data)
        result = _decrypt_certification("token_B", encrypted)
        # Different key → garbage → JSON parse fails → None
        assert result is None

    def test_invalid_base64(self):
        """Invalid base64 must return None, not crash."""
        result = _decrypt_certification("any_token", "not-valid-base64!!!")
        assert result is None

    def test_aes_iv_is_correct(self):
        """The IV constant must match the EcoFlow Portal JS bundle."""
        assert _AES_IV == b"ojsajkqjwk1w2dfg"
        assert len(_AES_IV) == 16


class TestUnreachableVersusRefused:
    """A server that never answers is not a refused password (#531)."""

    @staticmethod
    def _session(post):
        session = MagicMock()
        session.post = post
        return session

    @pytest.mark.asyncio
    async def test_all_endpoints_timing_out_raises_with_type_in_reason(self):
        session = self._session(MagicMock(side_effect=TimeoutError()))

        with pytest.raises(EnhancedAuthUnreachable, match="TimeoutError"):
            await enhanced_login(
                session, "test@example.com", "test_password", raise_if_unreachable=True
            )

    @pytest.mark.asyncio
    async def test_unreachable_without_flag_returns_none(self):
        session = self._session(MagicMock(side_effect=aiohttp.ClientError("down")))

        result = await enhanced_login(session, "test@example.com", "test_password")

        assert result is None

    @pytest.mark.asyncio
    async def test_refused_login_returns_none_even_with_flag(self):
        resp = MagicMock()
        resp.status = 200
        resp.json = AsyncMock(return_value={"code": "2026", "message": "bad password"})
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        session = self._session(MagicMock(return_value=ctx))

        result = await enhanced_login(
            session, "test@example.com", "test_password", raise_if_unreachable=True
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_credential_fetch_timeout_raises_with_flag(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=TimeoutError())

        with pytest.raises(EnhancedAuthUnreachable):
            await get_enhanced_credentials(
                session, "test_token", raise_if_unreachable=True
            )


def _answer(status: int = 200, body=None, html: bool = False):
    """An aiohttp response as a context manager: status, JSON body or HTML."""
    resp = MagicMock()
    resp.status = status
    if html:
        resp.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), ()))
    else:
        resp.json = AsyncMock(return_value=body)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


_LOGIN_OK = {
    "code": "0",
    "data": {"token": "test_jwt", "user": {"userId": "12345"}},
}

# (case, answer, is_refusal): one rule for the app sign-in and the app
# certificate (#531). A refusal judged the credentials, anything else did not.
_ANSWERS = [
    ("status_429", lambda: _answer(429, {"code": "429"}), False),
    ("status_503", lambda: _answer(503, {}), False),
    ("status_503_json", lambda: _answer(503, {"code": "1234"}), False),
    ("html_403", lambda: _answer(403, html=True), False),
    ("null_body", lambda: _answer(200, None), False),
    ("list_body", lambda: _answer(200, []), False),
    ("code_8521", lambda: _answer(200, {"code": "8521", "message": "sign"}), False),
    ("code_0_without_data", lambda: _answer(200, {"code": "0", "data": None}), False),
    ("status_401", lambda: _answer(401, {"code": "401"}), True),
    ("status_401_html", lambda: _answer(401, html=True), True),
    ("code_8513", lambda: _answer(200, {"code": "8513", "message": "bad"}), True),
    ("code_2026", lambda: _answer(200, {"code": "2026", "message": "bad"}), True),
    ("status_400_code", lambda: _answer(400, {"code": "2026"}), True),
    ("json_403_code", lambda: _answer(403, {"code": "8513"}), True),
]


class TestNoAnswerVersusRefusal:
    """Only an answer that judged the credentials asks for a new sign-in."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("make", "refused"),
        [(m, r) for _, m, r in _ANSWERS]
        + [
            (lambda: _answer(200, {"code": "0", "data": {"token": "t"}}), False),
            (
                lambda: _answer(200, {"code": "0", "data": {"user": {"userId": "1"}}}),
                False,
            ),
        ],
        ids=[c for c, _, _ in _ANSWERS] + ["no_user", "no_token"],
    )
    async def test_login_tells_no_answer_from_a_refusal(self, make, refused):
        session = MagicMock()
        session.post = MagicMock(side_effect=lambda *a, **kw: make())

        if refused:
            result = await enhanced_login(
                session, "test@example.com", "test_password", raise_if_unreachable=True
            )
            assert result is None
        else:
            with pytest.raises(EnhancedAuthUnreachable):
                await enhanced_login(
                    session,
                    "test@example.com",
                    "test_password",
                    raise_if_unreachable=True,
                )

    @pytest.mark.asyncio
    async def test_login_success_still_returns_the_token(self):
        session = MagicMock()
        session.post = MagicMock(side_effect=lambda *a, **kw: _answer(200, _LOGIN_OK))

        result = await enhanced_login(
            session, "test@example.com", "test_password", raise_if_unreachable=True
        )

        assert result is not None
        assert result["token"] == "test_jwt"
        assert result["user_id"] == "12345"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "order",
        ["down_first", "down_last", "codeless_last"],
    )
    async def test_one_region_refusing_is_a_refusal(self, order):
        """One host refuses, the other judges nothing: the credentials were
        judged, whichever host is asked last."""

        def down():
            return _answer(503, {})

        def codeless():
            return _answer(200, {"data": None})

        def refuses():
            return _answer(200, {"code": "2026", "message": "bad"})

        answers = iter(
            {
                "down_first": [down, refuses],
                "down_last": [refuses, down],
                "codeless_last": [refuses, codeless],
            }[order]
        )
        session = MagicMock()
        session.post = MagicMock(side_effect=lambda *a, **kw: next(answers)())

        result = await enhanced_login(
            session, "test@example.com", "test_password", raise_if_unreachable=True
        )

        assert result is None
        assert session.post.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("make", "refused"),
        [(m, r) for _, m, r in _ANSWERS],
        ids=[c for c, _, _ in _ANSWERS],
    )
    async def test_certificate_tells_no_answer_from_a_refusal(self, make, refused):
        session = MagicMock()
        session.get = MagicMock(side_effect=lambda *a, **kw: make())

        if refused:
            result = await get_enhanced_credentials(
                session, "test_token", raise_if_unreachable=True
            )
            assert result is None
        else:
            with pytest.raises(EnhancedAuthUnreachable):
                await get_enhanced_credentials(
                    session, "test_token", raise_if_unreachable=True
                )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "data",
        [None, "", 12345, "not-valid-base64!!!", "ZGVjcnlwdHMgdG8gZ2FyYmFnZQ=="],
        ids=["missing", "empty", "not_text", "bad_base64", "garbage"],
    )
    async def test_certificate_data_that_cannot_be_used_is_no_answer(self, data):
        session = MagicMock()
        session.get = MagicMock(
            side_effect=lambda *a, **kw: _answer(200, {"code": "0", "data": data})
        )

        with pytest.raises(EnhancedAuthUnreachable):
            await get_enhanced_credentials(
                session, "test_token", raise_if_unreachable=True
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "creds",
        [
            {"certificateAccount": "app-test"},
            {"certificatePassword": "test_pw"},
            ["not", "a", "dict"],
        ],
        ids=["no_password", "no_account", "not_a_dict"],
    )
    async def test_decrypted_data_without_account_or_password_is_no_answer(self, creds):
        encrypted = _encrypt_test_data("test_token", creds)
        session = MagicMock()
        session.get = MagicMock(
            side_effect=lambda *a, **kw: _answer(200, {"code": "0", "data": encrypted})
        )

        with pytest.raises(EnhancedAuthUnreachable):
            await get_enhanced_credentials(
                session, "test_token", raise_if_unreachable=True
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "creds",
        [
            {"certificateAccount": "app-test", "certificatePassword": "test_pw"},
            {"userName": "app-test", "password": "test_pw"},
        ],
        ids=["certificate_names", "alternative_names"],
    )
    async def test_certificate_success_keeps_both_name_sets(self, creds):
        encrypted = _encrypt_test_data("test_token", creds)
        session = MagicMock()
        session.get = MagicMock(
            side_effect=lambda *a, **kw: _answer(200, {"code": "0", "data": encrypted})
        )

        result = await get_enhanced_credentials(
            session, "test_token", raise_if_unreachable=True
        )

        assert result == creds

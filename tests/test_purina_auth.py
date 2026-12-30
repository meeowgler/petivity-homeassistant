"""Tests for the Purina Auth0 sign-in."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import re
import time

import aiohttp
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.petivity.api import (
    PetivityAuthError,
    PetivityConnectionError,
    PetivityMfaCodeError,
    PetivityMfaRequired,
)
from custom_components.petivity.purina_auth import PurinaAuth

AUTHORIZE = re.compile(r"auth\.purina\.com/authorize")
IDENTIFIER = re.compile(r"/u/login/identifier")
PASSWORD = re.compile(r"/u/login/password")
TOKEN = re.compile(r"/oauth/token")
CODE_REDIRECT = {"Location": "arbuckle://auth0-login?code=THECODE&state=s1"}


def _jwt(exp: float) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc({'exp': int(exp)})}.sig"


def _page(state: str = "s1") -> str:
    """A login page carrying the Auth0 universal_login_context the code reads."""
    ctx = base64.b64encode(json.dumps({"transaction": {"state": state}}).encode()).decode()
    return (
        "<html><script>window.universal_login_context="
        'JSON.parse(new TextDecoder("utf-8").decode(Uint8Array.from(atob("'
        + ctx
        + '"), c => c.charCodeAt(0))));</script></html>'
    )


def _key_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _mock_sign_in_pages(aioclient_mock: AiohttpClientMocker) -> None:
    """The browser steps up to the callback that carries the auth code."""
    aioclient_mock.get(AUTHORIZE, text=_page())
    aioclient_mock.post(
        IDENTIFIER,
        status=302,
        headers={"Location": "https://auth.purina.com/u/login/password?state=s1"},
    )
    aioclient_mock.get(PASSWORD, text=_page())
    aioclient_mock.post(PASSWORD, status=302, headers=CODE_REDIRECT)


def _responses(*replies: dict):
    queue = list(replies)

    async def side_effect(method, url, data):
        return AiohttpClientMockResponse(method=method, url=url, **queue.pop(0))

    return side_effect


def _auth(hass: HomeAssistant, **kwargs) -> PurinaAuth:
    return PurinaAuth(
        hass, async_get_clientsession(hass), "cat@example.com", "hunter2", **kwargs
    )


async def test_login_returns_tokens(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    idt = _jwt(time.time() + 86400)
    _mock_sign_in_pages(aioclient_mock)
    aioclient_mock.post(TOKEN, json={"id_token": idt, "refresh_token": "rt-1"})
    auth = _auth(hass)
    await auth.async_login()
    assert auth.id_token == idt
    assert auth.refresh_token == "rt-1"
    assert auth.dpop_key_pem is not None
    # The password was POSTed to the password step.
    pw_call = next(c for c in aioclient_mock.mock_calls if "password" in str(c[1]) and c[0] == "POST")
    assert "password=hunter2" in pw_call[2].decode()


async def test_login_rejects_bad_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(AUTHORIZE, text=_page())
    aioclient_mock.post(
        IDENTIFIER,
        status=302,
        headers={"Location": "https://auth.purina.com/u/login/password?state=s1"},
    )
    aioclient_mock.get(PASSWORD, text=_page())
    # A wrong password re-renders the password page instead of redirecting.
    aioclient_mock.post(PASSWORD, text=_page())
    with pytest.raises(PetivityAuthError):
        await _auth(hass).async_login()


async def test_dpop_nonce_is_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    idt = _jwt(time.time() + 86400)
    _mock_sign_in_pages(aioclient_mock)
    aioclient_mock.post(
        TOKEN,
        side_effect=_responses(
            {"status": 400, "json": {"error": "use_dpop_nonce"}, "headers": {"DPoP-Nonce": "n1"}},
            {"json": {"id_token": idt, "refresh_token": "rt"}},
        ),
    )
    auth = _auth(hass)
    await auth.async_login()
    assert auth.id_token == idt


async def test_id_token_is_refreshed_when_stale(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    fresh = _jwt(time.time() + 86400)
    aioclient_mock.post(TOKEN, json={"id_token": fresh, "refresh_token": "rt-2"})
    auth = _auth(
        hass, id_token=_jwt(time.time() - 60), refresh_token="rt-1", dpop_key_pem=_key_pem()
    )
    assert await auth.async_id_token() == fresh
    # The rotated refresh token replaces the old one.
    assert auth.refresh_token == "rt-2"


async def test_fresh_token_is_used_without_a_network_call(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    good = _jwt(time.time() + 86400)
    auth = _auth(hass, id_token=good, refresh_token="rt", dpop_key_pem=_key_pem())
    assert await auth.async_id_token() == good
    assert aioclient_mock.call_count == 0


async def test_rejected_refresh_falls_back_to_login(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    idt = _jwt(time.time() + 86400)
    _mock_sign_in_pages(aioclient_mock)
    aioclient_mock.post(
        TOKEN,
        side_effect=_responses(
            {"status": 403, "json": {"error": "invalid_grant"}},  # refresh rejected
            {"json": {"id_token": idt, "refresh_token": "rt-new"}},  # sign-in exchange
        ),
    )
    auth = _auth(
        hass, id_token=_jwt(time.time() - 60), refresh_token="stale", dpop_key_pem=_key_pem()
    )
    assert await auth.async_id_token() == idt
    assert auth.refresh_token == "rt-new"


async def test_login_generates_key_off_the_event_loop(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The DPoP key is CPU work, so it must be made in the executor."""
    import threading

    from custom_components.petivity import purina_auth

    real = purina_auth.ec.generate_private_key
    threads: list[str] = []

    def spy(curve):
        threads.append(threading.current_thread().name)
        return real(curve)

    monkeypatch.setattr(purina_auth.ec, "generate_private_key", spy)
    _mock_sign_in_pages(aioclient_mock)
    aioclient_mock.post(TOKEN, json={"id_token": _jwt(time.time() + 86400), "refresh_token": "rt-1"})
    await _auth(hass).async_login()
    assert threads, "no key was generated"
    assert threading.main_thread().name not in threads


# --- Purina's phone check after the password -------------------------------

PHONE = re.compile(r"/u/mfa-phone-challenge")
VOICE = re.compile(r"/u/mfa-voice-challenge")
SMS = re.compile(r"/u/mfa-sms-challenge")
PHONE_PAGE = """<html><head><title>Use your phone number to log in | Petivity</title></head><body>
<form method="POST"><input type="hidden" name="state" value="s2">
<button type="submit" name="action" value="default" hidden></button>
<p>We will send a 6-digit code to the following phone number: XXXXXXXX1234</p>
<input type="radio" name="type" value="sms" checked><input type="radio" name="type" value="voice">
<button type="submit" name="action" value="default">Continue</button>
<button type="submit" name="action" value="pick-authenticator">Try another method</button>
</form></body></html>"""


def _code_page(state: str) -> str:
    return (
        f'<html><body><form method="POST"><input type="hidden" name="state" value="{state}">'
        '<input type="text" name="code" autocomplete="one-time-code">'
        '<input type="checkbox" name="rememberBrowser" value="true">'
        '<button type="submit" name="action" value="default">Continue</button></form></body></html>'
    )


def _mock_mfa_pages(aioclient_mock: AiohttpClientMocker, method: str = "voice") -> None:
    aioclient_mock.get(AUTHORIZE, text=_page())
    aioclient_mock.post(
        IDENTIFIER,
        status=302,
        headers={"Location": "https://auth.purina.com/u/login/password?state=s1"},
    )
    aioclient_mock.get(PASSWORD, text=_page())
    aioclient_mock.post(
        PASSWORD,
        status=302,
        headers={"Location": "https://auth.purina.com/u/mfa-phone-challenge?state=s2"},
    )
    aioclient_mock.get(PHONE, text=PHONE_PAGE)
    aioclient_mock.post(
        PHONE,
        status=302,
        headers={"Location": f"https://auth.purina.com/u/mfa-{method}-challenge?state=s3"},
    )
    aioclient_mock.get(VOICE if method == "voice" else SMS, text=_code_page("s3"))


def _posts(aioclient_mock: AiohttpClientMocker, pattern: str) -> list[str]:
    return [
        c[2].decode() for c in aioclient_mock.mock_calls if c[0] == "POST" and pattern in str(c[1])
    ]


async def test_mfa_voice_call_then_code(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    idt = _jwt(time.time() + 86400)
    _mock_mfa_pages(aioclient_mock)
    aioclient_mock.post(
        VOICE,
        status=302,
        headers={"Location": "https://auth.purina.com/continue?state=s4"},
    )
    # One more hop before the callback, as Auth0 does after the code.
    aioclient_mock.get(re.compile(r"/continue"), status=302, headers=CODE_REDIRECT)
    aioclient_mock.post(TOKEN, json={"id_token": idt, "refresh_token": "rt-mfa"})
    auth = _auth(hass)

    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    assert not _posts(aioclient_mock, "mfa-phone-challenge")  # nothing sent yet

    await auth.async_send_code("voice")
    [ask] = _posts(aioclient_mock, "mfa-phone-challenge")
    assert "type=voice" in ask and "state=s2" in ask and "action=default" in ask

    await auth.async_verify_code(" 123 456 ")
    [answer] = _posts(aioclient_mock, "mfa-voice-challenge")
    assert "code=123456" in answer and "state=s3" in answer and "rememberBrowser=true" in answer
    assert auth.id_token == idt
    assert auth.refresh_token == "rt-mfa"
    assert auth.dpop_key_pem is not None
    token_call = next(c for c in aioclient_mock.mock_calls if "oauth/token" in str(c[1]))
    assert token_call[2]["code"] == "THECODE"


async def test_mfa_text_message(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    _mock_mfa_pages(aioclient_mock, method="sms")
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    await auth.async_send_code("sms")
    assert "type=sms" in _posts(aioclient_mock, "mfa-phone-challenge")[0]


async def test_mfa_wrong_code_can_be_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    idt = _jwt(time.time() + 86400)
    _mock_mfa_pages(aioclient_mock)
    aioclient_mock.post(
        VOICE,
        side_effect=_responses(
            {"text": _code_page("s5")},  # wrong code: the code page again
            {"status": 302, "headers": CODE_REDIRECT},
        ),
    )
    aioclient_mock.post(TOKEN, json={"id_token": idt, "refresh_token": "rt"})
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    await auth.async_send_code("voice")
    with pytest.raises(PetivityMfaCodeError):
        await auth.async_verify_code("000000")
    await auth.async_verify_code("123456")
    assert "state=s5" in _posts(aioclient_mock, "mfa-voice-challenge")[1]
    assert auth.id_token == idt


async def test_background_sign_in_never_asks_for_a_code(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Outside the config flow the phone check means: ask the user to sign in again."""
    _mock_mfa_pages(aioclient_mock)
    auth = _auth(hass)
    with pytest.raises(PetivityAuthError) as err:
        await auth.async_id_token()
    assert not isinstance(err.value, PetivityMfaRequired)
    assert not _posts(aioclient_mock, "mfa-phone-challenge")
    with pytest.raises(PetivityAuthError):
        await auth.async_send_code("voice")  # nothing kept to continue


async def test_mfa_method_not_offered(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_mfa_pages(aioclient_mock)
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    with pytest.raises(PetivityConnectionError):
        await auth.async_send_code("carrier-pigeon")
    auth.async_cancel_mfa()


async def test_mfa_wrong_code_with_error_status_can_be_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Auth0 may answer a wrong code with HTTP 400 and the code page again."""
    idt = _jwt(time.time() + 86400)
    _mock_mfa_pages(aioclient_mock)
    aioclient_mock.post(
        VOICE,
        side_effect=_responses(
            {"status": 400, "text": _code_page("s6")},
            {"status": 302, "headers": CODE_REDIRECT},
        ),
    )
    aioclient_mock.post(TOKEN, json={"id_token": idt, "refresh_token": "rt"})
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    await auth.async_send_code("voice")
    with pytest.raises(PetivityMfaCodeError):
        await auth.async_verify_code("000000")
    await auth.async_verify_code("123456")
    assert "state=s6" in _posts(aioclient_mock, "mfa-voice-challenge")[1]
    assert auth.id_token == idt


async def test_mfa_error_status_without_code_page_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_mfa_pages(aioclient_mock)
    aioclient_mock.post(VOICE, status=400, text="<html><body>Something went wrong</body></html>")
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    await auth.async_send_code("voice")
    with pytest.raises(PetivityAuthError) as err:
        await auth.async_verify_code("123456")
    assert not isinstance(err.value, PetivityMfaCodeError)


# --- A text message sent right after the password -----------------------------


def _sms_page(state: str = "s2", remember: bool = True, error: str | None = None) -> str:
    """Purina's text message code page: no <form>, only the login context."""
    context = {
        "screen": {"name": "mfa-sms-challenge", "data": {"show_remember_device": remember}},
        "transaction": {"state": state, "errors": [{"code": error}] if error else []},
    }
    ctx = base64.b64encode(json.dumps(context).encode()).decode()
    return (
        "<html><script>window.universal_login_context="
        f'JSON.parse(new TextDecoder("utf-8").decode(Uint8Array.from(atob("{ctx}"), '
        "c => c.charCodeAt(0))));</script></html>"
    )


def _mock_sms_first(aioclient_mock: AiohttpClientMocker, remember: bool = True) -> None:
    aioclient_mock.get(AUTHORIZE, text=_page())
    aioclient_mock.post(
        IDENTIFIER,
        status=302,
        headers={"Location": "https://auth.purina.com/u/login/password?state=s1"},
    )
    aioclient_mock.get(PASSWORD, text=_page())
    aioclient_mock.post(
        PASSWORD,
        status=302,
        headers={"Location": "https://auth.purina.com/u/mfa-sms-challenge?state=s2"},
    )
    aioclient_mock.get(SMS, text=_sms_page(remember=remember))


@pytest.mark.parametrize("remember", [True, False])
async def test_code_sent_right_after_the_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, remember: bool
) -> None:
    idt = _jwt(time.time() + 86400)
    _mock_sms_first(aioclient_mock, remember)
    aioclient_mock.post(SMS, status=302, headers=CODE_REDIRECT)
    aioclient_mock.post(TOKEN, json={"id_token": idt, "refresh_token": "rt-sms"})
    auth = _auth(hass)
    assert not auth.mfa_code_sent
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    assert auth.mfa_code_sent
    await auth.async_verify_code("123456")
    [answer] = _posts(aioclient_mock, "mfa-sms-challenge")
    assert "code=123456" in answer and "state=s2" in answer
    assert ("rememberBrowser=true" in answer) is remember
    assert auth.id_token == idt
    assert auth.refresh_token == "rt-sms"
    assert not auth.mfa_code_sent


async def test_wrong_text_message_code_can_be_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_sms_first(aioclient_mock)
    aioclient_mock.post(
        SMS,
        side_effect=_responses(
            {"status": 400, "text": _sms_page("s3", error="invalid-code")},
            {"status": 302, "headers": CODE_REDIRECT},
        ),
    )
    aioclient_mock.post(TOKEN, json={"id_token": _jwt(time.time() + 86400), "refresh_token": "rt"})
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    with pytest.raises(PetivityMfaCodeError):
        await auth.async_verify_code("000000")
    await auth.async_verify_code("123456")
    assert "state=s3" in _posts(aioclient_mock, "mfa-sms-challenge")[1]
    assert auth.refresh_token == "rt"


async def test_method_page_is_not_a_code_page(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_mfa_pages(aioclient_mock)
    auth = _auth(hass)
    with pytest.raises(PetivityMfaRequired):
        await auth.async_login(interactive=True)
    assert not auth.mfa_code_sent


# --- Network failures during the sign-in, seen from the config flow ----------

USER_INPUT = {"email": "cat@example.com", "password": "hunter2"}


async def _submit_sign_in(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init("petivity", context={"source": "user"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)


async def test_timeout_signing_in_shows_cannot_connect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(AUTHORIZE, exc=TimeoutError())
    result = await _submit_sign_in(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_timeout_sending_the_code_shows_code_not_sent(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(PHONE, exc=TimeoutError())
    _mock_mfa_pages(aioclient_mock)
    result = await _submit_sign_in(hass)
    assert result["step_id"] == "mfa_method"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "voice"})
    assert result["step_id"] == "mfa_method"
    assert result["errors"] == {"base": "code_not_sent"}


async def test_lost_connection_verifying_the_code_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_sms_first(aioclient_mock)
    aioclient_mock.post(SMS, exc=aiohttp.ClientConnectionError("lost"))
    result = await _submit_sign_in(hass)
    assert result["step_id"] == "mfa_code"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] == "abort"
    assert result["reason"] == "mfa_failed"

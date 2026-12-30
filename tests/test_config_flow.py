"""Config flow tests."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import aiohttp_client
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.petivity.api import (
    PetivityAuthError,
    PetivityConnectionError,
    PetivityMfaCodeError,
    PetivityMfaRequired,
)
from custom_components.petivity.const import (
    CONF_DPOP_KEY,
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)

from .conftest import HOUSEHOLD

USER_INPUT = {CONF_EMAIL: "cat@example.com", CONF_PASSWORD: "hunter2"}


async def test_user_flow_creates_entry(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    mock_auth.id_token = "fresh.id.token"
    mock_auth.refresh_token = "fresh-refresh"
    mock_auth.dpop_key_pem = "fresh-pem"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == HOUSEHOLD["id"]
    assert result["data"] == {
        CONF_EMAIL: "cat@example.com",
        CONF_PASSWORD: "hunter2",
        CONF_ID_TOKEN: "fresh.id.token",
        CONF_REFRESH_TOKEN: "fresh-refresh",
        CONF_DPOP_KEY: "fresh-pem",
    }
    mock_auth.async_login.assert_awaited_once()


async def test_validation_uses_own_detached_session(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    """Validation runs on its own session with an empty cookie jar, detached afterwards."""
    created: list[tuple[aiohttp.ClientSession, dict]] = []

    def capture(hass: HomeAssistant, **kwargs):
        session = aiohttp_client.async_create_clientsession(hass, **kwargs)
        created.append((session, kwargs))
        return session

    with (
        patch(
            "custom_components.petivity.config_flow.async_create_clientsession",
            side_effect=capture,
        ),
        patch(
            "custom_components.petivity.config_flow.PurinaAuth", return_value=mock_auth
        ) as auth_cls,
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    assert len(created) == 1
    session, kwargs = created[0]
    assert isinstance(kwargs["cookie_jar"], aiohttp.DummyCookieJar)
    assert kwargs["auto_cleanup"] is False
    assert auth_cls.call_args.args[1] is session
    assert session.closed  # detach() puts the session in the closed state


async def test_user_flow_invalid_auth(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    mock_auth.async_login.side_effect = PetivityAuthError("no")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_cannot_connect(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    mock_client.async_get_household.side_effect = PetivityConnectionError("down")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_already_configured(
    hass: HomeAssistant,
    mock_auth: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_updates_entry(
    hass: HomeAssistant,
    mock_auth: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    mock_auth.id_token = "new.id.token"
    mock_auth.refresh_token = "new-refresh"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_ID_TOKEN] == "new.id.token"
    assert config_entry.data[CONF_PASSWORD] == "hunter2"
    # Reauth reloads the entry; unload it so its poll timer does not linger.
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


def _password_is_masked(form: dict) -> bool:
    selector = next(
        value for key, value in form["data_schema"].schema.items() if key == CONF_PASSWORD
    )
    return getattr(selector, "config", {}).get("type") == "password"


async def test_password_field_is_masked(
    hass: HomeAssistant, mock_auth: MagicMock, config_entry: MockConfigEntry
) -> None:
    """The password is typed into a masked field on both forms."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert _password_is_masked(result)

    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert _password_is_masked(result)


# --- Purina's phone check ----------------------------------------------------


def _ask_for_code(mock_auth: MagicMock) -> None:
    mock_auth.async_login.side_effect = PetivityMfaRequired("phone")
    mock_auth.mfa_code_sent = False
    mock_auth.async_send_code = AsyncMock()
    mock_auth.async_verify_code = AsyncMock()
    mock_auth.async_cancel_mfa = MagicMock()


async def test_user_flow_with_phone_code(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    _ask_for_code(mock_auth)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mfa_method"
    mock_auth.async_login.assert_awaited_once_with(interactive=True)
    mock_auth.async_send_code.assert_not_awaited()  # no call until the user picks

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "voice"})
    assert result["step_id"] == "mfa_code"
    mock_auth.async_send_code.assert_awaited_once_with("voice")

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_auth.async_verify_code.assert_awaited_once_with("123456")
    assert result["data"][CONF_ID_TOKEN] == "id.tok.en"
    assert result["data"][CONF_PASSWORD] == "hunter2"


async def test_method_defaults_to_voice(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    _ask_for_code(mock_auth)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    mock_auth.async_send_code.assert_awaited_once_with("voice")


async def test_wrong_code_shows_error(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    _ask_for_code(mock_auth)
    mock_auth.async_verify_code.side_effect = [PetivityMfaCodeError("no"), None]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "sms"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
    assert result["step_id"] == "mfa_code"
    assert result["errors"] == {"base": "invalid_code"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_code_not_sent_shows_error(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    _ask_for_code(mock_auth)
    mock_auth.async_send_code.side_effect = PetivityConnectionError("no voice")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "voice"})
    assert result["step_id"] == "mfa_method"
    assert result["errors"] == {"base": "code_not_sent"}


async def test_closing_the_flow_drops_the_waiting_sign_in(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    _ask_for_code(mock_auth)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    hass.config_entries.flow.async_abort(result["flow_id"])
    mock_auth.async_cancel_mfa.assert_called_once()


async def test_reauth_with_phone_code(
    hass: HomeAssistant,
    mock_auth: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    _ask_for_code(mock_auth)
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["step_id"] == "mfa_method"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"method": "voice"})
    mock_auth.id_token = "after.code.token"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_ID_TOKEN] == "after.code.token"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_code_already_sent_skips_the_method_step(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    _ask_for_code(mock_auth)
    mock_auth.mfa_code_sent = True
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["step_id"] == "mfa_code"
    mock_auth.async_send_code.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reauth_code_already_sent_skips_the_method_step(
    hass: HomeAssistant,
    mock_auth: MagicMock,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    _ask_for_code(mock_auth)
    mock_auth.mfa_code_sent = True
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["step_id"] == "mfa_code"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_cancelled_sign_in_detaches_the_session(
    hass: HomeAssistant, mock_auth: MagicMock, mock_client: MagicMock
) -> None:
    created: list[aiohttp.ClientSession] = []

    def capture(hass: HomeAssistant, **kwargs):
        created.append(aiohttp_client.async_create_clientsession(hass, **kwargs))
        return created[-1]

    mock_auth.async_login.side_effect = asyncio.CancelledError
    with patch(
        "custom_components.petivity.config_flow.async_create_clientsession", side_effect=capture
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        with pytest.raises(asyncio.CancelledError):
            await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    [session] = created
    assert session.closed

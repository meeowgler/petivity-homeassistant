"""Cookie sign-in tests, for accounts without a password."""

from __future__ import annotations

import base64
import json
import time

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.petivity.api import (
    GRAPHQL_URL,
    PetivityAuthError,
    PetivityClient,
    PetivityConnectionError,
)
from custom_components.petivity.const import (
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from custom_components.petivity.cookie_auth import CookieAuth, clean_cookie

from .conftest import HOUSEHOLD, household
from .test_config_flow import USER_INPUT, _start


def _jwt(seconds: float) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc({'exp': int(time.time() + seconds)})}.sig"


OLD = _jwt(-60)
FRESH = _jwt(3600)
COOKIES = {CONF_ID_TOKEN: OLD, CONF_REFRESH_TOKEN: "old-refresh"}


class _Server:
    """Petivity's server: renews the cookies and answers the queries."""

    def __init__(self, mock: AiohttpClientMocker, status: int = 200, valid: bool = True) -> None:
        self.status = status
        self.valid = valid
        self.renewals = 0
        self.cookies: list[str] = []
        mock.post(GRAPHQL_URL, side_effect=self._answer)

    async def _answer(self, method, url, data) -> AiohttpClientMockResponse:
        if self.status != 200:
            return AiohttpClientMockResponse(method, url, status=self.status)
        if "authenticated }" not in data["query"]:
            events = {"pageInfo": {"totalPages": 1}, "edges": []}
            home = {**household(), "events": events}
            return AiohttpClientMockResponse(
                method, url, json={"data": {"authenticate": {"myHousehold": home}}}
            )
        self.renewals += 1
        headers = {"Set-Cookie": f"id_token={FRESH}; Path=/; HttpOnly"} if self.valid else {}
        return AiohttpClientMockResponse(
            method, url, json={"data": {"authenticated": self.valid}}, headers=headers
        )


@pytest.fixture
def cookie_entry() -> MockConfigEntry:
    """An entry with only cookies, as versions before 0.3.0 made them too."""
    return MockConfigEntry(
        domain=DOMAIN, title="Petivity", unique_id=HOUSEHOLD["id"], data=dict(COOKIES)
    )


@pytest.mark.parametrize(
    "pasted", ["abc.def", " abc.def\n", "id_token=abc.def", '"abc.def"', "id_token=abc.def;"]
)
def test_clean_cookie(pasted: str) -> None:
    assert clean_cookie("id_token", pasted) == "abc.def"


async def test_stale_cookie_is_renewed_and_sent(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    server = _Server(aioclient_mock)
    session = async_get_clientsession(hass)
    auth = CookieAuth(session, OLD, "old-refresh")
    client = PetivityClient(session, auth, auth)
    await client.async_get_household()
    await client.async_get_household()

    assert server.renewals == 1  # the renewed cookie is good for the second call
    assert auth.id_token == FRESH
    assert auth.refresh_token == "old-refresh"  # the server sent no new one
    calls = aioclient_mock.mock_calls
    assert calls[0][3]["Cookie"] == f"id_token={OLD}; refresh_token=old-refresh"
    assert calls[1][3]["Cookie"] == f"id_token={FRESH}; refresh_token=old-refresh"
    assert calls[1][2]["variables"]["jwt"] == FRESH


@pytest.mark.parametrize(
    ("status", "valid", "error"),
    [
        (200, False, PetivityAuthError),
        (401, True, PetivityAuthError),
        (403, True, PetivityConnectionError),  # Akamai blocks a client this way
    ],
)
async def test_refused_cookies(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    valid: bool,
    error: type[Exception],
) -> None:
    _Server(aioclient_mock, status, valid)
    auth = CookieAuth(async_get_clientsession(hass), OLD, "old-refresh")
    with pytest.raises(error):
        await auth.async_id_token()


async def test_setup_with_cookies(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _Server(aioclient_mock)
    form = await _start(hass, "cookies")
    assert form["step_id"] == "cookies"
    result = await hass.config_entries.flow.async_configure(form["flow_id"], COOKIES)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == HOUSEHOLD["id"]
    # The renewed cookie is stored, and no email or password.
    assert result["data"] == {CONF_ID_TOKEN: FRESH, CONF_REFRESH_TOKEN: "old-refresh"}
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(result["result"].entry_id)


@pytest.mark.parametrize(
    ("status", "valid", "error"),
    [(200, False, "invalid_cookies"), (401, True, "invalid_cookies"), (403, True, "cannot_connect")],
)
async def test_setup_with_refused_cookies(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    valid: bool,
    error: str,
) -> None:
    _Server(aioclient_mock, status, valid)
    form = await _start(hass, "cookies")
    result = await hass.config_entries.flow.async_configure(form["flow_id"], COOKIES)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_setup_with_a_wrong_paste_sends_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Petivity answers HTTP 500 to a mangled cookie, so it is caught here."""
    _Server(aioclient_mock)
    form = await _start(hass, "cookies")
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {**COOKIES, CONF_ID_TOKEN: "not a token"}
    )
    assert result["errors"] == {"base": "invalid_cookies"}
    assert not aioclient_mock.mock_calls


async def test_cookie_entry_loads_and_saves_the_renewed_cookie(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, cookie_entry: MockConfigEntry
) -> None:
    _Server(aioclient_mock)
    cookie_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(cookie_entry.entry_id)
    assert cookie_entry.data[CONF_ID_TOKEN] == FRESH
    assert CONF_EMAIL not in cookie_entry.data
    assert await hass.config_entries.async_unload(cookie_entry.entry_id)


async def test_expired_cookies_ask_for_new_ones(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, cookie_entry: MockConfigEntry
) -> None:
    server = _Server(aioclient_mock, valid=False)
    cookie_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(cookie_entry.entry_id)
    assert cookie_entry.state is ConfigEntryState.SETUP_ERROR
    [flow] = hass.config_entries.flow.async_progress()

    # Opening the prompt reads the menu again without any input.
    menu = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert menu["type"] is FlowResultType.MENU
    assert menu["menu_options"] == ["cookies", "reauth_confirm"]

    server.valid = True
    form = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"next_step_id": "cookies"}
    )
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_ID_TOKEN: OLD, CONF_REFRESH_TOKEN: "new-refresh"}
    )
    assert result["reason"] == "reauth_successful"
    assert cookie_entry.data[CONF_REFRESH_TOKEN] == "new-refresh"
    await hass.async_block_till_done()
    assert cookie_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(cookie_entry.entry_id)


async def test_cookie_entry_can_switch_to_a_password(
    hass: HomeAssistant, mock_client, cookie_entry: MockConfigEntry
) -> None:
    cookie_entry.add_to_hass(hass)
    menu = await cookie_entry.start_reauth_flow(hass)
    form = await hass.config_entries.flow.async_configure(
        menu["flow_id"], {"next_step_id": "reauth_confirm"}
    )
    result = await hass.config_entries.flow.async_configure(form["flow_id"], USER_INPUT)
    assert result["reason"] == "reauth_successful"
    assert cookie_entry.data[CONF_PASSWORD] == USER_INPUT[CONF_PASSWORD]
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(cookie_entry.entry_id)

"""The Purina Petivity integration."""

from __future__ import annotations

import aiohttp

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import PetivityClient
from .const import (
    CONF_DPOP_KEY,
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
)
from .cookie_auth import CookieAuth
from .coordinator import PetivityConfigEntry, PetivityCoordinator
from .purina_auth import PurinaAuth

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: PetivityConfigEntry) -> bool:
    """Set up Petivity from a config entry."""
    # The GraphQL session has an empty cookie jar: the password sign-in runs on
    # its own session, and a cookie sign-in sends its cookies itself. Home
    # Assistant closes this session when the entry unloads.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())
    auth: PurinaAuth | CookieAuth
    if CONF_EMAIL in entry.data:
        auth = PurinaAuth(
            hass,
            session,
            entry.data[CONF_EMAIL],
            entry.data[CONF_PASSWORD],
            id_token=entry.data.get(CONF_ID_TOKEN),
            refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
            dpop_key_pem=entry.data.get(CONF_DPOP_KEY),
        )
        client = PetivityClient(session, auth)
    elif entry.data.get(CONF_ID_TOKEN) and entry.data.get(CONF_REFRESH_TOKEN):
        # Signed in with cookies, also by an entry from before 0.3.0.
        auth = CookieAuth(session, entry.data[CONF_ID_TOKEN], entry.data[CONF_REFRESH_TOKEN])
        client = PetivityClient(session, auth, auth)
    else:
        raise ConfigEntryAuthFailed("No Petivity sign-in is stored")
    coordinator = PetivityCoordinator(hass, entry, client, auth)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PetivityConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

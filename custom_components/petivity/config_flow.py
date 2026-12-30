"""Config flow for Petivity."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    PetivityAuthError,
    PetivityClient,
    PetivityError,
    PetivityMfaCodeError,
    PetivityMfaRequired,
    jwt_expiry,
)
from .const import (
    CONF_DPOP_KEY,
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from .cookie_auth import CookieAuth
from .purina_auth import PurinaAuth

_LOGGER = logging.getLogger(__name__)

CONF_METHOD = "method"
CONF_CODE = "code"
MFA = "mfa"


def _schema(defaults: Mapping[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Required(CONF_EMAIL, default=defaults.get(CONF_EMAIL, "")): str,
            vol.Required(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
    )


COOKIE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ID_TOKEN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        vol.Required(CONF_REFRESH_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)
COOKIE_PLACEHOLDERS = {"login_url": "https://api.petivity.com/"}


class PetivityConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Petivity."""

    VERSION = 1

    def __init__(self) -> None:
        self._mfa: tuple[PurinaAuth, aiohttp.ClientSession, dict[str, Any]] | None = None

    async def _validate(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], str | None, dict[str, str]]:
        """Sign in and return (errors, household id, data to store).

        If Purina asks for a phone code, errors is {"base": MFA} and the
        sign-in is kept in self._mfa for the code steps.
        """
        self._cancel_mfa()
        # The GraphQL session sends no cookies; the sign-in makes its own
        # cookie-jar session. This one is created without auto cleanup so it
        # can be detached (Home Assistant forbids closing its sessions).
        session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar()
        )
        auth = PurinaAuth(self.hass, session, user_input[CONF_EMAIL], user_input[CONF_PASSWORD])
        try:
            await auth.async_login(interactive=True)
            return await self._household(auth, session, user_input)
        except PetivityMfaRequired:
            self._mfa = (auth, session, user_input)
            return {"base": MFA}, None, {}
        except PetivityAuthError:
            return {"base": "invalid_auth"}, None, {}
        except PetivityError:
            _LOGGER.exception("Could not reach Petivity")
            return {"base": "cannot_connect"}, None, {}
        finally:
            # Also when the sign-in is cancelled; only a code step keeps it.
            if self._mfa is None:
                session.detach()

    async def _household(
        self, auth: PurinaAuth, session: aiohttp.ClientSession, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], str | None, dict[str, str]]:
        """Read the household with a signed-in auth, then detach its session."""
        try:
            household = await PetivityClient(session, auth).async_get_household()
        except PetivityAuthError:
            return {"base": "invalid_auth"}, None, {}
        except PetivityError:
            _LOGGER.exception("Could not reach Petivity")
            return {"base": "cannot_connect"}, None, {}
        finally:
            session.detach()
        data = {
            CONF_EMAIL: user_input[CONF_EMAIL],
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            CONF_ID_TOKEN: auth.id_token,
            CONF_REFRESH_TOKEN: auth.refresh_token,
            CONF_DPOP_KEY: auth.dpop_key_pem,
        }
        return {}, household["id"], data

    def _cancel_mfa(self) -> None:
        if self._mfa is not None:
            auth, session, _ = self._mfa
            auth.async_cancel_mfa()
            session.detach()
            self._mfa = None

    def async_remove(self) -> None:
        """The flow was closed: drop a sign-in waiting for its code."""
        self._cancel_mfa()

    async def _finish(self, household_id: str, data: dict[str, str]) -> ConfigFlowResult:
        await self.async_set_unique_id(household_id)
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Petivity", data=data)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how to sign in."""
        return self.async_show_menu(step_id="user", menu_options=["password", "cookies"])

    async def async_step_cookies(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in with two browser cookies, for an account without a password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, household_id, data = await self._validate_cookies(user_input)
            if not errors:
                return await self._finish(household_id, data)
        return self.async_show_form(
            step_id="cookies",
            data_schema=COOKIE_SCHEMA,
            errors=errors,
            description_placeholders=COOKIE_PLACEHOLDERS,
        )

    async def _validate_cookies(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], str | None, dict[str, str]]:
        """Return (errors, household id, data to store) for a pair of cookies."""
        session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar()
        )
        auth = CookieAuth(session, user_input[CONF_ID_TOKEN], user_input[CONF_REFRESH_TOKEN])
        try:
            if not jwt_expiry(auth.id_token):
                # Petivity answers a mangled token with HTTP 500, so stop here.
                return {"base": "invalid_cookies"}, None, {}
            # Renew at once: it proves the refresh token works too.
            await auth.async_id_token(force=True)
            household = await PetivityClient(session, auth, auth).async_get_household()
        except PetivityAuthError:
            return {"base": "invalid_cookies"}, None, {}
        except PetivityError:
            _LOGGER.exception("Could not reach Petivity")
            return {"base": "cannot_connect"}, None, {}
        finally:
            session.detach()
        data = {CONF_ID_TOKEN: auth.id_token, CONF_REFRESH_TOKEN: auth.refresh_token}
        return {}, household["id"], data

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in with the email and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, household_id, data = await self._validate(user_input)
            if errors.get("base") == MFA:
                return await self._mfa_step()
            if not errors:
                return await self._finish(household_id, data)
        return self.async_show_form(step_id="password", data_schema=_schema(user_input), errors=errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        # Reopening the menu calls this step without data, so read the entry.
        if CONF_EMAIL in self._get_reauth_entry().data:
            return await self.async_step_reauth_confirm()
        return self.async_show_menu(
            step_id="reauth", menu_options=["cookies", "reauth_confirm"]
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, household_id, data = await self._validate(user_input)
            if errors.get("base") == MFA:
                return await self._mfa_step()
            if not errors:
                return await self._finish(household_id, data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_schema(self._get_reauth_entry().data),
            errors=errors,
        )

    async def _mfa_step(self) -> ConfigFlowResult:
        """Ask how to send the code, or for the code if Purina already sent it."""
        if self._mfa is not None and self._mfa[0].mfa_code_sent:
            return await self.async_step_mfa_code()
        return await self.async_step_mfa_method()

    async def async_step_mfa_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Purina asks for a code: choose a call or a text message."""
        errors: dict[str, str] = {}
        if user_input is not None and self._mfa is not None:
            try:
                await self._mfa[0].async_send_code(user_input[CONF_METHOD])
            except PetivityError:
                _LOGGER.exception("Could not ask Purina to send the code")
                errors["base"] = "code_not_sent"
            else:
                return await self.async_step_mfa_code()
        return self.async_show_form(
            step_id="mfa_method",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_METHOD, default="voice"): SelectSelector(
                        SelectSelectorConfig(
                            options=["voice", "sms"],
                            mode=SelectSelectorMode.LIST,
                            translation_key="mfa_method",
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_mfa_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter the code Purina sent."""
        errors: dict[str, str] = {}
        if user_input is not None and self._mfa is not None:
            auth, session, credentials = self._mfa
            try:
                await auth.async_verify_code(user_input[CONF_CODE])
            except PetivityMfaCodeError:
                errors["base"] = "invalid_code"
            except PetivityError:
                _LOGGER.exception("Purina did not finish the sign-in after the code")
                self._cancel_mfa()
                return self.async_abort(reason="mfa_failed")
            else:
                self._mfa = None
                errors, household_id, data = await self._household(auth, session, credentials)
                if errors:
                    return self.async_abort(reason=errors["base"])
                return await self._finish(household_id, data)
        return self.async_show_form(
            step_id="mfa_code",
            data_schema=vol.Schema({vol.Required(CONF_CODE): str}),
            errors=errors,
        )

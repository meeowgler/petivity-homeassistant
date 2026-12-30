"""Petivity session from two browser cookies, for accounts without a password.

An account that only uses Sign in with Apple or Google has no password to give
``purina_auth``. Its owner signs in at api.petivity.com in a browser instead
and hands over the two cookies that page creates:

- ``id_token``: valid for an hour, and what the GraphQL API takes as ``jwt``;
- ``refresh_token``: only Petivity's own server can redeem it.

So the cookies go along with every request, and the renewed ones the server
sends back are kept. When the refresh token runs out (seen after 30 days), new
cookies are needed and Home Assistant asks for them.
"""

from __future__ import annotations

import asyncio
from http.cookies import SimpleCookie
import time

import aiohttp

from .api import PetivityAuthError, async_graphql, jwt_expiry

QUERY_AUTHENTICATED = "query PetivityAuthenticated { authenticated }"

# Renew this long before the ID token expires.
_TOKEN_MARGIN = 300


def clean_cookie(name: str, value: str) -> str:
    """Accept a cookie pasted with its name, quotes or a trailing semicolon."""
    return value.strip().removeprefix(f"{name}=").strip().strip(";\"'").strip()


class CookieAuth:
    """Hand out the ID token from the cookies, and let Petivity renew them."""

    # Only a password sign-in has a DPoP key.
    dpop_key_pem = None

    def __init__(self, session: aiohttp.ClientSession, id_token: str, refresh_token: str) -> None:
        self._session = session
        self.id_token = clean_cookie("id_token", id_token)
        self.refresh_token = clean_cookie("refresh_token", refresh_token)
        self._lock = asyncio.Lock()

    @property
    def cookie_header(self) -> str:
        return f"id_token={self.id_token}; refresh_token={self.refresh_token}"

    def absorb(self, resp: aiohttp.ClientResponse) -> None:
        """Keep the renewed cookies the server sends back."""
        for header in resp.headers.getall("Set-Cookie", []):
            cookie: SimpleCookie = SimpleCookie()
            cookie.load(header)
            for name in ("id_token", "refresh_token"):
                if name in cookie and cookie[name].value:
                    setattr(self, name, cookie[name].value)

    async def async_id_token(self, *, force: bool = False) -> str:
        """Return a usable ID token, renewing the cookies when needed."""
        async with self._lock:
            if force or time.time() > jwt_expiry(self.id_token) - _TOKEN_MARGIN:
                body = await async_graphql(self._session, QUERY_AUTHENTICATED, {}, self)
                if not (body.get("data") or {}).get("authenticated"):
                    raise PetivityAuthError("Petivity no longer accepts these cookies")
            return self.id_token

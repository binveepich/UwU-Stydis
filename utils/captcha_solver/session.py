"""Authenticated owobot.com session used by the captcha verify call (Blocker 1).

OwO binds a solved captcha token to the Discord account that owns the session, so the verify
POST must carry the same owobot.com cookies the web flow obtained. This module ports the
authentication path that used to live in ``captcha_resolver/web_solver.py``:

  Step A. POST https://discord.com/api/v9/oauth2/authorize with the Discord user token.
          The JSON response has a ``location`` field: the redirect back to owobot.com.
  Step B. GET that redirect (aiohttp stores the Set-Cookie headers of the chain).
  Step C. GET https://owobot.com/captcha (may set additional cookies).
  Step D. GET https://owobot.com/api/auth: 200 + a non-empty JSON body = authenticated.

The resulting ``aiohttp.ClientSession`` is cached per ``user_id`` and reused by later episodes
until ``/api/auth`` says the cookies are stale; only then is the OAuth flow repeated. The
session is never closed by the failover state machine (the DM watcher and the next episode
reuse it) -- it lives for the process lifetime, on the captcha event loop.

Secrecy: the Discord token is sent but never logged; neither are cookie values, the redirect
URL or any response body. Error messages only carry the step letter and a static reason.
"""
from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

from .base import log_error, log_info

OWO_CLIENT_ID = "408785106942164992"
OWO_ORIGIN = "https://owobot.com"
OWO_AUTHORIZE_URL = (
    "https://discord.com/api/v9/oauth2/authorize"
    "?client_id=" + OWO_CLIENT_ID +
    "&response_type=code"
    "&redirect_uri=" + OWO_ORIGIN + "/api/auth/discord/redirect"
    "&scope=identify guilds"
)
OWO_CAPTCHA_URL = OWO_ORIGIN + "/captcha"
OWO_AUTH_API = OWO_ORIGIN + "/api/auth"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Per-request budgets required by the hardening spec.
TIMEOUT_AUTHORIZE = aiohttp.ClientTimeout(total=15)     # Step A
TIMEOUT_REDIRECT = aiohttp.ClientTimeout(total=15)      # Step B
TIMEOUT_PAGE = aiohttp.ClientTimeout(total=10)          # Step C
TIMEOUT_AUTH_CHECK = aiohttp.ClientTimeout(total=10)    # Step D / cache validation

OAUTH_BODY = {
    "authorize": True,
    "integration_type": 0,
    "permissions": "0",
    "location_context": {
        "guild_id": "10000",
        "channel_id": "10000",
        "channel_type": 10000,
    },
}


class SessionAuthError(Exception):
    """OAuth/session setup failed.

    ``str(exc)`` is safe to log: it carries only the step letter and a static reason (for
    example ``"step=D empty_body"``). It never contains the Discord token, a cookie or a URL.
    """

    def __init__(self, step: str, detail: str):
        self.step = step
        self.detail = detail
        super().__init__("step=%s %s" % (step, detail))


def _new_session() -> aiohttp.ClientSession:
    """Create the aiohttp session the OAuth flow runs on (one per user, cached)."""
    return aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(),
        headers={"User-Agent": USER_AGENT},
    )


def _is_owo_redirect(url: str) -> bool:
    """True only for https URLs on owobot.com (the redirect target is server-controlled)."""
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError):
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "owobot.com" or host.endswith(".owobot.com"))


def _log_auth_exception(step: str, exc: BaseException) -> None:
    # class name only: exception text of aiohttp may contain the request URL (and thus the
    # OAuth code / cookie values)
    log_error("[captcha] owo_session_auth_failed step=%s error=%s"
              % (step, type(exc).__name__))


class OwoSessionManager:
    """Per-user authenticated session cache (in-memory, process lifetime)."""

    def __init__(self):
        self._sessions: Dict[str, aiohttp.ClientSession] = {}
        self._cookie_cache: Dict[str, Any] = {}

    # ---- public -----------------------------------------------------------------------
    async def get_session(self, bot, discord_token: str, user_id: str) -> aiohttp.ClientSession:
        if not discord_token:
            raise SessionAuthError("A", "missing_discord_token")

        key = str(user_id or "")
        session = self._sessions.get(key)
        if session is not None and not getattr(session, "closed", False):
            if await self._cached_session_ok(session, key):
                log_info("[captcha] owo_session_cache_hit user_id_present=%s" % bool(key))
                return session
            log_info("[captcha] owo_session_cache_stale, re-authenticating")
            self._clear_cookies(session)

        session = _new_session()
        self._sessions[key] = session
        await self._authenticate(session, discord_token)
        # step 3 of the spec: remember the authenticated cookie jar (never logged)
        self._cookie_cache[key] = session.cookie_jar.filter_cookies(URL(OWO_ORIGIN))
        return session

    # ---- cache validation -------------------------------------------------------------
    async def _cached_session_ok(self, session, key: str) -> bool:
        if not self._cookie_cache.get(key):
            return False
        try:
            async with session.get(OWO_AUTH_API, timeout=TIMEOUT_AUTH_CHECK) as resp:
                if resp.status != 200:
                    return False
                body = await resp.json(content_type=None)
                return bool(body)
        except Exception:
            return False

    # ---- OAuth flow (steps A-D) -------------------------------------------------------
    async def _authenticate(self, session, discord_token: str) -> None:
        # step 2 of the spec: never mix cookies from a previous (stale) login
        self._clear_cookies(session)

        # ── Step A: Discord OAuth2 authorize ──
        data = await self._request_json("A", session.post(
            OWO_AUTHORIZE_URL,
            json=OAUTH_BODY,
            headers={
                "Authorization": discord_token,      # sent, never logged
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=TIMEOUT_AUTHORIZE,
        ))
        location = data.get("location") if isinstance(data, dict) else None
        if not isinstance(location, str) or not location:
            raise SessionAuthError("A", "no_location")
        if not _is_owo_redirect(location):
            raise SessionAuthError("B", "unexpected_redirect_host")

        # ── Step B: follow the redirect back to owobot.com (sets the session cookies) ──
        await self._request_ok("B", session.get(
            location, timeout=TIMEOUT_REDIRECT, allow_redirects=True))

        # ── Step C: captcha page ──
        await self._request_ok("C", session.get(OWO_CAPTCHA_URL, timeout=TIMEOUT_PAGE))

        # ── Step D: the session is authenticated ──
        body = await self._request_json("D", session.get(
            OWO_AUTH_API, timeout=TIMEOUT_AUTH_CHECK))
        if not body:
            raise SessionAuthError("D", "empty_body")

    # ---- request helpers ---------------------------------------------------------------
    @staticmethod
    async def _request_json(step: str, request) -> Any:
        try:
            async with request as resp:
                if resp.status != 200:
                    raise SessionAuthError(step, "http_%s" % resp.status)
                return await resp.json(content_type=None)
        except SessionAuthError:
            raise
        except Exception as exc:
            _log_auth_exception(step, exc)
            raise SessionAuthError(step, "error_%s" % type(exc).__name__) from None

    @staticmethod
    async def _request_ok(step: str, request) -> None:
        try:
            async with request as resp:
                if resp.status != 200:
                    raise SessionAuthError(step, "http_%s" % resp.status)
        except SessionAuthError:
            raise
        except Exception as exc:
            _log_auth_exception(step, exc)
            raise SessionAuthError(step, "error_%s" % type(exc).__name__) from None

    @staticmethod
    def _clear_cookies(session) -> None:
        try:
            session.cookie_jar.clear()
        except Exception:
            pass


_DEFAULT_MANAGER = OwoSessionManager()


def _manager_for(bot) -> OwoSessionManager:
    """The manager that belongs to this bot (so two accounts never share cookies)."""
    if bot is None:
        return _DEFAULT_MANAGER
    manager = getattr(bot, "_owo_session_manager", None)
    if isinstance(manager, OwoSessionManager):
        return manager
    manager = OwoSessionManager()
    try:
        bot._owo_session_manager = manager
    except Exception:
        return _DEFAULT_MANAGER
    return manager


async def prepare_owo_session(bot, discord_token: str, user_id: str) -> aiohttp.ClientSession:
    """Return an owobot.com session authenticated as ``user_id`` (cached, cookies reused).

    Raises :class:`SessionAuthError` when the OAuth flow or the session check fails. The caller
    (``run_failover``) turns that into ``CaptchaStatus.NEEDS_HUMAN``.
    """
    return await _manager_for(bot).get_session(bot, discord_token, user_id)

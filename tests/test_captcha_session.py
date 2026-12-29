"""Blocker 1 tests: authenticated owobot.com session (utils/captcha_solver/session.py).

The OAuth flow is driven against a fake aiohttp session; no network, no real Discord token.
"""
from __future__ import annotations

import asyncio
import types

import aiohttp
import pytest
from yarl import URL

from utils.captcha_solver import failover
from utils.captcha_solver import session as session_module
from utils.captcha_solver.base import (
    CaptchaProvider,
    CaptchaStatus,
    ProviderResult,
    VerifyResult,
)
from utils.captcha_solver.config_loader import (
    CaptchaConfig,
    DmConfirmationConfig,
    ProviderConfig,
    VerifyConfig,
)
from utils.captcha_solver.failover import run_failover
from utils.captcha_solver.session import SessionAuthError, prepare_owo_session

AUTHORIZE_URL = session_module.OWO_AUTHORIZE_URL
REDIRECT_URL = "https://owobot.com/api/auth/discord/redirect?code=test-code"
CAPTCHA_URL = session_module.OWO_CAPTCHA_URL
AUTH_API = session_module.OWO_AUTH_API
VERIFY_URL = "https://owobot.com/api/captcha/verify"
COOKIE_VALUE = "cookie-value-for-tests"


class _Response:
    def __init__(self, status=200, body=None, text=""):
        self.status = status
        self._body = body
        self._text = text

    async def json(self, content_type=None):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _Ctx:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class FakeOWOSession:
    """Minimal aiohttp.ClientSession double: routes by URL and simulates Set-Cookie."""

    def __init__(self, routes):
        self.routes = {url: list(items) for url, items in routes.items()}
        self._cookie_jar = None            # aiohttp.CookieJar needs a running loop: create lazily
        self.closed = False
        self.calls = []

    @property
    def cookie_jar(self):
        if self._cookie_jar is None:
            self._cookie_jar = aiohttp.CookieJar()
        return self._cookie_jar

    def _pick(self, url):
        queue = self.routes.get(url)
        if not queue:
            raise AssertionError("unexpected request to %s" % url)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return _Ctx(self._pick(url))

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url == REDIRECT_URL:
            # the real redirect response carries Set-Cookie for owobot.com
            self.cookie_jar.update_cookies({"owo_session": COOKIE_VALUE},
                                           response_url=URL("https://owobot.com"))
        return _Ctx(self._pick(url))

    def methods(self):
        return [call[0] for call in self.calls]

    def urls(self):
        return [call[1] for call in self.calls]


def success_routes(auth_body=None, auth_status=200):
    return {
        AUTHORIZE_URL: [_Response(200, {"location": REDIRECT_URL})],
        REDIRECT_URL: [_Response(200)],
        CAPTCHA_URL: [_Response(200)],
        AUTH_API: [_Response(auth_status, {"id": "42"} if auth_body is None else auth_body)],
    }


@pytest.fixture
def fake_session(monkeypatch):
    holder = {}

    def install(routes):
        fake = FakeOWOSession(routes)
        holder["session"] = fake
        monkeypatch.setattr(session_module, "_new_session", lambda: fake)
        return fake

    yield install


# ---------------------------------------------------------------------------------------------
# 1. success: session returned with owobot.com cookies
# ---------------------------------------------------------------------------------------------
def test_prepare_returns_session_with_owobot_cookie(fake_session):
    fake = fake_session(success_routes())
    bot = types.SimpleNamespace()

    session = asyncio.run(prepare_owo_session(bot, "discord-token-for-tests", "42"))

    assert session is fake
    jar = session.cookie_jar.filter_cookies(URL("https://owobot.com"))
    assert len(jar) > 0
    assert fake.methods() == ["POST", "GET", "GET", "GET"]
    assert fake.urls() == [AUTHORIZE_URL, REDIRECT_URL, CAPTCHA_URL, AUTH_API]
    # the Discord token is only sent on step A, never on the owobot.com requests
    assert fake.calls[0][2]["headers"]["Authorization"] == "discord-token-for-tests"
    assert all("Authorization" not in call[2].get("headers", {}) for call in fake.calls[1:])
    # per-step timeouts required by the spec
    assert fake.calls[0][2]["timeout"].total == 15
    assert fake.calls[1][2]["timeout"].total == 15
    assert fake.calls[2][2]["timeout"].total == 10
    assert fake.calls[3][2]["timeout"].total == 10


# ---------------------------------------------------------------------------------------------
# 2. step D returns 200 with an empty body -> SessionAuthError mentioning step=D
# ---------------------------------------------------------------------------------------------
def test_empty_auth_body_raises_step_d(fake_session):
    fake_session(success_routes(auth_body={}))
    bot = types.SimpleNamespace()

    with pytest.raises(SessionAuthError) as excinfo:
        asyncio.run(prepare_owo_session(bot, "discord-token-for-tests", "42"))

    assert excinfo.value.step == "D"
    assert "step=D" in str(excinfo.value)
    assert "empty_body" in str(excinfo.value)


# ---------------------------------------------------------------------------------------------
# 3. step A returns 401 -> SessionAuthError, no cookie/redirect attempt
# ---------------------------------------------------------------------------------------------
def test_authorize_401_raises_without_cookie_attempt(fake_session):
    fake = fake_session({AUTHORIZE_URL: [_Response(401)]})
    bot = types.SimpleNamespace()

    with pytest.raises(SessionAuthError) as excinfo:
        asyncio.run(prepare_owo_session(bot, "discord-token-for-tests", "42"))

    assert excinfo.value.step == "A"
    assert "step=A" in str(excinfo.value)
    assert fake.methods() == ["POST"]                     # no redirect / page / api-auth call
    assert len(fake.cookie_jar.filter_cookies(URL("https://owobot.com"))) == 0


# ---------------------------------------------------------------------------------------------
# 4. cache reuse: the second call validates the cached cookies instead of re-authenticating
# ---------------------------------------------------------------------------------------------
def test_cached_session_is_reused_without_step_a(fake_session):
    fake = fake_session(success_routes())
    bot = types.SimpleNamespace()

    first = asyncio.run(prepare_owo_session(bot, "discord-token-for-tests", "42"))
    second = asyncio.run(prepare_owo_session(bot, "discord-token-for-tests", "42"))

    assert first is second is fake
    assert fake.methods().count("POST") == 1              # Step A ran exactly once
    assert fake.urls() == [AUTHORIZE_URL, REDIRECT_URL, CAPTCHA_URL,
                           AUTH_API,                      # step D, first call
                           AUTH_API]                      # cache validation, second call


def test_missing_discord_token_raises_step_a(fake_session):
    fake_session(success_routes())
    with pytest.raises(SessionAuthError) as excinfo:
        asyncio.run(prepare_owo_session(types.SimpleNamespace(), "", "42"))
    assert excinfo.value.step == "A"


# ---------------------------------------------------------------------------------------------
# 5. run_failover: auth failure -> NEEDS_HUMAN, zero provider attempts
# ---------------------------------------------------------------------------------------------
def _cfg(providers=None):
    return CaptchaConfig(
        enabled=True, deadline_seconds=30.0, per_attempt_timeout=55.0,
        verify=VerifyConfig(url=VERIFY_URL),
        dm_confirmation=DmConfirmationConfig(enabled=False, watch_seconds=1.0, phrase="x"),
        providers=providers or [],
        safety_margin_seconds=2.0,
    )


def test_run_failover_auth_failure_is_needs_human(monkeypatch):
    build_calls = []

    async def failing_prepare(bot, discord_token, user_id):
        raise SessionAuthError("D", "empty_body")

    monkeypatch.setattr(failover, "prepare_owo_session", failing_prepare)
    monkeypatch.setattr(failover, "build_providers",
                        lambda cfg: build_calls.append(1) or [])

    result = asyncio.run(run_failover(
        bot=None, discord_token="discord-token-for-tests", user_id="42",
        sitekey="site-key-for-tests", url="https://owobot.com", cfg=_cfg()))

    assert result.status is CaptchaStatus.NEEDS_HUMAN
    assert result.reason == "owo_auth_failed"
    assert result.attempts_used == {}
    assert result.elapsed_seconds == 0.0
    assert build_calls == []                              # no provider was even built


# ---------------------------------------------------------------------------------------------
# 6. run_failover: the same session object reaches every provider and verify_token
# ---------------------------------------------------------------------------------------------
class _RecordingProvider(CaptchaProvider):
    def __init__(self, name, cfg, api_key):
        super().__init__(cfg, api_key)
        self.name = name
        self.seen_sessions = []

    async def solve(self, url, sitekey, deadline):
        self.seen_sessions.append(self.session)
        return ProviderResult(token="token-" + self.name, elapsed=0.01)


def test_run_failover_shares_one_session(monkeypatch):
    shared = object()                    # sentinel: identity is what matters
    providers = [
        _RecordingProvider("one", ProviderConfig(name="one", enabled=True, priority=1,
                                                 max_retries=1, api_key="test-key"), "test-key"),
        _RecordingProvider("two", ProviderConfig(name="two", enabled=True, priority=2,
                                                 max_retries=1, api_key="test-key"), "test-key"),
    ]
    verify_sessions = []

    async def fake_prepare(bot, discord_token, user_id):
        return shared

    async def fake_verify(session, token, cfg, deadline):
        verify_sessions.append(session)
        return VerifyResult(False, 500, "http_500") if len(verify_sessions) == 1 \
            else VerifyResult(True, 200)

    monkeypatch.setattr(failover, "prepare_owo_session", fake_prepare)
    monkeypatch.setattr(failover, "build_providers", lambda cfg: providers)
    monkeypatch.setattr(failover, "verify_token", fake_verify)

    result = asyncio.run(run_failover(
        bot=None, discord_token="discord-token-for-tests", user_id="42",
        sitekey="site-key-for-tests", url="https://owobot.com", cfg=_cfg()))

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "two"
    assert providers[0].seen_sessions == [shared]
    assert providers[1].seen_sessions == [shared]
    assert verify_sessions == [shared, shared]


# ---------------------------------------------------------------------------------------------
# end-to-end: OAuth session -> provider solve -> verify, all on the same session
# ---------------------------------------------------------------------------------------------
def test_end_to_end_episode_uses_the_authenticated_session(fake_session):
    captchaly_url = "https://v1.captchaly.com/hcaptcha"
    routes = success_routes()
    routes[captchaly_url] = [_Response(200, {"token": "solved-token-for-tests"})]
    routes[VERIFY_URL] = [_Response(200, text='{"success": true}')]
    fake = fake_session(routes)

    cfg_obj = CaptchaConfig(
        enabled=True, deadline_seconds=30.0, per_attempt_timeout=55.0,
        verify=VerifyConfig(url=VERIFY_URL, timeout_seconds=10),
        dm_confirmation=DmConfirmationConfig(enabled=False, watch_seconds=1.0, phrase="x"),
        providers=[ProviderConfig(name="captchaly", enabled=True, priority=1, max_retries=3,
                                  api_key="direct-key-for-tests", website_key="site-key",
                                  website_url="https://owobot.com")],
        safety_margin_seconds=2.0,
    )

    result = asyncio.run(run_failover(
        bot=types.SimpleNamespace(), discord_token="discord-token-for-tests",
        user_id="42", sitekey="site-key-for-tests", url="https://owobot.com", cfg=cfg_obj))

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "captchaly"
    # the verify POST went through the SAME (authenticated) session, not a fresh one
    verify_calls = [call for call in fake.calls if call[1] == VERIFY_URL]
    assert len(verify_calls) == 1
    assert "Authorization" not in verify_calls[0][2].get("headers", {})
    # and that session still holds the owobot.com cookie obtained at step B
    assert len(fake.cookie_jar.filter_cookies(URL("https://owobot.com"))) > 0

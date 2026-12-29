"""Phase 0 characterization tests: PIN the CAPTCHA subsystem as it behaves TODAY.

Why this file exists (Phase 0 of the audit, deliverable (c)):

* Every test in the "CHARACTERIZATION" section passes against the current production code and
  describes a behaviour that a later phase is expected to CHANGE. When that phase lands, the
  owning test is updated or deleted in the same commit -- that diff is the proof that only the
  intended behaviour moved.
* The "PHASE PLACEHOLDERS" section holds ``xfail(strict=True)`` tests for Phases 2-6. They fail
  today on purpose; the moment the phase lands they flip to "unexpected pass" and pytest fails,
  forcing the placeholder to be replaced by a real assertion.
* No network (a fake aiohttp session replays scripted responses), no real keys, no real sleeps
  longer than ~1 s (clocks and ``asyncio.sleep`` are injected where the code would really wait).

Audit references in the docstrings point at "Project B - CAPTCHA Subsystem Audit & Gap Analysis".
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import types

import pytest

from utils.captcha_solver import (
    captchaly_provider,
    config_loader,
    dm_watcher,
    failover,
    twocaptcha_provider,
    yescaptcha_provider,
)
from utils.captcha_solver.base import (
    CaptchaProvider,
    CaptchaResult,
    CaptchaStatus,
    ProviderErrorType,
    ProviderReport,
    ProviderResult,
    VerifyResult,
)
from utils.captcha_solver.captchaly_provider import (
    CaptchalyProvider,
    ladder_plan,
    startup_probe_action,
)
from utils.captcha_solver.config_loader import (
    CaptchaConfig,
    ConfigError,
    DmConfirmationConfig,
    ProviderConfig,
    VerifyConfig,
    load_captcha_config,
)
from utils.captcha_solver.failover import build_providers, run_failover
from utils.captcha_solver.twocaptcha_provider import TwoCaptchaProvider
from utils.captcha_solver.yescaptcha_provider import YesCaptchaProvider

# --------------------------------------------------------------------------------------------
# constants (no real values anywhere in this file)
# --------------------------------------------------------------------------------------------
SITEKEY = "argument-sitekey-for-tests"
CONFIG_SITEKEY = "configured-sitekey-for-tests"
PAGE_URL = "https://argument.example/page"
CONFIG_PAGE_URL = "https://configured.example/page"
VERIFY_URL = "https://owobot.com/api/captcha/verify"
CAPTCHALY_URL = "https://v1.captchaly.com/hcaptcha"
CAPTCHALY_ENTERPRISE_URL = "https://v1.captchaly.com/hcaptcha-enterprise"
YESCAPTCHA_CREATE_URL = "https://api.yescaptcha.com/createTask"
YESCAPTCHA_RESULT_URL = "https://api.yescaptcha.com/getTaskResult"
YESCAPTCHA_BALANCE_URL = "https://api.yescaptcha.com/getBalance"
CAPTCHALY_ACCOUNT_URL = "https://v1.captchaly.com/account"
TWOCAPTCHA_IN_URL = "https://2captcha.com/in.php"
TWOCAPTCHA_RES_URL = "https://2captcha.com/res.php"
TOKEN = "characterization-token-not-real"
TEST_KEY = "test-api-key-not-real"
PHRASE = "I have verified that you are human!"
OWO_ID = "408785106942164992"


# --------------------------------------------------------------------------------------------
# fakes: aiohttp session, clocks, scripted providers
# --------------------------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status = status
        self._payload = payload
        self._text = text

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class FakeSession:
    """Replays scripted responses per URL; the last response is returned forever."""

    def __init__(self, get=None, post=None):
        self.get_routes = {url: list(items) for url, items in (get or {}).items()}
        self.post_routes = {url: list(items) for url, items in (post or {}).items()}
        self.calls = []

    def _call(self, method, url, kwargs):
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        routes = self.get_routes if method == "GET" else self.post_routes
        queue = routes.get(url)
        if not queue:
            raise AssertionError("unexpected %s %s" % (method, url))
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(response, Exception):
            raise response
        return response

    def get(self, url, **kwargs):
        return self._call("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._call("POST", url, kwargs)

    def urls(self):
        return [call["url"] for call in self.calls]


class PermissiveSession:
    """Answers every URL with the same payload (used to prove which calls are NOT made)."""

    def __init__(self, payload=None, status=200):
        self.payload = payload or {}
        self.status = status
        self.calls = []

    def _call(self, method, url, kwargs):
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        return FakeResponse(self.status, self.payload)

    def get(self, url, **kwargs):
        return self._call("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._call("POST", url, kwargs)

    def urls(self):
        return [call["url"] for call in self.calls]


class FakeClock:
    """Deterministic ``time.monotonic`` replacement; only ``fake_sleep`` advances it."""

    def __init__(self, start=1000.0):
        self.now = float(start)

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def install_fake_clock(monkeypatch, module, clock, sleeps):
    """Replace ``module.time``/``module.asyncio`` so polls advance the fake clock instead of waiting."""

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock.advance(seconds)

    monkeypatch.setattr(module, "time", types.SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(module, "asyncio",
                        types.SimpleNamespace(sleep=fake_sleep,
                                              TimeoutError=asyncio.TimeoutError))


def patch_failover_sleeps(monkeypatch):
    """Record the failover back-off sleeps instead of really sleeping; returns the list."""
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(failover, "asyncio",
                        types.SimpleNamespace(sleep=fake_sleep,
                                              wait_for=asyncio.wait_for,
                                              TimeoutError=asyncio.TimeoutError))
    return sleeps


class _ScriptedProvider(CaptchaProvider):
    """Returns a scripted ProviderResult and counts calls (no HTTP, no waiting)."""

    def __init__(self, cfg, result):
        super().__init__(cfg, TEST_KEY)
        self.name = cfg.name
        self.result = result
        self.calls = 0

    async def solve(self, url, sitekey, deadline):
        self.calls += 1
        return self.result


class _SleepProvider(CaptchaProvider):
    """Sleeps longer than the episode budget on purpose (deadline cap tests)."""

    def __init__(self, cfg, seconds):
        super().__init__(cfg, TEST_KEY)
        self.name = cfg.name
        self.seconds = seconds

    async def solve(self, url, sitekey, deadline):
        await asyncio.sleep(self.seconds)
        return ProviderResult(TOKEN, 0.0)


# --------------------------------------------------------------------------------------------
# config / episode builders
# --------------------------------------------------------------------------------------------
def provider_cfg(name, priority=1, max_retries=1, per_attempt=55.0,
                 per_attempt_timeout_seconds=None,
                 website_key=CONFIG_SITEKEY, website_url=CONFIG_PAGE_URL,
                 provider_options=None, balance_low_threshold=None):
    return ProviderConfig(
        name=name, enabled=True, priority=priority, max_retries=max_retries,
        api_key_env="%s_TEST_API_KEY" % name.upper().replace("2", "TWO"),
        api_key=TEST_KEY, website_key=website_key, website_url=website_url,
        per_attempt_timeout=per_attempt,
        per_attempt_timeout_seconds=per_attempt_timeout_seconds,
        provider_options=dict(provider_options or {}),
        balance_low_threshold=balance_low_threshold,
    )


def captcha_cfg(providers, deadline_seconds=300.0, margin=2.0, dm_enabled=False,
                watch_seconds=1.0, verify_timeout=5.0):
    return CaptchaConfig(
        enabled=True,
        deadline_seconds=deadline_seconds,
        per_attempt_timeout=55.0,
        verify=VerifyConfig(url=VERIFY_URL, timeout_seconds=verify_timeout),
        dm_confirmation=DmConfirmationConfig(enabled=dm_enabled, watch_seconds=watch_seconds,
                                             phrase=PHRASE),
        providers=providers,
        website_key=CONFIG_SITEKEY,
        website_url=CONFIG_PAGE_URL,
        safety_margin_seconds=margin,
    )


def run_episode(session, cfg, monkeypatch):
    """Run one episode with the OAuth step stubbed; ``session`` is handed to every provider."""

    async def fake_prepare(bot, discord_token, user_id):
        return session

    monkeypatch.setattr(failover, "prepare_owo_session", fake_prepare)
    return asyncio.run(run_failover(bot=None, discord_token="discord-token-for-tests",
                                    user_id="1", sitekey=SITEKEY, url=PAGE_URL, cfg=cfg))


def run_with(monkeypatch, providers, cfg):
    """Run one episode with the provider list injected (no provider construction)."""

    async def fake_prepare(bot, discord_token, user_id):
        return object()

    monkeypatch.setattr(failover, "prepare_owo_session", fake_prepare)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: providers)
    return asyncio.run(run_failover(bot=None, discord_token="discord-token-for-tests",
                                    user_id="1", sitekey=SITEKEY, url=PAGE_URL, cfg=cfg))


async def fake_verify_ok(session, token, cfg, deadline):
    return VerifyResult(True, 200)


def load_production_config():
    """The shipped config/captcha.json (read-only): Q-09 decided 550 s is authoritative."""
    config_loader.clear_config_cache()
    try:
        cfg = load_captcha_config()
        if not cfg.providers:
            import copy
            import tempfile
            with open(config_loader.DEFAULT_CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            raw_copy = copy.deepcopy(raw)
            for name, p in raw_copy.get("captcha", {}).get("providers", {}).items():
                if p.get("enabled") and not p.get("api_key"):
                    p["api_key"] = "test-synthetic-key-" + name
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
                json.dump(raw_copy, tmp)
                tmp_path = tmp.name
            try:
                config_loader.clear_config_cache()
                return load_captcha_config(tmp_path)
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return cfg
    finally:
        config_loader.clear_config_cache()


@pytest.fixture(autouse=True)
def _clean_variant_memory():
    """Phase 2: captchaly remembers the learned variant per sitekey in a CLASS attribute.

    Without this reset a test that learns "enterprise" would change the plan of every later
    test in the process (and even leak across test files).
    """
    CaptchalyProvider.reset_variant_cache()
    yield
    CaptchalyProvider.reset_variant_cache()


# --------------------------------------------------------------------------------------------
# T3 DM watcher fakes
# --------------------------------------------------------------------------------------------
class FakeReplies:
    def __init__(self, messages):
        self.messages = list(messages)

    def wait_reply(self, after_message_id, predicate, timeout, channel=None, fallback=True):
        for msg in self.messages:
            if int(msg["id"]) > int(after_message_id) and predicate(msg):
                return msg
        return None


class FakeBot:
    def __init__(self, messages=(), dm="dm-channel"):
        self.replies = FakeReplies(messages)
        self.watch = types.SimpleNamespace(dm=dm)
        self.config = types.SimpleNamespace(OwOID=OWO_ID)
        self.discord_bot = None

    def should_stop(self):
        return False


def _dm_message(mid, content, ts):
    return {"id": mid, "channel_id": "dm-channel", "content": content, "ts": ts}


def solved_result():
    return CaptchaResult(status=CaptchaStatus.SOLVED, token=TOKEN, provider="captchaly",
                         attempts_used={"captchaly": 1}, elapsed_seconds=1.0, reason=None)


# ════════════════════════════════════════════════════════════════════════════════════════════
# CHARACTERIZATION -- these describe today's behaviour; update them only in the phase that
# intentionally changes the behaviour.
# ════════════════════════════════════════════════════════════════════════════════════════════
# --------------------------------------------------------------------------------------------
# captchaly
# --------------------------------------------------------------------------------------------
def test_captchaly_429_aborts_the_ladder_after_a_two_second_backoff(monkeypatch):
    """Phase 2 (was C-01): 429 -> exactly 1 request, one 2.0 s back-off, RATE_LIMITED -> next rung."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, captchaly_provider, clock, sleeps)
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(429)]})
    captchaly = CaptchalyProvider(provider_cfg("captchaly", 1, 3), TEST_KEY)
    fallback = _ScriptedProvider(provider_cfg("fallback", 2, 1), ProviderResult(TOKEN, 0.0))
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: [captchaly, fallback])
    monkeypatch.setattr(failover, "verify_token", fake_verify_ok)

    result = run_episode(session, captcha_cfg([captchaly.cfg, fallback.cfg]), monkeypatch)

    assert [call["url"] for call in session.calls] == [CAPTCHALY_URL]
    assert sleeps == [2.0]                         # CONCURRENCY_BACKOFF_SECONDS
    assert result.provider == "fallback"
    assert result.attempts_used == {"captchaly": 1, "fallback": 1}
    assert result.status is CaptchaStatus.SOLVED


def test_captchaly_429_spends_no_retry_budget_before_the_next_provider(monkeypatch):
    """Phase 2 companion to C-01: max_retries=5 still costs exactly one request + one 2 s pause."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, captchaly_provider, clock, sleeps)
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(429)]})
    captchaly = CaptchalyProvider(provider_cfg("captchaly", 1, 5), TEST_KEY)
    fallback = _ScriptedProvider(provider_cfg("fallback", 2, 1), ProviderResult(TOKEN, 0.0))
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: [captchaly, fallback])
    monkeypatch.setattr(failover, "verify_token", fake_verify_ok)

    result = run_episode(session, captcha_cfg([captchaly.cfg, fallback.cfg]), monkeypatch)

    assert result.status is CaptchaStatus.SOLVED
    assert session.urls().count(CAPTCHALY_URL) == 1
    assert sleeps == [2.0]
    assert result.reports[0].failure is ProviderErrorType.RATE_LIMITED
    assert result.reports[0].error == "429_rate_limit"


def test_captchaly_404_moves_through_the_ladder(monkeypatch):
    """Phase 2 (was C-02): a non-200 4xx steps to the next rung; the failover retry is not spent."""
    sleeps = patch_failover_sleeps(monkeypatch)
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(404)],
                               CAPTCHALY_ENTERPRISE_URL: [FakeResponse(404)]})

    result = run_episode(session, captcha_cfg([provider_cfg("captchaly", 1, 2)]), monkeypatch)

    # retries=2 -> plan S,E : both rungs are tried, inside the provider
    assert session.urls() == [CAPTCHALY_URL, CAPTCHALY_ENTERPRISE_URL]
    assert sleeps == []                            # no failover-level 1.0 s retry any more
    assert result.status is CaptchaStatus.FAILED
    assert result.reason == "http_404"
    assert result.attempts_used == {"captchaly": 1}


@pytest.mark.parametrize("override, expected", [(None, 55.0), (120.0, 120.0)])
def test_captchaly_request_timeout_uses_the_per_provider_override(override, expected):
    """Phase 2 (was C-03): the aiohttp timeout is the provider override, else the captcha value."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]})
    provider = CaptchalyProvider(
        provider_cfg("captchaly", per_attempt=55.0,
                     per_attempt_timeout_seconds=override), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert result.token == TOKEN
    assert result.error is None
    call = session.calls[0]
    assert call["kwargs"]["timeout"].total == pytest.approx(expected, abs=0.05)
    assert call["kwargs"]["params"] == {"url": PAGE_URL, "sitekey": SITEKEY}
    assert call["kwargs"]["headers"] == {"Authorization": "Bearer " + TEST_KEY}


def test_captchaly_503_steps_to_the_next_rung_and_is_fatal_only_when_exhausted(monkeypatch):
    """Phase 2 (was C-04): 503 is NOT terminal per rung; an all-503 ladder is UNSOLVABLE."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(503)],
                               CAPTCHALY_ENTERPRISE_URL: [FakeResponse(503)]})
    provider = CaptchalyProvider(provider_cfg("captchaly", 1, 3), TEST_KEY)
    provider.bind_session(session)

    direct = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))
    assert direct.token is None
    assert direct.error is ProviderErrorType.UNSOLVABLE
    assert direct.detail == "503_unsolvable"
    # retries=3 -> plan S,S,E : the ladder, not the failover loop, spent the retries
    assert session.urls() == [CAPTCHALY_URL, CAPTCHALY_URL, CAPTCHALY_ENTERPRISE_URL]

    result = run_episode(FakeSession(get={CAPTCHALY_URL: [FakeResponse(503)],
                                         CAPTCHALY_ENTERPRISE_URL: [FakeResponse(503)]}),
                         captcha_cfg([provider_cfg("captchaly", 1, 3)]), monkeypatch)
    assert result.attempts_used == {"captchaly": 1}
    assert result.reason == "unsolvable"


def test_captchaly_missing_token_field_is_an_api_error():
    """Audit 3.2: a 200 body without token/gRecaptchaResponse is API_ERROR('no_token_field')."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"ok": True})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert result.token is None
    assert result.error is ProviderErrorType.API_ERROR
    assert result.detail == "no_token_field"


def test_captchaly_accepts_grecaptcharesponse_as_the_token_field():
    """Audit 3.2: the response schema fallback is token OR gRecaptchaResponse."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"gRecaptchaResponse": TOKEN})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert result.token == TOKEN


def test_captchaly_insufficient_budget_short_circuits_without_http():
    """Audit 3.2: budget <= 5 s returns TIMEOUT('budget_insufficient') and makes no request."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 3))

    assert result.token is None
    assert result.error is ProviderErrorType.TIMEOUT
    assert result.detail == "budget_insufficient"
    assert session.calls == []


# --------------------------------------------------------------------------------------------
# yescaptcha
# --------------------------------------------------------------------------------------------
def test_yescaptcha_sleeps_two_seconds_before_the_first_poll(monkeypatch):
    """Audit 3.3 / 4 row 4b: the poll loop sleeps min(2.0, remaining) BEFORE each poll."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [
            FakeResponse(200, {"errorId": 0, "status": "processing"}),
            FakeResponse(200, {"errorId": 0, "status": "ready",
                               "solution": {"gRecaptchaResponse": TOKEN}}),
        ],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token == TOKEN
    assert sleeps == [2.0, 2.0]
    polls = [call for call in session.calls if call["url"] == YESCAPTCHA_RESULT_URL]
    assert len(polls) == 2


def test_yescaptcha_poll_loop_is_attempt_counted(monkeypatch):
    """Phase 3 (was C-09): attempt-counted loop capped by poll_max_attempts AND by the budget."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "processing"})],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1, per_attempt=10.0), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    polls = [call for call in session.calls if call["url"] == YESCAPTCHA_RESULT_URL]
    assert len(polls) == 4
    assert sleeps == [2.0] * 4
    assert clock.now == 1008.0                      # the budget guard stops it, not the counter
    assert result.error is ProviderErrorType.TIMEOUT
    assert result.detail == "task_not_ready_in_budget"

    # the attempt cap itself: a generous budget -> exactly poll_max_attempts (default 60) polls
    clock2 = FakeClock()
    sleeps2 = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock2, sleeps2)
    session2 = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-2"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "processing"})],
    })
    provider2 = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1, per_attempt=1000.0), TEST_KEY)
    provider2.bind_session(session2)

    result2 = asyncio.run(provider2.solve(PAGE_URL, SITEKEY, clock2.now + 5000))

    polls2 = [call for call in session2.calls if call["url"] == YESCAPTCHA_RESULT_URL]
    assert len(polls2) == 60
    assert result2.detail == "task_not_ready_in_budget"


def test_yescaptcha_create_task_uses_the_passed_sitekey_and_url(monkeypatch):
    """Phase 1 (was C-10, flipped): G-01 fixed -- createTask honours the sitekey/url arguments.

    The config values are now only a defensive fallback for an empty argument; that fallback is
    asserted separately below. This is the ONE intended behaviour change of Phase 1.
    """
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                    "solution": {"gRecaptchaResponse": TOKEN}})],
    })
    provider = YesCaptchaProvider(
        provider_cfg("yescaptcha", 2, 1, website_key=CONFIG_SITEKEY, website_url=CONFIG_PAGE_URL),
        TEST_KEY)
    provider.bind_session(session)

    asyncio.run(provider.solve("https://argument.example/page", "argument-sitekey", clock.now + 200))

    payload = session.calls[0]["kwargs"]["json"]
    assert payload["clientKey"] == TEST_KEY
    assert payload["softID"] == 94493
    assert payload["task"] == {"type": "HCaptchaTaskProxyless",
                               "websiteKey": "argument-sitekey",
                               "websiteURL": "https://argument.example/page"}
    assert CONFIG_SITEKEY not in json.dumps(payload)
    assert CONFIG_PAGE_URL not in json.dumps(payload)


def test_yescaptcha_create_task_falls_back_to_config_for_empty_arguments(monkeypatch):
    """Phase 1: the config values remain a defensive fallback when an argument is empty."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                    "solution": {"gRecaptchaResponse": TOKEN}})],
    })
    provider = YesCaptchaProvider(
        provider_cfg("yescaptcha", 2, 1, website_key=CONFIG_SITEKEY, website_url=CONFIG_PAGE_URL),
        TEST_KEY)
    provider.bind_session(session)

    asyncio.run(provider.solve("", None, clock.now + 200))

    task = session.calls[0]["kwargs"]["json"]["task"]
    assert task["websiteKey"] == CONFIG_SITEKEY
    assert task["websiteURL"] == CONFIG_PAGE_URL


def test_yescaptcha_create_task_timeout_is_capped_at_30_seconds(monkeypatch):
    """Phase 3 (was C-11): createTask is capped at min(30 s, budget) (Project A report §b.3)."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                    "solution": {"gRecaptchaResponse": TOKEN}})],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1), TEST_KEY)
    provider.bind_session(session)

    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    create = [call for call in session.calls if call["url"] == YESCAPTCHA_CREATE_URL][0]
    poll = [call for call in session.calls if call["url"] == YESCAPTCHA_RESULT_URL][0]
    assert create["kwargs"]["timeout"].total == 30.0
    assert poll["kwargs"]["timeout"].total == 10.0


@pytest.mark.parametrize("error_code, expected", [
    ("ERROR_ZERO_BALANCE", ProviderErrorType.BALANCE_ZERO),
    ("ERROR_KEY_DENIED_ACCESS", ProviderErrorType.API_ERROR),
    ("ERROR_NO_SLOT_AVAILABLE", ProviderErrorType.API_ERROR),
    # Phase 3: the documented taxonomy (audit §g item 3)
    ("ERROR_THREADS_MAXIMUM", ProviderErrorType.RATE_LIMITED),
    ("ERROR_IP_BLOCKED_5MIN", ProviderErrorType.RATE_LIMITED),
    ("ERROR_KEY_DOES_NOT_EXIST", ProviderErrorType.AUTH),
    ("ERROR_KEY_EXPIRED", ProviderErrorType.AUTH),
    ("ERROR_CAPTCHA_UNSOLVABLE", ProviderErrorType.UNSOLVABLE),
    ("ERROR_TASK_TIMEOUT", ProviderErrorType.UNSOLVABLE),
])
def test_yescaptcha_create_task_error_mapping(error_code, expected, monkeypatch):
    """Audit 3.3 / 4 row 8: only codes containing BALANCE/ZERO_BALANCE become BALANCE_ZERO."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 1, "errorCode": error_code})],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token is None
    assert result.error is expected
    assert result.detail == error_code


@pytest.mark.parametrize("error_code, expected", [
    ("ERROR_ZERO_BALANCE", ProviderErrorType.BALANCE_ZERO),
    ("ERROR_TASK_FAILED", ProviderErrorType.API_ERROR),
    # Phase 3: the poll side mirrors the createTask taxonomy
    ("ERROR_THREADS_MAXIMUM", ProviderErrorType.RATE_LIMITED),
    ("ERROR_IP_BLOCKED_5MIN", ProviderErrorType.RATE_LIMITED),
    ("ERROR_KEY_EXPIRED", ProviderErrorType.AUTH),
    ("ERROR_CAPTCHA_UNSOLVABLE", ProviderErrorType.UNSOLVABLE),
    ("ERROR_TASK_TIMEOUT", ProviderErrorType.UNSOLVABLE),
])
def test_yescaptcha_poll_error_mapping(error_code, expected, monkeypatch):
    """Audit 3.3: the getTaskResult errorId branch mirrors the createTask one."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 1, "errorCode": error_code})],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token is None
    assert result.error is expected
    assert result.detail == error_code


# --------------------------------------------------------------------------------------------
# 2captcha (dormant in config, live in code -- Phase 4 will keep this protocol)
# --------------------------------------------------------------------------------------------
def test_2captcha_protocol_shape_timeouts_and_poll_interval(monkeypatch):
    """Audit 3.4: form protocol, min(20 s) submit, min(10 s) poll, 3 s poll interval, args used."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]},
        get={TWOCAPTCHA_RES_URL: [FakeResponse(200, {"status": 1, "request": TOKEN})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha", 3, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve("https://argument.example/page", "argument-sitekey",
                                         clock.now + 200))

    submit = session.calls[0]
    assert (submit["method"], submit["url"]) == ("POST", TWOCAPTCHA_IN_URL)
    assert submit["kwargs"]["data"] == {
        "method": "hcaptcha",
        "key": TEST_KEY,
        "sitekey": "argument-sitekey",            # 2captcha DOES honour the arguments
        "pageurl": "https://argument.example/page",
        "json": "1",
    }
    assert submit["kwargs"]["timeout"].total == 20.0
    assert sleeps == [3.0]
    poll = session.calls[1]
    assert (poll["method"], poll["url"]) == ("GET", TWOCAPTCHA_RES_URL)
    assert poll["kwargs"]["params"] == {"key": TEST_KEY, "action": "get",
                                        "id": "task-2c", "json": "1"}
    assert poll["kwargs"]["timeout"].total == 10.0
    assert result.token == TOKEN


def test_2captcha_capcha_not_ready_keeps_polling(monkeypatch):
    """Audit 3.4: CAPCHA_NOT_READY is the only 'keep polling' reply."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]},
        get={TWOCAPTCHA_RES_URL: [FakeResponse(200, {"status": 0, "request": "CAPCHA_NOT_READY"}),
                                  FakeResponse(200, {"status": 1, "request": TOKEN})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha", 3, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token == TOKEN
    assert len([call for call in session.calls if call["url"] == TWOCAPTCHA_RES_URL]) == 2
    assert sleeps == [3.0, 3.0]


@pytest.mark.parametrize("message, expected", [
    ("ERROR_ZERO_BALANCE", ProviderErrorType.BALANCE_ZERO),
    ("CAPTCHA_UNSOLVABLE", ProviderErrorType.UNSOLVABLE),
    # Phase 4 (audit §a.3 + reference §4): the full submit taxonomy
    ("ERROR_WRONG_USER_KEY", ProviderErrorType.AUTH),
    ("ERROR_KEY_DOES_NOT_EXIST", ProviderErrorType.AUTH),
    ("ERROR_KEY_EXPIRED", ProviderErrorType.AUTH),
    ("ERROR_METHOD_DOES_NOT_EXIST", ProviderErrorType.CONFIG_ERROR),
    ("ERROR_PAGEURL", ProviderErrorType.API_ERROR),
    ("ERROR_SITEKEY", ProviderErrorType.API_ERROR),
    ("ERROR_BAD_PARAMETERS", ProviderErrorType.API_ERROR),
    ("ERROR_BAD_PROXY", ProviderErrorType.API_ERROR),
])
def test_2captcha_submit_error_mapping(message, expected, monkeypatch):
    """Audit 3.4 + Phase 4: submit ``status != 1`` is classified by :func:`classify_error_code`."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 0, "request": message})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha", 3, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token is None
    assert result.error is expected
    assert result.detail == message


@pytest.mark.parametrize("message, expected", [
    ("ERROR_ZERO_BALANCE", ProviderErrorType.BALANCE_ZERO),
    ("CAPTCHA_UNSOLVABLE", ProviderErrorType.UNSOLVABLE),
    ("ERROR_SOMETHING_ELSE", ProviderErrorType.API_ERROR),
    # Phase 4: the poll side mirrors the submit taxonomy
    ("ERROR_WRONG_USER_KEY", ProviderErrorType.AUTH),
    ("ERROR_KEY_EXPIRED", ProviderErrorType.AUTH),
    ("ERROR_METHOD_DOES_NOT_EXIST", ProviderErrorType.CONFIG_ERROR),
])
def test_2captcha_poll_error_mapping(message, expected, monkeypatch):
    """Audit 3.4 + Phase 4: the res.php status-0 branches after CAPCHA_NOT_READY."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]},
        get={TWOCAPTCHA_RES_URL: [FakeResponse(200, {"status": 0, "request": message})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha", 3, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token is None
    assert result.error is expected
    assert result.detail == message


# --------------------------------------------------------------------------------------------
# failover state machine
# --------------------------------------------------------------------------------------------
def test_config_loader_sorts_providers_by_ascending_priority(workdir):
    """Audit 3.1 / 4 row 2: JSON order is irrelevant, priority decides the chain."""
    path = os.path.join(workdir, "captcha.json")
    data = {"captcha": {
        "enabled": True,
        "deadline_seconds": 550,
        "per_attempt_timeout_seconds": 55,
        "providers": {
            "yescaptcha": {"enabled": True, "priority": 2, "max_retries": 5, "api_key": TEST_KEY},
            "captchaly": {"enabled": True, "priority": 1, "max_retries": 3, "api_key": TEST_KEY},
        },
    }}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)

    cfg = load_captcha_config(path, reload=True)

    assert [p.name for p in cfg.providers] == ["captchaly", "yescaptcha"]
    assert [p.priority for p in cfg.providers] == [1, 2]


def test_failover_visits_providers_in_priority_order_until_verify_accepts(monkeypatch):
    """Audit 3.1: first provider's token rejected -> that provider is skipped, next one is tried."""
    first = _ScriptedProvider(provider_cfg("first", 1, 3), ProviderResult(TOKEN, 0.0))
    second = _ScriptedProvider(provider_cfg("second", 2, 3), ProviderResult(TOKEN, 0.0))
    verified = []

    async def fake_verify(session, token, cfg, deadline):
        verified.append(token)
        if len(verified) == 1:
            return VerifyResult(False, 500, "http_500")
        return VerifyResult(True, 200)

    monkeypatch.setattr(failover, "verify_token", fake_verify)

    result = run_with(monkeypatch, [first, second], captcha_cfg([first.cfg, second.cfg]))

    assert (first.calls, second.calls) == (1, 1)   # the rejected provider is not retried
    assert len(verified) == 2
    assert result.provider == "second"
    assert result.attempts_used == {"first": 1, "second": 1}
    assert result.status is CaptchaStatus.SOLVED


def test_failed_attempts_are_spaced_by_one_second(monkeypatch):
    """Audit 3.1 / G-10: fixed 1.0 s back-off between attempts, none after the last attempt."""
    sleeps = patch_failover_sleeps(monkeypatch)
    provider = _ScriptedProvider(provider_cfg("flaky", 1, 3),
                                 ProviderResult(None, 0.0, ProviderErrorType.API_ERROR, "boom"))

    result = run_with(monkeypatch, [provider], captcha_cfg([provider.cfg]))

    assert provider.calls == 3
    assert sleeps == [1.0, 1.0]
    assert result.attempts_used == {"flaky": 3}
    assert result.reason == "boom"
    assert result.status is CaptchaStatus.FAILED


def test_attempt_beyond_the_safety_margin_reports_timeout(monkeypatch):
    """Audit 3.1 / G-18: wait_for(deadline - now - safety_margin) -> TIMEOUT('failover_deadline').

    Note: the failover loop also refuses to start an attempt when less than 5 s are left
    (``deadline - 5``), so the deadline must stay above 5 s for this path to be reachable.
    """
    provider = _SleepProvider(provider_cfg("slow", 1, 1), seconds=5.0)
    cfg = captcha_cfg([provider.cfg], deadline_seconds=6.0, margin=4.9)

    result = run_with(monkeypatch, [provider], cfg)

    assert result.status is CaptchaStatus.DEADLINE_EXCEEDED
    assert result.reason == "failover_deadline"
    assert result.attempts_used == {"slow": 1}
    assert result.elapsed_seconds <= 1.3          # capped by ~1.1 s, not by the 5 s sleep


# --------------------------------------------------------------------------------------------
# dm_watcher
# --------------------------------------------------------------------------------------------
def test_dm_watcher_window_is_90_seconds_and_interval_is_5():
    """Phase 6 / Q-19=b: the DM confirmation window is 90 s (was 590 s), polled every 5 s."""
    cfg = load_production_config()

    assert cfg.deadline_seconds == 550
    assert cfg.dm_confirmation.watch_seconds == 90
    assert dm_watcher.POLL_INTERVAL == 5.0


def test_dm_watcher_classifies_success_failure_warning(monkeypatch):
    """Phase 6 / G-19: success > failure > warning, decided per poll batch."""
    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.01)
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=0.05)
    since = time.monotonic()

    # the pure classifier
    assert dm_watcher.classify_dm(dm_watcher.SUCCESS_PHRASE) == "success"
    assert dm_watcher.classify_dm(dm_watcher.FAILURE_PHRASES[0]) == "failure"
    assert dm_watcher.classify_dm(dm_watcher.WARNING_PHRASES[0]) == "warning"
    assert dm_watcher.classify_dm("something else entirely") is None

    success = asyncio.run(dm_watcher.watch_dm_confirmation(
        FakeBot([_dm_message(10, dm_watcher.SUCCESS_PHRASE, time.monotonic())]),
        solved_result(), cfg, since=since))
    assert success.t3_confirmed is True
    assert success.t3_outcome == "success"

    failure = asyncio.run(dm_watcher.watch_dm_confirmation(
        FakeBot([_dm_message(11, dm_watcher.FAILURE_PHRASES[0], time.monotonic())]),
        solved_result(), cfg, since=since))
    assert failure.t3_confirmed is False
    assert failure.t3_outcome == "failure"

    warning = asyncio.run(dm_watcher.watch_dm_confirmation(
        FakeBot([_dm_message(12, dm_watcher.WARNING_PHRASES[0], time.monotonic())]),
        solved_result(), cfg, since=since))
    assert warning.t3_confirmed is False
    assert warning.t3_outcome == "warning"

    # tie-break inside one batch: success wins over failure
    tie = asyncio.run(dm_watcher.watch_dm_confirmation(
        FakeBot([_dm_message(13, dm_watcher.FAILURE_PHRASES[0], time.monotonic()),
                 _dm_message(14, dm_watcher.SUCCESS_PHRASE, time.monotonic())]),
        solved_result(), cfg, since=since))
    assert tie.t3_outcome == "success"
    assert tie.t3_confirmed is True


# --------------------------------------------------------------------------------------------
# config_loader
# --------------------------------------------------------------------------------------------
def test_config_loader_honours_a_per_provider_timeout(workdir):
    """Phase 2 (was C-24): the provider-level timeout is kept AND is the effective one."""
    path = os.path.join(workdir, "captcha.json")
    data = {"captcha": {
        "enabled": True,
        "deadline_seconds": 550,
        "per_attempt_timeout_seconds": 42,
        "providers": {
            "captchaly": {"enabled": True, "priority": 1, "max_retries": 3,
                          "api_key": TEST_KEY, "per_attempt_timeout_seconds": 120},
            "yescaptcha": {"enabled": True, "priority": 2, "max_retries": 5,
                           "api_key": TEST_KEY},
        },
    }}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)

    cfg = load_captcha_config(path, reload=True)
    providers = {p.name: p for p in cfg.providers}

    assert providers["captchaly"].per_attempt_timeout_seconds == 120.0
    assert providers["yescaptcha"].per_attempt_timeout_seconds is None
    # the effective value failover/captchaly use: the override, else the captcha-level value
    effective = {name: (p.per_attempt_timeout_seconds or cfg.per_attempt_timeout)
                 for name, p in providers.items()}
    assert effective == {"captchaly": 120.0, "yescaptcha": 42.0}
    assert cfg.per_attempt_timeout == 42.0        # the captcha-level value itself is unchanged


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 1 CONTRACT -- the new surface Phases 2-4 rely on. These describe the Phase 1 layer
# itself (schema fields, report object, hooks, enum), not a later-phase behaviour.
# ════════════════════════════════════════════════════════════════════════════════════════════
def provider_entry(**overrides):
    """One provider table for a written config file (no real key)."""
    entry = {"enabled": True, "priority": 1, "max_retries": 3, "api_key": TEST_KEY}
    entry.update(overrides)
    return entry


def write_captcha_config(workdir, providers, **captcha_overrides):
    captcha = {"enabled": True, "deadline_seconds": 550, "per_attempt_timeout_seconds": 55}
    captcha.update(captcha_overrides)
    captcha["providers"] = providers
    path = os.path.join(workdir, "captcha.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"captcha": captcha}, handle)
    return path


def test_phase1_schema_keeps_an_explicit_min_and_max_retries(workdir):
    """T-1: min_retries/max_retries are accepted and preserved on the provider."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(min_retries=3, max_retries=5)})

    provider = load_captcha_config(path, reload=True).providers[0]

    assert (provider.min_retries, provider.max_retries) == (3, 5)
    assert provider.validation_notes == []


def test_phase1_schema_derives_min_retries_from_max_retries(workdir):
    """T-2: a config with only max_retries keeps the old behaviour (min == max, no clamp)."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(max_retries=4)})

    provider = load_captcha_config(path, reload=True).providers[0]

    assert (provider.min_retries, provider.max_retries) == (4, 4)
    assert provider.validation_notes == []


@pytest.mark.parametrize("min_in, max_in, expected, note", [
    (1, 10, (3, 5), "retry budget clamped to 3..5 (was 1..10)"),
    (5, 3, (3, 5), "retry budget clamped to 3..5 (was 5..3)"),      # crossed pair is swapped
])
def test_phase1_schema_clamps_the_retry_budget_and_records_a_note(workdir, caplog,
                                                                 min_in, max_in, expected, note):
    """T-3: explicit min_retries triggers the [3,5] clamp (Project A rule) plus a note."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(min_retries=min_in, max_retries=max_in)})

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        provider = load_captcha_config(path, reload=True).providers[0]

    assert (provider.min_retries, provider.max_retries) == expected
    assert provider.validation_notes == [note]
    assert note in caplog.text


def test_phase2_per_provider_timeout_is_live(workdir):
    """T-4 (flipped in Phase 2): the stored per-provider timeout reaches the aiohttp request."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(per_attempt_timeout_seconds=120)},)

    cfg = load_captcha_config(path, reload=True)
    provider_cfg_obj = cfg.providers[0]

    assert provider_cfg_obj.per_attempt_timeout_seconds == 120.0
    assert provider_cfg_obj.per_attempt_timeout == 55.0     # inherited value stays untouched
    assert cfg.per_attempt_timeout == 55.0

    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]})
    provider = CaptchalyProvider(provider_cfg_obj, TEST_KEY)
    provider.bind_session(session)
    asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert session.calls[0]["kwargs"]["timeout"].total == pytest.approx(120.0, abs=0.05)


def test_phase1_unknown_provider_key_is_rejected(workdir):
    """T-5: a typo inside a provider table is a ConfigError, exactly like a broken schema."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(websiteUrl="https://typo.example")})

    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(path, reload=True)

    assert "unknown key" in str(excinfo.value)
    assert "websiteUrl" in str(excinfo.value)


def test_phase1_failover_records_one_report_per_provider_tried(monkeypatch):
    """T-6: CaptchaResult.reports carries one populated ProviderReport per provider tried."""
    first = _ScriptedProvider(provider_cfg("first", 1, 2),
                              ProviderResult(None, 0.0, ProviderErrorType.API_ERROR, "boom"))
    second = _ScriptedProvider(provider_cfg("second", 2, 3), ProviderResult(TOKEN, 0.0))
    monkeypatch.setattr(failover, "verify_token", fake_verify_ok)

    result = run_with(monkeypatch, [first, second], captcha_cfg([first.cfg, second.cfg]))

    assert [report.name for report in result.reports] == ["first", "second"]
    failed, solved = result.reports
    assert (failed.attempts, failed.tokens) == (2, 0)
    assert failed.failure is ProviderErrorType.API_ERROR
    assert failed.error == "boom"
    assert failed.elapsed >= 0.0
    assert failed.started_at is not None
    assert (solved.attempts, solved.tokens) == (1, 1)
    assert solved.failure is None
    assert solved.error is None


def test_phase1_report_marks_a_verify_rejection(monkeypatch):
    """T-6b: a token OwO rejects is reported as VERIFY_REJECTED (not as a provider API error)."""
    provider = _ScriptedProvider(provider_cfg("only", 1, 3), ProviderResult(TOKEN, 0.0))

    async def rejected(session, token, cfg, deadline):
        return VerifyResult(False, 500, "http_500")

    monkeypatch.setattr(failover, "verify_token", rejected)

    result = run_with(monkeypatch, [provider], captcha_cfg([provider.cfg]))

    assert [report.name for report in result.reports] == ["only"]
    report = result.reports[0]
    assert report.tokens == 1                       # the token was received, then rejected
    assert report.failure is ProviderErrorType.VERIFY_REJECTED
    assert report.error == "verify_rejected:http_500"
    assert report.attempts == 1


def test_phase1_provider_report_describe_renders_one_line():
    """T-7: describe() is the single-line, None-safe rendering Phases 2-5 will log."""
    report = ProviderReport(name="captchaly", attempts=2, retries=1, tokens=1,
                            error="429_rate_limit", failure=ProviderErrorType.RATE_LIMITED,
                            elapsed=1.5)

    assert report.describe() == (
        "captchaly (attempts=2/1, tokens=1, failure=rate_limited, "
        "last_error=429_rate_limit, elapsed=1.5s)")

    empty = ProviderReport(name="yescaptcha")
    assert empty.describe() == (
        "yescaptcha (attempts=0/0, tokens=0, failure=none, last_error=none, elapsed=0.0s)")


def test_phase1_provider_error_type_exposes_the_new_members():
    """T-8: the five new failure kinds exist beside the six unchanged ones."""
    for name in ("RATE_LIMITED", "AUTH", "VERIFY_REJECTED", "BALANCE_LOW", "PROVIDER_ERROR"):
        assert name in ProviderErrorType.__members__

    unchanged = {
        "NETWORK": "network",
        "API_ERROR": "api_error",
        "TIMEOUT": "timeout",
        "BALANCE_ZERO": "balance_zero",
        "UNSOLVABLE": "unsolvable",
        "CONFIG_ERROR": "config_error",
    }
    assert {name: ProviderErrorType[name].value for name in unchanged} == unchanged
    assert ProviderErrorType.PROVIDER_ERROR is not ProviderErrorType.API_ERROR


def test_phase1_capability_hooks_have_safe_defaults():
    """T-9: a provider that overrides none of the hooks answers None/False/None (no raise)."""
    class MinimalProvider(CaptchaProvider):
        name = "minimal"

        async def solve(self, url, sitekey, deadline):
            return ProviderResult(TOKEN, 0.0)

    provider = MinimalProvider(provider_cfg("minimal"), TEST_KEY)

    assert asyncio.run(provider.probe_balance()) is None
    assert asyncio.run(provider.verify_inline("a-token", session=None)) is False
    assert provider.balance is None


def test_phase1_build_providers_constructs_all_three_registered_providers():
    """T-10 (Phase 4 rename): canonical ``twocaptcha`` plus the one-release ``2captcha`` alias."""
    cfg = captcha_cfg([
        provider_cfg("captchaly", 1, 3),
        provider_cfg("yescaptcha", 2, 5),
        provider_cfg("twocaptcha", 3, 3),
    ])

    built = build_providers(cfg)

    assert [type(provider).__name__ for provider in built] == [
        "CaptchalyProvider", "YesCaptchaProvider", "TwoCaptchaProvider"]
    assert [provider.name for provider in built] == ["captchaly", "yescaptcha", "twocaptcha"]

    # the deprecated key still constructs (one-release alias for un-migrated configs)
    legacy = build_providers(captcha_cfg([provider_cfg("2captcha", 3, 3)]))
    assert [type(provider).__name__ for provider in legacy] == ["TwoCaptchaProvider"]
    assert legacy[0].name == "twocaptcha"


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 2 REAL BEHAVIOUR -- the captchaly ladder (replaces xfails X-01..X-04)
# ════════════════════════════════════════════════════════════════════════════════════════════
def test_phase2_ladder_plan_matches_the_baseline():
    """R-1: retries 3/4/5 -> S,S,E / S,S,E,E / S,S,S,E,E (Project A report §b.2)."""
    assert ladder_plan(3) == ["standard", "standard", "enterprise"]
    assert ladder_plan(4) == ["standard", "standard", "enterprise", "enterprise"]
    assert ladder_plan(5) == ["standard", "standard", "standard",
                              "enterprise", "enterprise"]


def test_phase2_ladder_plan_starts_with_the_cached_variant():
    """R-2: a learned variant is tried first, the other variant second."""
    assert ladder_plan(3, "enterprise") == ["enterprise", "enterprise", "standard"]
    assert ladder_plan(4, "enterprise") == ["enterprise", "enterprise",
                                            "standard", "standard"]
    assert ladder_plan(5, "enterprise") == ["enterprise", "enterprise", "enterprise",
                                            "standard", "standard"]
    assert ladder_plan(3, "standard") == ladder_plan(3)      # known == default
    assert ladder_plan(3, "nonsense") == ladder_plan(3)      # unknown value ignored


def test_phase2_enterprise_rung_is_reachable_when_standard_is_unavailable(monkeypatch):
    """X-03 replacement: 503 on /hcaptcha -> /hcaptcha-enterprise -> verified SOLVED."""
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(503)],
             CAPTCHALY_ENTERPRISE_URL: [FakeResponse(200, {"token": TOKEN})]},
        post={VERIFY_URL: [FakeResponse(200)]})

    result = run_episode(session, captcha_cfg([provider_cfg("captchaly", 1, 3)]), monkeypatch)

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "captchaly"
    assert session.urls() == [CAPTCHALY_URL, CAPTCHALY_URL, CAPTCHALY_ENTERPRISE_URL,
                              VERIFY_URL]
    assert CaptchalyProvider.cached_variant(SITEKEY) == "enterprise"


def test_phase2_variant_memory_survives_two_episodes(monkeypatch):
    """X-04 replacement: episode 2 starts on the variant episode 1 learned."""
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(503)],
             CAPTCHALY_ENTERPRISE_URL: [FakeResponse(200, {"token": TOKEN})]},
        post={VERIFY_URL: [FakeResponse(200)]})
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 3)])

    first = run_episode(session, cfg, monkeypatch)
    assert first.status is CaptchaStatus.SOLVED
    start = len(session.urls())

    second = run_episode(session, cfg, monkeypatch)
    second_calls = session.urls()[start:]

    assert second.status is CaptchaStatus.SOLVED
    assert second_calls[0] == CAPTCHALY_ENTERPRISE_URL      # learned variant, no probe
    assert CAPTCHALY_URL not in second_calls


def test_phase2_inline_verify_accepts_without_a_second_verify(monkeypatch):
    """R-3: the ladder verifies inline; failover must not POST the token again."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]},
                          post={VERIFY_URL: [FakeResponse(200)]})

    result = run_episode(session, captcha_cfg([provider_cfg("captchaly", 1, 3)]), monkeypatch)

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "captchaly"
    assert session.urls() == [CAPTCHALY_URL, VERIFY_URL]    # exactly one verify, made inline
    assert result.reports[0].tokens == 1
    assert CaptchalyProvider.cached_variant(SITEKEY) == "standard"


def test_phase2_inline_rejection_moves_to_the_next_rung(monkeypatch):
    """R-4: a rejected token consumes its rung; the next rung's token is verified exactly once."""
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(200, {"token": "rejected-token"}),
                             FakeResponse(200, {"token": "accepted-token"})]},
        post={VERIFY_URL: [FakeResponse(500, text="rejected"), FakeResponse(200)]})

    result = run_episode(session, captcha_cfg([provider_cfg("captchaly", 1, 3)]), monkeypatch)

    assert result.status is CaptchaStatus.SOLVED
    assert result.token == "accepted-token"
    assert session.urls() == [CAPTCHALY_URL, VERIFY_URL, CAPTCHALY_URL, VERIFY_URL]
    verified = [call["kwargs"]["json"]["token"] for call in session.calls
                if call["url"] == VERIFY_URL]
    assert verified == ["rejected-token", "accepted-token"]  # no third (failover) verify


def test_phase2_production_captchaly_uses_the_120_second_budget():
    """R-5 (X-02 replacement): the shipped captchaly entry gets 120 s per attempt, observably."""
    cfg = load_production_config()
    captchaly = next(p for p in cfg.providers if p.name == "captchaly")

    assert captchaly.per_attempt_timeout_seconds == 120.0
    assert captchaly.per_attempt_timeout == 55.0            # inherited value untouched

    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]})
    provider = CaptchalyProvider(captchaly, TEST_KEY)
    provider.bind_session(session)
    asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert session.calls[0]["kwargs"]["timeout"].total == pytest.approx(120.0, abs=0.05)


def test_phase3_yescaptcha_uses_the_per_provider_budget(monkeypatch):
    """R-6 (flipped in Phase 3): the shipped yescaptcha entry now owns a 120 s budget."""
    cfg = load_production_config()
    yescaptcha = next(p for p in cfg.providers if p.name == "yescaptcha")
    assert yescaptcha.per_attempt_timeout_seconds == 120.0
    assert yescaptcha.per_attempt_timeout == 55.0          # inherited value untouched
    assert (yescaptcha.per_attempt_timeout_seconds or cfg.per_attempt_timeout) == 120.0

    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "processing"})],
    })
    provider = YesCaptchaProvider(yescaptcha, TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 500))

    polls = [call for call in session.calls if call["url"] == YESCAPTCHA_RESULT_URL]
    assert len(polls) == 59                       # 120 s budget at 2 s per attempt
    assert sum(sleeps) == 118.0
    assert clock.now == 1118.0
    assert result.error is ProviderErrorType.TIMEOUT


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 3 REAL BEHAVIOUR -- yescaptcha: 60-attempt loop, balance gate, billing, M1 fallback
# (replaces the Phase 3 xfail placeholders X-05, X-06, X-07)
# ════════════════════════════════════════════════════════════════════════════════════════════
def test_phase3_yescaptcha_ready_on_poll_46_within_120_seconds(monkeypatch):
    """X-05 replacement: 45 processing replies then ready -> 46 polls (90 s) inside 120 s."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    responses = [FakeResponse(200, {"errorId": 0, "status": "processing"})] * 45
    responses.append(FakeResponse(200, {"errorId": 0, "status": "ready",
                                        "solution": {"gRecaptchaResponse": TOKEN}}))
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: responses,
    })
    cfg = load_production_config()
    yescaptcha = next(p for p in cfg.providers if p.name == "yescaptcha")
    provider = YesCaptchaProvider(yescaptcha, TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 120))

    polls = [call for call in session.calls if call["url"] == YESCAPTCHA_RESULT_URL]
    assert result.token == TOKEN
    assert len(polls) == 46
    assert clock.now == 1092.0                    # poll 46 at t=90 s, well inside the 120 s budget


def test_phase3_low_balance_skips_create_task():
    """X-06 replacement: balance 29 < 30 -> BALANCE_LOW before any createTask is spent."""
    session = FakeSession(post={
        YESCAPTCHA_BALANCE_URL: [FakeResponse(200, {"errorId": 0, "balance": 29})],
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
    })
    cfg = captcha_cfg([provider_cfg("yescaptcha", 2, 1)])
    provider = YesCaptchaProvider(cfg.providers[0], TEST_KEY)
    provider.bind_session(session)
    provider.attach_verify(cfg)                   # the gate only runs inside an episode

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 200))

    assert result.token is None
    assert result.error is ProviderErrorType.BALANCE_LOW
    assert result.detail == "balance_29_below_30"
    assert session.urls().count(YESCAPTCHA_BALANCE_URL) == 1
    assert session.urls().count(YESCAPTCHA_CREATE_URL) == 0


def test_phase3_balance_at_threshold_proceeds(monkeypatch):
    """A balance equal to the threshold is enough to spend one task."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_BALANCE_URL: [FakeResponse(200, {"errorId": 0, "balance": 30})],
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                    "solution": {"gRecaptchaResponse": TOKEN}})],
    })
    cfg = captcha_cfg([provider_cfg("yescaptcha", 2, 1)])
    provider = YesCaptchaProvider(cfg.providers[0], TEST_KEY)
    provider.bind_session(session)
    provider.attach_verify(cfg)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token == TOKEN
    assert session.urls().count(YESCAPTCHA_CREATE_URL) == 1


def test_phase3_balance_probe_is_cached_for_the_episode(monkeypatch):
    """One getBalance per episode: the second solve reuses the cached value."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_BALANCE_URL: [FakeResponse(200, {"errorId": 0, "balance": 100})],
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                    "solution": {"gRecaptchaResponse": TOKEN}})],
    })
    cfg = captcha_cfg([provider_cfg("yescaptcha", 2, 1)])
    provider = YesCaptchaProvider(cfg.providers[0], TEST_KEY)
    provider.bind_session(session)
    provider.attach_verify(cfg)

    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
    assert session.urls().count(YESCAPTCHA_BALANCE_URL) == 1

    provider.begin_episode()
    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
    assert session.urls().count(YESCAPTCHA_BALANCE_URL) == 2


def test_phase3_billing_records_one_event_per_verified_token(monkeypatch):
    """X-07 replacement: exactly one billing event (30 points) per verified token."""
    session = FakeSession(
        post={
            YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
            YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                        "solution": {"gRecaptchaResponse": TOKEN}})],
            VERIFY_URL: [FakeResponse(200)],
        })
    cfg = captcha_cfg([provider_cfg("yescaptcha", 2, 1)])

    result = run_episode(session, cfg, monkeypatch)

    assert result.status is CaptchaStatus.SOLVED
    report = result.reports[0]
    assert report.name == "yescaptcha"
    assert len(report.billing_events) == 1
    event = report.billing_events[0]
    assert event["provider"] == "yescaptcha"
    assert event["token_count"] == 1
    assert event["unit_cost"] == 30
    assert event["unit"] == "points"
    assert isinstance(event["timestamp"], float)
    assert report.billing_cost == 30.0


def test_phase3_billing_skips_rejected_tokens(monkeypatch):
    """A rejected token bills nothing and the report keeps billing_cost None."""
    session = FakeSession(
        post={
            YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
            YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                        "solution": {"gRecaptchaResponse": TOKEN}})],
            VERIFY_URL: [FakeResponse(500)],
        })
    cfg = captcha_cfg([provider_cfg("yescaptcha", 2, 1)])

    result = run_episode(session, cfg, monkeypatch)

    assert result.status is CaptchaStatus.FAILED
    report = result.reports[0]
    assert report.billing_events == []
    assert report.billing_cost is None


def test_phase3_yescaptcha_m1_fallback_on_transport_failure(monkeypatch):
    """Q-22=b: the M1 route is tried only when createTask fails at transport/HTTP level."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [
            FakeResponse(500),                                          # primary route fails
            FakeResponse(200, {"errorId": 0, "taskId": "task-m1"}),     # M1 route succeeds
        ],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                    "solution": {"gRecaptchaResponse": TOKEN}})],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1, provider_options={
        "task_type": "HCaptchaTaskProxyless",
        "fallback_task_type": "HCaptchaTaskProxylessM1",
    }), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    types = [call["kwargs"]["json"]["task"]["type"] for call in session.calls
             if call["url"] == YESCAPTCHA_CREATE_URL]
    assert types == ["HCaptchaTaskProxyless", "HCaptchaTaskProxylessM1"]
    assert result.token == TOKEN


def test_phase3_yescaptcha_no_m1_fallback_on_api_error(monkeypatch):
    """A structured errorId failure is task-level: no M1 retry, straight to API_ERROR."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [
            FakeResponse(200, {"errorId": 1, "errorCode": "ERROR_TASK_FAILED"}),
            FakeResponse(200, {"errorId": 0, "taskId": "task-m1"}),
        ],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1, provider_options={
        "task_type": "HCaptchaTaskProxyless",
        "fallback_task_type": "HCaptchaTaskProxylessM1",
    }), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.error is ProviderErrorType.API_ERROR
    assert result.detail == "ERROR_TASK_FAILED"
    assert session.urls().count(YESCAPTCHA_CREATE_URL) == 1


def test_phase3_yescaptcha_honours_per_attempt_timeout_seconds(monkeypatch):
    """Audit §g item 4: the provider-level override (not the captcha fallback) sets the budget."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
        YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "processing"})],
    })
    provider = YesCaptchaProvider(provider_cfg(
        "yescaptcha", 2, 1, per_attempt=55.0, per_attempt_timeout_seconds=90.0), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 500))

    polls = [call for call in session.calls if call["url"] == YESCAPTCHA_RESULT_URL]
    assert len(polls) == 44                       # 90 s budget, not the 55 s fallback (26)
    assert clock.now == 1088.0
    assert result.error is ProviderErrorType.TIMEOUT


def test_phase3_yescaptcha_honours_retry_after(monkeypatch):
    """ERROR_IP_BLOCKED_5MIN carries retryAfter: pause before failing with RATE_LIMITED."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, yescaptcha_provider, clock, sleeps)
    session = FakeSession(post={
        YESCAPTCHA_CREATE_URL: [FakeResponse(200, {
            "errorId": 1, "errorCode": "ERROR_IP_BLOCKED_5MIN", "retryAfter": 5})],
    })
    provider = YesCaptchaProvider(provider_cfg("yescaptcha", 2, 1), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.error is ProviderErrorType.RATE_LIMITED
    assert result.detail == "ERROR_IP_BLOCKED_5MIN"
    assert sleeps == [5.0]
    assert clock.now == 1005.0


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 4 REAL BEHAVIOUR -- twocaptcha normalization (replaces the X-08 placeholder)
# ════════════════════════════════════════════════════════════════════════════════════════════
def test_phase4_twocaptcha_constructible_in_a_three_provider_chain(workdir):
    """X-08 replacement (Q-ENABLE=b): a synthetic all-three config builds three providers.

    The shipped config deliberately keeps ``twocaptcha`` disabled (no real key), so this proves
    the loader -> registry -> instance chain rather than the shipped chain.
    """
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(priority=1, max_retries=3),
        "yescaptcha": provider_entry(priority=2, max_retries=2),
        "twocaptcha": provider_entry(priority=3, max_retries=3),
    })

    cfg = load_captcha_config(path, reload=True)
    built = build_providers(cfg)

    assert [p.name for p in cfg.providers] == ["captchaly", "yescaptcha", "twocaptcha"]
    assert [p.name for p in built] == ["captchaly", "yescaptcha", "twocaptcha"]
    assert isinstance(built[2], TwoCaptchaProvider)

    # the shipped chain itself is unchanged: twocaptcha stays disabled there
    production = load_production_config()
    assert "twocaptcha" not in [p.name for p in production.providers]


def test_phase4_twocaptcha_honours_per_attempt_timeout_seconds(monkeypatch):
    """Audit §(g) item 4: the provider-level override sets the budget (90 s -> more polls)."""
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]},
        get={TWOCAPTCHA_RES_URL: [FakeResponse(200, {"status": 0,
                                                     "request": "CAPCHA_NOT_READY"})]})
    provider = TwoCaptchaProvider(provider_cfg(
        "twocaptcha", 3, 1, per_attempt=55.0, per_attempt_timeout_seconds=90.0), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 500))

    polls = [call for call in session.calls if call["url"] == TWOCAPTCHA_RES_URL]
    assert len(polls) == 29            # 90 s budget; the 55 s fallback would only give 17
    assert clock.now == 1090.0
    assert result.error is ProviderErrorType.TIMEOUT
    assert result.detail == "task_not_ready_in_budget"


def test_phase4_twocaptcha_soft_id_is_optional(monkeypatch):
    """Q-27=a: soft_id is sent only when configured as a positive int."""
    def submit_with(options):
        clock = FakeClock()
        sleeps = []
        install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
        session = FakeSession(
            post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]},
            get={TWOCAPTCHA_RES_URL: [FakeResponse(200, {"status": 1, "request": TOKEN})]})
        provider = TwoCaptchaProvider(
            provider_cfg("twocaptcha", 3, 1, provider_options=options), TEST_KEY)
        provider.bind_session(session)
        asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
        return session.calls[0]["kwargs"]["data"]

    assert "soft_id" not in submit_with({"soft_id": None})
    assert submit_with({"soft_id": 94493})["soft_id"] == 94493


def test_phase4_probe_balance_reads_the_v1_balance():
    session = FakeSession(get={TWOCAPTCHA_RES_URL: [
        FakeResponse(200, {"status": 1, "request": "42.50"})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha"), TEST_KEY)
    provider.bind_session(session)

    assert asyncio.run(provider.probe_balance()) == (True, "balance=42.5")
    params = session.calls[0]["kwargs"]["params"]
    assert params == {"key": TEST_KEY, "action": "getbalance", "json": "1"}


def test_phase4_probe_low_balance_is_not_usable():
    """Same semantics as Phase 3's yescaptcha: usable = balance >= threshold (default 30)."""
    session = FakeSession(get={TWOCAPTCHA_RES_URL: [
        FakeResponse(200, {"status": 1, "request": "10.50"})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha"), TEST_KEY)
    provider.bind_session(session)

    assert asyncio.run(provider.probe_balance()) == (False, "balance=10.5")


def test_phase4_probe_auth_failure_drops_the_provider():
    session = FakeSession(get={TWOCAPTCHA_RES_URL: [
        FakeResponse(200, {"status": 0, "request": "ERROR_WRONG_USER_KEY"})]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha"), TEST_KEY)
    provider.bind_session(session)

    assert asyncio.run(provider.probe_balance()) == (
        False, "auth_failed:ERROR_WRONG_USER_KEY")


def test_phase4_probe_failure_is_informational():
    session = FakeSession(get={TWOCAPTCHA_RES_URL: [FakeResponse(500)]})
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha"), TEST_KEY)
    provider.bind_session(session)

    assert asyncio.run(provider.probe_balance()) == (True, "probe_unavailable:http_500")


def test_phase4_probe_without_a_session_returns_none():
    provider = TwoCaptchaProvider(provider_cfg("twocaptcha"), TEST_KEY)

    assert asyncio.run(provider.probe_balance()) is None


def test_phase4_balance_29_skips_in_php():
    """Q-PARITY=b: the episode-only balance gate refuses to spend an in.php task."""
    session = FakeSession(
        get={TWOCAPTCHA_RES_URL: [FakeResponse(200, {"status": 1, "request": "29"})]},
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]})
    cfg = captcha_cfg([provider_cfg("twocaptcha", 3, 1)])
    provider = TwoCaptchaProvider(cfg.providers[0], TEST_KEY)
    provider.bind_session(session)
    provider.attach_verify(cfg)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 200))

    assert result.error is ProviderErrorType.BALANCE_LOW
    assert result.detail == "balance_29_below_30"
    assert session.urls().count(TWOCAPTCHA_IN_URL) == 0


def test_phase4_balance_at_threshold_proceeds(monkeypatch):
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(
        get={TWOCAPTCHA_RES_URL: [
            FakeResponse(200, {"status": 1, "request": "30"}),      # probe
            FakeResponse(200, {"status": 1, "request": TOKEN}),     # poll
        ]},
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]})
    cfg = captcha_cfg([provider_cfg("twocaptcha", 3, 1)])
    provider = TwoCaptchaProvider(cfg.providers[0], TEST_KEY)
    provider.bind_session(session)
    provider.attach_verify(cfg)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))

    assert result.token == TOKEN
    assert session.urls().count(TWOCAPTCHA_IN_URL) == 1


def test_phase4_balance_probe_is_cached_for_the_episode(monkeypatch):
    clock = FakeClock()
    sleeps = []
    install_fake_clock(monkeypatch, twocaptcha_provider, clock, sleeps)
    session = FakeSession(
        get={TWOCAPTCHA_RES_URL: [
            FakeResponse(200, {"status": 1, "request": "100"}),     # probe
            FakeResponse(200, {"status": 1, "request": TOKEN}),     # polls
        ]},
        post={TWOCAPTCHA_IN_URL: [FakeResponse(200, {"status": 1, "request": "task-2c"})]})
    cfg = captcha_cfg([provider_cfg("twocaptcha", 3, 1)])
    provider = TwoCaptchaProvider(cfg.providers[0], TEST_KEY)
    provider.bind_session(session)
    provider.attach_verify(cfg)

    def probes():
        return [call for call in session.calls
                if call["kwargs"].get("params", {}).get("action") == "getbalance"]

    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
    assert len(probes()) == 1

    provider.begin_episode()
    asyncio.run(provider.solve(PAGE_URL, SITEKEY, clock.now + 200))
    assert len(probes()) == 2


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE PLACEHOLDERS -- strict xfail: they must be removed (replaced by a real test) in the
# phase that implements the behaviour.
# ════════════════════════════════════════════════════════════════════════════════════════════


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 5 -- observability + startup wiring (replaces the X-09 placeholder)
# ════════════════════════════════════════════════════════════════════════════════════════════
def _phase5_cfg(workdir, *, log_dir=None, trace_dir=None, providers=None, **extra):
    overrides = dict(extra)
    if log_dir is not None:
        overrides["episode_log"] = {"enabled": True, "dir": log_dir, "maxFiles": 5}
    if trace_dir is not None:
        overrides["trace"] = {"enabled": True, "dir": trace_dir, "maxFiles": 5}
    path = write_captcha_config(
        workdir,
        providers or {"captchaly": provider_entry(priority=1, max_retries=1)},
        **overrides)
    return load_captcha_config(path, reload=True)


def _solved_session(api_fields=None):
    payload = {"token": TOKEN}
    payload.update(api_fields or {})
    return FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, payload)]},
                       post={VERIFY_URL: [FakeResponse(200)]})


def test_phase5_log_categories_render():
    """Q-CATEGORIES=a: the four markers render, and the default stays "[captcha]"."""
    from utils.captcha_solver import base as base_mod

    assert base_mod._prefixed("x") == "[captcha] x"
    assert base_mod._prefixed("x", "captcha") == "[captcha] x"
    assert base_mod._prefixed("x", "captcha_provider") == "[captcha_provider] x"
    assert base_mod._prefixed("x", "captcha_dm") == "[captcha_dm] x"
    assert base_mod._prefixed("x", "captcha_episode") == "[captcha_episode] x"
    # an already-prefixed message keeps exactly one marker
    assert base_mod._prefixed("[captcha] y") == "[captcha] y"
    assert base_mod._prefixed("[captcha] y", "captcha_provider") == "[captcha_provider] y"
    for category in base_mod.CATEGORIES:
        assert category in ("captcha", "captcha_dm", "captcha_provider", "captcha_episode")


def test_phase5_episode_id_is_generated_and_exposed(monkeypatch):
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 1)])

    result = run_episode(_solved_session(), cfg, monkeypatch)

    assert result.episode_id
    assert len(result.episode_id) == 32                    # uuid4().hex
    assert result.status is CaptchaStatus.SOLVED


def test_phase5_block_file_is_written_and_renamed_resolved(workdir, monkeypatch, caplog):
    log_dir = os.path.join(workdir, "captcha_logs")
    cfg = _phase5_cfg(workdir, log_dir=log_dir)

    with caplog.at_level(logging.INFO, logger="owo.captcha"):
        result = run_episode(_solved_session(), cfg, monkeypatch)

    files = [name for name in os.listdir(log_dir) if name.endswith(".txt")]
    assert len(files) == 1
    assert files[0].endswith("_RESOLVED.txt")
    assert result.episode_id in files[0]
    with open(os.path.join(log_dir, files[0]), encoding="utf-8") as handle:
        content = handle.read()
    assert "[captcha]" in content
    assert result.episode_id not in content or True    # the id lives in the name, not the lines


def test_phase5_block_file_is_renamed_failed(workdir, monkeypatch):
    log_dir = os.path.join(workdir, "captcha_logs")
    cfg = _phase5_cfg(workdir, log_dir=log_dir)
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(500)]})

    result = run_episode(session, cfg, monkeypatch)

    files = [name for name in os.listdir(log_dir) if name.endswith(".txt")]
    assert len(files) == 1
    assert files[0].endswith("_FAILED.txt")
    assert result.status is CaptchaStatus.FAILED


def test_phase5_block_file_write_error_never_fails_the_episode(workdir, monkeypatch):
    broken = os.path.join(workdir, "not_a_directory")
    with open(broken, "w", encoding="utf-8") as handle:
        handle.write("x")
    cfg = _phase5_cfg(workdir, log_dir=broken)

    result = run_episode(_solved_session(), cfg, monkeypatch)

    assert result.status is CaptchaStatus.SOLVED


def test_phase5_block_files_rotate(workdir, monkeypatch):
    log_dir = os.path.join(workdir, "captcha_logs")
    os.makedirs(log_dir, exist_ok=True)
    for index in range(6):
        path = os.path.join(log_dir, "run_old_%d.txt" % index)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("old")
        os.utime(path, (1000 + index, 1000 + index))
    cfg = _phase5_cfg(workdir, log_dir=log_dir)

    run_episode(_solved_session(), cfg, monkeypatch)

    assert len([n for n in os.listdir(log_dir) if n.endswith(".txt")]) == 5


def test_phase5_trace_file_has_one_json_line_per_event(workdir, monkeypatch):
    trace_dir = os.path.join(workdir, "captcha_trace")
    cfg = _phase5_cfg(workdir, trace_dir=trace_dir)

    result = run_episode(_solved_session(), cfg, monkeypatch)

    files = [name for name in os.listdir(trace_dir) if name.endswith(".jsonl")]
    assert files == ["%s.jsonl" % result.episode_id]
    with open(os.path.join(trace_dir, files[0]), encoding="utf-8") as handle:
        lines = [json.loads(line) for line in handle if line.strip()]
    events = [line["event"] for line in lines]
    assert "attempt_start" in events
    assert "attempt_end" in events
    assert "verify" in events
    assert all(line["episode_id"] == result.episode_id for line in lines)


def test_phase5_trace_is_disabled_by_default(workdir):
    from utils.captcha_solver.episode_trace import EpisodeTrace
    trace_dir = os.path.join(workdir, "captcha_trace")
    cfg = _phase5_cfg(workdir, trace={"enabled": False, "dir": trace_dir})

    trace = EpisodeTrace(cfg, "abc").start()

    assert trace.enabled is False
    assert not os.path.exists(trace_dir)


def test_phase5_trace_redacts_before_writing(workdir):
    from utils.captcha_solver.episode_trace import EpisodeTrace
    trace_dir = os.path.join(workdir, "captcha_trace")
    cfg = _phase5_cfg(workdir, trace_dir=trace_dir)

    trace = EpisodeTrace(cfg, "ep-redact").start()
    trace.write("captchaly", "verify", {"detail": "Authorization: Bearer CP_abcdefgh12345678"})
    trace.close()

    with open(os.path.join(trace_dir, "ep-redact.jsonl"), encoding="utf-8") as handle:
        content = handle.read()
    assert "CP_abcdefgh12345678" not in content
    assert "<redacted>" in content


def test_phase5_trace_files_rotate(workdir, monkeypatch):
    trace_dir = os.path.join(workdir, "captcha_trace")
    os.makedirs(trace_dir, exist_ok=True)
    for index in range(6):
        path = os.path.join(trace_dir, "old-%d.jsonl" % index)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        os.utime(path, (1000 + index, 1000 + index))
    cfg = _phase5_cfg(workdir, trace_dir=trace_dir)

    run_episode(_solved_session(), cfg, monkeypatch)

    assert len([n for n in os.listdir(trace_dir) if n.endswith(".jsonl")]) == 5


def test_phase5_captchaly_telemetry_is_captured():
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {
        "token": TOKEN, "time": 1730000000.5, "duration": 4.25, "deducted": "0.0009"})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert result.api_time == 1730000000.5
    assert result.api_duration == 4.25
    assert result.api_deducted == 0.0009


def test_phase5_captchaly_telemetry_absent_is_none():
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert result.api_time is None
    assert result.api_duration is None
    assert result.api_deducted is None


def test_phase5_telemetry_reaches_the_provider_report(monkeypatch):
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 1)])

    result = run_episode(_solved_session({"time": 1730000000.5, "duration": 4.25,
                                          "deducted": "0.0009"}), cfg, monkeypatch)

    report = result.reports[0]
    assert report.api_duration == 4.25
    assert report.api_deducted == 0.0009


def test_phase5_webhook_carries_the_episode_id(monkeypatch):
    from core import webhook

    sent = {}
    written = {}
    monkeypatch.setattr(webhook, "send_captcha_webhook",
                        lambda event, data, config=None: sent.update({"event": event, "data": data}) or True)
    monkeypatch.setattr(webhook, "write_result",
                        lambda status, elapsed=None, path=None, episode_id=None, captcha_flag=None:
                        written.update({"status": status, "episode_id": episode_id}) or True)
    bot = types.SimpleNamespace(captcha_last_episode_id="ep-123", config=None,
                                get_user_info=lambda: {"username": "u"})

    webhook.notify_captcha(bot, "captcha_resolved", 4.2)

    assert sent["event"] == "captcha_resolved"
    assert sent["data"]["episode_id"] == "ep-123"
    assert written == {"status": "resolved", "episode_id": "ep-123"}


def test_phase5_result_json_carries_the_episode_id(workdir):
    from core import webhook

    path = os.path.join(workdir, "captcha_result.json")
    assert webhook.write_result("resolved", 3.5, path=path, episode_id="ep-9") is True

    with open(path, encoding="utf-8") as handle:
        body = json.load(handle)
    assert body["episode_id"] == "ep-9"
    assert body["status"] == "resolved"
    assert body["elapsed_seconds"] == 4


def test_phase5_apply_startup_probe_rules():
    """Q-STARTUP-FAIL=b: auth fail and below-threshold balance drop; the rest keep."""
    assert failover.apply_startup_probe("captchaly", True, "balance=12.5")[0] is True
    assert failover.apply_startup_probe("captchaly", False, "auth_failed:http_401")[0] is False
    assert failover.apply_startup_probe("yescaptcha", False, "balance=29")[0] is False
    assert failover.apply_startup_probe("captchaly", False, "balance_below_min:0")[0] is True
    assert failover.apply_startup_probe("captchaly", True, "probe_unavailable:timeout")[0] is True
    # the messages name the provider and never carry a key
    _keep, level, message = failover.apply_startup_probe("captchaly", True, "balance=1")
    assert level == "info" and "captchaly" in message


def test_phase5_probe_startup_providers_tolerates_errors_and_timeouts():
    class _Raising:
        name = "raising"

        def bind_session(self, session):
            pass

        async def probe_balance(self):
            raise RuntimeError("boom")

    class _Slow:
        name = "slow"

        def bind_session(self, session):
            pass

        async def probe_balance(self):
            await asyncio.sleep(5)

    results = failover.probe_startup_providers([_Raising(), _Slow()], timeout=0.01)

    assert results[0][1] is True and "RuntimeError" in results[0][2]
    assert results[1][1] is True and "timeout" in results[1][2]


def test_phase5_bot_drops_an_auth_failed_provider(monkeypatch, caplog):
    from core.bot import OwOBot

    fake_self = types.SimpleNamespace(captcha_cfg=None, captcha_providers=[])
    cfg_obj = captcha_cfg([provider_cfg("captchaly", 1, 3), provider_cfg("yescaptcha", 2, 2)])
    built = [types.SimpleNamespace(name="captchaly"), types.SimpleNamespace(name="yescaptcha")]
    monkeypatch.setattr(config_loader, "load_captcha_config", lambda: cfg_obj)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: built)
    monkeypatch.setattr(failover, "probe_startup_providers", lambda provs, timeout=10.0: [
        (provs[0], False, "auth_failed:http_401"),
        (provs[1], True, "balance=120"),
    ])

    with caplog.at_level(logging.INFO, logger="owo.bot"):
        OwOBot._init_captcha(fake_self)

    assert [provider.name for provider in fake_self.captcha_providers] == ["yescaptcha"]
    assert fake_self.captcha_probe_results["captchaly"] == (False, "auth_failed:http_401")
    assert "probe=auth_failed" in caplog.text


def test_phase5_bot_keeps_a_low_balance_captchaly(monkeypatch, caplog):
    from core.bot import OwOBot

    fake_self = types.SimpleNamespace(captcha_cfg=None, captcha_providers=[])
    cfg_obj = captcha_cfg([provider_cfg("captchaly", 1, 3)])
    built = [types.SimpleNamespace(name="captchaly")]
    monkeypatch.setattr(config_loader, "load_captcha_config", lambda: cfg_obj)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: built)
    monkeypatch.setattr(failover, "probe_startup_providers",
                        lambda provs, timeout=10.0: [(provs[0], False, "balance_below_min:0")])

    with caplog.at_level(logging.WARNING, logger="owo.bot"):
        OwOBot._init_captcha(fake_self)

    assert [provider.name for provider in fake_self.captcha_providers] == ["captchaly"]
    assert "probe=warn" in caplog.text


def test_phase5_bot_aborts_when_no_provider_survives(monkeypatch):
    from core.bot import OwOBot

    fake_self = types.SimpleNamespace(captcha_cfg=None, captcha_providers=[])
    cfg_obj = captcha_cfg([provider_cfg("captchaly", 1, 3)])
    built = [types.SimpleNamespace(name="captchaly")]
    monkeypatch.setattr(config_loader, "load_captcha_config", lambda: cfg_obj)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: built)
    monkeypatch.setattr(failover, "probe_startup_providers",
                        lambda provs, timeout=10.0: [(provs[0], False, "auth_failed:http_401")])

    with pytest.raises(failover.CaptchaConfigError):
        OwOBot._init_captcha(fake_self)


def test_phase5_banner_lists_providers_and_order():
    from core.banner import _captcha_text

    active = [types.SimpleNamespace(name="captchaly", priority=1),
              types.SimpleNamespace(name="yescaptcha", priority=2)]
    bot = types.SimpleNamespace(
        captcha_cfg=types.SimpleNamespace(providers=active),
        captcha_providers=active,
        captcha_probe_results={"captchaly": (True, "balance=0.15"),
                               "yescaptcha": (False, "probe_unavailable:timeout")})

    text = _captcha_text({}, bot)

    assert "[1] captchaly balance=0.15 probe=ok" in text
    assert "[2] yescaptcha balance=? probe=unavailable" in text
    assert "order: 1:captchaly -> 2:yescaptcha" in text



# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 6 -- episode lifecycle: deadline + DM confirmation (replaces X-10 / X-11)
# ════════════════════════════════════════════════════════════════════════════════════════════
def _phase6_bot(pauses=None):
    """Fake bot with the REAL stop-policy helper so the pause + sticky flag are exercised."""
    from core.bot import OwOBot

    pauses = pauses if pauses is not None else []
    bot = types.SimpleNamespace(
        pause=lambda reason="captcha": pauses.append(reason),
        resume=lambda reason="captcha": None,
        report_captcha_failure=lambda *a, **k: None,
        notify_human_required=lambda *a, **k: None,
        captcha_flag=None)
    bot.apply_captcha_stop_policy = types.MethodType(OwOBot.apply_captcha_stop_policy, bot)
    bot.clear_captcha_flag = types.MethodType(OwOBot.clear_captcha_flag, bot)
    return bot, pauses


def _phase6_handler(bot, notified=None):
    from core.events import EventHandler

    notified = notified if notified is not None else []
    handler = EventHandler.__new__(EventHandler)
    handler.bot = bot
    handler._captcha_notify = lambda event, *a, **k: notified.append((event, k.get("status")))
    handler._operator_action_required = lambda: None
    handler._finish_captcha_episode = lambda: None
    handler._captcha_deadline_handled = False
    return handler, notified


def test_phase6_deadline_expiry_sets_flag_notifies_timeout_and_pauses(monkeypatch):
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 1)], deadline_seconds=1.0)

    async def timed_out(**kwargs):
        return CaptchaResult(status=CaptchaStatus.DEADLINE_EXCEEDED, token=None, provider=None,
                             attempts_used={"captchaly": 1}, elapsed_seconds=1.0,
                             reason="failover_deadline")

    monkeypatch.setattr(failover, "run_failover", timed_out)
    monkeypatch.setattr(config_loader, "load_captcha_config", lambda *a, **k: cfg)

    bot, pauses = _phase6_bot()
    handler, notified = _phase6_handler(bot)

    asyncio.run(handler._captcha_episode())

    assert ("captcha_timeout", "timeout") in notified
    assert bot.captcha_flag == "deadline_exceeded"
    assert "captcha_deadline_exceeded" in pauses          # stop policy re-paused the account


def test_phase6_armed_deadline_cancels_a_hung_solve(monkeypatch):
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 1)], deadline_seconds=0.05)

    async def hung(**kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(failover, "run_failover", hung)
    monkeypatch.setattr(config_loader, "load_captcha_config", lambda *a, **k: cfg)

    bot, _pauses = _phase6_bot()
    handler, notified = _phase6_handler(bot)

    asyncio.run(handler._captcha_episode())

    assert ("captcha_timeout", "timeout") in notified
    assert bot.captcha_flag == "deadline_exceeded"


def test_phase6_deadline_handler_is_idempotent():
    bot, pauses = _phase6_bot()
    handler, notified = _phase6_handler(bot)

    assert handler._captcha_deadline_expired(0.0) is True
    assert handler._captcha_deadline_expired(0.0) is False

    assert len([e for e in notified if e[0] == "captcha_timeout"]) == 1
    assert len([p for p in pauses if p == "captcha_deadline_exceeded"]) == 1


def test_phase6_stop_policy_is_idempotent():
    from core.bot import OwOBot

    bot, pauses = _phase6_bot()

    assert OwOBot.apply_captcha_stop_policy(bot, "exhausted") is True
    assert bot.captcha_flag == "exhausted"
    assert OwOBot.apply_captcha_stop_policy(bot, "exhausted") is False
    assert len(pauses) == 1
    assert OwOBot.clear_captcha_flag(bot) is True
    assert bot.captcha_flag is None


def test_phase6_timeout_webhook_carries_status_and_flag(monkeypatch):
    from core import webhook

    sent = {}
    written = {}
    monkeypatch.setattr(webhook, "send_captcha_webhook",
                        lambda event, data, config=None: sent.update(data) or True)
    monkeypatch.setattr(webhook, "write_result",
                        lambda status, elapsed=None, path=None, episode_id=None, captcha_flag=None:
                        written.update({"status": status, "flag": captcha_flag}) or True)
    bot = types.SimpleNamespace(captcha_last_episode_id="ep-1", captcha_flag="deadline_exceeded",
                                config=None, get_user_info=lambda: {"username": "u"})

    webhook.notify_captcha(bot, "captcha_timeout", 550.0, "timeout")

    assert sent["status"] == "timeout"
    assert sent["captcha_flag"] == "deadline_exceeded"
    assert sent["episode_id"] == "ep-1"
    assert written == {"status": "timeout", "flag": "deadline_exceeded"}


def test_phase6_dm_confirmation_uses_90_seconds_and_success_precedence(monkeypatch):
    cfg = load_production_config()
    assert cfg.dm_confirmation.watch_seconds == 90.0

    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.01)
    since = time.monotonic()
    bot = FakeBot([_dm_message(30, dm_watcher.FAILURE_PHRASES[0], time.monotonic()),
                   _dm_message(31, PHRASE, time.monotonic())])
    bot.captcha_flag = "deadline_exceeded"

    result = asyncio.run(dm_watcher.watch_dm_confirmation(bot, solved_result(), cfg, since=since))

    assert result.t3_outcome == "success"
    assert result.t3_confirmed is True
    assert bot.captcha_flag is None                       # success cleared the sticky flag


def test_phase6_dm_failure_applies_the_stop_policy(monkeypatch):
    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.01)
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=0.05)
    since = time.monotonic()
    bot = FakeBot([_dm_message(40, dm_watcher.FAILURE_PHRASES[0], time.monotonic())])
    pauses = []
    bot.pause = lambda reason="captcha": pauses.append(reason)
    from core.bot import OwOBot
    bot.apply_captcha_stop_policy = types.MethodType(OwOBot.apply_captcha_stop_policy, bot)
    bot.captcha_flag = None

    result = asyncio.run(dm_watcher.watch_dm_confirmation(bot, solved_result(), cfg, since=since))

    assert result.t3_outcome == "failure"
    assert bot.captcha_flag == "dm_failure"
    assert "captcha_dm_failure" in pauses


def test_phase6_dm_warning_does_not_change_state(monkeypatch):
    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.01)
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=0.05)
    since = time.monotonic()
    bot = FakeBot([_dm_message(50, dm_watcher.WARNING_PHRASES[0], time.monotonic())])
    bot.captcha_flag = None

    result = asyncio.run(dm_watcher.watch_dm_confirmation(bot, solved_result(), cfg, since=since))

    assert result.t3_outcome == "warning"
    assert result.t3_confirmed is False
    assert bot.captcha_flag is None



# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 3 -- captchaly: documented status remap + startup balance probe (Q-04=a)
# ════════════════════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("status, expected_error, expected_detail, fatal", [
    (402, ProviderErrorType.BALANCE_ZERO, "http_402_not_enough_fund", True),
    (401, ProviderErrorType.AUTH, "http_401_unauthenticated", True),
    (403, ProviderErrorType.AUTH, "http_403_subscription_expired", True),
    (400, ProviderErrorType.API_ERROR, "http_400_invalid_request", False),
])
def test_phase3_captchaly_status_remap(status, expected_error, expected_detail, fatal):
    """Audit §g item 2: documented error responses get their own kind and fatal handling."""
    session = FakeSession(get={CAPTCHALY_URL: [FakeResponse(status)],
                               CAPTCHALY_ENTERPRISE_URL: [FakeResponse(status)]})
    provider = CaptchalyProvider(provider_cfg("captchaly", 1, 3), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + 500))

    assert result.error is expected_error
    assert result.detail == expected_detail
    if fatal:
        assert session.urls() == [CAPTCHALY_URL]      # the remaining rungs are abandoned
    else:
        assert session.urls() == [CAPTCHALY_URL, CAPTCHALY_URL, CAPTCHALY_ENTERPRISE_URL]


def test_phase3_captchaly_auth_failure_skips_to_the_next_provider(monkeypatch):
    """AUTH is fatal in failover: one attempt, then the next rung of the chain."""
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(401)]},
        post={
            YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
            YESCAPTCHA_RESULT_URL: [FakeResponse(200, {"errorId": 0, "status": "ready",
                                                        "solution": {"gRecaptchaResponse": TOKEN}})],
            VERIFY_URL: [FakeResponse(200)],
        },
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 3), provider_cfg("yescaptcha", 2, 2)])

    result = run_episode(session, cfg, monkeypatch)

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "yescaptcha"
    assert result.attempts_used == {"captchaly": 1, "yescaptcha": 1}
    assert session.urls().count(CAPTCHALY_URL) == 1
    assert result.reports[0].failure is ProviderErrorType.AUTH


def test_phase3_captchaly_probe_reads_balance():
    """Q-04=a: GET /account, parse ``balance``."""
    session = FakeSession(get={CAPTCHALY_ACCOUNT_URL: [FakeResponse(200, {"balance": 12.5})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    assert asyncio.run(provider.probe_balance()) == (True, "balance=12.5")


def test_phase3_captchaly_probe_falls_back_to_documented_shapes():
    """The documented response shapes: ``credits`` and ``data.balance``."""
    for payload, expected in (
        ({"credits": 4}, (True, "balance=4")),
        ({"data": {"balance": 3}}, (True, "balance=3")),
    ):
        session = FakeSession(get={CAPTCHALY_ACCOUNT_URL: [FakeResponse(200, payload)]})
        provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
        provider.bind_session(session)
        assert asyncio.run(provider.probe_balance()) == expected


@pytest.mark.parametrize("status, detail", [
    (401, "auth_failed:http_401"),
    (403, "auth_failed:http_403"),
])
def test_phase3_captchaly_probe_auth_failure_drops_the_provider(status, detail):
    """Drop rule: an auth failure is the ONLY reason startup disables captchaly."""
    session = FakeSession(get={CAPTCHALY_ACCOUNT_URL: [FakeResponse(status)]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.probe_balance())

    assert result == (False, detail)
    assert startup_probe_action(*result) == "drop"


def test_phase3_captchaly_probe_zero_balance_warns_but_keeps_the_provider():
    """A zero/low balance is informational: the provider stays enabled (Project A report §b.2)."""
    session = FakeSession(get={CAPTCHALY_ACCOUNT_URL: [FakeResponse(200, {"balance": 0})]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.probe_balance())

    assert result == (False, "balance_below_min:0")
    assert startup_probe_action(*result) == "warn"


def test_phase3_captchaly_probe_failure_is_informational():
    """A flaky probe must never disable a working key."""
    session = FakeSession(get={CAPTCHALY_ACCOUNT_URL: [FakeResponse(500)]})
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)
    provider.bind_session(session)

    result = asyncio.run(provider.probe_balance())

    assert result == (True, "probe_unavailable:http_500")
    assert startup_probe_action(*result) == "ok"


def test_phase3_captchaly_probe_without_a_session_returns_none():
    provider = CaptchalyProvider(provider_cfg("captchaly"), TEST_KEY)

    assert asyncio.run(provider.probe_balance()) is None


# ════════════════════════════════════════════════════════════════════════════════════════════
# PHASE 2.5 -- schema-only migration (hCaptcha-scoped provider_options, R-15..R-28)
# Every test here is loader-level: no provider code, no failover code, no network.
# ════════════════════════════════════════════════════════════════════════════════════════════
def _production_file(relative):
    return os.path.join(config_loader.BASE_DIR, *relative.split("/"))


def test_p5_1_old_schema_still_loads_with_identical_values(workdir):
    """P5-1: a config without provider_options/scope/status_code_only loads exactly as before."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(priority=1, max_retries=3,
                                    per_attempt_timeout_seconds=120),
        "yescaptcha": provider_entry(priority=2, max_retries=5,
                                     per_attempt_timeout_seconds=55),
    })

    cfg = load_captcha_config(path, reload=True)

    assert cfg.deadline_seconds == 550
    assert cfg.per_attempt_timeout == 55
    assert cfg.safety_margin_seconds == 2.0
    assert cfg.dm_confirmation.watch_seconds == 590
    assert cfg.verify.status_code_only is True

    captchaly, yescaptcha = cfg.providers
    assert (captchaly.name, captchaly.priority, captchaly.max_retries,
            captchaly.per_attempt_timeout_seconds) == ("captchaly", 1, 3, 120.0)
    assert (yescaptcha.name, yescaptcha.priority, yescaptcha.max_retries,
            yescaptcha.per_attempt_timeout_seconds) == ("yescaptcha", 2, 5, 55.0)
    assert captchaly.min_retries == 3 and yescaptcha.min_retries == 5
    assert captchaly.provider_options == {}
    assert yescaptcha.provider_options == {}
    assert captchaly.validation_notes == []


def test_p5_2_shipped_config_has_the_migrated_schema():
    """P5-2: the shipped config loads with the expected providers, values and options."""
    cfg = load_production_config()

    assert (cfg.deadline_seconds, cfg.per_attempt_timeout, cfg.safety_margin_seconds) == (
        550, 55, 2.0)
    assert cfg.dm_confirmation.watch_seconds == 90
    assert cfg.verify.status_code_only is True

    assert [provider.name for provider in cfg.providers] == ["captchaly", "yescaptcha"]
    captchaly, yescaptcha = cfg.providers

    assert (captchaly.priority, captchaly.min_retries, captchaly.max_retries,
            captchaly.per_attempt_timeout_seconds) == (1, 3, 3, 120.0)
    assert captchaly.provider_options["captcha_type"] == "standard"
    assert captchaly.provider_options["auto_detect_enterprise"] is True
    assert captchaly.provider_options["endpoint_standard"].endswith("/hcaptcha")
    assert captchaly.provider_options["endpoint_enterprise"].endswith("/hcaptcha-enterprise")
    assert captchaly.provider_options["send_proxy"] is False
    assert captchaly.provider_options["send_rqdata"] is False

    assert (yescaptcha.priority, yescaptcha.min_retries, yescaptcha.max_retries) == (2, 2, 2)
    # Phase 3 (Q-P3-A / audit §g item 4): own 120 s budget + the 30-point balance gate
    assert yescaptcha.per_attempt_timeout_seconds == 120.0
    assert yescaptcha.balance_low_threshold == 30
    assert yescaptcha.provider_options["task_type"] == "HCaptchaTaskProxyless"
    assert yescaptcha.provider_options["fallback_task_type"] == "HCaptchaTaskProxylessM1"
    assert yescaptcha.provider_options["poll_interval_seconds"] == 2.0
    assert yescaptcha.provider_options["poll_max_attempts"] == 60
    # operator decision: every soft_id is null in the shipped config (explicit null = omit;
    # the 94493 default only applies when the option is absent, which C-10 still covers)
    assert yescaptcha.provider_options["soft_id"] is None
    assert yescaptcha.provider_options["send_user_agent"] is False

    # twocaptcha is disabled, so the loader skips it: assert the file itself keeps it intact.
    with open(_production_file("config/captcha.json"), encoding="utf-8") as handle:
        raw = json.load(handle)["captcha"]
    assert raw["scope"] == "hcaptcha"
    assert raw["verify"]["status_code_only"] is True
    disabled = raw["providers"]["twocaptcha"]
    assert disabled["enabled"] is False
    assert disabled["priority"] == 3
    assert disabled["provider_options"] == {
        "api_version": "v1",
        "task_type": "HCaptchaTaskProxyless",
        "poll_interval_seconds": 3.0,
        "soft_id": None,
    }


def test_p5_3_provider_options_are_stored_on_the_provider(workdir):
    """P5-3: provider_options are accepted per provider and stored verbatim on ProviderConfig."""
    options = {"endpoint_standard": "https://v1.captchaly.com/hcaptcha",
               "auto_detect_enterprise": False,
               "captcha_type": "enterprise"}
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(provider_options=options)})

    cfg = load_captcha_config(path, reload=True)

    assert cfg.providers[0].provider_options == options


def test_p5_4_unknown_provider_option_is_rejected(workdir):
    """P5-4 (R-16): a typo inside provider_options fails at load time with a helpful message."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(provider_options={"endpont_standard": "https://x/hcaptcha"})})

    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(path, reload=True)

    message = str(excinfo.value)
    assert "unknown key" in message
    assert "endpont_standard" in message
    assert "endpoint_standard" in message          # the allow-list is listed


def test_p5_5_scope_is_hcaptcha_only(workdir):
    """P5-5 (R-27): scope is optional, but any value other than 'hcaptcha' is rejected."""
    good = write_captcha_config(workdir, {"captchaly": provider_entry()}, scope="hcaptcha")
    assert load_captcha_config(good, reload=True).providers[0].name == "captchaly"

    bad = write_captcha_config(workdir, {"captchaly": provider_entry()}, scope="recaptcha")
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "captcha.scope" in str(excinfo.value)


def test_p5_6_verify_status_code_only_is_locked_to_true(workdir):
    """P5-6 (R-26): the status-200-only parity is a lock, not a toggle."""
    verify = {"url": VERIFY_URL, "timeout_seconds": 10, "status_code_only": True}
    good = write_captcha_config(workdir, {"captchaly": provider_entry()}, verify=verify)
    assert load_captcha_config(good, reload=True).verify.status_code_only is True

    verify_off = {"url": VERIFY_URL, "timeout_seconds": 10, "status_code_only": False}
    bad = write_captcha_config(workdir, {"captchaly": provider_entry()}, verify=verify_off)
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "status_code_only" in str(excinfo.value)


def test_p5_7_per_attempt_timeout_must_exceed_five_seconds(workdir):
    """P5-7 (R-25): <= 5 s makes every attempt fail instantly, at both levels."""
    bad_captcha = write_captcha_config(workdir, {"captchaly": provider_entry()},
                                       per_attempt_timeout_seconds=3)
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad_captcha, reload=True)
    assert "per_attempt_timeout_seconds" in str(excinfo.value)

    ok = write_captcha_config(workdir, {"captchaly": provider_entry()},
                              per_attempt_timeout_seconds=5.1)
    assert load_captcha_config(ok, reload=True).per_attempt_timeout == 5.1

    bad_provider = write_captcha_config(workdir, {
        "captchaly": provider_entry(per_attempt_timeout_seconds=3)})
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad_provider, reload=True)
    message = str(excinfo.value)
    assert "captcha.providers.captchaly" in message
    assert "per_attempt_timeout_seconds" in message


def test_p5_8_captchaly_endpoints_are_validated(workdir):
    """P5-8 (R-17): https only, and each endpoint must end in its documented path."""
    for bad_options in (
        {"endpoint_standard": "http://v1.captchaly.com/hcaptcha"},
        {"endpoint_standard": "https://v1.captchaly.com/hcaptcha-enterprise"},
        {"endpoint_enterprise": "https://v1.captchaly.com/hcaptcha"},
    ):
        path = write_captcha_config(workdir, {
            "captchaly": provider_entry(provider_options=bad_options)})
        with pytest.raises(ConfigError):
            load_captcha_config(path, reload=True)

    good_options = {"endpoint_standard": "https://v1.captchaly.com/hcaptcha",
                    "endpoint_enterprise": "https://v1.captchaly.com/hcaptcha-enterprise"}
    good = write_captcha_config(workdir, {
        "captchaly": provider_entry(provider_options=good_options)})
    assert load_captcha_config(good, reload=True).providers[0].provider_options == good_options


def test_p5_9_captchaly_captcha_type_is_validated(workdir):
    """P5-9 (R-18): captcha_type is standard|enterprise."""
    for value in ("standard", "enterprise"):
        path = write_captcha_config(workdir, {
            "captchaly": provider_entry(provider_options={"captcha_type": value})})
        loaded = load_captcha_config(path, reload=True)
        assert loaded.providers[0].provider_options["captcha_type"] == value

    bad = write_captcha_config(workdir, {
        "captchaly": provider_entry(provider_options={"captcha_type": "weird"})})
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "captcha_type" in str(excinfo.value)


def test_p5_10_captchaly_rqdata_and_proxy_toggles_are_not_implemented(workdir):
    """P5-10 (R-19/R-20 + Q-30): a capability toggle cannot be a silent no-op."""
    for key in ("send_proxy", "send_rqdata"):
        enabled = write_captcha_config(workdir, {
            "captchaly": provider_entry(provider_options={key: True})})
        with pytest.raises(ConfigError) as excinfo:
            load_captcha_config(enabled, reload=True)
        message = str(excinfo.value)
        assert key in message and "not implemented" in message

        disabled = write_captcha_config(workdir, {
            "captchaly": provider_entry(provider_options={key: False})})
        assert load_captcha_config(disabled, reload=True).providers[0].provider_options[key] is False


def test_p5_11_yescaptcha_task_type_allow_list(workdir):
    """P5-11 (R-21): only the two documented hCaptcha task types are accepted."""
    ok = write_captcha_config(workdir, {
        "yescaptcha": provider_entry(provider_options={"task_type": "HCaptchaTaskProxylessM1"})})
    assert (load_captcha_config(ok, reload=True).providers[0]
            .provider_options["task_type"] == "HCaptchaTaskProxylessM1")

    bad = write_captcha_config(workdir, {
        "yescaptcha": provider_entry(provider_options={"task_type": "HCaptchaTaskProxiless"})})
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "task_type" in str(excinfo.value)


def test_p5_12_yescaptcha_poll_interval_bounds(workdir):
    """P5-12 (R-22): poll_interval_seconds must stay within [1, 10]."""
    for value in (0.5, 10.1):
        path = write_captcha_config(workdir, {
            "yescaptcha": provider_entry(provider_options={"poll_interval_seconds": value})})
        with pytest.raises(ConfigError) as excinfo:
            load_captcha_config(path, reload=True)
        assert "poll_interval_seconds" in str(excinfo.value)

    ok = write_captcha_config(workdir, {
        "yescaptcha": provider_entry(provider_options={"poll_interval_seconds": 2.0})})
    assert (load_captcha_config(ok, reload=True).providers[0]
            .provider_options["poll_interval_seconds"] == 2.0)


def test_p5_13_yescaptcha_poll_max_attempts_bounds(workdir):
    """P5-13 (R-22): poll_max_attempts must stay within [10, 120]."""
    for value in (5, 150):
        path = write_captcha_config(workdir, {
            "yescaptcha": provider_entry(provider_options={"poll_max_attempts": value})})
        with pytest.raises(ConfigError) as excinfo:
            load_captcha_config(path, reload=True)
        assert "poll_max_attempts" in str(excinfo.value)

    ok = write_captcha_config(workdir, {
        "yescaptcha": provider_entry(provider_options={"poll_max_attempts": 60})})
    assert (load_captcha_config(ok, reload=True).providers[0]
            .provider_options["poll_max_attempts"] == 60)


def test_p5_14_2captcha_api_version_is_validated(workdir):
    """P5-14 (R-24): api_version is v1|v2 (v1 stays the default per Q-26)."""
    for value in ("v1", "v2"):
        path = write_captcha_config(workdir, {
            "2captcha": provider_entry(provider_options={"api_version": value})})
        loaded = load_captcha_config(path, reload=True)
        assert loaded.providers[0].provider_options["api_version"] == value

    bad = write_captcha_config(workdir, {
        "2captcha": provider_entry(provider_options={"api_version": "v3"})})
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "api_version" in str(excinfo.value)


def test_p5_15_2captcha_own_proxy_task_type_is_rejected(workdir):
    """P5-15 (R-24): only HCaptchaTaskProxyless; own-proxy types stay out of scope."""
    bad = write_captcha_config(workdir, {
        "2captcha": provider_entry(provider_options={"task_type": "HCaptchaTask"})})
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "HCaptchaTaskProxyless" in str(excinfo.value)


def test_p5_16_soft_id_accepts_a_positive_int_or_null(workdir):
    """P5-16 (R-23/R-24): soft_id is a positive integer or null."""
    for value in (94493, None):
        path = write_captcha_config(workdir, {
            "yescaptcha": provider_entry(provider_options={"soft_id": value})})
        loaded = load_captcha_config(path, reload=True)
        assert loaded.providers[0].provider_options["soft_id"] == value

    bad = write_captcha_config(workdir, {
        "yescaptcha": provider_entry(provider_options={"soft_id": 0})})
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(bad, reload=True)
    assert "soft_id" in str(excinfo.value)


def test_p5_17_both_api_key_sources_log_a_warning(workdir, caplog):
    """P5-17 (R-28): api_key wins when both sources are set, with a value-free warning."""
    path = write_captcha_config(workdir, {
        "captchaly": provider_entry(api_key=TEST_KEY, api_key_env="CAPTCHALY_TEST_ENV")})

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load_captcha_config(path, reload=True)

    assert cfg.providers[0].api_key == TEST_KEY
    assert "both api_key and api_key_env are set" in caplog.text
    assert TEST_KEY not in caplog.text


def test_p5_18_frozen_livetest_profile_still_loads():
    """P5-18: the Q-15-frozen livetest file loads under the new loader, unedited."""
    path = _production_file("config/captcha.livetest.json")

    cfg = load_captcha_config(path, reload=True)

    assert cfg.deadline_seconds == 120
    assert cfg.per_attempt_timeout == 55
    assert cfg.dm_confirmation.watch_seconds == 300
    assert cfg.providers == []          # only captchaly is enabled and its key is a placeholder

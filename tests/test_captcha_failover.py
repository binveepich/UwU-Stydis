"""Tests for the multi-provider captcha failover subsystem.

No network, no real credentials: a small fake aiohttp session replays scripted responses, and a
fake provider covers the "never exceeds the deadline" guarantee.

Run with:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import logging
import time
import types


from utils.captcha_solver import dm_watcher, failover
from utils.captcha_solver.base import (
    CaptchaProvider,
    CaptchaResult,
    CaptchaStatus,
    ProviderErrorType,
    ProviderResult,
)
from utils.captcha_solver.config_loader import (
    CaptchaConfig,
    DmConfirmationConfig,
    ProviderConfig,
    VerifyConfig,
)
from utils.captcha_solver.failover import build_providers, run_failover
from utils.captcha_solver.verify import verify_token

SITEKEY = "site-key-for-tests"
PAGE_URL = "https://owobot.com"
VERIFY_URL = "https://owobot.com/api/captcha/verify"
CAPTCHALY_URL = "https://v1.captchaly.com/hcaptcha"
CAPTCHALY_ENTERPRISE_URL = "https://v1.captchaly.com/hcaptcha-enterprise"
YESCAPTCHA_CREATE_URL = "https://api.yescaptcha.com/createTask"
YESCAPTCHA_RESULT_URL = "https://api.yescaptcha.com/getTaskResult"
TWOCAPTCHA_IN_URL = "https://2captcha.com/in.php"
TOKEN = "test-token-no-real-value"
TEST_API_KEY = "test-api-key-no-real-value"
PHRASE = "I have verified that you are human!"
OWO_ID = "408785106942164992"


# ---------------------------------------------------------------------------------------------
# fake aiohttp session
# ---------------------------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status = status
        self._payload = payload
        self._text = text

    async def json(self, content_type=None):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class FakeSession:
    """Replays scripted responses. A route with more than one response consumes them in order;
    the last response is then returned forever."""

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


class ExplodingSession:
    """Any HTTP call is a test failure (used by the MISCONFIGURED case)."""

    def get(self, *args, **kwargs):
        raise AssertionError("no HTTP GET allowed in this scenario")

    def post(self, *args, **kwargs):
        raise AssertionError("no HTTP POST allowed in this scenario")


# ---------------------------------------------------------------------------------------------
# config builders
# ---------------------------------------------------------------------------------------------
def provider_cfg(name, priority, max_retries, api_key=TEST_API_KEY):
    return ProviderConfig(
        name=name,
        enabled=True,
        priority=priority,
        max_retries=max_retries,
        api_key_env="%s_TEST_API_KEY" % name.upper(),
        api_key=api_key,
        website_key=SITEKEY,
        website_url=PAGE_URL,
        per_attempt_timeout=55.0,
    )


def captcha_cfg(providers, deadline_seconds=30.0, per_attempt=55.0,
                dm_enabled=False, watch_seconds=2.0):
    return CaptchaConfig(
        enabled=True,
        deadline_seconds=deadline_seconds,
        per_attempt_timeout=per_attempt,
        verify=VerifyConfig(url=VERIFY_URL, timeout_seconds=5.0),
        dm_confirmation=DmConfirmationConfig(
            enabled=dm_enabled, watch_seconds=watch_seconds, phrase=PHRASE),
        providers=providers,
        website_key=SITEKEY,
        website_url=PAGE_URL,
    )


def solved_result():
    return CaptchaResult(status=CaptchaStatus.SOLVED, token=TOKEN, provider="captchaly",
                         attempts_used={"captchaly": 1}, elapsed_seconds=1.0, reason=None)


def run_episode(session, cfg, bot=None):
    """Run ``run_failover`` with the owobot.com OAuth stubbed: `session` is handed back as-is.

    The OAuth flow itself is covered by tests/test_captcha_session.py; these tests are about the
    provider ordering / verify / deadline state machine.
    """
    async def fake_prepare(bot_arg, discord_token, user_id):
        return session

    original = failover.prepare_owo_session
    failover.prepare_owo_session = fake_prepare
    try:
        return asyncio.run(run_failover(
            bot=bot, discord_token="test-discord-token", user_id="test-user-id",
            sitekey=SITEKEY, url=PAGE_URL, cfg=cfg))
    finally:
        failover.prepare_owo_session = original


# ---------------------------------------------------------------------------------------------
# acceptance 1a: Captchaly succeeds on attempt 1
# ---------------------------------------------------------------------------------------------
def test_captchaly_succeeds_on_first_attempt():
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]},
        post={VERIFY_URL: [FakeResponse(200)]},
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 3)])

    result = run_episode(session, cfg)

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "captchaly"
    assert result.token == TOKEN
    assert result.attempts_used == {"captchaly": 1}
    assert result.reason is None
    assert result.t3_confirmed is False          # T3 is filled in later, by the DM watcher
    assert result.elapsed_seconds <= cfg.deadline_seconds
    assert session.urls() == [CAPTCHALY_URL, VERIFY_URL]
    assert session.calls[0]["kwargs"]["params"] == {"url": PAGE_URL, "sitekey": SITEKEY}
    assert session.calls[1]["kwargs"]["json"] == {"token": TOKEN}


# ---------------------------------------------------------------------------------------------
# acceptance 1b: Captchaly exhausts, YesCaptcha succeeds on attempt 2
# ---------------------------------------------------------------------------------------------
def test_failover_to_yescaptcha_after_captchaly_exhausts():
    # Phase 2: captchaly runs its own ladder (S,S,E for max_retries=3) inside ONE failover
    # attempt, so failover reports 1 attempt and the ladder itself issues 2 standard GETs plus
    # 1 enterprise GET. Every rung answers 500 -> API_ERROR -> next provider.
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(500)],
             CAPTCHALY_ENTERPRISE_URL: [FakeResponse(500)]},
        post={
            YESCAPTCHA_CREATE_URL: [
                FakeResponse(200, {"errorId": 1, "errorCode": "ERROR_TASK_FAILED"}),   # attempt 1
                FakeResponse(200, {"errorId": 0, "taskId": "task-1"}),                # attempt 2
            ],
            YESCAPTCHA_RESULT_URL: [
                FakeResponse(200, {"errorId": 0, "status": "ready",
                                   "solution": {"gRecaptchaResponse": TOKEN}}),
            ],
            VERIFY_URL: [FakeResponse(200)],
        },
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 3), provider_cfg("yescaptcha", 2, 5)])

    result = run_episode(session, cfg)

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "yescaptcha"
    assert result.attempts_used == {"captchaly": 1, "yescaptcha": 2}
    assert result.elapsed_seconds <= cfg.deadline_seconds
    # the ladder spent the 3 rungs on its own: 2 standard + 1 enterprise
    assert session.urls().count(CAPTCHALY_URL) == 2
    assert session.urls().count(CAPTCHALY_ENTERPRISE_URL) == 1
    assert session.urls().count(YESCAPTCHA_CREATE_URL) == 2
    assert session.urls().count(VERIFY_URL) == 1


# ---------------------------------------------------------------------------------------------
# acceptance 1c: all providers exhausted
# ---------------------------------------------------------------------------------------------
def test_all_providers_exhausted_returns_failed():
    # Phase 2: captchaly is one failover attempt (its own S,E ladder for max_retries=2).
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(500)],
             CAPTCHALY_ENTERPRISE_URL: [FakeResponse(500)]},
        post={YESCAPTCHA_CREATE_URL: [
            FakeResponse(200, {"errorId": 1, "errorCode": "ERROR_TASK_FAILED"})]},
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 2), provider_cfg("yescaptcha", 2, 2)],
                      deadline_seconds=40.0)

    result = run_episode(session, cfg)

    assert result.status is CaptchaStatus.FAILED
    assert result.token is None
    assert result.provider is None
    assert result.reason is not None
    assert result.attempts_used == {"captchaly": 1, "yescaptcha": 2}
    assert result.elapsed_seconds <= cfg.deadline_seconds
    assert VERIFY_URL not in session.urls()        # no token -> nothing to verify


# ---------------------------------------------------------------------------------------------
# acceptance 1d: verify 500 marks the provider fatal and the next provider is tried
# ---------------------------------------------------------------------------------------------
def test_verify_rejection_skips_provider_and_tries_next():
    # Phase 2: captchaly verifies inline. Retries=3 -> S,S,E: every rung yields a token that
    # OwO rejects, so the ladder returns VERIFY_REJECTED (fatal) and failover moves on. The
    # next provider's token is the 4th and last verify of the episode.
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(200, {"token": "rejected-token"})],
             CAPTCHALY_ENTERPRISE_URL: [FakeResponse(200, {"token": "rejected-token"})]},
        post={
            VERIFY_URL: [FakeResponse(500, text="rejected"), FakeResponse(500, text="rejected"),
                         FakeResponse(500, text="rejected"), FakeResponse(200)],
            YESCAPTCHA_CREATE_URL: [FakeResponse(200, {"errorId": 0, "taskId": "task-1"})],
            YESCAPTCHA_RESULT_URL: [FakeResponse(
                200, {"errorId": 0, "status": "ready",
                      "solution": {"gRecaptchaResponse": TOKEN}})],
        },
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 3), provider_cfg("yescaptcha", 2, 5)])

    result = run_episode(session, cfg)

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "yescaptcha"
    # one Captchaly failover attempt (its 3 rungs all rejected), one YesCaptcha attempt
    assert result.attempts_used == {"captchaly": 1, "yescaptcha": 1}
    assert session.urls().count(VERIFY_URL) == 4


# ---------------------------------------------------------------------------------------------
# acceptance 1e: BALANCE_ZERO skips the provider without consuming its retries
# ---------------------------------------------------------------------------------------------
def test_balance_zero_skips_provider_immediately():
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(500)]},
        post={YESCAPTCHA_CREATE_URL: [
            FakeResponse(200, {"errorId": 1, "errorCode": "ERROR_ZERO_BALANCE"})]},
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 1), provider_cfg("yescaptcha", 2, 5)],
                      deadline_seconds=40.0)

    result = run_episode(session, cfg)

    assert result.status is CaptchaStatus.FAILED
    assert result.reason == "balance_zero"
    assert result.attempts_used == {"captchaly": 1, "yescaptcha": 1}
    assert session.urls().count(YESCAPTCHA_CREATE_URL) == 1      # max_retries=5 not consumed


# ---------------------------------------------------------------------------------------------
# acceptance 1f: UNSOLVABLE skips the provider and the next one is tried
# ---------------------------------------------------------------------------------------------
def test_unsolvable_skips_provider_and_tries_next():
    # Phase 2: 503 is not terminal per rung; the ladder S,S,E answers 503 everywhere, so the
    # provider returns UNSOLVABLE after 3 GETs and counts as ONE failover attempt.
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(503)],
             CAPTCHALY_ENTERPRISE_URL: [FakeResponse(503)]},
        post={YESCAPTCHA_CREATE_URL: [
            FakeResponse(200, {"errorId": 1, "errorCode": "ERROR_TASK_FAILED"})]},
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 3), provider_cfg("yescaptcha", 2, 1)],
                      deadline_seconds=40.0)

    result = run_episode(session, cfg)

    assert result.status is CaptchaStatus.FAILED
    assert result.attempts_used == {"captchaly": 1, "yescaptcha": 1}
    assert result.reason == "ERROR_TASK_FAILED"
    assert session.urls().count(CAPTCHALY_URL) == 2              # S,S of the ladder
    assert session.urls().count(CAPTCHALY_ENTERPRISE_URL) == 1   # E of the ladder
    assert session.urls().count(YESCAPTCHA_CREATE_URL) == 1      # next provider was tried


# ---------------------------------------------------------------------------------------------
# acceptance 2: a provider that ignores the deadline cannot push the episode past it
# ---------------------------------------------------------------------------------------------
class SlowProvider(CaptchaProvider):
    name = "slow"

    def __init__(self, cfg, api_key, sleep_seconds=60.0):
        super().__init__(cfg, api_key)
        self.sleep_seconds = sleep_seconds

    async def solve(self, url, sitekey, deadline):
        await asyncio.sleep(self.sleep_seconds)     # deliberately ignores `deadline`
        return ProviderResult(None, self.sleep_seconds, ProviderErrorType.TIMEOUT, "never")


def test_hard_deadline_cuts_a_provider_that_ignores_it(monkeypatch):
    cfg = captcha_cfg([provider_cfg("slow", 1, 5)], deadline_seconds=5.5)
    provider = SlowProvider(cfg.providers[0], TEST_API_KEY)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: [provider])

    started = time.monotonic()
    result = run_episode(ExplodingSession(), cfg)
    wall = time.monotonic() - started

    assert result.status is CaptchaStatus.DEADLINE_EXCEEDED
    assert result.attempts_used == {"slow": 1}
    assert result.elapsed_seconds <= cfg.deadline_seconds
    assert wall <= cfg.deadline_seconds + 1.0     # one second of scheduler slack, no 60 s sleep


# ---------------------------------------------------------------------------------------------
# acceptance 3: every provider disabled -> MISCONFIGURED immediately, no HTTP at all
# ---------------------------------------------------------------------------------------------
def test_no_provider_available_is_misconfigured_without_http():
    cfg = captcha_cfg([])

    started = time.monotonic()
    result = run_episode(ExplodingSession(), cfg)
    wall = time.monotonic() - started

    assert result.status is CaptchaStatus.MISCONFIGURED
    assert result.reason == "no_provider_available"
    assert result.attempts_used == {}
    assert result.elapsed_seconds == 0.0
    assert wall < 1.0


# ---------------------------------------------------------------------------------------------
# acceptance 4: an enabled provider without an env var is skipped, not fatal
# ---------------------------------------------------------------------------------------------
def test_build_providers_skips_provider_without_key(monkeypatch, caplog):
    monkeypatch.delenv("MISSING_KEY_ENV", raising=False)
    broken = provider_cfg("captchaly", 1, 3, api_key="")
    broken.api_key_env = "MISSING_KEY_ENV"

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        providers = build_providers(captcha_cfg([broken]))

    assert providers == []
    assert "MISSING_KEY_ENV" in caplog.text
    assert "captchaly" in caplog.text


# ---------------------------------------------------------------------------------------------
# 2Captcha speaks a different (form/query) protocol
# ---------------------------------------------------------------------------------------------
def test_2captcha_uses_form_protocol_and_maps_balance_zero():
    session = FakeSession(
        post={TWOCAPTCHA_IN_URL: [
            FakeResponse(200, {"status": 0, "request": "ERROR_ZERO_BALANCE"})]},
    )
    # Phase 4 (Q-20=a): the canonical provider key is "twocaptcha" now.
    cfg = captcha_cfg([provider_cfg("twocaptcha", 3, 3)])

    result = run_episode(session, cfg)

    assert result.attempts_used == {"twocaptcha": 1}
    assert result.reason == "balance_zero"
    # Phase 4: the balance probe (res.php?action=getbalance) is the first HTTP call, so select
    # the submit by URL instead of relying on call order.
    submit = [call for call in session.calls if call["url"] == TWOCAPTCHA_IN_URL][0]
    form = submit["kwargs"]["data"]
    assert form["method"] == "hcaptcha"
    assert form["sitekey"] == SITEKEY
    assert form["pageurl"] == PAGE_URL
    assert form["json"] == "1"
    assert "json" not in submit["kwargs"]          # form-encoded, not JSON


# ---------------------------------------------------------------------------------------------
# verify helper
# ---------------------------------------------------------------------------------------------
def test_verify_budget_insufficient_does_not_call_http():
    cfg = captcha_cfg([])
    result = asyncio.run(verify_token(ExplodingSession(), TOKEN, cfg, time.monotonic() + 1.0))
    assert result.success is False
    assert result.reason == "budget_insufficient"


def test_verify_treats_http_200_as_success():
    session = FakeSession(post={VERIFY_URL: [FakeResponse(200)]})
    result = asyncio.run(verify_token(session, TOKEN, captcha_cfg([]), time.monotonic() + 30))
    assert result.success is True
    assert result.status == 200


# ---------------------------------------------------------------------------------------------
# T3 DM watcher
# ---------------------------------------------------------------------------------------------
class FakeReplies:
    """Minimal stand-in for core.replies.ReplyWaiter.wait_reply()."""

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


def test_dm_watcher_confirms_t3(monkeypatch):
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=5.0)
    since = time.monotonic()
    bot = FakeBot([_dm_message(10, PHRASE, time.monotonic())])

    result = asyncio.run(dm_watcher.watch_dm_confirmation(bot, solved_result(), cfg, since=since))

    assert result.t3_confirmed is True


def test_dm_watcher_times_out_without_confirmation(monkeypatch):
    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.05)
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=0.2)
    since = time.monotonic()
    bot = FakeBot([_dm_message(10, "some other OwO message", time.monotonic())])

    result = asyncio.run(dm_watcher.watch_dm_confirmation(bot, solved_result(), cfg, since=since))

    assert result.t3_confirmed is False


def test_dm_watcher_ignores_confirmation_from_before_the_episode(monkeypatch):
    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.05)
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=0.2)
    since = time.monotonic()
    # an old confirmation (from a previous captcha) must not count
    bot = FakeBot([_dm_message(5, PHRASE, since - 30.0)])

    result = asyncio.run(dm_watcher.watch_dm_confirmation(bot, solved_result(), cfg, since=since))

    assert result.t3_confirmed is False


def test_dm_watcher_skips_non_solved_and_disabled(monkeypatch):
    failed = CaptchaResult(status=CaptchaStatus.FAILED, token=None, provider=None,
                           attempts_used={}, elapsed_seconds=1.0, reason="x")
    cfg = captcha_cfg([], dm_enabled=True, watch_seconds=0.1)

    started = time.monotonic()
    assert asyncio.run(dm_watcher.watch_dm_confirmation(FakeBot(), failed, cfg)) is failed
    assert time.monotonic() - started < 0.1

    disabled = captcha_cfg([], dm_enabled=False, watch_seconds=0.1)
    started = time.monotonic()
    assert asyncio.run(dm_watcher.watch_dm_confirmation(FakeBot(), solved_result(), disabled))
    assert time.monotonic() - started < 0.1


def test_fetch_dm_history_since_filters_old_and_other_channels():
    now = time.monotonic()
    bot = FakeBot([
        _dm_message(1, "old confirmation", now - 120.0),          # before `since`
        {"id": 2, "channel_id": "farm-channel", "content": "hunt", "ts": now},
        _dm_message(3, "new DM", now),
    ])

    messages = asyncio.run(dm_watcher.fetch_owo_dm_history_since(bot, now - 10.0, watermark=0))

    assert [m["content"] for m in messages] == ["new DM"]


# ---------------------------------------------------------------------------------------------
# acceptance 6: every log line of the subsystem carries the "[captcha] " prefix
# ---------------------------------------------------------------------------------------------
def test_failover_log_lines_are_prefixed(caplog):
    session = FakeSession(
        get={CAPTCHALY_URL: [FakeResponse(200, {"token": TOKEN})]},
        post={VERIFY_URL: [FakeResponse(200)]},
    )
    cfg = captcha_cfg([provider_cfg("captchaly", 1, 1)])

    with caplog.at_level(logging.DEBUG, logger="owo.captcha"):
        run_episode(session, cfg)

    messages = [r.getMessage() for r in caplog.records if r.name.startswith("owo.captcha")]
    assert messages, "the failover state machine must log its progress"
    assert all(m.startswith("[captcha] ") for m in messages), messages

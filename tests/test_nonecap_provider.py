"""NoneCap (4th hCaptcha provider): config validation, Bearer-key redaction, solve / poll, error mapping, startup probe and
interoperability with the existing providers inside run_failover. Fakes only: no network, no real sleeping."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import types

import aiohttp
import pytest

from core.log import redact
from utils.captcha_solver import config_loader, failover
from utils.captcha_solver.base import CaptchaStatus, ProviderErrorType
from utils.captcha_solver.config_loader import (
    CaptchaConfig, ConfigError, DmConfirmationConfig, ProviderConfig, VerifyConfig, load_captcha_config)
from utils.captcha_solver.failover import PROVIDER_CLASSES, apply_startup_probe, build_providers, run_failover
from utils.captcha_solver.nonecap_provider import NoneCapProvider, classify_http_status

SITEKEY = "site-key-for-tests"
PAGE_URL = "https://owobot.com"
VERIFY_URL = "https://owobot.com/api/captcha/verify"
SOLVES_URL = "https://api.nonecap.com/v1/solves"
POLL_URL = "https://api.nonecap.com/v1/solves/solve_abc"
ME_URL = "https://api.nonecap.com/v1/me"
YES_CREATE = "https://api.yescaptcha.com/createTask"
YES_RESULT = "https://api.yescaptcha.com/getTaskResult"
TOKEN = "P1_test-token-no-real-value"
FAKE_KEY = "nc_live_" + "Zz9Yy8Xx" * 4          # shaped like a real key, not one
PHRASE = "I have verified that you are human!"


# ---- fakes -----------------------------------------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    async def json(self, content_type=None):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class FakeSession:
    """Scripted aiohttp session: a route with several responses consumes them in order, the last one repeats."""

    def __init__(self, get=None, post=None):
        self.get_routes = {u: list(v) for u, v in (get or {}).items()}
        self.post_routes = {u: list(v) for u, v in (post or {}).items()}
        self.calls = []

    def _call(self, method, url, kwargs):
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        queue = (self.get_routes if method == "GET" else self.post_routes).get(url)
        if not queue:
            raise AssertionError("unexpected %s %s" % (method, url))
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kwargs):
        return self._call("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._call("POST", url, kwargs)

    def urls(self):
        return [c["url"] for c in self.calls]


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    slept = []

    async def fake_sleep(seconds, *args, **kwargs):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return slept


def provider_cfg(name="nonecap", priority=1, max_retries=2, api_key=FAKE_KEY, options=None, per_attempt_seconds=None,
                 balance_low_threshold=None):
    return ProviderConfig(
        name=name, enabled=True, priority=priority, max_retries=max_retries,
        api_key_env="%s_TEST_API_KEY" % name.upper(), api_key=api_key,
        website_key=SITEKEY, website_url=PAGE_URL, per_attempt_timeout=55.0,
        per_attempt_timeout_seconds=per_attempt_seconds, balance_low_threshold=balance_low_threshold,
        provider_options=options or {})


def make(session, **kwargs):
    provider = NoneCapProvider(provider_cfg(**kwargs), FAKE_KEY)
    provider.bind_session(session)
    return provider


def solve(provider, seconds=60):
    return asyncio.run(provider.solve(PAGE_URL, SITEKEY, time.monotonic() + seconds))


def solved(token=TOKEN, sid="solve_abc"):
    return {"id": sid, "status": "solved", "token": token}


# ---- registry / contract ---------------------------------------------------------------------------------------------
def test_nonecap_is_registered_and_the_existing_providers_are_untouched():
    assert PROVIDER_CLASSES["nonecap"] is NoneCapProvider
    assert {"captchaly", "yescaptcha", "twocaptcha", "2captcha"} <= set(PROVIDER_CLASSES)
    assert failover._DEPRECATED_PROVIDER_ALIASES == {"2captcha": "twocaptcha"}


def test_nonecap_repr_never_contains_the_key():
    assert FAKE_KEY not in repr(NoneCapProvider(provider_cfg(), FAKE_KEY))


def test_build_providers_registers_the_key_as_a_secret(monkeypatch):
    import core.log as log_module

    monkeypatch.setattr(log_module, "_secrets", set())
    monkeypatch.setattr(failover, "register_secret", log_module.register_secret)
    cfg = CaptchaConfig(enabled=True, deadline_seconds=30.0, per_attempt_timeout=55.0,
                        verify=VerifyConfig(url=VERIFY_URL, timeout_seconds=5.0),
                        dm_confirmation=DmConfirmationConfig(enabled=False, watch_seconds=2.0, phrase=PHRASE),
                        providers=[provider_cfg()], website_key=SITEKEY, website_url=PAGE_URL)
    built = build_providers(cfg)
    assert [p.name for p in built] == ["nonecap"]
    assert FAKE_KEY in log_module._secrets
    assert FAKE_KEY not in redact("provider key was %s" % FAKE_KEY)


# ---- config validation -----------------------------------------------------------------------------------------------
def base_config(nonecap):
    return {"captcha": {
        "enabled": True, "scope": "hcaptcha", "deadline_seconds": 550, "per_attempt_timeout_seconds": 55,
        "verify": {"url": VERIFY_URL, "timeout_seconds": 10, "status_code_only": True},
        "dm_confirmation": {"enabled": True, "watch_seconds": 90, "phrase": PHRASE},
        "providers": {"nonecap": nonecap}}}


def load(workdir, nonecap):
    path = os.path.join(workdir, "captcha.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(base_config(nonecap)))
    config_loader.clear_config_cache()
    try:
        return load_captcha_config(path, reload=True)
    finally:
        config_loader.clear_config_cache()


def entry(**overrides):
    value = {"enabled": True, "priority": 4, "max_retries": 3, "api_key": FAKE_KEY}
    value.update(overrides)
    return value


def test_valid_nonecap_config_loads_with_its_options(workdir):
    cfg = load(workdir, entry(per_attempt_timeout_seconds=120, provider_options={
        "wait_seconds": 30, "poll_interval_seconds": 2.0, "poll_max_attempts": 60, "balance_low_threshold": 5}))
    [p] = cfg.providers
    assert (p.name, p.priority, p.api_key, p.per_attempt_timeout_seconds) == ("nonecap", 4, FAKE_KEY, 120.0)
    assert p.provider_options["wait_seconds"] == 30


@pytest.mark.parametrize("options, message", [
    ({"nope": 1}, "unknown key"),
    ({"wait_seconds": 0}, "wait_seconds"),
    ({"wait_seconds": 91}, "wait_seconds"),
    ({"poll_interval_seconds": 0.1}, "poll_interval_seconds"),
    ({"poll_max_attempts": 5}, "poll_max_attempts"),
    ({"balance_low_threshold": 0}, "balance_low_threshold"),
    ({"balance_low_threshold": "x"}, "balance_low_threshold"),
    ({"task_type": "HCaptchaTaskProxyless"}, "unknown key"),            # another provider's option is not accepted
])
def test_invalid_nonecap_options_are_rejected_at_load_time(workdir, options, message):
    with pytest.raises(ConfigError) as exc:
        load(workdir, entry(provider_options=options))
    assert message in str(exc.value)


def test_phase_2_5_guards_still_apply_to_nonecap(workdir):
    with pytest.raises(ConfigError, match="per_attempt_timeout_seconds must be > 5"):
        load(workdir, entry(per_attempt_timeout_seconds=5))
    with pytest.raises(ConfigError, match="unknown key"):
        load(workdir, entry(unknown_field=1))
    data = base_config(entry())
    data["captcha"]["scope"] = "recaptcha"
    path = os.path.join(workdir, "bad_scope.json")
    open(path, "w", encoding="utf-8").write(json.dumps(data))
    with pytest.raises(ConfigError, match="scope"):
        load_captcha_config(path, reload=True)
    data = base_config(entry())
    data["captcha"]["verify"]["status_code_only"] = False
    path = os.path.join(workdir, "bad_verify.json")
    open(path, "w", encoding="utf-8").write(json.dumps(data))
    with pytest.raises(ConfigError, match="status_code_only"):
        load_captcha_config(path, reload=True)


def test_nonecap_placeholder_and_empty_key_disable_the_provider(workdir, caplog):
    for key in ("PASTE_NONECAP_API_KEY_HERE", ""):
        with caplog.at_level(logging.WARNING):
            assert load(workdir, entry(api_key=key)).providers == []
    assert "provider nonecap disabled" in caplog.text


def test_a_nonecap_key_pasted_into_api_key_env_is_never_echoed(workdir, caplog):
    with caplog.at_level(logging.WARNING):
        cfg = load(workdir, {"enabled": True, "priority": 4, "max_retries": 3, "api_key_env": FAKE_KEY})
    assert cfg.providers == []
    assert FAKE_KEY not in caplog.text
    assert "does not look like an environment variable name" in caplog.text


def test_nonecap_key_markers_are_recognised():
    assert config_loader._looks_like_key("nc_live_" + "A" * 32)
    assert not config_loader._looks_like_key("NONECAP_API_KEY")


def test_the_shipped_example_lists_nonecap_disabled_with_an_empty_key():
    path = os.path.join(config_loader.BASE_DIR, "config", "captcha.json.example")
    data = json.load(open(path, encoding="utf-8"))["captcha"]["providers"]
    assert data["nonecap"]["enabled"] is False and data["nonecap"]["api_key"] == ""
    assert {"captchaly", "yescaptcha", "twocaptcha"} <= set(data)             # nothing else was removed
    assert len({p["priority"] for p in data.values()}) == len(data)


def test_the_shipped_example_stays_valid_with_nonecap_enabled(workdir):
    path = os.path.join(config_loader.BASE_DIR, "config", "captcha.json.example")
    data = json.load(open(path, encoding="utf-8"))
    for name, value in data["captcha"]["providers"].items():
        value["enabled"] = name == "nonecap"
        value["api_key"] = FAKE_KEY
    target = os.path.join(workdir, "enabled.json")
    open(target, "w", encoding="utf-8").write(json.dumps(data))
    [p] = load_captcha_config(target, reload=True).providers
    assert p.name == "nonecap"
    config_loader.clear_config_cache()


# ---- Bearer auth + redaction -----------------------------------------------------------------------------------------
def test_requests_carry_a_bearer_header_and_never_log_the_key(caplog):
    session = FakeSession(post={SOLVES_URL: [FakeResponse(200, solved())]})
    with caplog.at_level(logging.DEBUG):
        result = solve(make(session))
    assert result.token == TOKEN and result.error is None
    call = session.calls[0]
    assert call["kwargs"]["headers"]["Authorization"] == "Bearer %s" % FAKE_KEY
    assert call["kwargs"]["json"] == {"type": "hcaptcha", "sitekey": SITEKEY, "url": PAGE_URL}
    assert call["kwargs"]["params"]["wait"].isdigit()
    assert FAKE_KEY not in caplog.text


def test_the_bearer_header_line_is_redacted_even_when_the_key_was_never_registered():
    line = "request headers: Authorization: Bearer %s" % FAKE_KEY
    assert FAKE_KEY not in redact(line) and "Bearer <redacted>" in redact(line)
    assert FAKE_KEY not in redact("traceback ... %s ..." % FAKE_KEY)           # the bare nc_live_ shape


def test_a_client_error_reports_only_its_type_not_its_message():
    class Boom(aiohttp.ClientError):
        pass

    session = FakeSession(post={SOLVES_URL: [Boom("GET https://api.nonecap.com/v1/solves Authorization: Bearer %s" % FAKE_KEY)]})
    result = solve(make(session))
    assert result.error is ProviderErrorType.NETWORK
    assert result.detail == "Boom" and FAKE_KEY not in str(result.detail)


# ---- solve: long poll + poll -----------------------------------------------------------------------------------------
def test_solved_on_the_create_call():
    session = FakeSession(post={SOLVES_URL: [FakeResponse(200, solved())]})
    result = solve(make(session))
    assert (result.token, result.error) == (TOKEN, None)
    assert session.urls() == [SOLVES_URL]


def test_202_then_poll_until_solved():
    session = FakeSession(
        post={SOLVES_URL: [FakeResponse(202, {"id": "solve_abc", "status": "pending", "token": None})]},
        get={POLL_URL: [FakeResponse(200, {"id": "solve_abc", "status": "solving"}), FakeResponse(200, solved())]})
    result = solve(make(session))
    assert result.token == TOKEN
    assert session.urls() == [SOLVES_URL, POLL_URL, POLL_URL]
    assert all(c["kwargs"]["headers"]["Authorization"] == "Bearer %s" % FAKE_KEY for c in session.calls)


def test_token_is_read_from_the_alternative_fields():
    for body in ({"id": "s", "status": "solved", "gRecaptchaResponse": TOKEN},
                 {"id": "s", "status": "solved", "solution": {"token": TOKEN}}):
        assert solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(200, body)]}))).token == TOKEN


def test_solved_without_a_token_is_an_api_error():
    result = solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(200, {"id": "s", "status": "solved"})]})))
    assert (result.token, result.error, result.detail) == (None, ProviderErrorType.API_ERROR, "no_token_field")


def test_pending_without_an_id_is_an_api_error():
    result = solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(202, {"status": "pending"})]})))
    assert (result.error, result.detail) == (ProviderErrorType.API_ERROR, "no_solve_id")


def test_polling_is_bounded_by_the_attempt_count():
    session = FakeSession(post={SOLVES_URL: [FakeResponse(202, {"id": "solve_abc", "status": "pending"})]},
                          get={POLL_URL: [FakeResponse(200, {"id": "solve_abc", "status": "solving"})]})
    result = solve(make(session, options={"poll_max_attempts": 10}))
    assert (result.error, result.detail) == (ProviderErrorType.TIMEOUT, "task_not_ready_in_budget")
    assert session.urls().count(POLL_URL) == 10


def test_a_budget_of_5_seconds_or_less_returns_without_any_http():
    session = FakeSession()
    result = solve(make(session), seconds=5)
    assert (result.error, result.detail) == (ProviderErrorType.TIMEOUT, "budget_insufficient")
    assert session.calls == []


def test_the_per_attempt_override_caps_the_budget():
    session = FakeSession(post={SOLVES_URL: [FakeResponse(200, solved())]})
    solve(make(session, per_attempt_seconds=20))
    timeout = session.calls[0]["kwargs"]["timeout"]
    assert timeout.total <= 20.0
    assert int(session.calls[0]["kwargs"]["params"]["wait"]) < 20


def test_client_timeout_is_a_timeout_result():
    result = solve(make(FakeSession(post={SOLVES_URL: [asyncio.TimeoutError()]})))
    assert (result.error, result.detail) == (ProviderErrorType.TIMEOUT, "client_timeout")


# ---- error mapping ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status, expected", [
    (401, ProviderErrorType.AUTH),
    (403, ProviderErrorType.AUTH),
    (402, ProviderErrorType.BALANCE_LOW),
    (429, ProviderErrorType.RATE_LIMITED),
    (422, ProviderErrorType.CONFIG_ERROR),
    (400, ProviderErrorType.CONFIG_ERROR),
    (500, ProviderErrorType.API_ERROR),
    (503, ProviderErrorType.API_ERROR),
])
def test_http_status_mapping(status, expected):
    assert classify_http_status(status) is expected
    result = solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(status, {"error": {"code": "x"}})]})))
    assert (result.token, result.error, result.detail) == (None, expected, "http_%d" % status)


def test_rate_limit_honours_retry_after_but_never_more_than_the_cap(no_real_sleep):
    session = FakeSession(post={SOLVES_URL: [FakeResponse(429, {}, {"Retry-After": "3"})]})
    assert solve(make(session)).error is ProviderErrorType.RATE_LIMITED
    assert 3.0 in no_real_sleep
    no_real_sleep.clear()
    solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(429, {}, {"Retry-After": "9999"})]})))
    assert max(no_real_sleep) <= 10.0


@pytest.mark.parametrize("body, expected", [
    ({"status": "failed", "error": {"code": "captcha_unsolvable", "retryable": False}}, ProviderErrorType.UNSOLVABLE),
    ({"status": "failed", "error": {"code": "insufficient_credits"}}, ProviderErrorType.BALANCE_LOW),
    ({"status": "failed", "error": {"code": "concurrency_limit_exceeded"}}, ProviderErrorType.RATE_LIMITED),
    ({"status": "failed", "error": {"code": "internal", "retryable": True}}, ProviderErrorType.API_ERROR),
    ({"status": "expired"}, ProviderErrorType.API_ERROR),
    ({"status": "cancelled"}, ProviderErrorType.API_ERROR),
])
def test_a_failed_solve_object_is_classified(body, expected):
    body = dict(body, id="solve_abc")
    result = solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(200, body)]})))
    assert (result.token, result.error) == (None, expected)


def test_a_failed_poll_is_classified_too():
    session = FakeSession(post={SOLVES_URL: [FakeResponse(202, {"id": "solve_abc", "status": "pending"})]},
                          get={POLL_URL: [FakeResponse(200, {"id": "solve_abc", "status": "failed",
                                                             "error": {"code": "unsolvable", "retryable": False}})]})
    assert solve(make(session)).error is ProviderErrorType.UNSOLVABLE


def test_a_non_json_object_body_is_an_api_error():
    result = solve(make(FakeSession(post={SOLVES_URL: [FakeResponse(200, ["not", "an", "object"])]})))
    assert (result.error, result.detail) == (ProviderErrorType.API_ERROR, "invalid_response")


# ---- balance gate / billing / report ---------------------------------------------------------------------------------
def test_after_verify_bills_nothing():
    provider = NoneCapProvider(provider_cfg(), FAKE_KEY)
    assert provider.after_verify(TOKEN, True) is None and provider.after_verify(TOKEN, False) is None


def test_balance_gate_refuses_a_solve_below_the_threshold_only_inside_an_episode():
    session = FakeSession(get={ME_URL: [FakeResponse(200, {"credits": 2})]},
                          post={SOLVES_URL: [FakeResponse(200, solved())]})
    provider = make(session, options={"balance_low_threshold": 10})
    provider.attach_verify(object())                        # what run_failover does: a real episode
    result = solve(provider)
    assert result.error is ProviderErrorType.BALANCE_LOW and result.detail == "balance_2_below_10"
    assert SOLVES_URL not in session.urls()                 # no solve was spent
    provider.begin_episode()
    assert provider.balance is None


def test_no_balance_gate_without_a_threshold_or_outside_an_episode():
    session = FakeSession(post={SOLVES_URL: [FakeResponse(200, solved())]})
    assert solve(make(session)).token == TOKEN
    assert ME_URL not in session.urls()


# ---- startup probe ---------------------------------------------------------------------------------------------------
def probe(session):
    return asyncio.run(make(session).probe_balance())


def test_probe_without_a_session_is_none():
    assert asyncio.run(NoneCapProvider(provider_cfg(), FAKE_KEY).probe_balance()) is None


def test_probe_ok_reports_and_caches_the_balance():
    provider = make(FakeSession(get={ME_URL: [FakeResponse(200, {"credits": 1300})]}))
    assert asyncio.run(provider.probe_balance()) == (True, "balance=1300")
    assert provider.balance == 1300.0
    assert apply_startup_probe("nonecap", True, "balance=1300")[:2] == (True, "info")


@pytest.mark.parametrize("status", [401, 403])
def test_probe_auth_failure_drops_the_provider(status):
    usable, detail = probe(FakeSession(get={ME_URL: [FakeResponse(status, {})]}))
    assert (usable, detail) == (False, "auth_failed:http_%d" % status)
    keep, level, message = apply_startup_probe("nonecap", usable, detail)
    assert keep is False and level == "error" and "auth_failed" in message


def test_probe_zero_credits_drops_the_provider():
    for session in (FakeSession(get={ME_URL: [FakeResponse(402, {})]}),
                    FakeSession(get={ME_URL: [FakeResponse(200, {"credits": 0})]})):
        usable, detail = probe(session)
        assert usable is False and detail.startswith("balance=")
        assert apply_startup_probe("nonecap", usable, detail)[0] is False


def test_probe_below_the_configured_threshold_drops_the_provider():
    provider = make(FakeSession(get={ME_URL: [FakeResponse(200, {"balance": 3})]}), options={"balance_low_threshold": 10})
    usable, detail = asyncio.run(provider.probe_balance())
    assert (usable, detail) == (False, "balance=3")


@pytest.mark.parametrize("response, detail", [
    (FakeResponse(500, {}), "probe_unavailable:http_500"),
    (FakeResponse(200, {"email": "x"}), "probe_unavailable:no_balance_field"),
    (asyncio.TimeoutError(), "probe_unavailable:timeout"),
    (aiohttp.ClientError("x"), "probe_unavailable:ClientError"),
    (RuntimeError("boom"), "probe_unavailable:RuntimeError"),
])
def test_a_flaky_probe_never_disables_the_key(response, detail):
    usable, got = probe(FakeSession(get={ME_URL: [response]}))
    assert (usable, got) == (True, detail)
    assert apply_startup_probe("nonecap", usable, got)[0] is True


def test_probe_startup_providers_runs_the_nonecap_probe_like_the_others():
    class Session:
        def get(self, url, **kwargs):
            assert url == ME_URL and kwargs["headers"]["Authorization"] == "Bearer %s" % FAKE_KEY
            return FakeResponse(200, {"credits": 5})

    class FakeClientSession:
        async def __aenter__(self):
            return Session()

        async def __aexit__(self, *a):
            return False

    original = aiohttp.ClientSession
    aiohttp.ClientSession = FakeClientSession
    try:
        [(prov, usable, detail)] = failover.probe_startup_providers([NoneCapProvider(provider_cfg(), FAKE_KEY)])
    finally:
        aiohttp.ClientSession = original
    assert (prov.name, usable, detail) == ("nonecap", True, "balance=5")


# ---- run_failover interoperability -----------------------------------------------------------------------------------
def captcha_cfg(providers, deadline_seconds=30.0):
    return CaptchaConfig(
        enabled=True, deadline_seconds=deadline_seconds, per_attempt_timeout=55.0,
        verify=VerifyConfig(url=VERIFY_URL, timeout_seconds=5.0),
        dm_confirmation=DmConfirmationConfig(enabled=False, watch_seconds=2.0, phrase=PHRASE),
        providers=providers, website_key=SITEKEY, website_url=PAGE_URL)


def run_episode(session, cfg, bot=None):
    async def fake_prepare(bot_arg, discord_token, user_id):
        return session

    original = failover.prepare_owo_session
    failover.prepare_owo_session = fake_prepare
    try:
        return asyncio.run(run_failover(bot=bot, discord_token="t", user_id="u", sitekey=SITEKEY, url=PAGE_URL, cfg=cfg))
    finally:
        failover.prepare_owo_session = original


def test_failover_nonecap_first_succeeds_and_verifies():
    session = FakeSession(post={SOLVES_URL: [FakeResponse(200, solved())], VERIFY_URL: [FakeResponse(200)]})
    result = run_episode(session, captcha_cfg([provider_cfg(priority=1)]))
    assert result.status is CaptchaStatus.SOLVED and result.provider == "nonecap"
    assert result.attempts_used == {"nonecap": 1}
    assert session.urls() == [SOLVES_URL, VERIFY_URL]
    [report] = result.reports
    assert report.name == "nonecap" and report.tokens == 1 and report.billing_events == [] and result.episode_id


@pytest.mark.parametrize("nonecap_response, reason", [
    (FakeResponse(429, {}, {"Retry-After": "1"}), "rate_limited"),
    (FakeResponse(401, {}), "auth_failed"),
    (FakeResponse(402, {}), "balance_low"),
])
def test_failover_moves_from_nonecap_to_yescaptcha_on_the_taxonomy_errors(nonecap_response, reason):
    session = FakeSession(post={
        SOLVES_URL: [nonecap_response],
        YES_CREATE: [FakeResponse(200, {"errorId": 0, "taskId": "t1"})],
        YES_RESULT: [FakeResponse(200, {"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": TOKEN}})],
        VERIFY_URL: [FakeResponse(200)]})
    cfg = captcha_cfg([provider_cfg(priority=1, max_retries=3), provider_cfg("yescaptcha", 2, 2, api_key="yes-key-123456")])
    result = run_episode(session, cfg)
    assert result.status is CaptchaStatus.SOLVED and result.provider == "yescaptcha"
    assert result.attempts_used["nonecap"] == 1                               # fatal for the provider: no retry spent
    assert result.reports[0].failure in (ProviderErrorType.RATE_LIMITED, ProviderErrorType.AUTH, ProviderErrorType.BALANCE_LOW)


def test_failover_falls_back_to_nonecap_after_another_provider_exhausts():
    session = FakeSession(post={
        YES_CREATE: [FakeResponse(200, {"errorId": 1, "errorCode": "ERROR_CAPTCHA_UNSOLVABLE"})],
        SOLVES_URL: [FakeResponse(200, solved())], VERIFY_URL: [FakeResponse(200)]})
    cfg = captcha_cfg([provider_cfg("yescaptcha", 1, 2, api_key="yes-key-123456"), provider_cfg(priority=2)])
    result = run_episode(session, cfg)
    assert result.status is CaptchaStatus.SOLVED and result.provider == "nonecap"
    assert result.attempts_used == {"yescaptcha": 1, "nonecap": 1}


def test_failover_verify_rejected_token_goes_to_the_next_provider_and_nothing_is_billed():
    session = FakeSession(post={
        SOLVES_URL: [FakeResponse(200, solved())],
        VERIFY_URL: [FakeResponse(400), FakeResponse(200)],
        YES_CREATE: [FakeResponse(200, {"errorId": 0, "taskId": "t1"})],
        YES_RESULT: [FakeResponse(200, {"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": TOKEN}})]})
    cfg = captcha_cfg([provider_cfg(priority=1), provider_cfg("yescaptcha", 2, 1, api_key="yes-key-123456")])
    result = run_episode(session, cfg)
    assert result.provider == "yescaptcha"
    assert result.reports[0].failure is ProviderErrorType.VERIFY_REJECTED and result.reports[0].billing_events == []


def test_failover_all_failed_still_applies_the_stop_policy_and_episode_artefacts():
    applied = []
    bot = types.SimpleNamespace(apply_captcha_stop_policy=applied.append)
    session = FakeSession(post={SOLVES_URL: [FakeResponse(500, {})]})
    result = run_episode(session, captcha_cfg([provider_cfg(max_retries=2)], deadline_seconds=40.0), bot=bot)
    assert result.status is CaptchaStatus.FAILED
    assert result.attempts_used == {"nonecap": 2}                           # API_ERROR is retried inside the budget
    assert applied and result.episode_id and bot.captcha_last_episode_id == result.episode_id


def test_failover_does_not_leak_the_key_into_the_logs(caplog):
    session = FakeSession(post={SOLVES_URL: [FakeResponse(401, {})]})
    with caplog.at_level(logging.DEBUG):
        run_episode(session, captcha_cfg([provider_cfg()]))
    assert FAKE_KEY not in caplog.text

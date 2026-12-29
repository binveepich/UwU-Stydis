"""Hardening tests (H1-H5) and the blocker-2 guard.

Covers: the in-flight guard, verify_body_probe, safety_margin_seconds, pause semantics, the
config-path override, startup validation and the T3 timeout message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import types

import pytest

from core.bot import OwOBot
from core.events import EventHandler
from utils.captcha_solver import config_loader, dm_watcher, failover
from utils.captcha_solver.base import (
    CaptchaProvider,
    CaptchaResult,
    CaptchaStatus,
    ProviderResult,
    VerifyResult,
)
from utils.captcha_solver.config_loader import (
    CaptchaConfig,
    ConfigError,
    DmConfirmationConfig,
    ProviderConfig,
    VerifyConfig,
    load_captcha_config,
)
from utils.captcha_solver.failover import run_failover
from utils.captcha_solver.verify import reset_verify_probe, verify_token

SITEKEY = "site-key-for-tests"
PAGE_URL = "https://owobot.com"
VERIFY_URL = "https://owobot.com/api/captcha/verify"
PHRASE = "I have verified that you are human!"
DIRECT_KEY = "direct-key-for-hardening-tests"


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def provider_cfg(name="slow", priority=1, max_retries=1):
    return ProviderConfig(name=name, enabled=True, priority=priority,
                          max_retries=max_retries, api_key=DIRECT_KEY,
                          website_key=SITEKEY, website_url=PAGE_URL)


def cfg(deadline=6.0, margin=2.0, providers=None, dm_watch=1.0, dm_enabled=False):
    return CaptchaConfig(
        enabled=True, deadline_seconds=deadline, per_attempt_timeout=55.0,
        verify=VerifyConfig(url=VERIFY_URL, timeout_seconds=10),
        dm_confirmation=DmConfirmationConfig(enabled=dm_enabled, watch_seconds=dm_watch,
                                             phrase=PHRASE),
        providers=providers if providers is not None else [provider_cfg()],
        safety_margin_seconds=margin,
    )


async def _prepare_ok(bot, discord_token, user_id):
    return object()


class _Resp:
    def __init__(self, status=200, text=""):
        self.status = status
        self._text = text

    async def json(self, content_type=None):
        return {}

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _VerifySession:
    def __init__(self, status=200, text='{"success": false, "reason": "probe"}'):
        self.status = status
        self.body = text
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Resp(self.status, self.body)


class _SleepProvider(CaptchaProvider):
    """Sleeps a fixed amount of time, then reports a token (ignores the deadline on purpose)."""

    name = "slow"

    def __init__(self, cfg, api_key, seconds):
        super().__init__(cfg, api_key)
        self.seconds = seconds

    async def solve(self, url, sitekey, deadline):
        await asyncio.sleep(self.seconds)
        return ProviderResult("token-from-slow", 0.0)


class _LeaveProvider(CaptchaProvider):
    """Sleeps until `leave` seconds are left before the deadline, then reports a token."""

    name = "leave"

    def __init__(self, cfg, api_key, leave):
        super().__init__(cfg, api_key)
        self.leave = leave

    async def solve(self, url, sitekey, deadline):
        await asyncio.sleep(max(0.0, deadline - self.leave - time.monotonic()))
        return ProviderResult("token-from-leave", 0.0)


def run_with(monkeypatch, providers, cfg_obj):
    async def fake_prepare(bot, discord_token, user_id):
        return object()

    monkeypatch.setattr(failover, "prepare_owo_session", fake_prepare)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: providers)
    return asyncio.run(run_failover(
        bot=None, discord_token="discord-token-for-tests", user_id="42",
        sitekey=SITEKEY, url=PAGE_URL, cfg=cfg_obj))


# ---------------------------------------------------------------------------------------------
# acceptance 7: the in-flight guard blocks a second episode
# ---------------------------------------------------------------------------------------------
def test_in_flight_guard_blocks_a_second_episode(monkeypatch, caplog):
    bot = types.SimpleNamespace(_captcha_episode_in_progress=True,
                                _captcha_notify=lambda *a, **k: None)
    handler = EventHandler.__new__(EventHandler)
    handler.bot = bot
    handler._captcha_loop = None
    handler._captcha_thread = None
    handler._dm_watch_task = None
    handler._solving_lock = False
    handler._is_solving = False
    handler.captcha_detected = False
    handler._trigger_alert = lambda: None

    solve_calls = []

    async def fake_failover(**kwargs):
        solve_calls.append(kwargs)
        raise AssertionError("run_failover must not be called")

    monkeypatch.setattr(failover, "run_failover", fake_failover)

    with caplog.at_level(logging.INFO, logger="owo.events"):
        handler._handle_captcha()

    assert solve_calls == []
    assert "episode already in progress, ignoring" in caplog.text
    # the flag belongs to the episode that is still running: this call must not clear it
    assert bot._captcha_episode_in_progress is True


# ---------------------------------------------------------------------------------------------
# acceptance 8: the guard is cleared after a normal episode and after an exception
# ---------------------------------------------------------------------------------------------
def test_guard_cleared_after_a_normal_episode(monkeypatch):
    bot = types.SimpleNamespace(_captcha_episode_in_progress=False,
                                _captcha_notify=lambda *a, **k: None,
                                has_captcha_resolver=lambda: True,
                                pause=lambda reason="captcha": None,
                                resume=lambda reason="captcha": None,
                                report_captcha_failure=lambda *a, **k: None,
                                notify_human_required=lambda *a, **k: None,
                                token="t", user_id="42")
    handler = EventHandler.__new__(EventHandler)
    handler.bot = bot
    handler._captcha_loop = None
    handler._captcha_thread = None
    handler._dm_watch_task = None
    handler._solving_lock = False
    handler._is_solving = False
    handler.captcha_detected = False
    handler._trigger_alert = lambda: None

    async def fake_episode():
        return None

    monkeypatch.setattr(handler, "_captcha_episode", fake_episode)

    handler._handle_captcha()

    assert bot._captcha_episode_in_progress is False
    assert handler._solving_lock is False


def test_guard_cleared_after_an_exception(monkeypatch):
    bot = types.SimpleNamespace(_captcha_episode_in_progress=False,
                                _captcha_notify=lambda *a, **k: None,
                                has_captcha_resolver=lambda: True)
    handler = EventHandler.__new__(EventHandler)
    handler.bot = bot
    handler._captcha_loop = None
    handler._captcha_thread = None
    handler._dm_watch_task = None
    handler._solving_lock = False
    handler._is_solving = False
    handler.captcha_detected = False
    handler._trigger_alert = lambda: None

    async def boom():
        raise RuntimeError("synthetic")

    monkeypatch.setattr(handler, "_captcha_episode", boom)

    handler._handle_captcha()

    assert bot._captcha_episode_in_progress is False
    assert handler._solving_lock is False


# ---------------------------------------------------------------------------------------------
# acceptance 9: verify_body_probe on 200, success semantics unchanged
# ---------------------------------------------------------------------------------------------
def test_verify_probe_logs_body_once_but_still_succeeds(caplog):
    session = _VerifySession(status=200, text='{"success": false}')
    cfg_obj = cfg()
    reset_verify_probe()

    with caplog.at_level(logging.INFO, logger="owo.captcha"):
        first = asyncio.run(verify_token(session, "token-for-probe-tests", cfg_obj,
                                         time.monotonic() + 30))
        second = asyncio.run(verify_token(session, "token-for-probe-tests", cfg_obj,
                                          time.monotonic() + 30))

    assert first.success is True                       # C3 remains deferred: 200 = success
    assert second.success is True
    probes = [line for line in caplog.text.splitlines() if "verify_body_probe" in line]
    assert len(probes) == 1                            # exactly once per episode
    assert '"success": false' in probes[0]             # the real body is captured for the next iteration


# ---------------------------------------------------------------------------------------------
# acceptance 10: safety_margin_seconds leaves room for verify on the last attempt
# ---------------------------------------------------------------------------------------------
def test_safety_margin_leaves_time_for_verify(monkeypatch):
    provider = _LeaveProvider(provider_cfg(), DIRECT_KEY, leave=2.5)
    cfg_obj = cfg(deadline=6.0, margin=2.0, providers=[provider.cfg])
    seen_remaining = []

    async def measuring_verify(session, token, cfg_arg, deadline):
        seen_remaining.append(deadline - time.monotonic())
        return VerifyResult(True, 200)

    monkeypatch.setattr(failover, "verify_token", measuring_verify)
    result = run_with(monkeypatch, [provider], cfg_obj)

    assert result.status is CaptchaStatus.SOLVED
    assert seen_remaining and seen_remaining[0] >= 2.4   # ~2.5 s left, not ~0.25 s


def test_safety_margin_caps_a_slow_attempt(monkeypatch):
    provider = _SleepProvider(provider_cfg(), DIRECT_KEY, seconds=5.0)
    cfg_obj = cfg(deadline=6.0, margin=2.0, providers=[provider.cfg])

    started = time.monotonic()
    result = run_with(monkeypatch, [provider], cfg_obj)
    wall = time.monotonic() - started

    # the outer cap is deadline - margin = ~4.0 s, not deadline (~6 s)
    assert result.attempts_used == {"slow": 1}
    assert result.status is CaptchaStatus.DEADLINE_EXCEEDED
    assert result.elapsed_seconds <= 4.4
    assert wall <= 5.0
    assert result.elapsed_seconds <= cfg_obj.deadline_seconds


def test_safety_margin_defaults_to_two_seconds():
    assert CaptchaConfig.__dataclass_fields__["safety_margin_seconds"].default == 2.0


# ---------------------------------------------------------------------------------------------
# H1 config: safety_margin_seconds is loaded and validated
# ---------------------------------------------------------------------------------------------
def _write_captcha(workdir, **overrides):
    captcha = {
        "enabled": True,
        "deadline_seconds": 120,
        "per_attempt_timeout_seconds": 55,
        "verify": {"url": VERIFY_URL, "timeout_seconds": 10},
        "dm_confirmation": {"enabled": False, "watch_seconds": 300, "phrase": PHRASE},
        "providers": {"captchaly": {"enabled": True, "priority": 1, "max_retries": 3,
                                    "api_key": DIRECT_KEY}},
    }
    captcha.update(overrides)
    path = os.path.join(workdir, "captcha.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"captcha": captcha}, f)
    return path


def test_safety_margin_loaded_from_config(workdir):
    config_loader.clear_config_cache()
    path = _write_captcha(workdir, safety_margin_seconds=3.5)
    cfg_obj = load_captcha_config(path, reload=True)
    assert cfg_obj.safety_margin_seconds == 3.5


def test_safety_margin_default_when_absent(workdir):
    config_loader.clear_config_cache()
    cfg_obj = load_captcha_config(_write_captcha(workdir), reload=True)
    assert cfg_obj.safety_margin_seconds == 2.0


@pytest.mark.parametrize("value, expected", [
    (-1, "safety_margin_seconds"),
    (120, "safety_margin_seconds"),          # >= deadline
])
def test_safety_margin_validation(workdir, value, expected):
    config_loader.clear_config_cache()
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(_write_captcha(workdir, safety_margin_seconds=value), reload=True)
    assert expected in str(excinfo.value)


# ---------------------------------------------------------------------------------------------
# live-test config + CAPTCHA_CONFIG_PATH override
# ---------------------------------------------------------------------------------------------
def test_captcha_config_path_env_override(workdir, monkeypatch):
    path = _write_captcha(workdir)
    monkeypatch.setenv("CAPTCHA_CONFIG_PATH", path)
    monkeypatch.delenv("OWO_CAPTCHA_CONFIG", raising=False)
    config_loader.clear_config_cache()
    try:
        assert load_captcha_config(reload=True).source == path
    finally:
        config_loader.clear_config_cache()


def test_captcha_config_path_wins_over_legacy_override(workdir, monkeypatch):
    main_path = _write_captcha(workdir, deadline_seconds=120)
    with open(main_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["captcha"]["deadline_seconds"] = 300
    other = os.path.join(workdir, "other.json")
    with open(other, "w", encoding="utf-8") as f:
        json.dump(data, f)
    monkeypatch.setenv("CAPTCHA_CONFIG_PATH", main_path)
    monkeypatch.setenv("OWO_CAPTCHA_CONFIG", other)
    config_loader.clear_config_cache()
    try:
        assert load_captcha_config(reload=True).source == main_path
    finally:
        config_loader.clear_config_cache()


def test_shipped_livetest_profile_is_valid():
    path = os.path.join(config_loader.BASE_DIR, "config", "captcha.livetest.json")
    if not os.path.exists(path):
        pytest.skip("captcha.livetest.json not present")
    config_loader.clear_config_cache()
    cfg_obj = load_captcha_config(path, reload=True)
    try:
        assert cfg_obj.deadline_seconds == 120
        assert cfg_obj.per_attempt_timeout == 55
        assert cfg_obj.safety_margin_seconds == 2.0
        assert cfg_obj.dm_confirmation.watch_seconds == 300
        enabled = {p.name for p in cfg_obj.providers}
        assert enabled <= {"captchaly"}                  # yescaptcha / 2captcha disabled
    finally:
        config_loader.clear_config_cache()


# ---------------------------------------------------------------------------------------------
# H4: startup validation -- no provider means "captcha solving disabled"
# ---------------------------------------------------------------------------------------------
def test_init_captcha_without_providers_logs_error_and_disables(monkeypatch, caplog):
    fake_self = types.SimpleNamespace(captcha_cfg=None, captcha_providers=[])
    cfg_obj = cfg(providers=[])

    monkeypatch.setattr(config_loader, "load_captcha_config", lambda: cfg_obj)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: [])

    with caplog.at_level(logging.ERROR, logger="owo.bot"):
        OwOBot._init_captcha(fake_self)

    assert fake_self.captcha_providers == []
    assert "no provider enabled" in caplog.text
    assert OwOBot.has_captcha_resolver(fake_self) is False


def test_init_captcha_logs_ready_line(monkeypatch, caplog):
    fake_self = types.SimpleNamespace(captcha_cfg=None, captcha_providers=[])
    cfg_obj = cfg(providers=[provider_cfg(name="captchaly")])
    built = [types.SimpleNamespace(name="captchaly")]

    monkeypatch.setattr(config_loader, "load_captcha_config", lambda: cfg_obj)
    monkeypatch.setattr(failover, "build_providers", lambda _cfg: built)

    with caplog.at_level(logging.INFO, logger="owo.bot"):
        OwOBot._init_captcha(fake_self)

    assert fake_self.captcha_providers is built
    assert "[captcha] ready: providers=captchaly deadline=6 verify_url=" + VERIFY_URL in caplog.text


# ---------------------------------------------------------------------------------------------
# blocker 2: pause() blocks dispatch synchronously and resume() releases it
# ---------------------------------------------------------------------------------------------
class _Reasons:
    def __init__(self):
        self.reasons = set()

    def pause(self, reason="pause"):
        self.reasons.add(reason)

    def resume(self, reason="pause"):
        self.reasons.discard(reason)


def test_pause_blocks_dispatch_and_resume_releases_it():
    bot = types.SimpleNamespace(sender=_Reasons(), scheduler=_Reasons(),
                                farming_paused=False,
                                _resume_event=threading.Event())
    bot._resume_event.set()

    OwOBot.pause(bot, "captcha_detected")

    assert bot.farming_paused is True
    assert bot.sender.reasons == {"captcha_detected"}       # Sender refuses to send
    assert bot.scheduler.reasons == {"captcha_detected"}    # Scheduler stops picking tasks
    assert bot._resume_event.is_set() is False
    assert OwOBot.wait_until_resumed(bot, timeout=0.01) is False

    OwOBot.resume(bot, "captcha_detected")

    assert bot.farming_paused is False
    assert bot.sender.reasons == set()
    assert bot.scheduler.reasons == set()
    assert OwOBot.wait_until_resumed(bot, timeout=0.01) is True


# ---------------------------------------------------------------------------------------------
# H3: the T3 timeout message points the operator at verify_body_probe
# ---------------------------------------------------------------------------------------------
class _FakeReplies:
    def wait_reply(self, after_message_id, predicate, timeout, channel=None, fallback=True):
        return None


def test_t3_timeout_message_mentions_verify_body_probe(monkeypatch, caplog):
    monkeypatch.setattr(dm_watcher, "POLL_INTERVAL", 0.01)
    bot = types.SimpleNamespace(replies=_FakeReplies(), watch=types.SimpleNamespace(dm="dm"),
                                config=types.SimpleNamespace(OwOID="1"),
                                discord_bot=None,
                                should_stop=lambda: False)
    result = CaptchaResult(status=CaptchaStatus.SOLVED, token="t", provider="captchaly",
                           attempts_used={"captchaly": 1}, elapsed_seconds=5.0, reason=None)

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        out = asyncio.run(dm_watcher.watch_dm_confirmation(
            bot, result, cfg(dm_enabled=True, dm_watch=0.15), since=time.monotonic()))

    assert out.t3_confirmed is False
    assert "T3_NOT_CONFIRMED" in caplog.text
    assert "check verify_body_probe" in caplog.text

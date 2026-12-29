"""Integration tests: EventHandler runs the captcha episode in-process and resumes farming.

The blocker-2 behaviour is covered here: the in-flight guard, pause -> solve -> resume -> T3
task, and the operator hint for MISCONFIGURED / NEEDS_HUMAN results.
"""
from __future__ import annotations

import threading
import types

from core import events as events_module
from core.events import EventHandler
from utils.captcha_solver import config_loader, dm_watcher, failover
from utils.captcha_solver.base import CaptchaResult, CaptchaStatus

SITEKEY = "site-key-for-tests"
PAGE_URL = "https://owobot.com"
TOKEN = "test-token-no-real-value"
DISCORD_TOKEN = "test-discord-token-not-real"
USER_ID = "100000000000000001"


class FakeBot:
    def __init__(self):
        self.calls = []
        self.token = DISCORD_TOKEN
        self.user_id = USER_ID
        self._captcha_episode_in_progress = False
        # EventHandler.__init__ only stores the bot; the episode itself needs pause/resume/report
        self.watch = types.SimpleNamespace(dm="dm-channel")
        self.config = types.SimpleNamespace(OwOID="408785106942164992")
        self.replies = None

    def pause(self, reason="captcha"):
        self.calls.append(("pause", reason))

    def resume(self, reason="captcha"):
        self.calls.append(("resume", reason))

    def report_captcha_failure(self, result=None, reason=None):
        self.calls.append(("report", reason or getattr(result, "reason", None)))

    def notify_human_required(self, result=None, reason=None):
        self.calls.append(("notify", reason or getattr(result, "reason", None)))


def episode_config(enabled=True):
    return types.SimpleNamespace(
        enabled=enabled,
        deadline_seconds=550.0,
        per_attempt_timeout=55.0,
        safety_margin_seconds=2.0,
        providers=[types.SimpleNamespace(name="captchaly")],
        website_key=SITEKEY,
        website_url=PAGE_URL,
        dm_confirmation=types.SimpleNamespace(enabled=False, watch_seconds=1.0, phrase="x"),
    )


def solved():
    return CaptchaResult(status=CaptchaStatus.SOLVED, token=TOKEN, provider="captchaly",
                         attempts_used={"captchaly": 1}, elapsed_seconds=12.0, reason=None)


def make_handler():
    handler = EventHandler(FakeBot())
    handler._trigger_alert = lambda: None          # no console flashing in tests
    handler._captcha_notify = lambda *args, **kwargs: None   # no webhook thread
    return handler


def install(monkeypatch, handler, cfg, result=None, observed=None, watch_done=None):
    observed = observed if observed is not None else []

    def fake_load():
        return cfg

    async def fake_failover(bot, discord_token, user_id, sitekey, url, cfg):
        observed.append(("solve", discord_token, user_id, sitekey, url))
        return result if result is not None else solved()

    async def fake_watch(bot, res, cfg, since=None):
        observed.append(("watch", since))
        if watch_done is not None:
            watch_done.set()
        return res

    monkeypatch.setattr(config_loader, "load_captcha_config", fake_load)
    monkeypatch.setattr(failover, "run_failover", fake_failover)
    monkeypatch.setattr(dm_watcher, "watch_dm_confirmation", fake_watch)
    monkeypatch.setattr(events_module.random, "uniform", lambda low, high: 0.0)
    return observed


def test_solved_episode_pauses_solves_resumes_and_watches(monkeypatch, caplog):
    handler = make_handler()
    bot = handler.bot
    watch_done = threading.Event()
    observed = install(monkeypatch, handler, episode_config(), observed=[],
                       watch_done=watch_done)

    handler._handle_captcha()

    assert observed[0][0] == "solve"
    assert observed[0][1] == DISCORD_TOKEN
    assert observed[0][2] == USER_ID
    assert observed[0][3:] == (SITEKEY, PAGE_URL)
    assert watch_done.wait(2.0), "the T3 watcher task must run on the captcha loop"
    assert [call[0] for call in bot.calls] == ["pause", "resume"]
    # the episode re-armed detection so the next captcha notice starts a new episode
    assert handler._solving_lock is False
    assert handler.captcha_detected is False
    assert handler._is_solving is False
    assert bot._captcha_episode_in_progress is False


def test_failed_episode_reports_notifies_and_stays_paused(monkeypatch):
    handler = make_handler()
    bot = handler.bot
    failed = CaptchaResult(status=CaptchaStatus.DEADLINE_EXCEEDED, token=None, provider=None,
                           attempts_used={"captchaly": 3}, elapsed_seconds=550.0,
                           reason="deadline_in_loop")
    install(monkeypatch, handler, episode_config(), result=failed)

    handler._handle_captcha()

    kinds = [call[0] for call in bot.calls]
    assert kinds == ["pause", "report", "notify"]      # no resume on failure
    assert bot._captcha_episode_in_progress is False


def test_needs_human_episode_logs_operator_hint(monkeypatch, caplog):
    handler = make_handler()
    needs_human = CaptchaResult(status=CaptchaStatus.NEEDS_HUMAN, token=None, provider=None,
                                attempts_used={}, elapsed_seconds=0.0, reason="owo_auth_failed")
    install(monkeypatch, handler, episode_config(), result=needs_human)

    with caplog.at_level(10, logger="owo.events"):
        handler._handle_captcha()

    assert "operator_action_required" in caplog.text
    assert [call[0] for call in handler.bot.calls] == ["pause", "report", "notify"]


def test_disabled_config_does_not_touch_the_bot(monkeypatch):
    handler = make_handler()
    observed = install(monkeypatch, handler, episode_config(enabled=False), observed=[])

    handler._handle_captcha()

    assert observed == []
    assert handler.bot.calls == []
    assert handler._solving_lock is False
    assert handler.bot._captcha_episode_in_progress is False


def test_invalid_config_reports_misconfiguration(monkeypatch, caplog):
    from utils.captcha_solver.config_loader import ConfigError

    handler = make_handler()

    def broken_load():
        raise ConfigError("captcha.deadline_seconds must be > 0 and <= 600 (got 0)")

    monkeypatch.setattr(config_loader, "load_captcha_config", broken_load)
    monkeypatch.setattr(events_module.random, "uniform", lambda low, high: 0.0)

    with caplog.at_level(10, logger="owo.events"):
        handler._handle_captcha()

    kinds = [call[0] for call in handler.bot.calls]
    assert kinds == ["report", "notify"]
    assert handler.bot.calls[0][1] == "config_invalid"
    assert "operator_action_required" in caplog.text


def test_exception_clears_the_in_flight_guard(monkeypatch):
    handler = make_handler()

    async def boom():
        raise RuntimeError("synthetic episode failure")

    monkeypatch.setattr(handler, "_captcha_episode", boom)

    handler._handle_captcha()          # must not raise

    assert handler.bot._captcha_episode_in_progress is False
    assert handler._solving_lock is False
    assert handler._is_solving is False

"""OwO replies the bot used to miss: empty inventory, no battle team, rules card (texts from real farm logs, 2026-12)."""
import threading
import time
from types import SimpleNamespace

import pytest

from core import bot as bot_module
from core import owo_parsers as P
from core import replies as replies_module
from core.bot import OwOBot
from core.replies import ReplyWaiter
from core.transport import SendResult
from modules import gems as gems_module
from modules import hunt as hunt_module
from modules.gems import GEM_INV_MIN_INTERVAL_SECONDS, GemModule
from modules.hunt import NO_TEAM_RETRY_SECONDS, HuntModule

EMPTY = "Your inventory is empty :c"
RULES = "⚠️ **You must accept these rules to use the bot!**"
NO_TEAM = "**🚫 | tester**, You do not have an active battle team! Create one with `owo team add {animal}`"
OURS = 1000 << 22                      # our command: a message id 1000 ms after the Discord epoch


def raw(text, after_ms=300, seq=1, **extra):
    return dict({"id": str(((1000 + after_ms) << 22) + seq), "channel_id": "9", "content": text, "author": {"id": "1"}}, **extra)


@pytest.fixture
def waiter(monkeypatch):
    monkeypatch.setattr(replies_module, "UNADDRESSED_GRACE", 0.2)
    w = ReplyWaiter("1", SimpleNamespace(is_watched=lambda channel: True), default_channel="9")
    w.set_identity("42", ["tester"])
    return w


def wait(waiter, kind, timeout=0.4):
    return waiter.wait_own_reply(str(OURS), timeout, kind=kind)


# ---- parsers ---------------------------------------------------------------------------------
def test_empty_inventory_is_a_valid_result():
    inv = P.parse_inventory({"content": EMPTY})
    assert inv.empty and inv.items == {}
    full = P.parse_inventory({"content": "**====== tester's Inventory ======**\n`050`<:box:1>⁰³"})
    assert full.count("050") == 3 and not full.empty
    assert P.parse_inventory({"content": "nothing to see"}) is None


def test_no_team_and_rules_texts():
    assert P.parse_no_battle_team({"content": NO_TEAM}) and P.parse_rules_notice({"content": RULES})
    assert not P.parse_no_battle_team({"content": RULES}) and not P.parse_rules_notice({"content": NO_TEAM})


# ---- which command a reply without a name belongs to -------------------------------------------
def test_empty_inventory_answers_only_an_inventory_command(waiter):
    waiter.feed("MESSAGE_CREATE", raw(EMPTY))
    assert wait(waiter, "inv")["content"] == EMPTY
    assert wait(waiter, "hunt") is None


@pytest.mark.parametrize("message", [
    raw(EMPTY, after_ms=6000),
    raw(EMPTY, after_ms=-300),
    raw(EMPTY, channel_id="8"),
    raw(EMPTY, mentions=[{"id": "77"}]),
    raw(EMPTY, message_reference={"message_id": "123"}),
], ids=["too late", "older", "other channel", "mentions someone else", "replies to someone else"])
def test_empty_inventory_of_someone_else_is_ignored(waiter, message):
    waiter.feed("MESSAGE_CREATE", message)
    assert wait(waiter, "inv") is None


@pytest.mark.parametrize("text, kind, ours", [
    (EMPTY, "inv", "**====== tester's Inventory ======**"),
    (RULES, "hunt", "**🌱 | tester** spent 5"),
])
def test_a_reply_that_names_us_wins(waiter, text, kind, ours):
    waiter.feed("MESSAGE_CREATE", raw(text, seq=1))
    timer = threading.Timer(0.05, waiter.feed, ("MESSAGE_CREATE", raw(ours, after_ms=400, seq=2)))
    timer.start()
    assert wait(waiter, kind, timeout=2)["content"] == ours
    timer.join()


def test_rules_card_is_accepted_for_any_command_after_the_whole_timeout(waiter):
    waiter.feed("MESSAGE_CREATE", raw(RULES))
    started = time.monotonic()
    assert wait(waiter, "hunt", timeout=0.5)["content"] == RULES
    assert time.monotonic() - started >= 0.45


def test_history_is_still_read_when_nothing_came(waiter):
    ours = raw("**🌱 | tester** spent 5")
    waiter.client = SimpleNamespace(getMessages=lambda channel, limit: SimpleNamespace(status_code=200, json=lambda: [ours]))
    assert wait(waiter, "hunt", timeout=0.05)["how"] == "history"


# ---- what the modules do -----------------------------------------------------------------------
def fake_bot(reply):
    sent, holds = [], []

    def send_and_wait(sender, text, *args, **kwargs):
        sent.append(text)
        result = SendResult(ok=True, status=200, message_id=str(OURS))
        result.answered = True
        return result, reply

    sender = SimpleNamespace(cooldown_remaining=lambda kind: 0.0, hold_command=lambda *a: holds.append(a))
    config = SimpleNamespace(use_short_commands=True, weapons_enabled="NO", gems_enabled="YES",
                             gems_kinds=("hunt", "empower", "lucky"))
    return SimpleNamespace(sender=sender, config=config, scheduler=None, should_stop=lambda: False, sent=sent, holds=holds,
                           replies=SimpleNamespace(send_and_wait=send_and_wait))


def test_battle_without_a_team_waits_and_leaves_hunt_alone(monkeypatch):
    warnings = []
    monkeypatch.setattr(hunt_module, "ui_battle", SimpleNamespace(warn=warnings.append))
    bot = fake_bot({"content": NO_TEAM})
    assert HuntModule(bot).run_battle() == NO_TEAM_RETRY_SECONDS
    assert bot.holds == []                 # a hold would be saved and also delay battle after a restart
    assert len(warnings) == 1 and "owo team add" in warnings[0]


def test_empty_inventory_backs_off(monkeypatch):
    clock = SimpleNamespace(now=10_000.0)
    monkeypatch.setattr(gems_module, "time", SimpleNamespace(time=lambda: clock.now))
    bot = fake_bot({"content": EMPTY})
    gems = GemModule(bot)
    waits = []
    for _ in range(4):
        gems.gem_cycle()
        waits.append(gems._inv_interval() / GEM_INV_MIN_INTERVAL_SECONDS)
        sent = len(bot.sent)
        clock.now += gems._inv_interval() - 1
        gems.gem_cycle()
        assert len(bot.sent) == sent       # not due yet
        clock.now += 1
    assert waits == [2, 4, 8, 8]
    assert len(bot.sent) == 4              # only `owo inv`: no use, no box


# ---- rules card: pause and tell the owner ------------------------------------------------------
def test_rules_card_pauses_once_and_can_be_resumed(monkeypatch):
    errors, rejected, resumed = [], [], []
    monkeypatch.setattr(bot_module, "ui_system", SimpleNamespace(err=errors.append, info=lambda text: None))
    bot = object.__new__(OwOBot)
    bot._no_reply_lock = threading.Lock()
    bot._no_reply_resume = threading.Event()
    bot._no_reply_paused = False
    bot.no_reply_pauses = 0
    bot.stop_event = threading.Event()
    bot.config = SimpleNamespace(stopped=False)
    bot.scheduler = None
    bot.sender = SimpleNamespace(pause_rejecting=rejected.append, reset_unanswered=lambda: None, resume=resumed.append)
    bot._no_reply_watch = lambda seconds: None
    result = SendResult(ok=True, status=200, message_id=str(OURS))
    result.reply = {"content": RULES}
    bot._on_settled(SimpleNamespace(kind="hunt"), result)
    bot._on_settled(SimpleNamespace(kind="battle"), result)
    assert rejected == ["no_reply"]
    assert len(errors) == 1 and "I accept the OwO Bot Rules" in errors[0]
    assert bot.resume_after_no_reply() and resumed == ["no_reply"]


def test_modules_see_a_rules_card_as_a_command_that_failed(waiter):
    result = SendResult(ok=True, status=200, message_id=str(OURS))
    result.reply = {"content": RULES}
    ticket = SimpleNamespace(expects_reply=True, channel="9", wait_settled=lambda timeout: result, settled=lambda: True)
    sender = SimpleNamespace(gated=True, submit=lambda *a, **k: ticket, settle_margin=lambda: 0)
    sent, reply = waiter.send_and_wait(sender, "owo hunt", 1, "hunt", None, 1)
    assert reply is None and not sent.ok

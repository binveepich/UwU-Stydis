"""p17 (P2.2): tests for core/transport.py - the Sender's 429 retry, its 401 stop, the strict reply gate (three
unanswered commands pause the sender), the minimum gap between sends and the reply timeout.

No worker thread is started and no real time passes. The module's `time` is replaced by FakeClock, the stop event by
FakeStopEvent (its wait() moves the clock on), and every ticket is processed in the test thread with Sender._process().
Only fakes are used; nothing touches the network.
"""
import heapq
import random
from types import SimpleNamespace

import pytest

from core import transport
from core.transport import MAX_429_RETRIES, MIN_GAP_SECONDS, REPLY_TIMEOUT_SECONDS, Sender
from data.state import StateStore


class FakeClock:
    """Stands in for the `time` module inside core.transport: monotonic() and time() read `now`."""

    def __init__(self):
        self.now = 1000.0
        self.wall_offset = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now + self.wall_offset

    def restart(self, downtime):
        self.wall_offset = self.time() + downtime
        self.now = 0.0


class FakeStopEvent:
    """Stands in for Sender._stop_evt: wait(t) moves the fake clock on by t and never blocks."""

    def __init__(self, clock):
        self.clock = clock
        self._set = False

    def wait(self, timeout=None):
        if timeout:
            self.clock.now += timeout
        return self._set

    def set(self):
        self._set = True

    def clear(self):
        self._set = False

    def is_set(self):
        return self._set


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._body


class FakeClient:
    """The Discord client: `responses` is used up one per sendMessage call; after that every call gets a 200."""

    def __init__(self, clock, responses=()):
        self.clock = clock
        self.responses = list(responses)
        self.sent = []                       # (fake time, text) of every HTTP attempt
        self._next_id = 500

    def typingAction(self, channel):
        pass

    def sendMessage(self, channel, text):
        self.sent.append((self.clock.now, text))
        if self.responses:
            return self.responses.pop(0)
        self._next_id += 1
        return FakeResponse(200, {"id": str(self._next_id)})


class FakeReplies:
    """The ReplyWaiter: each wait_own_reply() call takes the next item of `answers` (None = no reply in time)."""

    def __init__(self, answers=()):
        self.answers = list(answers)
        self.calls = []                      # (message id, timeout) of every wait
        self.timed_out = None

    def wait_own_reply(self, after_message_id, timeout, channel=None, fallback=True, kind=None):
        self.calls.append((after_message_id, timeout))
        return self.answers.pop(0) if self.answers else None


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(transport, "time", fake)
    return fake


def make_sender(clock, responses=(), min_gap=0.0, jitter=(0.0, 0.0), **kwargs):
    client = FakeClient(clock, responses)
    sender = Sender(client, "123", min_gap=min_gap, jitter=jitter, typing=(0.0, 0.0), rng=random.Random(7), **kwargs)
    sender._stop_evt = FakeStopEvent(clock)
    return sender, client


def send_one(sender, text):
    """Queue one command and process it right away in this thread (what the worker does for it)."""
    ticket = sender.submit(text)
    sender._process(ticket)
    return ticket


def test_t1_429_with_retry_after_waits_then_retries_once(clock):
    sender, client = make_sender(clock, [FakeResponse(429, {}, {"Retry-After": "2"}), FakeResponse(200, {"id": "901"})])
    ticket = send_one(sender, "owo daily")
    assert [text for _, text in client.sent] == ["owo daily", "owo daily"]
    assert client.sent[1][0] - client.sent[0][0] == pytest.approx(2.0)
    assert ticket.result.ok is True
    assert ticket.result.status == 200
    assert ticket.result.attempts == 2


def test_t1b_429_gives_up_after_max_retries(clock):
    responses = [FakeResponse(429, {}, {"Retry-After": "1"}) for _ in range(MAX_429_RETRIES + 1)]
    sender, client = make_sender(clock, responses)
    ticket = send_one(sender, "owo daily")
    assert len(client.sent) == MAX_429_RETRIES + 1          # the first try and MAX_429_RETRIES retries
    assert ticket.result.ok is False
    assert ticket.result.status == 429
    assert ticket.result.error == "rate limited (HTTP 429)"


def test_t2_401_is_fatal_fails_the_queue_and_calls_on_fatal_once(clock):
    fatal = []
    sender, client = make_sender(clock, [FakeResponse(401, {"message": "401: Unauthorized"})], on_fatal=fatal.append)
    first = sender.submit("owo hunt")
    queued = sender.submit("owo battle")                    # still waiting in the queue when the 401 comes
    popped = heapq.heappop(sender._heap)[2]                 # the worker takes `first` out of the queue before sending
    assert popped is first
    sender._process(first)

    assert len(client.sent) == 1                            # no retry after a 401
    assert first.result.ok is False
    assert first.result.status == 401
    assert first.result.error == "unauthorized (HTTP 401)"
    assert queued.done() and queued.result.ok is False
    assert queued.result.error == "fatal: HTTP 401"
    assert queued.result.stopped is True
    assert fatal == ["HTTP 401"]

    sender._fatal("HTTP 401")                               # a second fatal reason does not call the callback again
    assert fatal == ["HTTP 401"]


def bot_like_no_reply(sender, calls):
    """What core/bot.py `_on_no_reply` does: record the count, then pause the sender and reject new commands."""
    def callback(count):
        calls.append(count)
        sender.pause_rejecting("no_reply")
    return callback


def test_t3_three_unanswered_commands_pause_the_sender(clock):
    replies = FakeReplies([None, None, None])
    no_reply_calls = []
    sender, client = make_sender(clock)
    sender.attach_replies(replies, timeout=10, unanswered_limit=3,
                          on_no_reply=bot_like_no_reply(sender, no_reply_calls))

    send_one(sender, "owo hunt")
    send_one(sender, "owo battle")
    send_one(sender, "owo pray")

    assert no_reply_calls == [3]
    assert sender.paused is True
    assert sender.reply_timeouts == 3
    assert sender.unanswered == 3
    assert [timeout for _, timeout in replies.calls] == [10.0, 10.0, 10.0]
    assert len(client.sent) == 3                            # a timed-out command is not sent again

    blocked = sender.submit("owo daily")                    # while paused, new commands fail at once
    assert blocked.done() and blocked.result.ok is False
    assert "no_reply" in blocked.result.error

    sender.reset_unanswered()                               # what core/bot.py does before it resumes
    sender.resume("no_reply")
    replies.answers.append({"how": "event"})
    answered = send_one(sender, "owo pray")
    assert answered.result.answered is True
    assert answered.result.reply_how == "event"
    assert sender.unanswered == 0
    assert sender.paused is False


def test_t3c_without_a_callback_the_sender_pauses_itself(clock):
    # transport.py: with no on_no_reply, the Sender rejects new commands on its own after the third miss
    replies = FakeReplies([None, None, None])
    sender, _ = make_sender(clock)
    sender.attach_replies(replies, timeout=10, unanswered_limit=3)
    for text in ("owo hunt", "owo battle", "owo pray"):
        send_one(sender, text)
    assert sender.paused is True
    blocked = sender.submit("owo daily")
    assert blocked.done() and "no_reply" in blocked.result.error


def test_t3d_a_failing_callback_still_pauses_the_sender(clock):
    # transport.py: when on_no_reply raises, the Sender pauses itself rather than keep sending
    def broken(count):
        raise RuntimeError("callback bug")

    replies = FakeReplies([None, None, None])
    sender, _ = make_sender(clock)
    sender.attach_replies(replies, timeout=10, unanswered_limit=3, on_no_reply=broken)
    for text in ("owo hunt", "owo battle", "owo pray"):
        send_one(sender, text)
    assert sender.paused is True


def test_t3b_a_reply_between_misses_clears_the_count(clock):
    replies = FakeReplies([None, None, {"how": "event"}, None])
    no_reply_calls = []
    sender, client = make_sender(clock)
    sender.attach_replies(replies, timeout=10, unanswered_limit=3, on_no_reply=no_reply_calls.append)
    for text in ("owo hunt", "owo battle", "owo pray", "owo daily"):
        send_one(sender, text)
    assert no_reply_calls == []
    assert sender.paused is False
    assert sender.unanswered == 1                           # only the last miss counts after the reply
    assert sender.reply_timeouts == 3


def test_t4_two_sends_in_a_row_keep_the_minimum_gap(clock):
    sender, client = make_sender(clock, min_gap=MIN_GAP_SECONDS)     # jitter (0, 0): the gap is exact
    send_one(sender, "owo hunt")
    send_one(sender, "owo battle")
    assert client.sent[1][0] - client.sent[0][0] == pytest.approx(MIN_GAP_SECONDS)


def test_t4b_gap_is_min_gap_plus_the_jitter(clock):
    sender, client = make_sender(clock, min_gap=3.0, jitter=(0.5, 2.5))
    send_one(sender, "owo hunt")
    send_one(sender, "owo battle")
    gap = client.sent[1][0] - client.sent[0][0]
    assert 3.0 + 0.5 - 1e-9 <= gap <= 3.0 + 2.5 + 1e-9


def test_t5_reply_timeout_defaults_to_10_and_follows_attach_replies(clock):
    assert REPLY_TIMEOUT_SECONDS == 10.0
    sender, _ = make_sender(clock)
    assert sender.reply_timeout == 10.0
    replies = FakeReplies()
    sender.attach_replies(replies, timeout=7)
    send_one(sender, "owo hunt")
    assert sender.reply_timeout == 7.0
    assert replies.calls[0][1] == 7.0


def test_hunt_alias_and_battle_keep_separate_configurable_cooldowns(clock, monkeypatch):
    from core import commands

    monkeypatch.setattr(commands, "_prefix", "ow!")
    sender, client = make_sender(clock, command_cooldowns={"hunt": 15.5, "battle": 25})
    for text in ("ow!h", "ow!b", "ow!hunt", "ow!battle"):
        send_one(sender, text)
    times = [stamp for stamp, _ in client.sent]
    assert times[1] == times[0]
    assert times[2] - times[0] == pytest.approx(15.5)
    assert times[3] - times[1] == pytest.approx(25)


def test_pray_and_curse_share_the_enforced_floor_even_with_a_kind_override(clock):
    sender, client = make_sender(clock, command_cooldowns={"pray_curse": 5})
    send_one(sender, "owo pray")
    ticket = sender.submit("owo curse", kind="text")
    sender._process(ticket)
    assert client.sent[1][0] - client.sent[0][0] == pytest.approx(300)


def test_a_cooling_command_does_not_block_other_queued_commands(clock):
    sender, _ = make_sender(clock, command_cooldowns={"battle": 1800})
    first = sender.submit("owo battle")
    assert sender._next_ticket() is first
    sender._process(first)
    battle = sender.submit("owo b")
    other = sender.submit("owo daily", priority=5)
    assert sender._next_ticket() is other
    clock.now += 1800
    assert sender._next_ticket() is battle


def test_rate_limit_longer_than_ten_minutes_holds_following_commands(clock):
    sender, client = make_sender(clock, [FakeResponse(429, {"retry_after": 900})])
    first = send_one(sender, "owo hunt")
    assert first.result.status == 429
    assert first.result.attempts == 1
    followup = send_one(sender, "owo b")
    assert followup.result.ok
    assert client.sent[1][0] - client.sent[0][0] == pytest.approx(900)


def test_temporarily_unavailable_cooldown_command_does_not_retry_in_place(clock):
    sender, client = make_sender(clock, [FakeResponse(503)])
    result = send_one(sender, "owo curse").result
    assert result.attempts == 1 and not result.ok
    send_one(sender, "owo h")
    send_one(sender, "owo pray")
    assert client.sent[1][0] == client.sent[0][0]
    assert client.sent[2][0] - client.sent[0][0] == pytest.approx(300)


def test_gap_and_reply_wait_run_concurrently_but_reply_gate_remains(clock):
    class DelayedReplies(FakeReplies):
        def wait_own_reply(self, after_message_id, timeout, channel=None, fallback=True, kind=None):
            clock.now += 8
            return {"how": "event"}

    sender, client = make_sender(clock, min_gap=3)
    sender.attach_replies(DelayedReplies())
    result = send_one(sender, "owo hunt").result
    send_one(sender, "owo battle")
    assert result.reply_wait == pytest.approx(8)
    assert client.sent[1][0] - client.sent[0][0] == pytest.approx(8)


def test_scheduler_fires_hunt_at_its_floor_with_a_longer_battle_cooldown(clock, monkeypatch):
    from core import scheduler
    from modules.hunt import HuntModule

    monkeypatch.setattr(scheduler, "time", clock)
    sender, client = make_sender(clock, command_cooldowns={"battle": 45})
    bot = SimpleNamespace(config=SimpleNamespace(use_short_commands=True, weapons_enabled="NO"), sender=sender)
    bot.scheduler = scheduler.Scheduler(bot)
    module = HuntModule(bot)
    module.register(bot)

    def unactionable_reply(sender, text, *args, **kwargs):
        ticket = sender.submit(text)
        assert sender._next_ticket() is ticket
        sender._process(ticket)
        return ticket.result, None

    bot.replies = SimpleNamespace(send_and_wait=unactionable_reply)
    bot.scheduler.set_next("hunt", clock.now)
    bot.scheduler.set_next("battle", clock.now + 3)
    for _ in range(7):
        task, wait = bot.scheduler._pick(clock.now)
        if task is None:
            clock.now += wait
            task, _ = bot.scheduler._pick(clock.now)
        bot.scheduler._run_task(task)
    hunts = [stamp - 1000 for stamp, command in client.sent if command.endswith(" h")]
    battles = [stamp - 1000 for stamp, command in client.sent if command.endswith(" b")]
    assert hunts == [0, 15, 30, 45, 60]
    assert battles == [3, 48]


@pytest.mark.parametrize(
    "kind, first_command, next_command, old_seconds, new_seconds",
    [
        ("hunt", "owo h", "owo hunt", 15, 45.5),
        ("battle", "owo battle", "owo b", 90, 60),
    ],
)
def test_restart_measures_new_cooldown_from_the_previous_attempt(
    clock, tmp_path, kind, first_command, next_command, old_seconds, new_seconds
):
    path = tmp_path / "state.json"
    sender, _ = make_sender(clock, timing_state=StateStore(str(path)), command_cooldowns={kind: old_seconds})
    assert send_one(sender, first_command).result.ok
    sent_at = clock.time()

    clock.restart(downtime=1)
    restarted, client = make_sender(clock, timing_state=StateStore(str(path)), command_cooldowns={kind: new_seconds})
    assert restarted.cooldown_remaining(kind) == pytest.approx(new_seconds - 1)
    assert send_one(restarted, next_command).result.ok
    assert client.sent[0][0] + clock.wall_offset - sent_at == pytest.approx(new_seconds)


def test_retry_after_survives_restart_and_applies_to_other_commands(clock, tmp_path):
    path = tmp_path / "state.json"
    response = FakeResponse(429, {"retry_after": 120}, {"Retry-After": "180"})
    sender, _ = make_sender(clock, [response], timing_state=StateStore(str(path)))
    assert send_one(sender, "owo hunt").result.status == 429

    clock.restart(downtime=5)
    restarted, client = make_sender(clock, timing_state=StateStore(str(path)))
    assert restarted.cooldown_remaining("battle") == pytest.approx(175)
    assert send_one(restarted, "owo daily").result.ok
    assert client.sent[0][0] == pytest.approx(175)


def test_server_command_cooldown_survives_restart_with_smaller_config_value(clock, tmp_path):
    path = tmp_path / "state.json"
    sender, _ = make_sender(clock, timing_state=StateStore(str(path)), command_cooldowns={"hunt": 60})
    sender.attach_replies(FakeReplies([{"content": "Slow down, wait 2 minutes.", "how": "event"}]))
    assert send_one(sender, "owo hunt").result.answered

    clock.restart(downtime=15)
    restarted, client = make_sender(clock, timing_state=StateStore(str(path)))
    assert restarted.cooldown_remaining("hunt") == pytest.approx(105)
    assert send_one(restarted, "owo h").result.ok
    assert client.sent[0][0] == pytest.approx(105)


@pytest.mark.parametrize("downtime, gateway_wait, remaining", [(290, 5, 5), (290, 15, 0)])
def test_pray_task_schedules_curse_at_the_remaining_cooldown_after_ready(
    clock, tmp_path, monkeypatch, downtime, gateway_wait, remaining
):
    from core import scheduler
    from modules.pray import PrayModule

    path = tmp_path / "state.json"
    sender, _ = make_sender(clock, timing_state=StateStore(str(path)))
    assert sender.initial_cooldown("pray") == 300
    assert send_one(sender, "owo pray").result.ok
    clock.restart(downtime=downtime)
    restarted, client = make_sender(clock, timing_state=StateStore(str(path)))
    config = SimpleNamespace(pray_enabled="YES", pray_action="curse")
    bot = SimpleNamespace(config=config, sender=restarted)
    bot.scheduler = scheduler.Scheduler(bot)
    PrayModule().register(bot)

    def send_and_wait(sender, text, *args, **kwargs):
        ticket = send_one(sender, text)
        return ticket.result, None

    bot.replies = SimpleNamespace(send_and_wait=send_and_wait)
    monkeypatch.setattr(scheduler, "time", clock)
    monkeypatch.setattr(scheduler, "threading", SimpleNamespace(Thread=lambda **kwargs: SimpleNamespace(start=lambda: None)))
    clock.now += gateway_wait
    bot.scheduler.start(ready_time=clock.time())
    task = bot.scheduler.task("pray")
    assert task.next_run - clock.time() == pytest.approx(remaining)
    clock.now += task.next_run - clock.time()
    bot.scheduler._run_task(task)
    assert client.sent == [(gateway_wait + remaining, "owo curse")]


def test_interrupted_send_reserves_a_full_interval_once(clock, tmp_path, monkeypatch):
    class Interrupted(BaseException):
        pass

    def interrupt(*args):
        raise Interrupted()

    path = tmp_path / "state.json"
    sender, client = make_sender(clock, timing_state=StateStore(str(path)))
    monkeypatch.setattr(client, "sendMessage", interrupt)
    with pytest.raises(Interrupted):
        send_one(sender, "owo hunt")

    clock.restart(downtime=1)
    restarted, _ = make_sender(clock, timing_state=StateStore(str(path)))
    assert restarted.cooldown_remaining("hunt") == pytest.approx(15)
    clock.restart(downtime=2)
    restarted, _ = make_sender(clock, timing_state=StateStore(str(path)))
    assert restarted.cooldown_remaining("hunt") == pytest.approx(13)


def test_failed_cooldown_checkpoint_prevents_unrecorded_attempt(clock, tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    state = StateStore(str(path))
    sender, client = make_sender(clock, timing_state=state)
    monkeypatch.setattr(state, "save", lambda: False)
    result = send_one(sender, "owo hunt").result
    assert not result.ok and result.attempts == 0
    assert not client.sent


def test_backward_wall_clock_jump_does_not_shorten_retry_after(clock, tmp_path):
    path = tmp_path / "state.json"
    sender, _ = make_sender(clock, [FakeResponse(429, {"retry_after": 120})],
                            timing_state=StateStore(str(path)))
    assert send_one(sender, "owo hunt").result.status == 429

    clock.restart(downtime=-60)
    restarted, client = make_sender(clock, timing_state=StateStore(str(path)))
    assert send_one(restarted, "owo battle").result.ok
    assert client.sent[0][0] == pytest.approx(120)

"""p17 (P2.2): tests for core/transport.py - the Sender's 429 retry, its 401 stop, the strict reply gate (three
unanswered commands pause the sender), the minimum gap between sends and the reply timeout.

No worker thread is started and no real time passes. The module's `time` is replaced by FakeClock, the stop event by
FakeStopEvent (its wait() moves the clock on), and every ticket is processed in the test thread with Sender._process().
Only fakes are used; nothing touches the network.
"""
import heapq
import random

import pytest

from core import transport
from core.transport import MAX_429_RETRIES, MIN_GAP_SECONDS, REPLY_TIMEOUT_SECONDS, Sender


class FakeClock:
    """Stands in for the `time` module inside core.transport: monotonic() and time() read `now`."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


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

    def wait_own_reply(self, after_message_id, timeout, channel=None, fallback=True):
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
    ticket = send_one(sender, "owo hunt")
    assert [text for _, text in client.sent] == ["owo hunt", "owo hunt"]
    assert client.sent[1][0] - client.sent[0][0] == pytest.approx(2.0)
    assert ticket.result.ok is True
    assert ticket.result.status == 200
    assert ticket.result.attempts == 2


def test_t1b_429_gives_up_after_max_retries(clock):
    responses = [FakeResponse(429, {}, {"Retry-After": "1"}) for _ in range(MAX_429_RETRIES + 1)]
    sender, client = make_sender(clock, responses)
    ticket = send_one(sender, "owo hunt")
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

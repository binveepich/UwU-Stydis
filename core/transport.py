"""The ONE place that sends messages to Discord.

Every command (hunt, pray, daily, gems, text ...) is submitted as a ticket; a single worker thread takes the
ready ticket with the lowest priority number (FIFO inside a priority), waits the global gap and re-checks
pause/stop before performing the HTTP call.

    sender = Sender(discord_client, channel_id, should_stop=bot.should_stop, min_gap=3.0,
                    command_cooldowns=config.command_cooldowns, on_fatal=bot.request_stop)
    sender.start()
    ticket = sender.submit("owo hunt", PRIORITY["hunt"], tag="hunt")
    result = ticket.wait(60)          # SendResult(ok, status, message_id, sent_at_mono, sent_at_wall, error, ...)

Pause (`sender.pause("captcha")`) and stop wake every wait within 0.25 s; nothing is sent while paused.

p03 - strict reply gate (`attach_replies`): after every OwO command the worker waits until OwO's reply to that
command was seen (gateway event, edit, or one history read) BEFORE it may start the next queued command:

    send -> wait reply and satisfy the send gap -> next send

`ticket.wait()` still returns as soon as the message was sent; `ticket.wait_settled()` returns once the reply was
matched (`result.reply`, `result.answered` True) or the command was declared unanswered (`result.answered` False).
Chat text and the bare `owo` / `uwu` lines do not expect a reply and settle right after the send.
After NO_REPLY_LIMIT (`Sender.unanswered_limit`) unanswered commands in a row the `on_no_reply` callback is called (the bot pauses).

p11 - reply timeout: the wait for OwO's reply is `reply_timeout_seconds` (settings.json, default 10). When it passes, the
command counts as unanswered (WARN "send reply timeout (10s) for hunt (1/3)"), the next command waits the usual no-reply
hold, and the timed-out command is NOT sent again. A late reply to it is never taken as the reply of a later command
(`timed_out`, see core/replies.py). The 3-miss pause is unchanged: three timeouts in a row pause the bot.
"""
import heapq
import itertools
import math
import random
import threading
import time
from collections import OrderedDict, deque

from core import owo_parsers
from core.log import get_logger, cli
from utils.constants import COMMAND_COOLDOWN_MINIMUMS

log = get_logger("sender")
rlog = get_logger("replies")

PRIORITY = {
    "daily": 1,
    "hunt": 2, "battle": 2,
    "pray": 3, "curse": 3,
    "gems": 4, "inv": 4, "cash": 4, "use": 4, "lb": 4, "lootbox": 4, "crate": 4, "bcrate": 4, "ws": 4, "buy": 4, "weapons": 4,
    "sell": 5,
    "exp": 6, "text": 6,
}
DEFAULT_PRIORITY = 5

NET_BACKOFF = (5, 10, 20)   # seconds between tries after a network error / 5xx
MAX_429_RETRIES = 3
WAIT_STEP = 0.25

# Internal timing (p09: these were settings.json keys; the migration in data/config.py removes the old keys).
MIN_GAP_SECONDS = 3.0                  # the least time between two messages the bot sends
REPLY_TIMEOUT_SECONDS = 10.0           # p11: default of settings.json reply_timeout_seconds (core/bot.py passes the setting)
NO_REPLY_WAIT_SECONDS = (20.0, 40.0)   # pause before the next command after an unanswered one
NO_REPLY_LIMIT = 3                     # unanswered commands in a row before the bot pauses itself
NO_REPLY_AUTO_RESUME_SECONDS = 0       # 0 = only Enter resumes after a no-reply pause (core/bot.py)


LATE_REPLY_MEMORY = 100                # p11: timed-out commands remembered, so a late reply to them is never taken
SHORT_KINDS = {"h": "hunt", "b": "battle"}   # p04: OwO's short forms (core/commands.py) count as the full command


def command_kind(text):
    """'owo hunt' -> 'hunt', 'owo h' -> 'hunt', 'owo use 85 77' -> 'use', anything else -> 'text'."""
    # p05: the prefix is configurable ("owo ", "o", "uwu " ...); bare chat words ("owo", "uwu") are not commands
    from core.commands import get_prefix
    t = str(text).strip()
    prefix = get_prefix()
    if len(t) > len(prefix) and t.lower().startswith(prefix.lower()):
        parts = t[len(prefix):].split()
        if parts:
            word = parts[0].lower()
            return SHORT_KINDS.get(word, word)
    return "text"


def cooldown_group(kind):
    kind = SHORT_KINDS.get(kind, kind)
    if kind in ("pray", "curse"):
        return "pray_curse"
    return kind if kind in COMMAND_COOLDOWN_MINIMUMS else None


def _timing_seconds(value):
    """Read a finite, nonnegative number from persisted timing state."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


class SendResult:
    __slots__ = ("ok", "status", "message_id", "sent_at_mono", "sent_at_wall", "error", "queue_wait", "attempts", "stopped",
                 "reply", "answered", "reply_how", "reply_wait", "request_seconds", "retry_seconds")

    def __init__(self, ok=False, status=None, message_id=None, sent_at_mono=None, sent_at_wall=None,
                 error=None, queue_wait=0.0, attempts=0, stopped=False):
        self.reply = None        # light message dict of OwO's reply (strict reply gate)
        self.answered = None     # True = reply matched, False = unanswered, None = no reply expected / not gated
        self.reply_how = None    # "event" | "edit" | "history"
        self.reply_wait = 0.0
        self.request_seconds = 0.0
        self.retry_seconds = 0.0
        self.ok = ok
        self.status = status
        self.message_id = message_id
        self.sent_at_mono = sent_at_mono
        self.sent_at_wall = sent_at_wall
        self.error = error
        self.queue_wait = queue_wait
        self.attempts = attempts
        self.stopped = stopped   # True when the ticket was dropped because of pause-for-good / stop

    def __repr__(self):
        return "SendResult(ok=%s, status=%s, message_id=%s, error=%r)" % (self.ok, self.status, self.message_id, self.error)


class SendTicket:
    def __init__(self, text, priority, tag, channel, kind, comp, seq, label=None, expects_reply=True):
        self.expects_reply = bool(expects_reply)
        self.cancelled = False
        self._settled = threading.Event()
        self.text = text
        self.label = label or text      # what the log lines show (long chat texts are shortened by the caller)
        self.priority = priority
        self.tag = tag
        self.channel = channel
        self.kind = kind
        parsed = command_kind(text)
        self.cooldown_kind = cooldown_group(parsed) or cooldown_group(kind)
        self.comp = comp
        self.seq = seq
        self.submitted = time.monotonic()
        self.result = None
        self._done = threading.Event()

    def done(self):
        return self._done.is_set()

    def wait(self, timeout=None):
        """Block until the message was sent (or failed). On timeout a not-ok result is returned (the ticket stays queued)."""
        if self._done.wait(timeout):
            return self.result
        return SendResult(ok=False, error="timed out waiting for the send (still queued)")

    def settled(self):
        return self._settled.is_set()

    def wait_settled(self, timeout=None):
        """Block until the command is settled: sent AND (reply matched, or declared unanswered, or no reply expected).
        On timeout a not-ok result is returned (call cancel() if the command should not be sent any more)."""
        if self._settled.wait(timeout):
            return self.result
        return SendResult(ok=False, error="timed out waiting for the command to settle")

    def cancel(self):
        """A ticket that is still queued will not be sent (a ticket already being sent is not affected)."""
        self.cancelled = True

    def _finish(self, result):
        if self._done.is_set():
            return
        self.result = result
        self._done.set()
        if not result.ok:
            self._settled.set()

    def _settle(self):
        self._settled.set()


class Sender:
    def __init__(self, client, channel, should_stop=None, min_gap=MIN_GAP_SECONDS, jitter=(0, 0),
                 typing=None, on_fatal=None, rng=None, command_cooldowns=None, timing_state=None):
        self.client = client
        self.channel = str(channel)
        self.should_stop = should_stop or (lambda: False)
        self.min_gap = float(min_gap)
        self.jitter = (float(jitter[0]), float(jitter[1]))
        self.typing = tuple(map(float, typing)) if typing is not None else None
        self.command_cooldowns = {
            kind: max(minimum, (command_cooldowns or {}).get(kind, minimum))
            for kind, minimum in COMMAND_COOLDOWN_MINIMUMS.items()
        }
        self._last_attempt_by_kind = {}
        self._command_holds = {}
        self._last_attempt_mono = float("-inf")
        self._rate_limit_until = 0.0
        self._timing_state = timing_state
        self._pending_kind = None
        self.on_settled = None
        self.on_fatal = on_fatal
        self.rng = rng or random.Random()

        self._cv = threading.Condition()
        self._heap = []
        self._seq = itertools.count()
        self._tags = {}                # tag -> ticket (queued or being sent)
        self._pause_reasons = set()
        self._stopped = False
        self._stop_evt = threading.Event()
        self._thread = None
        self._fatal_logged = False

        self.last_send_wall = 0.0
        self.counts = {}               # kind -> number of messages sent
        self.sent_ids = deque(maxlen=300)   # ids of our own messages (reply matching)
        self.fail_streak = 0
        self.on_sent = None            # optional callback(ticket, result) after every successful send

        # strict reply gate (p03); off until attach_replies()
        self.replies = None
        self.reply_timeout = REPLY_TIMEOUT_SECONDS
        self.no_reply_wait = NO_REPLY_WAIT_SECONDS
        self.unanswered_limit = NO_REPLY_LIMIT
        self.on_no_reply = None        # callback(count) when unanswered_limit commands in a row stayed unanswered
        self.unanswered = 0            # consecutive unanswered commands
        self.replies_expected = 0
        self.replies_matched = 0
        self.reply_timeouts = 0        # p11: commands whose reply did not come within reply_timeout (this run)
        self.on_reply_timeout = None   # p11: callback(total) after every timeout (core/bot.py -> bot_state)
        self.timed_out = OrderedDict() # p11: our message id -> kind of a command that timed out (shared with the ReplyWaiter)
        self._hold_until = 0.0         # no send before this time (after an unanswered command)
        self._reject_reasons = set()   # pause reasons during which submit() fails at once (nothing may pile up)
        self._restore_timing()

    def _restore_timing(self):
        if self._timing_state is None:
            return
        saved = self._timing_state.get("sender_timing", {})
        if not isinstance(saved, dict):
            return
        saved_at = _timing_seconds(saved.get("saved_at"))
        if saved_at is None:
            return

        now = time.monotonic()
        elapsed = max(0.0, time.time() - saved_at)
        attempts = saved.get("attempt_ages", {})
        holds = saved.get("command_holds", {})
        for group in self.command_cooldowns:
            age = _timing_seconds(attempts.get(group)) if isinstance(attempts, dict) else None
            if age is not None:
                self._last_attempt_by_kind[group] = now - age - elapsed
            hold = _timing_seconds(holds.get(group)) if isinstance(holds, dict) else None
            if hold is not None and hold > elapsed:
                self._command_holds[group] = now + (hold - elapsed)
        retry_after = _timing_seconds(saved.get("retry_after"))
        if retry_after is not None and retry_after > elapsed:
            self._rate_limit_until = now + (retry_after - elapsed)

        # A crash during HTTP leaves the outcome unknown. Reserve a full interval once.
        pending = saved.get("pending_kind")
        if isinstance(pending, str) and pending in self.command_cooldowns:
            self._last_attempt_by_kind[pending] = now
            self._save_timing()

    def _save_timing(self):
        if self._timing_state is None:
            return True
        now = time.monotonic()
        return self._timing_state.set(sender_timing={
            "saved_at": time.time(),
            "attempt_ages": {group: max(0.0, now - started)
                             for group, started in self._last_attempt_by_kind.items()},
            "command_holds": {group: until - now for group, until in self._command_holds.items() if until > now},
            "retry_after": max(0.0, self._rate_limit_until - now),
            "pending_kind": self._pending_kind,
        })

    # ---- control ----------------------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stopped = False
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="sender", daemon=True)
        self._thread.start()

    def stop(self, join_timeout=3.0):
        with self._cv:
            self._stopped = True
            self._stop_evt.set()
            self._cv.notify_all()
        self._fail_all("sender stopped", stopped=True)
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(join_timeout)

    def pause(self, reason="pause"):
        with self._cv:
            if reason not in self._pause_reasons:
                self._pause_reasons.add(reason)
                log.info("sender paused (%s)", reason)

    def resume(self, reason="pause"):
        with self._cv:
            self._reject_reasons.discard(reason)
            if reason in self._pause_reasons:
                self._pause_reasons.discard(reason)
                log.info("sender resumed (%s)", reason)
                self._cv.notify_all()

    @property
    def paused(self):
        return bool(self._pause_reasons)

    def pending(self):
        with self._cv:
            return len(self._tags)

    def total_commands(self):
        """Messages sent so far, plain text excluded (thread-safe snapshot of `counts`)."""
        with self._cv:
            return sum(v for k, v in self.counts.items() if k != "text")

    def command_count(self, kind):
        with self._cv:
            return int(self.counts.get(kind, 0))

    def has_sent_id(self, message_id):
        """True when `message_id` is one of our own recent messages (thread-safe)."""
        if message_id is None:
            return False
        needle = str(message_id)
        with self._cv:
            return needle in self.sent_ids

    # ---- strict reply gate ------------------------------------------------------------
    def attach_replies(self, replies, timeout=REPLY_TIMEOUT_SECONDS, no_reply_wait=NO_REPLY_WAIT_SECONDS,
                       unanswered_limit=NO_REPLY_LIMIT, on_no_reply=None):
        """Switch the strict reply gate on. `replies` is the ReplyWaiter (wait_own_reply)."""
        self.replies = replies
        self.reply_timeout = float(timeout)
        self.no_reply_wait = (float(no_reply_wait[0]), float(no_reply_wait[1]))
        self.unanswered_limit = max(1, int(unanswered_limit))
        self.on_no_reply = on_no_reply
        replies.timed_out = self.timed_out      # p11: a late reply to a timed-out command is ignored by the ReplyWaiter

    @property
    def gated(self):
        return self.replies is not None

    def settle_margin(self):
        """Extra seconds a caller should allow for the reply wait of its command."""
        return self.reply_timeout + 15.0

    def reply_stats(self):
        return self.replies_matched, self.replies_expected

    def reset_unanswered(self):
        self.unanswered = 0
        self._hold_until = 0.0

    def pause_rejecting(self, reason):
        """Pause AND fail every queued / newly submitted ticket while this reason lasts (used by the no-reply pause:
        nothing may be sent right after the resume)."""
        with self._cv:
            self._reject_reasons.add(reason)
        self.pause(reason)
        self._fail_all("paused (%s)" % reason)

    # ---- submit -----------------------------------------------------------------------
    def submit(self, text, priority=None, tag=None, channel=None, comp=None, kind=None, label=None, expects_reply=None):
        """Queue a message. If `tag` is already queued (or being sent, or waiting for its reply) the existing ticket
        is returned. `expects_reply` (reply policy): default True for every `owo <command>`, False for plain text."""
        kind = kind or command_kind(text)
        if expects_reply is None:
            expects_reply = kind != "text"
        if priority is None:
            priority = PRIORITY.get(kind, DEFAULT_PRIORITY)
        with self._cv:
            if tag is not None and tag in self._tags:
                existing = self._tags[tag]
                if not existing.cancelled:
                    return existing
                del self._tags[tag]      # a cancelled ticket is dead: queue a fresh one instead of handing it back
            ticket = SendTicket(text, priority, tag, str(channel or self.channel), kind, comp or kind, next(self._seq), label,
                                expects_reply)
            if self._stopped:
                ticket._finish(SendResult(ok=False, error="sender stopped", stopped=True))
                return ticket
            if self._reject_reasons:
                ticket._finish(SendResult(ok=False, error="paused (%s)" % ", ".join(sorted(self._reject_reasons))))
                return ticket
            if tag is not None:
                self._tags[tag] = ticket
            heapq.heappush(self._heap, (priority, ticket.seq, ticket))
            self._cv.notify_all()
            return ticket

    # ---- worker -----------------------------------------------------------------------
    def _halted(self):
        if self._stopped:
            return True
        try:
            return bool(self.should_stop())
        except Exception:
            return False

    def _fail_all(self, error, stopped=False):
        with self._cv:
            items = [t for (_, _, t) in self._heap]
            self._heap = []
            for t in items:
                self._tags.pop(t.tag, None) if t.tag is not None else None
        for t in items:
            t._finish(SendResult(ok=False, error=error, stopped=stopped, queue_wait=time.monotonic() - t.submitted))

    def _command_ready_at(self, group):
        if group is None:
            return float("-inf")
        last_attempt = self._last_attempt_by_kind.get(group, float("-inf"))
        return max(last_attempt + self.command_cooldowns[group], self._command_holds.get(group, 0.0))

    def hold_command(self, kind, seconds):
        group = cooldown_group(kind)
        with self._cv:
            if group is not None and math.isfinite(seconds) and seconds >= 0:
                until = time.monotonic() + seconds
                if until > self._command_holds.get(group, 0.0):
                    self._command_holds[group] = until
                    self._save_timing()
                    self._cv.notify_all()

    def cooldown_remaining(self, kind):
        with self._cv:
            ready_at = max(self._command_ready_at(cooldown_group(kind)), self._rate_limit_until)
            return max(0.0, ready_at - time.monotonic())

    def initial_cooldown(self, kind):
        """Keep the configured startup wait for a command with no previous attempt."""
        group = cooldown_group(kind)
        with self._cv:
            remaining = self.cooldown_remaining(kind)
            if group is not None and group not in self._last_attempt_by_kind and group not in self._command_holds:
                return max(remaining, self.command_cooldowns[group])
            return remaining

    def _next_ticket(self):
        with self._cv:
            while True:
                if self._stopped:
                    return None
                if self._halted():
                    break
                wait = WAIT_STEP
                if self._heap and not self._pause_reasons:
                    now = time.monotonic()
                    deferred = []
                    ticket = None
                    while self._heap:
                        item = heapq.heappop(self._heap)
                        candidate = item[2]
                        if candidate.cancelled:
                            if candidate.tag is not None and self._tags.get(candidate.tag) is candidate:
                                del self._tags[candidate.tag]
                            candidate._finish(SendResult(ok=False, error="cancelled"))
                            continue
                        remaining = self._command_ready_at(candidate.cooldown_kind) - now
                        if remaining <= 0:
                            ticket = candidate
                            break
                        wait = min(wait, remaining)
                        deferred.append(item)
                    for item in deferred:
                        heapq.heappush(self._heap, item)
                    if ticket is not None:
                        return ticket
                self._cv.wait(wait)
        # halted: nothing will be sent any more
        self._fail_all("stopped", stopped=True)
        self._cv_wait_idle()
        return None

    def _cv_wait_idle(self):
        self._stop_evt.wait(WAIT_STEP)

    def _run(self):
        while not self._stopped:
            ticket = self._next_ticket()
            if ticket is None:
                continue
            try:
                self._process(ticket)
            except Exception as exc:
                log.exception("sender: unexpected error while sending %r", ticket.text)
                ticket._finish(SendResult(ok=False, error="internal error: %r" % (exc,)))
            finally:
                if not ticket.done():
                    ticket._finish(SendResult(ok=False, error="internal error"))
                ticket._settle()
                with self._cv:
                    if ticket.tag is not None and self._tags.get(ticket.tag) is ticket:
                        del self._tags[ticket.tag]

    # waits: 'ok' | 'paused' | 'stopped'
    def _wait(self, seconds):
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self._halted():
                return "stopped"
            if self._pause_reasons:
                return "paused"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "ok"
            self._stop_evt.wait(min(WAIT_STEP, remaining))

    def _hold_while_paused(self):
        """Block (interruptibly) until resumed. Returns False when the sender must give up."""
        while self._pause_reasons and not self._halted():
            self._stop_evt.wait(WAIT_STEP)
        return not self._halted()

    def _fail(self, ticket, error, status=None, attempts=0, stopped=False):
        ticket._finish(SendResult(ok=False, status=status, error=error, attempts=attempts, stopped=stopped,
                                  queue_wait=getattr(ticket, "queue_wait", 0.0)))

    def _process(self, t):
        t.queue_wait = time.monotonic() - t.submitted
        t.request_seconds = 0.0
        first_attempt = None
        gap = self.min_gap + self.rng.uniform(*self.jitter)
        typing_delay = self.rng.uniform(*self.typing) if self.typing is not None else 0.0
        typed = self.typing is None
        net_tries = 0
        rl_tries = 0
        attempts = 0
        retry_until = 0.0

        while True:
            ready_at = max(self._last_attempt_mono + gap, self._hold_until, self._rate_limit_until, retry_until,
                           self._command_ready_at(t.cooldown_kind))
            st = self._wait(max(0.0, ready_at - time.monotonic()))
            if st == "stopped":
                return self._fail(t, "stopped", stopped=True, attempts=attempts)
            if st == "paused":
                if not self._hold_while_paused():
                    return self._fail(t, "stopped", stopped=True, attempts=attempts)
                typed = self.typing is None
                continue

            # 2. typing indicator + typing delay
            if not typed:
                try:
                    t_resp = self.client.typingAction(t.channel)
                    if getattr(t_resp, "status_code", None) == 401:
                        # same rule as the send itself: a revoked token cannot recover, stop right now
                        log.error("typing %r rejected: HTTP 401 - the token is invalid or was revoked", t.text)
                        self._fatal("HTTP 401")
                        return self._fail(t, "unauthorized (HTTP 401)", 401, attempts)
                except Exception as exc:
                    log.debug("typingAction failed: %r", exc)
                typed = True
                st = self._wait(typing_delay)
                if st == "stopped":
                    return self._fail(t, "stopped", stopped=True, attempts=attempts)
                if st == "paused":
                    if not self._hold_while_paused():
                        return self._fail(t, "stopped", stopped=True, attempts=attempts)
                    typed = self.typing is None
                    continue

            # 3. last check right before the HTTP call
            if self._halted():
                return self._fail(t, "stopped", stopped=True, attempts=attempts)
            if self._pause_reasons:
                if not self._hold_while_paused():
                    return self._fail(t, "stopped", stopped=True, attempts=attempts)
                typed = self.typing is None
                continue

            if t.cancelled:
                return self._fail(t, "cancelled", attempts=attempts)
            with self._cv:
                # A reply handler can extend a command's wait while this ticket is waiting.
                if time.monotonic() < self._command_ready_at(t.cooldown_kind):
                    continue
                if t.cooldown_kind is not None and self._timing_state is not None:
                    self._pending_kind = t.cooldown_kind
                    if not self._save_timing():
                        self._pending_kind = None
                        return self._fail(t, "could not persist command cooldown", attempts=attempts)
                    if self._halted() or self._pause_reasons or t.cancelled:
                        self._pending_kind = None
                        self._save_timing()
                        continue

                started = time.monotonic()
                self._last_attempt_mono = started
                if t.cooldown_kind is not None:
                    self._last_attempt_by_kind[t.cooldown_kind] = started
            if first_attempt is None:
                first_attempt = started
                t.queue_wait = started - t.submitted
            attempts += 1
            err = None
            resp = None
            try:
                resp = self.client.sendMessage(t.channel, t.text)
            except Exception as exc:
                err = "%s: %s" % (type(exc).__name__, exc)

            t.request_seconds += time.monotonic() - started
            status = getattr(resp, "status_code", None) if resp is not None else None
            retry_after = self._retry_after(resp) if status == 429 else None
            if t.cooldown_kind is not None or retry_after is not None:
                with self._cv:
                    if retry_after is not None:
                        self._rate_limit_until = max(self._rate_limit_until, time.monotonic() + retry_after)
                    self._pending_kind = None
                    self._save_timing()

            if status is not None and 200 <= status < 300:
                retry_seconds = max(0.0, time.monotonic() - first_attempt - t.request_seconds)
                return self._success(t, resp, status, attempts, retry_seconds)

            if status == 429:
                rl_tries += 1
                if t.cooldown_kind is not None:
                    log.warning("send %s: server rate limit, waiting at least %.1f s", t.kind, retry_after)
                    return self._fail(t, "rate limited (HTTP 429)", status, attempts)
                if rl_tries > MAX_429_RETRIES:
                    log.warning("send %r: still rate limited after %d retries - giving up", t.text, MAX_429_RETRIES)
                    return self._fail(t, "rate limited (HTTP 429)", status, attempts)
                log.warning("send %r: rate limited (HTTP 429), waiting %.1f s (retry %d/%d)",
                            t.text, retry_after, rl_tries, MAX_429_RETRIES)
                continue

            if status == 401:
                log.error("send %r rejected: HTTP 401 - the token is invalid or was revoked", t.text)
                self._fatal("HTTP 401")
                return self._fail(t, "unauthorized (HTTP 401)", status, attempts)

            if status in (403, 404):
                log.error("send %r rejected: HTTP %s %s", t.text, status, self._body(resp))
                return self._fail(t, "HTTP %s" % status, status, attempts)

            if resp is None or (status is not None and status >= 500):
                net_tries += 1
                reason = err or ("HTTP %s" % status if status else "no response (network error or timeout)")
                if t.cooldown_kind is not None:
                    log.warning("send %s failed (%s); next attempt follows its cooldown", t.kind, reason)
                    self.fail_streak += 1
                    return self._fail(t, reason, status, attempts)
                if net_tries > len(NET_BACKOFF):
                    log.warning("send %r failed after %d tries (%s)", t.text, net_tries - 1, reason)
                    self.fail_streak += 1
                    return self._fail(t, reason, status, attempts)
                wait = NET_BACKOFF[net_tries - 1]
                log.warning("send %r failed (%s), retry in %d s (%d/%d)", t.text, reason, wait, net_tries, len(NET_BACKOFF))
                retry_until = time.monotonic() + wait
                continue

            # other client errors (400 ...): not worth retrying
            log.warning("send %r rejected: HTTP %s %s", t.text, status, self._body(resp))
            return self._fail(t, "HTTP %s" % status, status, attempts)

    @staticmethod
    def _body(resp):
        try:
            return (resp.text or "")[:200]
        except Exception:
            return ""

    @staticmethod
    def _retry_after(resp):
        value = None
        try:
            data = resp.json()
            if isinstance(data, dict) and data.get("retry_after") is not None:
                value = float(data["retry_after"])
        except Exception:
            pass
        try:
            header = float(resp.headers.get("Retry-After"))
        except (TypeError, ValueError):
            header = None
        delays = [item for item in (value, header) if item is not None and math.isfinite(item) and item >= 0]
        return max(delays, default=5.0)

    def _fatal(self, reason):
        if self._fatal_logged:
            return
        self._fatal_logged = True
        self._fail_all("fatal: " + reason, stopped=True)
        if self.on_fatal:
            try:
                self.on_fatal(reason)
            except Exception:
                log.exception("on_fatal callback failed")

    def _success(self, t, resp, status, attempts, retry_seconds):
        message_id = None
        try:
            data = resp.json()
            if isinstance(data, dict):
                message_id = data.get("id")
        except Exception:
            pass
        now_m = time.monotonic()
        self.last_send_wall = time.time()
        self.fail_streak = 0
        with self._cv:
            self.counts[t.kind] = self.counts.get(t.kind, 0) + 1
            if message_id is not None:
                self.sent_ids.append(str(message_id))
        res = SendResult(ok=True, status=status, message_id=str(message_id) if message_id is not None else None,
                         sent_at_mono=now_m, sent_at_wall=self.last_send_wall, queue_wait=t.queue_wait, attempts=attempts)
        res.request_seconds = t.request_seconds
        res.retry_seconds = retry_seconds
        log.info("SENT %s (prio %s, queue %.2fs, HTTP %.2fs, retry wait %.2fs)",
                 t.label, t.priority, res.queue_wait, res.request_seconds, res.retry_seconds)
        cli(t.comp).emit("sent", t.label, "queue %.1fs" % res.queue_wait, file_too=False)
        if self.on_sent:
            try:
                self.on_sent(t, res)
            except Exception:
                log.exception("on_sent callback failed")
        t._finish(res)
        self._await_reply(t, res)
        if self.on_settled:
            try:
                self.on_settled(t, res)
            except Exception:
                log.exception("on_settled callback failed")
        return res

    # ---- strict reply gate: the worker waits here until the command is settled --------------
    def _await_reply(self, t, res):
        if self.replies is None or not t.expects_reply or not res.message_id:
            return
        self.replies_expected += 1
        t0 = time.monotonic()
        reply = None
        try:
            reply = self.replies.wait_own_reply(res.message_id, self.reply_timeout, t.channel, kind=t.kind)
        except Exception:
            log.exception("reply wait for %r failed", t.label)
        waited = time.monotonic() - t0
        res.reply_wait = waited
        name = t.kind or t.tag or t.label      # p11: the short kind ("hunt", "cash") reads best in the warning
        if reply is not None:
            self.replies_matched += 1
            self.unanswered = 0
            res.reply = reply
            res.answered = True
            res.reply_how = reply.get("how", "event")
            if t.cooldown_kind is not None:
                cooldown = owo_parsers.parse_cooldown(reply)
                if cooldown is not None:
                    seconds = cooldown.seconds
                    if seconds is None:
                        seconds = COMMAND_COOLDOWN_MINIMUMS[t.cooldown_kind]
                    self.hold_command(t.cooldown_kind, seconds)
            rlog.info("reply found for %s after %.1f s (%s)", name, waited, res.reply_how)
            return
        if self._halted():
            # stop / captcha hand-off while waiting: not an unanswered command
            self.replies_expected -= 1
            return
        res.answered = False
        self.unanswered += 1
        self.reply_timeouts += 1
        self._remember_timeout(res.message_id, name)
        seconds = "%g" % self.reply_timeout
        cli(t.comp).warn("send reply timeout (%ss) for %s (%d/%d)" % (seconds, name, self.unanswered, self.unanswered_limit))
        if self.on_reply_timeout is not None:
            try:
                self.on_reply_timeout(self.reply_timeouts)
            except Exception:
                log.exception("on_reply_timeout callback failed")
        if self.unanswered >= self.unanswered_limit:
            if self.on_no_reply is not None:
                try:
                    self.on_no_reply(self.unanswered)
                except Exception:
                    log.exception("on_no_reply callback failed")
                    self.pause_rejecting("no_reply")
            else:
                log.error("OwO did not answer %d commands in a row - sender paused", self.unanswered)
                self.pause_rejecting("no_reply")
        else:
            hold = self.rng.uniform(*self.no_reply_wait)
            self._hold_until = time.monotonic() + hold
            log.info("waiting %.0f s before the next command (no reply)", hold)

    def _remember_timeout(self, message_id, name):
        """p11: our command got no reply in time. A late reply to it is ignored by the ReplyWaiter (replies.own_reply_pred)."""
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return
        self.timed_out[mid] = name
        while len(self.timed_out) > LATE_REPLY_MEMORY:
            self.timed_out.popitem(last=False)

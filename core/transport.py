"""The ONE place that sends messages to Discord.

Every command (hunt, pray, daily, gems, text ...) is submitted as a ticket; a single worker thread takes the
ticket with the lowest priority number (FIFO inside a priority), waits the global gap, shows the typing
indicator, re-checks pause/stop and only then performs the HTTP call.

    sender = Sender(discord_client, channel_id, should_stop=bot.should_stop, min_gap=3.0,
                    jitter=(0.5, 2.5), typing=(1.5, 4.0), on_fatal=bot.request_stop)
    sender.start()
    ticket = sender.submit("owo hunt", PRIORITY["hunt"], tag="hunt")
    result = ticket.wait(60)          # SendResult(ok, status, message_id, sent_at_mono, sent_at_wall, error, ...)

Pause (`sender.pause("captcha")`) and stop wake every wait within 0.25 s; nothing is sent while paused.

p03 - strict reply gate (`attach_replies`): after every OwO command the worker waits until OwO's reply to that
command was seen (gateway event, edit, or one history read) BEFORE it may start the next queued command:

    send -> wait reply -> min gap + jitter -> next send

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
import random
import threading
import time
from collections import OrderedDict, deque

from core.log import get_logger, cli

log = get_logger("sender")
rlog = get_logger("replies")

PRIORITY = {
    "daily": 1,
    "hunt": 2, "battle": 2,
    "pray": 3,
    "gems": 4, "inv": 4, "cash": 4, "use": 4, "lb": 4, "lootbox": 4, "crate": 4, "bcrate": 4, "ws": 4, "buy": 4, "weapons": 4,
    "sell": 5,
    "exp": 6, "text": 6,
}
DEFAULT_PRIORITY = 5

NET_BACKOFF = (5, 10, 20)   # seconds between tries after a network error / 5xx
MAX_429_RETRIES = 3
MAX_RETRY_AFTER = 600.0
WAIT_STEP = 0.25

# Internal timing (p09: these were settings.json keys; the migration in data/config.py removes the old keys).
MIN_GAP_SECONDS = 3.0                  # the least time between two messages the bot sends
GAP_JITTER_SECONDS = (0.5, 2.5)        # random extra time on top of that gap
TYPING_SECONDS = (1.5, 4.0)            # how long "typing..." is shown before a message
REPLY_TIMEOUT_SECONDS = 10.0           # p11: default of settings.json reply_timeout_seconds (core/bot.py passes the setting)
NO_REPLY_WAIT_SECONDS = (20.0, 40.0)   # pause before the next command after an unanswered one
NO_REPLY_LIMIT = 3                     # unanswered commands in a row before the bot pauses itself
NO_REPLY_AUTO_RESUME_MINUTES = 0       # 0 = only Enter resumes after a no-reply pause (core/bot.py)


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


class SendResult:
    __slots__ = ("ok", "status", "message_id", "sent_at_mono", "sent_at_wall", "error", "queue_wait", "attempts", "stopped",
                 "reply", "answered", "reply_how", "reply_wait")

    def __init__(self, ok=False, status=None, message_id=None, sent_at_mono=None, sent_at_wall=None,
                 error=None, queue_wait=0.0, attempts=0, stopped=False):
        self.reply = None        # light message dict of OwO's reply (strict reply gate)
        self.answered = None     # True = reply matched, False = unanswered, None = no reply expected / not gated
        self.reply_how = None    # "event" | "edit" | "history"
        self.reply_wait = 0.0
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
    def __init__(self, client, channel, should_stop=None, min_gap=MIN_GAP_SECONDS, jitter=GAP_JITTER_SECONDS,
                 typing=TYPING_SECONDS, on_fatal=None, rng=None):
        self.client = client
        self.channel = str(channel)
        self.should_stop = should_stop or (lambda: False)
        self.min_gap = float(min_gap)
        self.jitter = (float(jitter[0]), float(jitter[1]))
        self.typing = (float(typing[0]), float(typing[1]))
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

        self._last_send_mono = 0.0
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
        self._gate_mono = 0.0          # when the last command settled (the gap is counted from here)
        self._hold_until = 0.0         # no send before this time (after an unanswered command)
        self._reject_reasons = set()   # pause reasons during which submit() fails at once (nothing may pile up)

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

    def _next_ticket(self):
        with self._cv:
            while True:
                if self._stopped:
                    return None
                if self._halted():
                    break
                if self._heap and not self._pause_reasons:
                    ticket = heapq.heappop(self._heap)[2]
                    if ticket.cancelled:
                        if ticket.tag is not None and self._tags.get(ticket.tag) is ticket:
                            del self._tags[ticket.tag]
                        ticket._finish(SendResult(ok=False, error="cancelled"))
                        continue
                    return ticket
                self._cv.wait(WAIT_STEP)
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
        gap = self.min_gap + self.rng.uniform(*self.jitter)
        typing_delay = self.rng.uniform(*self.typing)
        typed = False
        net_tries = 0
        rl_tries = 0
        attempts = 0

        while True:
            # 1. global gap since the previous command settled (sent, and answered when a reply was expected);
            #    after an unanswered command also the no-reply hold
            ready_at = max(max(self._last_send_mono, self._gate_mono) + gap, self._hold_until)
            st = self._wait(max(0.0, ready_at - time.monotonic()))
            if st == "stopped":
                return self._fail(t, "stopped", stopped=True, attempts=attempts)
            if st == "paused":
                if not self._hold_while_paused():
                    return self._fail(t, "stopped", stopped=True, attempts=attempts)
                typed = False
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
                    typed = False
                    continue

            # 3. last check right before the HTTP call
            if self._halted():
                return self._fail(t, "stopped", stopped=True, attempts=attempts)
            if self._pause_reasons:
                if not self._hold_while_paused():
                    return self._fail(t, "stopped", stopped=True, attempts=attempts)
                typed = False
                continue

            # 4. the HTTP call
            attempts += 1
            err = None
            resp = None
            try:
                resp = self.client.sendMessage(t.channel, t.text)
            except Exception as exc:
                err = "%s: %s" % (type(exc).__name__, exc)

            status = getattr(resp, "status_code", None) if resp is not None else None

            if status is not None and 200 <= status < 300:
                return self._success(t, resp, status, attempts)

            if status == 429:
                rl_tries += 1
                retry_after = self._retry_after(resp)
                if rl_tries > MAX_429_RETRIES:
                    log.warning("send %r: still rate limited after %d retries - giving up", t.text, MAX_429_RETRIES)
                    return self._fail(t, "rate limited (HTTP 429)", status, attempts)
                log.warning("send %r: rate limited (HTTP 429), waiting %.1f s (retry %d/%d)",
                            t.text, retry_after, rl_tries, MAX_429_RETRIES)
                if self._wait_or_fail(t, retry_after, attempts):
                    typed = True
                    continue
                return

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
                if net_tries > len(NET_BACKOFF):
                    log.warning("send %r failed after %d tries (%s)", t.text, net_tries - 1, reason)
                    self.fail_streak += 1
                    return self._fail(t, reason, status, attempts)
                wait = NET_BACKOFF[net_tries - 1]
                log.warning("send %r failed (%s), retry in %d s (%d/%d)", t.text, reason, wait, net_tries, len(NET_BACKOFF))
                if self._wait_or_fail(t, wait, attempts):
                    typed = True
                    continue
                return

            # other client errors (400 ...): not worth retrying
            log.warning("send %r rejected: HTTP %s %s", t.text, status, self._body(resp))
            return self._fail(t, "HTTP %s" % status, status, attempts)

    def _wait_or_fail(self, t, seconds, attempts):
        """Interruptible wait between retries. True = continue the loop; False = ticket already failed."""
        st = self._wait(seconds)
        if st == "ok":
            return True
        if st == "paused":
            if self._hold_while_paused():
                return True
        self._fail(t, "stopped", stopped=True, attempts=attempts)
        return False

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
        if value is None:
            try:
                value = float(resp.headers.get("Retry-After"))
            except Exception:
                value = None
        if value is None or value < 0:
            value = 5.0
        return min(value, MAX_RETRY_AFTER)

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

    def _success(self, t, resp, status, attempts):
        message_id = None
        try:
            data = resp.json()
            if isinstance(data, dict):
                message_id = data.get("id")
        except Exception:
            pass
        now_m = time.monotonic()
        self._last_send_mono = now_m
        self.last_send_wall = time.time()
        self.fail_streak = 0
        with self._cv:
            self.counts[t.kind] = self.counts.get(t.kind, 0) + 1
            if message_id is not None:
                self.sent_ids.append(str(message_id))
        res = SendResult(ok=True, status=status, message_id=str(message_id) if message_id is not None else None,
                         sent_at_mono=now_m, sent_at_wall=self.last_send_wall, queue_wait=t.queue_wait, attempts=attempts)
        total = now_m - t.submitted
        t.queue_wait = res.queue_wait = total      # what the log shows: time between submit() and the HTTP call
        log.info("SENT %s (prio %s, waited %.1f s in queue)", t.label, t.priority, total)
        cli(t.comp).emit("sent", t.label, "queue %.1fs" % total, file_too=False)
        if self.on_sent:
            try:
                self.on_sent(t, res)
            except Exception:
                log.exception("on_sent callback failed")
        t._finish(res)
        self._await_reply(t, res)
        return res

    # ---- strict reply gate: the worker waits here until the command is settled --------------
    def _await_reply(self, t, res):
        if self.replies is None or not t.expects_reply or not res.message_id:
            self._gate_mono = time.monotonic()
            return
        self.replies_expected += 1
        t0 = time.monotonic()
        reply = None
        try:
            reply = self.replies.wait_own_reply(res.message_id, self.reply_timeout, t.channel)
        except Exception:
            log.exception("reply wait for %r failed", t.label)
        waited = time.monotonic() - t0
        res.reply_wait = waited
        self._gate_mono = time.monotonic()
        name = t.kind or t.tag or t.label      # p11: the short kind ("hunt", "cash") reads best in the warning
        if reply is not None:
            self.replies_matched += 1
            self.unanswered = 0
            res.reply = reply
            res.answered = True
            res.reply_how = reply.get("how", "event")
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

"""Event-based reply waiting (replaces polling the last N messages) and the reply side of the strict reply gate.

The gateway hook hands every MESSAGE_CREATE / MESSAGE_UPDATE of the two watched channels to `ReplyWaiter.feed()`.
Only messages written by the OwO bot are kept (ring buffer: last 50, at most 120 s old). A task then does

    reply = waiter.wait_reply(after_message_id, predicate, timeout)

and gets the first buffered or new OwO message with a snowflake id > after_message_id for which the predicate is
true. An edit of a message (MESSAGE_UPDATE) is offered again. After the timeout ONE history read
(`getMessages(channel, 15)`) is tried in case the gateway missed the message.

p03 - strict reply gate: `wait_own_reply()` is what the Sender calls after every OwO command. A reply counts when it
is from OwO, in the channel the command was sent to, newer than our message and `is_for_me` (our name in the text,
a mention, or a reference to one of our messages). The returned dict carries `how` = "event" | "edit" | "history".

p11: a reply that references one of our commands which already timed out (`timed_out`, filled by the Sender) is never a
reply to a later command: `own_reply_pred` skips it, and `feed()` logs it at DEBUG ("send late reply for <kind> (already timed out)").

Two OwO replies name nobody and reference nothing: "Your inventory is empty" and the rules card. `wait_own_reply()` takes
one as ours only when it came right after our command and no reply that names us arrives (see `_unaddressed_pred`).
"""
import re
import threading
import time
from collections import deque

from core import owo_parsers
from core.log import get_logger

log = get_logger("replies")

BUFFER_SIZE = 50
BUFFER_MAX_AGE = 120.0
FALLBACK_LIMIT = 15
UNADDRESSED_WINDOW_MS = 5000     # a reply that names nobody can be ours only this soon after our command
UNADDRESSED_GRACE = 3.0          # seconds a reply that names us may still replace an "inventory is empty" text

_ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")        # backslash before ASCII punctuation = markdown escape
_WRAPPERS = re.compile(r"\*\*|__|~~|\|\|")
_HEADER = re.compile(r"\s*\*\*[^|*\n]{0,60}\|\s*([^*\n]+?)\*\*")      # **<emoji> | NAME** at the start of an OwO reply
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")


def normalize(text):
    """The text as a reader sees it: escapes, markdown wrappers and zero-width chars removed, case folded."""
    text = _ZERO_WIDTH.sub("", text or "")
    text = _ESCAPED.sub(r"\1", text)
    text = _WRAPPERS.sub("", text)
    return text.casefold()


def name_in_text(text, name):
    """`name` appears in `text` (both normalised) and is not glued to a longer name."""
    needle = normalize(name)
    if not needle:
        return False
    pattern = r"(?<![\w])(?<!\w\.)" + re.escape(needle) + r"(?![\w])(?!\.\w)"
    return re.search(pattern, normalize(text)) is not None


def snowflake(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def components_text(components, _depth=0):
    """Text of the message components (text displays, also inside sections / containers), one per line.
    OwO sends some replies (inventory ...) as component text instead of `content`."""
    parts = []
    if _depth > 6:
        return ""
    for comp in components or []:
        if not isinstance(comp, dict):
            continue
        text = comp.get("content")
        if isinstance(text, str) and text:
            parts.append(text)
        for key in ("components", "children"):
            inner = comp.get(key)
            if isinstance(inner, list) and inner:
                more = components_text(inner, _depth + 1)
                if more:
                    parts.append(more)
        acc = comp.get("accessory")
        if isinstance(acc, dict):
            more = components_text([acc], _depth + 1)
            if more:
                parts.append(more)
    return "\n".join(parts)


def light(d, edited=False):
    """Light copy of a raw MESSAGE_CREATE/UPDATE payload (only what the tasks need)."""
    author = d.get("author") or {}
    ref = d.get("message_reference") or {}
    mentions = d.get("mentions") or []
    return {
        "id": snowflake(d.get("id")),
        "channel_id": str(d.get("channel_id") or ""),
        "content": d.get("content") or "",
        "embeds": d.get("embeds") or [],
        "components_text": components_text(d.get("components")),
        "components": d.get("components") or [],        # p04: raw Components V2 list (guild boss, owo_parsers)
        "flags": d.get("flags"),                        # p04: message flags, sent back with a button click
        "guild_id": str(d.get("guild_id")) if d.get("guild_id") else None,
        "mentions": [str(m.get("id")) for m in mentions if isinstance(m, dict)],
        "ref_id": snowflake(ref.get("message_id")) or None,
        "edited": bool(edited or d.get("edited_timestamp")),
        "author_id": str(author.get("id") or ""),
        "ver": 1,
        "ts": time.monotonic(),
    }


# ---- standard predicates -----------------------------------------------------------------
def contains_any(words):
    """Predicate: the (normalised) content contains one of the words."""
    needles = [normalize(w) for w in words]

    def pred(msg):
        text = normalize(msg.get("content", ""))
        return any(n in text for n in needles)
    pred.__name__ = "contains_any"
    return pred


def embed_title_contains(words):
    needles = [normalize(w) for w in words]

    def pred(msg):
        for emb in msg.get("embeds") or []:
            if not isinstance(emb, dict):
                continue
            title = normalize(str(emb.get("title") or ""))
            author = emb.get("author")
            if isinstance(author, dict):
                title += " " + normalize(str(author.get("name") or ""))
            if any(n in title for n in needles):
                return True
        return False
    pred.__name__ = "embed_title_contains"
    return pred


def all_of(*preds):
    def pred(msg):
        return all(p(msg) for p in preds)
    return pred


class ReplyWaiter:
    def __init__(self, owo_id, watch, client=None, default_channel=None, should_stop=None, sent_ids=None):
        self.owo_id = str(owo_id)
        self.watch = watch                  # ChannelWatch: is_watched()
        self.client = client                # discum client for the history fallback
        self.default_channel = str(default_channel) if default_channel is not None else None
        self.should_stop = should_stop or (lambda: False)
        self.sent_ids = sent_ids if sent_ids is not None else deque(maxlen=300)   # our own message ids (str)

        self.user_id = None
        self.names = set()                  # username, global name, server nick

        self._cond = threading.Condition()
        self._buf = deque()                 # light dicts, oldest first
        self.fed = 0                        # OwO messages accepted
        self.fallback_hits = 0
        self.timed_out = {}                 # p11: our message id (int) -> kind, for commands that timed out (the Sender fills it)
        self.listeners = []                 # callables(msg) run for every OwO message of a watched channel (cheap!)

    # ---- identity ----------------------------------------------------------------------
    def set_identity(self, user_id, names):
        self.user_id = str(user_id) if user_id else None
        self.names = {n for n in names if n}

    # ---- gateway side ------------------------------------------------------------------
    def attach(self, gateway):
        gateway.command(self.on_gateway)

    def on_gateway(self, resp):
        raw = getattr(resp, "raw", None)
        if not isinstance(raw, dict):
            return
        t = raw.get("t")
        if t == "MESSAGE_CREATE" or t == "MESSAGE_UPDATE":
            self.feed(t, raw.get("d"))

    def feed(self, event_type, d, force=False):
        """Cheap rejects first; nothing else is touched for messages that are not from OwO in a watched channel.
        p07: force=True skips the channel check (the boss answer of a channel we do not watch, see modules/boss.py)."""
        if not isinstance(d, dict):
            return False
        author = d.get("author")
        if not isinstance(author, dict):
            # partial MESSAGE_UPDATE (embed unfurl ...): only useful if we already hold the message
            return self._merge_update(d) if event_type == "MESSAGE_UPDATE" else False
        if str(author.get("id")) != self.owo_id:
            return False
        if not force and not self.watch.is_watched(d.get("channel_id")):
            return False
        msg = light(d, edited=(event_type == "MESSAGE_UPDATE"))
        late = self.timed_out.get(msg["ref_id"])          # p11: a reply to one of our commands that already timed out
        if late is not None:
            log.debug("send late reply for %s (already timed out)", late)
        with self._cond:
            self.fed += 1
            if event_type == "MESSAGE_UPDATE":
                for old in self._buf:
                    if old["id"] == msg["id"]:
                        msg["ver"] = old["ver"] + 1
                        self._buf.remove(old)
                        break
            self._buf.append(msg)
            self._prune_locked()
            self._cond.notify_all()
        for fn in self.listeners:
            try:
                fn(msg)
            except Exception:
                log.debug("reply listener raised", exc_info=True)
        return True

    def _merge_update(self, d):
        mid = snowflake(d.get("id"))
        with self._cond:
            for old in self._buf:
                if old["id"] == mid:
                    if "content" in d:
                        old["content"] = d.get("content") or ""
                    if "embeds" in d:
                        old["embeds"] = d.get("embeds") or []
                    if "components" in d:
                        old["components_text"] = components_text(d.get("components"))
                        old["components"] = d.get("components") or []
                    old["edited"] = True
                    old["ver"] += 1
                    self._cond.notify_all()
                    return True
        return False

    def _prune_locked(self):
        now = time.monotonic()
        while self._buf and (len(self._buf) > BUFFER_SIZE or now - self._buf[0]["ts"] > BUFFER_MAX_AGE):
            self._buf.popleft()

    # ---- predicates that need our identity --------------------------------------------------
    def is_for_me(self, msg):
        """The OwO message is about this account: it references one of our messages, mentions our id, or shows our name."""
        ref = msg.get("ref_id")
        if ref and str(ref) in self.sent_ids:
            return True
        uid = self.user_id
        if uid:
            if uid in (msg.get("mentions") or []):
                return True
            content = msg.get("content", "")
            if ("<@%s>" % uid) in content or ("<@!%s>" % uid) in content:
                return True
        content = msg.get("content", "")
        extra = msg.get("components_text") or ""
        if uid and extra and (("<@%s>" % uid) in extra or ("<@!%s>" % uid) in extra):
            return True
        # most replies start with the header `**<emoji> | NAME**`: when there is one, only the header decides
        # (so "You caught a cat" does not belong to an account called "cat", and another player's reply never matches)
        for text in (content, extra):
            m = _HEADER.match(text) if text else None
            if m:
                return any(name_in_text(m.group(1), name) for name in self.names)
        for name in self.names:
            if name_in_text(content, name) or (extra and name_in_text(extra, name)):
                return True
        for emb in msg.get("embeds") or []:
            if isinstance(emb, dict):
                author = emb.get("author")
                if isinstance(author, dict):
                    for name in self.names:
                        if name_in_text(str(author.get("name") or ""), name):
                            return True
        return False

    # ---- waiting ---------------------------------------------------------------------------
    def wait_reply(self, after_message_id, predicate, timeout, channel=None, fallback=True):
        """First OwO message with id > after_message_id for which predicate(msg) is true, or None after `timeout` s
        (plus one history read as a last resort unless fallback=False)."""
        after = snowflake(after_message_id)
        deadline = time.monotonic() + max(0.0, float(timeout))
        seen = {}
        with self._cond:
            while True:
                self._prune_locked()
                for msg in list(self._buf):
                    if msg["id"] <= after or seen.get(msg["id"]) == msg["ver"]:
                        continue
                    seen[msg["id"]] = msg["ver"]
                    if self._safe(predicate, msg):
                        found = dict(msg)
                        found["how"] = "edit" if msg.get("edited") else "event"
                        return found
                if self.should_stop():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(min(0.5, remaining))
        if not fallback:
            return None
        return self._history_fallback(after, predicate, channel)

    @staticmethod
    def _safe(predicate, msg):
        try:
            return bool(predicate(msg))
        except Exception:
            log.debug("reply predicate raised", exc_info=True)
            return False

    def _history_fallback(self, after, predicate, channel):
        if self.client is None or self.should_stop():
            return None
        channel = str(channel or self.default_channel or "")
        if not channel:
            return None
        try:
            resp = self.client.getMessages(channel, FALLBACK_LIMIT)
            if resp is None or getattr(resp, "status_code", 0) != 200:
                return None
            items = resp.json()
        except Exception:
            log.debug("history fallback failed", exc_info=True)
            return None
        if not isinstance(items, list):
            return None
        found = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            author = raw.get("author") or {}
            if str(author.get("id")) != self.owo_id:
                continue
            msg = light(raw)
            if msg["id"] > after:
                found.append(msg)
        for msg in sorted(found, key=lambda m: m["id"]):
            if self._safe(predicate, msg):
                self.fallback_hits += 1
                log.debug("history fallback found a reply (id %s) the gateway did not deliver", msg["id"])
                msg["how"] = "history"
                return msg
        return None

    # ---- strict reply gate (p03) -----------------------------------------------------------
    def own_reply_pred(self, channel=None, extra=None):
        """Predicate: an OwO message in `channel` that is for this account (and satisfies `extra` when given)."""
        channel = str(channel or self.default_channel or "")

        def pred(msg):
            if channel and msg.get("channel_id") and msg.get("channel_id") != channel:
                return False
            if msg.get("ref_id") in self.timed_out:      # p11: a late reply to a command that already timed out
                return False
            if not self.is_for_me(msg):
                return False
            return True if extra is None else bool(extra(msg))
        return pred

    def _unaddressed_pred(self, after_message_id, kind, channel=None):
        """Predicate: a reply that names nobody and may answer our command `after_message_id` of this kind."""
        channel = str(channel or self.default_channel or "")
        sent_ms = snowflake(after_message_id) >> 22

        def pred(msg):
            if msg.get("ref_id") or msg.get("mentions"):
                return False
            if channel and msg.get("channel_id") and msg.get("channel_id") != channel:
                return False
            if not 0 <= (msg["id"] >> 22) - sent_ms <= UNADDRESSED_WINDOW_MS:
                return False
            if owo_parsers.parse_rules_notice(msg):
                return True
            if kind != "inv":
                return False
            inv = owo_parsers.parse_inventory(msg)
            return inv is not None and inv.empty
        return pred

    def wait_own_reply(self, after_message_id, timeout, channel=None, fallback=True, kind=None):
        """OwO's reply to the command we sent as `after_message_id`: gateway event or edit first, then (after the
        timeout) the one history read. Returns the light dict (key `how`) or None = unanswered.

        A reply that names nobody could belong to another player of the channel, so a reply that names us wins: it may
        still come for UNADDRESSED_GRACE seconds, and for the whole timeout after a rules card (that one pauses the bot)."""
        own = self.own_reply_pred(channel)
        unaddressed = self._unaddressed_pred(after_message_id, kind, channel)
        deadline = time.monotonic() + max(0.0, float(timeout))
        reply = self.wait_reply(after_message_id, lambda m: own(m) or unaddressed(m), timeout, channel=channel, fallback=False)
        if reply is None:
            return self._history_fallback(snowflake(after_message_id), own, channel) if fallback else None
        if own(reply):
            return reply
        rules = owo_parsers.parse_rules_notice(reply)
        left = max(0.0, deadline - time.monotonic())
        better = self.wait_reply(after_message_id, own, left if rules else min(left, UNADDRESSED_GRACE),
                                 channel=channel, fallback=fallback and rules)
        if better is not None:
            return better
        return None if self.should_stop() else reply

    def send_and_wait(self, sender, text, prio, tag, predicate, timeout, comp=None, channel=None, send_timeout=120.0,
                      kind=None, label=None):
        """Submit -> wait until sent -> wait for the reply. Returns (SendResult, reply_or_None).

        With the strict reply gate (sender.gated) the Sender itself waits for OwO's reply; the reply it matched is
        returned. When `predicate` is given and that reply does not satisfy it (OwO edits some replies, or a late
        reply of an earlier command came first), the buffer is watched up to `timeout` s more for a reply that does;
        if none comes the first reply is returned so the caller can still read a cooldown / error text from it."""
        ticket = sender.submit(text, prio, tag=tag, comp=comp, channel=channel, kind=kind, label=label)
        if not getattr(sender, "gated", False) or not ticket.expects_reply:
            result = ticket.wait(send_timeout)
            if not result.ok:
                if not ticket.done():
                    ticket.cancel()
                return result, None
            if not result.message_id or predicate is None or not ticket.expects_reply:
                return result, None
            reply = self.wait_reply(result.message_id, predicate, timeout, channel=channel or ticket.channel)
            return result, reply

        result = ticket.wait_settled(send_timeout + sender.settle_margin())
        if not ticket.settled():
            ticket.cancel()
            return result, None
        if not result.ok or result.reply is None:
            return result, None
        reply = result.reply
        if owo_parsers.parse_rules_notice(reply):       # not an answer to the command; core/bot.py pauses and tells the owner
            result.ok = False
            result.error = "OwO rules not accepted"
            return result, None
        if predicate is None or self._safe(predicate, reply):
            return result, reply
        better = self.wait_reply(result.message_id, self.own_reply_pred(channel or ticket.channel, predicate),
                                 timeout, channel=channel or ticket.channel, fallback=False)
        return result, (better if better is not None else reply)

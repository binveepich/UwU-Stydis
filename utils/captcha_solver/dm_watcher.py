"""T3 truth tracking: after a SOLVED episode, wait for OwO's DM confirmation.

T2 (verify returned 200) decides failover; T3 is recorded asynchronously so the operator can
tell later whether the verify really solved the captcha (the verify body is not parsed yet, see
``verify.py``). The watcher never resumes/pauses farming and never retries a provider -- it only
sets ``CaptchaResult.t3_confirmed``.

Message source: the gateway-fed ``ReplyWaiter`` buffer (``bot.replies``), which already holds
OwO messages of the two watched channels (spam channel + OwO DM) with a ``time.monotonic()``
timestamp. One REST read of the DM channel is used as a safety net for gateway gaps.

The watermark is a Discord snowflake *message id*, not a wall-clock timestamp: the package never
uses wall-clock time.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from .base import CaptchaResult, CaptchaStatus, log_info, log_warn

POLL_INTERVAL = 5.0          # seconds between polls
HISTORY_POLLS = 6            # every Nth poll also reads the DM channel over REST
HISTORY_LIMIT = 50           # messages per REST read
MAX_BATCH = 50               # safety cap while enumerating the buffer

# Phase 6 / Q-DM-PRECEDENCE-SOURCE=(b): the three OwO phrases from Project A report §a.1.
# Precedence is success > failure > warning, decided per poll batch.
SUCCESS_PHRASE = "I have verified that you are human!"
FAILURE_PHRASES = ("Captchas failed to solve within 10 minutes",)
WARNING_PHRASES = ("Please make sure to solve captchas within 10 minutes",)


def classify_dm(content, success_phrase=None) -> Optional[str]:
    """``"success"`` / ``"failure"`` / ``"warning"`` / ``None`` for one OwO DM body.

    Success wins over failure, failure over warning (Q-DM-PRECEDENCE-SOURCE=b). The configured
    ``dm_confirmation.phrase`` is accepted in addition to the canonical success phrase.
    """
    text = str(content or "")
    successes = tuple(p for p in (success_phrase, SUCCESS_PHRASE) if p)
    if any(phrase in text for phrase in successes):
        return "success"
    if any(phrase in text for phrase in FAILURE_PHRASES):
        return "failure"
    if any(phrase in text for phrase in WARNING_PHRASES):
        return "warning"
    return None


def _clear_flag(bot) -> None:
    clear = getattr(bot, "clear_captcha_flag", None)
    if callable(clear):
        try:
            clear()
            return
        except Exception:
            pass
    try:
        setattr(bot, "captcha_flag", None)
    except Exception:
        pass


def _apply_stop_policy(bot, reason) -> None:
    helper = getattr(bot, "apply_captcha_stop_policy", None)
    if callable(helper):
        try:
            helper(reason)
            return
        except Exception:
            pass
    try:
        setattr(bot, "captcha_flag", str(reason))
    except Exception:
        pass


def _dm_channel(bot) -> Optional[str]:
    """The DM channel with OwO (from ChannelWatch, then from the READY handler's cache)."""
    dm = getattr(getattr(bot, "watch", None), "dm", None)
    if not dm:
        dm = getattr(getattr(bot, "config", None), "dmsID", None)
    return str(dm) if dm else None


def _owo_id(bot) -> str:
    return str(getattr(getattr(bot, "config", None), "OwOID", "") or "")


def _replies(bot):
    return getattr(bot, "replies", None)


def _iter_buffer(replies, predicate):
    """All buffered OwO messages matching ``predicate``, oldest first (public ReplyWaiter API)."""
    out: List[Dict[str, Any]] = []
    cursor = 0
    for _ in range(MAX_BATCH):
        msg = replies.wait_reply(cursor, predicate, 0.0, fallback=False)
        if msg is None:
            break
        out.append(msg)
        nxt = int(msg.get("id") or 0)
        if nxt <= cursor:                # defensive: never loop on a malformed id
            break
        cursor = nxt
    return out


def _buffer_messages(bot, watermark: int, since: float) -> List[Dict[str, Any]]:
    """OwO DM messages from the gateway buffer newer than ``watermark`` and not older than ``since``."""
    replies = _replies(bot)
    if replies is None:
        return []
    dm = _dm_channel(bot)

    def predicate(msg):
        if dm and str(msg.get("channel_id") or "") != dm:
            return False
        return float(msg.get("ts") or 0.0) >= since

    messages = [m for m in _iter_buffer(replies, predicate) if int(m.get("id") or 0) > watermark]
    messages.sort(key=lambda m: int(m.get("id") or 0))
    return messages


def _newest_dm_id_before(bot, since: float) -> int:
    """Highest OwO DM message id seen before ``since`` -- anchors the REST history read.

    0 means "no trustworthy high-water mark"; the watcher then uses the gateway buffer only, so
    an old confirmation message can never be mistaken for this episode's confirmation.
    """
    replies = _replies(bot)
    if replies is None:
        return 0
    dm = _dm_channel(bot)
    newest = 0
    for msg in _iter_buffer(replies, lambda m: True):
        if dm and str(msg.get("channel_id") or "") != dm:
            continue
        if float(msg.get("ts") or 0.0) < since:
            newest = max(newest, int(msg.get("id") or 0))
    return newest


async def _history_messages(bot, watermark: int) -> List[Dict[str, Any]]:
    """One REST read of the OwO DM channel; messages with id > ``watermark`` (gateway gap safety net)."""
    dm = _dm_channel(bot)
    client = getattr(bot, "discord_bot", None)
    if not dm or client is None:
        return []
    try:
        resp = await asyncio.to_thread(client.getMessages, dm, HISTORY_LIMIT)
    except Exception:
        return []
    if resp is None or getattr(resp, "status_code", 0) != 200:
        return []
    try:
        items = resp.json()
    except Exception:
        return []
    if not isinstance(items, list):
        return []

    owo = _owo_id(bot)
    out: List[Dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        author = raw.get("author") or {}
        if owo and str(author.get("id") or "") != owo:
            continue
        try:
            mid = int(raw.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if mid <= watermark:
            continue
        out.append({"id": mid, "channel_id": str(raw.get("channel_id") or dm or ""),
                    "content": raw.get("content") or ""})
    out.sort(key=lambda m: int(m.get("id") or 0))
    return out


async def fetch_owo_dm_history_since(bot, since: float, watermark: int = 0,
                                     full: bool = False) -> List[Dict[str, Any]]:
    """OwO DM messages that arrived after ``since`` (``time.monotonic()``) and are newer than
    ``watermark`` (message id). ``full=True`` adds one REST read of the DM channel.

    Returns a list of light message dicts (``id``/``channel_id``/``content``), oldest first.
    """
    watermark = int(watermark or 0)
    messages = _buffer_messages(bot, watermark, since)
    if full and watermark > 0:
        messages.extend(await _history_messages(bot, watermark))
    if len(messages) > 1:
        unique: Dict[int, Dict[str, Any]] = {}
        for msg in messages:
            unique[int(msg.get("id") or 0)] = msg
        messages = [unique[k] for k in sorted(unique)]
    return messages


async def watch_dm_confirmation(bot, result: CaptchaResult, cfg,
                                since: Optional[float] = None) -> CaptchaResult:
    """Wait up to ``cfg.dm_confirmation.watch_seconds`` for OwO's DM verdict.

    Phase 6 (G-19, Q-19=90 s): the window is the configured 90 s, polled every 5 s. Every OwO DM
    is classified as success / failure / warning with precedence success > failure > warning:

    * success -> clear the sticky flag, ``t3_confirmed=True``, ``t3_outcome="success"``
    * failure -> apply the stop policy once (pause + flag), keep watching (success can override)
    * warning -> log only, no state change
    * window elapsed -> ``t3_outcome`` reflects the strongest classification seen, otherwise the
      deadline task stays in charge (no state change here).

    ``since`` is the monotonic timestamp of the episode start (farming pause); messages older
    than it are ignored. Runs after farming has been resumed, so it never blocks the bot.
    """
    if result.status != CaptchaStatus.SOLVED:
        return result
    if not cfg.dm_confirmation.enabled:
        return result

    start = time.monotonic()
    limit = start + cfg.dm_confirmation.watch_seconds
    success_phrase = cfg.dm_confirmation.phrase
    poll_interval = POLL_INTERVAL
    since = start if since is None else since
    watermark = _newest_dm_id_before(bot, since)
    polls = 0
    outcome = None
    failure_applied = False

    log_info("[captcha] T3_watching provider=%s for %.0fs"
             % (result.provider, cfg.dm_confirmation.watch_seconds))

    while time.monotonic() < limit:
        should_stop = getattr(bot, "should_stop", None)
        if callable(should_stop) and should_stop():
            log_warn("[captcha] T3_watch_abandoned: bot is stopping")
            return result

        polls += 1
        try:
            msgs = await fetch_owo_dm_history_since(
                bot, since,
                watermark=watermark,
                full=(watermark > 0 and polls % HISTORY_POLLS == 0),
            )
        except Exception as e:
            log_warn("[captcha] dm_watcher fetch error: %s" % type(e).__name__)
            await asyncio.sleep(poll_interval)
            continue

        batch = []
        for m in msgs:
            mid = int(m.get("id") or 0)
            if mid > watermark:
                watermark = mid
            batch.append(classify_dm(m.get("content") or "", success_phrase))

        if "success" in batch:
            result.t3_confirmed = True
            result.t3_outcome = "success"
            _clear_flag(bot)
            log_info("[captcha] T3_confirmed after %.1fs" % (time.monotonic() - start))
            return result

        if "failure" in batch:
            outcome = "failure"
            if not failure_applied:
                failure_applied = True
                log_warn("[captcha] T3_failure: OwO reports the captcha was not solved in time")
                _apply_stop_policy(bot, "dm_failure")
        elif "warning" in batch and outcome is None:
            outcome = "warning"
            log_info("[captcha] T3_warning: OwO urges solving within 10 minutes (no state change)")

        await asyncio.sleep(poll_interval)

    result.t3_outcome = outcome
    if outcome is None:
        log_warn(
            "[captcha] T3_NOT_CONFIRMED provider=%s "
            "verify_200_but_no_dm_in_%.0fs "
            "— the verify call may have been rejected; check verify_body_probe"
            % (result.provider, cfg.dm_confirmation.watch_seconds))
    elif outcome == "failure":
        log_warn("[captcha] T3_outcome=failure: the deadline task remains in charge")
    elif outcome == "warning":
        log_info("[captcha] T3_outcome=warning: no state change")
    return result

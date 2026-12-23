# core/webhook.py - PATCH p05b (captcha events, data/captcha_result.json); PATCH p12 (more events, one URL, background sender)
"""Discord webhook notifications.

One URL for every event: `webhook.url` in settings.json (p12). Before p12 the captcha events read `captcha.webhook_url`
(and config/captcha.json), and the top-level `webhook.link` was never used; both are still read as fall-backs for the
captcha events. Each event type has its own switch in `webhook.events` (default: on).

    configure(config)                              main.py, once the config is loaded; every call reads the live config
    send_event(event, title, description, fields)  queue one embed; the webhook thread posts it (5 s timeout, no retry)
    flush(timeout)                                 wait (at most `timeout` s) until the queue is empty (exit path)
    send_captcha_webhook(event, data, ...)         the p05b captcha path, unchanged: synchronous, 10 s, on its own thread

send_event never waits for the network. Rate limit: one accepted webhook per RATE_SECONDS; the captcha, error and
start/stop events are never skipped; low_cowoncy is sent at most once per LOW_COWONCY_SECONDS. A failed POST is a
WARNING and is dropped (no retry). The URL is a secret: it is registered with core.log and redacted everywhere.
"""
import datetime
import json
import os
import queue
import threading
import time

import requests

from core.log import get_logger, register_secret, redact
from web.bot_state import format_delta

log = get_logger("webhook")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULT_PATH = os.path.join(BASE_DIR, "data", "captcha_result.json")
CAPTCHA_JSON = os.path.join(BASE_DIR, "config", "captcha.json")
TIMEOUT = 10                 # p05b: captcha notifications (synchronous, on the captcha thread)
POST_TIMEOUT = 5             # p12: every other event (the webhook thread)
RATE_SECONDS = 5.0           # p12: at most one accepted webhook per this many seconds
LOW_COWONCY_SECONDS = 1800   # p12: low_cowoncy at most once per 30 minutes
ERROR_SPIKE = 5              # p12: this many ERROR lines in the run -> one notification
ERROR_QUIET_SECONDS = 600    # p12: after this long without an error the next spike is reported again
FOOTER = "Stydis · discum 1.4.1-stydis"

ORANGE, GREEN, RED = 0xFF9900, 0x00CC00, 0xCC0000      # p05b captcha colours
EVENTS = ("captcha", "lootbox", "crate", "boss", "rare_gem", "low_cowoncy", "error", "start_stop")
# decimal values of the prompt's colour table (Discord takes decimal). Two hex notes of that table do not match its own
# decimals: boss 5814783 = #58B9FF (table: #58A6FF), rare_gem 10092543 = #99FFFF (table: #9A00FF). Decimals kept.
COLORS = {"captcha": 16711680, "error": 16711680, "low_cowoncy": 16776960, "boss": 5814783,
          "lootbox": 16766720, "crate": 16766720, "rare_gem": 10092543, "start_stop": 5635925}
EXEMPT_FROM_RATE = ("captcha", "error", "start_stop")
MIN_INTERVAL = {"low_cowoncy": LOW_COWONCY_SECONDS}

_clock = time.monotonic      # tests replace it (rate limit, intervals, error quiet period)
_lock = threading.Lock()
_result_lock = threading.Lock()   # only guards the captcha_result.json write (kept apart from the rate-limit lock)
_config = None               # the live Config (configure); read on every call, never copied
_last_accepted = None        # monotonic time of the last accepted webhook
_last_event = {}             # event -> monotonic time of its last accepted webhook
_queue = queue.Queue()
_worker = None
_errors = {"last": None, "sent": False}


# ---- configuration -------------------------------------------------------------------------------------------------
def configure(config):
    """Called by main.py once the config is loaded. Registers the URL as a secret and hooks the ERROR counter."""
    global _config
    _config = config
    url, _ = _settings()
    if url:
        register_secret(url)
    try:
        from core import log as core_log
        core_log.ERROR_HOOK = on_error
    except Exception:
        pass


def _settings():
    """(url, events) of the live config. Read on every call (hot reload friendly), never cached here."""
    cfg = _config
    if cfg is None:
        return "", {}
    try:
        url = cfg.get("webhook.url")
        events = cfg.get("webhook.events")
    except Exception:
        return "", {}
    url = url.strip() if isinstance(url, str) else ""
    return url, (events if isinstance(events, dict) else {})


def _events_from(config):
    if config is None:
        return _settings()[1]
    try:
        events = config.get("webhook.events")
    except Exception:
        return {}
    return events if isinstance(events, dict) else {}


def event_enabled(event, events=None):
    """True unless the switch is off: webhook.events.<event> = false (or "NO" / "OFF" / "0")."""
    if events is None:
        events = _settings()[1]
    value = events.get(event, True) if isinstance(events, dict) else True
    if value is False or (isinstance(value, str) and value.strip().upper() in ("NO", "FALSE", "OFF", "0")):
        return False
    return True


# ---- URL resolution (p05b captcha fall-backs kept) -----------------------------------------------------------------
def _from_webhook_block(config):
    try:
        value = config.get("webhook.url") if config is not None else None
    except Exception:
        return ""
    return value.strip() if isinstance(value, str) else ""


def _from_settings(config):
    try:
        block = config.get("captcha", {}) or {}
        value = block.get("webhook_url") if isinstance(block, dict) else None
    except Exception:
        return ""
    return value.strip() if isinstance(value, str) else ""


def _from_captcha_json(path=None):
    try:
        with open(path or CAPTCHA_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    for holder in (data, data.get("captcha")):
        if isinstance(holder, dict) and isinstance(holder.get("webhook_url"), str):
            if holder["webhook_url"].strip():
                return holder["webhook_url"].strip()
    return ""


def resolve_url(config=None, captcha_json_path=None):
    """webhook.url first (p12, the one URL of every event); then captcha.webhook_url (p05b) and config/captcha.json.
    "" when none of them has a URL."""
    url = _from_webhook_block(config)
    if url:
        return url
    url = _from_settings(config) if config is not None else ""
    return url or _from_captcha_json(captcha_json_path)


# ---- captcha events (p05b, unchanged apart from the switch and the URL order) --------------------------------------
def build_embed(event, data):
    name = (data or {}).get("account") or "?"
    if event == "captcha_detected":
        return {"title": "⚠️ Captcha detected", "description": "Account: %s, solving..." % name, "color": ORANGE}
    if event == "captcha_resolved":
        took = (data or {}).get("time_seconds")
        took_text = "%d" % round(took) if isinstance(took, (int, float)) else "?"
        return {"title": "✅ Captcha resolved",
                "description": "Account: %s, took %ss. Bot auto-resumed." % (name, took_text), "color": GREEN}
    if event == "captcha_failed":
        return {"title": "❌ Captcha failed", "description": "Account: %s. Manual intervention needed." % name,
                "color": RED}
    return None


def send_captcha_webhook(event, data=None, url=None, config=None):
    """POST one captcha embed (synchronous, 10 s). Returns True when sent. Never raises; safe from any thread.
    p12: nothing is sent when webhook.events.captcha is off."""
    try:
        if not event_enabled("captcha", _events_from(config)):
            return False
        url = url or resolve_url(config)
        if not url:
            return False
        embed = build_embed(event, data or {})
        if embed is None:
            log.warning("webhook: unknown event %r", event)
            return False
        register_secret(url)
        embed["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        resp = requests.post(url, json={"embeds": [embed]}, timeout=TIMEOUT)
        status = getattr(resp, "status_code", 204)
        if isinstance(status, int) and status >= 400:
            log.warning("webhook failed: HTTP %s", status)
            return False
        return True
    except Exception as exc:
        log.warning("webhook failed: %s", redact("%s: %s" % (type(exc).__name__, exc)))
        return False


def write_result(status, elapsed=None, path=None, episode_id=None, captcha_flag=None):
    """data/captcha_result.json: {"status", "timestamp", "elapsed_seconds", "episode_id", "captcha_flag"}.

    Phase 5: ``episode_id`` is additive. Phase 6: ``captcha_flag`` (Q-FLAG-REPRESENTATION=a) is the
    sticky operator marker, null when no episode needs attention. Existing consumers that read
    ``status`` / ``elapsed_seconds`` are unaffected. False (and a WARNING) on error.
    """
    try:
        path = path or RESULT_PATH
        os.makedirs(os.path.dirname(path), exist_ok=True)
        body = {"status": status,
                "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "elapsed_seconds": int(round(elapsed)) if isinstance(elapsed, (int, float)) else None,
                "episode_id": episode_id,
                "captcha_flag": captcha_flag}
        # unique temp name per process + thread, and one lock around replace: two captcha threads never clobber each other's file
        tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
        try:
            with _result_lock:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(body, f, ensure_ascii=False)
                os.replace(tmp, path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception as exc:
        log.warning("could not write captcha_result.json (%s)", type(exc).__name__)
        return False


def account_name(bot):
    try:
        info = bot.get_user_info() or {}
        return info.get("username") or (getattr(bot, "user", None) or {}).get("username") or "?"
    except Exception:
        return "?"


def notify_captcha(bot, event, elapsed=None, status=None):
    """What events.py runs on a daemon thread: result file (resolved / failed) + webhook.

    Phase 5: the episode id (set by ``run_failover`` on the bot) travels with both outputs so a
    webhook notification, the result file and the block/trace files can be correlated.
    Phase 6 (Q-WEBHOOK-TIMEOUT=a): ``status="timeout"`` marks a deadline expiry on the same entry
    point; ``captcha_flag`` (Q-FLAG-REPRESENTATION=a) travels with it.
    """
    try:
        episode_id = getattr(bot, "captcha_last_episode_id", None)
        captcha_flag = getattr(bot, "captcha_flag", None)
        data = {"account": account_name(bot)}
        if episode_id:
            data["episode_id"] = episode_id
        if captcha_flag:
            data["captcha_flag"] = captcha_flag
        if status:
            data["status"] = status
        if event == "captcha_resolved":
            data["time_seconds"] = elapsed
            write_result("resolved", elapsed, episode_id=episode_id, captcha_flag=captcha_flag)
        elif event == "captcha_failed":
            write_result("failed", elapsed, episode_id=episode_id, captcha_flag=captcha_flag)
        elif status:
            write_result(status, elapsed, episode_id=episode_id, captcha_flag=captcha_flag)
        send_captcha_webhook(event, data, config=getattr(bot, "config", None))
    except Exception:
        log.exception("captcha notification failed")


# ---- p12: embeds for the other events ----------------------------------------------------------------------------------
def make_embed(event, title, description="", fields=None):
    """One Discord embed (p12): title, description, the event's colour, a UTC timestamp, the footer and the fields."""
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    embed = {"title": str(title)[:256], "description": str(description)[:2000], "color": COLORS.get(event, 0),
             "timestamp": stamp, "footer": {"text": FOOTER}}
    if fields:
        embed["fields"] = [{"name": str(n)[:256] or "-", "value": str(v)[:1024] or "-", "inline": True} for n, v in fields]
    return embed


def box_message(kind, what, found=""):
    """(event, title, description, fields) of one opened box (modules/gems.py). kind "crate" = a crate, anything else is
    a lootbox. The description is OwO's own words after "and finds" (owo_parsers.BoxResult.found). Rarity and the
    cowoncy gained are not shown: OwO's reply text for them was never seen (UNVERIFIED)."""
    if kind == "crate":
        return "crate", "📦 Crate Opened", found or ("%s opened" % what), [("Opened", what)]
    return "lootbox", "🎁 Lootbox Opened", found or ("%s opened" % what), [("Opened", what)]


def boss_joined_message():
    """A guild boss was joined (modules/boss.py). The fight result is not read by the bot (won / lost text not known)."""
    return "boss", "⚔️ Boss Fight", "Joined the guild boss (the fight result is not read by the bot)", []


def gem_depleted_message(kind_label):
    """A gem that was active in the last hunt reply is gone from the next one: used up (modules/gems.py on_hunt).
    TODO — needs real sample to identify rare gems: the gem id of an active gem is not tracked."""
    return "rare_gem", "💎 Gem Depleted", "Gem %s has been used up" % kind_label, [("Kind", kind_label)]


def low_cowoncy_message(balance, start=None, delta=None):
    fields = []
    if start is not None:
        fields.append(("Started with", format(int(start), ",")))
    if delta is not None:
        fields.append(("Δ", format_delta(delta)))
    return "low_cowoncy", "⚠️ Low Cowoncy", "Balance: %s cowoncy" % format(int(balance), ","), fields


def start_message(channel, dashboard_url=None, autostop=None):
    fields = [("Channel", str(channel or "-")), ("Dashboard", dashboard_url or "-"), ("AutoStop", autostop or "off")]
    return "start_stop", "🟢 Bot Started", "Farming started", fields


def stop_message(reason, uptime, hunts, cowoncy=None, delta=None):
    if cowoncy is None:
        balance = "-"
    else:
        balance = "%s (Δ %s)" % (format(int(cowoncy), ","), format_delta(delta) if delta is not None else "-")
    fields = [("Uptime", str(uptime)), ("Hunts", str(hunts)), ("Cowoncy", balance)]
    return "start_stop", "🔴 Bot Stopped", "Reason: %s" % reason, fields


# ---- p12: sending -------------------------------------------------------------------------------------------------------
def send_event(event, title, description="", fields=None):
    """Queue one embed for `event`. True = queued. False = skipped (no URL, switched off, rate limit, interval).
    Never raises and never waits for the network: the POST happens on the webhook thread."""
    global _last_accepted
    try:
        if event not in EVENTS:
            log.warning("webhook: unknown event %r", event)
            return False
        url, events = _settings()
        if not url or not event_enabled(event, events):
            return False
        register_secret(url)
        now = _clock()
        with _lock:
            interval = MIN_INTERVAL.get(event)
            last = _last_event.get(event)
            if interval and last is not None and now - last < interval:
                log.debug("webhook %s sent less than %d min ago, skipping", event, interval // 60)
                return False
            if event not in EXEMPT_FROM_RATE and _last_accepted is not None and now - _last_accepted < RATE_SECONDS:
                log.debug("webhook rate-limited, skipping %s", event)
                return False
            _last_accepted = now
            _last_event[event] = now
        clean = [(redact(str(n)), redact(str(v))) for n, v in (fields or [])]
        payload = {"embeds": [make_embed(event, redact(str(title)), redact(str(description)), clean)]}
        _ensure_worker()
        _queue.put((event, url, payload))
        return True
    except Exception as exc:
        log.warning("webhook failed: %s", redact("%s: %s" % (type(exc).__name__, exc)))
        return False


def _ensure_worker():
    global _worker
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="webhook", daemon=True)
            _worker.start()


def _run():
    while True:
        event, url, payload = _queue.get()
        try:
            resp = requests.post(url, json=payload, timeout=POST_TIMEOUT)
            status = getattr(resp, "status_code", 204)
            if isinstance(status, int) and status >= 400:
                log.warning("webhook failed: HTTP %s (%s)", status, event)
            else:
                log.info("webhook sent: %s", event)
        except Exception as exc:
            log.warning("webhook failed: %s", redact("%s: %s" % (type(exc).__name__, exc)))
        finally:
            _queue.task_done()


def flush(timeout=5.0):
    """Wait at most `timeout` seconds until every queued webhook was posted or has failed. True when nothing is left."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while _queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.05)
    return _queue.unfinished_tasks == 0


def on_error(count, message=""):
    """Called by core.log for every ERROR line (count = the run's error count). One notification when the count reaches
    ERROR_SPIKE; the flag is reset after ERROR_QUIET_SECONDS without an error, so a later spike is reported again."""
    now = _clock()
    with _lock:
        last = _errors["last"]
        if last is not None and now - last >= ERROR_QUIET_SECONDS:
            _errors["sent"] = False
        _errors["last"] = now
        due = count >= ERROR_SPIKE and not _errors["sent"]
        if due:
            _errors["sent"] = True
    if due:
        send_event("error", "🚨 Error Spike", "%d errors in this run" % count, [("Last error", str(message or "?")[:200])])

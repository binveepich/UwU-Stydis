# modules/guild_boss.py - PATCH p07: guild boss fight
"""Guild boss helpers used by modules/boss.py (BossModule), which owns the flow: detect -> roll -> wait -> click -> read.

OwO announces a guild boss as a Components V2 message in ANY channel of the guild (not only the spam channel):
  * a section whose text says "runs away" and whose accessory is the button custom_id "guildboss_fight";
  * a media gallery item whose url contains "reward"; its `placeholder` is the battle id.
The button is pressed with a REST interaction (type 3, the OwO bot id as application id, the message id and flags,
the gateway session id). Only HTTP 204 is checked; the fight result is not parsed (same as OwO-Dusk).

Everything here is a plain function: no network except `press_button`, which calls the discum client's `click`.
No function raises. Nothing logs a token, a header or a response body.
"""
import random

from core import components_v2 as C
from core.log import get_logger, cli
from data.config import NEW_KEY_DEFAULTS

log = get_logger("boss")
ui = cli("boss")

OWO_ID = "408785106942164992"
RUNS_AWAY = "runs away"
BUTTON_ID = "guildboss_fight"
ALREADY_JOINED_TEXT = "are you sure you want to use another boss ticket?"
NO_TICKETS_TEXT = "you don't have any boss tickets!"

_warned_types = False        # the raw-type warning is logged once per run


def _norm(text):
    """Lower case, typographic apostrophes folded, so "don’t" matches "don't"."""
    return str(text or "").replace("’", "'").replace("‘", "'").casefold()


def _author_id(raw):
    author = raw.get("author")
    if isinstance(author, dict):
        return str(author.get("id") or "")
    return str(raw.get("author_id") or "")


def _looks_like_boss(components):
    """Text or a button id that mentions the boss, whatever the component types are (diagnostics only)."""
    for text in C.all_texts(components):
        if RUNS_AWAY in _norm(text):
            return True
    return any(isinstance(c.get("custom_id"), str) and BUTTON_ID in c["custom_id"] for c in C.walk(components))


def _warn_types_once(components, why):
    global _warned_types
    types = C.type_numbers(components)
    log.debug("guild boss check: %s (component types %s)", why, types)
    if _warned_types:
        return
    _warned_types = True
    unknown = C.unknown_types(components)
    log.warning("guild boss message %s; component type numbers in it: %s%s. Expected section=%d text_display=%d "
                "media_gallery=%d button=%d (core/components_v2.py) - correct them if OwO uses others",
                why, types, " (unknown: %s)" % unknown if unknown else "",
                C.SECTION, C.TEXT_DISPLAY, C.MEDIA_GALLERY, C.BUTTON)


def detect_guild_boss(raw_message, owo_id=OWO_ID):
    """The guild boss in a raw MESSAGE_CREATE payload `d` (or the light message dict of core/replies), else None.

    Cheap order: author id first, then `components`, only then the parser. The result is
    {"battle_id", "button", "custom_id", "channel_id", "message_id", "guild_id", "flags", "author_id"}."""
    try:
        if not isinstance(raw_message, dict):
            return None
        author = _author_id(raw_message)
        if author != str(owo_id):
            return None
        components = raw_message.get("components")
        if not isinstance(components, list) or not components:
            return None
        button = None
        for section in C.find_sections(components):
            if RUNS_AWAY not in _norm(C.get_section_text(section)):
                continue
            acc = C.get_section_button(section)
            if isinstance(acc, dict) and acc.get("custom_id") == BUTTON_ID and not acc.get("disabled"):
                button = acc
                break
        battle_id = C.get_battle_id(components)
        if button is None or not battle_id:
            if _looks_like_boss(components):
                _warn_types_once(components, "looks like a guild boss but was not recognised "
                                 "(button %s, battle id %s)" % ("found" if button else "missing",
                                                                "found" if battle_id else "missing"))
            return None
        if C.unknown_types(components):
            _warn_types_once(components, "was recognised but has unexpected component types")
        guild = raw_message.get("guild_id")
        return {
            "battle_id": battle_id,
            "button": button,
            "custom_id": BUTTON_ID,
            "channel_id": str(raw_message.get("channel_id") or ""),
            "message_id": str(raw_message.get("id") or ""),
            "guild_id": str(guild) if guild else None,
            "flags": raw_message.get("flags") or 0,
            "author_id": author,
        }
    except Exception:
        log.exception("guild boss detection failed")
        return None


def should_join(config, battle_id, joined_ids, rng=random.random):
    """Joins this boss? `boss` must be on, the battle must be new, and a roll (0-100 %) must succeed.
    A config without boss_join_chance_percent counts as the default in NEW_KEY_DEFAULTS (only old test objects lack it; Config always has it)."""
    try:
        if not getattr(config, "boss_enabled", True):
            return False
        if battle_id in joined_ids:
            return False
        chance = float(getattr(config, "boss_join_chance_percent", NEW_KEY_DEFAULTS["boss_join_chance_percent"]))
        if chance <= 0:
            return False
        if chance >= 100:
            return True
        return rng() * 100.0 < chance
    except Exception:
        log.exception("should_join failed")
        return False


def press_button(client, info, session_id=None):
    """POST the component interaction (discum Client.click: type 3, nonce, ids, flags, session id).
    Returns the HTTP status, or None when Discord gave no answer. Never raises, never logs the token."""
    try:
        sid = session_id or getattr(getattr(client, "gateway", None), "session_id", None) or "random"
        resp = client.click(
            OWO_ID, info.get("channel_id"), str(info.get("message_id")), info.get("flags") or 0,
            info.get("guild_id"), nonce="calculate",
            data={"component_type": C.BUTTON, "custom_id": info.get("custom_id") or BUTTON_ID},
            sessionID=sid)
        return getattr(resp, "status_code", None) if resp is not None else None
    except Exception as exc:
        # the class name only: a message could carry the request url or headers
        log.warning("guild boss click raised %s", type(exc).__name__)
        return None


def click_fight_button(client, info, session_id=None):
    """Presses "Fight!". True on HTTP 204, False (and a WARNING with the status only) otherwise."""
    status = press_button(client, info, session_id)
    if status == 204:
        return True
    ui.warn("guild boss click failed (%s)" % ("HTTP %s" % status if status is not None else "no answer"))
    return False


def handle_post_click_message(raw_message):
    """OwO's answer after a click: "already_joined", "no_tickets" or None. Reads the text displays, the plain
    `content` and (for a light dict) `components_text`."""
    try:
        if not isinstance(raw_message, dict):
            return None
        texts = list(C.find_text_displays(raw_message.get("components")))
        texts.append(str(raw_message.get("content") or ""))
        texts.append(str(raw_message.get("components_text") or ""))
        blob = _norm("\n".join(texts))
        if NO_TICKETS_TEXT in blob:
            return "no_tickets"
        if ALREADY_JOINED_TEXT in blob:
            return "already_joined"
    except Exception:
        log.exception("post-click parse failed")
    return None


def where(bot, guild_id, channel_id):
    """("guild name", "#channel-name") from the gateway data, falling back to the ids. Never raises."""
    guild_name, channel_name = None, None
    try:
        session = bot.discord_bot.gateway.session
        guild = (session.guilds or {}).get(str(guild_id)) if guild_id else None
        if isinstance(guild, dict):
            guild_name = guild.get("name") or (guild.get("properties") or {}).get("name")
            chan = (guild.get("channels") or {}).get(str(channel_id))
            if isinstance(chan, dict):
                channel_name = chan.get("name")
    except Exception:
        pass
    return (guild_name or (str(guild_id) if guild_id else "dm"),
            "#" + channel_name if channel_name else "#" + str(channel_id))

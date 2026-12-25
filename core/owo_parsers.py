"""Pure parsers for the OwO bot's replies. No I/O, no state.

Every function takes the light message dict of `core/replies.light()` (keys used here: `content`, `embeds`,
`components_text`) and returns a small dataclass, or None when the message is not that kind of reply.

Where the texts come from:
  * `# from OwO-Dusk <file:line>`  - the owner's working project (it runs against today's OwO)
  * `# real sample 2026-11-12`     - raw messages of the owner's real run
  * `# old code`                   - strings this project already used before p03 (not confirmed by Dusk)
  * block UNVERIFIED               - texts found in neither; they only add detail to a console line. A reply that no
                                     parser understands is written to the run's log file (logs/bot_*.log) by the caller, so the next real run
                                     delivers the samples.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple


# =============================================================================================
# constants
# =============================================================================================
# ---- hunt -----------------------------------------------------------------------------------
HUNT_REPLY_WORDS = ("you found:", "caught")            # from OwO-Dusk core/cogs/hunt.py:180-181 (lower-cased content)
HUNT_GEMS_PHRASE = "hunt is empowered by"              # from OwO-Dusk core/cogs/gems.py:513
HUNT_NO_GEMS_RE = re.compile(r"spent\s+5\s+<:cowoncy:\d+>\s+and caught a", re.IGNORECASE)   # real sample 2026-11-12
HUNT_FOUND_PHRASE = "you found:"                       # from OwO-Dusk core/cogs/hunt.py:180
HUNT_XP_RE = re.compile(r"gained \*\*([\d,]+)\s*xp\*\*", re.IGNORECASE)                     # real sample 2026-11-12
# emoji tokens of the animal line                       # from OwO-Dusk core/cogs/hunt.py:33-35 (+ static custom emoji)
EMOJI_TOKEN_RE = re.compile(
    r"<a?:[a-zA-Z0-9_]+:[0-9]+>|:[a-zA-Z0-9_]+:|[\U0001F300-\U0001F6FF\U0001F700-\U0001F77F\U0001F900-\U0001FAFF]")

# active gems in the hunt reply: custom emoji `<tier letter><name>` + `[remaining/max]`
GEM_EMOJI_RE = re.compile(r"<a?:([curemlf])(gem(\d)|star):\d+>(?:\s*`\[(\d+)\s*/\s*(\d+)\]`)?")  # real sample 2026-11-12
# key used in HuntResult.gems for each kind (the digit of `gem<digit>`; the special gem has no digit)
GEM_TYPE_KEYS = {"hunt": 1, "empower": 3, "lucky": 4, "special": "star"}
GEM_KIND_OF_KEY = {v: k for k, v in GEM_TYPE_KEYS.items()}

# inventory ids, per tier (common -> fabled)             # from OwO-Dusk core/cogs/gems.py:33-41
GEM_IDS = {
    "hunt":    ("051", "052", "053", "054", "055", "056", "057"),
    "empower": ("065", "066", "067", "068", "069", "070", "071"),
    "lucky":   ("072", "073", "074", "075", "076", "077", "078"),
    "special": ("079", "080", "081", "082", "083", "084", "085"),
}
SPECIAL_GEM_IDS = frozenset(GEM_IDS["special"])        # from OwO-Dusk core/cogs/gems.py:52

HUNT_FOUND_LOOTBOX = ("** You received a **lootbox**!", "You found a **lootbox**!")              # from OwO-Dusk core/cogs/others.py:171-172
HUNT_FOUND_CRATE = ("** You received a **weapon crate**!", "You found a **weapon crate**!")      # from OwO-Dusk core/cogs/others.py:154-155

# ---- battle ---------------------------------------------------------------------------------
BATTLE_AUTHOR_PHRASE = "goes into battle!"             # from OwO-Dusk core/cogs/battle.py:87-89 (embed author name)
BATTLE_NO_TEAM_PHRASE = "you do not have an active battle team"      # real farm logs 2026-12 (lower-cased)
BATTLE_STREAK_LOST = "streak ended at"                 # from OwO-Dusk core/cogs/battle.py:110 (embed footer)

# ---- daily ----------------------------------------------------------------------------------
DAILY_CLAIMED_RE = re.compile(r"Here is your daily \*\*<:cowoncy:\d+>")                     # from OwO-Dusk core/cogs/daily.py:132
DAILY_CASH_RE = re.compile(r"Here is your daily \*\*<:cowoncy:\d+> ([\d,]+)")               # from OwO-Dusk core/cogs/daily.py:136
DAILY_WAIT_WORDS = ("Nu!", "You need to wait")         # from OwO-Dusk core/cogs/daily.py:148
DURATION_RE = re.compile(                              # from OwO-Dusk core/cogs/daily.py:23-26
    r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])", re.IGNORECASE)
CLOCK_RE = re.compile(r"(?<!\d)(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?(?!\d)")                   # from OwO-Dusk core/cogs/daily.py:47
DAILY_OLD_WORDS = ("your next daily",)                 # old code (modules/daily.py before p03), lower-cased
MAX_WAIT_SECONDS = 72 * 3600

# ---- sell -----------------------------------------------------------------------------------
SELL_TOTAL_PHRASE = "for a total of **<:cowoncy:"      # from OwO-Dusk core/cogs/sell.py:146 (lower-cased content)
SELL_TOTAL_RE = re.compile(r"for a total of \*\*<:cowoncy:\d+> ([\d,]+)", re.IGNORECASE)    # from OwO-Dusk core/cogs/sell.py:156
SELL_NOTHING_PHRASE = "you don't have enough animals! >:c"                                 # from OwO-Dusk core/cogs/sell.py:174 (lower-cased)

# ---- inventory ------------------------------------------------------------------------------
INVENTORY_PHRASE = "'s Inventory"                      # from OwO-Dusk core/cogs/gems.py:134-135
INVENTORY_ITEM_RE = re.compile(r"`(\d+)`[^`\n]*?([⁰¹²³⁴⁵⁶⁷⁸⁹]+)")                          # from OwO-Dusk core/cogs/gems.py:96
INVENTORY_EMPTY_PHRASE = "your inventory is empty"     # real farm logs 2026-12 (lower-cased; OwO names nobody in it)
_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")                                    # from OwO-Dusk core/cogs/gems.py:64-78
OLD_LUCKY_BOX = ("028", "owo use 28")                  # old code (modules/gems.py before p03); not in OwO-Dusk

# ---- gem use --------------------------------------------------------------------------------
GEM_USED_WORDS = ("used", "activated", "equipped")     # from OwO-Dusk core/cogs/gems.py:509-511 (with "gem", lower-cased)
GEM_SPECIAL_REFUSED = "you already have an active special gem"                             # from OwO-Dusk core/cogs/gems.py:523
GEM_REFUSED_OLD = ("you do not own this gem", "already have an active")                    # old code (modules/gems.py), lower-cased

# ---- lootbox / crate opened -----------------------------------------------------------------
BOX_OPEN_EMOJI = "<a:boxopen:"                         # from OwO-Dusk core/cogs/others.py:193, gems.py:506
BOX_FINDS = "and finds"                                # from OwO-Dusk core/cogs/others.py:193-198
BOX_OPENS = "opens a "                                 # from OwO-Dusk core/cogs/gems.py:506

# ---- weapons (owo ws / owo buy 100) ---------------------------------------------------------
WS_PHRASE = "Weapon Shards"                            # old code (modules/weapons.py), NOT FOUND in OwO-Dusk
WS_ZERO_PHRASE = "currently have 0 Weapon Shards"      # old code
WS_NUMBER_RE = re.compile(r"[\d,]*\d")
BUY_OLD_WORDS = ("purchased a", "Weapon Crate")        # old code
BUY_DUSK_PHRASE = "**, you bought a "                  # from OwO-Dusk core/cogs/shop.py:90

# ---- rules card -----------------------------------------------------------------------------
# Sent instead of the answer until the account accepts OwO's rules; it names nobody.
RULES_PHRASE = "you must accept these rules to use the bot"                                # real farm logs 2026-12 (lower-cased)

# ---- cowoncy / event ------------------------------------------------------------------------
CASH_PHRASE = "you currently have **__"                # from OwO-Dusk core/cogs/others.py:136
CASH_RE = re.compile(r"(\d+(?:,\d{3})*)(?= cowoncy)")                                  # from OwO-Dusk core/cogs/others.py:141

# ---- guild boss (modules/boss.py) ------------------------------------------------------------
# All from OwO-Dusk core/cogs/boss.py, except the type numbers (core/components/components.py:29-46, Discord API)
CT_ACTION_ROW, CT_BUTTON, CT_SECTION, CT_TEXT_DISPLAY = 1, 2, 9, 10           # components.py:31-41
CT_THUMBNAIL, CT_MEDIA_GALLERY, CT_CONTAINER = 11, 12, 17                      # components.py:42-46
# NOT FOUND in OwO-Dusk and in the real log: the text of a won / lost boss fight (and its cowoncy reward)

# ---- UNVERIFIED: in neither OwO-Dusk nor the real log (need a real sample) ---------------------
# OwO-Dusk only names the message ("slow down", core/cogs/commands.py:138, cookie.py:80), it never parses it.
UNVERIFIED_COOLDOWN_WORDS = ("slow down",)
UNVERIFIED_TIMESTAMP_RE = re.compile(r"<t:(\d{9,11})(?::[a-zA-Z])?>")
UNVERIFIED_LOW_COWONCY = ("don't have enough cowoncy", "do not have enough cowoncy")
UNVERIFIED_PRAY_WORDS = ("prays", "puts a curse")
UNVERIFIED_LUCK_RE = re.compile(r"\*\*(-?[\d,]+)\*\*\s*luck point", re.IGNORECASE)
UNVERIFIED_BATTLE_WON = "you won"
UNVERIFIED_BATTLE_LOST = "you lost"
UNVERIFIED_BATTLE_TIE = "tie"
UNVERIFIED_STREAK_RE = re.compile(r"streak:?\s*\**(\d+)", re.IGNORECASE)

_MARKUP_RE = re.compile(r"<[^>]*>")                    # custom emoji / mentions / timestamps (they contain long numbers)


# =============================================================================================
# helpers
# =============================================================================================
def content_of(msg):
    return (msg or {}).get("content") or ""


def text_of(msg):
    """Content followed by the text of the message components (OwO sends some replies as component text)."""
    msg = msg or {}
    extra = msg.get("components_text") or ""
    return (msg.get("content") or "") + ("\n" + extra if extra else "")


def embeds_of(msg):
    return [e for e in ((msg or {}).get("embeds") or []) if isinstance(e, dict)]


def embed_text(msg):
    """Title, description, author name, field names/values and footer of every embed, one per line."""
    parts = []
    for emb in embeds_of(msg):
        author = emb.get("author") if isinstance(emb.get("author"), dict) else {}
        footer = emb.get("footer") if isinstance(emb.get("footer"), dict) else {}
        parts += [author.get("name"), emb.get("title"), emb.get("description")]
        for f in emb.get("fields") or []:
            if isinstance(f, dict):
                parts += [f.get("name"), f.get("value")]
        parts.append(footer.get("text"))
    return "\n".join(str(p) for p in parts if p)


def all_text(msg):
    """Everything readable in the message: content, component text, embeds."""
    emb = embed_text(msg)
    return text_of(msg) + ("\n" + emb if emb else "")


def describe(msg, limit=300):
    """One line for the log: the readable text of a reply, whitespace collapsed."""
    return " ".join(all_text(msg).split())[:limit]


def to_int(text):
    try:
        return int(str(text).replace(",", ""))
    except (TypeError, ValueError):
        return None


def duration_seconds(text):
    """'5H 3M 20S', '2 hours 5 minutes', '1:05:00' -> seconds; None when the text has no time."""   # OwO-Dusk daily.py:29-53
    text = _MARKUP_RE.sub(" ", text or "")
    parts = list(DURATION_RE.finditer(text))
    if parts:
        total = 0.0
        for part in parts:
            amount = float(part.group(1))
            unit = part.group(2).lower()
            if unit.startswith("d"):
                total += amount * 86400
            elif unit.startswith("h"):
                total += amount * 3600
            elif unit.startswith("m"):
                total += amount * 60
            else:
                total += amount
        return total if 0 < total <= MAX_WAIT_SECONDS else None
    clock = CLOCK_RE.search(text)
    if clock:
        hours, minutes, seconds = clock.groups()
        total = int(hours) * 3600 + int(minutes) * 60 + (int(seconds) if seconds else 0)
        return float(total) if 0 < total <= MAX_WAIT_SECONDS else None
    return None


# =============================================================================================
# result types
# =============================================================================================
@dataclass
class HuntResult:
    form: str                                   # "gems" (hunt is empowered by ...) | "no_gems" (spent 5 cowoncy and caught a ...)
    animals: int = 0
    gems: Dict[object, Tuple[str, Optional[int], Optional[int]]] = field(default_factory=dict)
    xp: Optional[int] = None                    # {1: ("l", 26, 100), 3: (...), 4: (...), "star": (...)}
    found_lootbox: bool = False
    found_crate: bool = False

    def active_kinds(self):
        """Names of the gem kinds shown as active: 'hunt', 'empower', 'lucky', 'special'."""
        return {GEM_KIND_OF_KEY[k] for k in self.gems if k in GEM_KIND_OF_KEY}

    def gems_text(self):
        if not self.gems:
            return "no gems active"
        parts = []
        for key in sorted(self.gems, key=str):
            _, rem, mx = self.gems[key]
            parts.append("%s:%s/%s" % (key, rem, mx) if rem is not None else "%s:on" % key)
        return "gems " + " ".join(parts)


@dataclass
class BattleResult:
    outcome: str = "unknown"                    # "won" | "lost" | "tie" | "unknown"
    streak: Optional[int] = None
    footer: str = ""


@dataclass
class PrayResult:
    curse: bool = False
    luck: Optional[int] = None


@dataclass
class DailyResult:
    claimed: bool
    wait_seconds: Optional[float] = None
    cowoncy: Optional[int] = None


@dataclass
class SellResult:
    sold: bool
    cowoncy: Optional[int] = None
    nothing: bool = False


@dataclass
class InventoryResult:
    items: Dict[str, int] = field(default_factory=dict)      # "050" -> 3
    empty: bool = False                                      # OwO said "Your inventory is empty"

    def count(self, item_id):
        return int(self.items.get(item_id, 0))

    def gems(self, kind):
        """Ids of this kind that the inventory holds, lowest tier first."""
        return [gid for gid in GEM_IDS.get(kind, ()) if self.items.get(gid, 0) > 0]


@dataclass
class GemUseResult:
    status: str                                 # "ok" | "refused"
    special_refused: bool = False
    reason: str = ""


@dataclass
class BoxResult:
    kind: str                                   # "lootbox" | "fabled_lootbox" | "crate"
    opened: bool = False                        # True once the text shows what was found
    found: str = ""                             # p12: OwO's words after "and finds" (the item); "" when none


@dataclass
class WeaponShardsResult:
    shards: int


@dataclass
class WeaponBuyResult:
    bought: bool


@dataclass
class CooldownResult:
    seconds: Optional[float] = None             # None: OwO gave no time we could read


@dataclass
class CashResult:
    cowoncy: int


@dataclass
class BossEncounter:
    battle_id: str          # the placeholder of the reward picture = the battle id (boss.py:79-86)
    custom_id: str          # the button to press ("guildboss_fight")


# =============================================================================================
# parsers
# =============================================================================================
def parse_hunt(msg):
    content = content_of(msg)
    low = content.lower()
    has_gems = HUNT_GEMS_PHRASE in low                 # the header line alone is a hunt reply (real sample 2026-11-12)
    if not has_gems and not any(w in low for w in HUNT_REPLY_WORDS):
        return None
    if not has_gems and not HUNT_NO_GEMS_RE.search(content) and HUNT_FOUND_PHRASE not in low:
        return None                                    # "caught" in some other OwO text
    res = HuntResult(form="gems" if has_gems else "no_gems")
    lines = content.splitlines()
    if has_gems:
        header = next((ln for ln in lines if HUNT_GEMS_PHRASE in ln.lower()), "")
        for m in GEM_EMOJI_RE.finditer(header):
            letter, name, digit, rem, mx = m.groups()
            key = int(digit) if digit else "star"
            res.gems[key] = (letter, int(rem) if rem else None, int(mx) if mx else None)
    found = next((ln for ln in lines if HUNT_FOUND_PHRASE in ln.lower()), None)
    if found is not None:
        tail = found[found.lower().index(HUNT_FOUND_PHRASE) + len(HUNT_FOUND_PHRASE):]
        res.animals = len(EMOJI_TOKEN_RE.findall(tail))
    elif "caught" in low:
        res.animals = 1                                # without gems OwO catches exactly one animal
    xp = HUNT_XP_RE.search(content)
    if xp:
        res.xp = to_int(xp.group(1))
    res.found_lootbox = any(p in content for p in HUNT_FOUND_LOOTBOX)
    res.found_crate = any(p in content for p in HUNT_FOUND_CRATE)
    return res


def parse_battle(msg):
    for emb in embeds_of(msg):
        author = emb.get("author") if isinstance(emb.get("author"), dict) else {}
        name = str(author.get("name") or "")
        if BATTLE_AUTHOR_PHRASE not in name.lower():
            continue
        footer = emb.get("footer") if isinstance(emb.get("footer"), dict) else {}
        foot = str(footer.get("text") or "")
        whole = (foot + "\n" + str(emb.get("title") or "") + "\n" + str(emb.get("description") or "")).lower()
        res = BattleResult(footer=foot)
        if BATTLE_STREAK_LOST in whole or UNVERIFIED_BATTLE_LOST in whole:
            res.outcome = "lost"
        elif UNVERIFIED_BATTLE_WON in whole:
            res.outcome = "won"
        elif re.search(r"\b%s\b" % UNVERIFIED_BATTLE_TIE, whole):
            res.outcome = "tie"
        streak = UNVERIFIED_STREAK_RE.search(foot)
        if streak and res.outcome != "lost":
            res.streak = to_int(streak.group(1))
        return res
    return None


def parse_no_battle_team(msg):
    """OwO refused `owo battle`: the account has no active team."""
    return BATTLE_NO_TEAM_PHRASE in text_of(msg).lower()


def parse_rules_notice(msg):
    """OwO wants the account to accept its rules before it answers any command."""
    return RULES_PHRASE in text_of(msg).lower()


def parse_pray(msg):
    low = content_of(msg).lower()
    if not any(w in low for w in UNVERIFIED_PRAY_WORDS):
        return None
    luck = UNVERIFIED_LUCK_RE.search(content_of(msg))
    return PrayResult(curse="curse" in low, luck=to_int(luck.group(1)) if luck else None)


def parse_daily(msg):
    content = content_of(msg)
    low = content.lower()
    if DAILY_CLAIMED_RE.search(content):
        cash = DAILY_CASH_RE.search(content)
        return DailyResult(True, duration_seconds(content), to_int(cash.group(1)) if cash else None)
    if all(w in content for w in DAILY_WAIT_WORDS):
        return DailyResult(False, duration_seconds(content))
    if "Nu" in content and "daily" in low:                           # old code: "Nu" = not ready yet
        return DailyResult(False, duration_seconds(content))
    if any(w in low for w in DAILY_OLD_WORDS):
        return DailyResult(True, duration_seconds(content))
    return None


def parse_sell(msg):
    content = content_of(msg)
    low = content.lower()
    if SELL_TOTAL_PHRASE in low:
        m = SELL_TOTAL_RE.search(content)
        return SellResult(True, to_int(m.group(1)) if m else None)
    if SELL_NOTHING_PHRASE in low:
        return SellResult(False, nothing=True)
    return None


def parse_inventory(msg):
    text = all_text(msg)
    if text_of(msg).strip().lower().startswith(INVENTORY_EMPTY_PHRASE):
        return InventoryResult(empty=True)
    if INVENTORY_PHRASE not in text:
        return None
    res = InventoryResult()
    for item_id, small in INVENTORY_ITEM_RE.findall(text):
        count = to_int(small.translate(_SUPERSCRIPT))
        if count is not None:
            res.items[item_id] = count
    return res


def parse_gem_use(msg):
    low = text_of(msg).lower()
    if GEM_SPECIAL_REFUSED in low:
        return GemUseResult("refused", special_refused=True, reason="already have an active Special gem")
    for phrase in GEM_REFUSED_OLD:
        if phrase in low:
            return GemUseResult("refused", reason=phrase)
    if "gem" in low and any(w in low for w in GEM_USED_WORDS):
        return GemUseResult("ok")
    return None


def _found_text(msg):
    """p12: the words after "and finds" in an opening reply (OwO-Dusk others.py:193-198), markup removed.
    The item text itself is not checked against a real sample beyond that phrase (UNVERIFIED)."""
    text = _MARKUP_RE.sub(" ", text_of(msg)).replace("*", "")
    i = text.lower().find(BOX_FINDS)
    if i < 0:
        return ""
    rest = " ".join(text[i + len(BOX_FINDS):].split())
    return rest[:120].rstrip(" !.")


def _parse_box(msg, word):
    low = text_of(msg).lower()
    if word not in low:
        return None
    opening = BOX_OPENS in low or BOX_OPEN_EMOJI in low
    if not opening and BOX_FINDS not in low:
        return None
    kind = "crate" if word == "crate" else ("fabled_lootbox" if "fabled lootbox" in low else "lootbox")
    return BoxResult(kind, opened=BOX_FINDS in low, found=_found_text(msg) if BOX_FINDS in low else "")


def parse_lootbox(msg):
    return _parse_box(msg, "lootbox")


def parse_crate(msg):
    return _parse_box(msg, "crate")


def parse_weapon_shards(msg):
    content = content_of(msg)
    if WS_PHRASE not in content:
        return None
    if WS_ZERO_PHRASE in content:
        return WeaponShardsResult(0)
    numbers = WS_NUMBER_RE.findall(_MARKUP_RE.sub(" ", content))
    if not numbers:
        return None
    value = to_int(numbers[-1])
    return WeaponShardsResult(value) if value is not None else None


def parse_weapon_buy(msg):
    content = content_of(msg)
    if all(w in content for w in BUY_OLD_WORDS) or BUY_DUSK_PHRASE in content:
        return WeaponBuyResult(True)
    return None


def parse_cooldown(msg, now=None):
    content = content_of(msg)
    low = content.lower()
    if not any(w in low for w in UNVERIFIED_COOLDOWN_WORDS):
        return None
    ts = UNVERIFIED_TIMESTAMP_RE.search(content)
    if ts:
        now = time.time() if now is None else now
        return CooldownResult(max(0.0, float(ts.group(1)) - now))
    return CooldownResult(duration_seconds(content))


def parse_low_cowoncy(msg):
    low = text_of(msg).lower().replace("’", "'")
    return any(w in low for w in UNVERIFIED_LOW_COWONCY)


def parse_cash(msg):
    """The balance from `owo cash`. Dusk reads message.content only (others.py:136-150): that part is verified. p11: the
    embeds are searched too - UNVERIFIED — needs real sample (no embed reply was ever seen)."""
    content = all_text(msg)          # content + component text + embeds (embeds: UNVERIFIED)
    if CASH_PHRASE not in content:
        return None
    m = CASH_RE.search(re.sub(r"[*_]", "", content))
    value = to_int(m.group(1)) if m else None
    return CashResult(value) if value is not None else None


def parse_boss_encounter(msg):
    """A guild boss the bot can join (OwO-Dusk boss.py:158-200): a section whose text says "runs away", its button
    custom_id "guildboss_fight", and a media item with "reward" in its url (its placeholder is the battle id).
    None for every other message. p07: the parsing is modules/guild_boss.detect_guild_boss (components_v2 helpers);
    `msg` is the light message dict of core/replies (the author is not re-checked here: the caller fed an OwO message)."""
    from modules import guild_boss as G
    info = G.detect_guild_boss(dict(msg or {}, author={"id": G.OWO_ID}))
    if info is None:
        return None
    return BossEncounter(battle_id=info["battle_id"], custom_id=info["custom_id"])

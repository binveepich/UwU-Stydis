# core/components_v2.py - PATCH p07: parse Discord Components V2 from raw gateway JSON
"""A small, defensive reader for Discord "Components V2" messages (sections, text displays, media galleries, buttons).

discum 1.4.1 does not know these components, so everything here works on the plain dicts of a raw MESSAGE_CREATE
payload (`d["components"]`) or on the same list kept in the light message dict (core/replies.light()).

Nothing in this module raises: every access goes through isinstance() checks / .get() and an unexpected shape gives
None / [] / "" plus a DEBUG line (logger "components_v2").
"""
from core.log import get_logger

log = get_logger("components_v2")

# Discord Components V2 type ids. From the Discord API documentation and OwO-Dusk core/components/components.py:29-46.
# NOT yet verified against a real OwO guild boss message: modules/guild_boss.py logs the raw type numbers of a boss
# that looks like one but is not recognised, so the owner can correct this table.
ACTION_ROW = 1
BUTTON = 2
SECTION = 9
TEXT_DISPLAY = 10
THUMBNAIL = 11
MEDIA_GALLERY = 12
FILE = 13
SEPARATOR = 14
CONTAINER = 17

KNOWN_TYPES = frozenset((ACTION_ROW, BUTTON, SECTION, TEXT_DISPLAY, THUMBNAIL, MEDIA_GALLERY, FILE, SEPARATOR, CONTAINER))

MAX_DEPTH = 8


def walk(components, _depth=0):
    """Every component dict of a components list, nested ones included (containers, sections, action rows,
    accessories). Parents come before their children."""
    out = []
    if not isinstance(components, list):
        if components not in (None, []):
            log.debug("components is %s, not a list", type(components).__name__)
        return out
    if _depth > MAX_DEPTH:
        log.debug("components nested deeper than %d levels - rest ignored", MAX_DEPTH)
        return out
    for comp in components:
        if not isinstance(comp, dict):
            log.debug("component is %s, not an object", type(comp).__name__)
            continue
        out.append(comp)
        for key in ("components", "children"):
            inner = comp.get(key)
            if isinstance(inner, list):
                out.extend(walk(inner, _depth + 1))
        acc = comp.get("accessory")
        if isinstance(acc, dict):
            out.extend(walk([acc], _depth + 1))
    return out


def _text_of(comp):
    """The text of one text-display-like component ("content", else "text"/"markdown"), or ''."""
    for key in ("content", "text", "markdown"):
        value = comp.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def find_sections(components):
    """All section components (type 9). Searches inside containers too, so a boss wrapped in a container is found."""
    return [c for c in walk(components) if c.get("type") == SECTION]


def get_section_text(section):
    """The text of a section: its text-display children, one per line. '' when it has none."""
    if not isinstance(section, dict):
        return ""
    children = section.get("components")
    if not isinstance(children, list):
        log.debug("section without a components list (keys: %s)", sorted(section.keys()))
        return ""
    parts = []
    for child in children:
        if not isinstance(child, dict):
            continue
        if child.get("type") == TEXT_DISPLAY or "content" in child:
            text = _text_of(child)
            if text:
                parts.append(text)
    return "\n".join(parts)


def get_section_button(section):
    """The button in a section's `accessory` (the dict with custom_id / label ...), or None."""
    if not isinstance(section, dict):
        return None
    acc = section.get("accessory")
    if not isinstance(acc, dict):
        return None
    if acc.get("type") == BUTTON or isinstance(acc.get("custom_id"), str):
        return acc
    log.debug("section accessory is not a button (type %r)", acc.get("type"))
    return None


def get_battle_id(components):
    """The battle id: the `placeholder` of the media-gallery item whose url contains "reward". None when absent."""
    for comp in walk(components):
        if comp.get("type") != MEDIA_GALLERY:
            continue
        items = comp.get("items")
        if not isinstance(items, list):
            log.debug("media gallery without an items list (keys: %s)", sorted(comp.keys()))
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            media = item.get("media") if isinstance(item.get("media"), dict) else item
            url = media.get("url")
            if isinstance(url, str) and "reward" in url:
                placeholder = media.get("placeholder") or item.get("placeholder")
                if placeholder:
                    return str(placeholder)
    return None


def find_text_displays(components):
    """The text of every text-display component (type 10), nested ones included."""
    out = []
    for comp in walk(components):
        if comp.get("type") == TEXT_DISPLAY:
            text = _text_of(comp)
            if text:
                out.append(text)
    return out


def all_texts(components):
    """Every text string found anywhere in the components (any component that carries content), for diagnostics."""
    return [t for t in (_text_of(c) for c in walk(components)) if t]


def type_numbers(components):
    """Sorted set of the integer `type` values used in the components (diagnostics)."""
    return sorted({c.get("type") for c in walk(components) if isinstance(c.get("type"), int)})


def unknown_types(components):
    """The `type` values that are not in KNOWN_TYPES."""
    return [t for t in type_numbers(components) if t not in KNOWN_TYPES]

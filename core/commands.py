"""The text of every OwO command the bot sends, in one place (p04, prefix p05).

Prefix (settings.json `command_prefix`, default "owo "): the separator is part of the value, so "owo " gives
`owo hunt`, "o" gives `ohunt`, "uwu " gives `uwu hunt`. Every command is `prefix + word [+ " " + args]`.
Chat-exp lines (`owo`, `uwu`, quotes) are plain text and never use the prefix.

Short forms: only the two OwO-Dusk really sends, `h` (hunt) and `b` (battle): misc.json alias.hunt.shortform /
alias.battle.shortform, used by Dusk when its useShortForm is on (hunt.py:146-148, battle.py:51-53). Dusk has no
short form for any other command it sends (cash, daily, pray, sell, inv, use, lootbox, crate, bcrate), so those keep
their full names. `use_short_commands` = false sends the full names for hunt and battle too.

    prefix "owo ": owo_command("hunt") -> "owo h"      owo_command("use", True, "070") -> "owo use 070"
    prefix "o":    owo_command("hunt") -> "oh"         owo_command("hunt", False)      -> "ohunt"
"""

DEFAULT_PREFIX = "owo "

# OwO-Dusk config/misc.json: alias.hunt.shortform = "h", alias.battle.shortform = "b"  (the only alias table)
SHORT_FORMS = {"hunt": "h", "battle": "b"}

_prefix = DEFAULT_PREFIX


def set_prefix(prefix):
    """Set the command prefix used by owo_command() / command_kind() (called once at start-up)."""
    global _prefix
    _prefix = prefix if isinstance(prefix, str) and prefix.strip() else DEFAULT_PREFIX


def get_prefix():
    return _prefix


def owo_command(name, use_short=True, args=None, prefix=None):
    word = (SHORT_FORMS.get(name) if use_short else None) or name
    text = (_prefix if prefix is None else prefix) + word
    if args:
        text += " " + str(args)
    return text


def describe_prefix(use_short=True):
    """For the start-up log: `"o" (short: oh, ob, opray, odaily...)`."""
    names = [owo_command("hunt", use_short), owo_command("battle", use_short), owo_command("pray"),
             owo_command("daily")]
    return '"%s" (%s: %s...)' % (_prefix, "short" if use_short else "full", ", ".join(names))

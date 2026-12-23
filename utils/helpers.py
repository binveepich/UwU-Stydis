"""Small helpers. All output goes through core.log (one output system); nothing here prints.

`print_*` and `UI.slowPrinting` are kept only for old call sites: they write one console line in the standard format.
"""
import random
import re
import time

from core.log import cli

START_TIME = time.time()
_ANSI = re.compile(r"\033\[[0-9;]*m")
_ui = cli("system")


def at():
    """Wall-clock time (HH:MM:SS). It used to be the uptime, which looked like a clock but was not."""
    return time.strftime("%H:%M:%S")


def _plain(text):
    return _ANSI.sub("", str(text)).strip()


class UI:
    @classmethod
    def slowPrinting(cls, text):
        _ui.info(_plain(text))

    @classmethod
    def logo(cls):
        # the ASCII logo is gone; the banner is printed by main.py (core.banner.print_banner)
        return None


def slow_print(text, delay=0.0):
    UI.slowPrinting(text)


def show_logo():
    UI.logo()


def print_sent(cmd):
    cli("system").sent(_plain(cmd))


def print_info(msg):
    _ui.info(_plain(msg))


def print_warning(msg):
    _ui.warn(_plain(msg))


def print_error(msg):
    _ui.err(_plain(msg))


def print_success(msg):
    _ui.ok(_plain(msg))


def print_debug(msg):
    import logging
    logging.getLogger("owo.system").debug("%s", _plain(msg))


def get_random_delay(min_seconds, max_seconds):
    return random.uniform(min_seconds, max_seconds)


def get_random_int_delay(min_seconds, max_seconds):
    return random.randint(min_seconds, max_seconds)


def format_time(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}h{m}m{s}s"
    elif m > 0:
        return f"{m}m{s}s"
    else:
        return f"{s}s"


def truncate_text(text, max_length=100):
    if len(text) <= max_length:
        return text
    return text[:max_length] + "..."

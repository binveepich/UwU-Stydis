# utils/__init__.py
#
# color / BotConstants are imported eagerly (they only need colorama / stdlib).
# The helper re-exports are resolved lazily on first access:
# utils/helpers.py imports core.log, core/__init__.py imports core.bot, and core.bot imports
# utils.helpers again -- eager imports here therefore made `import utils` (and every
# `import utils.<submodule>`, e.g. the captcha solver package) fail with
# "cannot import name 'UI' from partially initialized module" whenever utils was imported
# before core. Lazy attributes keep the old public names and remove the ordering trap.
from .colors import color
from .constants import BotConstants

_HELPERS = frozenset({
    'UI', 'at', 'slow_print', 'show_logo', 'print_info', 'print_error', 'print_warning', 'print_sent',
})

__all__ = [
    'color',
    'UI',
    'at',
    'slow_print',
    'show_logo',
    'print_info',
    'print_error',
    'print_warning',
    'print_sent',
    'BotConstants'
]


def __getattr__(name):
    if name in _HELPERS:
        from . import helpers
        return getattr(helpers, name)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))

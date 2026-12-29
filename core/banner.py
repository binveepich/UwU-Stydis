"""p06: start-up banner, settings info block and exit summary.

Everything here goes straight to stdout on purpose: these blocks must be visible whatever the log level is. Colours follow
`cli.color` (settings.json); with colour off no escape code is written. Nothing here ever shows a secret: the account
line is the fixed text `██████...████ (redacted)`, the webhook only as ✓ / —.

    print_banner(color)                  first thing main.py does (before logging is set up)
    print_info_block(config, color, ...) the key settings, once the config is loaded
    print_exit_summary(stats, color)     after a normal stop (autoStop, --max-runtime, Ctrl+C, max_cycles)
"""
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ANSI Shadow figlet style with the ░ background fill
LOGO = (
    "░██████╗████████╗██╗░░░██╗██████╗░██╗░██████╗",
    "██╔════╝╚══██╔══╝╚██╗░██╔╝██╔══██╗██║██╔════╝",
    "╚█████╗░░░░██║░░░░╚████╔╝░██║░░██║██║╚█████╗░",
    "░╚═══██╗░░░██║░░░░░╚██╔╝░░██║░░██║██║░╚═══██╗",
    "██████╔╝░░░██║░░░░░░██║░░░██████╔╝██║██████╔╝",
    "╚═════╝░░░░╚═╝░░░░░░╚═╝░░░╚═════╝░╚═╝╚═════╝",
)
SUBTITLE = "OwO selfbot · discum %s · single account"
ASCII_BANNER = ("=== STYDIS ===", "OwO selfbot · discum %s · single account")
SUMMARY_WIDTH = 37
MASKED_ACCOUNT = "██████...████ (redacted)"

CYAN = "\033[96m"
DIM_WHITE = "\033[2;37m"
GREY = "\033[90m"
DIM = "\033[2m"
BRIGHT = "\033[97m"
RESET = "\033[0m"


def _c(text, code, color):
    return "%s%s%s" % (code, text, RESET) if (color and code and text) else text


def discum_version():
    try:
        from discum.__version__ import __version__
        return str(__version__)
    except Exception:
        return "1.4.1-stydis"


def peek_cli_color(path=None):
    """cli.color from settings.json, read before the real config is loaded (True when unreadable). Prints nothing."""
    try:
        with open(path or os.path.join(BASE_DIR, "settings.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        value = (data.get("cli") or {}).get("color", True)
        return value if isinstance(value, bool) else True
    except Exception:
        return True


def render_banner(color=True, ascii_only=False, version=None):
    version = version or discum_version()
    if ascii_only:
        title, subtitle = (line.replace("%s", version) for line in ASCII_BANNER)
        return "%s\n%s\n" % (_c(title, CYAN, color), _c(subtitle, DIM_WHITE, color))
    width = max(len(line) for line in LOGO)
    subtitle = (SUBTITLE % version).center(width)
    lines = [""]
    lines += [_c(line, CYAN, color) for line in LOGO]
    lines.append(_c(subtitle.rstrip(), DIM_WHITE, color))
    lines.append(_c("─" * width, GREY, color))
    return "\n".join(lines) + "\n"


def _write(text, stream=None):
    stream = stream or sys.stdout
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(enc, "replace").decode(enc, "replace"))
    try:
        stream.flush()
    except Exception:
        pass


def enable_ansi():
    """Make the Windows console understand ANSI colours (setup_logging does it too, but the banner comes first)."""
    try:
        import colorama
        colorama.just_fix_windows_console()
    except Exception:
        pass


def print_banner(color=True, stream=None):
    """The logo, subtitle and separator. A console that cannot show the box characters gets the ASCII version."""
    version = discum_version()
    if color and stream is None:
        enable_ansi()
    try:
        _write_strict(render_banner(color, version=version), stream)
    except UnicodeEncodeError:
        try:
            _write_strict(render_banner(color, ascii_only=True, version=version), stream)
        except UnicodeEncodeError:
            _write_strict(render_banner(color, ascii_only=True, version=version).replace("·", "-"), stream)


def _write_strict(text, stream=None):
    # one write() call: the text is encoded before anything reaches the console, so a failure prints nothing
    stream = stream or sys.stdout
    stream.write(text)
    try:
        stream.flush()
    except Exception:
        pass


# --------------------------------------------------------------------------------------------
# info block
# --------------------------------------------------------------------------------------------
def _seconds_range(seconds):
    return "%g-%g s" % tuple(seconds)


def info_lines(config, bot=None, max_runtime=None):
    """[(label, value)] for the info block. A feature that is switched off shows `off`; an empty value shows `—`."""
    from core.commands import describe_prefix

    rows = [("account", MASKED_ACCOUNT), ("channel", str(config.channel or "—")),
            ("prefix", describe_prefix(getattr(config, "use_short_commands", True)))]

    if config.gems_enabled == "YES":
        kinds = [k for k in config.gems_kinds if k != "special" or getattr(config, "gems_special_enabled", False)]
        rows.append(("gems", ", ".join(kinds) if kinds else "—"))
    else:
        rows.append(("gems", "off"))

    if config.sleep_enabled == "YES":
        rows.append(("sleep", "work %s, break %s" % (_seconds_range(config.sleep_work_seconds),
                                                    _seconds_range(config.sleep_rest_seconds))))
    else:
        rows.append(("sleep", "off"))
    deep = getattr(config, "deep_sleep", None) or {}
    if deep.get("enabled"):
        text = "work %s, break %s" % (_seconds_range(deep["work_seconds"]),
                                      _seconds_range(deep["sleep_seconds"]))
        if deep.get("max_cycles"):
            text += ", %d cycle%s" % (deep["max_cycles"], "" if deep["max_cycles"] == 1 else "s")
        rows.append(("deep", text))
    else:
        rows.append(("deep", "off"))

    if max_runtime is not None:
        rows.append(("autostop", "%g s (CLI)" % max_runtime))
    elif getattr(config, "auto_stop_seconds", 0):
        rows.append(("autostop", "%g s" % config.auto_stop_seconds))
    else:
        rows.append(("autostop", "off"))

    rows.append(("captcha", _captcha_text(config, bot)))
    return rows


def _probe_state(usable, detail):
    """Human label for one startup probe result (Phase 5)."""
    text = str(detail or "")
    if text.startswith("auth_failed"):
        return "auth_failed"
    if text.startswith("probe_unavailable"):
        return "unavailable"
    if text.startswith("balance_below_min") or usable is False:
        return "warn"
    return "ok"


def _probe_balance(detail):
    """Balance text from a probe detail ("balance=0.15", "balance_below_min:0") or "?"."""
    text = str(detail or "")
    if "balance=" in text:
        return text.split("balance=", 1)[1].split()[0]
    if text.startswith("balance_below_min:"):
        return text.split(":", 1)[1]
    return "?"


def _captcha_text(config, bot=None):
    """Startup captcha block (Phase 5): provider order, balance and probe outcome per provider."""
    try:
        from core.webhook import resolve_url
        hook = bool(resolve_url(config))
    except Exception:
        hook = False

    if bot is None:
        block = config.get("captcha", {}) or {}
        enabled = bool(block.get("enabled")) if isinstance(block, dict) else False
        return "%s, webhook %s" % ("enabled" if enabled else "off", "✓" if hook else "—")

    active = list(getattr(bot, "captcha_providers", None) or [])
    if not active:
        return "off, webhook %s" % ("✓" if hook else "—")

    cfg = getattr(bot, "captcha_cfg", None)
    configured = list(getattr(cfg, "providers", None) or [])
    probes = getattr(bot, "captcha_probe_results", None) or {}
    if not configured:
        configured = active

    lines = ["providers:"]
    order = []
    for index, item in enumerate(configured, start=1):
        name = getattr(item, "name", "?")
        priority = getattr(item, "priority", index)
        running = any(getattr(p, "name", None) == name for p in active)
        if not running and name not in probes:
            lines.append("[%d] %s DISABLED" % (index, name))
            continue
        usable, detail = probes.get(name, (True, ""))
        lines.append("[%d] %s balance=%s probe=%s"
                     % (index, name, _probe_balance(detail), _probe_state(usable, detail)))
        order.append("%d:%s" % (priority, name))
    lines.append("order: %s" % (" -> ".join(order) if order else "none"))
    return "\n".join(lines)


def format_info_block(config, color=True, bot=None, max_runtime=None):
    out = []
    for label, value in info_lines(config, bot, max_runtime):
        shown = _c(value, GREY if value in ("off", "—") else BRIGHT, color)
        out.append("  %s%s" % (_c(("%s:" % label).ljust(10), DIM, color), shown))
    return "\n".join(out) + "\n"


def print_info_block(config, color=True, bot=None, max_runtime=None, stream=None):
    _write(format_info_block(config, color, bot, max_runtime) + "\n", stream)


# --------------------------------------------------------------------------------------------
# exit summary
# --------------------------------------------------------------------------------------------
def fmt_session(seconds):
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh %02dm" % (h, m)
    if m:
        return "%dm %02ds" % (m, s)
    return "%ds" % s


def _plural(n, word, plural=None):
    return "%d %s" % (n, word if n == 1 else (plural or word + "s"))


def collect_exit_stats(bot, reason, warnings=0, errors=0):
    """What the bot already counts: session seconds, per-command counts (data/state.py), the last cowoncy balance.
    Luck is not tracked anywhere, so it is not invented here. p11: the start balance of cowoncy is kept (bot.cowoncy_initial)."""
    sched = getattr(bot, "scheduler", None)
    state = getattr(bot, "state", None)
    try:
        seconds = sched.uptime() if sched is not None else time.time() - bot.start_time
    except Exception:
        seconds = time.time() - getattr(bot, "start_time", time.time())
    counts = state.session_counts() if state is not None else {}
    cash = getattr(bot, "cowoncy", None)
    return {"seconds": seconds, "counts": counts, "cowoncy": cash if isinstance(cash, int) else None,
            "cowoncy_initial": getattr(bot, "cowoncy_initial", None),     # p11: None before the first owo cash
            "reason": reason, "warnings": warnings, "errors": errors}


def exit_rows(stats):
    """[(label, value)] of the exit summary; only what was tracked in this run."""
    counts = stats.get("counts") or {}
    session = [fmt_session(stats.get("seconds", 0))]
    if counts.get("hunt"):
        session.append(_plural(counts["hunt"], "hunt"))
    if counts.get("battle"):
        session.append(_plural(counts["battle"], "battle"))
    rows = [("Session", " · ".join(session))]
    if stats.get("cowoncy") is not None:
        from web.bot_state import format_delta          # p11: "Cowoncy: 35,729,503 (Δ -275)"
        text = format(stats["cowoncy"], ",")
        if stats.get("cowoncy_initial") is not None:
            text += " (Δ %s)" % format_delta(stats["cowoncy"] - stats["cowoncy_initial"])
        rows.append(("Cowoncy", text))
    for action in ("pray", "curse"):
        if counts.get(action):
            rows.append((action.title(), "%d×" % counts[action]))
    gems = ["%d× %s" % (counts[k], k) for k in ("inv", "use") if counts.get(k)]
    if gems:
        rows.append(("Gems", ", ".join(gems)))
    problems = []
    if stats.get("warnings"):
        problems.append(_plural(stats["warnings"], "warning"))
    if stats.get("errors"):
        problems.append(_plural(stats["errors"], "error"))
    if problems:
        rows.append(("Issues", ", ".join(problems)))
    rows.append(("Exit", str(stats.get("reason") or "stopped")))
    return rows


def format_exit_summary(stats, color=True):
    sep = _c("─" * SUMMARY_WIDTH, GREY, color)
    lines = [sep]
    for label, value in exit_rows(stats):
        lines.append("  %s%s" % (_c(("%s:" % label).ljust(9), DIM, color), _c(value, BRIGHT, color)))
    lines.append(sep)
    return "\n".join(lines) + "\n"


def print_exit_summary(stats, color=True, stream=None):
    _write(format_exit_summary(stats, color), stream)

import os
import sys
import argparse
import math
import importlib.util

# The project folder must come first so the VENDORED discum/ is imported, not a pip package.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Third-party packages the bot (and the vendored discum) import. A missing one used to surface only
# when the first message was sent, as a swallowed ImportError.
REQUIRED_PACKAGES = (
    ("requests", "requests"),
    ("websocket", "websocket-client"),
    ("requests_toolbelt", "requests-toolbelt"),
    ("filetype", "filetype"),
    ("colorama", "colorama"),
)


def _preflight_imports():
    missing = [pip for mod, pip in REQUIRED_PACKAGES if importlib.util.find_spec(mod) is None]
    if missing:
        sys.stderr.write(
            "\n[ERROR] Missing Python packages: %s\n"
            "        Install them with:  %s -m pip install -r requirements.txt\n\n"
            % (", ".join(missing), sys.executable)
        )
        sys.exit(4)


_preflight_imports()

import time
import ctypes
import ctypes.wintypes  # the captcha hand-off (core/events.py _trigger_alert) uses ctypes.wintypes.RECT
from os import name, system
from signal import signal, SIGINT

from core.commands import set_prefix as set_command_prefix, describe_prefix
from core.log import (setup_logging, get_logger, set_level, register_secrets_from_config, configure_console,
                      flush_repeats, cli, COUNTS, apply_log_retention, current_log_file)
from core.banner import (print_banner, print_info_block, print_exit_summary, collect_exit_stats, peek_cli_color)
from core.bot import OwOBot
from core.scheduler import Scheduler
from core.events import EventHandler
from core.autostop import AutoStop, hard_exit
from core import app_link
from core import webhook as _webhook   # p12: start / stop / error events

from data.config import Config, ConfigError, SettingsEditor
from data.state import StateStore
from utils.constants import BotConstants
from utils import paths, single_instance
from web import bot_state          # p08: shared state of the dashboard (the Flask part is imported only when it is on)

from modules import (
    HuntModule,
    GemModule,
    WeaponModule,
    PrayModule,
    ExpModule,
    DailyModule,
    SellModule,
    CashModule,
    BossModule,
)

config = None
bot_instance = None
autostop = None
dashboard = None            # p08: web.server.DashboardServer (daemon thread) or None
_shutting_down = False
_summary_printed = False
_max_runtime_arg = None     # CLI runtime override in seconds
log = get_logger("main")
ui_system = cli("system")

READY_WAIT_STEP = 60       # seconds between "still waiting for READY" errors
STATUS_INTERVAL = 300      # seconds between status lines
STATE_FLUSH_INTERVAL = 30
STOP_WAIT = 5              # seconds main waits for a stop that runs on another thread
APP_STOP_GRACE = 10        # seconds the bot has to end after a stop from the desktop app
EXIT_ALREADY_RUNNING = 6


def signal_handler(sig, frame):
    global _shutting_down
    if _shutting_down:
        return
    _shutting_down = True
    log.warning("Detected Ctrl+C, stopping bot...")
    if bot_instance:
        bot_instance.stop()
    flush_repeats(force=True)
    notify_stop("Manual stop (Ctrl+C)", 0)     # p12
    show_exit_summary("Ctrl+C")
    sys.exit(0)


signal(SIGINT, signal_handler)


def stop_from_app():
    """The desktop app asked for a stop, or was closed (core/app_link.py). Runs on the app-link thread."""
    if bot_instance is None:
        hard_exit(0)            # still reading the settings or checking the token: nothing to clean up
    bot_instance.request_stop("stopped from the app", 0)
    time.sleep(APP_STOP_GRACE)  # main normally ends within a second or two, and this thread with it
    log.warning("the process did not end within %d s after the stop, forcing exit", APP_STOP_GRACE)
    hard_exit(0)


def finish_stop(bot):
    """autoStop and the app stop the bot from a daemon thread, which dies with main: let it save the state first."""
    if bot.stop_reason and not bot.stop_finished.wait(STOP_WAIT):
        log.warning("the bot did not finish stopping within %d s", STOP_WAIT)


def resume_from_app():
    if bot_instance is not None:
        bot_instance.resume_after_no_reply()


def captcha_solved_from_app():
    if bot_instance is not None:
        bot_instance.resume_after_captcha()


def launch_app_server(cfg):
    """The app's own way in, on a random local port and with a key only the app gets."""
    from web.server import start_app_server
    server, key = start_app_server(SettingsEditor(cfg))
    app_link.send(port=server.port, key=key)
    return server


def flash_window():
    """Make the console window blink in the task bar (used for a fatal error)."""
    try:
        if name == "nt":
            ctypes.windll.user32.FlashWindow(ctypes.windll.kernel32.GetConsoleWindow(), True)
    except Exception:
        log.exception("flash_window failed")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="OwO farming bot (one account, one channel)")
    runtime = p.add_mutually_exclusive_group()
    runtime.add_argument("--max-runtime-seconds", type=float, metavar="SECONDS",
                         help="stop the bot after this many seconds (overrides auto_stop_seconds)")
    runtime.add_argument("--max-runtime", type=float, metavar="MINUTES",
                         help="legacy alias accepting minutes")
    p.add_argument("--worker", action="store_true",
                   help="used by the desktop app: take commands from standard input, and stop when it closes")
    args = p.parse_args(argv)
    if args.max_runtime is not None:
        args.max_runtime_seconds = 60 * args.max_runtime
    if args.max_runtime_seconds is not None and (not math.isfinite(args.max_runtime_seconds)
                                                  or args.max_runtime_seconds <= 0):
        p.error("runtime must be finite and greater than 0")
    return args


def exit_reason(bot):
    """The `Exit:` line of the summary: autoStop or CLI runtime in seconds, else the stop reason."""
    reason = bot.stop_reason if bot is not None else None
    if reason == "autoStop":
        if _max_runtime_arg is not None:
            return "--max-runtime-seconds (%g s)" % _max_runtime_arg
        seconds = getattr(config, "auto_stop_seconds", 0)
        return "autoStop (%g s)" % seconds if seconds else "autoStop"
    return str(reason or "stopped")


def apply_hot_settings(bot, cfg):
    """p13: the settings the running bot read once at start-up, applied again after a save on the settings page.
    Settings the code reads on every use (daily, sell, pray, use_short_commands, webhook.events) need nothing here."""
    try:
        set_command_prefix(cfg.command_prefix)
        set_level(cfg.log_level)
        if bot is not None and bot.sender is not None:
            bot.sender.reply_timeout = float(cfg.reply_timeout_seconds)
        if bot is not None and bot.scheduler is not None:
            bot.scheduler.apply_config(cfg)
    except Exception:
        log.exception("could not apply the saved settings to the running bot")



def notify_start(bot, cfg, max_runtime=None):
    """p12: the start webhook (after READY and the dashboard). Never raises."""
    try:
        dash = dashboard.url if dashboard is not None else None
        seconds = max_runtime if max_runtime is not None else (getattr(cfg, "auto_stop_seconds", 0) or None)
        autostop = ("%g s" % seconds) if seconds else None
        _webhook.send_event(*_webhook.start_message(getattr(cfg, "channel", None), dash, autostop))
    except Exception:
        log.exception("start webhook failed")


def notify_stop(reason, code=0):
    """p12: the stop webhook, then wait (at most 5 s) until it was posted. Never raises (code is not sent)."""
    try:
        from core.scheduler import fmt_dur
        snap = bot_state.get_state()
        up = bot_instance.scheduler.uptime() if (bot_instance is not None and bot_instance.scheduler is not None) else 0
        hunts = int((snap.get("counts") or {}).get("hunt", 0))
        _webhook.send_event(*_webhook.stop_message(reason, fmt_dur(up), hunts, snap.get("cowoncy"),
                                                   snap.get("cowoncy_delta")))
        _webhook.flush(5.0)
    except Exception:
        log.exception("stop webhook failed")


def show_exit_summary(reason):
    """p06: the summary block after a NORMAL stop (autoStop, --max-runtime, Ctrl+C, deep sleep max_cycles). Never raises."""
    global _summary_printed
    if _summary_printed or bot_instance is None:
        return
    _summary_printed = True
    try:
        stats = collect_exit_stats(bot_instance, reason, COUNTS["warning"], COUNTS["error"])
        print_exit_summary(stats, color=getattr(config, "cli_color", True))
    except Exception:
        log.exception("could not print the exit summary")


def status_line(bot):
    """Text of the 5-minute status line."""
    text = bot.scheduler.status_line() if bot.scheduler else "no scheduler"
    if config is not None and config.cli_verbose:
        ignored = bot.watch.ignored_total
        if ignored:
            text += " | ignored %s events from other channels" % format(ignored, ",")
    return text


def launch_dashboard(cfg):
    """p08: start the web dashboard in a daemon thread. It is optional: whatever goes wrong here is a warning, never a stop."""
    global dashboard
    if not cfg.dashboard_enabled:
        log.info("dashboard is off (dashboard.enabled = false in settings.json)")
        return None
    try:
        from web.server import start_dashboard, password_notice
    except Exception as exc:
        ui_system.warn("dashboard: cannot start (%s: %s) - install Flask with: %s -m pip install -r requirements.txt; the bot runs without it"
                       % (type(exc).__name__, exc, sys.executable))
        return None
    for level, text in password_notice(cfg):          # p17: one start-up line per dashboard.password state
        getattr(log, level)(text)
    try:
        dashboard = start_dashboard(port=cfg.dashboard_port, settings=SettingsEditor(cfg))
    except OSError as exc:
        ui_system.warn("dashboard: port %d is not available (%s) - change dashboard.port in settings.json; the bot runs without it"
                       % (cfg.dashboard_port, exc))
        return None
    except Exception:
        log.exception("dashboard failed to start")
        ui_system.warn("dashboard: could not start (see the log file); the bot runs without it")
        return None
    ui_system.info("dashboard: %s" % dashboard.url)
    return dashboard


def gateway_exit_code(bot):
    fatal = getattr(bot.discord_bot.gateway, '_fatal', None)
    if fatal and fatal[0] in (4004, 401):
        return 2
    return 1


def wait_for_ready(bot, t_start):
    """Block until the gateway sent READY. Never silent: logs every 60 s with the gateway state."""
    next_report = READY_WAIT_STEP
    while not bot.gate.ready_event.wait(1.0):
        if bot.stop_reason:
            sys.exit(bot.exit_code if bot.exit_code is not None else 1)
        if bot.gateway_thread is not None and not bot.gateway_thread.is_alive():
            gw = bot.discord_bot.gateway
            log.error("gateway stopped before READY (state=%s, fatal=%s, last close=%s)",
                      gw.state, getattr(gw, '_fatal', None), getattr(gw, '_last_close_event', None))
            bot.stop()
            sys.exit(gateway_exit_code(bot))
        waited = time.time() - t_start
        if waited >= next_report:
            gw = bot.discord_bot.gateway
            log.error("still no READY after %d s | gateway state=%s | reconnects=%s | last close=%s | last error=%r",
                      int(waited), gw.state, gw.reconnect_count, getattr(gw, '_last_close_event', None),
                      getattr(gw, '_last_err', None))
            next_report += READY_WAIT_STEP


def supervise(bot):
    """Main thread after start-up: status line every 5 minutes, notice when the gateway thread or the bot ends."""
    last_status = time.time()
    last_flush = time.time()
    while True:
        if bot.stop_reason:
            code = bot.exit_code if bot.exit_code is not None else 1
            flush_repeats(force=True)
            log.info("exiting with code %s (%s)", code, bot.stop_reason)
            notify_stop(exit_reason(bot), code)     # p12: the stop webhook
            if code == 0:
                show_exit_summary(exit_reason(bot))
            sys.exit(code)
        if bot.gateway_thread is not None:
            bot.gateway_thread.join(1.0)
            if not bot.gateway_thread.is_alive() and not bot.stop_reason:
                gw = bot.discord_bot.gateway
                fatal = getattr(gw, '_fatal', None)
                if fatal:
                    log.info("gateway stopped for good (close code %s, %s) - exiting", fatal[0], fatal[1])
                    code = gateway_exit_code(bot)
                elif bot.gateway_crashed:
                    log.error("gateway thread crashed (see the log file in logs/ for the traceback)")
                    code = 1
                else:
                    log.error("gateway thread ended unexpectedly (state=%s)", gw.state)
                    code = 1
                bot.stop()
                flush_repeats(force=True)
                notify_stop("gateway stopped", code)   # p12
                sys.exit(code)
        else:
            time.sleep(1.0)
        now = time.time()
        if now - last_status >= STATUS_INTERVAL:
            last_status = now
            ui_system.info(status_line(bot))
            flush_repeats()
        if bot.state is not None and now - last_flush >= STATE_FLUSH_INTERVAL:
            last_flush = now
            bot.state.flush()


def build_modules(bot):
    """Create the feature modules and let each one add its task(s) to the scheduler."""
    bot.hunts = HuntModule(bot)
    bot.gems = GemModule(bot, bot.start_time)
    bot.weapons = WeaponModule(bot, bot.start_time)
    bot.cash = CashModule()
    bot.boss = BossModule()
    mods = [bot.hunts, bot.gems, bot.weapons, PrayModule(), ExpModule(), DailyModule(), SellModule(),
            bot.cash, bot.boss]
    for m in mods:
        m.register(bot)
    bot.modules = mods
    return mods


def main(argv=None):
    global config, bot_instance, autostop, _max_runtime_arg

    args = parse_args(argv)
    _max_runtime_arg = args.max_runtime_seconds
    t_main = time.time()
    try:
        # one account, one bot; before the log is set up, so the running bot's logs/latest.txt is left alone
        instance_lock = single_instance.acquire()      # held until main() ends
    except single_instance.AlreadyRunning:
        sys.stderr.write("\n[ERROR] Stydis is already running. Only one account can run: stop the other one first.\n\n")
        sys.exit(EXIT_ALREADY_RUNNING)
    except OSError as exc:
        sys.stderr.write("\n[ERROR] Cannot check whether Stydis is already running (%s).\n\n" % exc)
        sys.exit(1)
    if sys.stdout.isatty():
        system('cls' if name == 'nt' else 'clear')
    print_banner(peek_cli_color())     # p06: the first thing the user sees (before logging and config)
    setup_logging("INFO")

    log.info("starting | v%s | python %s | pid %s", BotConstants.VERSION, sys.version.split()[0], os.getpid())
    log.info("log file: %s", os.path.basename(current_log_file() or "(none)"))      # p08: one file per run
    if args.worker:
        app_link.start(sys.stdin.fileno(), stop_from_app,
                       {"resume": resume_from_app, "captcha_solved": captcha_solved_from_app})

    try:
        os.makedirs(paths.DATA_DIR, exist_ok=True)
        os.chdir(paths.DATA_DIR)  # relative paths in settings.json (the LAN certificate) start here
        config = Config(paths.SETTINGS_FILE)
    except ConfigError as exc:
        log.error("%s", exc)
        sys.exit(5)
    except Exception:
        log.exception("Failed to load config")
        sys.exit(1)

    register_secrets_from_config(config)
    app_server = launch_app_server(config) if args.worker else None
    _webhook.configure(config)      # p12: the URL is read live from settings.json; it is registered as a secret
    removed = apply_log_retention(config.log_max_files)       # p08: keep log.max_files run logs (0 = all)
    if removed:
        log.info("removed %d old log file(s) (log.max_files = %d): %s", len(removed), config.log_max_files, ", ".join(removed))
    set_level(config.log_level)
    configure_console(verbose=config.cli_verbose, color=config.cli_color)
    set_command_prefix(config.command_prefix)      # p05: every OwO command is built from this prefix
    log.info('command prefix: %s', describe_prefix(config.use_short_commands))
    try:
        import discum
        log.debug("discum imported from %s", os.path.dirname(os.path.abspath(discum.__file__)))
    except Exception:
        log.exception("could not import discum")
        sys.exit(1)
    log.debug("settings keys: %s", ", ".join(sorted(config.data.keys())))

    config.check()  # exit 1 (settings missing), 2 (token rejected), 3 (bad channel); network errors only warn

    log.info("Configuration loaded successfully! Creating bot instance...")
    state = StateStore()
    t0 = time.time()
    try:
        bot_instance = OwOBot(config, start_time=time.time(), state=state)
    except Exception:
        log.exception("could not create the bot instance")
        sys.exit(1)
    log.info("bot instance created in %.1f s", time.time() - t0)
    print_info_block(config, config.cli_color, bot=bot_instance, max_runtime=args.max_runtime_seconds)
    bot_state.set_run_info(config, bot_instance, args.max_runtime_seconds, started_at=bot_instance.start_time)    # p08
    if not args.worker or config.get("dashboard.lan_enabled") is True:     # the app has its own window; LAN is for the phone
        launch_dashboard(config)                                                                          # p08
    config.on_reload(lambda cfg: apply_hot_settings(bot_instance, cfg))   # p13: saved settings reach the running bot

    bot_instance.scheduler = Scheduler(bot_instance)
    bot_instance.events = EventHandler(bot_instance)
    build_modules(bot_instance)
    bot_instance.sender.start()

    try:
        bot_instance.events.connect()
        t_gateway = time.time()
        runtime_seconds = args.max_runtime_seconds if args.max_runtime_seconds is not None else config.auto_stop_seconds
        if runtime_seconds:
            bot_state.update_many(autostop_seconds=runtime_seconds, autostop_deadline=t_gateway + runtime_seconds)
            autostop = AutoStop(runtime_seconds, lambda reason: bot_instance.request_stop(reason, 0)).start()
        if bot_instance.stop_reason:          # stopped from the app while starting
            sys.exit(bot_instance.exit_code)
        bot_instance.start_gateway_thread()   # gateway first; the scheduler waits for READY
        log.info("gateway started, waiting for READY...")

        wait_for_ready(bot_instance, t_gateway)
        ready_time = time.time()

        user = bot_instance.user or {}
        status, detail = bot_instance.events.verify_channel()
        bot_instance.refresh_identity()
        log.info("READY as %s (%s) in %.1f s, channel %s %s",
                 user.get('username', '?'), user.get('id', '?'), ready_time - t_gateway,
                 config.channel,
                 "ok" if status == "ok" else ("NOT FOUND (%s)" % detail if status == "NOT FOUND" else "unverified (%s)" % detail))
        if status == "NOT FOUND":
            log.error("channel %s is not visible to this account - fix 'channel' in settings.json", config.channel)
            bot_instance.stop()
            sys.exit(3)
        if status != "ok":
            ui_system.warn("channel %s could not be verified (%s)" % (config.channel, detail))

        ui_system.info("ready as %s (%s) | modules: %s" % (user.get('username', '?'), user.get('id', '?'),
                                                         ", ".join(bot_instance.events.enabled_modules()) or "none"))

        if bot_instance.start_scheduler_once(ready_time):
            log.info("scheduler started %.1f s after READY (total start-up %.1f s)", time.time() - ready_time, time.time() - t_main)
            notify_start(bot_instance, config, args.max_runtime_seconds)     # p12: the start webhook

        supervise(bot_instance)

    except KeyboardInterrupt:
        log.warning("Bot stopped by user")
        bot_instance.stop()
        notify_stop("Manual stop (Ctrl+C)", 0)     # p12
        show_exit_summary("Ctrl+C")
        sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        log.exception("Fatal error")
        notify_stop("Error", 1)     # p12
        flash_window()
        bot_instance.stop()
        sys.exit(1)
    finally:
        finish_stop(bot_instance)
        if autostop is not None and not autostop.fired.is_set():
            autostop.cancel()
        for server in (dashboard, app_server):
            if server is not None:
                server.shutdown()


if __name__ == "__main__":
    main()

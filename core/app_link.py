"""The line between the desktop app and the bot process it started (`main.py --worker`).

The app keeps the bot's standard input open and writes one command per line:
    stop      end the bot normally
    resume    continue after the no-reply pause (the app's version of pressing Enter in the console)
    captcha_solved    the person solved the captcha
When the input closes, the app is gone: that also means stop, so a bot never keeps running without its app.

The other way, send() writes one marked JSON line to standard output, between the normal console lines:
    {"port": ..., "key": ...}   where the app reads the status, the log and the settings (web.server.start_app_server)
    {"captcha": true / false}   a captcha waits for the person / was solved
"""
import json
import os
import sys
import threading

from core.log import get_logger

log = get_logger("app")

MARK = "\x1e"          # starts a line for the app; never part of a console line
_active = False


def _lines(fd):
    """Reads the descriptor directly: a thread blocked in sys.stdin can crash the interpreter while it shuts down."""
    pending = b""
    while True:
        try:
            chunk = os.read(fd, 1024)
        except OSError:
            return
        if not chunk:
            return
        *complete, pending = (pending + chunk).split(b"\n")
        for line in complete:
            yield line.decode("ascii", "replace").strip()


def _listen(fd, on_stop, commands):
    try:
        for command in _lines(fd):
            if command == "stop":
                break
            if command in commands:
                commands[command]()
            elif command:
                log.warning("unknown command from the app ignored")
    except Exception:
        log.exception("the link to the app failed, stopping")
    on_stop()


def send(**message):
    """Tell the app something. Does nothing when the bot was not started by the app."""
    if not _active:
        return
    try:
        # one write, starting on a new line: other threads write console lines at the same time
        sys.stdout.write("\n%s%s\n" % (MARK, json.dumps(message)))
        sys.stdout.flush()
    except (OSError, ValueError):
        pass                # the app is gone; the closed input stops the bot


def start(fd, on_stop, commands):
    """`commands`: what to call for each command other than stop."""
    global _active
    _active = True
    thread = threading.Thread(target=_listen, args=(fd, on_stop, commands), name="app-link", daemon=True)
    thread.start()
    return thread

"""The line between the desktop app and the bot process it started (`main.py --worker`).

The app keeps the bot's standard input open and writes one command per line:
    stop      end the bot normally
    resume    continue after the no-reply pause (the app's version of pressing Enter in the console)
When the input closes, the app is gone: that also means stop, so a bot never keeps running without its app.
"""
import os
import threading

from core.log import get_logger

log = get_logger("app")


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


def _listen(fd, on_stop, on_resume):
    try:
        for command in _lines(fd):
            if command == "stop":
                break
            if command == "resume":
                on_resume()
            elif command:
                log.warning("unknown command from the app ignored")
    except Exception:
        log.exception("the link to the app failed, stopping")
    on_stop()


def start(fd, on_stop, on_resume):
    thread = threading.Thread(target=_listen, args=(fd, on_stop, on_resume), name="app-link", daemon=True)
    thread.start()
    return thread

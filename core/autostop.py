"""autoStop: stop the whole bot after N minutes (settings 'auto_stop_minutes' or the CLI flag --max-runtime).

When the time is up: log it, stop scheduler + sender + gateway, let main exit with code 0. If the process is still
alive `grace` seconds later it ends with os._exit(0) (a normal exit can hang on worker threads - the OwO-Dusk lesson).
"""
import logging
import os
import threading
import time

from core.log import get_logger, cli

log = get_logger("autostop")
ui = cli("system")


def hard_exit(code):
    """Flush the log handlers and end the process now."""
    try:
        logging.shutdown()
    except Exception:
        pass
    os._exit(code)


class AutoStop:
    def __init__(self, minutes, on_stop, grace=10.0, exit_fn=hard_exit):
        self.minutes = float(minutes)
        self.on_stop = on_stop            # callable(reason): stops the bot
        self.grace = float(grace)
        self.exit_fn = exit_fn
        self.deadline = None
        self._cancel = threading.Event()
        self.fired = threading.Event()
        self._thread = None

    def start(self, started_at=None):
        started_at = time.monotonic() if started_at is None else started_at
        self.deadline = started_at + self.minutes * 60.0
        stop_clock = time.strftime("%H:%M:%S", time.localtime(time.time() + (self.deadline - time.monotonic())))
        ui.info("autoStop on: the bot stops at %s (after %s min)" % (stop_clock, ("%g" % self.minutes)))
        self._thread = threading.Thread(target=self._run, name="autostop", daemon=True)
        self._thread.start()
        return self

    def cancel(self):
        self._cancel.set()

    def _run(self):
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._cancel.wait(min(remaining, 1.0)):
                return
        self.fired.set()
        log.info("autoStop: reached %g min, stopping", self.minutes)
        ui.info("autoStop: reached %g min, stopping" % self.minutes)
        try:
            self.on_stop("autoStop")
        except Exception:
            log.exception("autoStop: stopping the bot failed")
        # main normally exits within a second or two and this daemon thread dies with the process;
        # if the process is still here after the grace time, end it anyway
        time.sleep(self.grace)
        log.warning("autoStop: the process did not end within %.0f s, forcing exit", self.grace)
        self.exit_fn(0)

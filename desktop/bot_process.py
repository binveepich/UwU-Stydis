"""Runs the bot (`main.py --worker`) as a process of its own, so a bot that fails or exits never closes the app.

There is exactly one account and one bot: start() does nothing while a bot runs, and the bot process itself refuses to
start next to another one (utils/single_instance.py).
"""
import collections
import json
import os
import subprocess
import sys
import threading

from core.app_link import MARK
from core.log import get_logger
from utils.paths import resource_path

log = get_logger("desktop")

STOP_SECONDS = 15.0         # the bot forces its own exit after 10 s, see main.stop_from_app
OUTPUT_LINES = 200


def worker_command():
    """A packaged app starts itself again: there is no Python and no main.py next to it."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--worker"]
    return [sys.executable, resource_path("main.py"), "--worker"]


class BotProcess:
    def __init__(self, command=None, on_message=None):
        """on_message(dict) gets what the bot sends with core/app_link.send(), on the thread that reads its output."""
        self._command = command or worker_command()
        self._on_message = on_message
        self._lock = threading.RLock()
        self._process = None
        self._reader = None
        self._output = collections.deque(maxlen=OUTPUT_LINES)

    @property
    def running(self):
        with self._lock:
            return self._process is not None and self._process.poll() is None

    @property
    def exit_code(self):
        """The exit code of the last run (SETTINGS_GUIDE.md section 19). None while it runs or before the first run."""
        with self._lock:
            return None if self._process is None else self._process.poll()

    def output(self):
        """The last console lines of the current or last run. The bot has already removed secrets from its log lines."""
        return list(self._output)

    def start(self):
        """Start the bot. False when it is already running."""
        with self._lock:
            if self.running:
                return False
            self._close_input()
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            self._output = collections.deque(maxlen=OUTPUT_LINES)
            self._process = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"),
                **options)
            # always read: a full pipe would block the bot
            self._reader = threading.Thread(target=self._read, args=(self._process.stdout, self._output),
                                            name="bot-output", daemon=True)
            self._reader.start()
            return True

    def resume(self):
        """Continue after the no-reply pause. False when no bot runs."""
        return self._tell("resume")

    def captcha_solved(self):
        """The person says the captcha is solved. False when no bot runs."""
        return self._tell("captcha_solved")

    def _tell(self, name):
        with self._lock:
            return self.running and self._send(name)

    def stop(self, timeout=STOP_SECONDS):
        """Stop the bot and wait for its end; it is killed when `timeout` passes. Returns the exit code."""
        with self._lock:
            process, reader = self._process, self._reader
            if process is None:
                return None
            if process.poll() is None:
                self._send("stop")
            self._close_input()
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        reader.join(1.0)
        return process.returncode

    def _send(self, command):
        try:
            self._process.stdin.write(command + "\n")
            self._process.stdin.flush()
            return True
        except (OSError, ValueError):       # it ended in the meantime
            return False

    def _close_input(self):
        if self._process is not None:
            try:
                self._process.stdin.close()
            except OSError:
                pass

    def _read(self, stream, output):
        with stream:
            for line in stream:
                line = line.rstrip("\r\n")
                if line.startswith(MARK):
                    self._deliver(line[len(MARK):])
                elif line:
                    output.append(line)

    def _deliver(self, text):
        try:
            message = json.loads(text)
            if self._on_message is not None:
                self._on_message(message)
        except Exception:                   # reading must go on: a full pipe would block the bot
            log.exception("a message from the bot could not be handled")

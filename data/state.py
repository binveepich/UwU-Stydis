"""Small persistent state (data/state.json): what must survive a restart.

    daily_next_ts / last_daily_ok_ts   - epoch seconds, so a restart never re-sends `owo daily` too early
    daily_tries_day / daily_tries      - how many times daily was attempted on that local day
    build_number / build_number_ts     - last Discord client build number that was scraped successfully
    lifetime                           - commands sent since the first run, per command
    session                            - counters of the current run (reset at start)
    sender_timing                      - persisted command cooldowns and server retry wait

Writes are atomic (.tmp + os.replace). A corrupt file is renamed to state.json.corrupt and a fresh one is started.
"""
import json
import os
import threading
import time

from core.log import get_logger

log = get_logger("state")

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")


def _fresh():
    return {
        "version": 1,
        "daily_next_ts": 0,
        "last_daily_ok_ts": 0,
        "daily_tries_day": "",
        "daily_tries": 0,
        "build_number": None,
        "build_number_ts": None,
        "lifetime": {},
        "session": {},
        "sender_timing": {},
    }


class StateStore:
    def __init__(self, path=None):
        self.path = path or DEFAULT_PATH
        self._lock = threading.RLock()
        self._dirty = False
        self._last_save = 0.0
        self.data = self._load()
        self.reset_session()

    # ---- loading / saving -------------------------------------------------------------
    def _load(self):
        if not os.path.exists(self.path):
            return _fresh()
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("state file is not a JSON object")
            merged = _fresh()
            merged.update(data)
            if not isinstance(merged.get("lifetime"), dict):
                merged["lifetime"] = {}
            return merged
        except Exception as exc:
            dst = self.path + ".corrupt"
            try:
                os.replace(self.path, dst)
                moved = "renamed to %s" % os.path.basename(dst)
            except OSError as move_exc:
                moved = "could not be renamed (%s)" % type(move_exc).__name__
            log.warning("state file %s is unreadable (%s: %s): %s, starting with a fresh state",
                        os.path.basename(self.path), type(exc).__name__, exc, moved)
            return _fresh()

    def save(self):
        with self._lock:
            tmp = self.path + ".tmp"
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                os.replace(tmp, self.path)
                self._dirty = False
                self._last_save = time.monotonic()
                return True
            except OSError:
                log.exception("could not write %s", self.path)
                return False

    def flush(self, min_interval=0.0):
        """Save when something changed (and at least `min_interval` seconds since the last save)."""
        with self._lock:
            if self._dirty and time.monotonic() - self._last_save >= min_interval:
                self.save()

    # ---- access -----------------------------------------------------------------------
    def get(self, key, default=None):
        with self._lock:
            value = self.data.get(key, default)
            return default if value is None else value

    def set(self, **kwargs):
        with self._lock:
            self.data.update(kwargs)
            self._dirty = True
            return self.save()

    def reset_session(self):
        with self._lock:
            self.data["session"] = {"started_ts": time.time(), "commands": {}}
            self._dirty = True

    def count(self, kind):
        """One command of this kind was sent."""
        with self._lock:
            life = self.data["lifetime"]
            life[kind] = int(life.get(kind, 0)) + 1
            sess = self.data["session"].setdefault("commands", {})
            sess[kind] = int(sess.get(kind, 0)) + 1
            self._dirty = True

    def session_count(self, kind):
        with self._lock:
            return int(self.data["session"].get("commands", {}).get(kind, 0))

    def session_counts(self):
        with self._lock:
            return dict(self.data["session"].get("commands", {}))

    # ---- build number -----------------------------------------------------------------
    def saved_build_number(self):
        with self._lock:
            n = self.data.get("build_number")
            return int(n) if isinstance(n, int) and n > 0 else None

    def save_build_number(self, number):
        self.set(build_number=int(number), build_number_ts=time.time())

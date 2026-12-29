"""Phase 5: per-episode block file (human-readable) + the shared debug-settings reader.

One file per captcha episode, gated by the ``captcha.episode_log`` block::

    {"enabled": true, "dir": "logs/captcha", "maxFileMB": 20, "maxFiles": 5}

File name (Q-BLOCK-FILE=a)::

    logs/captcha/run_<YYYYmmdd_HHMMSS>_<account>_<episode_id>_<RESOLVED|FAILED>.txt

The episode is written to a ``.tmp`` file while it runs and renamed with its outcome at the end.
Content: every ``[captcha*]`` log line produced during the episode, prefixed with an ISO
timestamp and the account.

Rules:
  * a directly constructed ``CaptchaConfig`` (no ``source`` path) writes nothing -- tests and
    tooling never drop files into the repository;
  * every failure is caught and downgraded to a warning -- observability must never fail an
    episode;
  * lines are passed through ``core.log.redact`` before they are written.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, Optional

from .base import log_warn

try:                                    # shape + literal redaction; keep the module importable alone
    from core.log import redact
except Exception:                       # pragma: no cover - standalone tooling/tests
    def redact(text):
        return text

DEFAULT_DIR = os.path.join("logs", "captcha")
DEFAULT_MAX_FILE_MB = 20
DEFAULT_MAX_FILES = 5
_TRACE_LOGGERS = ("owo.captcha", "captcha")

_SETTINGS_CACHE: Dict[str, Dict[str, Any]] = {}


def _base_dir() -> str:
    try:
        from .config_loader import BASE_DIR
        return BASE_DIR
    except Exception:                   # pragma: no cover - defensive
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def debug_settings(cfg, key: str) -> Dict[str, Any]:
    """``captcha.<key>`` from the config file behind ``cfg`` (cached per path). Never raises."""
    path = str(getattr(cfg, "source", "") or "")
    if not path:
        return {}
    if path not in _SETTINGS_CACHE:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            block = raw.get("captcha") if isinstance(raw, dict) else None
            _SETTINGS_CACHE[path] = block if isinstance(block, dict) else {}
        except Exception:
            _SETTINGS_CACHE[path] = {}
    block = _SETTINGS_CACHE[path].get(key)
    return block if isinstance(block, dict) else {}


def resolve_dir(cfg, settings: Dict[str, Any]) -> str:
    directory = str(settings.get("dir") or DEFAULT_DIR)
    return directory if os.path.isabs(directory) else os.path.join(_base_dir(), directory)


def prune(directory: str, suffix: str, max_files: int) -> None:
    """Keep the newest ``max_files`` files ending in ``suffix`` (best effort)."""
    try:
        names = [name for name in os.listdir(directory) if name.endswith(suffix)]
        names.sort(key=lambda name: os.path.getmtime(os.path.join(directory, name)))
        while max_files > 0 and len(names) > max_files:
            os.remove(os.path.join(directory, names.pop(0)))
    except Exception:
        pass


def _max_files(settings: Dict[str, Any]) -> int:
    try:
        return int(settings.get("maxFiles", DEFAULT_MAX_FILES))
    except (TypeError, ValueError):
        return DEFAULT_MAX_FILES


def _max_bytes(settings: Dict[str, Any]) -> int:
    try:
        return int(float(settings.get("maxFileMB", DEFAULT_MAX_FILE_MB)) * 1024 * 1024)
    except (TypeError, ValueError):
        return DEFAULT_MAX_FILE_MB * 1024 * 1024


class _EpisodeHandler(logging.Handler):
    """Forwards every captcha log record into the episode file (never raises)."""

    def __init__(self, writer):
        super().__init__()
        self._writer = writer

    def emit(self, record):
        try:
            self._writer(self.format(record))
        except Exception:
            pass


class EpisodeLog:
    """Per-episode block file. ``start()`` is a no-op unless the feature is enabled."""

    def __init__(self, cfg, episode_id: str, account: str = "", now: Optional[float] = None):
        self.episode_id = str(episode_id or "")
        self.account = str(account or "") or "unknown"
        self.settings = debug_settings(cfg, "episode_log")
        # No config file -> nothing to persist (keeps tests/tools from writing into the repo).
        # No ``episode_log`` block -> the feature is "not configured" and stays off; when the
        # block exists, ``enabled`` defaults to true (the shipped config sets it explicitly).
        self.enabled = bool(getattr(cfg, "source", "")) and bool(self.settings) and bool(
            self.settings.get("enabled", True))
        self.directory = resolve_dir(cfg, self.settings)
        self._max_files = _max_files(self.settings)
        self._max_bytes = _max_bytes(self.settings)
        self._stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
        self._tmp_path = ""
        self._final_suffix = ""
        self._handle = None
        self._handler = None

    # ---- lifecycle ---------------------------------------------------------------------
    def start(self) -> "EpisodeLog":
        if not self.enabled:
            return self
        try:
            os.makedirs(self.directory, exist_ok=True)
            prune(self.directory, ".txt", self._max_files)
            self._tmp_path = os.path.join(
                self.directory,
                "run_%s_%s_%s_.tmp" % (self._stamp, self.account, self.episode_id))
            self._handle = open(self._tmp_path, "a", encoding="utf-8")
            self._handler = _EpisodeHandler(self._write_line)
            self._handler.setFormatter(logging.Formatter("%(message)s"))
            for name in _TRACE_LOGGERS:
                logging.getLogger(name).addHandler(self._handler)
        except Exception as exc:
            log_warn("[captcha] episode log disabled (%s)" % type(exc).__name__)
            self.enabled = False
            self._detach()
        return self

    def finish(self, outcome: str) -> None:
        self._detach()
        if not self.enabled or not self._tmp_path:
            return
        final = os.path.join(
            self.directory,
            "run_%s_%s_%s_%s.txt" % (self._stamp, self.account, self.episode_id,
                                     str(outcome or "FAILED").upper()))
        try:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
            os.replace(self._tmp_path, final)
            prune(self.directory, ".txt", self._max_files)      # keep the newest maxFiles
        except Exception as exc:
            log_warn("[captcha] episode log rename failed (%s)" % type(exc).__name__)

    def _detach(self) -> None:
        if self._handler is None:
            return
        for name in _TRACE_LOGGERS:
            try:
                logging.getLogger(name).removeHandler(self._handler)
            except Exception:
                pass
        self._handler = None
        if self._handle is not None:
            try:
                self._handle.close()
            except Exception:
                pass
            self._handle = None

    # ---- writing -----------------------------------------------------------------------
    def _write_line(self, message: str) -> None:
        if self._handle is None:
            return
        line = "%s | %s | %s\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            self.account,
            redact(str(message)))
        try:
            if self._max_bytes > 0 and self._handle.tell() >= self._max_bytes:
                return                      # hard size cap for this episode: stop writing
            self._handle.write(line)
            self._handle.flush()
        except Exception:
            pass

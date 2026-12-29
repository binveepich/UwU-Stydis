"""Phase 5: per-episode trace file (JSON Lines), gated by ``captcha.trace``::

    {"enabled": false, "dir": "logs/captcha", "maxFileMB": 20, "maxFiles": 5}

One JSON object per line, one file per episode: ``<episode_id>.jsonl``::

    {"ts": "<iso>", "episode_id": "...", "provider": "...", "event": "attempt_start",
     "detail": {...}}

Event names: ``attempt_start``, ``attempt_end``, ``verify``, ``billing``, ``probe``.
Every line is redacted **before** it is written; every failure is downgraded to a warning so
tracing can never fail an episode.
"""
from __future__ import annotations

import datetime
import json
import os
from typing import Any, Dict, Optional

from .base import log_warn
from .episode_log import (
    DEFAULT_DIR,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_FILE_MB,
    debug_settings,
    prune,
    resolve_dir,
)

try:                                    # shape + literal redaction
    from core.log import redact
except Exception:                       # pragma: no cover - standalone tooling/tests
    def redact(text):
        return text


def _iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


class EpisodeTrace:
    """One JSONL line per event; disabled unless ``captcha.trace.enabled`` is true."""

    def __init__(self, cfg, episode_id: str):
        self.episode_id = str(episode_id or "")
        self.settings = debug_settings(cfg, "trace")
        self.enabled = bool(self.settings.get("enabled", False))
        self.directory = resolve_dir(cfg, self.settings)
        self._max_files = self._int_setting("maxFiles", DEFAULT_MAX_FILES)
        self._max_bytes = int(self._int_setting("maxFileMB", DEFAULT_MAX_FILE_MB) * 1024 * 1024)
        self._handle = None

    def _int_setting(self, key: str, default: float) -> int:
        try:
            return int(self.settings.get(key, default))
        except (TypeError, ValueError):
            return int(default)

    # ---- lifecycle ---------------------------------------------------------------------
    def start(self) -> "EpisodeTrace":
        if not self.enabled:
            return self
        try:
            os.makedirs(self.directory, exist_ok=True)
            prune(self.directory, ".jsonl", self._max_files)
            path = os.path.join(self.directory, "%s.jsonl" % (self.episode_id or "episode"))
            self._handle = open(path, "a", encoding="utf-8")
        except Exception as exc:
            log_warn("[captcha] episode trace disabled (%s)" % type(exc).__name__)
            self.enabled = False
        return self

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except Exception:
                pass
            self._handle = None
        if self.enabled:
            prune(self.directory, ".jsonl", self._max_files)    # keep the newest maxFiles

    # ---- events ------------------------------------------------------------------------
    def write(self, provider: Optional[str], event: str,
              detail: Optional[Dict[str, Any]] = None) -> None:
        if not self.enabled or self._handle is None:
            return
        try:
            if self._max_bytes > 0 and self._handle.tell() >= self._max_bytes:
                return                      # hard size cap for this episode: stop writing
            line = json.dumps({
                "ts": _iso(),
                "episode_id": self.episode_id,
                "provider": provider,
                "event": str(event),
                "detail": detail or {},
            }, ensure_ascii=False, default=str)
            self._handle.write(redact(line) + "\n")
            self._handle.flush()
        except Exception:
            pass

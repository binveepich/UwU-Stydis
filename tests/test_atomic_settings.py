"""p17 (P1.2): settings.json is written atomically (<file>.tmp, then os.replace).

Only tmp_path is used; the real settings.json is never touched. No .bakN backup is written any more (p19)
so these tests write nothing but their own temp files.
"""
import json
import os

import pytest

import data.config as config_module
from data.config import Config, SettingsEditor, _atomic_write_json


class FakeLog:
    """Stands in for the config module's logger and records (level, text) pairs."""

    def __init__(self):
        self.calls = []

    def _rec(self, level, msg, *args):
        self.calls.append((level, msg % args if args else msg))

    def debug(self, msg, *args):
        self._rec("debug", msg, *args)

    def info(self, msg, *args):
        self._rec("info", msg, *args)

    def warning(self, msg, *args):
        self._rec("warning", msg, *args)

    def error(self, msg, *args):
        self._rec("error", msg, *args)

    def exception(self, msg, *args):
        self._rec("exception", msg, *args)


def _boom(*args, **kwargs):
    raise OSError("simulated failure during os.replace")


@pytest.fixture(autouse=True)
def _no_bak_file(tmp_path):
    """p19: no settings backup (settings.json.bakN) is written any more. After each test none may exist in tmp_path."""
    yield
    assert not list(tmp_path.glob("settings.json.bak*")), "a settings.json.bak file was written"


@pytest.fixture
def settings_path(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"token": "", "channel": "", "command_prefix": "owo "}, indent=2), encoding="utf-8")
    return str(path)


def test_w1_helper_writes_content_and_leaves_no_tmp(tmp_path):
    target = tmp_path / "x.json"
    _atomic_write_json(str(target), {"a": 1, "b": [1, 2]})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1, "b": [1, 2]}
    assert not (tmp_path / "x.json.tmp").exists()


def test_w1b_indent_argument_is_kept(tmp_path):
    target = tmp_path / "x.json"
    _atomic_write_json(str(target), {"a": 1}, indent="  ")
    assert target.read_text(encoding="utf-8").splitlines()[1] == '  "a": 1'


def test_w2_failed_replace_keeps_old_file_on_save(settings_path, monkeypatch):
    cfg = Config(settings_path)
    before = open(settings_path, encoding="utf-8").read()
    cfg.data["command_prefix"] = "o "
    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError):
        cfg._save()
    assert open(settings_path, encoding="utf-8").read() == before
    assert not os.path.exists(settings_path + ".tmp")


def test_w2_failed_replace_keeps_old_file_on_dashboard_write(settings_path, monkeypatch):
    cfg = Config(settings_path)
    before = open(settings_path, encoding="utf-8").read()
    monkeypatch.setattr(os, "replace", _boom)
    ok, errors, applied, notes = SettingsEditor(cfg).apply({"log_level": "DEBUG"})
    assert ok is False
    assert errors == ["could not write settings.json (OSError)"]
    assert applied == []
    assert open(settings_path, encoding="utf-8").read() == before
    assert not os.path.exists(settings_path + ".tmp")


def test_w3_leftover_tmp_is_removed_at_startup_with_warning(settings_path, monkeypatch):
    fake = FakeLog()
    monkeypatch.setattr(config_module, "log", fake)
    leftover = settings_path + ".tmp"
    with open(leftover, "w", encoding="utf-8") as f:
        f.write('{"token": "half')                                   # a cut-off write
    cfg = Config(settings_path)
    assert not os.path.exists(leftover)
    assert ("warning", "sys config: removed leftover settings.json.tmp") in fake.calls
    assert cfg.token == ""                                           # the real file was read, not the leftover


def test_w4_vietnamese_text_round_trips_through_dashboard_write(settings_path):
    cfg = Config(settings_path)
    ok, errors, applied, notes = SettingsEditor(cfg).apply({"sell.types": "tất cả"})
    assert ok is True, errors
    raw = open(settings_path, encoding="utf-8").read()
    assert "tất cả" in raw                                           # written as UTF-8, not \u escapes
    assert json.loads(raw)["sell"]["types"] == "tất cả"
    assert not os.path.exists(settings_path + ".tmp")


def test_migrate_legacy_minutes_to_seconds_once_without_overwriting_new_values(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "token": "", "channel": "", "auto_stop_minutes": 2.5,
        "deep_sleep": {"work_minutes": [1, 2], "sleep_minutes": [2, 4], "sleep_seconds": [5, 10]},
    }), encoding="utf-8")
    cfg = Config(str(path))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert cfg.auto_stop_seconds == 150
    assert cfg.deep_sleep["work_seconds"] == (60, 120)
    assert cfg.deep_sleep["sleep_seconds"] == (5, 10)
    assert "auto_stop_minutes" not in saved
    assert "work_minutes" not in saved["deep_sleep"]
    assert "sleep_minutes" not in saved["deep_sleep"]
    assert Config(str(path)).auto_stop_seconds == 150


def test_cooldown_editor_rejects_below_floor_but_accepts_larger_seconds(settings_path):
    cfg = Config(settings_path)
    editor = SettingsEditor(cfg)
    ok, errors, _, _ = editor.apply({"cooldowns.hunt_seconds": 14.99, "cooldowns.pray_curse_seconds": 299})
    assert not ok and len(errors) == 2
    assert cfg.command_cooldowns == {"hunt": 15, "battle": 15, "pray_curse": 300}
    ok, errors, _, _ = editor.apply({"cooldowns.hunt_seconds": 25.5, "cooldowns.battle_seconds": 1800})
    assert ok and not errors
    assert cfg.command_cooldowns == {"hunt": 25.5, "battle": 1800, "pray_curse": 300}

"""Where files live: from source, in a packaged app, and with STYDIS_DATA_DIR."""
import os
import subprocess
import sys

import pytest

from utils import paths

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def no_override(monkeypatch):
    monkeypatch.delenv(paths.DATA_DIR_VARIABLE, raising=False)


def test_from_source_the_data_stays_in_the_project_folder():
    assert paths.find_data_dir() == ROOT


def test_a_packaged_app_keeps_the_data_outside_the_program(monkeypatch, workdir):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_DATA_HOME", workdir)
    assert paths.find_data_dir() == os.path.join(workdir, "UwU-Stydis")


def test_the_variable_wins(monkeypatch, workdir):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv(paths.DATA_DIR_VARIABLE, workdir)
    assert paths.find_data_dir() == os.path.abspath(workdir)


def test_shipped_files_are_found():
    assert os.path.isfile(paths.resource_path("data", "quotes.txt"))


def test_every_user_file_moves_with_the_data_dir(workdir):
    code = ("from core import banner, channels, log, webhook\nfrom data import state\nfrom modules import exp\n"
            "print(banner.SETTINGS_FILE, channels.DM_CACHE_PATH, log.LOG_DIR, webhook.RESULT_PATH, webhook.CAPTCHA_JSON,"
            " state.DEFAULT_PATH, exp.QUOTES_FILE, sep='\\n')")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                            env=dict(os.environ, STYDIS_DATA_DIR=workdir, PYTHONIOENCODING="utf-8"), timeout=60)
    assert result.returncode == 0, result.stderr
    *user_files, quotes = result.stdout.splitlines()
    assert user_files == [os.path.join(os.path.abspath(workdir), *parts) for parts in (
        ("settings.json",), ("data", "dm_channels.json"), ("logs",), ("data", "captcha_result.json"),
        ("config", "captcha.json"), ("data", "state.json"))]
    assert quotes == os.path.join(ROOT, "data", "quotes.txt")

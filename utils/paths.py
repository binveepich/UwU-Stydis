"""The one place that decides where files live.

RESOURCE_DIR  files shipped with the program (quotes.txt, ...). Read-only.
DATA_DIR      files of this user: settings.json, data/, logs/, config/.
                * from source: the project folder, as before
                * packaged app: a folder of the Windows user, so replacing the program keeps them
                * STYDIS_DATA_DIR, when set, wins over both
"""
import os
import sys

APP_NAME = "UwU-Stydis"
DATA_DIR_VARIABLE = "STYDIS_DATA_DIR"

# In a PyInstaller build __file__ is inside the unpacked program folder, so this also finds the shipped files there.
RESOURCE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def user_dir():
    """The folder of this app for the current user of the computer. It is not created here."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, APP_NAME)


def find_data_dir():
    override = os.environ.get(DATA_DIR_VARIABLE, "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return user_dir() if getattr(sys, "frozen", False) else RESOURCE_DIR


DATA_DIR = find_data_dir()


def data_path(*parts):
    return os.path.join(DATA_DIR, *parts)


def resource_path(*parts):
    return os.path.join(RESOURCE_DIR, *parts)


SETTINGS_FILE = data_path("settings.json")

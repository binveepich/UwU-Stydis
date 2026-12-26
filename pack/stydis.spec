# PyInstaller recipe of the Windows app. Run it through pack/build.py.
import os
import sys

ROOT = os.path.dirname(SPECPATH)
sys.path.insert(0, SPECPATH)
from build import own_modules  # noqa: E402

analysis = Analysis(
    [os.path.join(ROOT, "app.py")],
    pathex=[ROOT],                                  # the discum/ of this project, never an installed one
    # Every shipped file is named here: nothing of the person who builds (settings.json, data/, logs/) can slip in.
    datas=[
        (os.path.join(ROOT, "data", "quotes.txt"), "data"),
        (os.path.join(ROOT, "web", "templates"), os.path.join("web", "templates")),
        (os.path.join(ROOT, "web", "static"), os.path.join("web", "static")),
    ],
    # discum loads its parts by name, so PyInstaller cannot see them: name every module of this project
    hiddenimports=own_modules(),
    excludes=["tkinter", "pytest", "setuptools", "pip", "PyInstaller", "gi", "qtpy", "PyQt5", "PyQt6", "PySide2", "PySide6",
              "cefpython3"],
)

exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    # a packaged program ignores the PYTHON... variables that desktop/bot_process.py sets for its bot
    [("X utf8=1", None, "OPTION"), ("u", None, "OPTION")],
    exclude_binaries=True,
    name="Stydis",
    console=False,
    upx=False,                                      # packed programs are often taken for a virus
    icon=os.path.join(SPECPATH, "stydis.ico"),
    version=os.environ["STYDIS_VERSION_FILE"],
)

COLLECT(exe, analysis.binaries, analysis.datas, upx=False, name="Stydis")

"""The packaging script, without building: that takes PyInstaller and half a minute."""
import hashlib
import os
import shutil
import subprocess
import threading
import types
import zipfile
from xml.etree import ElementTree

import pytest

from desktop import window
from pack import build


def test_every_python_file_of_the_app_is_named():
    names = build.own_modules()
    assert {"main", "core", "core.bot", "desktop.window", "web.server"} <= set(names)
    assert "discum.gateway.messages.parse" in names            # loaded by name: PyInstaller does not see it
    assert not [name for name in names if name.startswith(("tests", "pack", "tools"))]


def test_a_module_that_was_left_out_is_noticed(monkeypatch):
    packed = [("Stydis.exe/" + name, b"") for name in build.own_modules()]
    monkeypatch.setattr(build, "contents", lambda app: packed)
    assert build.missing_modules("app") == []
    packed.remove(("Stydis.exe/discum.messages.messages", b""))
    assert build.missing_modules("app") == ["discum.messages.messages"]


@pytest.mark.parametrize("name, data", [
    ("settings.json", b"{}"), (os.path.join("data", "State.json"), b"{}"),
    ("Stydis.exe/core.bot", rb"x c:\homes\SomeBody\bot.py"), ("a.pyd", b"C:/homes/somebody/lib"),
    ("a.txt", rb'"C:\\homes\\somebody"'), ("a.dll", "somebody".encode("utf-16-le"))])
def test_private_content_is_found(monkeypatch, name, data):
    monkeypatch.setattr(build, "contents", lambda app: [("fine.txt", b"settings.json"), (name, data)])
    assert build.private_content("app", {r"C:\homes\somebody", "somebody"}) == [name]


def test_the_zip_has_one_folder_and_a_matching_checksum(workdir):
    app = os.path.join(workdir, "app")
    os.makedirs(os.path.join(app, "_internal"))
    for name in ("Stydis.exe", os.path.join("_internal", "a.dll")):
        with open(os.path.join(app, name), "wb") as f:
            f.write(b"x")
    path = os.path.join(workdir, "s.zip")
    digest = build.make_zip(app, path)
    with zipfile.ZipFile(path) as z:
        assert sorted(z.namelist()) == ["Stydis/Stydis.exe", "Stydis/_internal/a.dll"]
    with open(path, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == digest
    with open(path + ".sha256") as f:
        assert f.read() == digest + "  s.zip\n"


CLEAN = {"rev-parse": "", "status": "", "ls-files": "data/state.json\ncore/__pycache__/bot.cpython-313.pyc", "branch": "origin/main"}


@pytest.mark.parametrize("change, commit", [
    ({}, "abc"), ({"status": " M app.py"}, None), ({"rev-parse": "sub/"}, None), ({"branch": ""}, None),
    ({"ls-files": "web/static/my.key"}, None), ({"ls-files": "core/local.py"}, None), ({"ls-files": None}, None)])
def test_only_published_files_have_a_source_link(monkeypatch, change, commit):
    answers = {**CLEAN, **change}
    monkeypatch.setattr(build, "git", lambda *args: "abc" if args == ("rev-parse", "HEAD") else answers[args[0]])
    assert build.find_commit() == commit


def test_git_gives_names_with_vietnamese_letters_as_they_are(monkeypatch, workdir):
    if shutil.which("git") is None:
        pytest.skip("needs git")
    monkeypatch.setattr(build, "ROOT", os.path.abspath(workdir))
    subprocess.run(["git", "init", "-q", workdir], check=True)
    os.makedirs(os.path.join(workdir, "web", "static"))
    with open(os.path.join(workdir, "web", "static", "khóa.key"), "w"):
        pass
    assert build.git("ls-files", "--others", "--", "web") == "web/static/khóa.key"      # find_commit reads these names


def test_the_license_of_the_unicode_data_is_there():
    with open(os.path.join(build.HERE, "licenses", "Python-bundled-software.txt"), encoding="utf-8") as f:
        assert "UNICODE LICENSE V3" in f.read()


def test_accented_capitals_are_found(monkeypatch):
    home = "C:\\homes\\Đặng Ánh"
    monkeypatch.setattr(build, "contents", lambda app: [("a", home.encode()), ("b", home.encode("utf-16-le")), ("c", b"x")])
    assert build.private_content("app", {home}) == ["a", "b"]


def test_a_component_without_a_license_text_stops_the_build(monkeypatch, workdir):
    meta = {"License": "MIT"}
    package = types.SimpleNamespace(name="nolicense", version="1", files=[], metadata=types.SimpleNamespace(
        get=meta.get, get_all=lambda key, default: default))
    monkeypatch.setattr(build, "shipped_packages", lambda: [])
    monkeypatch.setattr(build.importlib.metadata, "distribution", lambda name: package)
    with pytest.raises(SystemExit, match="nolicense"):
        build.copy_licenses(os.path.join(workdir, "licenses"))


def test_the_net_libraries_of_a_downloaded_zip_may_load():
    root = ElementTree.parse(os.path.join(build.HERE, "Stydis.exe.config")).getroot()
    assert root.find("runtime/loadFromRemoteSources").get("enabled") == "true"


@pytest.mark.parametrize("closed, messages", [(True, 0), (False, 1)])
def test_a_window_without_a_page_does_not_keep_the_program_running(monkeypatch, closed, messages):
    said, destroyed = [], []
    events = types.SimpleNamespace(loaded=threading.Event(), closed=threading.Event())
    if closed:
        events.closed.set()
    monkeypatch.setattr(window, "PAGE_WAIT", 30.0 if closed else 0.0)
    monkeypatch.setattr(window, "message", said.append)
    thread = threading.Thread(target=window.watch_first_page, daemon=True,
                              args=(types.SimpleNamespace(events=events, destroy=lambda: destroyed.append(1)),))
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and (len(said), len(destroyed)) == (messages, messages)

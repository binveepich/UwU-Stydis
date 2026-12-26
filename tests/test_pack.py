"""The packaging script, without building: that takes PyInstaller and half a minute."""
import hashlib
import os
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


@pytest.mark.parametrize("answers, commit", [
    ({"rev-parse --show-prefix": "", "status --porcelain": "", "rev-parse HEAD": "abc"}, "abc"),
    ({"rev-parse --show-prefix": "", "status --porcelain": " M app.py", "rev-parse HEAD": "abc"}, None),
    ({"rev-parse --show-prefix": "sub/", "status --porcelain": "", "rev-parse HEAD": "abc"}, None),
    ({}, None)])
def test_only_committed_files_have_a_source_link(monkeypatch, answers, commit):
    monkeypatch.setattr(build, "git", lambda *args: answers.get(" ".join(args)))
    assert build.find_commit() == commit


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

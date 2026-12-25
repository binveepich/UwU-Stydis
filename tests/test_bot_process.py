"""One account, one bot, in a process the desktop app can start and stop. Nothing here reaches Discord."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import types

import pytest

import main
from core import app_link
from core.bot import OwOBot
from desktop import bot_process
from desktop.bot_process import BotProcess
from utils import single_instance

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_BOT = """
import sys
print("started", flush=True)
for line in sys.stdin:
    print("got " + line.strip(), flush=True)
    if line.strip() == "stop":
        break
"""


def wait_until(condition, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def make_bot():
    bots = []

    def make(code=None):
        bots.append(BotProcess([sys.executable, "-c", code] if code else None))
        return bots[-1]
    yield make
    for bot in bots:
        bot.stop(timeout=0.1)


@pytest.fixture
def no_internet(monkeypatch):
    """A proxy on this computer that closes every connection at once, so requests fail without leaving the computer."""
    def refuse():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return              # the test is over
            connection.close()

    server = socket.create_server(("127.0.0.1", 0))
    use_proxy(monkeypatch, server)
    threading.Thread(target=refuse, daemon=True).start()
    yield
    server.close()


def use_proxy(monkeypatch, server):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:%d" % server.getsockname()[1])
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def own_folders(monkeypatch, workdir, no_internet):
    """main.py in a subprocess gets its own data and lock folders."""
    workdir = os.path.abspath(workdir)
    monkeypatch.setenv("STYDIS_DATA_DIR", os.path.join(workdir, "data-dir"))
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_DATA_HOME", workdir)
    return types.SimpleNamespace(data=os.path.join(workdir, "data-dir"),
                                 lock=os.path.join(workdir, "UwU-Stydis", "bot.lock"))


def write_settings(folders):
    os.makedirs(folders.data)
    with open(os.path.join(folders.data, "settings.json"), "w", encoding="utf-8") as f:
        json.dump({"token": "fake", "channel": "1234567890", "dashboard": {"enabled": False}}, f)


def read_log(folders):
    """The log file of the last run, "" while there is none."""
    logs = os.path.join(folders.data, "logs")
    try:
        with open(os.path.join(logs, "latest.txt"), encoding="utf-8") as f:
            name = f.read().strip()
        with open(os.path.join(logs, name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


# ---- one bot at a time ---------------------------------------------------------------------------------------------
def test_the_lock_is_taken_once_and_can_be_taken_again_after_release(workdir):
    path = os.path.join(workdir, "new", "bot.lock")
    first = single_instance.acquire(path)
    with pytest.raises(single_instance.AlreadyRunning):
        single_instance.acquire(path)
    first.close()
    single_instance.acquire(path).close()


def test_a_killed_process_leaves_no_lock_behind(workdir):
    path = os.path.join(workdir, "bot.lock")
    code = "import sys, time; from utils import single_instance as s; f = s.acquire(sys.argv[1]); print('held', flush=True); time.sleep(60)"
    holder = subprocess.Popen([sys.executable, "-c", code, path], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(single_instance.AlreadyRunning):
            single_instance.acquire(path)
    finally:
        holder.kill()
        holder.communicate()

    def free():
        try:
            single_instance.acquire(path).close()
            return True
        except single_instance.AlreadyRunning:
            return False
    assert wait_until(free)


def test_a_second_bot_exits_with_6_and_writes_nothing(own_folders, make_bot):
    held = single_instance.acquire(own_folders.lock)
    try:
        bot = make_bot()
        bot.start()
        assert wait_until(lambda: not bot.running)
        bot.stop()
        assert bot.exit_code == 6
        assert "already running" in "\n".join(bot.output())
        assert not os.path.exists(own_folders.data)
    finally:
        held.close()


# ---- the real bot process ------------------------------------------------------------------------------------------
def test_a_first_start_writes_the_settings_into_the_data_dir(own_folders, make_bot):
    bot = make_bot()
    bot.start()
    assert wait_until(lambda: not bot.running)
    assert bot.exit_code == 1                    # token and channel are still empty
    assert {"settings.json", "logs"} <= set(os.listdir(own_folders.data))


def test_stop_while_the_token_check_hangs(own_folders, make_bot, monkeypatch):
    write_settings(own_folders)
    with socket.create_server(("127.0.0.1", 0)) as silent:      # a proxy that accepts and never answers
        silent.settimeout(20)
        use_proxy(monkeypatch, silent)
        bot = make_bot()
        bot.start()
        connection, _ = silent.accept()
        with connection:
            assert bot.running
            assert bot.stop() == 0


@pytest.mark.parametrize("app_is_gone", [False, True])
def test_stop_while_waiting_for_discord(own_folders, make_bot, app_is_gone):
    write_settings(own_folders)
    bot = make_bot()
    bot.start()
    assert wait_until(lambda: "gateway started" in read_log(own_folders), 60)
    if app_is_gone:
        bot._close_input()
        assert wait_until(lambda: not bot.running)
    assert bot.stop() == 0
    assert "stopped from the app" in read_log(own_folders)


# ---- BotProcess ----------------------------------------------------------------------------------------------------
def test_start_stop_and_start_again(make_bot):
    bot = make_bot(FAKE_BOT)
    assert (bot.running, bot.exit_code, bot.stop()) == (False, None, None)
    for _ in range(2):
        assert bot.start()
        assert not bot.start()                   # one bot only
        assert bot.running and bot.exit_code is None
        assert bot.resume()
        assert bot.stop() == 0
        assert bot.output() == ["started", "got resume", "got stop"]
        assert not bot.running and not bot.resume()


def test_a_crash_is_reported_and_the_next_start_works(make_bot):
    bot = make_bot("import sys; print('broken'); sys.exit(3)")
    for _ in range(2):
        assert bot.start()
        assert wait_until(lambda: not bot.running)
        assert bot.stop() == 3
        assert (bot.exit_code, bot.output()) == (3, ["broken"])


def test_a_bot_that_does_not_stop_is_killed(make_bot):
    bot = make_bot("import time; time.sleep(60)")
    bot.start()
    assert bot.stop(timeout=0.2) != 0
    assert not bot.running


def test_a_packaged_app_starts_itself(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert bot_process.worker_command() == [sys.executable, "--worker"]


# ---- commands from the app -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("sent, expected", [
    (b"resume\nstop\nresume\n", ["resume", "stop"]),
    (b"resume\r\n", ["resume", "stop"]),         # closed without "stop": the app is gone
    (b"nonsense\n\n", ["stop"]),
])
def test_app_link_commands(sent, expected):
    seen = []
    read, write = os.pipe()
    thread = app_link.start(read, lambda: seen.append("stop"), lambda: seen.append("resume"))
    os.write(write, sent)
    os.close(write)
    thread.join(5)
    os.close(read)
    assert not thread.is_alive() and seen == expected


def test_a_stop_from_the_app_ends_the_bot_and_then_the_process(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "bot_instance", types.SimpleNamespace(request_stop=lambda *args: calls.append(args)))
    monkeypatch.setattr(main, "APP_STOP_GRACE", 0)
    monkeypatch.setattr(main, "hard_exit", lambda code: calls.append(code))
    thread = threading.Thread(target=main.stop_from_app)
    thread.start()
    thread.join(5)
    assert calls == [("stopped from the app", 0), 0]


def test_main_waits_until_a_stop_from_another_thread_has_saved_the_state():
    saved = []
    bot = OwOBot.__new__(OwOBot)
    bot.stop_event, bot.stop_finished, bot.stop_reason = threading.Event(), threading.Event(), None
    bot.config, bot.scheduler = types.SimpleNamespace(), None
    bot.sender = types.SimpleNamespace(stop=lambda: time.sleep(0.3), counts={})      # a send is in flight
    bot.state = types.SimpleNamespace(save=lambda: saved.append("state"))
    gateway = types.SimpleNamespace(close=lambda: saved.append("gateway"))
    bot.discord_bot = types.SimpleNamespace(gateway=gateway)
    threading.Thread(target=bot.request_stop, args=("stopped from the app", 0), daemon=True).start()
    assert wait_until(lambda: bot.stop_reason)
    assert not saved
    main.finish_stop(bot)
    assert saved == ["state", "gateway"]         # closing can take seconds on a dead network: the state goes first


def test_a_resume_from_the_app_ends_the_waiting_thread(monkeypatch):
    bot = OwOBot.__new__(OwOBot)
    bot.stop_event, bot.config, bot.scheduler = threading.Event(), types.SimpleNamespace(stopped=False), None
    bot._no_reply_lock, bot._no_reply_resume = threading.Lock(), threading.Event()
    bot._no_reply_paused, bot.no_reply_pauses = False, 0
    bot._captcha_lock, bot.captcha_flag = threading.Lock(), None
    calls = []
    bot.sender = types.SimpleNamespace(pause_rejecting=lambda reason: calls.append("pause"),
                                       reset_unanswered=lambda: None, resume=lambda reason: calls.append("resume"))
    monkeypatch.setattr(main, "bot_instance", bot)

    def waiting():
        return [t for t in threading.enumerate() if t.name == "no-reply-resume"]
    bot._pause_for_owner("paused")
    assert waiting()
    main.resume_from_app()
    assert wait_until(lambda: not waiting(), 5)
    assert calls == ["pause", "resume"]          # resumed once, not again by the thread

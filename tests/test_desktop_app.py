"""The Windows app without its window: the one account, the pages and the way to the bot. Nothing here reaches Discord."""
import json
import os
import sys
import threading
import time
import types

import pytest
import requests

from core import app_link, events
from core.bot import OwOBot
from data.config import Config
from desktop import account
from desktop.account import AccountError
from desktop.bot_process import BotProcess
from desktop.controller import Controller
from desktop.server import COOKIE, AppServer, create_desktop_app
from test_bot_process import no_internet, own_folders, read_log, wait_until, write_settings  # noqa: F401
from utils import secret_box
from web import bot_state
from web.server import build_status

TOKEN = "fake." + "x" * 30
CHANNEL = "123456789012345678"
UNREADABLE = secret_box.PREFIX + "AAAA"

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the app and the token encryption need Windows")


@pytest.fixture
def settings(workdir):
    return os.path.join(workdir, "settings.json")


def raw(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---- the token on disk ----------------------------------------------------------------------------------------------
def test_a_secret_can_be_read_back_and_plain_text_is_left_alone():
    box = secret_box.protect("héllo")
    assert secret_box.is_protected(box) and "llo" not in box
    assert secret_box.unprotect(box) == "héllo"
    assert secret_box.unprotect("typed by hand") == "typed by hand"


@pytest.mark.parametrize("damaged", ["dpapi:", "dpapi:not base64!", "dpapi:AAAA"])
def test_a_damaged_secret_is_an_error(damaged):
    with pytest.raises(secret_box.SecretError):
        secret_box.unprotect(damaged)


def test_the_token_is_saved_encrypted_and_the_bot_can_read_it(settings):
    account.save(settings, "  \"%s\" " % TOKEN, CHANNEL)
    assert TOKEN not in raw(settings)
    config = Config(settings)
    assert (config.token, config.channel) == (TOKEN, CHANNEL)
    assert account.view(settings) == {"has_token": True, "channel": CHANNEL}


def test_saving_keeps_the_other_settings_and_an_empty_token_keeps_the_old_one(settings):
    account.save(settings, TOKEN, CHANNEL)
    data = json.loads(raw(settings))
    data["command_prefix"] = "o"
    with open(settings, "w", encoding="utf-8") as f:
        json.dump(data, f)
    account.save(settings, "", CHANNEL[::-1])
    config = Config(settings)
    assert (config.token, config.channel, config.command_prefix) == (TOKEN, CHANNEL[::-1], "o")


def test_removing_leaves_no_account(settings):
    account.save(settings, TOKEN, CHANNEL)
    account.remove(settings)
    assert account.view(settings) == {"has_token": False, "channel": ""}
    assert not account.is_complete(settings)


@pytest.mark.parametrize("token, channel", [
    ("", CHANNEL), ("short", CHANNEL), (TOKEN + " x", CHANNEL), (TOKEN + "é", CHANNEL),
    (TOKEN, ""), (TOKEN, "general"), (TOKEN, "123"), (TOKEN, "١" * 18),
])
def test_a_wrong_account_is_refused_and_nothing_is_written(settings, token, channel):
    with pytest.raises(AccountError):
        account.save(settings, token, channel)
    assert not os.path.exists(settings)


def test_a_token_typed_by_hand_is_encrypted_once(settings):
    with open(settings, "w", encoding="utf-8") as f:
        json.dump({"token": TOKEN, "channel": int(CHANNEL)}, f)
    assert account.encrypt_plain_token(settings)
    assert TOKEN not in raw(settings)
    assert not account.encrypt_plain_token(settings)
    assert account.is_complete(settings) and Config(settings).token == TOKEN


def test_a_token_of_another_windows_user_counts_as_missing(settings):
    with open(settings, "w", encoding="utf-8") as f:
        json.dump(dict(token=UNREADABLE, channel=CHANNEL), f)
    assert Config(settings).token == ""
    assert account.view(settings)["has_token"] is False


def test_a_broken_settings_file_is_reported_and_not_overwritten(settings):
    with open(settings, "w", encoding="utf-8") as f:
        f.write("{oops")
    for action in (lambda: account.view(settings), lambda: account.save(settings, TOKEN, CHANNEL)):
        with pytest.raises(AccountError):
            action()
    assert raw(settings) == "{oops" and not account.is_complete(settings)


@pytest.mark.parametrize("status, body, expected", [
    (200, {"username": "meo"}, "meo"), (200, [], None), (401, {}, None), (500, {}, None), (None, None, None)])
def test_check_asks_discord_and_never_repeats_the_token(settings, monkeypatch, status, body, expected):
    def get(url, headers, timeout):
        assert headers["Authorization"] == TOKEN
        if status is None:
            raise requests.ConnectionError(TOKEN)
        return types.SimpleNamespace(status_code=status, ok=status == 200, json=lambda: body)
    monkeypatch.setattr(account.requests, "get", get)
    if expected:
        assert account.check(settings, TOKEN) == expected
    else:
        with pytest.raises(AccountError) as error:
            account.check(settings, TOKEN)
        assert TOKEN not in str(error.value)


# ---- the pages -------------------------------------------------------------------------------------------------------
class FakeBot:
    """Stands in for BotProcess."""

    def __init__(self):
        self.running, self.exit_code, self.calls = False, None, []

    def start(self):
        self.running, self.exit_code = True, None
        self.calls.append("start")
        return True

    def stop(self):
        self.running = False
        self.calls.append("stop")

    def resume(self):
        self.calls.append("resume")
        return self.running

    def captcha_solved(self):
        self.calls.append("captcha_solved")
        return self.running


@pytest.fixture
def controller(workdir):
    return Controller(bot=FakeBot(), data_dir=os.path.abspath(workdir))


@pytest.fixture
def pages(controller):
    opened = []
    app = create_desktop_app(controller, open_url=opened.append)
    client = app.test_client()
    client.opened = opened
    assert client.get("/open?key=" + app.extensions["open_key"], base_url="http://127.0.0.1").status_code == 303
    return client


def call(client, method, path, **options):
    return client.open(path, method=method, base_url="http://127.0.0.1", **options)


def test_nothing_is_served_without_the_cookie_of_the_window(controller):
    app = create_desktop_app(controller)
    client = app.test_client()
    assert call(client, "GET", "/open?key=wrong").status_code == 403
    for rule in app.url_map.iter_rules():
        if rule.rule == "/open":
            continue
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            path = rule.rule.replace("<path:filename>", "app.js")
            assert call(client, method, path, headers={"Cookie": COOKIE + "=wrong"}).status_code == 403, path
    key = app.extensions["open_key"]
    assert call(client, "GET", "/open?key=" + key).status_code == 303       # the wrong key did not use it up
    assert call(client, "GET", "/").status_code == 200
    assert call(app.test_client(), "GET", "/open?key=" + key).status_code == 403        # it works once


def test_another_site_or_host_name_is_refused(pages):
    assert call(pages, "POST", "/api/risk", headers={"Origin": "https://example.com"}).status_code == 403
    assert pages.get("/api/status", base_url="http://example.com").status_code in (400, 403)


def test_the_page_has_three_screens_and_no_dashboard_only_parts(pages):
    page = call(pages, "GET", "/").get_data(as_text=True)
    tabs = [name for name in ("overview", "account", "settings", "logs") if 'id="tab-btn-%s"' % name in page]
    assert tabs == ["overview", "account", "settings"]
    assert "desktop.js" in page and "data-desktop" in page
    sections = [section["section"] for section in call(pages, "GET", "/api/settings").json]
    assert "Gems" in sections and not {"Dashboard", "CLI"} & set(sections)
    count = sum(len(section["keys"]) for section in call(pages, "GET", "/api/settings").json)
    assert "Tìm trong %d cài đặt" % count in page


def test_the_account_can_be_entered_changed_and_removed(pages, controller):
    assert call(pages, "GET", "/api/account").json == {"has_token": False, "channel": ""}
    wrong = call(pages, "POST", "/api/account", json={"token": "x", "channel": CHANNEL})
    assert wrong.status_code == 400 and wrong.json["error"]
    assert call(pages, "POST", "/api/account", json={"token": TOKEN, "channel": CHANNEL}).status_code == 200
    answer = call(pages, "GET", "/api/account")
    assert answer.json == {"has_token": True, "channel": CHANNEL}
    assert TOKEN not in raw(controller.settings_file)
    assert call(pages, "DELETE", "/api/account").status_code == 200
    assert call(pages, "GET", "/api/account").json["has_token"] is False


def test_run_needs_the_notice_and_an_account(pages, controller):
    start = {"json": {"action": "start"}}
    assert call(pages, "POST", "/api/run", **start).status_code == 409
    call(pages, "POST", "/api/risk")
    assert call(pages, "POST", "/api/run", **start).status_code == 409
    call(pages, "POST", "/api/account", json={"token": TOKEN, "channel": CHANNEL})
    assert controller.bot.calls == []
    assert call(pages, "POST", "/api/run", **start).status_code == 200
    assert call(pages, "GET", "/api/status").json["app"]["running"] is True
    assert call(pages, "POST", "/api/account", json={"token": TOKEN, "channel": CHANNEL}).status_code == 400   # stop first
    assert call(pages, "DELETE", "/api/account").status_code == 400
    assert call(pages, "POST", "/api/run", json={"action": "resume"}).status_code == 200
    assert call(pages, "POST", "/api/run", json={"action": "captcha_solved"}).status_code == 200
    assert call(pages, "POST", "/api/run", json={"action": "stop"}).status_code == 200
    assert controller.bot.calls == ["start", "resume", "captcha_solved", "stop"]
    assert call(pages, "POST", "/api/run", json={"action": "resume"}).status_code == 409
    assert call(pages, "POST", "/api/run", json={"action": "other"}).status_code == 400


@pytest.mark.parametrize("code, by_user, words", [(2, False, "Token"), (3, False, "kênh"), (1, False, "lỗi"),
                                                  (-9, False, "lỗi"), (0, False, ""), (1, True, "")])
def test_the_reason_of_an_end_is_shown(pages, controller, code, by_user, words):
    controller.accept_risk()
    account.save(controller.settings_file, TOKEN, CHANNEL)
    assert controller.start() is None
    if by_user:
        controller.stop()
    controller.bot.running, controller.bot.exit_code = False, code
    status = call(pages, "GET", "/api/status").json
    assert status["state"] == "stopped"
    assert words in status["app"]["message"] and bool(status["app"]["message"]) == bool(words)


@pytest.mark.parametrize("change", ["save", "remove"])
def test_a_changed_account_ends_the_message_about_the_old_one(pages, controller, change):
    controller.accept_risk()
    account.save(controller.settings_file, TOKEN, CHANNEL)
    assert controller.start() is None
    controller.bot.running, controller.bot.exit_code = False, 2
    assert call(pages, "GET", "/api/status").json["app"]["message"]
    if change == "save":
        call(pages, "POST", "/api/account", json={"token": TOKEN[::-1], "channel": CHANNEL})
    else:
        call(pages, "DELETE", "/api/account")
    assert call(pages, "GET", "/api/status").json["app"]["message"] == ""


def test_a_file_that_cannot_be_used_gives_a_readable_answer(pages, controller, monkeypatch):
    with open(controller.settings_file, "w", encoding="utf-16") as f:
        f.write("{}")
    before = open(controller.settings_file, "rb").read()
    assert call(pages, "GET", "/api/settings").json["errors"]
    assert call(pages, "GET", "/api/account").json["error"]
    assert open(controller.settings_file, "rb").read() == before

    def read_only():
        raise PermissionError("read-only")
    monkeypatch.setattr(controller, "accept_risk", read_only)
    answer = call(pages, "POST", "/api/risk")
    assert answer.status_code == 500 and answer.json["error"]


def test_the_page_learns_why_the_bot_waits_for_its_owner(pages):
    for reasons, why, expected in ((["no_reply"], "rules", "rules"), (["no_reply"], None, "no_reply"), ([], "rules", None)):
        bot_state.update_many(paused_reasons=reasons, owner_pause=why)
        assert build_status()["waiting_for_owner"] == expected
    bot_state.reset()


def test_the_verification_page_opens_in_the_browser(pages):
    call(pages, "POST", "/api/captcha-page")
    assert pages.opened == ["https://owobot.com/captcha"]


def test_settings_can_be_changed_while_no_bot_runs(pages, controller):
    assert call(pages, "POST", "/api/settings", json={"command_prefix": "o"}).status_code == 200
    assert Config(controller.settings_file).command_prefix == "o"
    assert call(pages, "POST", "/api/settings", json={"token": "x"}).status_code == 400


def test_the_log_of_the_last_run_is_shown_and_nothing_new_comes(pages, controller):
    logs = os.path.join(controller.data_dir, "logs")
    assert call(pages, "GET", "/api/logs").json["lines"] == []
    os.makedirs(logs)
    for name, text in (("latest.txt", "run.log\n"), ("run.log", "one\ntwo\n")):
        with open(os.path.join(logs, name), "w", encoding="utf-8") as f:
            f.write(text)
    doc = call(pages, "GET", "/api/logs?lines=1").json
    assert (doc["lines"], doc["has_more"]) == (["two"], True)
    assert call(pages, "GET", "/api/logs/changes?after=" + doc["cursor"]).json["lines"] == []


# ---- captcha ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def waiting_bot(monkeypatch):
    """A bot in front of a captcha, and what it did."""
    did = []
    bot = OwOBot.__new__(OwOBot)
    bot.config = types.SimpleNamespace(OwOID="owo", channel="spam", dmsID="dm", stopped=False, gems_enabled="NO")
    bot.stop_event, bot._resume_event, bot._captcha_lock = threading.Event(), threading.Event(), threading.Lock()
    bot.captcha_flag, bot.farming_paused, bot.gems = None, False, None
    bot.sender = types.SimpleNamespace(pause=lambda r: did.append("pause " + r), resume=lambda r: did.append("resume " + r),
                                       pause_rejecting=lambda r: did.append("reject " + r), reset_unanswered=lambda: None)
    bot.scheduler = types.SimpleNamespace(pause=lambda r: None, resume=lambda r: None,
                                          restart_staggered=lambda: did.append("staggered"))
    session = types.SimpleNamespace(user={"id": "7"})
    bot.discord_bot = types.SimpleNamespace(gateway=types.SimpleNamespace(session=session))
    bot.watch = None
    bot.events = events.EventHandler(bot)
    monkeypatch.setattr(bot.events, "_trigger_alert", lambda: None)
    monkeypatch.setattr(events._webhook, "notify_captcha", lambda *args: did.append(args[1]))
    monkeypatch.setattr(app_link, "send", lambda **message: did.append(message))
    receive(bot, "1", "spam", "owo", "<@7> please verify that you are human! (captcha)")
    assert wait_until(lambda: "captcha_detected" in did)
    assert bot.captcha_flag and {"captcha": True} in did and "reject captcha_operator_required" in did
    did.clear()
    return bot, did


def receive(bot, message_id, channel, author, text):
    message = {"id": message_id, "channel_id": channel, "author": {"id": author}, "content": text}
    bot.events._security(types.SimpleNamespace(event=types.SimpleNamespace(message=True),
                                               parsed=types.SimpleNamespace(auto=lambda: message)))


VERIFIED = "I have verified that you are human! Thank you!"


def test_the_bot_goes_on_when_owo_confirms_the_captcha(waiting_bot):
    bot, did = waiting_bot
    receive(bot, "2", "dm", "owo", VERIFIED)
    assert did.index("staggered") < did.index("resume captcha_operator_required")
    assert {"captcha": False} in did and wait_until(lambda: "captcha_resolved" in did)
    assert not bot.captcha_flag and not bot.events.captcha_detected
    receive(bot, "3", "spam", "owo", "<@7> captcha again")
    assert bot.captcha_flag                                 # the next one is noticed too


@pytest.mark.parametrize("channel, author, text", [
    ("dm", "someone", VERIFIED), ("spam", "owo", VERIFIED), ("dm", "owo", "are you a real human? solve the captcha")])
def test_nothing_else_ends_the_captcha_pause(waiting_bot, channel, author, text):
    bot, did = waiting_bot
    receive(bot, "2", channel, author, text)
    assert bot.captcha_flag and did == []


def test_the_confirmation_may_come_as_component_text(waiting_bot):
    bot, _did = waiting_bot
    message = {"id": "2", "channel_id": "dm", "author": {"id": "owo"}, "content": "",
               "components": [{"type": 17, "components": [{"type": 10, "content": VERIFIED}]}]}
    bot.events._security(types.SimpleNamespace(event=types.SimpleNamespace(message=True),
                                               parsed=types.SimpleNamespace(auto=lambda: message)))
    assert not bot.captcha_flag


def test_a_captcha_during_the_resume_of_the_last_one_still_pauses(waiting_bot):
    bot, did = waiting_bot
    warning = threading.Thread(target=receive, args=(bot, "2", "spam", "owo", "<@7> please verify that you are human! (captcha)"))

    def restart():
        warning.start()
        time.sleep(0.2)             # the warning is being handled while this resume is not finished
    bot.scheduler.restart_staggered = restart
    assert bot.resume_after_captcha()
    warning.join(5)
    assert bot.captcha_flag and bot.events.captcha_detected
    assert did.index("resume captcha_operator_required") < did.index("pause captcha_operator_required")


def test_the_person_can_say_it_is_solved_once(waiting_bot):
    bot, did = waiting_bot
    assert bot.resume_after_captcha()
    assert not bot.resume_after_captcha()
    assert did.count("resume captcha_operator_required") == 1


# ---- the app and a bot process ---------------------------------------------------------------------------------------
def test_a_message_of_the_bot_reaches_the_app_and_not_its_output():
    got = []
    code = ("import sys; from core import app_link as a; a._active = True; print('before', end=''); a.send(captcha=True);"
            "print('after'); print(a.MARK + 'not json')")
    bot = BotProcess([sys.executable, "-c", code], on_message=got.append)
    bot.start()
    assert wait_until(lambda: not bot.running)
    bot.stop()
    assert got == [{"captcha": True}] and bot.output() == ["before", "after"]


def test_the_alert_is_called_only_when_a_captcha_waits(controller):
    called = []
    controller.on_captcha = lambda: called.append(True)
    controller.on_message({"port": 1, "key": "k"})
    controller.on_message({"captcha": False})
    assert not called
    controller.on_message({"captcha": True})
    assert called == [True]


def test_the_app_with_the_real_bot(own_folders):  # noqa: F811
    """Start, status, settings and the live log through the app's own server; then stop."""
    os.makedirs(own_folders.data)
    controller = Controller(data_dir=own_folders.data)
    controller.accept_risk()
    account.save(controller.settings_file, TOKEN, CHANNEL)
    server = AppServer(controller, port=0)
    window = requests.Session()
    window.trust_env = False
    try:
        assert window.get(server.open_url).status_code == 200
        assert window.post(server.url + "/api/run", json={"action": "start"}).json() == {"ok": True}
        assert window.post(server.url + "/api/settings", json={"command_prefix": "o"}).json()["ok"]      # waits for the bot
        assert "sys config changed via dashboard: command_prefix" in read_log(own_folders)      # the bot did it itself
        address, _key = controller._link
        assert requests.get(address + "/api/status", proxies={"http": ""}).status_code == 403   # not without the key

        assert wait_until(lambda: "gateway started" in read_log(own_folders), 60)
        assert window.get(server.url + "/api/status").json()["app"]["running"] is True
        cursor = window.get(server.url + "/api/logs").json()["cursor"]
        with window.get(server.url + "/api/logs/stream", params={"after": cursor.split(":")[0] + ":0"}, stream=True) as stream:
            line = next(text for text in stream.iter_lines(chunk_size=1) if text.startswith(b"data:"))
        assert "line" in json.loads(line[5:])

        started = time.monotonic()
        assert window.post(server.url + "/api/run", json={"action": "stop"}).json() == {"ok": True}
        assert time.monotonic() - started < 10
        status = window.get(server.url + "/api/status").json()
        assert (status["state"], status["app"]["running"], status["app"]["message"]) == ("stopped", False, "")
        assert window.get(server.url + "/api/logs").json()["lines"]
        assert TOKEN not in read_log(own_folders) + raw(controller.settings_file) + "\n".join(controller.bot.output())
    finally:
        controller.stop()
        server.close()

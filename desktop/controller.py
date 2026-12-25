"""What the buttons of the app do. No window and no Flask here, so all of it can be tested."""
import json
import os
import threading
import time

import requests

from core.log import get_logger, redact
from data.config import Config, ConfigError, SettingsEditor
from desktop import account
from desktop.bot_process import BotProcess
from utils import paths
from web.server import APP_KEY_HEADER, build_status, read_log_tail

log = get_logger("desktop")

LINK_WAIT = 8.0             # seconds a bot that is starting gets before the page is told to try again
HIDDEN_SECTIONS = ("Dashboard", "CLI")      # settings of the browser dashboard and the console: no use in the app

# exit codes of main.py: SETTINGS_GUIDE.md section 19
EXIT_TEXT = {
    2: "Token sai hoặc đã hết hạn. Hãy nhập lại token ở mục Tài khoản.",
    3: "Không tìm thấy kênh. Hãy kiểm tra lại ID kênh ở mục Tài khoản.",
    4: "Thiếu thành phần để chạy. Hãy cài lại Stydis.",
    5: "Tệp settings.json bị lỗi nên không đọc được.",
    6: "Stydis đang chạy ở một cửa sổ khác. Hãy dừng bên đó trước.",
}
EXIT_OTHER = "Bot dừng vì có lỗi. Xem nhật ký để biết chi tiết."


class BotOffline(Exception):
    """The bot does not run, or does not answer (yet)."""


class Controller:
    def __init__(self, bot=None, settings_file=None, data_dir=None, on_captcha=None):
        self.bot = bot or BotProcess(on_message=self.on_message)
        self.data_dir = data_dir or paths.DATA_DIR
        self.settings_file = settings_file or os.path.join(self.data_dir, "settings.json")
        self.on_captcha = on_captcha            # called when a captcha waits for the person
        self._lock = threading.RLock()          # start, stop and the account: one at a time
        self._link = None                       # (address, key) of the running bot
        self._last_status = None                # shown after the bot stopped
        self._stopping = False
        self._exit_explained = True             # the end of the last run needs no message (any more)

    # ---- the bot -----------------------------------------------------------------------------------------------------
    def on_message(self, message):
        if "port" in message:
            self._link = ("http://127.0.0.1:%d" % int(message["port"]), str(message["key"]))
        if message.get("captcha") and self.on_captcha is not None:
            self.on_captcha()

    def start(self):
        """None when the bot starts, else the reason why not."""
        with self._lock:
            if not self.risk_accepted():
                return "Hãy đọc và xác nhận lưu ý trước khi chạy."
            if not account.is_complete(self.settings_file):
                return "Hãy nhập token và ID kênh ở mục Tài khoản trước."
            if self.bot.running:
                return None
            self._link = self._last_status = None
            self._exit_explained = False
            try:
                self.bot.start()
            except OSError:
                log.exception("the bot process could not be started")
                return "Không mở được tiến trình của bot. Hãy khởi động lại máy rồi thử lại."
            return None

    def stop(self):
        with self._lock:
            self._exit_explained = self._stopping = True
            try:
                self.bot.stop()
            finally:
                self._stopping = False

    # ---- the way to the running bot ----------------------------------------------------------------------------------
    def ask_bot(self, method, path, wait=0.0, **options):
        """One request to the bot's own server. Raises BotOffline when there is no answer."""
        deadline = time.monotonic() + wait
        while self._link is None and self.bot.running and time.monotonic() < deadline:
            time.sleep(0.05)
        link = self._link
        if link is None or not self.bot.running:
            raise BotOffline
        options.setdefault("timeout", (2, 10))
        session = requests.Session()
        session.trust_env = False               # a system proxy must not see (or break) local requests
        try:
            return session.request(method, link[0] + path, headers={APP_KEY_HEADER: link[1]}, **options)
        except requests.RequestException as exc:
            raise BotOffline from exc

    def status(self):
        running = self.bot.running
        doc = None
        if running:
            try:
                response = self.ask_bot("GET", "/api/status")
                if response.ok:
                    doc = self._last_status = response.json()
            except (BotOffline, ValueError):
                running = self.bot.running
        if doc is None:
            doc = dict(self._last_status or build_status())
            if running:
                doc["state"] = doc["state"] if self._last_status else "starting"
            else:
                doc["state"] = "stopped"
                doc["waiting_for_owner"] = None
                doc["captcha"] = dict(doc["captcha"], active=False)
                doc["sleep"] = dict(doc["sleep"], active=False)
                doc["autostop"] = dict(doc["autostop"], remaining_seconds=None)
        doc["app"] = {"running": running, "stopping": self._stopping, "message": self.exit_message(),
                      "account_ready": account.is_complete(self.settings_file), "risk_accepted": self.risk_accepted()}
        return doc

    def exit_message(self):
        code = self.bot.exit_code
        if not code or self._exit_explained:        # running, never started, or a normal end
            return ""
        return EXIT_TEXT.get(code, EXIT_OTHER)

    # ---- the log of the last run -------------------------------------------------------------------------------------
    def last_log(self, lines):
        """The /api/logs document while no bot runs."""
        name, tail, total = None, [], 0
        folder = os.path.join(self.data_dir, "logs")
        try:
            with open(os.path.join(folder, "latest.txt"), encoding="utf-8") as f:
                name = os.path.basename(f.read().strip())
            tail, total = read_log_tail(os.path.join(folder, name), lines)
        except OSError:
            pass
        return {"log_file": name, "lines": [redact(line) for line in tail], "total_lines": total,
                "has_more": total is None or len(tail) < total, "last_seq": 0, "cursor": "stopped:0",
                "file_history": bool(name), "may_overlap": False}

    # ---- settings ----------------------------------------------------------------------------------------------------
    def settings(self):
        """(HTTP status, document). A running bot answers itself, so a change reaches it at once."""
        return self._settings("GET")

    def change_settings(self, changes):
        return self._settings("POST", changes)

    def _settings(self, method, changes=None):
        try:
            response = self.ask_bot(method, "/api/settings", wait=LINK_WAIT, **({"json": changes} if changes is not None else {}))
            code, doc = response.status_code, response.json()
        except (BotOffline, ValueError):
            if self.bot.running:
                return 503, {"ok": False, "errors": ["Bot đang khởi động, hãy thử lại sau vài giây"]}
            code, doc = self._local_settings(changes)
        if method == "GET" and isinstance(doc, list):
            doc = [section for section in doc if section["section"] not in HIDDEN_SECTIONS]
        return code, doc

    def _local_settings(self, changes):
        with self._lock:
            try:
                editor = SettingsEditor(Config(self.settings_file))
            except (ConfigError, OSError, ValueError):          # ValueError: not UTF-8
                return 500, {"ok": False, "errors": ["không đọc được settings.json"]}
            if changes is None:
                return 200, editor.payload()
            ok, errors, applied, notes = editor.apply(changes)
            return (200, {"ok": True, "applied": applied, "notes": notes}) if ok else (400, {"ok": False, "errors": errors})

    # ---- the account -------------------------------------------------------------------------------------------------
    def change_account(self, change, *args):
        """Run account.save or account.remove. Only while no bot runs: a running bot keeps the account it started with."""
        with self._lock:
            if self.bot.running:
                raise account.AccountError("Hãy dừng bot trước khi đổi tài khoản.")
            change(self.settings_file, *args)
            self._last_status = None            # the numbers and the error belong to the old account
            self._exit_explained = True

    # ---- the notice of the first start -------------------------------------------------------------------------------
    @property
    def _notice_file(self):
        return os.path.join(self.data_dir, "data", "app.json")

    def risk_accepted(self):
        try:
            with open(self._notice_file, encoding="utf-8") as f:
                return json.load(f).get("risk_accepted") is True
        except (OSError, ValueError, AttributeError):
            return False

    def accept_risk(self):
        os.makedirs(os.path.dirname(self._notice_file), exist_ok=True)
        with open(self._notice_file, "w", encoding="utf-8") as f:
            json.dump({"risk_accepted": True}, f)

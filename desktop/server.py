"""The pages of the app window, served on loopback to this window only.

The window opens /open?key=..., which works once and gives it a cookie. Every other request needs that cookie, so neither
a web page in the browser nor the LAN dashboard can reach the account.
"""
import hmac
import secrets
import threading
import webbrowser

import requests
from flask import Flask, Response, jsonify, redirect, render_template, request

from data.config import CONFIG_SCHEMA
from core.log import get_logger
from desktop import account
from desktop.controller import HIDDEN_SECTIONS, BotOffline
from utils.paths import resource_path
from web.server import _lines_param, _make_server

log = get_logger("desktop")

PORT = 47270                # the look of the page is remembered per address, so the port stays the same when it is free
COOKIE = "stydis_app"
SETTINGS_COUNT = sum(len(section["keys"]) for section in CONFIG_SCHEMA if section["section"] not in HIDDEN_SECTIONS)
CAPTCHA_URL = "https://owobot.com/captcha"


def create_desktop_app(controller, open_url=webbrowser.open):
    app = Flask(__name__, template_folder=resource_path("web", "templates"), static_folder=resource_path("web", "static"),
                static_url_path="/static")
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.config.update(DESKTOP_APP=True, TRUSTED_HOSTS=["127.0.0.1"], MAX_CONTENT_LENGTH=64 * 1024)
    closing = threading.Event()
    cookie = secrets.token_urlsafe(32)
    app.extensions.update(open_key=secrets.token_urlsafe(32), closing=closing)

    def same(given, expected):
        return hmac.compare_digest(str(given or "").encode(), expected.encode())

    @app.before_request
    def only_this_window():
        if request.path == "/open":
            return None
        if not same(request.cookies.get(COOKIE), cookie):
            return "Hãy mở Stydis bằng ứng dụng.", 403
        if request.method != "GET" and request.headers.get("Origin", request.host_url.rstrip("/")) != request.host_url.rstrip("/"):
            return jsonify(ok=False, error="forbidden"), 403
        return None

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.errorhandler(account.AccountError)
    def account_error(error):
        return jsonify(ok=False, error=str(error)), 400

    @app.errorhandler(OSError)
    def file_error(error):
        log.error("a file could not be read or written: %s", error)
        return jsonify(ok=False, error="Không đọc hoặc ghi được tệp. Hãy kiểm tra quyền của thư mục Stydis."), 500

    @app.get("/open")
    def open_window():
        key = app.extensions["open_key"]
        if key is None or not same(request.args.get("key"), key):
            return "Hãy mở Stydis bằng ứng dụng.", 403
        app.extensions["open_key"] = None
        response = redirect("/", code=303)
        response.set_cookie(COOKIE, cookie, httponly=True, samesite="Strict")
        return response

    @app.get("/")
    @app.get("/settings")
    def index():
        return render_template("dashboard.html", settings_count=SETTINGS_COUNT)

    # ---- the bot -----------------------------------------------------------------------------------------------------
    @app.get("/api/status")
    def status():
        return jsonify(controller.status())

    @app.post("/api/run")
    def run():
        action = _body().get("action")
        if action == "start":
            error = controller.start()
            if error:
                return jsonify(ok=False, error=error), 409
        elif action == "stop":
            controller.stop()
        elif action in ("resume", "captcha_solved"):
            if not getattr(controller.bot, action)():
                return jsonify(ok=False, error="Bot không còn chạy."), 409
        else:
            return jsonify(ok=False, error="unknown action"), 400
        return jsonify(ok=True)

    @app.post("/api/captcha-page")
    def captcha_page():
        open_url(CAPTCHA_URL)
        return jsonify(ok=True)

    @app.post("/api/risk")
    def risk():
        controller.accept_risk()
        return jsonify(ok=True)

    # ---- the account -------------------------------------------------------------------------------------------------
    @app.get("/api/account")
    def account_get():
        return jsonify(account.view(controller.settings_file))

    @app.post("/api/account")
    def account_save():
        body = _body()
        controller.change_account(account.save, body.get("token"), body.get("channel"))
        return jsonify(ok=True)

    @app.delete("/api/account")
    def account_remove():
        controller.change_account(account.remove)
        return jsonify(ok=True)

    @app.post("/api/account/check")
    def account_check():
        return jsonify(ok=True, name=account.check(controller.settings_file, _body().get("token")))

    # ---- settings ----------------------------------------------------------------------------------------------------
    @app.get("/api/settings")
    def settings_get():
        code, doc = controller.settings()
        return jsonify(doc), code

    @app.post("/api/settings")
    def settings_post():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(ok=False, errors=["expected a JSON object"]), 400
        code, doc = controller.change_settings(body)
        return jsonify(doc), code

    # ---- the log: from the running bot, else the file of the last run --------------------------------------------------
    @app.get("/api/logs")
    def logs():
        lines = _lines_param()
        try:
            return _passed_on(controller.ask_bot("GET", "/api/logs", params={"lines": lines}))
        except BotOffline:
            return jsonify(controller.last_log(lines))

    @app.get("/api/logs/changes")
    def log_changes():
        after = request.args.get("after", "")
        try:
            return _passed_on(controller.ask_bot("GET", "/api/logs/changes", params={"after": after}))
        except BotOffline:
            return jsonify(cursor=after, reset=False, gap=False, lines=[])

    @app.get("/api/logs/stream")
    def log_stream():
        after = request.headers.get("Last-Event-ID") or request.args.get("after", "")
        try:
            source = controller.ask_bot("GET", "/api/logs/stream", params={"after": after}, stream=True, timeout=(2, 40))
        except BotOffline:
            source = None

        def wait_for_a_bot():
            """Nothing new can come. The page loads its lines again when a bot is there to ask."""
            yield "retry: 3000\n\n"
            while not closing.wait(1.0):
                try:
                    controller.ask_bot("GET", "/api/logs/changes", params={"after": "x:0"}).close()
                except BotOffline:
                    yield ": keepalive\n\n"
                    continue
                yield "event: reset\ndata: {}\n\n"
                return

        def pass_on():
            try:
                with source:
                    for line in source.iter_lines(chunk_size=1):
                        yield line + b"\n"
                        if closing.is_set():
                            return
            except requests.RequestException:
                pass                                    # the bot stopped: the page connects again

        return Response(pass_on() if source is not None else wait_for_a_bot(), mimetype="text/event-stream")

    return app


def _body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _passed_on(response):
    return Response(response.content, status=response.status_code, content_type=response.headers.get("Content-Type"))


class AppServer:
    def __init__(self, controller, port=PORT):
        self.app = create_desktop_app(controller)
        try:
            self._server = _make_server("127.0.0.1", port, self.app)
        except OSError:
            self._server = _make_server("127.0.0.1", 0, self.app)
        self.url = "http://127.0.0.1:%d" % self._server.server_port
        threading.Thread(target=self._server.serve_forever, name="app-pages", daemon=True).start()

    @property
    def open_url(self):
        return "%s/open?key=%s" % (self.url, self.app.extensions["open_key"])

    def close(self):
        self.app.extensions["closing"].set()
        self._server.shutdown()
        self._server.server_close()

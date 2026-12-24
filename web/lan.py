"""Opt-in HTTPS and authentication for the LAN dashboard."""
import hmac
import ipaddress
import secrets
import ssl
import threading
import time
from dataclasses import dataclass, field

from flask import abort, jsonify, redirect, render_template, request, session, url_for

LAN_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
SESSION_SECONDS = 8 * 3600
LOGIN_WINDOW_SECONDS = 30.0
MAX_FAILED_LOGINS = 5
SERVER_WORKERS = 8
MAX_LOG_STREAMS = 4


@dataclass(frozen=True)
class LanConfig:
    host: str
    cert: str
    key: str
    password: str = field(repr=False)

    @classmethod
    def from_settings(cls, cfg):
        try:
            ip = ipaddress.IPv4Address(str(cfg.get("dashboard.lan_host", "")).strip())
        except ValueError:
            raise ValueError("dashboard.lan_host must be the machine's private IPv4 address") from None
        if not any(ip in network for network in LAN_NETWORKS):
            raise ValueError("dashboard.lan_host must be in a private IPv4 range")
        password = cfg.get("dashboard.password", "")
        if not isinstance(password, str) or len(password.strip()) < 12:
            raise ValueError("dashboard.password must have at least 12 characters for LAN mode")
        cert, key = cfg.get("dashboard.tls_cert"), cfg.get("dashboard.tls_key")
        if not all(isinstance(path, str) and path.strip() for path in (cert, key)):
            raise ValueError("dashboard.tls_cert and dashboard.tls_key must point to PEM files")
        return cls(str(ip), cert, key, password)


def make_https_server(config, port, app):
    from cheroot import wsgi
    from cheroot.ssl.builtin import BuiltinSSLAdapter

    adapter = BuiltinSSLAdapter(config.cert, config.key, private_key_password="")
    adapter.context.minimum_version = ssl.TLSVersion.TLSv1_2
    server = wsgi.Server((config.host, port), app, numthreads=SERVER_WORKERS, max=SERVER_WORKERS,
                         accepted_queue_size=32)
    server.ssl_adapter = adapter
    server.max_request_header_size = 16 * 1024
    server.max_request_body_size = 32 * 1024
    server.prepare()
    return server


def protect_dashboard(app, config):
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        TRUSTED_HOSTS=[config.host],
        LAN_DASHBOARD=True,
        SESSION_COOKIE_NAME="__Host-stydis",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_PATH="/",
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=SESSION_SECONDS,
        MAX_CONTENT_LENGTH=32 * 1024,
    )
    failed_logins = []
    lock = threading.Lock()

    @app.before_request
    def require_session():
        if request.routing_exception is not None:
            return None
        if not request.is_secure:
            abort(400)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("Origin") != request.host_url.rstrip("/"):
                abort(403)
        if request.endpoint == "lan_login":
            return None
        if session.get("expires", 0) > time.time():
            return None
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="unauthorized", login_required=True), 401
        return redirect(url_for("lan_login"), code=303)

    @app.after_request
    def protect_page(response):
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.route("/login", methods=["GET", "POST"], endpoint="lan_login")
    def login():
        if request.method == "GET":
            return render_template("login.html")
        now = time.monotonic()
        given = request.form.get("password", "")
        with lock:
            failed_logins[:] = [attempt for attempt in failed_logins if now - attempt < LOGIN_WINDOW_SECONDS]
            if len(failed_logins) >= MAX_FAILED_LOGINS:
                return render_template("login.html", error="Bạn đã thử quá nhiều lần. Hãy đợi 30 giây rồi thử lại."), 429
            if not hmac.compare_digest(given.encode("utf-8"), config.password.encode("utf-8")):
                failed_logins.append(now)
                return render_template("login.html", error="Mật khẩu chưa đúng."), 401
            failed_logins.clear()
        session.clear()
        session.permanent = True
        session["expires"] = time.time() + SESSION_SECONDS
        return redirect(url_for("index"), code=303)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("lan_login"), code=303)

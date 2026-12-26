# web/server.py — PATCH p08: web dashboard
"""Flask app of the dashboard. It runs in a daemon thread next to the bot and never imports the bot: everything it shows
comes from `web.bot_state` (pushed by the bot) and from the run's log file.

    GET /                  the page
    GET /api/status        JSON, polled every 3 s by the page
    GET /api/logs          last N lines of this run's log file (?lines=200, default 100)
    GET /api/logs/stream   Server-Sent Events: every new log line as it is written

Nothing here can show the token: the account is the fixed text MASKED_ACCOUNT, the only free text (log lines, info rows)
goes through core.log.redact() once more on its way out. The application launches this dashboard on loopback.
On loopback, dashboard.password protects writes when configured. LAN mode requires an HTTPS session.
"""
import hmac
import ipaddress
import json
import logging
import os
import platform
import secrets
import socket
import subprocess
import threading
import time
from datetime import datetime

from flask import Flask, Response, jsonify, render_template, request, session

from data.config import CONFIG_SCHEMA
from web import bot_state

DEFAULT_PORT = 7270
DEFAULT_LINES = 100
MAX_LINES = 5000
SSE_KEEPALIVE_SECONDS = 15.0

log = logging.getLogger("owo.dashboard")

_HERE = os.path.dirname(os.path.abspath(__file__))


def _redact(text):
    try:
        from core.log import redact
        return redact(text)
    except Exception:
        return text


# ---- p17: optional dashboard password (dashboard.password) -----------------------------------------------------------
PASSWORD_HEADER = "X-Dashboard-Password"
APP_KEY_HEADER = "X-Stydis-App"
MIN_PASSWORD_LENGTH = 8


def _configured_password(cfg):
    """dashboard.password as text; "" = no password (the default, and also a missing key)."""
    if cfg is None:
        return ""
    value = cfg.get("dashboard.password", "")
    return "" if value is None else str(value)


def _check_password(cfg):
    """True when a request may change settings. No password set = True (behaviour as before). Otherwise the
    X-Dashboard-Password header must equal the configured value (constant-time compare)."""
    expected = _configured_password(cfg)
    if not expected:
        return True
    given = request.headers.get(PASSWORD_HEADER, "")
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def password_notice(cfg):
    """The start-up line(s) about the password as (level, text) pairs. The password itself is never part of the text."""
    expected = _configured_password(cfg)
    if not expected:
        return [("warning", "sys dashboard: no password set (set dashboard.password to protect settings changes)")]
    notes = [("info", "sys dashboard: settings changes require password")]
    if len(expected) < MIN_PASSWORD_LENGTH:
        notes.append(("warning", "sys dashboard: dashboard.password is shorter than %d characters" % MIN_PASSWORD_LENGTH))
    return notes


# ---- p10: the address the dashboard shows ------------------------------------------------------------------------------
UNDETECTED = "0.0.0.0"
UDP_TARGETS = (("10.255.255.255", 1), ("8.8.8.8", 80))     # a UDP connect sends nothing: it only asks the OS for the route
PS_DEFAULT_ROUTE = (
    "$r = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
    "Sort-Object { $_.RouteMetric + $_.InterfaceMetric } | Select-Object -First 1; "
    "if ($r) { Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $r.InterfaceIndex -ErrorAction SilentlyContinue "
    "| Select-Object -ExpandProperty IPAddress }"
)


def _usable_ipv4(text):
    """The text as an IPv4 address when a phone or another PC can use it (not loopback, link-local, multicast, reserved
    or 0.0.0.0). None otherwise."""
    try:
        ip = ipaddress.IPv4Address(str(text).strip())
    except ValueError:
        return None
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast or ip.is_reserved:
        return None
    return str(ip)


def parse_ip_route_get(text):
    """Linux `ip -4 route get 1.1.1.1`: the address after "src" ("1.1.1.1 via 192.168.1.1 dev eth0 src 192.168.1.100 uid 1000")."""
    parts = str(text).split()
    for i, token in enumerate(parts[:-1]):
        if token == "src":
            return _usable_ipv4(parts[i + 1])
    return None


def parse_hostname_i(text):
    """Linux `hostname -I`: the first usable address of the list."""
    for token in str(text).split():
        ip = _usable_ipv4(token)
        if ip:
            return ip
    return None


def parse_powershell_ip(text):
    """Windows: the first usable address printed by PS_DEFAULT_ROUTE, one per line."""
    for line in str(text).splitlines():
        ip = _usable_ipv4(line)
        if ip:
            return ip
    return None


def _run_text(run, argv):
    """stdout of a command, or "" when it cannot run (missing program, timeout ...)."""
    try:
        # no stdin: with --worker the command would inherit the app's pipe, which the app-link thread is reading
        return run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8).stdout or ""
    except Exception:
        return ""


def _udp_route_ip(targets=UDP_TARGETS):
    """The address of the interface the OS would use for the targets. Nothing is sent."""
    for target in targets:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1.0)
            sock.connect(target)
            ip = _usable_ipv4(sock.getsockname()[0])
            if ip:
                return ip
        except OSError:
            pass
        finally:
            if sock is not None:
                sock.close()
    return None


def _os_route_ip(run=None):
    """Linux: the route to the internet (`ip`), then `hostname -I`. Windows: the default route's address (PowerShell)."""
    run = run or subprocess.run
    system = platform.system()
    if system == "Linux":
        ip = parse_ip_route_get(_run_text(run, ["ip", "-4", "route", "get", "1.1.1.1"]))
        return ip or parse_hostname_i(_run_text(run, ["hostname", "-I"]))
    if system == "Windows":
        return parse_powershell_ip(_run_text(run, ["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_DEFAULT_ROUTE]))
    return None


def _hostname_ip():
    """Last resort: the addresses the machine name resolves to (on some PCs that is a virtual adapter)."""
    for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        ip = _usable_ipv4(item[4][0])
        if ip:
            return ip
    return None


def detect_lan_ip_details(steps=None):
    """(ip, method) of the address to show; ("0.0.0.0", None) when every method fails. The order is UDP route, OS route,
    hostname: the hostname comes last because on the owner's PC it names a VirtualBox adapter."""
    for name, step in (steps or (("udp", _udp_route_ip), ("route", _os_route_ip), ("hostname", _hostname_ip))):
        try:
            ip = step()
        except Exception:
            ip = None
        if ip:
            return ip, name
    return UNDETECTED, None


def _detect_lan_ip():
    return detect_lan_ip_details()[0]


def _dashboard_url(ip, port, scheme="http"):
    """Dashboard URL once the listening address is known."""
    if not ip or ip == UNDETECTED or not port:
        return None
    return "%s://%s:%d" % (scheme, ip, int(port))


def fmt_hm(seconds):
    """'2h 05m' from one hour up, '4m 09s' below that (the same format as the page's time card)."""
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return "%dh %02dm" % (h, m) if h else "%dm %02ds" % (m, sec)


def _iso(ts):
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except Exception:
        return None


def build_status(now=None, scheme="http"):
    """The /api/status document. Pure: reads bot_state, takes the clock as a parameter (tests)."""
    now = time.time() if now is None else now
    s = bot_state.get_state()
    started = s.get("started_at")
    ended = s.get("stopped_at") or now
    counts = s.get("counts") or {}

    sleep_kind = s.get("sleep_kind")
    sleep_until = float(s.get("sleep_until") or 0.0)
    sleep = {"active": bool(sleep_kind), "type": sleep_kind, "remaining_seconds": None, "until": None}
    if sleep_kind:
        sleep["remaining_seconds"] = max(0, int(round(sleep_until - now)))
        sleep["until"] = time.strftime("%H:%M", time.localtime(sleep_until))

    wanted = list(s.get("gems_wanted") or [])
    active = list(s.get("gems_active") or [])
    if not s.get("gems_enabled", True):
        gem_status = "off"
    elif not wanted:
        gem_status = "waiting for the first hunt"
    else:
        missing = [k for k in wanted if k not in active]
        gem_status = ("missing: " + ", ".join(missing)) if missing else "all active"

    last = s.get("captcha_last_event")
    captcha = {"active": s["state"] == "captcha", "last_event": None}
    if isinstance(last, dict):
        captcha["last_event"] = {"event": last.get("event"), "at": _iso(last.get("at"))}

    runtime = max(0.0, float(s.get("autostop_seconds") or 0))
    deadline = float(s.get("autostop_deadline") or 0)
    autostop = {"enabled": runtime > 0, "seconds": runtime, "remaining_seconds": None}
    if runtime > 0 and deadline > 0 and s["state"] != "stopped":
        autostop["remaining_seconds"] = max(0, int(round(deadline - now)))

    log_file = s.get("log_file")
    uptime = max(0, int(ended - started)) if started else 0
    idle = int(min(bot_state.idle_seconds(now), float(uptime)))      # p10: never more than the uptime
    active_sec = max(0, uptime - idle)                               # not `active`: that name is the gem list above
    idle_pct = round(idle / uptime * 100.0, 1) if uptime > 0 else 0.0
    return {
        "state": s["state"],
        "uptime_seconds": uptime,
        "uptime_formatted": fmt_hm(uptime),
        "idle_seconds": idle,
        "idle_formatted": fmt_hm(idle),
        "idle_percent": idle_pct,
        "idle_now": s["state"] in bot_state.IDLE_STATES,
        "active_seconds": active_sec,
        "active_formatted": fmt_hm(active_sec),
        "dashboard_url": _dashboard_url(s.get("dashboard_ip"), s.get("dashboard_port"), scheme),
        "started_at": _iso(started) if started else None,
        "account": bot_state.MASKED_ACCOUNT,
        "channel_id": s.get("channel_id"),
        "prefix": s.get("prefix"),
        "stats": {
            "hunts": int(counts.get("hunt", 0)),
            "battles": int(counts.get("battle", 0)),
            "prays": int(counts.get("pray", 0)),
            "curses": int(counts.get("curse", 0)),
            "cowoncy": s.get("cowoncy"),                                  # the balance (None until the first owo cash)
            "cowoncy_initial": s.get("cowoncy_initial"),                  # p11: first balance of the run
            "cowoncy_delta": s.get("cowoncy_delta"),                      # p11: current - initial
            "cowoncy_delta_formatted": bot_state.format_delta(s.get("cowoncy_delta")),   # p11: "-275", "+120", "0"
            "cowoncy_low": bool(s.get("cowoncy_low")),                    # p11: below 100
            "reply_timeouts": int(s.get("reply_timeouts") or 0),          # p11: commands without a reply in time
            "gems_used": int(counts.get("use", 0)),
            "gems_inv": int(counts.get("inv", 0)),
            "boss_joined": int(s.get("boss_joined") or 0),
            "warnings": int(s.get("warnings") or 0),
            "errors": int(s.get("errors") or 0),
        },
        "gems": {"active": active, "status": gem_status},
        "sleep": sleep,
        "captcha": captcha,
        # "no_reply" / "rules" while nothing goes on until the owner resumes, else None
        "waiting_for_owner": (s.get("owner_pause") or "no_reply") if "no_reply" in (s.get("paused_reasons") or []) else None,
        "autostop": autostop,
        "command_timing": s.get("command_timing"),
        "info": [[str(k), _redact(str(v))] for k, v in (s.get("info") or [])],
        "log_file": os.path.basename(log_file) if log_file else None,
        "version": s.get("version"),
        "dashboard": {"port": s.get("dashboard_port"), "ip": s.get("dashboard_ip")},
    }


def read_log_tail(path, n, end=None):
    """Read from the end. Return the last lines and the total only if the whole file was read."""
    n = max(1, n)
    blocks = []
    separators = 0
    with open(path, "rb") as file:
        position = file.seek(0, os.SEEK_END)
        if end is not None:
            position = min(end, position)
        while position and separators < n + 2:
            size = min(position, 64 * 1024)
            position -= size
            file.seek(position)
            data = file.read(size)
            blocks.append(data)
            separators += data.count(b"\n")

    if not blocks:
        return [], 0
    lines = b"".join(reversed(blocks)).split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    total = len(lines) if position == 0 else None
    return [line.rstrip(b"\r").decode("utf-8", errors="replace") for line in lines[-n:]], total


def _lines_param():
    try:
        n = int(request.args.get("lines", DEFAULT_LINES))
    except (TypeError, ValueError):
        n = DEFAULT_LINES
    return max(1, min(n, MAX_LINES))


SETTINGS_COUNT = sum(len(section["keys"]) for section in CONFIG_SCHEMA)


def create_app(settings=None, lan=None, app_key=None):
    app = Flask(__name__, template_folder=os.path.join(_HERE, "templates"), static_folder=os.path.join(_HERE, "static"),
                static_url_path="/static")
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    closing = threading.Event()
    app.extensions["dashboard_closing"] = closing
    app.config["SETTINGS"] = settings      # p13: the SettingsEditor of the bot (None = the settings API answers 503)

    @app.after_request
    def no_cache(resp):
        resp.headers["Cache-Control"] = "no-store"
        return resp

    if lan is not None:
        from web.lan import MAX_LOG_STREAMS, protect_dashboard

        protect_dashboard(app, lan)
        log_stream_slots = threading.BoundedSemaphore(MAX_LOG_STREAMS)
    elif app_key is not None:
        @app.before_request
        def only_the_app():
            if not hmac.compare_digest(request.headers.get(APP_KEY_HEADER, "").encode(), app_key.encode()):
                return jsonify({"ok": False, "error": "forbidden"}), 403
            return None
    else:
        @app.before_request
        def password_for_changes():
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return None
            editor = app.config.get("SETTINGS")
            if editor is None or _check_password(editor.config):
                return None
            return jsonify({"ok": False, "error": "unauthorized"}), 401

    @app.get("/")
    def index():
        return render_template("dashboard.html", settings_count=SETTINGS_COUNT)

    @app.get("/api/status")
    def api_status():
        return jsonify(build_status(scheme=request.scheme))

    @app.get("/api/logs")
    def api_logs():
        n = _lines_param()
        run, seq, total, lines, path, end = bot_state.log_file_snapshot(n)
        name = os.path.basename(path) if path else None
        file_history = False
        if path:
            try:
                lines, total = read_log_tail(path, n, end=end)
            except OSError:
                pass
            else:
                file_history = True
        return jsonify({"log_file": name, "lines": [_redact(x) for x in lines], "total_lines": total,
                        "has_more": n < MAX_LINES and (total is None or len(lines) < total),
                        "last_seq": seq, "cursor": f"{run}:{seq}", "file_history": file_history,
                        "may_overlap": file_history and end is None})

    @app.get("/api/logs/stream")
    def api_logs_stream():
        if lan is not None and not log_stream_slots.acquire(blocking=False):
            return jsonify(ok=False, error="too_many_log_streams"), 503, {"Retry-After": "5"}
        # a reconnecting EventSource repeats the URL it first used, so its Last-Event-ID header wins over ?after=
        raw = request.headers.get("Last-Event-ID") or request.args.get("after", "")
        run, seq, _, _ = bot_state.log_snapshot()
        previous_run, separator, number = raw.rpartition(":")
        try:
            last = max(0, int(number))
        except ValueError:
            last = seq

        expires = session.get("expires") if lan is not None else None

        def generate(last):
            yield "retry: 3000\n\n"
            if (separator and previous_run != run) or last > seq:
                yield "event: reset\ndata: {}\n\n"
                return
            while not closing.is_set() and (expires is None or time.time() < expires):
                wait = SSE_KEEPALIVE_SECONDS if expires is None else min(SSE_KEEPALIVE_SECONDS, expires - time.time())
                items = bot_state.wait_for_log(run, last, max(0, wait))
                if closing.is_set() or (expires is not None and time.time() >= expires):
                    return
                if items is None:
                    yield "event: reset\ndata: {}\n\n"
                    return
                if not items:
                    yield ": keepalive\n\n"
                    continue
                if items[0][0] > last + 1:
                    yield "event: gap\ndata: {}\n\n"
                for event_seq, text in items:
                    last = event_seq
                    yield f"id: {run}:{event_seq}\ndata: " + json.dumps({"line": _redact(text)}, ensure_ascii=False) + "\n\n"

        response = Response(generate(last), mimetype="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        if lan is not None:
            response.call_on_close(log_stream_slots.release)
        return response

    @app.get("/api/logs/changes")
    def api_logs_changes():
        run, separator, number = request.args.get("after", "").rpartition(":")
        try:
            seq = int(number)
            if not separator or seq < 0:
                raise ValueError
        except ValueError:
            return jsonify(ok=False, error="invalid_cursor"), 400
        run, seq, items, reset, gap = bot_state.log_changes(run, seq)
        return jsonify(cursor=f"{run}:{seq}", reset=reset, gap=gap,
                       lines=[_redact(text) for _, text in items])

    @app.get("/settings")
    def settings_page():
        return render_template("dashboard.html", settings_count=SETTINGS_COUNT)

    @app.get("/api/settings")
    def api_settings_get():
        editor = app.config.get("SETTINGS")
        if editor is None:
            return jsonify({"ok": False, "errors": ["the settings editor is not available"]}), 503
        return jsonify(editor.payload())

    @app.post("/api/settings")
    def api_settings_post():
        editor = app.config.get("SETTINGS")
        if editor is None:
            return jsonify({"ok": False, "errors": ["the settings editor is not available"]}), 503
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "errors": ['expected a JSON object like {"key": value}']}), 400
        ok, errors, applied, notes = editor.apply(body)
        if not ok:
            return jsonify({"ok": False, "errors": errors}), 400
        return jsonify({"ok": True, "applied": applied, "notes": notes})

    return app


class DashboardServer:
    """The running dashboard: `.url`, `.port`, `.thread`, `.shutdown()` (tests; the bot just lets the daemon thread die)."""

    def __init__(self, server, thread, host, port, closing, https=False):
        self.server = server
        self.thread = thread
        self.host = host
        self.port = port
        self.https = https
        self.closing = closing

    @property
    def url(self):
        return "%s://%s:%d" % ("https" if self.https else "http", self.host, self.port)

    def shutdown(self):
        try:
            self.closing.set()
            bot_state.close_log_streams()
            if self.https:
                self.server.stop()
            else:
                self.server.shutdown()
                self.server.server_close()
        except Exception:
            log.exception("dashboard shutdown failed")


def _make_server(host, port, app):
    """A threaded WSGI server that REFUSES a port somebody else already listens on. On Windows the default SO_REUSEADDR
    lets a second socket bind the same port silently (two bots, or another program, would share it); SO_EXCLUSIVEADDRUSE
    turns that into the normal "port in use" error, which launch_dashboard reports as a warning."""
    from werkzeug.serving import ThreadedWSGIServer

    class DashboardWSGIServer(ThreadedWSGIServer):
        allow_reuse_address = os.name != "nt"

        def server_bind(self):
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    # werkzeug answers a taken port with a text on stderr and sys.exit(1) - the bot must not die of that, so the port is
    # probed first (the same socket options) and a SystemExit is turned into the OSError the caller expects
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, port))
    finally:
        probe.close()
    try:
        return DashboardWSGIServer(host, port, app)
    except SystemExit:
        raise OSError("port %d is in use by another program" % port) from None


def _serve(server, serve, host, port, app, https=False):
    thread = threading.Thread(target=serve, name="dashboard", daemon=True)
    thread.start()
    return DashboardServer(server, thread, host, port, app.extensions["dashboard_closing"], https=https)


def start_app_server(settings):
    """For the desktop app (main.py --worker): (server, key). Loopback only, and every request needs the key."""
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    key = secrets.token_urlsafe(32)
    app = create_app(settings, app_key=key)
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1"]
    server = _make_server("127.0.0.1", 0, app)
    return _serve(server, server.serve_forever, "127.0.0.1", server.server_port, app), key


def start_dashboard(port=DEFAULT_PORT, host="127.0.0.1", shown_ip=None, settings=None):
    """Serve the dashboard in a daemon thread, using loopback by default."""
    logging.getLogger("werkzeug").setLevel(logging.ERROR)     # no access log line per request (and no stray stderr handler)
    cfg = settings.config if settings is not None else None
    lan = None
    if cfg is not None and cfg.get("dashboard.lan_enabled") is True:
        from web.lan import LanConfig, make_https_server

        try:
            lan = LanConfig.from_settings(cfg)
            app = create_app(settings, lan)
            server = make_https_server(lan, int(port), app)
        except (OSError, ValueError, ImportError) as exc:
            log.warning("dashboard LAN unavailable (%s); using loopback", exc)
            lan = None
        else:
            host = lan.host
            serve = server.serve
            port = server.bind_addr[1]
    if lan is None:
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("a LAN dashboard must enable HTTPS in settings.json")
        app = create_app(settings)
        app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]
        server = _make_server(host, int(port), app)
        serve = server.serve_forever
        port = server.server_port if not port else int(port)
    bot_state.update_many(dashboard_port=port, dashboard_ip=host)
    return _serve(server, serve, host, port, app, https=lan is not None)

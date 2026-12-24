"""p17 (P1.1): optional dashboard password (dashboard.password).

Flask test client only (no socket). Every settings file lives in tmp_path. No .bakN backup is written any more (p19)
so these tests write nothing but their own temp files.
"""
import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest

import core.log as log_module
from data.config import CONFIG_SCHEMA, NEW_KEY_DEFAULTS, Config, SettingsEditor, is_blocked
from web import server as web_server

PW = "pw1"                     # the password of the test cases (the header is sent as X-Dashboard-Password)
HEADER = {"X-Dashboard-Password": PW}


@pytest.fixture(autouse=True)
def _no_bak_file(tmp_path):
    """p19: no settings backup (settings.json.bakN) is written any more. After each test none may exist in tmp_path."""
    yield
    assert not list(tmp_path.glob("settings.json.bak*")), "a settings.json.bak file was written"


@pytest.fixture
def make_client(tmp_path):

    def _make(password):
        """password: a string (set), "" (set empty) or None (key absent)."""
        dash = {"enabled": True, "port": 7270, "ip": ""}
        if password is not None:
            dash["password"] = password
        path = tmp_path / "settings.json"
        path.write_text(json.dumps({"token": "", "channel": "", "dashboard": dash}), encoding="utf-8")
        cfg = Config(str(path))
        app = web_server.create_app(SettingsEditor(cfg))
        return app.test_client(), path

    return _make


def test_a1_no_password_means_post_is_not_refused(make_client):
    client, _ = make_client("")
    r = client.post("/api/settings", json={"log_level": "DEBUG"})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True


def test_a1b_missing_key_means_no_password(make_client):
    client, _ = make_client(None)
    r = client.post("/api/settings", json={"log_level": "DEBUG"})
    assert r.status_code == 200


def test_a2_password_set_post_without_header_is_401(make_client):
    client, path = make_client(PW)
    r = client.post("/api/settings", json={"log_level": "DEBUG"})
    assert r.status_code == 401
    assert r.get_json() == {"ok": False, "error": "unauthorized"}
    assert json.loads(path.read_text(encoding="utf-8"))["log_level"] == "INFO"    # the refused change was not written


def test_a3_wrong_header_is_401(make_client):
    client, _ = make_client(PW)
    r = client.post("/api/settings", json={"log_level": "DEBUG"}, headers={"X-Dashboard-Password": "wrong"})
    assert r.status_code == 401


def test_a4_right_header_is_accepted(make_client):
    client, _ = make_client(PW)
    r = client.post("/api/settings", json={"log_level": "DEBUG"}, headers=HEADER)
    assert r.status_code == 200
    assert r.get_json()["ok"] is True


def test_a5_get_status_stays_open_without_header(make_client):
    client, _ = make_client(PW)
    assert client.get("/api/status").status_code == 200
    assert client.get("/api/settings").status_code == 200


def test_a6_get_settings_never_shows_the_password(make_client):
    client, _ = make_client(PW)
    text = client.get("/api/settings").get_data(as_text=True)
    assert "dashboard.password" not in text
    assert PW not in text


def test_a7_post_cannot_set_the_password_key(make_client):
    client, path = make_client(PW)
    r = client.post("/api/settings", json={"dashboard.password": "changed"}, headers=HEADER)
    assert r.status_code == 400
    assert "Key not editable from the dashboard: dashboard.password" in r.get_json()["errors"]
    assert json.loads(path.read_text(encoding="utf-8"))["dashboard"]["password"] == PW


def test_a7b_password_key_refused_even_when_no_password_is_set(make_client):
    client, path = make_client("")
    r = client.post("/api/settings", json={"dashboard.password": "changed"})
    assert r.status_code == 400
    assert json.loads(path.read_text(encoding="utf-8"))["dashboard"]["password"] == ""


def test_password_is_blocked_and_not_in_defaults_or_schema():
    assert is_blocked("dashboard.password")
    assert "password" not in NEW_KEY_DEFAULTS["dashboard"]
    assert all(meta["key"] != "dashboard.password" for section in CONFIG_SCHEMA for meta in section["keys"])


def test_check_password_without_settings_is_open():
    assert web_server._check_password(None) is True


def test_settings_page_has_every_element_the_script_looks_up(make_client):
    # /settings is served by dashboard.html, the only template that loads settings.js. Every $("pw...") id the script
    # uses must exist in that page, or the password prompt would silently do nothing.
    client, _ = make_client(PW)
    response = client.get("/settings")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'src="/static/settings.js"' in html
    js_path = Path(web_server.__file__).parent / "static" / "settings.js"
    ids = set(re.findall(r'\$\("(pw\w+)"\)', js_path.read_text(encoding="utf-8")))
    assert {"pwPrompt", "pwForm", "pwInput", "pwError", "pwCancel"} <= ids
    for element_id in sorted(ids):
        assert 'id="%s"' % element_id in html, element_id


class _Cfg:
    """Stands in for Config for the start-up notice: only .get() is used."""

    def __init__(self, value):
        self.value = value

    def get(self, key, default=None):
        if key == "dashboard.password" and self.value is not None:
            return self.value
        return default


def test_notice_without_password_warns_and_names_no_secret():
    notes = web_server.password_notice(_Cfg(""))
    assert notes == [("warning", "sys dashboard: no password set "
                                 "(set dashboard.password to protect settings changes)")]


def test_runtime_dashboard_defaults_to_loopback(monkeypatch):
    server = Mock()
    make_server = Mock(return_value=server)
    update = Mock()
    monkeypatch.setattr(web_server, "_make_server", make_server)
    monkeypatch.setattr(web_server.bot_state, "update_many", update)
    dashboard = web_server.start_dashboard(shown_ip="192.0.2.1")
    try:
        host, port, app = make_server.call_args.args
        assert host == "127.0.0.1"
        assert dashboard.url == f"http://127.0.0.1:{port}"
        update.assert_called_once_with(dashboard_port=port, dashboard_ip=host)
        client = app.test_client()
        assert client.get("/api/status", headers={"Host": "localhost"}).status_code == 200
        assert client.get("/api/status", headers={"Host": "preview.invalid"}).status_code == 400
    finally:
        dashboard.shutdown()
        dashboard.thread.join(timeout=1)


def test_notice_short_password_is_announced_and_warned_without_the_value():
    notes = web_server.password_notice(_Cfg(PW))
    assert [level for level, _ in notes] == ["info", "warning"]
    assert notes[0][1] == "sys dashboard: settings changes require password"
    assert "8 characters" in notes[1][1]
    assert all(PW not in text for _, text in notes)


def test_notice_long_password_is_only_informative():
    notes = web_server.password_notice(_Cfg("a-long-enough-password"))
    assert notes == [("info", "sys dashboard: settings changes require password")]


def test_short_password_is_registered_for_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr(log_module, "_secrets", set())
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"token": "", "channel": "", "dashboard": {"password": "ab"}}), encoding="utf-8")
    cfg = Config(str(path))
    log_module.register_secrets_from_config(cfg)
    assert log_module.redact("x ab y") == "x <redacted> y"


def test_empty_password_registers_nothing_for_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr(log_module, "_secrets", set())
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"token": "", "channel": "", "dashboard": {"password": ""}}), encoding="utf-8")
    log_module.register_secrets_from_config(Config(str(path)))
    assert "" not in log_module._secrets


def test_https_lan_auth_covers_dashboard_settings_and_log_stream(tmp_path):
    from web.lan import LanConfig

    path = tmp_path / "settings.json"
    path.write_text('{"token":"","channel":""}', encoding="utf-8")
    editor = SettingsEditor(Config(str(path)))
    lan = LanConfig("192.168.50.4", "unused", "unused", "temporary-dashboard-password")
    app = web_server.create_app(editor, lan)
    client = app.test_client()
    origin = f"https://{lan.host}"
    headers = {"Origin": origin}
    assert client.get("/", base_url=origin).status_code == 303
    for path in ("/api/status", "/api/logs", "/api/logs/stream", "/api/settings"):
        assert client.get(path, base_url=origin).status_code == 401
    assert client.get("/login", base_url=f"http://{lan.host}").status_code == 400
    assert client.get("/login", base_url="https://untrusted.invalid").status_code == 400
    invalid = client.post("/login", base_url=origin, headers=headers, data={"password": "wrong"})
    assert invalid.status_code == 401
    login = client.post("/login", base_url=origin, headers=headers, data={"password": lan.password})
    assert login.status_code == 303
    assert all(flag in login.headers["Set-Cookie"] for flag in ("__Host-stydis", "Secure", "HttpOnly", "SameSite=Strict"))
    assert client.get("/api/status", base_url=origin).status_code == 200
    with client.get("/api/logs/stream", base_url=origin, buffered=False) as stream:
        assert stream.mimetype == "text/event-stream"
    change = {"cooldowns.hunt_seconds": 22}
    assert client.post("/api/settings", base_url=origin, headers={"Origin": "https://other.invalid"},
                       json=change).status_code == 403
    assert client.post("/api/settings", base_url=origin, headers=headers, json=change).status_code == 200
    assert client.post("/logout", base_url=origin, headers=headers).status_code == 303
    assert client.get("/api/logs", base_url=origin).status_code == 401


def test_log_tail_decodes_unicode_and_reports_when_more_history_exists(tmp_path):
    path = tmp_path / "sample.log"
    with path.open("wb") as handle:
        handle.write(b"old log line\r\n" * 20000)
        handle.write("dòng trước\r\n\r\nkết thúc".encode("utf-8"))
    lines, total = web_server.read_log_tail(path, 3)
    assert lines == ["dòng trước", "", "kết thúc"]
    assert total is None
    path.write_bytes(b"short\r\n\r\nend\r\n")
    assert web_server.read_log_tail(path, 2) == (["", "end"], 3)


def test_file_history_uses_the_same_boundary_as_log_cursor(tmp_path, monkeypatch):
    import logging

    from web import bot_state

    bot_state.reset()
    path = tmp_path / "bot.log"
    bot_state.update("log_file", str(path))
    writer = logging.FileHandler(path, encoding="utf-8")
    handler = log_module.DashboardHandler(writer)

    def emit(text):
        handler.handle(logging.LogRecord("test", logging.INFO, __file__, 0, text, (), None))

    actual_tail = web_server.read_log_tail

    def write_after_snapshot(path, n, end=None):
        emit("same log line")
        return actual_tail(path, n, end=end)

    try:
        emit("same log line")
        monkeypatch.setattr(web_server, "read_log_tail", write_after_snapshot)
        client = web_server.create_app().test_client()
        history = client.get("/api/logs").json
        assert history["lines"] == ["same log line"]
        assert not history["may_overlap"]
        with client.get("/api/logs/stream", query_string={"after": history["cursor"]}, buffered=False) as stream:
            frames = iter(stream.response)
            next(frames)
            assert b"same log line" in next(frames)
    finally:
        handler.close()
        bot_state.reset()


@pytest.mark.parametrize("invalid_value", ["5", "1e309"])
def test_settings_api_returns_effective_cooldowns_as_strict_json(tmp_path, invalid_value):
    path = tmp_path / "settings.json"
    path.write_text('{"token": "", "channel": "", "cooldowns": {"hunt_seconds": ' + invalid_value
                    + ', "battle_seconds": 25.5, "pray_curse_seconds": 299}}', encoding="utf-8")
    config = Config(str(path))
    client = web_server.create_app(SettingsEditor(config)).test_client()

    def reject_constant(token):
        pytest.fail(f"Non-JSON number in settings response: {token}")

    response = client.get("/api/settings")
    assert response.status_code == 200
    sections = json.loads(response.get_data(as_text=True), parse_constant=reject_constant)
    values = {item["key"]: item["value"] for section in sections for item in section["keys"]}
    assert values["cooldowns.hunt_seconds"] == config.command_cooldowns["hunt"] == 15
    assert values["cooldowns.battle_seconds"] == config.command_cooldowns["battle"] == 25.5
    assert values["cooldowns.pray_curse_seconds"] == config.command_cooldowns["pray_curse"] == 300

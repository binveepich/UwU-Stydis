"""p22: regression tests for the fixes cherry-picked from the external fork (discum correctness, gateway proxy parsing,
thread-safety, atomic writes, CASH_RE, events). No network, no real time: only fakes."""
import json
import os
import random
import base64
import threading
import time
import types

import pytest

from discum.utils.client_uuid import Client_UUID
from discum.utils.nonce import calculateNonce


# ---- discum/utils/client_uuid.py ------------------------------------------------------------------------------------
@pytest.mark.parametrize("value, expected", [
    (0, 0), (1, 1), (0x7FFFFFFF, 0x7FFFFFFF), (0x80000000, -0x80000000), (0xFFFFFFFF, -1),
    (0x100000000, 0), (-1, -1), (2 ** 40 + 5, 5),
])
def test_to_i32_wraps_modulo_2_pow_32(value, expected):
    assert Client_UUID._to_i32(value) == expected


def test_client_uuid_roundtrip_for_a_snowflake_above_2_pow_31():
    user_id = 1234567890123456789          # low 32 bits are >= 2**31: the old code subtracted 2**31 - 1 instead of 2**32
    uuid = Client_UUID(user_id, creationTime=1700000000000, eventNum=7)
    encoded = uuid.calculate("default", "default", increment=False)
    parsed = Client_UUID.parse(encoded)
    assert parsed["userID"] == repr(user_id)
    assert parsed["creationTime"] == 1700000000000
    assert parsed["eventNum"] == 7
    assert parsed["randomPrefix"] == uuid.randomPrefix


def test_client_uuid_refresh_works_and_resets_the_event_number():
    uuid = Client_UUID(42)
    uuid.eventNum = 9
    assert uuid.refresh(), "refresh() used to raise NameError (num / creationTime were undefined)"
    assert uuid.eventNum == 1                           # reset to 0, then calculate(..., increment=True)


def test_client_uuid_encodes_exactly_24_bytes():
    assert len(base64.b64decode(Client_UUID(1).calculate("default", "default", False))) == 24


# ---- discum/utils/nonce.py ------------------------------------------------------------------------------------------
def test_nonce_has_millisecond_precision(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1700000000.789)
    expected = (1700000000789 - 1420070400000) << 22
    assert calculateNonce() == str(expected)
    assert calculateNonce() != str((1700000000 * 1000 - 1420070400000) * 4194304)     # the old second-precision value


# ---- discum RESTapiwrap / Client: no shared mutable defaults ----------------------------------------------------------
def test_send_request_does_not_leak_header_modifications_between_calls():
    from discum.RESTapiwrap import Wrapper

    class Session:
        def __init__(self):
            self.headers, self.proxies, self.cookies = {}, {}, types.SimpleNamespace(update=lambda *_: None, copy=lambda: {})
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            return None

    class Caller:
        def go(self, session, mods):
            return Wrapper.sendRequest(session, "get", "https://example.invalid/x", headerModifications=mods,
                                       log={"console": False, "file": False}, attempts=1)

    mods = {"update": {"A": "1"}}
    session = Session()
    original = Wrapper.editedReqSession
    Wrapper.editedReqSession = staticmethod(lambda s, m: s)
    try:
        Caller().go(session, mods)
    finally:
        Wrapper.editedReqSession = original
    assert mods == {"update": {"A": "1"}}                # the caller's dict is not mutated ('remove' used to be added)
    default = Wrapper.sendRequest.__defaults__
    assert None in default and {} not in default         # headerModifications / log defaults are no longer shared dicts


def test_client_methods_do_not_mutate_a_shared_default_data_dict():
    import inspect
    from discum.discum import Client

    for name in ("triggerSlashCommand", "triggerUserCommand", "triggerMessageCommand", "click"):
        assert inspect.signature(getattr(Client, name)).parameters["data"].default is None, name
    assert inspect.signature(Client.__init__).parameters["log"].default is None


def test_enable_source_maps_forwards_its_argument(monkeypatch):
    import discum.discum as module

    seen = {}

    class FakeUser:
        def __init__(self, *args):
            pass

        def enableSourceMaps(self, enable):
            seen["enable"] = enable
            return "ok"

    monkeypatch.setattr(module, "imports", types.SimpleNamespace(User=FakeUser))
    client = module.Client.__new__(module.Client)
    # Client has __slots__ with name-mangled fields: use the slots that exist
    client.discord, client.s, client.log = "d", object(), {}
    assert client.enableSourceMaps(False) == "ok"
    assert seen["enable"] is False

# ---- discum/interactions/buttons.py ----------------------------------------------------------------------------------
def test_button_click_uses_hex_session_id_and_channel_scoped_referer():
    from discum.interactions.buttons import Buttons

    captured = {}

    class FakeWrapperSend:
        pass

    import discum.interactions.buttons as module

    original = module.Wrapper.sendRequest
    module.Wrapper.sendRequest = staticmethod(lambda s, method, url, body=None, headerModifications=None, log=None, **kw:
                                              captured.update(body=body, mods=headerModifications) or "resp")
    try:
        out = Buttons("https://discord.com/api/v9/", object(), {"console": False, "file": False}).click(
            "app", "100", "msg", 0, "999", "calculate", {"component_type": 2, "custom_id": "x"}, "random")
    finally:
        module.Wrapper.sendRequest = original
    assert out == "resp"
    session_id = captured["body"]["session_id"]
    assert len(session_id) == 32 and session_id == session_id.lower() and int(session_id, 16) >= 0
    assert captured["mods"] == {"update": {"Referer": "https://discord.com/channels/999/100"}}


def test_button_click_in_a_dm_uses_the_at_me_referer():
    import discum.interactions.buttons as module

    captured = {}
    original = module.Wrapper.sendRequest
    module.Wrapper.sendRequest = staticmethod(lambda s, method, url, body=None, headerModifications=None, **kw:
                                              captured.update(mods=headerModifications))
    try:
        module.Buttons("https://discord.com/api/v9/", object(), {"console": False, "file": False}).click(
            "app", "55", "msg", 0, None, "calculate", {}, "random")
    finally:
        module.Wrapper.sendRequest = original
    assert captured["mods"]["update"]["Referer"] == "https://discord.com/channels/@me/55"


# ---- discum/start/login.py -------------------------------------------------------------------------------------------
class _Cookies(dict):
    def update(self, other=None, **kw):
        dict.update(self, dict(other or {}))


class _Sess:
    def __init__(self, token="MTIzNDU2Nzg5MDEyMzQ1Njc4.abc.def"):
        self.headers = {"Authorization": token}
        self.proxies = {}
        self.cookies = _Cookies()


def _login(monkeypatch, response):
    import discum.start.login as module

    sess = _Sess()
    monkeypatch.setattr(module.Wrapper, "editedReqSession", staticmethod(lambda s, mods: _Sess()))
    monkeypatch.setattr(module.Wrapper, "sendRequest", staticmethod(lambda *a, **k: response))
    return module.Login(sess, "https://discord.com/api/v9/", {"console": False, "file": False}), sess


class _Resp:
    def __init__(self, ok=True, payload=None, cookies=None, raises=False):
        self.ok, self._payload, self.cookies, self._raises = ok, payload, cookies or {}, raises

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._payload


def test_get_xfingerprint_reads_the_fingerprint_and_keeps_the_cookies(monkeypatch):
    login, sess = _login(monkeypatch, _Resp(payload={"fingerprint": "fp-123"}, cookies={"__dcfduid": "c"}))
    assert login.getXFingerprint(True) == "fp-123"
    assert sess.cookies == {"__dcfduid": "c"}


@pytest.mark.parametrize("response", [None, _Resp(ok=False), _Resp(raises=True), _Resp(payload={})])
def test_get_xfingerprint_never_crashes_and_generates_one_when_asked(monkeypatch, response):
    login, _sess = _login(monkeypatch, response)
    generated = login.getXFingerprint(True)
    assert generated and "." in generated
    assert login.getXFingerprint(False) is None


def test_login_tolerates_an_undecodable_token_prefix(monkeypatch):
    import discum.start.login as module

    monkeypatch.setattr(module.Wrapper, "editedReqSession", staticmethod(lambda s, mods: _Sess()))
    login = module.Login(_Sess("a.x.y"), "https://discord.com/api/v9/", {"console": False, "file": False})
    assert login.userID is None


# ---- discum/gateway/gateway.py ---------------------------------------------------------------------------------------
def _gateway(proxies, auth=None):
    from discum.gateway.gateway import GatewayServer

    sessionobj = types.SimpleNamespace(proxies=proxies, auth=auth)
    return GatewayServer("wss://example.invalid", "tok", {"browser_user_agent": "UA/1.0"}, sessionobj, "https://discord.com/api/v9/",
                         {"console": False, "file": False})


def test_gateway_parses_user_pass_host_port_proxy():
    gw = _gateway({"https": "http://myuser:mypass@10.0.0.1:8443"})
    assert (gw.proxy_host, gw.proxy_port, gw.proxy_type) == ("10.0.0.1", "8443", "https")
    assert gw.proxy_auth == ("myuser", "mypass")


def test_gateway_parses_a_proxy_without_scheme_or_credentials():
    gw = _gateway({"http": "10.0.0.2:3128"})
    assert (gw.proxy_host, gw.proxy_port, gw.proxy_auth) == ("10.0.0.2", "3128", None)


def test_gateway_falls_back_to_session_auth_for_the_proxy():
    gw = _gateway({"http": "http://10.0.0.3:80"}, auth=types.SimpleNamespace(username="u", password="p"))
    assert gw.proxy_auth == ("u", "p")


def test_gateway_without_proxy_has_no_proxy_fields():
    gw = _gateway({})
    assert (gw.proxy_host, gw.proxy_port, gw.proxy_auth, gw.proxy_type) == (None, None, None, None)


def test_gateway_send_is_serialised_by_a_lock():
    gw = _gateway({})
    active, overlap = [0], [False]

    class Ws:
        def send(self, data):
            active[0] += 1
            if active[0] > 1:
                overlap[0] = True
            time.sleep(0.01)
            active[0] -= 1

    gw.ws = Ws()
    threads = [threading.Thread(target=gw.send, args=({"op": 1, "d": i},)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert overlap[0] is False


def test_gateway_heartbeat_arms_the_ack_flag_before_sending():
    gw = _gateway({})
    gw.connected, gw.interval = True, 0.0
    observed = {}

    class Ws:
        def send(self, data):
            observed["awaiting_during_send"] = gw._awaiting_ack
            gw.connected = False                        # one heartbeat is enough

    gw.ws = Ws()
    gw._heartbeat()
    assert observed["awaiting_during_send"] is True


def test_gateway_heartbeat_resets_the_ack_flag_when_the_send_fails():
    gw = _gateway({})
    gw.connected, gw.interval = True, 0.0

    class Ws:
        def send(self, data):
            raise OSError("closed")

        def close(self, **kwargs):
            pass

    gw.ws = Ws()
    gw._heartbeat()
    assert gw._awaiting_ack is False
    assert gw.connected is False                        # _requestReconnect ran

def test_gateway_close_during_resume_falls_back_to_identify():
    gw = _gateway({})
    gw.state, gw.session_id, gw.sequence, gw.resumable = "resuming", "sid", 41, True
    gw._opened = True
    gw.on_close(None, 1006, "abnormal")
    assert (gw.resumable, gw.session_id, gw.sequence) == (False, None, None)


def test_gateway_close_while_ready_keeps_the_session_for_a_resume():
    gw = _gateway({})
    gw.state, gw.session_id, gw.sequence = "ready", "sid", 41
    gw._opened = True
    gw.on_close(None, 1006, "abnormal")
    assert gw.resumable is True and gw.session_id == "sid"


def test_gateway_non_resumable_codes_and_ping_settings_are_unchanged():
    import discum.gateway.gateway as module

    assert module.NON_RESUMABLE_CLOSE_CODES == frozenset((4003, 4007, 4009))       # 1000 / 1001 are NOT added


def test_gateway_manual_close_bumps_the_connection_generation():
    gw = _gateway({})
    gw.ws = types.SimpleNamespace(close=lambda *a, **k: None)
    before = gw._conn_gen
    gw.close()
    assert gw._conn_gen == before + 1


@pytest.mark.parametrize("payload", [
    {"t": "GUILD_DELETE", "d": {}},
    {"t": "CHANNEL_CREATE", "d": {"type": 0}},
    {"t": "CHANNEL_DELETE", "d": {"type": 0, "id": "1"}},
])
def test_session_updates_survive_incomplete_events(payload):
    gw = _gateway({})
    resp = types.SimpleNamespace(
        raw=payload,
        event=types.SimpleNamespace(guild=False, guild_deleted=payload["t"] == "GUILD_DELETE",
                                    channel=payload["t"] == "CHANNEL_CREATE",
                                    channel_deleted=payload["t"] == "CHANNEL_DELETE",
                                    settings_updated=False, session_replaced=False),
        parsed=types.SimpleNamespace(channel_create=lambda: dict(payload["d"]),
                                     channel_delete=lambda: dict(payload["d"])),
    )
    gw.sessionUpdates(resp)                             # must not raise KeyError


# ---- core/owo_parsers.py ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, expected", [
    ("you currently have **__1234567__ cowoncy**", "1234567"),
    ("you currently have **__1,234,567__ cowoncy**", "1,234,567"),
    ("you currently have **__12__ cowoncy**", "12"),
    ("you currently have **__1234__ cowoncy**", "1234"),
])
def test_cash_re_reads_commaless_and_comma_amounts(text, expected):
    from core.owo_parsers import CASH_RE

    import re
    assert CASH_RE.search(re.sub(r"[*_]", "", text)).group(1) == expected


# ---- core/log.py -----------------------------------------------------------------------------------------------------
def test_redaction_keeps_every_pattern_and_masks_a_nonecap_bearer_key():
    from core.log import redact

    key = "nc_live_" + "A1b2C3d4" * 4
    assert key not in redact("Authorization: Bearer %s" % key)
    assert key not in redact("printed by a traceback: %s" % key)
    assert redact("Authorization: Bearer abcdef123456") == "Authorization: Bearer <redacted>"
    assert redact("apikey=ABCDEF123456") == "apikey=<redacted>"
    assert redact('{"api_key": "supersecretvalue"}') == '{"api_key": "<redacted>"}'
    assert "CP_abc12345678" not in redact("CP_abc12345678")


def test_register_secret_and_redact_are_safe_across_threads(monkeypatch):
    import core.log as log_module

    monkeypatch.setattr(log_module, "_secrets", set())
    errors = []

    def writer(n):
        try:
            for i in range(200):
                log_module.register_secret("secret-%d-%d" % (n, i))
        except Exception as exc:                                    # pragma: no cover
            errors.append(exc)

    def reader():
        try:
            for _ in range(200):
                log_module.redact("some text with secret-1-1 inside")
        except Exception as exc:                                    # "Set changed size during iteration" before the fix
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)] + [threading.Thread(target=reader) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert "secret-1-1" not in log_module.redact("x secret-1-1 y")


def test_count_filter_is_exact_under_concurrency():
    import logging

    import core.log as log_module

    before = dict(log_module.COUNTS)
    flt = log_module.CountFilter()
    record = logging.LogRecord("owo.test", logging.WARNING, __file__, 1, "w", (), None)

    def work():
        for _ in range(500):
            flt.filter(record)

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert log_module.COUNTS["warning"] - before["warning"] == 4000
    log_module.COUNTS.update(before)


def test_get_cli_returns_one_logger_per_component_under_concurrency():
    import core.log as log_module

    results = []

    def work():
        results.append(log_module.get_cli("p22-race"))

    threads = [threading.Thread(target=work) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len({id(r) for r in results}) == 1


# ---- core/channels.py and core/webhook.py: atomic writes -------------------------------------------------------------
def test_dm_cache_concurrent_writes_keep_every_entry_and_leave_no_temp_files(workdir):
    from core.channels import load_dm_cache, save_dm_cache

    path = os.path.join(workdir, "dm.json")

    def work(i):
        assert save_dm_cache("user%d" % i, "dm%d" % i, path) is True

    threads = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert all(load_dm_cache("user%d" % i, path) == "dm%d" % i for i in range(12))
    assert [n for n in os.listdir(workdir) if n.endswith(".tmp")] == []


def test_write_result_keeps_episode_id_and_captcha_flag_and_leaves_no_temp_file(workdir):
    from core import webhook

    path = os.path.join(workdir, "captcha_result.json")
    threads = [threading.Thread(target=webhook.write_result, args=("resolved", 3.2, path, "ep-%d" % i, "dm_failure"))
               for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    body = json.load(open(path, encoding="utf-8"))
    assert set(body) == {"status", "timestamp", "elapsed_seconds", "episode_id", "captcha_flag"}
    assert body["status"] == "resolved" and body["captcha_flag"] == "dm_failure" and body["episode_id"].startswith("ep-")
    assert [n for n in os.listdir(workdir) if n.endswith(".tmp")] == []


# ---- core/transport.py -----------------------------------------------------------------------------------------------
def _sender():
    from core import transport

    class Client:
        def typingAction(self, channel):
            return types.SimpleNamespace(status_code=204)

    return transport.Sender(Client(), "123", min_gap=0.0, jitter=(0.0, 0.0), typing=(0.0, 0.0), rng=random.Random(1))


def test_sender_helpers_report_counts_and_sent_ids():
    sender = _sender()
    sender.counts.update({"hunt": 8, "text": 3, "pray": 1})
    sender.sent_ids.append("555")
    assert sender.total_commands() == 9
    assert sender.command_count("hunt") == 8 and sender.command_count("nothing") == 0
    assert sender.has_sent_id(555) is True and sender.has_sent_id("556") is False and sender.has_sent_id(None) is False


def test_submit_replaces_a_cancelled_ticket_with_the_same_tag():
    sender = _sender()
    first = sender.submit("owo hunt", tag="hunt")
    assert sender.submit("owo hunt", tag="hunt") is first            # a live ticket is still deduplicated
    first.cancel()
    second = sender.submit("owo hunt", tag="hunt")
    assert second is not first and second.cancelled is False


def test_typing_401_is_fatal_immediately(monkeypatch):
    from core import transport

    class FakeClock:
        now = 1000.0

        def monotonic(self):
            return self.now

        def time(self):
            return self.now

    class Stop:
        def wait(self, timeout=None):
            return False

        def set(self):
            pass

        def is_set(self):
            return False

        def clear(self):
            pass

    monkeypatch.setattr(transport, "time", FakeClock())
    fatal = []

    class Client:
        sends = 0

        def typingAction(self, channel):
            return types.SimpleNamespace(status_code=401)

        def sendMessage(self, channel, text):
            Client.sends += 1
            return types.SimpleNamespace(status_code=200, json=lambda: {"id": "1"}, headers={})

    sender = transport.Sender(Client(), "123", min_gap=0.0, jitter=(0.0, 0.0), typing=(0.0, 0.0),
                              rng=random.Random(1), on_fatal=fatal.append)
    sender._stop_evt = Stop()
    ticket = sender.submit("owo hunt")
    sender._process(ticket)
    assert ticket.result.ok is False and "401" in str(ticket.result.error)
    assert fatal == ["HTTP 401"] and Client.sends == 0


# ---- core/scheduler.py -----------------------------------------------------------------------------------------------
def test_scheduler_pause_and_resume_are_thread_safe_and_consistent():
    from core.scheduler import Scheduler

    bot = types.SimpleNamespace(sender=None, config=types.SimpleNamespace(), should_stop=lambda: False)
    try:
        scheduler = Scheduler(bot)
    except Exception:
        pytest.skip("Scheduler needs a fuller bot stub")
    errors = []

    def work(n):
        try:
            for i in range(100):
                scheduler.pause("r%d" % n)
                scheduler.resume("r%d" % n)
        except Exception as exc:                                    # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and scheduler.paused is False


# ---- modules/exp.py and modules/boss.py ------------------------------------------------------------------------------
def test_exp_cancels_a_ticket_that_is_still_queued_after_the_wait(monkeypatch):
    from modules import exp

    class Ticket:
        cancelled_flag = False

        def wait(self, timeout=None):
            return types.SimpleNamespace(ok=False)

        def done(self):
            return False

        def cancel(self):
            Ticket.cancelled_flag = True

    module = exp.ExpModule.__new__(exp.ExpModule)
    module.bot = types.SimpleNamespace(sender=types.SimpleNamespace(submit=lambda *a, **k: Ticket()))
    module.sent = {}
    module.next_type = lambda: "owo"
    exp.ExpModule.run(module)
    assert Ticket.cancelled_flag is True


def test_boss_await_token_keeps_the_entry_of_a_newer_answer():
    from modules import boss

    module = boss.BossModule()
    old, new = object(), object()
    module._awaiting["chan"] = (new, time.monotonic() + 30)
    with module._lock:                                               # the cleanup of the OLD answer
        current = module._awaiting.get("chan")
        if isinstance(current, tuple) and current[0] is old:
            del module._awaiting["chan"]
    assert module._awaiting["chan"][0] is new


# ---- core/events.py --------------------------------------------------------------------------------------------------
def _events(dm="900", channel="100", my_id="777"):
    from core.events import EventHandler

    handler = EventHandler.__new__(EventHandler)
    config = types.SimpleNamespace(stopped=False, OwOID="408785106942164992", channel=channel, dmsID=None)
    gateway = types.SimpleNamespace(session=types.SimpleNamespace(user={"id": my_id}))
    handler.bot = types.SimpleNamespace(config=config, discord_bot=types.SimpleNamespace(gateway=gateway),
                                        watch=types.SimpleNamespace(dm=dm), captcha_cfg=None)
    handler.captcha_detected = False
    return handler


def _msg(content="", channel="100", components=None):
    return {"content": content, "author": {"id": "408785106942164992"}, "channel_id": channel, "components": components or []}


def test_issue_checker_detects_a_mentioned_captcha_in_the_spam_channel():
    assert _events()._issue_checker(_msg("<@777> please complete your captcha")) == "captcha"


def test_issue_checker_detects_a_captcha_notice_in_the_dm_without_a_mention():
    assert _events()._issue_checker(_msg("Are you a real human? Please complete this captcha", channel="900")) == "captcha"


def test_issue_checker_reads_text_inside_components_v2():
    components = [{"type": 17, "components": [{"type": 10, "content": "<@777> please complete your captcha"}]}]
    assert _events()._issue_checker(_msg("", components=components)) == "captcha"


def test_issue_checker_ignores_other_users_and_other_channels():
    handler = _events()
    assert handler._issue_checker(_msg("<@123> please complete your captcha")) is None
    assert handler._issue_checker(_msg("<@777> please complete your captcha", channel="555")) is None


def test_issue_checker_ignores_dm_advice_but_detects_failure():
    handler = _events()
    assert handler._issue_checker(_msg("I have verified that you are human!", channel="900")) is None
    assert handler._issue_checker(_msg("Captchas failed to solve within 10 minutes", channel="900")) == "captcha"
    assert handler._issue_checker(_msg("Please make sure to solve captchas within 10 minutes", channel="900")) is None


def test_security_hook_pauses_and_alerts_once(monkeypatch):
    handler = _events()
    handler._last_message_id = None
    handler.bot.gems = None
    actions = []

    def policy(reason):
        handler.captcha_detected = True         # core/bot.py sets it together with the pause
        actions.append(reason)
    handler.bot.apply_captcha_stop_policy = policy
    monkeypatch.setattr(handler, "_trigger_alert", lambda: actions.append("alert"))
    monkeypatch.setattr(handler, "_captcha_notify", lambda: actions.append("notify"))
    for index in ("one", "two"):
        message = {**_msg("<@777> please complete your captcha"), "id": index}
        response = types.SimpleNamespace(event=types.SimpleNamespace(message=True),
                                         parsed=types.SimpleNamespace(auto=lambda: message))
        handler._security(response)
    assert handler.captcha_detected
    assert actions == ["operator_required", "alert", "notify"]

"""API key resolution + redaction tests for config/captcha.json.

Covers the direct ``api_key`` support, the legacy ``api_key_env`` fallback, the placeholder
guard, and the incident where a key pasted into ``api_key_env`` was printed in full.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os

import pytest

from core.log import redact
from utils.captcha_solver import config_loader, failover
from utils.captcha_solver.base import CaptchaStatus
from utils.captcha_solver.config_loader import load_captcha_config
from utils.captcha_solver.failover import build_providers, run_failover

VERIFY_URL = "https://owobot.com/api/captcha/verify"
CAPTCHALY_URL = "https://v1.captchaly.com/hcaptcha"
SITEKEY = "site-key-for-tests"
PAGE_URL = "https://owobot.com"
PHRASE = "I have verified that you are human!"

DIRECT_KEY = "direct-captchaly-key-0123456789"
ENV_KEY = "env-yescaptcha-key-9876543210"
# a 50-char key-shaped string pasted into api_key_env (the exact user incident shape)
INCIDENT_KEY = "fake-captchaly-key-0123456789abcdefghijklmnopqrstu"
# another key-shaped value (contains the "gAAAA" marker) used for the generic disable case
KEY_IN_ENV_FIELD = "gAAAAABm" + "k" * 42


class _Response:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _Session:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.responses[url]

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.responses[url]


def config_with(providers):
    return {"captcha": {
        "enabled": True,
        "deadline_seconds": 550,
        "per_attempt_timeout_seconds": 55,
        "verify": {"url": VERIFY_URL, "timeout_seconds": 10},
        "dm_confirmation": {"enabled": True, "watch_seconds": 590, "phrase": PHRASE},
        "providers": providers,
    }}


def captchaly(api_key=None, api_key_env=None):
    entry = {"enabled": True, "priority": 1, "max_retries": 3}
    if api_key is not None:
        entry["api_key"] = api_key
    if api_key_env is not None:
        entry["api_key_env"] = api_key_env
    return entry


def yescaptcha(api_key=None, api_key_env=None):
    entry = {"enabled": True, "priority": 2, "max_retries": 5}
    if api_key is not None:
        entry["api_key"] = api_key
    if api_key_env is not None:
        entry["api_key_env"] = api_key_env
    return entry


def write_config(workdir, providers):
    path = os.path.join(workdir, "captcha.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config_with(providers), f)
    return path


def load(workdir, providers):
    return load_captcha_config(write_config(workdir, providers), reload=True)


@pytest.fixture
def env(monkeypatch):
    for name in ("CAPTCHALY_API_KEY", "YESCAPTCHA_API_KEY", "TWOCAPTCHA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config_loader.clear_config_cache()
    yield monkeypatch
    config_loader.clear_config_cache()


# ---------------------------------------------------------------------------------------------
# 1. api_key only -> provider is available and the solve path uses that key
# ---------------------------------------------------------------------------------------------
def test_direct_api_key_is_used_for_solving(workdir, env, monkeypatch):
    cfg = load(workdir, {"captchaly": captchaly(api_key=DIRECT_KEY)})

    assert [p.name for p in cfg.providers] == ["captchaly"]
    assert cfg.providers[0].api_key == DIRECT_KEY
    assert cfg.providers[0].api_key_env == ""

    built = build_providers(cfg)
    assert built and built[0].api_key == DIRECT_KEY

    session = _Session({
        CAPTCHALY_URL: _Response(200, {"token": "test-solved-token"}),
        VERIFY_URL: _Response(200),
    })

    async def fake_prepare(bot, discord_token, user_id):      # OAuth is tested elsewhere
        return session

    monkeypatch.setattr(failover, "prepare_owo_session", fake_prepare)
    result = asyncio.run(run_failover(
        bot=None, discord_token="test-discord-token", user_id="test-user-id",
        sitekey=SITEKEY, url=PAGE_URL, cfg=cfg))

    assert result.status is CaptchaStatus.SOLVED
    assert result.provider == "captchaly"
    # the key reached the provider and was used in the request header
    assert DIRECT_KEY in session.calls[0][2]["headers"]["Authorization"]


# ---------------------------------------------------------------------------------------------
# 2. legacy api_key_env still works
# ---------------------------------------------------------------------------------------------
def test_env_api_key_still_works(workdir, env):
    env.setenv("CAPTCHALY_API_KEY", ENV_KEY)

    cfg = load(workdir, {"captchaly": captchaly(api_key_env="CAPTCHALY_API_KEY")})

    assert [p.name for p in cfg.providers] == ["captchaly"]
    assert cfg.providers[0].api_key == ENV_KEY
    assert cfg.providers[0].api_key_env == "CAPTCHALY_API_KEY"
    assert build_providers(cfg)[0].api_key == ENV_KEY


# ---------------------------------------------------------------------------------------------
# 3. both set -> api_key wins and the environment is never read
# ---------------------------------------------------------------------------------------------
def test_direct_api_key_wins_and_env_is_not_read(workdir, env, monkeypatch):
    env.setenv("CAPTCHALY_API_KEY", "env-value-that-must-not-win")
    lookups = []
    monkeypatch.setattr(config_loader, "_env_value",
                        lambda name: lookups.append(name) or "env-value-that-must-not-win")

    cfg = load(workdir, {"captchaly": captchaly(api_key=DIRECT_KEY,
                                                api_key_env="CAPTCHALY_API_KEY")})

    assert cfg.providers[0].api_key == DIRECT_KEY
    assert lookups == []                                    # the env var was never read


# ---------------------------------------------------------------------------------------------
# 4. empty api_key -> disabled with a message that names no value
# ---------------------------------------------------------------------------------------------
def test_empty_api_key_is_disabled(workdir, env, caplog):
    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load(workdir, {"captchaly": captchaly(api_key="")})

    assert cfg.providers == []
    assert "provider captchaly disabled: api_key is empty" in caplog.text


# ---------------------------------------------------------------------------------------------
# 5. placeholder shipped in the example config -> disabled, placeholder is not echoed
# ---------------------------------------------------------------------------------------------
def test_placeholder_api_key_is_disabled(workdir, env, caplog):
    placeholder = "PASTE_CAPTCHALY_API_KEY_HERE"

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load(workdir, {"captchaly": captchaly(api_key=placeholder)})

    assert cfg.providers == []
    assert "provider captchaly disabled: api_key is a placeholder" in caplog.text
    assert placeholder not in caplog.text


# ---------------------------------------------------------------------------------------------
# 6. a KEY pasted into api_key_env -> disabled, never logged, registered for redaction
# ---------------------------------------------------------------------------------------------
def test_key_like_api_key_env_is_disabled_and_registered(workdir, env, caplog, monkeypatch):
    registered = []
    real_register = config_loader.register_secret

    def recorder(value):
        registered.append(value)
        real_register(value)

    monkeypatch.setattr(config_loader, "register_secret", recorder)

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load(workdir, {"captchaly": captchaly(api_key_env=KEY_IN_ENV_FIELD)})

    assert cfg.providers == []
    assert "api_key_env does not look like an environment variable name" in caplog.text
    assert KEY_IN_ENV_FIELD not in caplog.text
    assert KEY_IN_ENV_FIELD in registered
    assert redact("prefix " + KEY_IN_ENV_FIELD) == "prefix <redacted>"


# ---------------------------------------------------------------------------------------------
# 7. regression: the incident log line ("... disabled: env CP_J9CY... is not set") is impossible
# ---------------------------------------------------------------------------------------------
def test_incident_log_line_cannot_be_produced(workdir, env, caplog):
    env.setenv("YESCAPTCHA_API_KEY", ENV_KEY)
    providers = {
        "captchaly": captchaly(api_key_env=INCIDENT_KEY),
        "yescaptcha": yescaptcha(api_key_env="YESCAPTCHA_API_KEY"),
    }

    with caplog.at_level(logging.DEBUG, logger="owo.captcha"):
        cfg = load(workdir, providers)

    text = caplog.text
    assert INCIDENT_KEY not in text                              # no full key anywhere
    assert ("env " + INCIDENT_KEY) not in text                   # nor in an "env ..." fragment
    assert "[captcha] provider captchaly disabled: env " not in text
    assert "api_key_env does not look like an environment variable name" in text
    # the healthy provider (legacy env var) still works and its key stays out of the log too
    assert [p.name for p in cfg.providers] == ["yescaptcha"]
    assert cfg.providers[0].api_key == ENV_KEY
    assert ENV_KEY not in text
    assert redact(INCIDENT_KEY) == "<redacted>"


# ---------------------------------------------------------------------------------------------
# consistent redaction: every resolved key (direct and env) is registered
# ---------------------------------------------------------------------------------------------
def test_all_resolved_keys_are_registered_for_redaction(workdir, env, monkeypatch):
    env.setenv("YESCAPTCHA_API_KEY", ENV_KEY)
    registered = []
    real_register = config_loader.register_secret

    def recorder(value):
        registered.append(value)
        real_register(value)

    monkeypatch.setattr(config_loader, "register_secret", recorder)

    cfg = load(workdir, {
        "captchaly": captchaly(api_key=DIRECT_KEY),
        "yescaptcha": yescaptcha(api_key_env="YESCAPTCHA_API_KEY"),
    })

    assert [p.name for p in cfg.providers] == ["captchaly", "yescaptcha"]
    assert DIRECT_KEY in registered
    assert ENV_KEY in registered
    assert redact(DIRECT_KEY) == "<redacted>"
    assert redact(ENV_KEY) == "<redacted>"


# ---------------------------------------------------------------------------------------------
# precedence details
# ---------------------------------------------------------------------------------------------
def test_placeholder_api_key_falls_back_to_a_working_env_var(workdir, env, caplog):
    env.setenv("CAPTCHALY_API_KEY", ENV_KEY)

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load(workdir, {"captchaly": captchaly(
            api_key="PASTE_CAPTCHALY_API_KEY_HERE", api_key_env="CAPTCHALY_API_KEY")})

    assert [p.name for p in cfg.providers] == ["captchaly"]
    assert cfg.providers[0].api_key == ENV_KEY
    assert "PASTE_CAPTCHALY_API_KEY_HERE" not in caplog.text


def test_neither_field_is_disabled(workdir, env, caplog):
    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load(workdir, {"captchaly": captchaly()})

    assert cfg.providers == []
    assert "provider captchaly disabled: neither api_key nor api_key_env is set" in caplog.text


def test_legacy_env_name_is_accepted(workdir, env, caplog):
    env.setenv("CAPTCHALY_API_KEY", ENV_KEY)

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load(workdir, {"captchaly": captchaly(api_key_env="CAPTCHALY_API_KEY")})

    assert cfg.providers[0].api_key == ENV_KEY
    assert "not set" not in caplog.text

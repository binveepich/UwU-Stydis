"""Tests for config_loader (config/captcha.json): schema validation, env resolution, cache."""
from __future__ import annotations

import json
import logging
import os

import pytest

from utils.captcha_solver import config_loader
from utils.captcha_solver.config_loader import ConfigError, load_captcha_config

PHRASE = "I have verified that you are human!"
VERIFY_URL = "https://owobot.com/api/captcha/verify"


def valid_config():
    return {
        "captcha": {
            "enabled": True,
            "deadline_seconds": 550,
            "per_attempt_timeout_seconds": 55,
            "verify": {"url": VERIFY_URL, "timeout_seconds": 10},
            "dm_confirmation": {"enabled": True, "watch_seconds": 590, "phrase": PHRASE},
            "providers": {
                "captchaly": {
                    "enabled": True, "priority": 1, "max_retries": 3,
                    "api_key_env": "CAPTCHALY_API_KEY",
                },
                "yescaptcha": {
                    "enabled": True, "priority": 2, "max_retries": 5,
                    "api_key_env": "YESCAPTCHA_API_KEY",
                    "website_key": "site-key-for-tests",
                    "website_url": "https://owobot.com",
                },
                "2captcha": {
                    "enabled": False, "priority": 3, "max_retries": 3,
                    "api_key_env": "TWOCAPTCHA_API_KEY",
                },
            },
        }
    }


def write_config(workdir, data):
    path = os.path.join(workdir, "captcha.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(data))
    return path


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CAPTCHALY_API_KEY", "test-key-captchaly")
    monkeypatch.setenv("YESCAPTCHA_API_KEY", "test-key-yescaptcha")
    monkeypatch.delenv("TWOCAPTCHA_API_KEY", raising=False)
    config_loader.clear_config_cache()
    yield monkeypatch
    config_loader.clear_config_cache()


def test_valid_config_loads_sorted_enabled_only(workdir, env):
    cfg = load_captcha_config(write_config(workdir, valid_config()), reload=True)

    assert cfg.enabled is True
    assert cfg.deadline_seconds == 550
    assert cfg.per_attempt_timeout == 55
    assert cfg.verify.url == VERIFY_URL
    assert cfg.verify.timeout_seconds == 10
    assert cfg.dm_confirmation.phrase == PHRASE
    assert [p.name for p in cfg.providers] == ["captchaly", "yescaptcha"]   # 2captcha disabled
    assert [p.priority for p in cfg.providers] == [1, 2]
    assert cfg.providers[0].api_key == "test-key-captchaly"
    assert cfg.providers[0].per_attempt_timeout == 55
    assert cfg.providers[1].website_key == "site-key-for-tests"
    assert cfg.website_key == config_loader.DEFAULT_WEBSITE_KEY
    assert cfg.website_url == config_loader.DEFAULT_WEBSITE_URL


def test_config_is_cached_until_reload(workdir, env):
    path = write_config(workdir, valid_config())
    first = load_captcha_config(path)
    assert load_captcha_config(path) is first

    data = valid_config()
    data["captcha"]["providers"]["captchaly"]["max_retries"] = 7
    write_config(workdir, data)
    assert load_captcha_config(path) is first                 # cache hit
    reloaded = load_captcha_config(path, reload=True)
    assert reloaded is not first
    assert reloaded.providers[0].max_retries == 7


def test_missing_env_var_disables_provider_with_warning(workdir, env, caplog):
    env.delenv("YESCAPTCHA_API_KEY", raising=False)
    path = write_config(workdir, valid_config())

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load_captcha_config(path, reload=True)

    assert [p.name for p in cfg.providers] == ["captchaly"]
    assert "yescaptcha" in caplog.text
    assert "YESCAPTCHA_API_KEY" in caplog.text          # env NAME is fine...
    assert "test-key-captchaly" not in caplog.text      # ...the key value never is
    assert "test-key-yescaptcha" not in caplog.text


def test_load_logs_one_summary_line_without_keys(workdir, env, caplog):
    path = write_config(workdir, valid_config())

    with caplog.at_level(logging.INFO, logger="owo.captcha"):
        load_captcha_config(path, reload=True)

    lines = [r.getMessage() for r in caplog.records
             if r.name.startswith("owo.captcha") and "config loaded" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].startswith("[captcha] config loaded: enabled=True providers=captchaly,yescaptcha")
    assert "test-key" not in lines[0]


def test_missing_file_raises_config_error(workdir, env):
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(os.path.join(workdir, "does-not-exist.json"), reload=True)
    assert "not found" in str(excinfo.value)


def test_invalid_json_raises_config_error(workdir, env):
    path = os.path.join(workdir, "captcha.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write("{not json")
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(path, reload=True)
    assert "not valid JSON" in str(excinfo.value)


@pytest.mark.parametrize("mutate, expected", [
    (lambda data: data["captcha"].pop("enabled"), "captcha.enabled"),
    (lambda data: data["captcha"].__setitem__("deadline_seconds", 0), "deadline_seconds"),
    (lambda data: data["captcha"].__setitem__("deadline_seconds", 601), "deadline_seconds"),
    (lambda data: data["captcha"].__setitem__("per_attempt_timeout_seconds", 0),
     "per_attempt_timeout_seconds"),
    (lambda data: data["captcha"]["providers"]["captchaly"].pop("priority"), "priority"),
    (lambda data: data["captcha"]["providers"]["captchaly"].pop("max_retries"), "max_retries"),
    (lambda data: data["captcha"]["providers"]["captchaly"].__setitem__("max_retries", 0),
     "max_retries"),
    (lambda data: data["captcha"]["providers"]["yescaptcha"].__setitem__("priority", 1),
     "priority 1"),
])
def test_schema_validation(workdir, env, mutate, expected):
    data = valid_config()
    mutate(data)
    with pytest.raises(ConfigError) as excinfo:
        load_captcha_config(write_config(workdir, data), reload=True)
    assert expected in str(excinfo.value)


def test_disabled_provider_is_not_validated(workdir, env):
    data = valid_config()
    del data["captcha"]["providers"]["2captcha"]["max_retries"]   # disabled: not validated
    cfg = load_captcha_config(write_config(workdir, data), reload=True)
    assert [p.name for p in cfg.providers] == ["captchaly", "yescaptcha"]


def test_enabled_provider_without_any_key_field_is_disabled(workdir, env, caplog):
    """No api_key and no api_key_env: the provider is disabled, the config still loads."""
    data = valid_config()
    data["captcha"]["providers"]["captchaly"].pop("api_key_env")

    with caplog.at_level(logging.WARNING, logger="owo.captcha"):
        cfg = load_captcha_config(write_config(workdir, data), reload=True)

    assert [p.name for p in cfg.providers] == ["yescaptcha"]
    assert ("provider captchaly disabled: neither api_key nor api_key_env is set"
            in caplog.text)


def test_no_providers_left_returns_empty_list(workdir, env):
    data = valid_config()
    for entry in data["captcha"]["providers"].values():
        entry["enabled"] = False
    cfg = load_captcha_config(write_config(workdir, data), reload=True)
    assert cfg.providers == []
    assert cfg.enabled is True


def test_config_path_env_override(workdir, env):
    path = write_config(workdir, valid_config())
    env.setenv("OWO_CAPTCHA_CONFIG", path)
    try:
        cfg = load_captcha_config(reload=True)
        assert cfg.source == path
    finally:
        env.delenv("OWO_CAPTCHA_CONFIG", raising=False)


def test_shipped_config_file_is_valid(env):
    """The checked-in config/captcha.json must satisfy the loader."""
    config_loader.clear_config_cache()
    cfg = load_captcha_config(reload=True)
    try:
        assert cfg.deadline_seconds == 550
        assert cfg.per_attempt_timeout == 55
        assert cfg.verify.url == VERIFY_URL
        assert cfg.dm_confirmation.phrase == PHRASE
        names = {p.name for p in cfg.providers}
        assert names <= {"captchaly", "yescaptcha", "2captcha"}
        # 2captcha is disabled in the shipped file
        assert "2captcha" not in names
    finally:
        config_loader.clear_config_cache()

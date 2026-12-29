"""Load and validate ``config/captcha.json``.

API key resolution:
  - api_key:      direct value. Preferred. Paste your key here.
  - api_key_env:  name of an environment variable containing the
                  key. Legacy. Kept for backward compatibility.
  - api_key takes precedence when both are set.
  - Keys are registered with register_secret() before any logging
    to prevent leaks.

Schema (all keys mandatory unless stated otherwise)::

    {
      "captcha": {
        "enabled": true,
        "deadline_seconds": 550,                  # 0 < value <= 600
        "per_attempt_timeout_seconds": 55,        # > 0
        "safety_margin_seconds": 2.0,             # >= 0, < deadline_seconds (room for verify)
        "verify": {"url": "https://owobot.com/api/captcha/verify", "timeout_seconds": 10},
        "dm_confirmation": {"enabled": true, "watch_seconds": 590,
                            "phrase": "I have verified that you are human!"},
        "providers": {
          "captchaly":  {"enabled": true,  "priority": 1, "max_retries": 3,
                         "api_key": "<paste the key here>"},
          "yescaptcha": {"enabled": true,  "priority": 2, "max_retries": 5,
                         "api_key": "<paste the key here>",
                         "website_key": "...", "website_url": "https://owobot.com"},
          "2captcha":   {"enabled": false, "priority": 3, "max_retries": 3,
                         "api_key_env": "TWOCAPTCHA_API_KEY"}   # legacy form still works
        }
      }
    }

Rules:

* ``ConfigError`` for a broken schema (see ``_validate_*``), never a traceback for the owner.
* A provider key comes from ``api_key`` (direct value, preferred) or from ``api_key_env``
  (environment variable name, legacy). ``api_key`` wins when both are set.
* Placeholder values shipped in the example config count as "not set", so an unfilled config
  disables the provider instead of trying to solve with an obvious placeholder.
* An enabled provider without a usable key is logged as a warning and disabled -- the
  remaining providers (or a MISCONFIGURED result) decide what happens. The warning never
  contains the key value, and never echoes ``api_key_env`` when that field holds a key by
  mistake (the "env CP_... is not set" incident).
* ``providers`` in the returned object is sorted by priority and only holds enabled providers.
* The result is cached per config path; ``reload_captcha_config()`` forces a re-read.

Phase 1 optional provider keys (all default to "absent"; the shipped configs do not use them)::

    "min_retries": 3,                  # int; missing -> derived as max_retries (runtime unchanged)
    "per_attempt_timeout_seconds": 120, # > 0; stored on ProviderConfig, IGNORED at runtime today
    "balance_low_threshold": 30,        # int > 0; stored, IGNORED at runtime today (Phase 3 gate)

* When ``min_retries`` is present the pair ``(min_retries, max_retries)`` is clamped into
  ``[MIN_RETRY_BUDGET, MAX_RETRY_BUDGET]`` (3..5) and a crossed pair is swapped; the clamp is
  recorded in ``ProviderConfig.validation_notes`` and logged as a warning. A config that only
  sets ``max_retries`` (every config shipped today, including production) is never clamped, so
  the runtime retry count cannot change because of this field.
* Unknown keys inside a provider table raise ``ConfigError`` (typo protection); disabled
  providers are still skipped before that validation, exactly as before.

Phase 2.5 additions (hCaptcha-only schema, enforced here, inert at runtime)::

    "scope": "hcaptcha",                    # optional; any other value is a ConfigError (R-27)
    "verify": {"status_code_only": true},   # optional; `false` is a ConfigError (R-26, locked)
    "provider_options": { ... }             # optional per provider, allow-listed (R-15..R-24)

* ``per_attempt_timeout_seconds`` must now be **> 5** at both the captcha and provider level
  (R-25): the providers treat a budget of 5 s or less as "cannot even start".
* ``provider_options`` is consumed by the provider implementation (Phase 3/4), never by
  failover: captchaly gets endpoint/captcha_type/rqdata/proxy toggles, yescaptcha gets
  task_type/poll/soft_id/rqdata/userAgent toggles, and ``2captcha`` gets
  api_version/task_type/poll/soft_id. ``send_*: true`` is rejected until the capability exists,
  so a toggle can never be a silent no-op.
* The JSON provider key for 2captcha stays ``"2captcha"`` (Q-20 deferred to Phase 4).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .base import log_info, log_warn

try:                                    # redaction + secret registration live in core.log
    from core.log import redact, register_secret
except Exception:                       # pragma: no cover - standalone tooling/tests
    def register_secret(value):
        return None

    def redact(text):
        return text

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "config", "captcha.json")
CONFIG_PATH_ENV = "CAPTCHA_CONFIG_PATH"             # e.g. config/captcha.livetest.json
LEGACY_CONFIG_PATH_ENV = "OWO_CAPTCHA_CONFIG"       # previous name, still honoured

DEFAULT_WEBSITE_KEY = "a6a1d5ce-612d-472d-8e37-7601408fbc09"
DEFAULT_WEBSITE_URL = "https://owobot.com"
DEFAULT_VERIFY_URL = "https://owobot.com/api/captcha/verify"
DEFAULT_DM_PHRASE = "I have verified that you are human!"
MAX_DEADLINE_SECONDS = 600.0

# Phase 1: the retry budget pair (min_retries/max_retries) is clamped into this range, mirroring
# Project A (CHANGELOG: "retry budget drawn from min_retries..max_retries, enforced 3..5").
MIN_RETRY_BUDGET = 3
MAX_RETRY_BUDGET = 5

# Phase 1: the only keys a provider table may contain. Unknown keys are a ConfigError, so a typo
# ("max_retry", "websiteUrl") fails at load time instead of being silently ignored.
ALLOWED_PROVIDER_KEYS = frozenset({
    "enabled", "priority", "max_retries", "min_retries",
    "per_attempt_timeout_seconds", "balance_low_threshold",
    "api_key", "api_key_env", "website_key", "website_url",
    # Phase 2.5: provider-specific, hCaptcha-scoped knobs (validated below, inert at runtime)
    "provider_options",
})

# Phase 2.5: a per-attempt budget at or below this many seconds makes every attempt return
# budget_insufficient immediately (captchaly/yescaptcha/2captcha all guard on <= 5), so it is a
# configuration error rather than a slow solve.
MIN_ATTEMPT_TIMEOUT_SECONDS = 5.0

# Phase 2.5: the only hCaptcha-scoped option keys each provider accepts. Keys are provider names
# as they appear in the JSON ("2captcha" stays until Q-20 is reopened).
PROVIDER_OPTION_KEYS = {
    "captchaly": frozenset({
        "endpoint_standard", "endpoint_enterprise", "auto_detect_enterprise",
        "captcha_type", "send_rqdata", "send_proxy",
    }),
    "yescaptcha": frozenset({
        "task_type", "fallback_task_type", "poll_interval_seconds", "poll_max_attempts",
        "send_user_agent", "send_rqdata", "soft_id",
    }),
    "2captcha": frozenset({
        "api_version", "task_type", "poll_interval_seconds", "soft_id",
    }),
    # 4th provider (https://api.nonecap.com); the only hCaptcha knobs it has
    "nonecap": frozenset({
        "wait_seconds", "poll_interval_seconds", "poll_max_attempts", "balance_low_threshold",
    }),
}
NONECAP_WAIT_SECONDS_BOUNDS = (1, 90)
CAPTCHALY_CAPTCHA_TYPES = frozenset({"standard", "enterprise"})
YESCAPTCHA_TASK_TYPES = frozenset({"HCaptchaTaskProxyless", "HCaptchaTaskProxylessM1"})
TWOCAPTCHA_API_VERSIONS = frozenset({"v1", "v2"})
TWOCAPTCHA_TASK_TYPE = "HCaptchaTaskProxyless"
POLL_INTERVAL_SECONDS_BOUNDS = (1.0, 10.0)
POLL_MAX_ATTEMPTS_BOUNDS = (10, 120)

# Placeholders shipped in the example config: they count as "no key set".
KEY_PLACEHOLDERS = frozenset({
    "PASTE_CAPTCHALY_API_KEY_HERE",
    "PASTE_YESCAPTCHA_API_KEY_HERE",
    "PASTE_2CAPTCHA_API_KEY_HERE",
    "PASTE_NONECAP_API_KEY_HERE",
    "",
    "YOUR_API_KEY",
    "CHANGE_ME",
})

# Heuristic that tells a KEY apart from an environment variable NAME (the incident being fixed:
# a key pasted into `api_key_env` made the loader print the key in its "env ... is not set" line).
KEY_MIN_LENGTH = 20
KEY_MARKERS = ("CP_", "gAAAA", "AIza", "nc_live_", "nc_test_")
_KEY_SHAPE = re.compile(r"[A-Za-z0-9_\-]{25,}")


class ConfigError(Exception):
    """config/captcha.json is missing, unreadable or violates the schema."""


@dataclass
class ProviderConfig:
    name: str
    enabled: bool
    priority: int
    max_retries: int
    # validated environment variable NAME (never a key value; empty when the key is direct)
    api_key_env: str = ""
    # resolved key: excluded from repr() so it cannot leak through a debug print / traceback
    api_key: str = field(default="", repr=False)
    website_key: str = DEFAULT_WEBSITE_KEY
    website_url: str = DEFAULT_WEBSITE_URL
    per_attempt_timeout: float = 55.0
    # ── Phase 1 additions (surface only; no runtime consumer until Phase 2/3) ──
    # lower bound of the retry budget. Derived as max_retries when the key is absent, so a
    # config that only sets max_retries keeps min_retries == max_retries (behaviour unchanged).
    min_retries: Optional[int] = None
    # accepted from the JSON and stored here, but the runtime keeps using per_attempt_timeout
    # above. Phase 2 flips the failover loop onto this field.
    per_attempt_timeout_seconds: Optional[float] = None
    # accepted and stored; Phase 3 (yescaptcha) uses it as the pre-solve balance gate.
    balance_low_threshold: Optional[int] = None
    # non-fatal validation messages (e.g. a clamped retry budget); the loader also logs them
    validation_notes: List[str] = field(default_factory=list)
    # ── Phase 2.5: provider-specific, hCaptcha-scoped knobs ──
    # Validated by config_loader (allow-list + per-provider rules) and consumed by the PROVIDER
    # implementation in Phase 3/4, never by failover. Empty when the block is absent.
    provider_options: Dict[str, Any] = field(default_factory=dict)


@dataclass
class VerifyConfig:
    url: str = DEFAULT_VERIFY_URL
    timeout_seconds: float = 10.0
    # Phase 2.5: documentation + lock of the intentional status-200-only parity with Project A.
    # The loader rejects `false`; nothing reads this field at runtime.
    status_code_only: bool = True


@dataclass
class DmConfirmationConfig:
    enabled: bool = True
    watch_seconds: float = 590.0
    phrase: str = DEFAULT_DM_PHRASE


@dataclass
class CaptchaConfig:
    enabled: bool
    deadline_seconds: float
    per_attempt_timeout: float
    verify: VerifyConfig
    dm_confirmation: DmConfirmationConfig
    providers: List[ProviderConfig]
    website_key: str = DEFAULT_WEBSITE_KEY
    website_url: str = DEFAULT_WEBSITE_URL
    # seconds kept free at the end of the episode so the verify call can still complete (H1)
    safety_margin_seconds: float = 2.0
    source: str = ""                        # path the config was read from (for log messages)


_CACHE: Dict[str, CaptchaConfig] = {}


# ---------------------------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------------------------
def config_path(path: Optional[str] = None) -> str:
    """Absolute path of the captcha config.

    Order: explicit argument > ``CAPTCHA_CONFIG_PATH`` > legacy ``OWO_CAPTCHA_CONFIG`` >
    ``config/captcha.json``.
    """
    if path:
        return os.path.abspath(path)
    for name in (CONFIG_PATH_ENV, LEGACY_CONFIG_PATH_ENV):
        env = os.environ.get(name)
        if env:
            return os.path.abspath(env)
    return DEFAULT_CONFIG_PATH


def load_captcha_config(path: Optional[str] = None, reload: bool = False) -> CaptchaConfig:
    """Read + validate the config. Cached after the first successful load (callers call it per episode)."""
    resolved = config_path(path)
    if not reload and resolved in _CACHE:
        return _CACHE[resolved]
    cfg = _load(resolved)
    _CACHE[resolved] = cfg
    return cfg


def reload_captcha_config(path: Optional[str] = None) -> CaptchaConfig:
    """Drop the cache and read the file again (owner changed a toggle / added a key)."""
    return load_captcha_config(path, reload=True)


def clear_config_cache() -> None:
    _CACHE.clear()


# ---------------------------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------------------------
def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise ConfigError("captcha config not found: %s" % path) from None
    except OSError as exc:
        raise ConfigError("captcha config is not readable (%s): %s" % (path, type(exc).__name__)) from None
    except ValueError as exc:
        raise ConfigError("captcha config is not valid JSON (%s): %s" % (path, exc)) from None
    if not isinstance(raw, dict):
        raise ConfigError("captcha config must contain a JSON object: %s" % path)
    return raw


def _load(path: str) -> CaptchaConfig:
    raw = _read_json(path)
    root = raw.get("captcha")
    if not isinstance(root, dict):
        raise ConfigError("captcha section is missing in %s" % path)

    if "enabled" not in root:
        raise ConfigError("captcha.enabled is missing")
    enabled = root["enabled"]
    if not isinstance(enabled, bool):
        raise ConfigError("captcha.enabled must be true or false (got %r)" % (enabled,))

    # R-27 (Phase 2.5): this file is hCaptcha-only. A future non-hCaptcha integration must be a
    # separate sibling provider block, never a different value here.
    scope = root.get("scope")
    if scope is not None and scope != "hcaptcha":
        raise ConfigError("captcha.scope must be 'hcaptcha' (got %r); non-hCaptcha providers "
                          "belong in a separate provider block" % (scope,))

    deadline = _number(root.get("deadline_seconds"), "captcha.deadline_seconds")
    if deadline <= 0 or deadline > MAX_DEADLINE_SECONDS:
        raise ConfigError("captcha.deadline_seconds must be > 0 and <= %d (got %s)"
                          % (MAX_DEADLINE_SECONDS, _fmt(deadline)))

    per_attempt = _number(root.get("per_attempt_timeout_seconds"),
                          "captcha.per_attempt_timeout_seconds")
    # R-25 (Phase 2.5 tightening): <= 5 s makes every attempt fail on the providers' own guard.
    if per_attempt <= MIN_ATTEMPT_TIMEOUT_SECONDS:
        raise ConfigError("captcha.per_attempt_timeout_seconds must be > %g (got %s)"
                          % (MIN_ATTEMPT_TIMEOUT_SECONDS, _fmt(per_attempt)))

    safety_margin = _number(root.get("safety_margin_seconds", 2.0),
                            "captcha.safety_margin_seconds")
    if safety_margin < 0:
        raise ConfigError("captcha.safety_margin_seconds must be >= 0 (got %s)"
                          % _fmt(safety_margin))
    if safety_margin >= deadline:
        raise ConfigError("captcha.safety_margin_seconds must be < captcha.deadline_seconds")

    website_key = root.get("website_key") or DEFAULT_WEBSITE_KEY
    website_url = root.get("website_url") or DEFAULT_WEBSITE_URL
    verify = _load_verify(root.get("verify"))
    dm_confirmation = _load_dm_confirmation(root.get("dm_confirmation"))
    providers = _load_providers(root.get("providers"), per_attempt, website_key, website_url)

    cfg = CaptchaConfig(
        enabled=enabled,
        deadline_seconds=deadline,
        per_attempt_timeout=per_attempt,
        verify=verify,
        dm_confirmation=dm_confirmation,
        providers=providers,
        website_key=website_key,
        website_url=website_url,
        safety_margin_seconds=safety_margin,
        source=path,
    )
    names = ",".join(p.name for p in providers) or "none"
    log_info("[captcha] config loaded: enabled=%s providers=%s" % (enabled, names))
    return cfg


def _load_verify(raw: Any) -> VerifyConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("captcha.verify must be an object")
    url = raw.get("url", DEFAULT_VERIFY_URL)
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ConfigError("captcha.verify.url must be an http(s) URL")
    timeout = _number(raw.get("timeout_seconds", 10.0), "captcha.verify.timeout_seconds")
    if timeout <= 0:
        raise ConfigError("captcha.verify.timeout_seconds must be > 0 (got %s)" % _fmt(timeout))
    # R-26 (Phase 2.5): status-200-only is intentional parity with Project A (audit "Parity
    # note"). The key exists to lock that decision, not to allow changing it.
    status_code_only = raw.get("status_code_only", True)
    if not isinstance(status_code_only, bool):
        raise ConfigError("captcha.verify.status_code_only must be true or false")
    if status_code_only is not True:
        raise ConfigError("captcha.verify.status_code_only is locked to true: the verify "
                          "endpoint is treated as status-200-only by design (Project A parity)")
    return VerifyConfig(url=url, timeout_seconds=timeout, status_code_only=True)


def _load_dm_confirmation(raw: Any) -> DmConfirmationConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("captcha.dm_confirmation must be an object")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("captcha.dm_confirmation.enabled must be true or false")
    watch_seconds = _number(raw.get("watch_seconds", 590.0),
                            "captcha.dm_confirmation.watch_seconds")
    if watch_seconds <= 0:
        raise ConfigError("captcha.dm_confirmation.watch_seconds must be > 0 (got %s)"
                          % _fmt(watch_seconds))
    phrase = raw.get("phrase", DEFAULT_DM_PHRASE)
    if not isinstance(phrase, str) or not phrase.strip():
        raise ConfigError("captcha.dm_confirmation.phrase must be a non-empty string")
    return DmConfirmationConfig(enabled=enabled, watch_seconds=watch_seconds, phrase=phrase)


# ---------------------------------------------------------------------------------------------
# API key resolution (direct value preferred, environment variable name for legacy configs)
# ---------------------------------------------------------------------------------------------
def _env_value(name: str) -> str:
    """Environment lookup.

    ``name`` has already been validated as an environment variable NAME: a key-like value in
    ``api_key_env`` is rejected (and registered as a secret) before this function is reached, so
    a pasted key never becomes the argument of an environment lookup.
    """
    return (os.environ.get(name) or "").strip()


def _is_placeholder(value: Any) -> bool:
    """True for the "paste your key here" strings of the shipped example config."""
    return isinstance(value, str) and value.strip().upper() in KEY_PLACEHOLDERS


def _looks_like_key(value: Any) -> bool:
    """Heuristic: the config author pasted the KEY into ``api_key_env`` instead of a name."""
    candidate = value.strip() if isinstance(value, str) else ""
    if len(candidate) < KEY_MIN_LENGTH or any(ch.isspace() for ch in candidate):
        return False
    if any(marker in candidate for marker in KEY_MARKERS):
        return True
    return _KEY_SHAPE.fullmatch(candidate) is not None


def _resolve_api_key(name: str, entry: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Return ``(api_key, api_key_env_name)`` for one enabled provider, or None to disable it.

    Resolution order: ``api_key`` (direct value) -> ``api_key_env`` (environment lookup) -> none.
    Every resolved key -- and every ``api_key_env`` value that looks like a key -- goes through
    ``register_secret()`` BEFORE any log line, so the logger's redaction filter masks it even if
    a later message accidentally includes it. The warnings never contain the value.
    """
    raw_key = entry.get("api_key")
    raw_env = entry.get("api_key_env")
    has_key = "api_key" in entry
    has_env = "api_key_env" in entry

    # 1) safety net: a KEY pasted into api_key_env (the incident this change fixes)
    env_name = ""
    env_was_key = False
    if isinstance(raw_env, str) and raw_env.strip():
        candidate = raw_env.strip()
        if _is_placeholder(candidate):
            pass                                    # reported below as "api_key is a placeholder"
        elif _looks_like_key(candidate):
            register_secret(candidate)              # BEFORE the warning below
            env_was_key = True
        else:
            env_name = candidate

    # 2) direct value (preferred); placeholders count as "not set"
    direct = raw_key.strip() if isinstance(raw_key, str) else ""
    placeholder = bool(direct) and _is_placeholder(direct)
    if placeholder:
        direct = ""
    if direct:
        register_secret(direct)
        # R-28 (Phase 2.5): both sources set -- api_key wins, but say so (never echo values).
        if env_name:
            log_warn("[captcha] provider %s: both api_key and api_key_env are set; api_key wins"
                     % name)
        return direct, env_name

    # 3) legacy environment lookup
    if env_name:
        value = _env_value(env_name)                # validated env NAME, never a key value
        if not value:
            log_warn(redact("[captcha] provider %s disabled: env %s not set"
                            % (name, env_name)))
            return None
        register_secret(value)
        return value, env_name

    # 4) nothing usable: disable, never echoing user-controlled values
    if not has_key and not has_env:
        reason = "neither api_key nor api_key_env is set"
    elif placeholder:
        reason = "api_key is a placeholder"
    elif env_was_key:
        reason = "api_key_env does not look like an environment variable name"
    elif isinstance(raw_env, str) and raw_env.strip() and _is_placeholder(raw_env):
        reason = "api_key is a placeholder"
    elif has_env and not isinstance(raw_env, str):
        reason = "api_key_env is not a string"
    else:
        reason = "api_key is empty"
    log_warn("[captcha] provider %s disabled: %s" % (name, reason))
    return None


def _load_providers(raw: Any, per_attempt: float, website_key: str,
                    website_url: str) -> List[ProviderConfig]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("captcha.providers must be an object")

    providers: List[ProviderConfig] = []
    for name, entry in raw.items():
        where = "captcha.providers.%s" % name
        if not isinstance(entry, dict):
            raise ConfigError("%s must be an object" % where)
        p_enabled = entry.get("enabled", False)
        if not isinstance(p_enabled, bool):
            raise ConfigError("%s.enabled must be true or false" % where)
        if not p_enabled:
            continue

        unknown = sorted(set(entry) - ALLOWED_PROVIDER_KEYS)
        if unknown:
            raise ConfigError("%s: unknown key %r (allowed: %s)"
                              % (where, unknown[0], ", ".join(sorted(ALLOWED_PROVIDER_KEYS))))

        if "priority" not in entry:
            raise ConfigError("%s.priority is missing" % where)
        priority = _integer(entry.get("priority"), where + ".priority")
        if "max_retries" not in entry:
            raise ConfigError("%s.max_retries is missing" % where)
        max_retries = _integer(entry.get("max_retries"), where + ".max_retries")
        if max_retries < 1:
            raise ConfigError("%s.max_retries must be >= 1 (got %d)" % (where, max_retries))

        notes: List[str] = []
        raw_min_retries = entry.get("min_retries")
        if raw_min_retries is None:
            # Phase 1: derive the lower bound from the single retry count. The runtime keeps
            # using max_retries, so a config without min_retries behaves exactly as before.
            min_retries: Optional[int] = max_retries
        else:
            min_retries = _integer(raw_min_retries, where + ".min_retries")
            clamped_min, clamped_max = _clamp_retry_budget(min_retries, max_retries)
            if (clamped_min, clamped_max) != (min_retries, max_retries):
                note = ("retry budget clamped to %d..%d (was %d..%d)"
                        % (clamped_min, clamped_max, min_retries, max_retries))
                notes.append(note)
                log_warn("[captcha] provider %s: %s" % (name, note))
            min_retries, max_retries = clamped_min, clamped_max

        # Accepted and stored, but deliberately IGNORED at runtime in Phase 1: the failover loop
        # still reads cfg.per_attempt_timeout (the captcha-level value) only.
        raw_timeout = entry.get("per_attempt_timeout_seconds")
        per_attempt_override: Optional[float] = None
        if raw_timeout is not None:
            per_attempt_override = _number(raw_timeout, where + ".per_attempt_timeout_seconds")
            # R-25 (Phase 2.5 tightening): see MIN_ATTEMPT_TIMEOUT_SECONDS.
            if per_attempt_override <= MIN_ATTEMPT_TIMEOUT_SECONDS:
                raise ConfigError("%s.per_attempt_timeout_seconds must be > %g (got %s)"
                                  % (where, MIN_ATTEMPT_TIMEOUT_SECONDS,
                                     _fmt(per_attempt_override)))

        # Accepted and stored; Phase 3 (yescaptcha) uses it as the pre-solve balance gate.
        raw_balance = entry.get("balance_low_threshold")
        balance_low: Optional[int] = None
        if raw_balance is not None:
            balance_low = _integer(raw_balance, where + ".balance_low_threshold")
            if balance_low <= 0:
                raise ConfigError("%s.balance_low_threshold must be > 0 (got %d)"
                                  % (where, balance_low))

        # R-15..R-24 (Phase 2.5): hCaptcha-scoped provider knobs. Validated here so a typo fails
        # at load time; stored for the provider implementation, never read by failover.
        provider_options = _load_provider_options(name, entry, where)

        resolved = _resolve_api_key(name, entry)
        if resolved is None:
            # keep the toggle as the owner set it, but this provider cannot run this boot
            continue
        api_key, api_key_env = resolved

        providers.append(ProviderConfig(
            name=name,
            enabled=True,
            priority=priority,
            max_retries=max_retries,
            api_key_env=api_key_env,
            api_key=api_key,
            website_key=entry.get("website_key") or website_key,
            website_url=entry.get("website_url") or website_url,
            per_attempt_timeout=per_attempt,
            min_retries=min_retries,
            per_attempt_timeout_seconds=per_attempt_override,
            balance_low_threshold=balance_low,
            validation_notes=notes,
            provider_options=provider_options,
        ))

    seen: Dict[int, str] = {}
    for p in providers:
        if p.priority in seen:
            raise ConfigError("captcha.providers.%s and %s share priority %d"
                              % (seen[p.priority], p.name, p.priority))
        seen[p.priority] = p.name

    providers.sort(key=lambda p: p.priority)
    return providers


# ---------------------------------------------------------------------------------------------
# Phase 2.5: provider_options (hCaptcha-scoped, per-provider allow-listed, inert at runtime)
# ---------------------------------------------------------------------------------------------
def _option_string(options, key, where, allowed=None):
    if options.get(key) is None:
        return None
    value = options[key]
    label = "%s.provider_options.%s" % (where, key)
    if not isinstance(value, str):
        raise ConfigError("%s must be a string (got %r)" % (label, value))
    if allowed is not None and value not in allowed:
        raise ConfigError("%s must be one of %s (got %r)"
                          % (label, sorted(allowed), value))
    return value


def _option_bool(options, key, where):
    if options.get(key) is None:
        return None
    value = options[key]
    if not isinstance(value, bool):
        raise ConfigError("%s.provider_options.%s must be true or false (got %r)"
                          % (where, key, value))
    return value


def _option_number(options, key, where, low, high):
    if options.get(key) is None:
        return None
    label = "%s.provider_options.%s" % (where, key)
    value = _number(options[key], label)
    if value < low or value > high:
        raise ConfigError("%s must be between %g and %g (got %s)"
                          % (label, low, high, _fmt(value)))
    return value


def _option_int(options, key, where, low, high):
    if options.get(key) is None:
        return None
    label = "%s.provider_options.%s" % (where, key)
    value = _integer(options[key], label)
    if value < low or value > high:
        raise ConfigError("%s must be between %d and %d (got %d)"
                          % (label, low, high, value))
    return value


def _option_soft_id(options, where):
    value = options.get("soft_id")
    if value is None:
        return None
    label = "%s.provider_options.soft_id" % where
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer or null (got %r)" % (label, value))
    if value <= 0:
        raise ConfigError("%s must be > 0 or null (got %d)" % (label, value))
    return value


def _validate_captchaly_options(options, where):
    for key, suffix in (("endpoint_standard", "/hcaptcha"),
                        ("endpoint_enterprise", "/hcaptcha-enterprise")):
        value = _option_string(options, key, where)
        if value is None:
            continue
        if not value.startswith("https://"):
            raise ConfigError("%s.provider_options.%s must be an https URL (got %r)"
                              % (where, key, value))
        if not value.endswith(suffix):
            raise ConfigError("%s.provider_options.%s path must end in %r (got %r)"
                              % (where, key, suffix, value))
    _option_bool(options, "auto_detect_enterprise", where)
    _option_string(options, "captcha_type", where, CAPTCHALY_CAPTCHA_TYPES)
    # Q-30 = yes: refuse silent no-ops until the capability is implemented (Phase 3/5).
    if _option_bool(options, "send_rqdata", where) is True:
        raise ConfigError("%s.provider_options.send_rqdata is not implemented yet; leave it "
                          "false until the rqdata capability lands" % where)
    if _option_bool(options, "send_proxy", where) is True:
        raise ConfigError("%s.provider_options.send_proxy is not implemented yet; leave it "
                          "false until the proxy capability lands" % where)


def _validate_yescaptcha_options(options, where):
    _option_string(options, "task_type", where, YESCAPTCHA_TASK_TYPES)
    _option_string(options, "fallback_task_type", where, YESCAPTCHA_TASK_TYPES)
    _option_number(options, "poll_interval_seconds", where, *POLL_INTERVAL_SECONDS_BOUNDS)
    _option_int(options, "poll_max_attempts", where, *POLL_MAX_ATTEMPTS_BOUNDS)
    if _option_bool(options, "send_user_agent", where) is True:
        raise ConfigError("%s.provider_options.send_user_agent is not implemented yet; leave it "
                          "false until the /useragent capability lands" % where)
    if _option_bool(options, "send_rqdata", where) is True:
        raise ConfigError("%s.provider_options.send_rqdata is not implemented yet; leave it "
                          "false until the rqdata capability lands" % where)
    _option_soft_id(options, where)


def _validate_2captcha_options(options, where):
    _option_string(options, "api_version", where, TWOCAPTCHA_API_VERSIONS)
    task_type = _option_string(options, "task_type", where)
    if task_type is not None and task_type != TWOCAPTCHA_TASK_TYPE:
        raise ConfigError("%s.provider_options.task_type must be %r (got %r); own-proxy task "
                          "types are out of scope" % (where, TWOCAPTCHA_TASK_TYPE, task_type))
    _option_number(options, "poll_interval_seconds", where, *POLL_INTERVAL_SECONDS_BOUNDS)
    _option_soft_id(options, where)


def _validate_nonecap_options(options, where):
    _option_int(options, "wait_seconds", where, *NONECAP_WAIT_SECONDS_BOUNDS)
    _option_number(options, "poll_interval_seconds", where, *POLL_INTERVAL_SECONDS_BOUNDS)
    _option_int(options, "poll_max_attempts", where, *POLL_MAX_ATTEMPTS_BOUNDS)
    threshold = options.get("balance_low_threshold")
    if threshold is not None:
        value = _number(threshold, "%s.provider_options.balance_low_threshold" % where)
        if value <= 0:
            raise ConfigError("%s.provider_options.balance_low_threshold must be > 0 (got %s)"
                              % (where, _fmt(value)))


_OPTION_VALIDATORS = {
    "captchaly": _validate_captchaly_options,
    "yescaptcha": _validate_yescaptcha_options,
    "2captcha": _validate_2captcha_options,
    "nonecap": _validate_nonecap_options,
}


def _load_provider_options(name: str, entry: Dict[str, Any], where: str) -> Dict[str, Any]:
    """Validate and return the provider's ``provider_options`` block (R-15..R-24).

    Absent -> ``{}`` (the whole file stays backward compatible). Present -> must be an object
    whose keys are all in that provider's allow-list. Values are returned as given; the provider
    implementation (Phase 3/4) is responsible for reading them.
    """
    raw = entry.get("provider_options")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("%s.provider_options must be an object" % where)
    opt_key = "2captcha" if name == "twocaptcha" else name
    allowed = PROVIDER_OPTION_KEYS.get(opt_key)
    if allowed is None:
        raise ConfigError("%s.provider_options: provider %r has no known options (known: %s)"
                          % (where, name, ", ".join(sorted(PROVIDER_OPTION_KEYS))))
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError("%s.provider_options: unknown key %r (allowed: %s)"
                          % (where, unknown[0], ", ".join(sorted(allowed))))
    _OPTION_VALIDATORS[opt_key](raw, where)
    return dict(raw)


# ---------------------------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------------------------
def _clamp_retry_budget(min_retries: int, max_retries: int) -> tuple[int, int]:
    """Clamp a (min_retries, max_retries) pair into [MIN_RETRY_BUDGET, MAX_RETRY_BUDGET].

    Each value is clamped independently and a crossed pair is swapped, so (1, 10) becomes
    (3, 5) and (5, 3) becomes (3, 5). Only used when the config explicitly sets min_retries;
    a config with the single max_retries key bypasses this entirely (runtime unchanged).
    """
    low = min(max(int(min_retries), MIN_RETRY_BUDGET), MAX_RETRY_BUDGET)
    high = min(max(int(max_retries), MIN_RETRY_BUDGET), MAX_RETRY_BUDGET)
    if low > high:
        low, high = high, low
    return low, high


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s must be a number (got %r)" % (where, value))
    return float(value)


def _integer(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer (got %r)" % (where, value))
    return value


def _fmt(value: float) -> str:
    return ("%d" % value) if float(value).is_integer() else ("%s" % value)

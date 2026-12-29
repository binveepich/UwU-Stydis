"""Multi-provider captcha solving with deterministic failover.

Entry points used by the bot:

    from utils.captcha_solver import load_captcha_config, run_failover, watch_dm_confirmation

    cfg = load_captcha_config()                       # cached, config/captcha.json
    result = await run_failover(session, sitekey, url, cfg)
    if result.status is CaptchaStatus.SOLVED:
        asyncio.create_task(watch_dm_confirmation(bot, result, cfg, since=started))

The package is intentionally free of process hand-offs: the caller keeps the bot (and its
gateway connection) alive while a captcha episode runs, so farming can be paused and resumed
around the solve.
"""
from .captchaly_provider import CaptchalyProvider
from .yescaptcha_provider import YesCaptchaProvider
from .twocaptcha_provider import TwoCaptchaProvider
from .nonecap_provider import NoneCapProvider

from .base import (
    CaptchaProvider,
    CaptchaResult,
    CaptchaStatus,
    ProviderErrorType,
    ProviderReport,
    ProviderResult,
    VerifyResult,
)
from .config_loader import (
    CaptchaConfig,
    ConfigError,
    DmConfirmationConfig,
    ProviderConfig,
    VerifyConfig,
    load_captcha_config,
    reload_captcha_config,
)
from .dm_watcher import fetch_owo_dm_history_since, watch_dm_confirmation
from .failover import build_providers, run_failover
from .session import SessionAuthError, prepare_owo_session

__all__ = [
    "NoneCapProvider",
    "CaptchaProvider",
    "CaptchaResult",
    "CaptchaStatus",
    "ProviderErrorType",
    "ProviderReport",
    "ProviderResult",
    "VerifyResult",
    "CaptchaConfig",
    "ConfigError",
    "DmConfirmationConfig",
    "ProviderConfig",
    "VerifyConfig",
    "SessionAuthError",
    "build_providers",
    "fetch_owo_dm_history_since",
    "load_captcha_config",
    "prepare_owo_session",
    "reload_captcha_config",
    "run_failover",
    "watch_dm_confirmation",
]

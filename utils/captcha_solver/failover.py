"""Deterministic failover state machine for ONE captcha episode.

Ordering: providers sorted by priority (config/captcha.json), then ``max_retries`` attempts per
provider. A provider is skipped entirely ("fatal") on balance_zero / config_error / unsolvable,
and after the first verify rejection -- a token the OwO endpoint refused is not retried against
the same provider.

Before any provider runs, the owobot.com session is authenticated (Discord OAuth, see
``session.py``); without it OwO rejects the verify POST and every solve would look "failed".

Timing: one hard wall-clock deadline per episode (``cfg.deadline_seconds``, 550 s by default),
measured with ``time.monotonic()`` only. Every provider attempt is additionally wrapped in
``asyncio.wait_for`` so a misbehaving provider cannot overshoot the episode deadline; the
``cfg.safety_margin_seconds`` margin (default 2.0 s) is kept free for the verify call.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import List

from .base import (CaptchaProvider, CaptchaResult, CaptchaStatus, ProviderErrorType,
                   ProviderReport, ProviderResult, log_error, log_info, log_warn)
from .captchaly_provider import CaptchalyProvider
from .episode_log import EpisodeLog
from .episode_trace import EpisodeTrace
from .nonecap_provider import NoneCapProvider
from .session import SessionAuthError, prepare_owo_session
from .twocaptcha_provider import TwoCaptchaProvider
from .verify import reset_verify_probe, verify_token
from .yescaptcha_provider import YesCaptchaProvider

try:                                    # defence in depth: API keys never reach a log handler
    from core.log import register_secret
except Exception:                       # pragma: no cover - standalone tooling/tests
    def register_secret(value):
        return None


class CaptchaConfigError(RuntimeError):
    """No captcha provider survived the startup probe (Phase 5, Q-STARTUP-FAIL=b).

    Raised by ``core/bot.py:_init_captcha``; ``main.py`` catches it and exits with code 1.
    """


PROVIDER_CLASSES = {
    "captchaly": CaptchalyProvider,
    "yescaptcha": YesCaptchaProvider,
    # Phase 4 (Q-20=a): canonical name is "twocaptcha"; the old "2captcha" key stays as a
    # one-release alias so an un-migrated config keeps working (a deprecation warning is logged).
    "twocaptcha": TwoCaptchaProvider,
    "2captcha": TwoCaptchaProvider,
    # additive 4th provider (https://api.nonecap.com): off unless config/captcha.json enables it
    "nonecap": NoneCapProvider,
}

# Phase 4: "2captcha" is deprecated -- warn once per process, not once per episode.
_DEPRECATED_PROVIDER_ALIASES = {"2captcha": "twocaptcha"}
_DEPRECATED_ALIAS_WARNED = set()

# Keeps the episode strictly inside its wall-clock budget: asyncio.wait_for fires on a timer and
# returns a few milliseconds after the timeout, which would otherwise make elapsed > deadline.
# 2.0 s (configurable: cfg.safety_margin_seconds) also leaves the verify call enough room on the
# last attempt -- with a 0.25 s margin a slow verify could never finish.
DEFAULT_SAFETY_MARGIN = 2.0


def safety_margin(cfg) -> float:
    """Episode safety margin in seconds (cfg.safety_margin_seconds, default 2.0)."""
    value = getattr(cfg, "safety_margin_seconds", DEFAULT_SAFETY_MARGIN)
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return DEFAULT_SAFETY_MARGIN


def classify(r: ProviderResult) -> str:
    if r.token:
        return "ready"
    if r.error:
        return r.error.value
    return "unknown"


def _record_billing(report: ProviderReport, event) -> None:
    """Phase 3 (Q-BILL=d): append a provider billing event to its report and accumulate cost."""
    if not event:
        return
    report.billing_events.append(event)
    report.billing_cost = (report.billing_cost or 0.0) + (
        float(event.get("unit_cost", 0)) * int(event.get("token_count", 0)))


def _finish_episode(episode_log, trace, outcome: str) -> None:
    """Close the Phase 5 episode artefacts; never raises."""
    try:
        if episode_log is not None:
            episode_log.finish(outcome)
    except Exception:
        pass
    try:
        if trace is not None:
            trace.close()
    except Exception:
        pass


def _apply_stop_policy(bot, reason) -> None:
    """Phase 6 (Q-STOP-POLICY=b): pause + sticky flag, never auto-retry (idempotent, no-op on None)."""
    if bot is None:
        return
    helper = getattr(bot, "apply_captcha_stop_policy", None)
    if callable(helper):
        try:
            helper(reason)
        except Exception:
            pass


# ── Phase 5: startup probe (Q-STARTUP-FAIL=b) ────────────────────────────────────────────────
def apply_startup_probe(provider_name: str, usable, detail) -> tuple:
    """Decide what startup does with one probe result: ``(keep, level, message)``.

    * ``auth_failed:*``            -> drop  (the key/subscription is rejected)
    * ``balance=<n>`` + unusable   -> drop  (below the provider's balance threshold)
    * ``balance_below_min:*``      -> warn + KEEP (captchaly: the probe is informational)
    * ``probe_unavailable:*``      -> warn + KEEP (a flaky probe must never disable a key)
    * anything else unusable       -> warn + KEEP
    """
    name = str(provider_name or "?")
    text = str(detail or "")
    if usable is False and text.startswith("auth_failed"):
        return (False, "error", "[captcha_provider] %s probe=auth_failed (%s) -> dropped"
                % (name, text))
    if usable is False and text.startswith("balance="):
        return (False, "error", "[captcha_provider] %s probe=balance_below_threshold (%s) "
                "-> dropped" % (name, text))
    if text.startswith("balance_below_min"):
        return (True, "warning", "[captcha_provider] %s probe=warn (%s) -> kept"
                % (name, text))
    if text.startswith("probe_unavailable"):
        return (True, "warning", "[captcha_provider] %s probe=unavailable (%s) -> kept"
                % (name, text))
    if usable is False:
        return (True, "warning", "[captcha_provider] %s probe=warn (%s) -> kept"
                % (name, text))
    return (True, "info", "[captcha_provider] %s probe=ok (%s)" % (name, text))


def probe_startup_providers(providers, timeout: float = 10.0) -> list:
    """Run each ``probe_balance()`` sequentially with a hard per-provider timeout.

    Returns ``[(provider, usable, detail)]`` and never raises. A probe that hangs or blows up is
    reported as ``probe_unavailable:*`` so startup can continue.
    """
    providers = list(providers or [])
    if not providers:
        return []

    async def _probe_all():
        import aiohttp
        results = []
        async with aiohttp.ClientSession() as session:
            for provider in providers:
                try:
                    provider.bind_session(session)
                    outcome = await asyncio.wait_for(provider.probe_balance(), timeout=timeout)
                except (asyncio.TimeoutError, TimeoutError):
                    outcome = (True, "probe_unavailable:timeout")
                except Exception as exc:
                    outcome = (True, "probe_unavailable:%s" % type(exc).__name__)
                if outcome is None:
                    outcome = (True, "probe_unavailable:no_probe")
                usable, detail = outcome
                results.append((provider, usable, detail))
        return results

    try:
        return asyncio.run(_probe_all())
    except Exception as exc:
        return [(provider, True, "probe_unavailable:%s" % type(exc).__name__)
                for provider in providers]


async def _sleep_before_retry(deadline: float, seconds: float = 1.0) -> None:
    """Back-off between attempts, but never sleep past the episode deadline."""
    if deadline - time.monotonic() > seconds:
        await asyncio.sleep(seconds)


def build_providers(cfg) -> List[CaptchaProvider]:
    """Instantiate the enabled providers of ``cfg`` in priority order (no network calls)."""
    out: List[CaptchaProvider] = []
    for p_cfg in cfg.providers:            # already sorted by priority
        cls = PROVIDER_CLASSES.get(p_cfg.name)
        if not cls:
            log_warn(f"[captcha] unknown provider name: {p_cfg.name}")
            continue
        canonical = _DEPRECATED_PROVIDER_ALIASES.get(p_cfg.name)
        if canonical and p_cfg.name not in _DEPRECATED_ALIAS_WARNED:
            _DEPRECATED_ALIAS_WARNED.add(p_cfg.name)
            log_warn(f"[captcha] provider key {p_cfg.name!r} is deprecated, "
                     f"rename it to {canonical!r} in config/captcha.json")
        api_key = getattr(p_cfg, "api_key", "") or os.getenv(p_cfg.api_key_env, "")
        if not api_key:
            log_warn(f"[captcha] provider {p_cfg.name} missing env "
                     f"{p_cfg.api_key_env}, skipping")
            continue
        register_secret(api_key)
        out.append(cls(p_cfg, api_key))
    return out


async def run_failover(bot, discord_token: str, user_id: str,
                       sitekey: str, url: str, cfg) -> CaptchaResult:
    start = time.monotonic()
    deadline = start + cfg.deadline_seconds
    margin = safety_margin(cfg)
    attempts_used = {}
    last_reason = None
    # Phase 1: one report per provider the episode actually attempts (additive metadata only;
    # nothing in the decision path reads it).
    reports: List[ProviderReport] = []

    # Phase 5: episode correlation id + the per-episode artefacts (Q-BLOCK-FILE / Q-TRACE-FILE).
    episode_id = uuid.uuid4().hex
    if bot is not None:
        try:
            bot.captcha_last_episode_id = episode_id
        except Exception:
            pass
    episode_log = EpisodeLog(cfg, episode_id, account=str(user_id or "")).start()
    trace = EpisodeTrace(cfg, episode_id).start()

    reset_verify_probe()                # H2: one verify_body_probe line per episode

    # Blocker 1: the verify POST is only accepted by OwO on an authenticated owobot.com
    # session. Auth failure is not a provider problem: a human has to look at the account.
    try:
        session = await prepare_owo_session(bot, discord_token, user_id)
    except SessionAuthError as e:
        log_error("[captcha] owo_session_auth_failed: %s" % e)
        _finish_episode(episode_log, trace, "FAILED")
        return CaptchaResult(
            status=CaptchaStatus.NEEDS_HUMAN, token=None, provider=None,
            attempts_used={}, elapsed_seconds=0.0,
            reason="owo_auth_failed", episode_id=episode_id)

    providers = build_providers(cfg)
    if not providers:
        log_error("[captcha] no provider available after filtering")
        _finish_episode(episode_log, trace, "FAILED")
        return CaptchaResult(
            status=CaptchaStatus.MISCONFIGURED, token=None, provider=None,
            attempts_used={}, elapsed_seconds=0.0,
            reason="no_provider_available", episode_id=episode_id)

    # Phase 3: one reset per provider per episode (balance cache, billing counters).
    for prov in providers:
        prov.begin_episode()

    for prov in providers:
        prov.bind_session(session)
        # Phase 2: let a provider that verifies inline (captchaly's ladder) use the episode's
        # verify settings. It is a no-op for every other provider.
        prov.attach_verify(cfg)
        if time.monotonic() >= deadline - 5:
            last_reason = "deadline_before_provider"
            break

        attempts_used[prov.name] = 0
        report = ProviderReport(name=prov.name, started_at=time.monotonic())
        reports.append(report)
        prov_fatal = False

        # Phase 2: a provider that runs its own ladder consumes the retry budget internally;
        # asking it max_retries times would multiply its requests by the ladder length.
        # The per-attempt timeout is the provider-level override when present (captchaly: 120 s),
        # otherwise the captcha-level value (unchanged for yescaptcha / 2captcha: 55 s).
        attempts = 1 if getattr(prov, "runs_own_retries", False) else prov.max_retries
        attempt_timeout = (getattr(prov.cfg, "per_attempt_timeout_seconds", None)
                           or cfg.per_attempt_timeout)

        for attempt in range(1, attempts + 1):
            if time.monotonic() >= deadline - 5:
                last_reason = "deadline_in_loop"
                prov_fatal = True
                break

            attempts_used[prov.name] = attempt
            report.attempts = attempt
            attempt_start = time.monotonic()
            trace.write(prov.name, "attempt_start", {"attempt": attempt})

            try:
                remaining = deadline - time.monotonic() - margin
                if remaining <= 0:
                    last_reason = "deadline_in_loop"
                    prov_fatal = True
                    break
                # hard cap: even a provider that ignores its own deadline cannot
                # push the episode past `deadline` (and leaves `margin` for verify)
                cap = min(remaining, float(attempt_timeout))
                result = await asyncio.wait_for(
                    prov.solve(url, sitekey, deadline), timeout=cap)
            except (asyncio.TimeoutError, TimeoutError):
                log_warn(f"[captcha] provider={prov.name} attempt={attempt} "
                         f"hard_deadline_reached")
                result = ProviderResult(None, time.monotonic() - attempt_start,
                                        ProviderErrorType.TIMEOUT, "failover_deadline")
            except Exception as e:
                log_error(f"[captcha] provider={prov.name} attempt={attempt} "
                          f"unhandled_exception={type(e).__name__}")
                report.elapsed += time.monotonic() - attempt_start
                report.error = "unhandled:%s" % type(e).__name__
                report.failure = ProviderErrorType.PROVIDER_ERROR
                last_reason = f"exception:{type(e).__name__}"
                if attempt < attempts:
                    await _sleep_before_retry(deadline)
                continue

            elapsed = time.monotonic() - attempt_start
            report.elapsed += elapsed
            if result.token:
                report.tokens += 1
            elif result.error is not None:
                report.failure = result.error
                report.error = result.detail or result.error.value
            # Phase 5 (Q-TELEMETRY=a): upstream response telemetry, last successfully decoded rung.
            if (result.api_time is not None or result.api_duration is not None
                    or result.api_deducted is not None):
                report.api_time = result.api_time
                report.api_duration = result.api_duration
                report.api_deducted = result.api_deducted
            trace.write(prov.name, "attempt_end", {
                "attempt": attempt, "result": classify(result),
                "error": result.detail, "elapsed": round(elapsed, 3)})
            budget_left = deadline - time.monotonic()

            log_info(
                f"[captcha] provider={prov.name} attempt={attempt}/{attempts} "
                f"elapsed={elapsed:.1f}s result={classify(result)} "
                f"budget_left={budget_left:.1f}s"
            )

            if result.error == ProviderErrorType.BALANCE_ZERO:
                log_warn(f"[captcha] provider={prov.name} balance_zero, skip")
                last_reason = "balance_zero"
                prov_fatal = True
                break

            if result.error == ProviderErrorType.CONFIG_ERROR:
                log_warn(f"[captcha] provider={prov.name} config_error, skip")
                last_reason = "config_error"
                prov_fatal = True
                break

            if result.error == ProviderErrorType.UNSOLVABLE:
                log_warn(f"[captcha] provider={prov.name} unsolvable, "
                         f"next provider")
                last_reason = "unsolvable"
                prov_fatal = True
                break

            if result.error == ProviderErrorType.RATE_LIMITED:
                # Phase 2: the provider already backed off 2 s; do not spend more attempts.
                log_warn(f"[captcha] provider={prov.name} rate_limited, next provider")
                last_reason = "rate_limited"
                prov_fatal = True
                break

            if result.error == ProviderErrorType.VERIFY_REJECTED:
                # Phase 2: an inline-verified ladder rejected every token it got.
                log_warn(f"[captcha] provider={prov.name} verify_rejected, next provider")
                last_reason = "verify_rejected"
                prov_fatal = True
                break

            if result.error == ProviderErrorType.AUTH:
                # Phase 3: the key is rejected / the subscription expired -- no retry helps.
                log_warn(f"[captcha] provider={prov.name} auth_failed, next provider")
                last_reason = "auth_failed"
                prov_fatal = True
                break

            if result.error == ProviderErrorType.BALANCE_LOW:
                # Phase 3: the pre-solve balance gate refused to spend a task.
                log_warn(f"[captcha] provider={prov.name} balance_low, next provider")
                last_reason = "balance_low"
                prov_fatal = True
                break

            if result.token is None:
                last_reason = result.detail or (
                    result.error.value if result.error else "no_token")
                if attempt < attempts:
                    await _sleep_before_retry(deadline)
                continue

            # ── Token received → verify (unless the provider already did, Phase 2) ──
            log_info(f"[captcha] provider={prov.name} token_received "
                     f"len={len(result.token)}")
            if getattr(result, "already_verified", False):
                billing_event = prov.after_verify(result.token, True)
                _record_billing(report, billing_event)
                trace.write(prov.name, "verify", {"attempt": attempt, "ok": True, "inline": True})
                if billing_event:
                    trace.write(prov.name, "billing", {
                        "unit_cost": billing_event.get("unit_cost"),
                        "token_count": billing_event.get("token_count")})
                elapsed_total = time.monotonic() - start
                log_info(
                    f"[captcha] verify_ok provider={prov.name} "
                    f"attempt={attempt} inline=True total_elapsed={elapsed_total:.1f}s")
                _finish_episode(episode_log, trace, "RESOLVED")
                return CaptchaResult(
                    status=CaptchaStatus.SOLVED, token=result.token,
                    provider=prov.name, attempts_used=attempts_used,
                    elapsed_seconds=elapsed_total, reason=None,
                    reports=reports, episode_id=episode_id)

            vr = await verify_token(session, result.token, cfg, deadline)
            trace.write(prov.name, "verify", {"attempt": attempt, "ok": bool(vr.success),
                                              "status": vr.status, "reason": vr.reason})
            # Phase 3: exactly one billing event per *accepted* token; rejections bill nothing.
            billing_event = prov.after_verify(result.token, vr.success)
            _record_billing(report, billing_event)
            if billing_event:
                trace.write(prov.name, "billing", {
                    "unit_cost": billing_event.get("unit_cost"),
                    "token_count": billing_event.get("token_count")})

            if vr.success:
                elapsed_total = time.monotonic() - start
                log_info(
                    f"[captcha] verify_ok provider={prov.name} "
                    f"attempt={attempt} total_elapsed={elapsed_total:.1f}s")
                _finish_episode(episode_log, trace, "RESOLVED")
                return CaptchaResult(
                    status=CaptchaStatus.SOLVED, token=result.token,
                    provider=prov.name, attempts_used=attempts_used,
                    elapsed_seconds=elapsed_total, reason=None,
                    reports=reports, episode_id=episode_id)

            log_warn(f"[captcha] verify_failed provider={prov.name} "
                     f"reason={vr.reason}, next provider")
            report.failure = ProviderErrorType.VERIFY_REJECTED
            report.error = "verify_rejected:%s" % vr.reason
            last_reason = f"verify_rejected:{vr.reason}"
            prov_fatal = True
            break

        if prov_fatal:
            continue
        log_warn(f"[captcha] provider={prov.name} exhausted ({attempts} attempts)")

    elapsed_total = time.monotonic() - start
    status = (CaptchaStatus.DEADLINE_EXCEEDED
              if elapsed_total >= cfg.deadline_seconds - 5
              else CaptchaStatus.FAILED)

    log_error(
        f"[captcha] final status={status.value} reason={last_reason} "
        f"total_elapsed={elapsed_total:.1f}s attempts={attempts_used}")

    _finish_episode(episode_log, trace, "FAILED")
    # Phase 6: a failed/timed-out episode pauses the account with a sticky flag -- no auto-retry.
    if status in (CaptchaStatus.FAILED, CaptchaStatus.DEADLINE_EXCEEDED):
        _apply_stop_policy(bot, last_reason or status.value)
    return CaptchaResult(
        status=status, token=None, provider=None,
        attempts_used=attempts_used,
        elapsed_seconds=elapsed_total, reason=last_reason, reports=reports,
        episode_id=episode_id)

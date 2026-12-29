"""Captchaly provider (priority 1, cheapest).

Phase 2 implements the Project A report §b.2 shape: a standard <-> enterprise ladder with inline
verification and per-sitekey variant memory, driven **inside** ``solve()`` (``runs_own_retries``
is True, so failover asks this provider once instead of multiplying its attempts).

    attempt budget   min(per_attempt_timeout_seconds or captcha-level timeout, deadline - now)
    plan             retries=3 -> S,S,E ; retries=4 -> S,S,E,E ; retries=5 -> S,S,S,E,E
                     a variant cached for the sitekey -> known variant first, the other second
    inline verify    every token is POSTed to cfg.verify.url before its rung counts; a rejected
                     token consumes that rung and the ladder moves on
    variant memory   the variant that produced a VERIFIED token is remembered per sitekey in a
                     class attribute, so it survives the episode (and a cog reload)
    429              back off CONCURRENCY_BACKOFF_SECONDS, abandon the ladder -> RATE_LIMITED
    503 / non-200    next rung (NOT terminal)
    timeout/network  next rung
    200 without token  abort the ladder -> API_ERROR("no_token_field") (retrying a variant
                     cannot fix a malformed success)
    exhausted        the last rung's error kind + detail (API_ERROR / UNSOLVABLE / VERIFY_REJECTED)

Phase 3 additions (audit §g item 2 + Q-04=a):
    402              -> BALANCE_ZERO("http_402_not_enough_fund"), ladder abandoned (fatal)
    401 / 403        -> AUTH("http_401_unauthenticated" / "http_403_subscription_expired"), fatal
    400              -> API_ERROR("http_400_invalid_request"), next rung (retryable)
    probe_balance()  GET https://v1.captchaly.com/account, parse balance / credits /
                     data.balance; informational at startup, see startup_probe_action()

Direct use without an episode (``attach_verify`` never called, e.g. a tool or a unit test) keeps
the Phase 1 behaviour: the first token is returned unverified, ``already_verified`` stays False.

Startup balance probe (Q-04=a): the provider implements the probe and the drop rule
(:func:`startup_probe_action`). The call site lives in ``core/bot.py:_init_captcha``, which is
outside this phase's allowed files -- Phase 3 ships the probe + rule, the wiring lands in a later
phase that may edit ``core/``. Drop rule: **auth failure (401/403) only**; a zero/low balance is
a warning and the provider is KEPT (Project A report §b.2: the probe is informational).
"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from .base import CaptchaProvider, ProviderErrorType, ProviderResult, log_warn
from .verify import verify_token

STANDARD_VARIANT = "standard"
ENTERPRISE_VARIANT = "enterprise"
ENDPOINTS = {
    STANDARD_VARIANT: "/hcaptcha",
    ENTERPRISE_VARIANT: "/hcaptcha-enterprise",
}
OTHER_VARIANT = {
    STANDARD_VARIANT: ENTERPRISE_VARIANT,
    ENTERPRISE_VARIANT: STANDARD_VARIANT,
}
# Project A report §b.2: CONCURRENCY_BACKOFF_SECONDS = 2.0
CONCURRENCY_BACKOFF_SECONDS = 2.0

# Phase 3 / Q-04=a: the documented account endpoint (OpenAPI: GET /account) and the
# informational threshold. The provider is only DROPPED on an auth failure (401/403).
BALANCE_PROBE_URL = "https://v1.captchaly.com/account"
BALANCE_PROBE_MIN = 0.01
BALANCE_PROBE_TIMEOUT_SECONDS = 10


def _as_float(value):
    """Best-effort float for a documented numeric field (``deducted`` is a JSON string)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def startup_probe_action(usable, detail) -> str:
    """What startup should do with a captchaly probe result: ``"drop"`` / ``"warn"`` / ``"ok"``.

    Q-04=a drop rule: **auth failure only** (401/403 disable the provider). A zero or below-min
    balance is a warning -- the provider is KEPT because the probe is informational and a stale
    read must never disable a working key (Project A report §b.2).
    """
    text = str(detail or "")
    if usable is False and text.startswith("auth_failed"):
        return "drop"
    if usable is False:
        return "warn"
    return "ok"


def ladder_plan(retries: int, cached_variant: str | None = None) -> list[str]:
    """The rung plan for one attempt: known variant first, the other variant second.

    ``(retries + 1) // 2`` rungs go to the known variant (standard when nothing is cached) and
    the rest to the other one, which yields exactly S,S,E / S,S,E,E / S,S,S,E,E for 3/4/5.
    """
    try:
        count = max(1, int(retries))
    except (TypeError, ValueError):
        count = 1
    known = cached_variant if cached_variant in ENDPOINTS else STANDARD_VARIANT
    first = (count + 1) // 2
    other = OTHER_VARIANT[known]
    return [known] * first + [other] * (count - first)


class CaptchalyProvider(CaptchaProvider):

    name = "captchaly"
    base_url = "https://v1.captchaly.com"
    # the ladder consumes the provider's retry budget itself
    runs_own_retries = True

    # per-sitekey learned variant; deliberately class-level so it outlives the episode
    _variant_cache: dict[str, str] = {}

    # ── variant memory (Phase 2) ─────────────────────────────────────────────────────────────
    @classmethod
    def reset_variant_cache(cls) -> None:
        """Forget every learned variant (tests; a fresh process starts empty)."""
        cls._variant_cache.clear()

    @classmethod
    def cached_variant(cls, sitekey) -> str | None:
        return cls._variant_cache.get(str(sitekey or ""))

    # ── budget ───────────────────────────────────────────────────────────────────────────────
    def _per_attempt_budget(self) -> float:
        override = getattr(self.cfg, "per_attempt_timeout_seconds", None)
        return float(override or self.cfg.per_attempt_timeout or 55.0)

    def _telemetry_kwargs(self) -> dict:
        """Phase 5 (Q-TELEMETRY=a): the last decoded rung's documented response fields."""
        telemetry = getattr(self, "_last_telemetry", None) or {}
        return {
            "api_time": telemetry.get("time"),
            "api_duration": telemetry.get("duration"),
            "api_deducted": telemetry.get("deducted"),
        }

    # ── solve: one failover attempt == the whole ladder ──────────────────────────────────────
    async def solve(self, url, sitekey, deadline):
        start = time.monotonic()
        self._last_telemetry = None
        budget = min(self._per_attempt_budget(), deadline - start)
        if budget <= 5:
            return ProviderResult(None, 0.0, ProviderErrorType.TIMEOUT,
                                  "budget_insufficient")

        attempt_deadline = start + budget
        self._attempt_deadline = attempt_deadline
        plan = ladder_plan(self.max_retries, self.cached_variant(sitekey))
        last_error = None
        last_detail = None

        for variant in plan:
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 2:
                last_error, last_detail = ProviderErrorType.TIMEOUT, "budget_insufficient"
                break

            token, error, detail = await self._fetch_token(
                ENDPOINTS[variant], url, sitekey, remaining)

            if error in (ProviderErrorType.RATE_LIMITED, ProviderErrorType.BALANCE_ZERO,
                         ProviderErrorType.AUTH):
                # Phase 2/3: these are fatal for the provider -- abandon the remaining rungs.
                # 429 backs off first (Project A report §b.2); 402/401/403 return immediately.
                if error is ProviderErrorType.RATE_LIMITED:
                    log_warn("[captcha] captchaly rate limited, backing off %.1fs"
                             % CONCURRENCY_BACKOFF_SECONDS)
                    await asyncio.sleep(CONCURRENCY_BACKOFF_SECONDS)
                return ProviderResult(None, time.monotonic() - start, error, detail)

            if token is None:
                last_error, last_detail = error, detail
                if detail == "no_token_field":
                    break
                continue

            if self.episode_cfg is None or self.session is None:
                # no episode attached: Phase 1 behaviour, no inline verify
                return ProviderResult(token, time.monotonic() - start,
                                      **self._telemetry_kwargs())

            if await self.verify_inline(token, session=self.session):
                type(self)._variant_cache[str(sitekey or "")] = variant
                return ProviderResult(token, time.monotonic() - start,
                                      already_verified=True, **self._telemetry_kwargs())

            log_warn("[captcha] captchaly token rejected inline, next rung (%s -> %s)"
                     % (variant, OTHER_VARIANT[variant]))
            last_error, last_detail = ProviderErrorType.VERIFY_REJECTED, "verify_rejected"

        return ProviderResult(None, time.monotonic() - start,
                              last_error or ProviderErrorType.API_ERROR, last_detail,
                              **self._telemetry_kwargs())

    # ── one rung ─────────────────────────────────────────────────────────────────────────────
    async def _fetch_token(self, endpoint, url, sitekey, timeout_seconds):
        """(token, error, detail): exactly one GET, never raises for an expected failure."""
        params = {"url": url, "sitekey": sitekey}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        try:
            async with self.session.get(
                self.base_url + endpoint,
                params=params, headers=headers, timeout=timeout
            ) as resp:
                if resp.status == 429:
                    return None, ProviderErrorType.RATE_LIMITED, "429_rate_limit"
                if resp.status == 503:
                    return None, ProviderErrorType.UNSOLVABLE, "503_unsolvable"
                # Phase 3 (audit §g item 2): documented error responses of the OpenAPI spec.
                if resp.status == 402:
                    return None, ProviderErrorType.BALANCE_ZERO, "http_402_not_enough_fund"
                if resp.status == 401:
                    return None, ProviderErrorType.AUTH, "http_401_unauthenticated"
                if resp.status == 403:
                    return None, ProviderErrorType.AUTH, "http_403_subscription_expired"
                if resp.status == 400:
                    return None, ProviderErrorType.API_ERROR, "http_400_invalid_request"
                if resp.status != 200:
                    return None, ProviderErrorType.API_ERROR, f"http_{resp.status}"
                body = await resp.json(content_type=None)
                token = body.get("token") or body.get("gRecaptchaResponse")
                if not token:
                    return None, ProviderErrorType.API_ERROR, "no_token_field"
                # Phase 5 (Q-TELEMETRY=a): the documented HcaptchaToken response fields.
                self._last_telemetry = {
                    "time": _as_float(body.get("time")),
                    "duration": _as_float(body.get("duration")),
                    "deducted": _as_float(body.get("deducted")),
                }
                return token, None, None
        except (asyncio.TimeoutError, TimeoutError):
            return None, ProviderErrorType.TIMEOUT, "client_timeout"
        except aiohttp.ClientError as e:
            # exception type only: a ClientError message may carry the request URL
            return None, ProviderErrorType.NETWORK, type(e).__name__
        except Exception as e:
            return None, ProviderErrorType.API_ERROR, f"unexpected:{type(e).__name__}"

    # ── startup balance probe (Phase 3 / Q-04=a) ────────────────────────────────────────────
    @staticmethod
    def _extract_balance(data):
        """``balance`` -> ``credits`` -> ``data.balance`` (all float-coercible), else None."""
        if not isinstance(data, dict):
            return None
        candidates = [data.get("balance"), data.get("credits")]
        nested = data.get("data")
        if isinstance(nested, dict):
            candidates.append(nested.get("balance"))
        for raw in candidates:
            try:
                return float(raw)
            except (TypeError, ValueError):
                continue
        return None

    async def probe_balance(self):
        """``GET /account`` -> (usable, detail). Never raises; ``None`` without a session.

        ``detail`` prefixes drive :func:`startup_probe_action`: ``auth_failed:...`` drops the
        provider, ``balance_below_min:...`` warns but keeps it, ``probe_unavailable:...`` is
        informational (a flaky probe must never disable a working key).
        """
        if self.session is None:
            return None
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            async with self.session.get(
                BALANCE_PROBE_URL, headers=headers,
                timeout=aiohttp.ClientTimeout(total=BALANCE_PROBE_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status in (401, 403):
                    return (False, "auth_failed:http_%s" % resp.status)
                if resp.status != 200:
                    return (True, "probe_unavailable:http_%s" % resp.status)
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return (True, "probe_unavailable:timeout")
        except aiohttp.ClientError as e:
            return (True, "probe_unavailable:%s" % type(e).__name__)
        except Exception as e:
            # informational probe: an unexpected client/session error must never break startup
            return (True, "probe_unavailable:%s" % type(e).__name__)

        balance = self._extract_balance(data)
        if balance is None:
            return (True, "probe_unavailable:no_balance_field")
        if balance < BALANCE_PROBE_MIN:
            return (False, "balance_below_min:%g" % balance)
        return (True, "balance=%g" % balance)

    # ── inline verify (Phase 1 hook implementation) ─────────────────────────────────────────
    async def verify_inline(self, token, *, session):
        cfg = self.episode_cfg
        if cfg is None or session is None:
            return False
        now = time.monotonic()
        verify_deadline = getattr(self, "_attempt_deadline", None)
        if verify_deadline is None:
            verify_deadline = now + float(cfg.verify.timeout_seconds or 10.0)
        result = await verify_token(session, token, cfg, verify_deadline)
        return bool(result.success)

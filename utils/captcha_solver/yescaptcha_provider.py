"""YesCaptcha provider (priority 2, stronger but more expensive than Captchaly).

Phase 3 alignment (Project A report §b.3 + the official docs):
  * budget   : ``min(per_attempt_timeout_seconds or captcha-level timeout, deadline - now)``
  * createTask timeout ``min(30, budget)``; poll timeout ``min(10, remaining)``
  * balance  : ``POST /getBalance`` once per episode, gate at
               ``provider_options.balance_low_threshold`` (fallback: the Phase 1 provider-level
               field, then 30 points -- Q-BAL=b). A balance below the threshold returns
               ``BALANCE_LOW`` before any ``createTask`` is spent. The gate only runs inside a
               real episode (``attach_verify`` was called), exactly like captchaly's inline
               verify, so direct provider calls stay one-request.
  * polling  : attempt-counted loop -- ``poll_max_attempts`` (default 60) sleeps of
               ``poll_interval_seconds`` (default 2.0) bounded by the attempt budget. The first
               query inside the docs' 5 s window returns ``processing`` immediately anyway, so
               2 s only shortens latency and costs nothing ("Queries are free").
  * errors   : docs taxonomy -- ``ERROR_THREADS_MAXIMUM``/``ERROR_IP_BLOCKED_5MIN`` →
               ``RATE_LIMITED`` (``retryAfter`` honoured, capped by the budget), ``ERROR_KEY_*``
               → ``AUTH``, ``ERROR_ZERO_BALANCE`` → ``BALANCE_ZERO``,
               ``ERROR_CAPTCHA_UNSOLVABLE``/``ERROR_TASK_TIMEOUT`` → ``UNSOLVABLE``, else
               ``API_ERROR``.
  * billing  : ``after_verify(True)`` returns one event (30 points) and logs one INFO line
               (Q-BILL=d); rejections bill nothing.
  * M1       : ``fallback_task_type`` (HCaptchaTaskProxylessM1) is used ONLY when the primary
               ``createTask`` fails at transport/HTTP level -- never on a getTaskResult failure
               (Q-22=b).
  * userAgent: ``send_user_agent: true`` is still rejected by the loader (Q-30=b), so no UA is
               sent and no ``GET /useragent`` call exists yet.
"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from .base import (
    CaptchaProvider,
    ProviderErrorType,
    ProviderResult,
    log_info,
    log_warn,
)

DEFAULT_TASK_TYPE = "HCaptchaTaskProxyless"
DEFAULT_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_POLL_MAX_ATTEMPTS = 60
DEFAULT_BALANCE_THRESHOLD = 30          # points per HCaptchaTaskProxyless (docs)
CREATE_TASK_TIMEOUT_SECONDS = 30
POLL_TIMEOUT_SECONDS = 10
BALANCE_TIMEOUT_SECONDS = 10
UNIT_COST_POINTS = 30                   # points charged per verified hCaptcha token
DEFAULT_SOFT_ID = 94493                 # preserved from the pre-Phase-3 hardcoded payload


def classify_error_code(code) -> ProviderErrorType:
    """Map a YesCaptcha ``errorCode`` string to the provider failure taxonomy (Phase 3)."""
    text = str(code or "").upper()
    if "THREADS_MAXIMUM" in text:
        return ProviderErrorType.RATE_LIMITED
    if "IP_BLOCKED" in text:
        return ProviderErrorType.RATE_LIMITED
    if "KEY_DOES_NOT_EXIST" in text or "KEY_EXPIRED" in text or "INVALID_KEY" in text:
        return ProviderErrorType.AUTH
    if "ZERO_BALANCE" in text or "BALANCE" in text:
        return ProviderErrorType.BALANCE_ZERO
    if "CAPTCHA_UNSOLVABLE" in text or "UNSOLVABLE" in text:
        return ProviderErrorType.UNSOLVABLE
    if "TASK_TIMEOUT" in text:
        return ProviderErrorType.UNSOLVABLE
    return ProviderErrorType.API_ERROR


class YesCaptchaProvider(CaptchaProvider):

    name = "yescaptcha"
    base_url = "https://api.yescaptcha.com"

    def __init__(self, cfg, api_key):
        super().__init__(cfg, api_key)
        self._balance = None            # last probed balance (points)
        self._balance_checked = False   # one probe per episode
        self._billing_total = 0.0       # lifetime points charged by this provider instance

    # ── Phase 3 hooks ───────────────────────────────────────────────────────────────────────
    def begin_episode(self) -> None:
        """Reset the per-episode balance cache (called by run_failover)."""
        self._balance = None
        self._balance_checked = False

    @property
    def balance(self):
        return self._balance

    async def probe_balance(self):
        """``POST /getBalance`` -> (usable, detail); caches the numeric balance for the episode.

        ``usable`` is False only when the account is provably unusable (zero balance / auth
        failure). A transport problem returns ``(True, "probe_unavailable:...")`` so a flaky
        probe never blocks a solve.
        """
        if self.session is None:
            return None
        try:
            async with self.session.post(
                f"{self.base_url}/getBalance",
                json={"clientKey": self.api_key},
                timeout=aiohttp.ClientTimeout(total=BALANCE_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status != 200:
                    return (True, "probe_unavailable:http_%s" % resp.status)
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return (True, "probe_unavailable:timeout")
        except aiohttp.ClientError as e:
            return (True, "probe_unavailable:%s" % type(e).__name__)
        except Exception as e:
            # The probe is informational: an unexpected client/session error must never break
            # the solve (and must never be mistaken for "no balance").
            return (True, "probe_unavailable:%s" % type(e).__name__)

        if isinstance(data, dict) and data.get("errorId") != 0:
            code = data.get("errorCode", "")
            kind = classify_error_code(code)
            if kind is ProviderErrorType.AUTH:
                return (False, "auth_failed:%s" % code)
            if kind is ProviderErrorType.BALANCE_ZERO:
                self._balance = 0.0
                return (False, "balance_zero")
            return (True, "probe_unavailable:%s" % code)

        raw = (data or {}).get("balance")
        try:
            balance = float(raw)
        except (TypeError, ValueError):
            return (True, "probe_unavailable:no_balance_field")
        self._balance = balance
        return (balance >= self._balance_threshold(), "balance=%g" % balance)

    def after_verify(self, token, accepted):
        """One billing event per accepted token (Q-BILL=d); rejections bill nothing."""
        if not accepted:
            return None
        event = {
            "provider": self.name,
            "token_count": 1,
            "unit_cost": UNIT_COST_POINTS,
            "unit": "points",
            "timestamp": time.monotonic(),
        }
        self._billing_total += UNIT_COST_POINTS
        log_info("[captcha] provider=%s billing: 1 token (%d points, total=%g)"
                 % (self.name, UNIT_COST_POINTS, self._billing_total))
        return event

    # ── option helpers ──────────────────────────────────────────────────────────────────────
    def _options(self):
        return getattr(self.cfg, "provider_options", None) or {}

    def _per_attempt_budget(self):
        override = getattr(self.cfg, "per_attempt_timeout_seconds", None)
        return float(override or self.cfg.per_attempt_timeout or 55.0)

    def _balance_threshold(self):
        raw = self._options().get("balance_low_threshold")
        if raw is None:
            raw = getattr(self.cfg, "balance_low_threshold", None)
        if raw is None:
            raw = DEFAULT_BALANCE_THRESHOLD
        try:
            return float(raw)
        except (TypeError, ValueError):
            return float(DEFAULT_BALANCE_THRESHOLD)

    def _poll_interval(self):
        raw = self._options().get("poll_interval_seconds")
        try:
            return float(raw) if raw is not None else DEFAULT_POLL_INTERVAL_SECONDS
        except (TypeError, ValueError):
            return DEFAULT_POLL_INTERVAL_SECONDS

    def _poll_max_attempts(self):
        raw = self._options().get("poll_max_attempts")
        try:
            return int(raw) if raw is not None else DEFAULT_POLL_MAX_ATTEMPTS
        except (TypeError, ValueError):
            return DEFAULT_POLL_MAX_ATTEMPTS

    # ── solve ───────────────────────────────────────────────────────────────────────────────
    async def solve(self, url, sitekey, deadline):
        start = time.monotonic()
        budget = min(self._per_attempt_budget(), deadline - start)
        if budget <= 5:
            return ProviderResult(None, 0.0, ProviderErrorType.TIMEOUT,
                                  "budget_insufficient")

        attempt_deadline = start + budget

        # ── Phase 3: 30-point balance gate (only inside a real episode) ──
        if self.episode_cfg is not None and not self._balance_checked:
            self._balance_checked = True
            await self.probe_balance()
        threshold = self._balance_threshold()
        if self._balance is not None and self._balance < threshold:
            return ProviderResult(
                None, time.monotonic() - start, ProviderErrorType.BALANCE_LOW,
                "balance_%g_below_%g" % (self._balance, threshold))

        # ── Step 1: createTask (with the optional M1 fallback route, Q-22=b) ──
        task_type = self._options().get("task_type") or DEFAULT_TASK_TYPE
        fallback_type = self._options().get("fallback_task_type")
        data, error, detail, transport_failed = await self._create_task(
            task_type, url, sitekey, budget)
        if (error is not None and transport_failed
                and fallback_type and fallback_type != task_type):
            log_warn("[captcha] yescaptcha createTask failed on %s (%s), retrying %s"
                     % (task_type, detail, fallback_type))
            data, error, detail, transport_failed = await self._create_task(
                fallback_type, url, sitekey, budget)
        if error is not None:
            return ProviderResult(None, time.monotonic() - start, error, detail)

        task_id = data.get("taskId")

        # ── Step 2: attempt-counted poll loop ──
        poll_interval = self._poll_interval()
        poll_max_attempts = self._poll_max_attempts()
        for _attempt in range(poll_max_attempts):
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 2:
                break
            await asyncio.sleep(min(poll_interval, remaining))
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 1:
                break

            payload = {"clientKey": self.api_key, "taskId": task_id}
            try:
                async with self.session.post(
                    f"{self.base_url}/getTaskResult",
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=min(POLL_TIMEOUT_SECONDS, remaining)),
                ) as resp:
                    if resp.status != 200:
                        return ProviderResult(None, time.monotonic() - start,
                                              ProviderErrorType.API_ERROR,
                                              f"poll_http_{resp.status}")
                    res = await resp.json(content_type=None)
            except (asyncio.TimeoutError, TimeoutError):
                return ProviderResult(None, time.monotonic() - start,
                                      ProviderErrorType.TIMEOUT, "poll_timeout")
            except aiohttp.ClientError as e:
                return ProviderResult(None, time.monotonic() - start,
                                      ProviderErrorType.NETWORK, type(e).__name__)

            if res.get("errorId") != 0:
                code = res.get("errorCode", "")
                kind = classify_error_code(code)
                await self._honour_retry_after(res, kind, attempt_deadline)
                return ProviderResult(None, time.monotonic() - start, kind, code)

            if res.get("status") == "ready":
                solution = res.get("solution") or {}
                token = solution.get("gRecaptchaResponse")
                if not token:
                    return ProviderResult(None, time.monotonic() - start,
                                          ProviderErrorType.API_ERROR, "empty_token")
                return ProviderResult(token, time.monotonic() - start)

        return ProviderResult(None, time.monotonic() - start,
                              ProviderErrorType.TIMEOUT, "task_not_ready_in_budget")

    # ── createTask ──────────────────────────────────────────────────────────────────────────
    async def _create_task(self, task_type, url, sitekey, budget):
        """(data, error, detail, transport_failed) for one createTask call."""
        payload = {
            "clientKey": self.api_key,
            "task": {
                "type": task_type,
                "websiteKey": sitekey or self.cfg.website_key,
                "websiteURL": url or self.cfg.website_url,
            },
        }
        # ``soft_id`` absent -> keep the historical 94493; explicit null -> omit the field.
        soft_id = self._options().get("soft_id", DEFAULT_SOFT_ID)
        if soft_id:
            payload["softID"] = soft_id

        try:
            async with self.session.post(
                f"{self.base_url}/createTask", json=payload,
                timeout=aiohttp.ClientTimeout(total=min(CREATE_TASK_TIMEOUT_SECONDS, budget)),
            ) as resp:
                if resp.status != 200:
                    # transport/HTTP level -> the M1 fallback route may help
                    return None, ProviderErrorType.API_ERROR, f"create_http_{resp.status}", True
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return None, ProviderErrorType.TIMEOUT, "create_timeout", True
        except aiohttp.ClientError as e:
            return None, ProviderErrorType.NETWORK, type(e).__name__, True

        if data.get("errorId") != 0:
            code = data.get("errorCode", "")
            kind = classify_error_code(code)
            await self._honour_retry_after(data, kind, None)
            return None, kind, code, False

        task_id = data.get("taskId")
        if not task_id:
            return None, ProviderErrorType.API_ERROR, "no_task_id", False
        return data, None, None, False

    async def _honour_retry_after(self, payload, kind, attempt_deadline):
        """Phase 3: an automatic pause (ERROR_IP_BLOCKED_5MIN) carries ``retryAfter`` seconds.

        Pause before failing, but never past the attempt budget (the episode deadline wins).
        """
        if kind is not ProviderErrorType.RATE_LIMITED:
            return
        raw = (payload or {}).get("retryAfter")
        if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw <= 0:
            return
        delay = float(raw)
        if attempt_deadline is not None:
            delay = min(delay, max(0.0, attempt_deadline - time.monotonic()))
        if delay > 0:
            log_warn("[captcha] yescaptcha rate limited, honouring retryAfter=%.1fs" % delay)
            await asyncio.sleep(delay)

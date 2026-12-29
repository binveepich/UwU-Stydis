"""NoneCap provider (hCaptcha only; https://api.nonecap.com, docs: https://nonecap.com/api-reference/).

Additive 4th provider next to captchaly / yescaptcha / twocaptcha. It follows the same contract as the others
(``CaptchaProvider``: ``solve`` / ``probe_balance`` / ``begin_episode`` / ``after_verify`` / ``balance``).

Protocol (Bearer auth, JSON over HTTPS, base URL ``https://api.nonecap.com/v1``):
  * create : ``POST /v1/solves?wait=N`` with ``{"type": "hcaptcha", "sitekey", "url"}``. ``wait`` (1-90 s) blocks until
             the solve is terminal. HTTP 200 + ``status: solved`` + ``token`` is the happy path; HTTP 202 (or a
             non-terminal ``status``) means "still solving": poll.
  * poll   : ``GET /v1/solves/{id}?wait=N`` (long poll) until ``solved`` / ``failed`` / ``cancelled`` / ``expired``,
             bounded by the per-attempt budget (``min(per_attempt_timeout_seconds or captcha level, deadline - now)``) and
             ``poll_max_attempts``.
  * probe  : ``GET /v1/me`` (the documented auth check). 401/403 -> ``auth_failed`` (the provider is dropped at start-up),
             402 -> ``balance=0`` (dropped), any other problem -> ``probe_unavailable:*`` (kept: a flaky probe never
             disables a key). A numeric ``credits`` / ``balance`` field, when present, is cached as ``balance``.

Error taxonomy (docs: https://nonecap.com/api-reference/#errors), mapped onto ``ProviderErrorType``:
  401 / 403              -> AUTH          (key missing, revoked, unknown; account locked)
  402                    -> BALANCE_LOW   (insufficient_credits / key_credit_limit_exceeded)
  429                    -> RATE_LIMITED  (concurrency_limit_exceeded / rate_capped / proxy_unavailable; ``Retry-After``
                                           is honoured but never past the attempt budget)
  422 / 400 / 415        -> CONFIG_ERROR  (the request itself is wrong: retrying cannot help)
  solve ``failed`` + ``error.retryable == false`` / UNSOLVABLE code -> UNSOLVABLE; other solve failures -> API_ERROR
  5xx / anything else    -> API_ERROR
  timeouts / connection  -> TIMEOUT / NETWORK

Secrets: the Bearer key only ever lives in the request headers. It is registered with ``core.log`` by the loader and by
``build_providers``; ``core.log.redact`` additionally masks ``Authorization: Bearer ...`` and ``nc_live_...`` shapes.
Exception details never carry the key: only the exception TYPE is reported (a ``ClientError`` message may include URLs).

Billing: NoneCap charges credits per solve but the per-token price is plan dependent and not part of the API response,
so ``after_verify`` returns None (nothing is invented), like the 2captcha provider.
"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from .base import (
    CaptchaProvider,
    ProviderErrorType,
    ProviderResult,
    log_warn,
)

DEFAULT_WAIT_SECONDS = 30                # ?wait= of the create call (docs: 1-90)
DEFAULT_POLL_WAIT_SECONDS = 20           # ?wait= of a poll call
DEFAULT_POLL_MAX_ATTEMPTS = 60
DEFAULT_POLL_INTERVAL_SECONDS = 2.0      # pause between two polls that returned immediately (non long-poll answers)
PROBE_TIMEOUT_SECONDS = 10
MAX_RETRY_AFTER_SECONDS = 10.0
TERMINAL_OK = ("solved", "completed", "ready")
TERMINAL_FAIL = ("failed", "cancelled", "canceled", "expired")


def classify_http_status(status: int) -> ProviderErrorType:
    """Map a non-2xx HTTP status of the NoneCap API to the provider failure taxonomy."""
    if status in (401, 403):
        return ProviderErrorType.AUTH
    if status == 402:
        return ProviderErrorType.BALANCE_LOW
    if status == 429:
        return ProviderErrorType.RATE_LIMITED
    if status in (400, 415, 422):
        return ProviderErrorType.CONFIG_ERROR
    return ProviderErrorType.API_ERROR


def _retry_after(headers) -> float:
    try:
        value = float((headers or {}).get("Retry-After"))
    except (TypeError, ValueError, AttributeError):
        return 0.0
    return min(max(value, 0.0), MAX_RETRY_AFTER_SECONDS)


def _extract_token(body: dict):
    token = body.get("token") or body.get("gRecaptchaResponse")
    if not token and isinstance(body.get("solution"), dict):
        token = body["solution"].get("gRecaptchaResponse") or body["solution"].get("token")
    return token if isinstance(token, str) and token else None


class NoneCapProvider(CaptchaProvider):

    name = "nonecap"
    base_url = "https://api.nonecap.com"

    def __init__(self, cfg, api_key):
        super().__init__(cfg, api_key)
        self._balance = None            # last probed balance (credits), None when unknown
        self._balance_checked = False   # one probe per episode

    # ── hooks ───────────────────────────────────────────────────────────────────────────────
    def begin_episode(self) -> None:
        self._balance = None
        self._balance_checked = False

    @property
    def balance(self):
        return self._balance

    def after_verify(self, token, accepted):
        return None                     # no documented per-token price: nothing is billed here

    # ── option helpers ──────────────────────────────────────────────────────────────────────
    def _options(self):
        return getattr(self.cfg, "provider_options", None) or {}

    def _per_attempt_budget(self):
        override = getattr(self.cfg, "per_attempt_timeout_seconds", None)
        return float(override or self.cfg.per_attempt_timeout or 55.0)

    def _balance_threshold(self):
        """Pre-solve balance gate; None (the default) = no gate (the credit unit is plan dependent)."""
        raw = self._options().get("balance_low_threshold")
        if raw is None:
            raw = getattr(self.cfg, "balance_low_threshold", None)
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _wait_seconds(self, budget):
        raw = self._options().get("wait_seconds")
        try:
            wait = int(raw) if raw is not None else DEFAULT_WAIT_SECONDS
        except (TypeError, ValueError):
            wait = DEFAULT_WAIT_SECONDS
        return max(1, min(wait, 90, int(budget) - 1))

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

    def _headers(self, json_body=False):
        headers = {"Authorization": "Bearer %s" % self.api_key}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    # ── probe ───────────────────────────────────────────────────────────────────────────────
    async def probe_balance(self):
        """``GET /v1/me`` -> (usable, detail). Never raises; a transport problem is ``probe_unavailable``."""
        if self.session is None:
            return None
        try:
            async with self.session.get(
                f"{self.base_url}/v1/me",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_SECONDS),
            ) as resp:
                status = resp.status
                if status in (401, 403):
                    return (False, "auth_failed:http_%s" % status)
                if status == 402:
                    self._balance = 0.0
                    return (False, "balance=0")
                if status != 200:
                    return (True, "probe_unavailable:http_%s" % status)
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return (True, "probe_unavailable:timeout")
        except aiohttp.ClientError as e:
            return (True, "probe_unavailable:%s" % type(e).__name__)
        except Exception as e:
            return (True, "probe_unavailable:%s" % type(e).__name__)

        balance = None
        if isinstance(data, dict):
            for key in ("credits", "balance", "credit_balance", "credits_balance"):
                value = data.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    balance = float(value)
                    break
        if balance is None:
            return (True, "probe_unavailable:no_balance_field")      # the key works, the amount is just not reported
        self._balance = balance
        threshold = self._balance_threshold()
        if balance <= 0:
            return (False, "balance=%g" % balance)
        if threshold is not None and balance < threshold:
            return (False, "balance=%g" % balance)
        return (True, "balance=%g" % balance)

    # ── solve ───────────────────────────────────────────────────────────────────────────────
    async def solve(self, url, sitekey, deadline):
        start = time.monotonic()
        budget = min(self._per_attempt_budget(), deadline - start)
        if budget <= 5:
            return ProviderResult(None, 0.0, ProviderErrorType.TIMEOUT, "budget_insufficient")
        attempt_deadline = start + budget

        # optional pre-solve balance gate (only inside a real episode, only when a threshold is configured)
        threshold = self._balance_threshold()
        if threshold is not None and self.episode_cfg is not None and not self._balance_checked:
            self._balance_checked = True
            await self.probe_balance()
        if threshold is not None and self._balance is not None and self._balance < threshold:
            return ProviderResult(None, time.monotonic() - start, ProviderErrorType.BALANCE_LOW,
                                  "balance_%g_below_%g" % (self._balance, threshold))

        payload = {
            "type": "hcaptcha",
            "sitekey": sitekey or self.cfg.website_key,
            "url": url or self.cfg.website_url,
        }

        # ── Step 1: POST /v1/solves?wait=N (long poll) ──
        body, early = await self._request(
            "POST", "/v1/solves", start, attempt_deadline,
            params={"wait": str(self._wait_seconds(budget))}, json=payload, headers=self._headers(json_body=True))
        if early is not None:
            return early
        parsed = self._interpret(body, start)
        if parsed is not None:
            return parsed
        solve_id = body.get("id")
        if not solve_id:
            return ProviderResult(None, time.monotonic() - start, ProviderErrorType.API_ERROR, "no_solve_id")

        # ── Step 2: poll GET /v1/solves/{id}?wait=N until terminal (attempt counted + budget bounded) ──
        interval = self._poll_interval()
        for _attempt in range(self._poll_max_attempts()):
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 2:
                break
            body, early = await self._request(
                "GET", "/v1/solves/%s" % solve_id, start, attempt_deadline,
                params={"wait": str(max(1, min(DEFAULT_POLL_WAIT_SECONDS, int(remaining) - 1)))},
                headers=self._headers())
            if early is not None:
                return early
            parsed = self._interpret(body, start)
            if parsed is not None:
                return parsed
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 1:
                break
            await asyncio.sleep(min(interval, remaining))

        return ProviderResult(None, time.monotonic() - start, ProviderErrorType.TIMEOUT, "task_not_ready_in_budget")

    # ── helpers ─────────────────────────────────────────────────────────────────────────────
    async def _request(self, method, path, start, attempt_deadline, **kwargs):
        """One HTTP call -> ``(json_body, None)`` on 2xx, or ``(None, ProviderResult)`` for every failure."""
        remaining = attempt_deadline - time.monotonic()
        if remaining <= 1:
            return None, ProviderResult(None, time.monotonic() - start, ProviderErrorType.TIMEOUT,
                                        "task_not_ready_in_budget")
        try:
            call = self.session.post if method == "POST" else self.session.get
            async with call(
                f"{self.base_url}{path}",
                timeout=aiohttp.ClientTimeout(total=remaining), **kwargs,
            ) as resp:
                status = resp.status
                if not (200 <= status < 300):
                    error = classify_http_status(status)
                    if error is ProviderErrorType.RATE_LIMITED:
                        delay = min(_retry_after(getattr(resp, "headers", None)),
                                    max(0.0, attempt_deadline - time.monotonic()))
                        if delay > 0:
                            log_warn("[captcha] nonecap rate limited, honouring Retry-After=%.1fs" % delay)
                            await asyncio.sleep(delay)
                    return None, ProviderResult(None, time.monotonic() - start, error, "http_%s" % status)
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return None, ProviderResult(None, time.monotonic() - start, ProviderErrorType.TIMEOUT, "client_timeout")
        except aiohttp.ClientError as e:
            # exception TYPE only: a ClientError message can carry the request URL / headers
            return None, ProviderResult(None, time.monotonic() - start, ProviderErrorType.NETWORK, type(e).__name__)
        except Exception as e:
            return None, ProviderResult(None, time.monotonic() - start, ProviderErrorType.API_ERROR,
                                        "unexpected:%s" % type(e).__name__)
        if not isinstance(data, dict):
            return None, ProviderResult(None, time.monotonic() - start, ProviderErrorType.API_ERROR, "invalid_response")
        return data, None

    @staticmethod
    def _interpret(body: dict, start: float):
        """A terminal ``ProviderResult`` for a solve object, or None while it is still in flight."""
        elapsed = time.monotonic() - start
        status = str(body.get("status") or "").strip().lower()
        token = _extract_token(body)

        if status in TERMINAL_OK or (not status and token):
            if token:
                return ProviderResult(token, elapsed)
            return ProviderResult(None, elapsed, ProviderErrorType.API_ERROR, "no_token_field")

        if status in TERMINAL_FAIL:
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            code = str(err.get("code") or err.get("reason") or status)
            upper = code.upper()
            if "CREDIT" in upper or "BALANCE" in upper:
                return ProviderResult(None, elapsed, ProviderErrorType.BALANCE_LOW, code)
            if "RATE" in upper or "CONCURRENCY" in upper:
                return ProviderResult(None, elapsed, ProviderErrorType.RATE_LIMITED, code)
            if "UNAUTHORIZED" in upper or "FORBIDDEN" in upper:
                return ProviderResult(None, elapsed, ProviderErrorType.AUTH, code)
            if err.get("retryable") is False or "UNSOLVABLE" in upper:
                return ProviderResult(None, elapsed, ProviderErrorType.UNSOLVABLE, code)
            return ProviderResult(None, elapsed, ProviderErrorType.API_ERROR, code)

        return None                     # pending / solving / queued: keep polling

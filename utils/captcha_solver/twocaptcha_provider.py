"""2Captcha provider (priority 3, disabled by default in config/captcha.json).

2Captcha uses a different protocol from YesCaptcha/Captchaly: ``in.php`` / ``res.php`` with
form-encoded or query parameters, not JSON:

  Submit: POST https://2captcha.com/in.php
    method=hcaptcha, key=<API_KEY>, sitekey=<SITEKEY>, pageurl=<URL>, json=1
    Success: {"status": 1, "request": "<TASK_ID>"}
    Failure: {"status": 0, "request": "ERROR_..."}

  Poll:   GET https://2captcha.com/res.php
    key=<API_KEY>, action=get, id=<TASK_ID>, json=1
    Ready:      {"status": 1, "request": "<TOKEN>"}
    Processing: {"status": 0, "request": "CAPCHA_NOT_READY"}
    Error:      {"status": 0, "request": "ERROR_..."}
    Balance:    {"status": 0, "request": "ERROR_ZERO_BALANCE"}

Phase 4 (normalization, v1 protocol unchanged -- Q-26=a):
  * budget   : ``min(per_attempt_timeout_seconds or captcha-level timeout, deadline - now)``
               (audit §(g) item 4; Q-P4-A keeps 55 s inherited in the shipped config)
  * taxonomy : :func:`classify_error_code` -- ``ERROR_WRONG_USER_KEY``/``KEY_*`` -> AUTH,
               ``ERROR_ZERO_BALANCE`` -> BALANCE_ZERO, ``ERROR_CAPTCHA_UNSOLVABLE`` -> UNSOLVABLE,
               ``ERROR_METHOD_DOES_NOT_EXIST`` -> CONFIG_ERROR, ``PAGEURL``/``SITEKEY``/
               ``BAD_PARAMETERS``/``BAD_PROXY`` -> API_ERROR, ``CAPCHA_NOT_READY`` keeps polling
  * soft_id  : ``provider_options.soft_id`` is sent only when it is a positive int (Q-27=a)
  * balance  : ``probe_balance()`` (v1 ``action=getbalance``) + the same episode-only gate as
               Phase 3's yescaptcha (Q-PARITY=b); threshold from ``provider_options`` ->
               provider-level ``balance_low_threshold`` -> 30
  * billing  : deliberately NOT implemented -- 2captcha's per-task cost is undocumented in the
               attached reference (Q-PARITY=b), so there is no unit_cost to record
"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from .base import CaptchaProvider, ProviderErrorType, ProviderResult, log_warn

DEFAULT_BALANCE_THRESHOLD = 30
BALANCE_TIMEOUT_SECONDS = 10


def classify_error_code(code) -> ProviderErrorType:
    """Map a 2captcha ``request``/``error_code`` string to the provider failure taxonomy."""
    text = str(code or "").upper()
    if "WRONG_USER_KEY" in text or "KEY_DOES_NOT_EXIST" in text or "KEY_EXPIRED" in text:
        return ProviderErrorType.AUTH
    if "ZERO_BALANCE" in text or "BALANCE" in text:
        return ProviderErrorType.BALANCE_ZERO
    if "CAPTCHA_UNSOLVABLE" in text or "UNSOLVABLE" in text:
        return ProviderErrorType.UNSOLVABLE
    if "METHOD_DOES_NOT_EXIST" in text:
        return ProviderErrorType.CONFIG_ERROR
    if "BAD_PROXY" in text:
        return ProviderErrorType.API_ERROR
    if "PAGEURL" in text or "SITEKEY" in text or "BAD_PARAMETERS" in text:
        return ProviderErrorType.API_ERROR
    return ProviderErrorType.API_ERROR


class TwoCaptchaProvider(CaptchaProvider):

    name = "twocaptcha"
    base_url = "https://2captcha.com"

    def __init__(self, cfg, api_key):
        super().__init__(cfg, api_key)
        self._balance = None            # v1 getbalance value
        self._balance_checked = False   # one probe per episode

    # ── option / budget helpers ─────────────────────────────────────────────────────────────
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

    # ── Phase 3-style hooks (reused by Phase 4) ─────────────────────────────────────────────
    def begin_episode(self) -> None:
        """Reset the per-episode balance cache (called by run_failover)."""
        self._balance = None
        self._balance_checked = False

    @property
    def balance(self):
        return self._balance

    async def probe_balance(self):
        """v1 ``GET /res.php?action=getbalance`` -> (usable, detail); never raises."""
        if self.session is None:
            return None
        params = {"key": self.api_key, "action": "getbalance", "json": "1"}
        try:
            async with self.session.get(
                f"{self.base_url}/res.php", params=params,
                timeout=aiohttp.ClientTimeout(total=BALANCE_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status in (401, 403):
                    return (False, "auth_failed:http_%s" % resp.status)
                if resp.status != 200:
                    return (True, "probe_unavailable:http_%s" % resp.status)
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return (True, "probe_unavailable:timeout")
        except aiohttp.ClientError as e:
            # exception type only: the res.php URL carries the API key
            return (True, "probe_unavailable:%s" % type(e).__name__)
        except Exception as e:
            # informational probe: never break a solve
            return (True, "probe_unavailable:%s" % type(e).__name__)

        if not isinstance(data, dict) or data.get("status") != 1:
            msg = str((data or {}).get("request", "")) if isinstance(data, dict) else ""
            kind = classify_error_code(msg)
            if kind is ProviderErrorType.AUTH:
                return (False, "auth_failed:%s" % msg)
            if kind is ProviderErrorType.BALANCE_ZERO:
                self._balance = 0.0
                return (False, "balance_zero")
            return (True, "probe_unavailable:%s" % (msg or "bad_response"))

        try:
            balance = float(str(data.get("request", "")).strip())
        except (TypeError, ValueError):
            return (True, "probe_unavailable:no_balance_field")
        self._balance = balance
        return (balance >= self._balance_threshold(), "balance=%g" % balance)

    # ── solve ───────────────────────────────────────────────────────────────────────────────
    async def solve(self, url, sitekey, deadline):
        start = time.monotonic()
        budget = min(self._per_attempt_budget(), deadline - start)
        if budget <= 5:
            return ProviderResult(None, 0.0, ProviderErrorType.TIMEOUT,
                                  "budget_insufficient")

        attempt_deadline = start + budget

        # ── Phase 4: balance gate (episode-only, mirrors Phase 3's yescaptcha) ──
        if self.episode_cfg is not None and not self._balance_checked:
            self._balance_checked = True
            await self.probe_balance()
        threshold = self._balance_threshold()
        if self._balance is not None and self._balance < threshold:
            return ProviderResult(
                None, time.monotonic() - start, ProviderErrorType.BALANCE_LOW,
                "balance_%g_below_%g" % (self._balance, threshold))

        # ── Step 1: in.php ──
        form = {
            "method": "hcaptcha",
            "key": self.api_key,
            "sitekey": sitekey,
            "pageurl": url,
            "json": "1",
        }
        # Q-27=a: soft_id only when configured as a positive int; null omits the field.
        soft_id = self._options().get("soft_id")
        if isinstance(soft_id, int) and not isinstance(soft_id, bool) and soft_id > 0:
            form["soft_id"] = soft_id
        try:
            async with self.session.post(
                f"{self.base_url}/in.php",
                data=form,
                timeout=aiohttp.ClientTimeout(total=min(20, budget))
            ) as resp:
                if resp.status != 200:
                    return ProviderResult(None, time.monotonic() - start,
                                          ProviderErrorType.API_ERROR,
                                          f"in_http_{resp.status}")
                data = await resp.json(content_type=None)
        except (asyncio.TimeoutError, TimeoutError):
            return ProviderResult(None, time.monotonic() - start,
                                  ProviderErrorType.TIMEOUT, "in_timeout")
        except aiohttp.ClientError as e:
            # exception type only: the request URL of res.php contains the API key
            return ProviderResult(None, time.monotonic() - start,
                                  ProviderErrorType.NETWORK, type(e).__name__)

        if data.get("status") != 1:
            msg = str(data.get("request", ""))
            return ProviderResult(None, time.monotonic() - start,
                                  classify_error_code(msg), msg)

        task_id = data.get("request")
        if not task_id:
            return ProviderResult(None, time.monotonic() - start,
                                  ProviderErrorType.API_ERROR, "no_task_id")

        # ── Step 2: poll res.php ──
        # v1 docs recommend ~5 s; 3 s stays responsive inside the 55 s budget.
        while time.monotonic() < attempt_deadline:
            remaining = attempt_deadline - time.monotonic()
            if remaining < 3:
                break
            await asyncio.sleep(min(3.0, remaining))
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 1:
                break

            params = {
                "key": self.api_key,
                "action": "get",
                "id": task_id,
                "json": "1",
            }
            try:
                async with self.session.get(
                    f"{self.base_url}/res.php",
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=min(10, remaining))
                ) as resp:
                    if resp.status != 200:
                        return ProviderResult(None, time.monotonic() - start,
                                              ProviderErrorType.API_ERROR,
                                              f"res_http_{resp.status}")
                    res = await resp.json(content_type=None)
            except (asyncio.TimeoutError, TimeoutError):
                return ProviderResult(None, time.monotonic() - start,
                                      ProviderErrorType.TIMEOUT, "res_timeout")
            except aiohttp.ClientError as e:
                return ProviderResult(None, time.monotonic() - start,
                                      ProviderErrorType.NETWORK, type(e).__name__)

            if res.get("status") == 1:
                token = res.get("request")
                if not token:
                    return ProviderResult(None, time.monotonic() - start,
                                          ProviderErrorType.API_ERROR, "empty_token")
                return ProviderResult(token, time.monotonic() - start)

            msg = str(res.get("request", ""))
            if msg == "CAPCHA_NOT_READY":
                continue  # keep polling -- not an error, never classified
            return ProviderResult(None, time.monotonic() - start,
                                  classify_error_code(msg), msg)

        return ProviderResult(None, time.monotonic() - start,
                              ProviderErrorType.TIMEOUT, "task_not_ready_in_budget")

"""T2 failover signal: ask OwO whether a provider's token is accepted.

The rest of the failover state machine only knows "verify returned 200" vs "verify did not".
The token is POSTed to the configured verify endpoint with the headers the OwO web page sends,
on the session prepared by :mod:`utils.captcha_solver.session` (authenticated owobot.com
cookies -- OwO binds the captcha to the Discord account that owns the session).
"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from .base import VerifyResult, log_info, log_warn

try:                                    # the bot registers its secrets with this module
    from core.log import redact, register_secret
except Exception:                       # pragma: no cover - standalone tooling/tests
    def redact(text):
        return text

    def register_secret(value):
        return None

_MAX_BODY = 200                         # never dump a whole response body into the log
_PROBE_MAX = 300                        # verify_body_probe sample (H2)
_DEADLINE_MARGIN = 0.25                 # aiohttp timeouts fire a few ms late: stay inside the deadline

# "exactly once per episode": run_failover() resets this at the start of every episode.
_PROBE_STATE = {"logged": False}


def reset_verify_probe() -> None:
    """Allow the next episode to log one verify_body_probe line (H2)."""
    _PROBE_STATE["logged"] = False


async def verify_token(session, token: str, cfg, deadline: float) -> VerifyResult:
    # TODO(captcha-verify): Currently treats HTTP 200 as success
    # without parsing body. OwO may return {"success": false} with 200.
    # Once the response schema is confirmed, replace status-only check
    # with a semantic check (e.g. body.get("success") is True).
    # This is tracked as defect C3 in the audit.
    #
    # The same defect is item M3 in REVIEW_2026-11-13.md ("Captcha verified on
    # HTTP 200 alone; body ignored"): intentional in this first iteration so the
    # failover semantics do not change on day one.
    #
    # H2 probe: the body of the FIRST 200 of an episode is logged at INFO
    # (verify_body_probe=...) so the real OwO schema can be captured live. The
    # success semantics stay status-only until C3 is implemented.
    register_secret(token)              # the token is never logged, even if OwO echoes it

    remaining = deadline - time.monotonic()
    if remaining <= 2:
        return VerifyResult(False, None, "budget_insufficient")

    budget = remaining - _DEADLINE_MARGIN
    if budget <= 0:
        return VerifyResult(False, None, "budget_insufficient")

    timeout = aiohttp.ClientTimeout(total=min(cfg.verify.timeout_seconds, budget))
    try:
        async with session.post(
            cfg.verify.url,
            json={"token": token},
            headers={
                "Referer": "https://owobot.com/captcha",
                "Origin": "https://owobot.com",
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        ) as resp:
            if resp.status == 200:
                text = await resp.text()
                if not _PROBE_STATE["logged"]:
                    _PROBE_STATE["logged"] = True
                    log_info("[captcha] verify_body_probe=%s" % redact(str(text)[:_PROBE_MAX]))
                return VerifyResult(True, 200)
            body = await resp.text()
            log_warn("[captcha] verify_http_{} body={}".format(
                resp.status, redact(str(body)[:_MAX_BODY])))
            return VerifyResult(False, resp.status, "http_%s" % resp.status)
    except (asyncio.TimeoutError, TimeoutError):
        return VerifyResult(False, None, "verify_timeout")
    except aiohttp.ClientError as e:
        return VerifyResult(False, None, "verify_network:%s" % type(e).__name__)

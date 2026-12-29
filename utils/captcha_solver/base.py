"""Provider-agnostic captcha solving: shared types, the provider contract and logging helpers.

The captcha layer of this bot used to be a single hardcoded YesCaptcha client
(``captcha_resolver/web_solver.py``) driven through a process hand-off. This package turns
that into a provider-agnostic subsystem:

    base.py                 shared types + the ``CaptchaProvider`` contract (this file)
    captchaly_provider.py   priority 1 (cheapest)
    yescaptcha_provider.py  priority 2 (stronger)
    twocaptcha_provider.py  priority 3 (disabled by default)
    nonecap_provider.py     optional 4th provider (disabled by default, https://api.nonecap.com)
    verify.py               T2 failover signal: POST the token to OwO's verify endpoint
    config_loader.py        config/captcha.json -> validated, cached config objects
    failover.py             deterministic failover state machine (hard monotonic deadline)
    dm_watcher.py           T3 truth tracking: wait for OwO's DM confirmation

Contract rules that every provider must honour:

* ``solve()`` receives an absolute ``time.monotonic()`` deadline and must cap its own work at
  ``min(per_attempt_timeout, deadline - now)``; it must never exceed the deadline.
* All timing inside this package uses ``time.monotonic()`` (never wall-clock time).
* API keys come from environment variables, are never logged and never appear in ``repr()``.
* Every log line emitted by this package starts with ``"[captcha] "``.

Phase 1 extension points (present, behaviour-preserving defaults):

* :class:`ProviderReport` -- one per provider per episode, aggregated in
  :attr:`CaptchaResult.reports`. Phases 2-4 fill ``retries``/``tokens``/``failure`` further;
  today ``run_failover`` populates ``name``/``attempts``/``elapsed``/``error``/``failure``.
* ``CaptchaProvider.probe_balance()`` / ``verify_inline()`` / ``balance`` -- optional capability
  hooks with safe defaults (``None`` / ``False`` / ``None``). No provider overrides them yet;
  Phase 2/3 use them for the startup balance probe and the captchaly inline verify.
* ``ProviderErrorType`` gains ``RATE_LIMITED``/``AUTH``/``VERIFY_REJECTED``/``BALANCE_LOW``/
  ``PROVIDER_ERROR`` so Phases 2-4 can classify without another enum change. No provider returns
  them yet; ``failover`` uses ``VERIFY_REJECTED``/``PROVIDER_ERROR`` only in ``ProviderReport``.
  The existing members keep their exact names and meanings.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, List, Optional

PREFIX = "[captcha] "

# Phase 5 (audit G-17): log categories. The default keeps the historical "[captcha] " marker so
# every Phase 0-4 assertion and log-consumer stays valid; new lifecycle lines pass a category.
CATEGORY_DEFAULT = "captcha"
CATEGORIES = ("captcha", "captcha_dm", "captcha_provider", "captcha_episode")

try:                                    # the bot always ships core.log; keep the package importable without it
    from core.log import get_logger

    log = get_logger("captcha")
except Exception:                       # pragma: no cover - only for standalone tooling/tests
    log = logging.getLogger("captcha")


def _prefixed(message: Any, category: Optional[str] = None) -> str:
    """`message` with exactly one leading marker: ``[captcha] `` or ``[<category>] ``.

    ``category=None`` / ``"captcha"`` reproduces the Phase 0-4 behaviour byte-identically
    (including keeping an already-prefixed message as-is). Any other category rewrites a leading
    ``[captcha] `` marker into ``[<category>] `` so call sites can stay terse.
    """
    text = str(message)
    if category in (None, "", CATEGORY_DEFAULT):
        return text if text.startswith(PREFIX) else PREFIX + text
    marker = "[%s] " % category
    if text.startswith(marker):
        return text
    if text.startswith(PREFIX):
        text = text[len(PREFIX):]
    return marker + text


def log_debug(message: Any, category: Optional[str] = None) -> None:
    log.debug("%s", _prefixed(message, category))


def log_info(message: Any, category: Optional[str] = None) -> None:
    log.info("%s", _prefixed(message, category))


def log_warn(message: Any, category: Optional[str] = None) -> None:
    log.warning("%s", _prefixed(message, category))


def log_error(message: Any, category: Optional[str] = None) -> None:
    log.error("%s", _prefixed(message, category))


class CaptchaStatus(Enum):
    SOLVED = "solved"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"
    MISCONFIGURED = "misconfigured"
    DEADLINE_EXCEEDED = "deadline_exceeded"


class ProviderErrorType(Enum):
    """How one provider attempt failed.

    The first six members predate Phase 1 and keep their exact names/meanings (the Phase 0
    characterization tests assert them). The last five were added in Phase 1 so Phases 2-4 can
    classify without another enum change: no *provider* returns them yet -- ``run_failover`` only
    writes ``VERIFY_REJECTED`` (token rejected by OwO) and ``PROVIDER_ERROR`` (unhandled provider
    exception) into ``ProviderReport.failure``.

    ``PROVIDER_ERROR`` is a *distinct* member from ``API_ERROR`` -- it mirrors Project A's
    ``FailureKind.PROVIDER_ERROR`` for cross-reference only. The two are not aliases in Python
    and the mapping between them is informational (``API_ERROR`` stays the value every provider
    returns for an unexpected provider-side failure today).
    """

    NETWORK = "network"
    API_ERROR = "api_error"
    TIMEOUT = "timeout"
    BALANCE_ZERO = "balance_zero"
    UNSOLVABLE = "unsolvable"
    CONFIG_ERROR = "config_error"
    # ── Phase 1 additions (surface only; no producer until Phase 2/3) ──
    RATE_LIMITED = "rate_limited"
    AUTH = "auth"
    VERIFY_REJECTED = "verify_rejected"
    BALANCE_LOW = "balance_low"
    PROVIDER_ERROR = "provider_error"


@dataclass
class ProviderResult:
    token: Optional[str]
    elapsed: float
    error: Optional[ProviderErrorType] = None
    detail: Optional[str] = None
    # Phase 2: the provider already verified this token inline (captchaly's ladder), so the
    # failover state machine must NOT verify it a second time.
    already_verified: bool = False
    # Phase 5 (Q-TELEMETRY=a): captchaly's documented response telemetry (last decoded rung).
    # ``time`` is the upstream timestamp, ``duration`` the solve time in seconds, ``deducted``
    # the amount charged for that token. All None when the service did not report them.
    api_time: Optional[float] = None
    api_duration: Optional[float] = None
    api_deducted: Optional[float] = None


@dataclass
class ProviderReport:
    """Per-provider summary of one episode (Project A report §f.2/§g.1).

    ``run_failover`` appends one report per provider it actually attempts and populates
    ``name``/``attempts``/``elapsed``/``error``/``failure``. ``retries`` (the number of *extra*
    attempts drawn from the retry budget) and ``tokens`` (tokens returned, including rejected
    ones) stay at their defaults until Phase 2/3 need them.

    Fields mirror Project A: ``name, attempts, retries, tokens, error, failure, elapsed,
    started_at``. ``failure`` is a :class:`ProviderErrorType`; ``error`` is the provider's short
    detail string (never a token or a key).
    """

    name: str
    attempts: int = 0
    retries: int = 0
    tokens: int = 0
    error: Optional[str] = None
    failure: Optional[ProviderErrorType] = None
    elapsed: float = 0.0
    started_at: Optional[float] = None
    # ── Phase 3: billing (Q-BILL=d) ──
    # Points charged for the tokens this provider verified during the episode. ``None`` means
    # "no billing information" (every provider except yescaptcha). ``billing_events`` holds one
    # dict per verified token: {provider, token_count, unit_cost, unit, timestamp}.
    billing_cost: Optional[float] = None
    billing_events: List[dict] = field(default_factory=list)
    # ── Phase 5: upstream telemetry (Q-TELEMETRY=a) ──
    # captchaly's documented response fields for the last successfully decoded rung:
    # ``time`` (upstream timestamp), ``duration`` (seconds), ``deducted`` (amount charged).
    api_time: Optional[float] = None
    api_duration: Optional[float] = None
    api_deducted: Optional[float] = None

    def describe(self) -> str:
        """One line: ``name (attempts=A/R, tokens=T, failure=F, last_error=E, elapsed=Es)``.

        Every field is None-safe: a missing failure renders ``none``, a missing error renders
        ``none``, and the elapsed value is always formatted with one decimal.
        """
        failure = self.failure.value if self.failure is not None else "none"
        last_error = self.error if self.error not in (None, "") else "none"
        return "%s (attempts=%d/%d, tokens=%d, failure=%s, last_error=%s, elapsed=%.1fs)" % (
            self.name, self.attempts, self.retries, self.tokens, failure, last_error,
            self.elapsed,
        )


@dataclass
class VerifyResult:
    success: bool
    status: Optional[int] = None
    reason: Optional[str] = None


@dataclass
class CaptchaResult:
    status: CaptchaStatus
    token: Optional[str]
    provider: Optional[str]
    attempts_used: dict[str, int]
    elapsed_seconds: float
    reason: Optional[str]
    t3_confirmed: bool = False
    # Phase 6 (G-19): the DM classification for this episode -- "success" / "failure" /
    # "warning" -- or None when the watcher timed out without a recognisable OwO DM.
    t3_outcome: Optional[str] = None
    # one entry per provider the episode actually attempted (Phase 1; additive)
    reports: List[ProviderReport] = field(default_factory=list)
    # Phase 5: correlation id for this episode (block file, trace file, webhook, result json)
    episode_id: str = ""


class CaptchaProvider(ABC):
    """One captcha service. ``cfg`` is a ``config_loader.ProviderConfig`` (priority, retries,
    per-attempt timeout, website key/url); ``api_key`` is resolved from the environment by the
    caller and never logged."""

    name: str = "unknown"

    # Phase 2: True when ``solve()`` runs the provider's own retry/ladder budget, so failover
    # must ask this provider exactly once instead of multiplying its attempts.
    runs_own_retries: bool = False

    def __init__(self, cfg, api_key: str):
        self.cfg = cfg                      # per-provider config; providers read e.g. cfg.per_attempt_timeout
        self.priority = cfg.priority
        self.max_retries = cfg.max_retries
        self.api_key = api_key or ""
        self.session = None                 # aiohttp.ClientSession, set by the caller
        self.episode_cfg = None             # CaptchaConfig, set by attach_verify() before solve()

    def bind_session(self, session):
        """Give the provider the shared aiohttp session before ``solve()`` is called."""
        self.session = session

    def attach_verify(self, episode_cfg) -> None:
        """Phase 2: hand the provider the episode's :class:`CaptchaConfig` so it can verify a
        token inline (the captchaly ladder) instead of waiting for the episode-level verify.

        The default just stores it: providers that do not verify inline ignore it. It is
        deliberately not a ``solve()`` argument, so the provider contract stays unchanged.
        """
        self.episode_cfg = episode_cfg

    def begin_episode(self) -> None:
        """Phase 3: reset per-episode provider state (balance cache, billing counters).

        Called once per episode by ``run_failover`` before any provider is asked to solve.
        The default is a no-op.
        """
        return None

    def after_verify(self, token: str, accepted: bool) -> Optional[dict]:
        """Phase 3: called once per episode-level verify attempt (accepted or rejected).

        Returns a billing event dict to be appended to the provider's
        :class:`ProviderReport`, or ``None`` when the provider bills nothing. The default
        returns ``None``; yescaptcha returns one event per *accepted* token (Q-BILL=d).
        """
        return None

    @abstractmethod
    async def solve(self, url: str, sitekey: str, deadline: float) -> ProviderResult:
        """
        deadline: absolute time.monotonic() timestamp.
        Provider must cap its own work at min(per_attempt_timeout, deadline - now).
        Must NOT exceed deadline under any circumstance.
        """

    # ── Phase 1 capability hooks (safe defaults; no provider overrides them yet) ────────────
    async def probe_balance(self) -> Optional[tuple[bool, str]]:
        """Ask the service whether the configured key can pay for a solve.

        Returns ``(usable, detail)`` -- ``detail`` is a short human string that must never carry
        the key. ``None`` means "this provider has no balance probe implemented" (the default,
        and every provider today). Phase 2 (captchaly) and Phase 3 (yescaptcha) implement it;
        the caller then drops an unusable provider at start-up instead of spending a solve.
        """
        return None

    async def verify_inline(self, token: str, *, session) -> bool:
        """Verify a token *inside* the provider, before the episode-level verify.

        ``True`` means the provider already confirmed the token with OwO and the caller must not
        verify it a second time. ``False`` (the default) means "not verified inline, verify it
        normally". Phase 2 uses this for captchaly's enterprise ladder.
        """
        return False

    @property
    def balance(self) -> Optional[float]:
        """Last known balance in the provider's own unit, or ``None`` (the default) when unknown.

        Populated by ``probe_balance()`` in Phase 2/3; nothing reads it in Phase 1.
        """
        return None

    def __repr__(self) -> str:              # never include the API key
        return "<%s priority=%s max_retries=%s>" % (
            type(self).__name__, self.priority, self.max_retries,
        )

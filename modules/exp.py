"""Chat exp (EM), p04: a rotation of bare `owo`, `uwu` and quote lines, on its own timer.

settings.json, all under "chat_exp" (p09; it was "em"). enabled "YES" / "NO" switches the rotation on and off:
  types            ["owo", "uwu", "quote"]  what is in the rotation; [] = nothing is sent
  interval_seconds [30, 90]                  random delay between two EM sends
  quote_source     "auto" | "local" | "api"
                   auto  = dummyjson (one GET, 5 s timeout), else data/quotes.txt
                   local = data/quotes.txt only, no network call
                   api   = dummyjson only; when it fails this time, nothing is sent

"owo" and "uwu" are sent bare (OwO-Dusk looper.py:376-393: prefix false, and it waits only for the echo of its own
message, not for a reply). Every EM line is sent with expects_reply=False: it never holds the strict reply gate.
The rotation is shuffled in rounds, so each type comes up once per round.
"""
import os
import random
from collections import deque

import requests

from core.log import get_logger, cli
from core.scheduler import Task
from core.transport import PRIORITY

log = get_logger("exp")
ui = cli("exp")

QUOTE_API_URL = "https://dummyjson.com/quotes/random"
QUOTE_API_TIMEOUT = 5.0
QUOTES_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "quotes.txt")
NO_REPEAT = 20       # a local quote line is not sent again within the last 20 lines
FIRST_DELAY = (60.0, 120.0)


def load_lines(path=None):
    """Non-empty lines of data/quotes.txt (the chat texts). Empty list when the file cannot be read."""
    try:
        with open(path or QUOTES_FILE, "r", encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except OSError as exc:
        log.warning("could not read %s (%s)", os.path.basename(path or QUOTES_FILE), type(exc).__name__)
        return []


def fetch_api_quote(get=None, timeout=QUOTE_API_TIMEOUT):
    """The `quote` of dummyjson's GET /quotes/random, or None on any failure. One call, never retried here."""
    get = get or requests.get
    try:
        resp = get(QUOTE_API_URL, timeout=timeout)
    except Exception as exc:
        log.debug("quote API failed (%s)", type(exc).__name__)
        return None
    if getattr(resp, "status_code", None) != 200:
        log.debug("quote API answered HTTP %s", getattr(resp, "status_code", None))
        return None
    try:
        data = resp.json()
    except Exception:
        log.debug("quote API answer is not JSON")
        return None
    quote = data.get("quote") if isinstance(data, dict) else None
    if isinstance(quote, str) and quote.strip():
        return " ".join(quote.split())
    log.debug("quote API answer has no quote text")
    return None


class ExpModule:
    def __init__(self, path=None, get=None):
        self.bot = None
        self.path = path
        self.get = get                   # test hook for the quote API (None = requests.get)
        self.lines = None
        self.recent = deque(maxlen=NO_REPEAT)
        self.bag = []                    # the rotation: the types still to come in this round
        self.sent = {}                   # type -> lines sent in this run
        self._warned = False

    def register(self, bot):
        self.bot = bot
        bot.scheduler.add_task(Task(
            "exp", self.run,
            enabled_fn=self._enabled,
            interval_fn=self._interval,
            first_delay=FIRST_DELAY, prio=PRIORITY["exp"]))

    def types(self):
        return list(getattr(self.bot.config, "chat_exp_types", ()) or ())

    def _enabled(self):
        return self.bot.config.chat_exp_enabled == "YES" and bool(self.types())

    def _interval(self):
        lo, hi = getattr(self.bot.config, "chat_exp_interval_seconds", (30.0, 90.0))
        return random.uniform(lo, hi)

    def next_type(self):
        """The next type of the rotation (a new shuffled round when the last one is used up), or None."""
        types = self.types()
        if not types:
            return None
        if not self.bag:
            self.bag = list(types)
            random.shuffle(self.bag)
        return self.bag.pop()

    def pick_local(self):
        """A random line of data/quotes.txt that was not used among the last 20, or None."""
        if self.lines is None:
            self.lines = load_lines(self.path)
        if not self.lines:
            if not self._warned:
                self._warned = True
                ui.warn("data/quotes.txt is missing or empty - quote lines are skipped")
            return None
        fresh = [ln for ln in self.lines if ln not in self.recent]
        if not fresh:                    # fewer lines than the no-repeat window
            last = self.recent[-1] if self.recent else None
            fresh = [ln for ln in self.lines if ln != last] or list(self.lines)
        line = random.choice(fresh)
        self.recent.append(line)
        return line

    def pick_quote(self):
        """The quote text for one `quote` send: dummyjson first in auto / api mode, then the local file (auto only)."""
        source = getattr(self.bot.config, "chat_exp_quote_source", "auto")
        if source in ("auto", "api"):
            quote = fetch_api_quote(self.get)
            if quote:
                return quote
            if source == "api":
                log.debug("quote API unavailable and chat_exp.quote_source is \"api\": no quote this time")
                return None
            log.debug("quote API unavailable: using data/quotes.txt")
        return self.pick_local()

    def run(self):
        bot = self.bot
        kind = self.next_type()
        if kind is None:
            return None
        if kind == "quote":
            text = self.pick_quote()
            if not text:
                return None
            label = text if len(text) <= 48 else text[:45] + "..."
        else:
            text = label = kind
        ticket = bot.sender.submit(text, PRIORITY["exp"], tag="exp-" + kind, comp="exp", kind="text", label=label,
                                   expects_reply=False)
        result = ticket.wait(300)
        if not ticket.done():
            ticket.cancel()          # still queued after the wait: drop it, a late send of a stale chat line is worse than none
        if result.ok:
            self.sent[kind] = self.sent.get(kind, 0) + 1
        return None

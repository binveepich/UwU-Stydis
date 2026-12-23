import random
import time

from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task, fmt_dur
from core.transport import PRIORITY

log = get_logger("daily")
ui = cli("daily")

REPLY_TIMEOUT = 20.0       # seconds to wait for a better reply when the first one is not about the daily
RETRY_SECONDS = 600.0      # no answer -> try again in 10 minutes
MAX_TRIES_PER_DAY = 3
FALLBACK_NEXT = 24 * 3600  # OwO did not say when the next one is possible (OwO-Dusk daily.py:22, 152-153)


def seconds_until_next_day():
    """Next local midnight + 5-15 minutes."""
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, 0, 0, 0, 0, 0, -1))
    return max(60.0, midnight - now + random.uniform(300, 900))


class DailyModule:
    """`owo daily`: sent once when due, never recursive. The next due time is kept in data/state.json."""

    def __init__(self):
        self.bot = None

    def register(self, bot):
        self.bot = bot
        first = max(random.uniform(30, 90), float(bot.state.get("daily_next_ts", 0)) - time.time())
        bot.scheduler.add_task(Task(
            "daily", self.run,
            enabled_fn=lambda: bot.config.daily == "YES",
            interval_fn=None, first_delay=first, prio=PRIORITY["daily"]))

    def run(self):
        bot = self.bot
        state = bot.state
        now = time.time()
        due = float(state.get("daily_next_ts", 0))
        if due > now + 1:
            return due - now                      # not due yet (state says so)

        today = time.strftime("%Y-%m-%d")
        tries = int(state.get("daily_tries", 0)) if state.get("daily_tries_day", "") == today else 0
        if tries >= MAX_TRIES_PER_DAY:
            wait = seconds_until_next_day()
            state.set(daily_next_ts=now + wait)
            ui.warn("giving up for today, next try in %s" % fmt_dur(wait))
            return wait
        tries += 1
        state.set(daily_tries_day=today, daily_tries=tries)   # saved BEFORE sending: a restart can not resend it for free

        result, reply = bot.replies.send_and_wait(bot.sender, owo_command("daily"), PRIORITY["daily"], owo_command("daily"),
                                                  lambda m: P.parse_daily(m) is not None, REPLY_TIMEOUT, comp="daily")
        if result.stopped:
            return None
        if not result.ok:
            ui.warn("could not send daily (%s), try %d/%d" % (result.error, tries, MAX_TRIES_PER_DAY))
            return self._after_failure(tries)
        if reply is None:
            ui.warn("no reply to daily (try %d/%d)" % (tries, MAX_TRIES_PER_DAY))
            return self._after_failure(tries)

        dr = P.parse_daily(reply)
        if dr is None:
            ui.warn("daily reply not understood (try %d/%d)" % (tries, MAX_TRIES_PER_DAY))
            log.info("unrecognised reply to daily: %s", P.describe(reply))
            return self._after_failure(tries)

        wait = dr.wait_seconds
        if dr.claimed:
            if dr.cowoncy is not None:
                bot.note_cowoncy(earned=dr.cowoncy)
            state.set(last_daily_ok_ts=time.time())
            if wait is None:
                wait = FALLBACK_NEXT
                ui.ok("claimed%s (OwO did not say when the next one is, using %s)" % (self._plus(dr), fmt_dur(wait)))
            else:
                ui.ok("claimed%s, next daily in %s" % (self._plus(dr), fmt_dur(wait)))
        else:
            if wait is None:
                wait = FALLBACK_NEXT
            ui.info("not ready, next daily in %s" % fmt_dur(wait))
        state.set(daily_next_ts=time.time() + wait, daily_tries=0)
        return wait

    @staticmethod
    def _plus(dr):
        return (" +%s cowoncy" % format(dr.cowoncy, ",")) if dr.cowoncy is not None else ""

    def _after_failure(self, tries):
        if tries >= MAX_TRIES_PER_DAY:
            wait = seconds_until_next_day()
            self.bot.state.set(daily_next_ts=time.time() + wait)
            ui.warn("giving up for today, next try in %s" % fmt_dur(wait))
            return wait
        return RETRY_SECONDS

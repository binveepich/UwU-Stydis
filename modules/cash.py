"""`owo cash`: the cowoncy balance (p04; p11: cowoncy tracking).

OwO-Dusk sends it at start-up (client.py:1161-1171, 1342-1343) and reads the balance from the reply
(others.py:136-150). Here it runs once after the first hunt (ready when the first hunt was sent) and then every
CASH_INTERVAL_MINUTES (0 = only once). The reply goes to bot.note_cowoncy(balance=...): the first balance is the start of
the run (cowoncy_initial), every later one replaces the estimate. Between two checks the estimate moves: a hunt takes
HUNT_COST_COWONCY (modules/hunt.py), daily and sell add what they bring (modules/daily.py, modules/sell.py).
"""
import random

from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task
from core.transport import PRIORITY
from web.bot_state import format_delta

log = get_logger("cash")
ui = cli("cash")

REPLY_RETRY_WAIT = 4.0       # extra wait when the first reply is not the balance
FIRST_DELAY = (20.0, 40.0)   # after the first hunt cycle (ready_fn), the first check comes this soon
CASH_INTERVAL_MINUTES = 60   # `owo cash` every this many minutes; 0 = once only (p09: was a settings key)


class CashModule:
    def __init__(self):
        self.bot = None
        self.checks = 0

    def register(self, bot):
        self.bot = bot
        bot.scheduler.add_task(Task(
            "cash", self.run,
            enabled_fn=lambda: True,
            interval_fn=self._interval,
            first_delay=FIRST_DELAY, prio=PRIORITY["cash"],
            ready_fn=lambda: bot.state.session_count("hunt") >= 1))     # p11: after the first hunt (was: the first battle)

    def _interval(self):
        minutes = float(CASH_INTERVAL_MINUTES or 0)
        if minutes <= 0:
            return None                     # once only
        return random.uniform(0.9, 1.1) * minutes * 60.0

    def run(self):
        bot = self.bot
        text = owo_command("cash")
        result, reply = bot.replies.send_and_wait(
            bot.sender, text, PRIORITY["cash"], text, lambda m: P.parse_cash(m) is not None,
            REPLY_RETRY_WAIT, comp="cash", label=text)
        if result.stopped:
            return None
        if not result.ok:
            ui.warn("failed to check balance")      # the send itself failed (the sender logged why)
            return None
        self.checks += 1
        if reply is None:
            ui.warn("failed to check balance")      # no reply in time (the sender logged the timeout)
            return None
        cr = P.parse_cash(reply)
        if cr is None:
            log.info("unrecognised reply to %s: %s", text, P.describe(reply))
            ui.warn("failed to check balance")
            return None
        first = bot.cowoncy_initial is None
        bot.note_cowoncy(balance=cr.cowoncy)
        if first:
            ui.ok("cowoncy: %s" % format(cr.cowoncy, ","))
        else:
            change = format_delta(cr.cowoncy - bot.cowoncy_initial)
            ui.ok("cowoncy: %s (Δ %s since start)" % (format(cr.cowoncy, ","), change))
        return None

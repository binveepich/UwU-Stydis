import random

from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task
from core.transport import PRIORITY
from utils.constants import BotConstants

log = get_logger("sell")
ui = cli("sell")

REPLY_RETRY_WAIT = 4.0


class SellModule:
    """`owo sell <types>` every 30-60 minutes. The reply tells how much cowoncy it brought (or that there was nothing)."""

    def __init__(self):
        self.bot = None

    def _enabled(self):
        sell = self.bot.config.sell
        return isinstance(sell, dict) and sell.get("enable") == "YES"

    def register(self, bot):
        self.bot = bot
        bot.scheduler.add_task(Task(
            "sell", self.run,
            enabled_fn=self._enabled,
            interval_fn=lambda: random.randint(BotConstants.SELL_INTERVAL_MIN, BotConstants.SELL_INTERVAL_MAX),
            first_delay=(BotConstants.SELL_INTERVAL_MIN, BotConstants.SELL_INTERVAL_MAX), prio=PRIORITY["sell"]))

    def run(self):
        bot = self.bot
        sell_type = bot.config.sell.get("types", "all")
        text = owo_command("sell", args=sell_type)
        result, reply = bot.replies.send_and_wait(bot.sender, text, PRIORITY["sell"], text, None, REPLY_RETRY_WAIT,
                                                  comp="sell")
        if not result.ok or reply is None:
            return None
        sr = P.parse_sell(reply)
        if sr is None:
            log.info("unrecognised reply to %s: %s", text, P.describe(reply))
            ui.info("answered (reply text not recognised, saved in the log file in logs/)")
        elif sr.sold:
            if sr.cowoncy is not None:
                bot.note_cowoncy(earned=sr.cowoncy)
                ui.ok("+%s cowoncy" % format(sr.cowoncy, ","))
            else:
                ui.ok("sold")
        else:
            ui.info("nothing to sell")
        return None

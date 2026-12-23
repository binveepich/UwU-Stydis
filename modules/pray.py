import random

from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task, fmt_dur
from core.transport import PRIORITY

log = get_logger("pray")
ui = cli("pray")

REPLY_RETRY_WAIT = 4.0


class PrayModule:
    """`owo pray` every 5-7 minutes (the first one 5-7 minutes after READY, as before). The reply is read:
    a cooldown ("slow down") reschedules the next pray, anything else is logged."""

    def __init__(self):
        self.bot = None

    def register(self, bot):
        self.bot = bot
        bot.scheduler.add_task(Task(
            "pray", self.run,
            enabled_fn=lambda: bot.config.pray_enabled == "YES",
            interval_fn=lambda: random.randint(300, 420),
            first_delay=(300, 420), prio=PRIORITY["pray"]))

    def run(self):
        bot = self.bot
        result, reply = bot.replies.send_and_wait(bot.sender, owo_command("pray"), PRIORITY["pray"], owo_command("pray"), None,
                                                  REPLY_RETRY_WAIT, comp="pray")
        if not result.ok or reply is None:
            return None                      # not sent / unanswered (the gate already warned)
        cd = P.parse_cooldown(reply)
        if cd is not None:
            wait = (cd.seconds if cd.seconds is not None else 60.0) + random.uniform(1.0, 3.0)
            ui.warn("cooldown - next pray in %s" % fmt_dur(wait))
            return wait
        pr = P.parse_pray(reply)
        if pr is not None:
            ui.ok(("%+d luck" % pr.luck) if pr.luck is not None else "prayed")
        else:
            log.info("unrecognised reply to pray: %s", P.describe(reply))
            ui.info("answered (reply text not recognised, saved in the log file in logs/)")
        return None

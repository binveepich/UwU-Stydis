from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task, fmt_dur
from core.transport import PRIORITY

log = get_logger("pray")
ui = cli("pray")

REPLY_RETRY_WAIT = 4.0


class PrayModule:
    """`owo pray` or Curse at the configured interval, with a shared cooldown."""

    def __init__(self):
        self.bot = None

    def register(self, bot):
        self.bot = bot
        bot.scheduler.add_task(Task(
            "pray", self.run,
            enabled_fn=lambda: bot.config.pray_enabled == "YES",
            interval_fn=lambda: bot.sender.command_cooldowns["pray_curse"],
            first_delay=lambda: bot.sender.initial_cooldown("pray"), prio=PRIORITY["pray"]))

    def run(self):
        bot = self.bot
        action = bot.config.pray_action
        remaining = bot.sender.cooldown_remaining(action)
        if remaining > 0:
            return remaining
        text = owo_command(action)
        result, reply = bot.replies.send_and_wait(bot.sender, text, PRIORITY[action], text, None,
                                                  REPLY_RETRY_WAIT, comp="pray", kind=action)
        if not result.ok or reply is None:
            return None                      # not sent / unanswered (the gate already warned)
        cd = P.parse_cooldown(reply)
        if cd is not None:
            bot.sender.hold_command(action, cd.seconds if cd.seconds is not None else 300.0)
            wait = bot.sender.cooldown_remaining(action)
            ui.warn("cooldown - next %s in %s" % (action, fmt_dur(wait)))
            return wait
        pr = P.parse_pray(reply)
        if pr is not None:
            ui.ok(("%+d luck" % pr.luck) if pr.luck is not None else ("cursed" if action == "curse" else "prayed"))
        else:
            log.info("unrecognised reply to %s: %s", action, P.describe(reply))
            ui.info("answered (reply text not recognised, saved in the log file in logs/)")
        return bot.sender.cooldown_remaining(action)

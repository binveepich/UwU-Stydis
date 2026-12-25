import random
import time

from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.replies import all_of
from core.scheduler import Task, fmt_dur
from core.transport import PRIORITY

log = get_logger("hunt")
ui = cli("hunt")
ui_battle = cli("battle")

WEAPON_CYCLE_THRESHOLD = 2   # a weapon crate is tried every 2nd hunt cycle
REPLY_RETRY_WAIT = 4.0       # extra wait when the first reply is not the expected kind
BATTLE_EDIT_WAIT = 3.0       # the battle embed is edited when the fight is over
UNRECOGNISED_LOG_SECONDS = 300.0
HUNT_COST_COWONCY = 5           # p11: estimated cost of one hunt (OwO: "spent 5 cowoncy" without gems); owo cash corrects it
NO_TEAM_RETRY_SECONDS = 900      # OwO says there is no battle team: only battle waits this long; a restart tries at once
LOW_COWONCY_PAUSE_SECONDS = 1800   # OwO says there is not enough cowoncy: hunt and battle pause this long (p09: was a setting)


def _plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


class HuntModule:
    """`owo hunt`, and independently `owo battle`. One cycle = one battle that was really sent.

    Every reply is read: the hunt reply tells which gems are active (GemModule.on_hunt), a cooldown or low-cowoncy
    reply changes when that action runs next. The Sender's reply gate already guarantees that OwO answered the
    previous command before the next one is sent."""

    def __init__(self, bot):
        self.bot = bot
        self.last_hunt = None          # {"content", "ts", "id", "result"} - OwO's last own hunt reply
        self.weapon_counter = 0
        self._unrecognised_at = {}

    def register(self, bot):
        self.bot = bot
        bot.scheduler.add_task(Task(
            "hunt", self.run,
            enabled_fn=lambda: True,
            interval_fn=lambda: bot.sender.command_cooldowns["hunt"],
            first_delay=(1.5, 5.5), prio=PRIORITY["hunt"]))
        bot.scheduler.add_task(Task(
            "battle", self.run_battle,
            interval_fn=lambda: bot.sender.command_cooldowns["battle"],
            first_delay=8.0, prio=PRIORITY["battle"]))

    def cycles(self):
        return self.bot.state.session_count("battle")

    # ---- helpers ------------------------------------------------------------------------
    def _text(self, name):
        """`owo h` / `owo b` (short forms) or `owo hunt` / `owo battle`, by settings.json use_short_commands."""
        return owo_command(name, bool(getattr(self.bot.config, "use_short_commands", True)))

    def _unrecognised(self, tag, reply):
        log.info("unrecognised reply to %s: %s", tag, P.describe(reply))
        now = time.time()
        if now - self._unrecognised_at.get(tag, 0) >= UNRECOGNISED_LOG_SECONDS:
            self._unrecognised_at[tag] = now
            cli(tag).info("reply text not recognised (saved in the log file in logs/)")

    def _low_cowoncy(self, tag):
        pause = LOW_COWONCY_PAUSE_SECONDS
        for kind in ("hunt", "battle"):
            self.bot.sender.hold_command(kind, pause)
        cli(tag).warn("OwO says there is not enough cowoncy - hunt and battle paused for %s" % fmt_dur(pause))
        return pause

    def _cooldown_wait(self, kind, cooldown):
        self.bot.sender.hold_command(kind, cooldown.seconds if cooldown.seconds is not None else 15.0)
        wait = self.bot.sender.cooldown_remaining(kind)
        cli(kind).warn("OwO says slow down - next %s in %s" % (kind, fmt_dur(wait)))
        return wait

    def _no_team(self):
        ui_battle.warn("no battle team - battle paused, hunt goes on. In Discord send: owo team add {animal}. "
                       "Next try in %s" % fmt_dur(NO_TEAM_RETRY_SECONDS))
        return NO_TEAM_RETRY_SECONDS

    # ---- one run ---------------------------------------------------------------------------
    def run(self):
        bot = self.bot
        remaining = bot.sender.cooldown_remaining("hunt")
        if remaining > 0:
            return remaining

        def expected(m):
            return P.parse_hunt(m) is not None or P.parse_cooldown(m) is not None or P.parse_low_cowoncy(m)

        hunt_text = self._text("hunt")
        result, reply = bot.replies.send_and_wait(bot.sender, hunt_text, PRIORITY["hunt"], hunt_text, expected,
                                                  REPLY_RETRY_WAIT, comp="hunt", kind="hunt", label=hunt_text)
        if not result.ok or result.stopped:
            return None
        if reply is None:
            return None                      # unanswered: the gate already logged the warning; next run as usual
        hr = P.parse_hunt(reply)
        if hr is not None:
            self.last_hunt = {"content": reply["content"], "ts": time.time(), "id": reply["id"], "result": hr}
            bot.note_cowoncy(spent=HUNT_COST_COWONCY)     # p11: estimate; the next owo cash check replaces it
            animals = _plural(hr.animals, "animal") if hr.animals else "caught something"
            ui.ok("%s | %s" % (animals, hr.gems_text()))
            if bot.gems is not None:
                bot.gems.on_hunt(hr)
        else:
            cd = P.parse_cooldown(reply)
            if cd is not None:
                return self._cooldown_wait("hunt", cd)
            if P.parse_low_cowoncy(reply):
                return self._low_cowoncy("hunt")
            self._unrecognised("hunt", reply)

        return bot.sender.cooldown_remaining("hunt")

    def run_battle(self):
        bot = self.bot
        remaining = bot.sender.cooldown_remaining("battle")
        if remaining > 0:
            return remaining

        battle_text = self._text("battle")
        result2, reply2 = bot.replies.send_and_wait(
            bot.sender, battle_text, PRIORITY["battle"], battle_text, lambda m: P.parse_battle(m) is not None
            or P.parse_cooldown(m) is not None or P.parse_low_cowoncy(m) or P.parse_no_battle_team(m),
            REPLY_RETRY_WAIT, comp="battle",
            kind="battle", label=battle_text)
        if not result2.ok:
            return None
        if result2.answered is not False:
            self._cycle_done()
        if reply2 is None:
            return None
        br = P.parse_battle(reply2)
        if br is not None:
            if br.outcome == "unknown" and result2.message_id:
                better = bot.replies.wait_reply(
                    result2.message_id,
                    all_of(bot.replies.own_reply_pred(), lambda m: (P.parse_battle(m) or P.BattleResult()).outcome != "unknown"),
                    BATTLE_EDIT_WAIT, fallback=False)
                if better is not None:
                    br = P.parse_battle(better)
            text = br.outcome if br.outcome != "unknown" else "replied"
            if br.streak:
                text += " (streak %d)" % br.streak
            ui_battle.ok(text)
        else:
            cd = P.parse_cooldown(reply2)
            if cd is not None:
                return self._cooldown_wait("battle", cd)
            if P.parse_low_cowoncy(reply2):
                return self._low_cowoncy("battle")
            if P.parse_no_battle_team(reply2):
                return self._no_team()
            self._unrecognised("battle", reply2)
        return bot.sender.cooldown_remaining("battle")

    def _cycle_done(self):
        bot = self.bot
        cfg = bot.config
        sched = bot.scheduler
        if cfg.weapons_enabled == "YES" and sched.task("weapons") is not None:
            self.weapon_counter += 1
            if self.weapon_counter >= WEAPON_CYCLE_THRESHOLD:
                self.weapon_counter = 0
                sched.trigger("weapons", random.uniform(1.0, 5.0))
        # p04: chat exp (EM) has its own timer now (modules/exp.py, chat_exp.interval_seconds); it is not triggered here

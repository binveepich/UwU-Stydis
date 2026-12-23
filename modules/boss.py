"""Guild boss (p04, p07), ported from OwO-Dusk core/cogs/boss.py.

OwO posts a boss encounter as a Components V2 message: a section that says "runs away", a picture whose url has
"reward" (its placeholder is the battle id) and a button with custom_id "guildboss_fight". p04 read it in the spam
channel only; p07 also reads it in ANY channel of a guild (see on_foreign_gateway).
OwO-Dusk presses that button with a REST interaction (core/components/components.py:321-352; discum's
interactions/buttons.py sends the same request): type 3, message id and flags, the OwO bot id as application id.

What this module does, in the order of OwO-Dusk:
  * only a NEW message (MESSAGE_CREATE). Dusk registers its handler without edit=True;
  * p07: parsing, the join roll (`boss_join_chance_percent`), the click and OwO's answer text are helpers in
    modules/guild_boss.py; a boss in a channel that is not watched reaches us through ChannelWatch.on_foreign_owo
    (core/channels.py), which only ever hands over OwO messages that have components;
  * the encounter must be ours: not a reply to another player's message, not mentioning another player (B3);
  * each battle id is answered once (Dusk: joined_boss_ids, boss.py:179-184);
  * the click comes within BOSS_RESPONSE_SECONDS of the detection (Dusk waits 0.5-1 s first, components.py:341);
  * no click while a captcha is being solved, or the bot is paused, stopping, or asleep (short sleep or deep sleep);
  * OwO's answer is read from the next message about the boss. "Are you sure you want to use another boss ticket?"
    = already joined; "You don't have any boss tickets!" = no tickets until midnight US/Pacific (boss.py:229-244;
    the tickets come back at Pacific midnight, boss.py:53-68).

NOT FOUND: the text of a won / lost fight and its cowoncy reward. Neither OwO-Dusk nor the real log has it. So a join
is logged as "joined", and an OwO message about the boss that no parser knows is logged as it is, as a sample.
"""
import random
import threading
import time
from datetime import date, datetime, time as dtime, timedelta, timezone

from core import owo_parsers as P
from core.log import get_logger, cli
from data.config import NEW_KEY_DEFAULTS
from core.replies import light
from core import webhook as _webhook   # p12: the webhook events
from modules import guild_boss as G
from web import bot_state          # p08: the dashboard's shared state

log = get_logger("boss")
ui = cli("boss")

RESULT_WAIT = 20.0            # seconds to wait for OwO's answer to a join
CLICK_DELAY = (0.5, 1.5)      # Dusk sleeps 0.5-1 s before the click (components.py:341); p07: 0.5-1.5 s
BOSS_RESPONSE_SECONDS = 5     # the boss click must come this soon after the encounter (p09: was a setting)


def _nth_sunday(year, month, n):
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def pacific_offset_hours(utc_dt):
    """-7 (PDT) or -8 (PST) for a UTC datetime. DST: 2nd Sunday of March 02:00 PST (10:00 UTC) until the 1st Sunday
    of November 02:00 PDT (09:00 UTC)."""
    start = datetime.combine(_nth_sunday(utc_dt.year, 3, 2), dtime(10, 0), tzinfo=timezone.utc)
    end = datetime.combine(_nth_sunday(utc_dt.year, 11, 1), dtime(9, 0), tzinfo=timezone.utc)
    return -7 if start <= utc_dt < end else -8


def next_pacific_midnight(now_ts):
    """Epoch seconds of the next 00:00 US/Pacific after `now_ts` (OwO-Dusk client.py:1156 pst_midnight_timestamp)."""
    utc = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    offset = pacific_offset_hours(utc)
    local = utc + timedelta(hours=offset)
    midnight_local = datetime.combine(local.date() + timedelta(days=1), dtime(0, 0))
    return (midnight_local - timedelta(hours=offset)).replace(tzinfo=timezone.utc).timestamp()


class BossModule:
    def __init__(self, clock=time.time, sleep_fn=time.sleep):
        self.bot = None
        self.clock = clock
        self.sleep = sleep_fn
        self.joined = set()           # battle ids already decided (OwO-Dusk joined_boss_ids)
        self.no_tickets_until = 0.0   # epoch: no tickets until this moment (the next Pacific midnight)
        self.encounters = 0           # boss encounters seen (spam channel and other channels, any owner)
        self.foreign_encounters = 0   # p07: of those, the ones from a channel we do not watch
        self.joins = 0                # successful joins (HTTP 204)
        self._awaiting = {}           # p07: channel id -> (token, monotonic deadline); OwO's answer is fed from a foreign channel
        self._lock = threading.RLock()  # guards _awaiting / joined / counters (websocket thread vs the answer threads)

    def register(self, bot):
        self.bot = bot
        bot.boss = self
        bot.replies.listeners.append(self.on_owo_message)   # ReplyWaiter: every OwO message of a watched channel
        watch = getattr(bot, "watch", None)
        if watch is not None:
            watch.on_foreign_owo = self.on_foreign_gateway  # p07: OwO component messages of every other channel

    # ---- gateway side: cheap checks only, the answer runs on its own thread ------------------------------
    def on_owo_message(self, msg):
        """The spam channel: an OwO message of a watched channel (light dict)."""
        try:
            if msg.get("edited") or msg.get("ver", 1) != 1:
                return                                    # MESSAGE_CREATE only, like OwO-Dusk
            if str(msg.get("channel_id")) != str(self.bot.config.channel):
                return
            if not msg.get("components"):
                return
            info = G.detect_guild_boss(msg)
            if info is not None:
                self._consider(msg, info, foreign=False)
        except Exception:
            log.exception("boss detection failed")

    def on_foreign_gateway(self, event_type, d):
        """p07: an OwO message with components in a channel the bot does not watch (websocket thread; `d` is the raw
        gateway payload and must not be changed). Either OwO's answer to a click we made there, or a guild boss."""
        try:
            with self._lock:
                entry = self._awaiting.get(str(d.get("channel_id")))
            if entry is not None:
                deadline = entry[1]
                if time.monotonic() < deadline:
                    self.bot.replies.feed(event_type, d, force=True)    # the answer waiter reads it from the buffer
            if event_type != "MESSAGE_CREATE" or not d.get("guild_id"):
                return
            info = G.detect_guild_boss(d)
            if info is None:
                return
            self._consider(light(d), info, foreign=True)
        except Exception:
            log.exception("boss detection (other channel) failed")

    def _consider(self, msg, info, foreign):
        detected = time.monotonic()
        with self._lock:
            self.encounters += 1
            if foreign:
                self.foreign_encounters += 1
        if not getattr(self.bot.config, "boss_enabled", True):
            log.info("boss encounter ignored (boss is off in settings.json)")
            return
        if not self.is_ours(msg):
            log.info("boss encounter of another player ignored")
            return
        battle_id = info["battle_id"]
        with self._lock:
            if battle_id in self.joined:
                log.debug("guild boss %s already joined - skipped", battle_id)
                return
        guild, channel = G.where(self.bot, info.get("guild_id"), info.get("channel_id"))
        ui.info("guild boss detected in %s (battle: %s)" % ("%s/%s" % (guild, channel) if foreign else channel, battle_id))
        if not G.should_join(self.bot.config, battle_id, self.joined):
            with self._lock:
                self.joined.add(battle_id)                # decided once: an edit of the message does not roll again
            ui.info("guild boss %s not joined (join chance %g %%)"
                    % (battle_id, getattr(self.bot.config, "boss_join_chance_percent", NEW_KEY_DEFAULTS["boss_join_chance_percent"])))
            return
        with self._lock:
            self.joined.add(battle_id)
        threading.Thread(target=self._answer, args=(msg, info, detected), name="boss", daemon=True).start()

    def is_ours(self, msg):
        """The encounter is for this account: it is a reply to / mentions us, or it is not addressed to another player."""
        replies = self.bot.replies
        if replies.is_for_me(msg):
            return True
        ref = msg.get("ref_id")
        if ref and not self.bot.sender.has_sent_id(ref):
            return False                                  # a reply to someone else's message
        mine = replies.user_id
        return not [m for m in (msg.get("mentions") or []) if m != mine]

    # ---- answer (own thread) -----------------------------------------------------------------------
    def _captcha_active(self):
        bot = self.bot
        events = getattr(bot, "events", None)
        return bool(getattr(bot, "_captcha_episode_in_progress", False)
                    or (events is not None and (getattr(events, "captcha_detected", False)
                                                or getattr(events, "_is_solving", False))))

    def _may_act(self):
        bot = self.bot
        if bot.should_stop():
            return False
        sched = bot.scheduler
        if sched is not None and (sched.paused or sched.is_sleeping or getattr(sched, "in_deep_sleep", False)):
            return False
        sender = getattr(bot, "sender", None)
        return not (sender is not None and sender.paused)

    def _answer(self, msg, info, detected):
        channel = str(info.get("channel_id")) if info.get("channel_id") is not None else None
        await_token = object()      # identifies THIS answer: a second answer in the same channel must not lose its entry to our cleanup
        try:
            self.sleep(random.uniform(*CLICK_DELAY))
            limit = float(BOSS_RESPONSE_SECONDS)
            late = time.monotonic() - detected
            if late > limit:
                ui.warn("boss response too late (%.1f s, limit %d s) - skipped" % (late, limit))
                return
            if self.clock() < self.no_tickets_until:
                ui.info("no boss tickets until midnight US/Pacific - boss fight skipped")
                return
            if self._captcha_active():
                log.debug("guild boss skipped (captcha active)")
                return
            if not self._may_act():
                ui.info("boss fight skipped (the bot is paused or asleep)")
                return
            if channel is not None:
                with self._lock:
                    self._awaiting[channel] = (await_token, time.monotonic() + RESULT_WAIT + 5.0)     # before the click: the answer can be quick
            if not G.click_fight_button(self.bot.discord_bot, info):
                return                                    # click_fight_button wrote the warning (status only)
            with self._lock:
                self.joins += 1
                joins = self.joins
            bot_state.update("boss_joined", joins)              # p08
            _webhook.send_event(*_webhook.boss_joined_message())     # p12
            guild, chan = G.where(self.bot, info.get("guild_id"), channel)
            ui.ok("joined guild boss → %s/%s (%.1f s after it appeared)" % (guild, chan, time.monotonic() - detected))
            self._read_answer(info)
        except Exception:
            log.exception("boss answer failed")
        finally:
            if channel is not None:
                with self._lock:
                    current = self._awaiting.get(channel)
                    if isinstance(current, tuple) and current[0] is await_token:
                        del self._awaiting[channel]

    def _read_answer(self, info):
        channel = info.get("channel_id")

        def about_boss(m):
            if m.get("channel_id") != channel or P.parse_boss_encounter(m) is not None:
                return False
            return "boss" in P.all_text(m).lower()

        found = self.bot.replies.wait_reply(info.get("message_id"), about_boss, RESULT_WAIT, channel=channel, fallback=False)
        if found is None:
            log.info("no OwO message about the boss fight within %d s", int(RESULT_WAIT))
            return
        outcome = G.handle_post_click_message(found)
        if outcome is None:
            ui.info("boss reply not recognised (logged)")
            log.info("unrecognised boss reply: %s", P.describe(found))
            return
        if outcome == "already_joined":
            ui.info("already joined this boss fight")       # nothing to give back: tickets are not counted here
        elif outcome == "no_tickets":
            self.no_tickets_until = next_pacific_midnight(self.clock())
            ui.warn("no boss tickets left - no more boss fights until midnight US/Pacific")

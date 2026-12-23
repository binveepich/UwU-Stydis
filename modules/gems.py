import random
import time
from collections import deque

from core import owo_parsers as P
from core import webhook as _webhook   # p12: the webhook events
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task, fmt_dur
from core.transport import PRIORITY
from web import bot_state          # p08

log = get_logger("gems")
ui = cli("gems")
ui_lootbox = cli("lootbox")

KIND_ORDER = ("hunt", "empower", "lucky", "special")      # the order of the ids in `owo use` (OwO-Dusk gems.py:44)
KIND_LABEL = {"hunt": "hunt", "empower": "empower", "lucky": "lucky", "special": "special"}
REUSE_GUARD_HUNTS = 10          # a kind used fewer hunt replies ago is not used again (OwO-Dusk gems.py:432-444, there 20)
SPECIAL_MAX_PER_HOUR = 2        # special gem uses per rolling hour (OwO-Dusk gems.py:446-462, setting maxSpecialPerHour)
NO_GEM_LOG_SECONDS = 3600.0     # "no usable gem" is logged once per hour and kind
MAX_BACKOFF_STEPS = 3           # inv interval doubles up to 2**3 times while nothing usable was found
MAX_FABLED_PER_CYCLE = 10
POLL_SECONDS = (25.0, 35.0)     # the gem task only LOOKS at its state this often; `owo inv` is sent only when due
REPLY_RETRY_WAIT = 4.0          # extra wait for a better reply when the first one is not the expected kind


# Internal tuning (p09: these were the settings.json keys gm_*; the migration in data/config.py removes the old keys)
GEM_INV_MIN_INTERVAL_SECONDS = 300   # at most one `owo inv` this often (doubled while nothing usable was found)
GEM_USE_MAX_FAILS = 3                # refusals of one gem id before it is blocked
GEM_USE_BLOCK_MINUTES = 180          # how long a blocked gem id is left alone
GEM_BOX_CHECK_MINUTES = 30           # `owo inv` for lootboxes/crates when no gem check happened this long
SPECIAL_RETRY_MINUTES = 20           # wait after a failed special gem before the next try
SPECIAL_MAX_TRIES = 3                # failed tries of one special gem before it is blocked
SPECIAL_BLOCK_MINUTES = 60           # how long a special gem id is left alone after max tries


def _hours(minutes):
    return fmt_dur(minutes * 60).replace("h00m", "h") if minutes >= 60 else fmt_dur(minutes * 60)


class GemModule:
    """Gems and boxes, driven by what OwO says:

    * every own hunt reply (HuntModule -> on_hunt) tells which gem types are active; nothing happens when all wanted
      types (config `gems.kinds`) are active;
    * `owo inv` is sent ONLY when a wanted type is missing (or, rarely, to look for boxes), at most every
      GEM_INV_MIN_INTERVAL_SECONDS;
    * one `owo use <ids>` per cycle; a refused id is counted for the whole run (self.fails) and blocked after
      GEM_USE_MAX_FAILS refusals for GEM_USE_BLOCK_MINUTES;
    * lootboxes / crates are opened from the FRESH inventory of the same cycle.
    """

    def __init__(self, bot, start_time=None):
        self.bot = bot
        self.start_time = start_time
        self.started = time.time()
        self.last_inv_attempt = 0.0
        self.last_inv = 0.0
        self.active = set()
        self.have_hunt = False
        self.hunt_replies = 0
        self.fails = {}                 # gem id -> refusals in this run (never reset by a new inv / cycle / sleep)
        self.blocked_until = {}         # gem id -> epoch
        self.unavailable = {}           # kind -> epoch of the inv that found no usable gem
        self.no_gem_logged = {}         # kind -> epoch of the last "no usable gem" line
        self.hunts_since_use = {}       # kind -> hunt replies since it was last sent
        self.guard_logged = set()
        self.pending_verify = {}        # kind -> gem id: the next own hunt reply must show the kind
        self.special_uses = deque()
        self.special_tries = {}         # special gem id -> failed tries in the current streak (p04)
        self.special_next = {}          # special gem id -> epoch of the next try (spaced retries, p04)
        self.special_seen = set()       # special gem ids of the last inventory (p04)
        self.nothing_streak = 0
        self.inventory = None
        self.initialized = False
        self.cycles = 0
        self.uses_sent = 0

    # ---- config ----------------------------------------------------------------------------
    def _cfg(self, name, default):
        return getattr(self.bot.config, name, default)

    def enabled(self):
        return self.bot is not None and self.bot.config.gems_enabled == "YES"

    def wanted(self):
        kinds = [k for k in KIND_ORDER if k in self._cfg("gems_kinds", ("hunt", "empower", "lucky"))]
        if not self.special_allowed():           # p04: gems.special_enabled = false -> the special gems are never used
            kinds = [k for k in kinds if k != "special"]
        return kinds

    def register(self, bot):
        self.bot = bot
        if bot.config.gems_enabled == "YES":
            bot.scheduler.add_task(Task(
                "gems", self.gem_cycle,
                enabled_fn=lambda: bot.config.gems_enabled == "YES",
                interval_fn=lambda: random.uniform(*POLL_SECONDS),
                first_delay=(40, 70), prio=PRIORITY["gems"],
                ready_fn=lambda: bot.state.session_count("battle") >= 1))
            if not self.initialized:
                self.initialized = True
                log.info("Gem module initialized (wanted: %s)", ", ".join(self.wanted()) or "none")

    def _stopped(self):
        return self.bot is None or self.bot.should_stop()

    # ---- compatibility hooks (audit S5) -----------------------------------------------------
    # core/events.py (_security) calls these for EVERY OwO message of a watched channel - also other players' hunts -
    # so they must not act. The real logic runs on_hunt() (own hunt replies only) and in gem_cycle().
    def check_and_use_gems_from_hunt(self, content):
        return None

    def handle_use_response(self, content):
        return None

    # ---- gem ids: refusals are remembered for the whole run (R1) ----------------------------
    def _blocked(self, gid):
        until = self.blocked_until.get(gid)
        if until is None:
            return False
        if time.time() >= until:
            del self.blocked_until[gid]
            self.fails[gid] = 0
            self.special_tries.pop(gid, None)
            return False
        return True

    def _fail(self, gid, why):
        if gid in P.SPECIAL_GEM_IDS:            # p04: special gems have their own spacing and block time
            return self._special_fail(gid, why)
        max_fails = GEM_USE_MAX_FAILS
        n = self.fails.get(gid, 0) + 1
        self.fails[gid] = n
        if n >= max_fails:
            minutes = float(GEM_USE_BLOCK_MINUTES)
            self.blocked_until[gid] = time.time() + minutes * 60
            ui.warn("%s refused %d times, not trying it again for %s" % (gid, n, _hours(minutes)))
        else:
            ui.warn("use failed: %s (%d/%d) - %s" % (gid, n, max_fails, why))

    # ---- state from the hunt reply ------------------------------------------------------------
    def on_hunt(self, hr):
        """Called with the parsed reply of every OWN hunt (HuntModule). Never sends anything."""
        if not self.enabled() or hr is None:
            return
        self.have_hunt = True
        self.hunt_replies += 1
        for k in list(self.hunts_since_use):
            self.hunts_since_use[k] += 1
        previous = set(self.active)
        self.active = hr.active_kinds()
        for kind in sorted(previous - set(self.active)):      # p12: a gem that was active in the last hunt is gone now
            _webhook.send_event(*_webhook.gem_depleted_message(KIND_LABEL.get(kind, kind)))
        bot_state.update_many(gems_active=sorted(self.active), gems_wanted=list(self.wanted()))    # p08
        for kind, gid in list(self.pending_verify.items()):
            del self.pending_verify[kind]
            if kind in self.active:
                self.fails[gid] = 0
                if gid in P.SPECIAL_GEM_IDS:
                    self._special_ok(gid)
                ui.ok("%s is active (%s)" % (KIND_LABEL[kind], gid))
            else:
                self._fail(gid, "the %s gem is still not active in the next hunt" % KIND_LABEL[kind])
        if self._due() == "missing":
            self.bot.scheduler.trigger("gems", random.uniform(2.0, 6.0))

    def missing(self):
        if not self.have_hunt:
            return list(self.wanted())
        return [k for k in self.wanted() if k not in self.active]

    def _guard_blocks(self, kind):
        hunts = self.hunts_since_use.get(kind)
        if hunts is None or hunts >= REUSE_GUARD_HUNTS:
            return False
        if kind not in self.guard_logged:
            self.guard_logged.add(kind)
            log.info("%s gem was used %d hunts ago and still looks inactive - waiting", kind, hunts)
        return True

    def _special_capped(self):
        now = time.time()
        while self.special_uses and now - self.special_uses[0] >= 3600:
            self.special_uses.popleft()
        return len(self.special_uses) >= SPECIAL_MAX_PER_HOUR

    # ---- special gems (p04) -------------------------------------------------------------------------
    # OwO-Dusk gems.py:288-301 (its event switch, its "already have an active Special gem" check) and the rolling
    # hour cap (gems.py:446-460). The spacing / max tries / block time below are the p04 rules, kept apart from the
    # p03 per-id counter (`fails`): a regular gem is still blocked after GEM_USE_MAX_FAILS tries for GEM_USE_BLOCK_MINUTES.
    def special_allowed(self):
        return bool(self._cfg("gems_special_enabled", False))

    def _special_ready(self, gid):
        """A special gem id may be used now: special gems are on, the id is not blocked, its retry time has come."""
        if gid not in P.SPECIAL_GEM_IDS:
            return True
        if not self.special_allowed():
            return False
        return time.time() >= self.special_next.get(gid, 0.0)

    def _special_waiting(self):
        """Every special id of the last inventory is blocked or still waiting for its retry time."""
        if not self.special_seen:
            return False
        now = time.time()
        return all(self.blocked_until.get(g, 0.0) > now or now < self.special_next.get(g, 0.0)
                   for g in self.special_seen)

    def _special_fail(self, gid, why):
        max_tries = SPECIAL_MAX_TRIES
        retry_min = float(SPECIAL_RETRY_MINUTES)
        block_min = float(SPECIAL_BLOCK_MINUTES)
        n = self.special_tries.get(gid, 0) + 1
        self.special_tries[gid] = n
        if n >= max_tries:
            self.special_tries[gid] = 0
            self.special_next.pop(gid, None)
            self.blocked_until[gid] = time.time() + block_min * 60
            ui.warn("special %s blocked for %g min after %d failures" % (gid, block_min, n))
        else:
            self.special_next[gid] = time.time() + retry_min * 60
            ui.warn("special %s failed (%d/%d) - next try in %g min (%s)" % (gid, n, max_tries, retry_min, why))

    def _special_ok(self, gid):
        self.special_tries.pop(gid, None)
        self.special_next.pop(gid, None)

    def _eligible(self):
        """Missing kinds that a cycle may work on right now."""
        out = []
        for kind in self.missing():
            if self._guard_blocks(kind):
                continue
            if kind == "special" and (self._special_capped() or self._special_waiting()):
                continue
            out.append(kind)
        return out

    def _inv_interval(self):
        base = float(GEM_INV_MIN_INTERVAL_SECONDS)
        return base * (2 ** min(self.nothing_streak, MAX_BACKOFF_STEPS))

    def _due(self):
        """'missing' | 'boxes' | None. `owo inv` is never due before GEM_INV_MIN_INTERVAL_SECONDS have passed."""
        if not self.enabled():
            return None
        now = time.time()
        if now - self.last_inv_attempt < self._inv_interval():
            return None
        if self._eligible():
            return "missing"
        box_iv = float(GEM_BOX_CHECK_MINUTES) * 60
        if now - max(self.last_inv_attempt, self.started) >= box_iv:
            return "boxes"
        return None

    # ---- the cycle: owo inv -> owo use -> boxes ------------------------------------------------
    def gem_cycle(self):
        if self._stopped():
            return None
        reason = self._due()
        if reason is None:
            return None
        bot = self.bot
        self.last_inv_attempt = time.time()
        self.unavailable = {}
        self.cycles += 1
        if reason == "missing":
            ui.info("%s gem missing - checking the inventory" % "/".join(self._eligible()))
        else:
            ui.info("checking the inventory for boxes")

        result, reply = bot.replies.send_and_wait(
            bot.sender, owo_command("inv"), PRIORITY["inv"], owo_command("inv"), lambda m: P.parse_inventory(m) is not None,
            REPLY_RETRY_WAIT, comp="gems")
        if self._stopped() or not result.ok:
            return None
        inv = P.parse_inventory(reply) if reply is not None else None
        if inv is None:
            if reply is not None:
                log.info("unrecognised reply to inv: %s", P.describe(reply))
                ui.warn("inventory reply not understood (logged), trying again later")
            else:
                ui.warn("no inventory reply, trying again later")
            return None
        self.inventory = inv
        self.special_seen = set(inv.gems("special"))     # p04; the spaced timers are NOT touched by an inventory
        self.last_inv = time.time()

        if reason == "missing":
            used = self._use_gems(inv)
            # nothing usable / refused: the next inv waits longer (2x, 4x, 8x the minimum interval)
            self.nothing_streak = 0 if used else min(self.nothing_streak + 1, MAX_BACKOFF_STEPS)
        if not self._stopped():
            self._open_boxes(inv)
        return None

    def _pick(self, inv, kind):
        ids = [gid for gid in inv.gems(kind) if not self._blocked(gid) and self._special_ready(gid)]
        if self._cfg("gems_tier_order", "highest") == "highest":
            ids.reverse()
        return ids[0] if ids else None

    def _type_label(self, kind):
        digit = P.GEM_TYPE_KEYS[kind]
        return "%s (%s)" % (digit, kind)

    def _use_gems(self, inv):
        bot = self.bot
        picks = {}
        for kind in self._eligible():
            gid = self._pick(inv, kind)
            if gid is not None:
                picks[kind] = gid
                continue
            self.unavailable[kind] = time.time()
            if time.time() - self.no_gem_logged.get(kind, 0) >= NO_GEM_LOG_SECONDS:
                self.no_gem_logged[kind] = time.time()
                ui.warn("no usable gem for type %s" % self._type_label(kind))
        if not picks:
            return False

        ids = [picks[k] for k in KIND_ORDER if k in picks]
        if any(gid in P.SPECIAL_GEM_IDS for gid in ids) and not self.special_allowed():
            log.warning("special gem not used: gems.special_enabled is off (%s)", " ".join(ids))   # guard; wanted() excludes it
            return False
        text = owo_command("use", args=" ".join(ids))
        ui.info("gems to use: %s" % " ".join(ids))
        for kind in picks:
            self.hunts_since_use[kind] = 0
        self.uses_sent += 1
        result, reply = bot.replies.send_and_wait(
            bot.sender, text, PRIORITY["use"], text, lambda m: P.parse_gem_use(m) is not None, REPLY_RETRY_WAIT,
            comp="gems")
        if self._stopped() or not result.ok:
            return False
        outcome = P.parse_gem_use(reply) if reply is not None else None
        if outcome is not None and outcome.status == "refused":
            log.info("gem use refused: %s", P.describe(reply))
            for gid in ids:
                self._fail(gid, outcome.reason)
            return False
        if reply is None:
            ui.warn("no reply to %s" % text)
        elif outcome is None:
            log.info("unrecognised reply to %s: %s", text, P.describe(reply))
        else:
            ui.ok("used %s" % " ".join(ids))
            if "special" in picks:
                # p04: the rolling-hour cap counts special gems OwO accepted; a refused try used nothing
                self.special_uses.append(time.time())
        for kind, gid in picks.items():
            self.pending_verify[kind] = gid          # the next own hunt reply must show it (G5)
        return True

    def _open_boxes(self, inv):
        bot = self.bot
        todo = []
        for _ in range(min(inv.count("049"), MAX_FABLED_PER_CYCLE)):
            todo.append((owo_command("lootbox", args="f"), "fabled lootbox"))
        if inv.count("050") > 0:
            todo.append((owo_command("lootbox", args="all"), "lootbox"))
        if inv.count("100") > 0:
            todo.append((owo_command("crate", args="all"), "crate"))
        if inv.count("099") > 0:
            todo.append((owo_command("bcrate", args="all"), "boss crate"))
        if inv.count(P.OLD_LUCKY_BOX[0]) > 0:
            todo.append((owo_command("use", args=P.OLD_LUCKY_BOX[0].lstrip("0")), "lucky box"))
        for i, (text, what) in enumerate(todo):
            if self._stopped():
                return
            ui_lootbox.info("found %s" % what)
            result, reply = bot.replies.send_and_wait(
                bot.sender, text, PRIORITY["lootbox"], "%s #%d" % (text, i), None, REPLY_RETRY_WAIT, comp="lootbox")
            if not result.ok:
                return
            if reply is None:
                continue
            box = P.parse_lootbox(reply) or P.parse_crate(reply)
            if box is not None and box.opened:
                ui_lootbox.ok("%s opened" % what)
                _webhook.send_event(*_webhook.box_message(box.kind, what, box.found))   # p12
            else:
                log.info("unrecognised reply to %s: %s", text, P.describe(reply))
                ui_lootbox.info("%s sent (reply text not recognised, logged)" % what)

    def reset(self):
        self.last_inv_attempt = 0.0
        self.nothing_streak = 0
        self.pending_verify.clear()
        self.hunts_since_use.clear()
        ui.info("gem module reset")

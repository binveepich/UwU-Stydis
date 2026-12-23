import random
import time

from core import owo_parsers as P
from core.commands import owo_command
from core.log import get_logger, cli
from core.scheduler import Task
from core.transport import PRIORITY

CRATE_COST_SHARDS = 40      # OwO's fixed price: one weapon crate = 40 weapon shards

log = get_logger("weapons")
ui = cli("weapons")

REPLY_TIMEOUT = 10.0
MAX_INIT_FAILURES = 5


class WeaponModule:
    """Weapon crates: `owo ws` once to read the shard count, then `owo buy 100` until the shards are used up.
    Runs only when settings 'weapons.enabled' is YES; every send goes through the Sender (pause / stop checks apply)."""

    def __init__(self, bot, start_time=None):
        self.bot = bot
        self.start_time = start_time
        self.last_buy_time = 0
        self.buy_cooldown_min = 60
        self.buy_cooldown_max = 120
        self.skip_probability = 0.3
        self.failed_attempts = 0
        self.max_retries = random.randint(3, 6)
        self.has_enough_shards = True
        self.is_initialized = False
        self.remaining_crates = 0
        self.total_crates = 0
        self.last_check = 0
        self.last_ws_sent_time = 0
        self.last_ws_message_id = None
        self.init_failures = 0

    def register(self, bot):
        self.bot = bot
        if bot.config.weapons_enabled != "YES":
            log.info("weapon crates are off (weapons.enabled is not YES): no weapons task")
            return
        bot.scheduler.add_task(Task(
            "weapons", self.buy_one_crate,
            enabled_fn=lambda: bot.config.weapons_enabled == "YES",
            interval_fn=None, first_delay=None, prio=PRIORITY["weapons"]))

    def _stopped(self):
        return self.bot is None or self.bot.should_stop()

    # ---- flow ----------------------------------------------------------------------------
    def initialize(self):
        if self.is_initialized or not self.has_enough_shards or self._stopped():
            return

        ui.info("checking weapon shards")
        if time.time() - self.last_ws_sent_time < 10:
            ui.warn("ws command was sent recently")
            return

        result, reply = self.bot.replies.send_and_wait(
            self.bot.sender, owo_command("ws"), PRIORITY["weapons"], owo_command("ws"), lambda m: P.parse_weapon_shards(m) is not None,
            REPLY_TIMEOUT, comp="weapons")
        if result.ok:
            self.last_ws_sent_time = time.time()
        parsed = P.parse_weapon_shards(reply) if reply else None
        found = parsed is not None
        shard_count = parsed.shards if found else None

        if not found:
            if reply is not None:
                log.info("unrecognised reply to ws: %s", P.describe(reply))
            self.init_failures += 1
            ui.warn("failed to get the shard count (%d/%d)" % (self.init_failures, MAX_INIT_FAILURES))
            if self.init_failures >= MAX_INIT_FAILURES:
                ui.err("giving up on weapon crates")
                self.has_enough_shards = False
            return

        if shard_count == 0:
            ui.warn("0 weapon shards - module stopped")
            self.has_enough_shards = False
            self.is_initialized = True
            self.remaining_crates = 0
            self.total_crates = 0
            return

        cost = CRATE_COST_SHARDS      # always 40 shards per crate
        max_crates = shard_count // cost
        if max_crates <= 0:
            ui.warn("only %s shards, need %d - module stopped" % (format(shard_count, ","), cost))
            self.has_enough_shards = False
            self.is_initialized = True
            self.remaining_crates = 0
            self.total_crates = 0
            return

        self.remaining_crates = max_crates
        self.total_crates = max_crates
        self.is_initialized = True
        self.has_enough_shards = True
        self.failed_attempts = 0
        self.init_failures = 0

        ui.info("%s shards, can buy %s crates" % (format(shard_count, ","), format(max_crates, ",")))

    def buy_one_crate(self):
        if self._stopped() or not self.has_enough_shards:
            return None

        if not self.is_initialized:
            self.initialize()
            return None

        if self.failed_attempts >= self.max_retries:
            ui.err("failed %d times, stopping weapon crates" % self.max_retries)
            self.has_enough_shards = False
            return None

        if self.remaining_crates <= 0:
            ui.ok("bought all %s crates - module stopped" % format(self.total_crates, ","))
            self.has_enough_shards = False
            return None

        if random.random() < self.skip_probability:
            return None

        now = time.time()
        cooldown = random.randint(self.buy_cooldown_min, self.buy_cooldown_max)
        if now - self.last_buy_time < cooldown:
            return None

        result, reply = self.bot.replies.send_and_wait(
            self.bot.sender, owo_command("buy", args="100"), PRIORITY["weapons"], owo_command("buy", args="100"), lambda m: P.parse_weapon_buy(m) is not None,
            REPLY_TIMEOUT, comp="weapons")
        if not result.ok:
            if not result.stopped:
                self.failed_attempts += 1
                ui.warn("failed to send buy (%s)" % result.error)
            return None
        self.last_buy_time = now

        if reply is not None and P.parse_weapon_buy(reply) is not None:
            self.remaining_crates -= 1
            self.failed_attempts = 0
            self.last_ws_sent_time = 0
            ui.ok("bought a crate, %s left" % format(self.remaining_crates, ","))
        else:
            self.failed_attempts += 1
            ui.warn("failed to buy (attempt %d/%d)" % (self.failed_attempts, self.max_retries))
        return None

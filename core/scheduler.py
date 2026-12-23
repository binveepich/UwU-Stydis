"""Task scheduler: one `next_run` per task, one thread, one shared sleep schedule.

    sched = Scheduler(bot)
    sched.add_task(Task("pray", run_fn, enabled_fn=lambda: cfg.pray_enabled == "YES",
                        interval_fn=lambda: random.uniform(300, 420), first_delay=(300, 420), prio=3))
    sched.start(ready_time)

The scheduler thread picks the due task with the smallest `next_run` (ties: lower sender priority number first) and
runs it. A task's `run_fn` sends through `bot.sender` and reads replies through `bot.replies`; it may return a number
of seconds to override its interval. An exception is logged with its traceback and the task is retried in 60 s; the
scheduler itself never dies.

Sleep schedule (config `sleep.enabled` = YES): an active window, then a sleep window, both with random lengths from the config.
The first active window starts at READY. While sleeping no task runs; on wake every task's next_run is pushed back by
the real sleep length (+ 0-20 s random) so nothing fires all at once.
"""
import random
import threading
import time

from core.log import get_logger, cli, COUNTS
from web import bot_state                    # p08: the dashboard's shared state

log = get_logger("scheduler")
ui_sleep = cli("sleep")
ui_system = cli("system")

INF = float("inf")
RETRY_AFTER_ERROR = 60.0
WAKE_SPREAD = (0.0, 20.0)
DEEP_UNIT_SECONDS = 60.0      # one "minute" of deep_sleep.* in seconds (the tests use a shorter unit)


def _range(value, default):
    """[min, max] in minutes from the config, or the default unless it is two numbers with 0 < min <= max."""
    try:
        a, b = float(value[0]), float(value[1])
        if 0 < a <= b:
            return (a, b)
    except Exception:
        pass
    return default


def fmt_clock(ts):
    return time.strftime("%H:%M:%S", time.localtime(ts))


def fmt_clock_short(ts):
    """'19:23' (the `until ~` time of a sleep line)."""
    return time.strftime("%H:%M", time.localtime(ts))


def fmt_wait(seconds):
    """'52 min' for a break, '45 s' below one minute."""
    seconds = int(round(max(0.0, seconds)))
    return "%d min" % int(round(seconds / 60.0)) if seconds >= 60 else "%d s" % seconds


def sleep_line(seconds, until_ts, what="sleeping"):
    """p06: '💤 sleeping 52 min (until ~19:23)' - the wake-up time is computed, nobody has to add it up."""
    return "💤 %s %s (until ~%s)" % (what, fmt_wait(seconds), fmt_clock_short(until_ts))


def fmt_dur(seconds):
    """'4m35s', '1h02m', '12s'"""
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh%02dm" % (h, m)
    if m:
        return "%dm%02ds" % (m, s)
    return "%ds" % s


class Task:
    def __init__(self, name, run_fn, enabled_fn=None, interval_fn=None, first_delay=None, prio=5, ready_fn=None):
        self.name = name
        self.run_fn = run_fn
        self.enabled_fn = enabled_fn or (lambda: True)
        self.interval_fn = interval_fn          # () -> seconds until the next run, or None = wait for set_next()
        self.first_delay = first_delay          # seconds, range, callable returning seconds, or None
        self.prio = prio                        # sender priority, used to break ties
        self.ready_fn = ready_fn                # () -> bool; False: look again in 5 s
        self.next_run = INF
        self.runs = 0
        self.failures = 0
        self.last_run = None


class Scheduler:
    def __init__(self, bot):
        self.bot = bot
        self._tasks = {}
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._pause_reasons = set()
        self.thread = None
        self.running = False
        self._summary_done = False

        cfg = getattr(bot, "config", None)
        self.sleep_enabled = getattr(cfg, "sleep_enabled", "NO") == "YES"
        self.active_range = tuple(getattr(cfg, "sleep_work_seconds", (420, 1140)))
        self.break_range = tuple(getattr(cfg, "sleep_rest_seconds", (222, 999)))

        self.started_at = time.time()
        self.ready_time = None
        self.is_sleeping = False
        self.sleep_started = 0.0
        self.sleep_until = 0.0
        self.active_until = INF
        self._next_break = 0.0
        self.sleep_total = 0.0
        self.sleep_cycles = 0
        self.current_task = None
        # p04 deep sleep (config deep_sleep): a long work period, then a long sleep with the sender paused
        dcfg = getattr(cfg, "deep_sleep", None)
        dcfg = dcfg if isinstance(dcfg, dict) else {}
        self.deep_enabled = bool(dcfg.get("enabled", False))
        self.deep_work_range = _range(dcfg.get("work_minutes"), (60.0, 180.0))
        self.deep_sleep_range = _range(dcfg.get("sleep_minutes"), (50.0, 120.0))
        self.deep_max_cycles = max(0, int(dcfg.get("max_cycles", 0) or 0))
        self.deep_unit = DEEP_UNIT_SECONDS
        self.deep_work_started = 0.0
        self.deep_work_until = INF
        self.deep_sleep_until = 0.0
        self.in_deep_sleep = False
        self.deep_cycles = 0                    # complete work + sleep cycles

    # ---- tasks ------------------------------------------------------------------------
    def add_task(self, task):
        with self._lock:
            self._tasks[task.name] = task
        return task

    def task(self, name):
        return self._tasks.get(name)

    def tasks(self):
        with self._lock:
            return list(self._tasks.values())

    def set_next(self, name, when):
        """Absolute epoch time of the next run of a task."""
        with self._lock:
            t = self._tasks.get(name)
            if t is not None:
                t.next_run = float(when)

    def trigger(self, name, delay=0.0):
        self.set_next(name, time.time() + delay)

    # ---- stop / pause -----------------------------------------------------------------
    @property
    def stopping(self):
        return self._stop_event.is_set() or bool(getattr(self.bot, "should_stop", lambda: False)())

    @property
    def paused(self):
        with self._lock:
            return bool(self._pause_reasons)

    def sleep(self, seconds):
        """Interruptible wait for tasks. False when the scheduler is stopping."""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self.stopping:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._stop_event.wait(min(0.25, remaining))

    def pause(self, reason="pause"):
        """Blocks the scheduler AND the sender (nothing is sent while paused)."""
        with self._lock:
            self._pause_reasons.add(reason)
            reasons_snapshot = sorted(self._pause_reasons)
        bot_state.update("paused_reasons", reasons_snapshot)     # p08
        sender = getattr(self.bot, "sender", None)
        if sender is not None:
            sender.pause(reason)
        log.info("scheduler paused (%s)", reason)

    def resume(self, reason="pause"):
        with self._lock:
            present = reason in self._pause_reasons
            if present:
                self._pause_reasons.discard(reason)
            reasons_snapshot = sorted(self._pause_reasons)
        if present:
            bot_state.update("paused_reasons", reasons_snapshot)     # p08
            sender = getattr(self.bot, "sender", None)
            if sender is not None:
                sender.resume(reason)
            log.info("scheduler resumed (%s)", reason)

    def restart_staggered(self, first=(2.0, 6.0), step=(8.0, 15.0)):
        """After a long pause (no-reply pause): nothing may fire at once. Tasks that were scheduled restart one after
        the other, in the order of their old next_run, the first one after the normal first-task delay."""
        now = time.time()
        with self._lock:
            order = sorted((t for t in self._tasks.values() if t.next_run != INF), key=lambda t: (t.next_run, t.prio))
            at = now + random.uniform(*first)
            for t in order:
                t.next_run = at
                at += random.uniform(*step)

    def stop(self):
        if self._stop_event.is_set() and not self.running:
            return
        self.running = False
        self._stop_event.set()
        self._log_summary()

    def wait_stopped(self, timeout=5.0):
        """Wait briefly for the worker to exit before replacing the process."""
        if self.thread and self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout=timeout)
        return not self.thread or not self.thread.is_alive()

    # ---- start ------------------------------------------------------------------------
    def start(self, ready_time=None):
        """Start the worker thread. Call only after the gateway sent READY (see core.startup)."""
        if self.thread and self.thread.is_alive():
            log.warning("scheduler already running - start() ignored")
            return
        now = time.time()
        self.ready_time = ready_time or now
        self.started_at = now
        self._stop_event.clear()
        self.running = True
        self._summary_done = False
        bot_state.update("ready", True)               # p08: READY was seen, the farming starts
        with self._lock:
            for t in self._tasks.values():
                fd = t.first_delay
                if callable(fd):
                    t.next_run = now + float(fd())
                elif fd is None:
                    t.next_run = INF
                elif isinstance(fd, (int, float)):
                    t.next_run = self.ready_time + float(fd)
                else:
                    t.next_run = self.ready_time + random.uniform(fd[0], fd[1])
                t.next_run = max(t.next_run, now) if t.next_run != INF else INF
        self._plan_window(self.ready_time)
        self._plan_deep_work(self.ready_time)
        first = min((t.next_run for t in self.tasks() if t.next_run != INF), default=None)
        log.info("scheduler starting: %d tasks%s", len(self._tasks),
                 (", first task in %.1f s" % (first - now)) if first is not None else "")
        self.thread = threading.Thread(target=self._run, name="scheduler", daemon=True)
        self.thread.start()

    # ---- sleep schedule -----------------------------------------------------------------
    def _plan_window(self, start):
        if not self.sleep_enabled:
            self.active_until = INF
            self._next_break = 0.0
            return
        active = random.uniform(*self.active_range)
        brk = random.uniform(*self.break_range)
        self.active_until = start + active
        self._next_break = brk
        log.info("active until %s (%s); next sleep %s -> %s (%s)", fmt_clock(self.active_until), fmt_dur(active),
                 fmt_clock(self.active_until), fmt_clock(self.active_until + brk), fmt_dur(brk))

    def _do_sleep(self):
        dur = self._next_break
        started = time.time()
        until = started + dur
        self.is_sleeping = True
        self.sleep_started = started
        self.sleep_until = until
        bot_state.update_many(sleep_kind="sleep", sleep_until=until)     # p08
        log.info("sleeping %d s until %s", int(dur), fmt_clock(until))
        ui_sleep.sleep(sleep_line(dur, until))
        while time.time() < until:
            if self.stopping:
                break
            self._stop_event.wait(0.25)
        actual = time.time() - started
        self.is_sleeping = False
        bot_state.update_many(sleep_kind=None, sleep_until=0.0)          # p08
        self.sleep_total += actual
        if self.stopping:
            return
        self.sleep_cycles += 1
        with self._lock:
            for t in self._tasks.values():
                if t.next_run != INF:
                    t.next_run += actual + random.uniform(*WAKE_SPREAD)
        self._plan_window(time.time())
        ui_sleep.sleep("awake after %s, next sleep at %s" % (fmt_dur(actual), fmt_clock(self.active_until) if self.active_until != INF else "never"))

    # ---- deep sleep (p04) ------------------------------------------------------------------
    def _plan_deep_work(self, start):
        """Length of the next work period (deep_sleep.work_minutes, random); its timer starts now."""
        if not self.deep_enabled:
            self.deep_work_until = INF
            return
        work = random.uniform(*self.deep_work_range) * self.deep_unit
        self.deep_work_started = start
        self.deep_work_until = start + work
        log.info("deep sleep: work period %s (cycle %d%s), then a deep sleep", fmt_dur(work), self.deep_cycles + 1,
                 "/%d" % self.deep_max_cycles if self.deep_max_cycles else "")

    def _do_deep_sleep(self):
        """Pauses the scheduler AND the sender (nothing is sent). The gateway and its heartbeat keep running."""
        now = time.time()
        worked = now - self.deep_work_started
        dur = random.uniform(*self.deep_sleep_range) * self.deep_unit
        until = now + dur
        self.in_deep_sleep = True
        self.is_sleeping = True
        self.sleep_started = now
        self.sleep_until = until
        self.deep_sleep_until = until
        bot_state.update_many(sleep_kind="deep_sleep", sleep_until=until)     # p08
        self.pause("deep_sleep")
        log.info("deep sleep: working %s done, sleeping %s until %s", fmt_dur(worked), fmt_dur(dur), fmt_clock(until))
        ui_sleep.sleep(sleep_line(dur, until, "deep sleep"))
        while time.time() < until:
            if self.stopping:
                break
            self._stop_event.wait(0.25)
        actual = time.time() - now
        self.is_sleeping = False
        self.in_deep_sleep = False
        bot_state.update_many(sleep_kind=None, sleep_until=0.0)          # p08
        self.sleep_total += actual
        if self.stopping:
            return
        self.deep_cycles += 1
        if self.deep_max_cycles and self.deep_cycles >= self.deep_max_cycles:
            # the cycle is complete: the bot stops by itself (exit code 0), like autoStop
            log.info("deep sleep: %d complete cycle(s) done - stopping (deep_sleep.max_cycles)", self.deep_cycles)
            stop = getattr(self.bot, "request_stop", None)
            if callable(stop):
                stop("deep sleep: %d cycles done (max_cycles)" % self.deep_cycles, 0)
            else:
                self._stop_event.set()
            return
        self.resume("deep_sleep")
        with self._lock:
            for t in self._tasks.values():
                if t.next_run != INF:
                    t.next_run += actual + random.uniform(*WAKE_SPREAD)
        self._plan_window(time.time())
        log.info("deep sleep: resuming (%d complete cycle%s)", self.deep_cycles, "" if self.deep_cycles == 1 else "s")
        ui_sleep.sleep("deep sleep over, resuming")
        self._plan_deep_work(time.time())

    # ---- main loop -----------------------------------------------------------------
    def apply_config(self, cfg):
        """p13: the sleep schedule read again from the config (sleep.enabled, sleep.active_seconds, sleep.break_seconds).
        The new ranges are used when the next window is planned; switching the sleep on starts a window now, switching it
        off ends the plan. Called by main.apply_hot_settings after a save from the dashboard."""
        with self._lock:
            was = self.sleep_enabled
            self.sleep_enabled = getattr(cfg, "sleep_enabled", "NO") == "YES"
            self.active_range = tuple(getattr(cfg, "sleep_work_seconds", self.active_range))
            self.break_range = tuple(getattr(cfg, "sleep_rest_seconds", self.break_range))
        if not self.sleep_enabled:
            self.active_until = INF
            self._next_break = 0.0
        elif not was and self.running and not self.is_sleeping:
            self._plan_window(time.time())


    def _pick(self, now):
        """(task, wait_seconds). task is None when nothing is due."""
        best = None
        soonest = INF
        with self._lock:
            candidates = list(self._tasks.values())
        for t in candidates:
            if t.next_run == INF:
                continue
            try:
                if not t.enabled_fn():
                    continue
            except Exception:
                log.exception("enabled_fn of task %s failed", t.name)
                continue
            if t.next_run > now:
                soonest = min(soonest, t.next_run)
                continue
            try:
                if t.ready_fn is not None and not t.ready_fn():
                    t.next_run = now + 5.0
                    soonest = min(soonest, t.next_run)
                    continue
            except Exception:
                log.exception("ready_fn of task %s failed", t.name)
                t.next_run = now + RETRY_AFTER_ERROR
                continue
            if best is None or (t.next_run, t.prio) < (best.next_run, best.prio):
                best = t
        if best is not None:
            return best, 0.0
        return None, (soonest - now) if soonest != INF else 1.0

    def _run(self):
        while not self._stop_event.is_set():
            try:
                if self.stopping:
                    break
                if self.paused:
                    self._stop_event.wait(0.5)
                    continue
                now = time.time()
                if self.sleep_enabled and now >= self.active_until:
                    self._do_sleep()
                    continue
                if self.deep_enabled and now >= self.deep_work_until:
                    self._do_deep_sleep()
                    continue
                task, wait = self._pick(now)
                if task is None:
                    self._stop_event.wait(max(0.05, min(wait, 0.5)))
                    continue
                self._run_task(task)
            except Exception:
                log.exception("scheduler loop error")
                self._stop_event.wait(1.0)

    def _run_task(self, t):
        started = time.time()
        self.current_task = t.name
        override = None
        try:
            override = t.run_fn()
            t.failures = 0
        except Exception:
            t.failures += 1
            log.exception("task %s failed (retry in %d s)", t.name, int(RETRY_AFTER_ERROR))
            t.next_run = time.time() + RETRY_AFTER_ERROR
            t.runs += 1
            t.last_run = started
            self.current_task = None
            return
        finally:
            self.current_task = None
        t.runs += 1
        t.last_run = started
        if self.stopping:
            return
        if isinstance(override, (int, float)) and not isinstance(override, bool):
            t.next_run = time.time() + max(0.0, float(override))
            return
        interval = None
        if t.interval_fn is not None:
            try:
                interval = t.interval_fn()
            except Exception:
                log.exception("interval_fn of task %s failed", t.name)
                interval = RETRY_AFTER_ERROR
        if interval is None:
            # nothing scheduled by itself; set_next() may already have set a time while the task was running
            if t.next_run <= started:
                t.next_run = INF
        else:
            t.next_run = max(time.time(), started + float(interval))

    # ---- reporting -------------------------------------------------------------------
    def uptime(self):
        return time.time() - self.started_at

    def active_time(self):
        sleep = self.sleep_total + ((time.time() - self.sleep_started) if self.is_sleeping else 0.0)
        return max(0.0, self.uptime() - sleep)

    def sleep_time(self):
        return self.sleep_total + ((time.time() - self.sleep_started) if self.is_sleeping else 0.0)

    def status_line(self):
        sender = getattr(self.bot, "sender", None)
        state = getattr(self.bot, "state", None)
        counts = state.session_counts() if state is not None else {}
        parts = ["up %s" % fmt_dur(self.uptime())]
        for k in ("hunt", "battle", "pray"):
            parts.append("%s %d" % (k, counts.get(k, 0)))
        if self.deep_enabled and self.in_deep_sleep:
            parts.append("deep sleep %s left" % fmt_dur(self.deep_sleep_until - time.time()))
        elif self.deep_enabled and self.deep_work_until != INF:
            cyc = "cycle %d%s" % (self.deep_cycles + 1, "/%d" % self.deep_max_cycles if self.deep_max_cycles else "")
            parts.append("%s | work %s left" % (cyc, fmt_dur(self.deep_work_until - time.time())))
        if self.sleep_enabled and self.active_until != INF and not self.in_deep_sleep:
            parts.append("sleeping until %s" % fmt_clock(self.sleep_until) if self.is_sleeping
                         else "next sleep %s" % fmt_clock(self.active_until))
        gw = "?"
        try:
            gw = self.bot.gateway_state()
        except Exception:
            pass
        parts.append("gateway %s" % ("ok" if gw == "ready" else gw))
        if sender is not None and getattr(sender, "gated", False):
            matched, expected = sender.reply_stats()
            parts.append("replies %d/%d" % (matched, expected))
        cash = getattr(self.bot, "cowoncy", None)
        parts.append("cowoncy %s" % (format(cash, ",") if isinstance(cash, int) else "?"))
        if self.in_deep_sleep:
            pass                                   # the deep sleep text above says it
        elif self.paused or self.stopping:
            parts.append("PAUSED")
        elif sender is not None and sender.pending():
            parts.append("queue %d" % sender.pending())
        return " | ".join(parts)

    def summary_lines(self):
        state = getattr(self.bot, "state", None)
        counts = state.session_counts() if state is not None else {}
        cmds = " | ".join("%s %d" % (k, v) for k, v in sorted(counts.items())) or "none"
        return [
            ("runtime", fmt_dur(self.uptime())),
            ("active", fmt_dur(self.active_time())),
            ("sleep", "%s (%d cycles)" % (fmt_dur(self.sleep_time()), self.sleep_cycles)),
            ("commands", cmds),
            ("problems", "%d warnings, %d errors" % (COUNTS["warning"], COUNTS["error"])),
        ]

    def _log_summary(self):
        if self._summary_done:
            return
        self._summary_done = True
        try:
            # p06: the console gets the exit summary block from main.py (normal exits only); the file always gets this line
            log.info("SESSION SUMMARY | " + " | ".join("%s %s" % (k, v) for k, v in self.summary_lines()))
        except Exception:
            log.exception("could not write the session summary")

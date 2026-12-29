import sys
import time
import logging
import threading
import discum
from utils.helpers import UI
from core.log import get_logger, cli
from core.startup import StartupGate
from core.client_profile import PROFILE, DEFAULT_BUILD_NUMBER
from core.transport import Sender, NO_REPLY_AUTO_RESUME_SECONDS, NO_REPLY_LIMIT, NO_REPLY_WAIT_SECONDS
from core.channels import ChannelWatch, account_user_id
from core import owo_parsers
from core.replies import ReplyWaiter
from core import app_link
from core import webhook as _webhook   # p12
from web import bot_state          # p08: the dashboard's shared state (no Flask in there)

_log = get_logger("bot")
ui_system = cli("system")


def build_number_fallback(state, config=None):
    """Build number used when the scrape fails: the last scraped one (data/state.json), else DEFAULT_BUILD_NUMBER
    (core/client_profile.py). The old settings.json key was removed in p09; `config` is unused."""
    saved = state.saved_build_number() if state is not None else None
    return saved or DEFAULT_BUILD_NUMBER


def _fmt_seconds(value):
    """550.0 -> "550", 2.5 -> "2.5" (log lines only)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return ("%d" % number) if number.is_integer() else ("%g" % number)


LOW_COWONCY_BALANCE = 100            # p11: a balance below this is logged once as WARN "cash low cowoncy"


WEBHOOK_LOW_COWONCY = 1000          # p12: the webhook low_cowoncy below this balance (at most every 30 min)


class OwOBot:
    # p11: class-level defaults, so a bot object built without __init__ (the tests) has them too
    cowoncy_initial = None
    _cowoncy_low_logged = False

    def __init__(self, config, start_time=None, state=None):
        self.modules = []
        self.config = config
        self.state = state
        self.start_time = start_time if start_time else time.time()
        self.scheduler = None
        self.events = None
        self.hunts = None        # HuntModule (its last_hunt reply is read by the gem logic)
        self.gems = None
        self.weapons = None
        self.boss = None         # p04: BossModule (guild boss button)
        self.cash = None         # p04: CashModule (`owo cash`)
        # READY / scheduler start coordination (threading based, usable from gateway threads)
        self.gate = StartupGate()
        self._ready_event = self.gate.ready_event
        # Shared kill switch checked by the gateway and every sending path.
        self.stop_event = threading.Event()
        self.stop_finished = threading.Event()   # stop() is done, the state is saved
        self.user = None  # {'id','username'} stored by the READY handler
        self.gateway_thread = None
        self.gateway_crashed = False
        self.stop_reason = None  # set when the bot stops by itself (autoStop, HTTP 401 ...)
        self.exit_code = None
        self.running = False
        self.ui = UI()

        # fallback build number: the last scraped one (data/state.json), else DEFAULT_BUILD_NUMBER
        fallback = build_number_fallback(state, config)

        # PATCH p01: one fixed, self-consistent client profile (was a random choice of 3 old user agents)
        self.discord_bot = discum.Client(
            token=config.token,
            log=False,
            user_agent=PROFILE["user_agent"],
            profile=PROFILE,
            build_num_fallback=fallback,
            build_num_callback=(state.save_build_number if state is not None else None),  # PATCH p02
        )

        gateway = self.discord_bot.gateway

        # p02: the two watched channels, the one sender, the reply waiter
        # p04: the DM channel comes from data/dm_channels.json (per account), then READY; no settings key
        self.watch = ChannelWatch(config.channel, config.OwOID, user_id=account_user_id(config))
        self.watch.install(gateway)
        self.sender = Sender(
            self.discord_bot, config.channel,
            should_stop=self.should_stop,
            command_cooldowns=config.command_cooldowns,
            timing_state=state,
            on_fatal=self.request_stop,
        )
        self.sender.on_sent = self._on_sent
        self.sender.on_settled = self._on_settled
        self.replies = ReplyWaiter(
            config.OwOID, self.watch, client=self.discord_bot, default_channel=config.channel,
            should_stop=self.should_stop, sent_ids=self.sender.sent_ids,
        )
        self.replies.attach(gateway)

        # p03: strict reply gate - the Sender waits for OwO's reply to every command before it sends the next one
        self.cowoncy_initial = None          # p11: the first balance of `owo cash` = the start of the run
        self.cowoncy = None                  # balance, only when a reply showed it
        self.no_reply_pauses = 0             # how many times the no-reply pause happened in this run
        self._no_reply_lock = threading.Lock()
        self._no_reply_paused = False
        self._no_reply_resume = threading.Event()
        self.sender.attach_replies(
            self.replies,
            timeout=config.reply_timeout_seconds,      # p11: settings.json reply_timeout_seconds (default 10)
            no_reply_wait=NO_REPLY_WAIT_SECONDS,
            unanswered_limit=NO_REPLY_LIMIT,
            on_no_reply=self._on_no_reply,
        )
        self.sender.on_reply_timeout = self._on_reply_timeout     # p11: bot_state reply_timeouts

        # p05: multi-provider captcha subsystem (config/captcha.json)
        self.captcha_resolver = None
        self.captcha_cfg = None
        self.captcha_providers = []
        self.captcha_flag = None
        self._captcha_since = None
        self._captcha_lock = threading.Lock()
        self.farming_paused = False
        self._captcha_episode_in_progress = False
        self._owo_session_manager = None
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._init_captcha()

        self._is_ready = False

    def log(self, level: str, msg: str):
        # forwards to the logging module (was a no-op)
        lvl = logging.getLevelName(str(level).upper())
        _log.log(lvl if isinstance(lvl, int) else logging.INFO, "%s", msg)

    # ---- no-reply pause (p03) -----------------------------------------------------------
    def _on_no_reply(self, count):
        """`NO_REPLY_LIMIT` commands in a row got no reply from OwO: pause everything until the owner resumes."""
        self._pause_for_owner("no_reply", "OwO did not answer %d commands in a row - paused. "
                              "Check the channel in Discord, then press Enter to resume." % count)

    def _pause_for_owner(self, why, message):
        """Pause everything, say why, and wait for the owner to resume. `why` ("no_reply" / "rules") is for the app."""
        with self._no_reply_lock:
            if self._no_reply_paused or self.should_stop():
                return
            self._no_reply_paused = True
            self.no_reply_pauses += 1
        bot_state.update("owner_pause", why)
        self.sender.pause_rejecting("no_reply")
        if self.scheduler is not None:
            self.scheduler.pause("no_reply")
        ui_system.err(message)
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass
        self._no_reply_resume.clear()
        seconds = float(NO_REPLY_AUTO_RESUME_SECONDS or 0)
        auto = seconds > 0 and self.no_reply_pauses == 1
        if seconds > 0 and not auto:
            _log.info("no-reply pause #%d: automatic resume is only used for the first pause of a run", self.no_reply_pauses)
        threading.Thread(target=self._no_reply_watch, args=(seconds if auto else 0.0,),
                         name="no-reply-resume", daemon=True).start()

    def _no_reply_watch(self, auto_seconds):
        """Waits for Enter (when the console is interactive) or for the automatic resume time."""
        if sys.stdin is not None and getattr(sys.stdin, "isatty", lambda: False)():
            threading.Thread(target=self._read_enter, name="enter-reader", daemon=True).start()
        deadline = time.monotonic() + auto_seconds if auto_seconds > 0 else None
        while not self.should_stop():
            if self._no_reply_resume.wait(0.5):
                break
            if deadline is not None and time.monotonic() >= deadline:
                _log.info("no-reply pause: resuming by itself after %.0f min", auto_seconds / 60.0)
                break
        else:
            return
        self.resume_after_no_reply()

    def _read_enter(self):
        try:
            line = sys.stdin.readline()
        except Exception:
            return
        if line == "":
            return                    # end of input (no real console): that is not "Enter"
        self._no_reply_resume.set()

    def resume_after_no_reply(self):
        """Nothing is sent at once: the counter restarts and the tasks restart one after the other."""
        with self._no_reply_lock:
            if not self._no_reply_paused:
                return False
            if self.should_stop():
                return False
            self._no_reply_paused = False
        self._no_reply_resume.set()       # ends the thread of this pause when the resume came from the app
        self.sender.reset_unanswered()
        self.sender.resume("no_reply")
        if self.scheduler is not None:
            self.scheduler.restart_staggered()
            self.scheduler.resume("no_reply")
        ui_system.info("resumed - the tasks restart one after the other")
        return True

    def _on_reply_timeout(self, count):
        """p11: one more command got no reply within reply_timeout_seconds (the WARN line is written by the Sender)."""
        bot_state.update("reply_timeouts", int(count))

    def note_cowoncy(self, balance=None, earned=None, spent=None):
        """The cowoncy balance of this run: the one copy (the status line, the dashboard and the exit summary read it).
        balance: the real number of `owo cash`. The first one is the start balance (cowoncy_initial); later ones replace
        the estimate. earned: an amount a reply added (daily, sell). spent: an estimate of a cost (5 per hunt)."""
        if balance is not None:
            self.cowoncy = int(balance)
            if self.cowoncy_initial is None:
                self.cowoncy_initial = self.cowoncy
        elif self.cowoncy is not None:
            if earned is not None:
                self.cowoncy += int(earned)
            if spent is not None:
                self.cowoncy = max(0, self.cowoncy - int(spent))
        self._push_cowoncy()

    def _push_cowoncy(self):
        """p11: balance, start balance and their difference go to bot_state. A balance below LOW_COWONCY_BALANCE is logged
        once (WARN cash low cowoncy); the next line comes only after the balance rose above the limit again."""
        cur, start = self.cowoncy, self.cowoncy_initial
        delta = (cur - start) if (cur is not None and start is not None) else None
        low = cur is not None and cur < LOW_COWONCY_BALANCE
        bot_state.update_many(cowoncy=cur, cowoncy_initial=start, cowoncy_delta=delta, cowoncy_low=low)   # p08 / p11
        if cur is not None and cur < WEBHOOK_LOW_COWONCY:     # p12: webhook, at most every 30 min (core/webhook.py)
            _webhook.send_event(*_webhook.low_cowoncy_message(cur, start, delta))
        if low and not self._cowoncy_low_logged:
            self._cowoncy_low_logged = True
            cli("cash").warn("low cowoncy: %s" % format(cur, ","))
        elif not low:
            self._cowoncy_low_logged = False

    def _on_settled(self, ticket, result):
        if result.reply is not None and owo_parsers.parse_rules_notice(result.reply):
            # accepting rules is the owner's decision: the bot never presses that button
            self._pause_for_owner("rules", "OwO wants you to accept its rules first - paused. Open the channel in Discord, read the "
                                  "rules and press \"I accept the OwO Bot Rules\", then press Enter to resume.")
        bot_state.update("command_timing", {
            "kind": ticket.kind,
            "queue_seconds": round(result.queue_wait, 2),
            "request_seconds": round(result.request_seconds, 2),
            "retry_seconds": round(result.retry_seconds, 2),
            "reply_seconds": round(result.reply_wait, 2),
            "attempts": result.attempts,
        })

    def _on_sent(self, ticket, result):
        if self.state is not None:
            self.state.count(ticket.kind)
            bot_state.set_counts(self.state.session_counts())   # p08: hunts / battles / prays / gems inv + use

    @property
    def total_commands(self):
        return sum(v for k, v in self.sender.counts.items() if k != "text")

    @property
    def total_texts(self):
        return self.sender.counts.get("text", 0)

    def _init_captcha(self):
        """Load config/captcha.json, build the enabled providers, then PROBE them once."""
        self.captcha_cfg = None
        self.captcha_providers = []
        self.captcha_probe_results = {}
        abort_reason = None
        try:
            from utils.captcha_solver.config_loader import ConfigError, load_captcha_config
            from utils.captcha_solver.failover import (
                CaptchaConfigError, apply_startup_probe, build_providers,
                probe_startup_providers,
            )

            cfg = load_captcha_config()
            self.captcha_cfg = cfg
            if not cfg.enabled:
                _log.warning("[captcha] disabled in config/captcha.json")
                return
            self.captcha_providers = build_providers(cfg)
            if not self.captcha_providers:
                _log.error("[captcha] no provider enabled - captcha solving disabled")
                return

            kept = []
            for provider, usable, detail in probe_startup_providers(self.captcha_providers):
                keep, level, message = apply_startup_probe(provider.name, usable, detail)
                self.captcha_probe_results[provider.name] = (usable, detail)
                {"info": _log.info, "warning": _log.warning, "error": _log.error}.get(
                    level, _log.info)(message)
                if keep:
                    kept.append(provider)
            if len(kept) != len(self.captcha_providers):
                self.captcha_providers = kept
            if not kept:
                abort_reason = ("no captcha provider usable after the startup probe (all were "
                                "dropped: auth failure or balance below threshold)")
                _log.error("[captcha] %s", abort_reason)
            else:
                _log.info("[captcha] ready: providers=%s deadline=%s verify_url=%s",
                          ",".join(p.name for p in self.captcha_providers),
                          _fmt_seconds(cfg.deadline_seconds), cfg.verify.url)
        except ConfigError as exc:
            _log.error("[captcha] config invalid: %s", exc)
        except Exception:
            _log.exception("[captcha] initialization failed")
        if abort_reason:
            raise CaptchaConfigError(abort_reason)

    @property
    def token(self) -> str:
        """The Discord user token (the captcha session authenticates with it; never logged)."""
        return getattr(self.config, "token", None) or ""

    @property
    def user_id(self) -> str:
        """Discord account id: from READY, else decoded from the token (captcha session cache key)."""
        user = self.user if isinstance(self.user, dict) else {}
        return str(user.get("id") or account_user_id(self.config) or "")

    @property
    def token(self) -> str:
        """The Discord user token. Never logged."""
        return getattr(self.config, "token", None) or ""

    @property
    def user_id(self) -> str:
        """Discord account id: from READY, else decoded from the token (captcha session cache key)."""
        user = self.user if isinstance(self.user, dict) else {}
        return str(user.get("id") or account_user_id(self.config) or "")

    def refresh_identity(self):
        """Names OwO may show for this account (username, display name, server nick) for the reply matching."""
        try:
            sess = self.discord_bot.gateway.session
            user = getattr(sess, "user", {}) or {}
            names = {user.get("username"), user.get("global_name"), user.get("display_name")}
            gid = getattr(self.config, "guildID", None)
            guild = (getattr(sess, "guilds", None) or {}).get(gid) if gid else None
            if isinstance(guild, dict):
                nick = (guild.get("my_data") or {}).get("nick")
                names.add(nick)
            self.replies.set_identity(user.get("id"), names)
            _log.debug("reply matching names: %d name(s) known", len([n for n in names if n]))
        except Exception:
            _log.exception("could not read this account's names")

    def wait_for_ready(self, timeout=30):
        return self._ready_event.wait(timeout)

    # ---- READY / scheduler coordination -------------------------------------------------
    def on_ready_event(self, user=None):
        """Called by the READY handler (every READY, also after a reconnect with a new session).
        Returns True only for the first READY."""
        if isinstance(user, dict) and user:
            self.user = {'id': user.get('id'), 'username': user.get('username', 'Unknown'),
                         'global_name': user.get('global_name')}
            self.replies.set_identity(user.get('id'), {user.get('username'), user.get('global_name'), user.get('display_name')})
        self._is_ready = True
        return self.gate.mark_ready()

    def start_scheduler_once(self, ready_time=None):
        """Start the scheduler after READY; a second call / second READY never starts another one."""
        return self.gate.start_scheduler_once(lambda: self.scheduler.start(ready_time))

    def gateway_state(self):
        try:
            return self.discord_bot.gateway.state
        except Exception:
            return "unknown"

    def start(self):
        """Run the gateway in the calling thread (blocks until it is closed or fails fatally)."""
        self.stop_event.clear()
        self.running = True
        try:
            self.discord_bot.gateway.run(auto_reconnect=True)
        except Exception:
            self.gateway_crashed = True
            _log.exception("gateway crashed")

    def start_gateway_thread(self):
        """Start the gateway first, in its own thread, so main can wait for READY."""
        self.gateway_thread = threading.Thread(target=self.start, name="gateway-main", daemon=True)
        self.gateway_thread.start()
        return self.gateway_thread

    def stop(self):
        self.stop_event.set()
        self.running = False
        self.config.stopped = True
        bot_state.update_many(stopped=True, stopped_at=time.time())    # p08

        if self.scheduler:
            try:
                self.scheduler.stop()
            except Exception:
                _log.exception("scheduler.stop() failed")

        try:
            self.sender.stop()
        except Exception:
            _log.exception("sender.stop() failed")

        # before the gateway: with a dead network its close waits for seconds, and main does not wait forever
        if self.state is not None:
            try:
                self.state.save()
            except Exception:
                _log.exception("state.save() failed")

        try:
            self.discord_bot.gateway.close()
        except Exception:
            _log.exception("gateway.close() failed")

        _log.info("Bot stopped | total commands=%s total texts=%s | status IDLE", self.total_commands, self.total_texts)
        self.stop_finished.set()

    def has_captcha_resolver(self) -> bool:
        """True when the multi-provider captcha subsystem has at least one usable provider."""
        cfg = getattr(self, "captcha_cfg", None)
        return bool(cfg and cfg.enabled and getattr(self, "captcha_providers", None))

    def request_stop(self, reason, exit_code=None):
        """Stop the bot for a reason that is not Ctrl+C (HTTP 401 from the sender, autoStop...). Main exits afterwards."""
        if self.stop_reason is None:
            self.stop_reason = reason
            self.exit_code = exit_code if exit_code is not None else (2 if "401" in str(reason) else 1)
            _log.error("stopping: %s", reason) if exit_code != 0 else _log.info("stopping: %s", reason)
        self.stop()

    # ---- captcha pause / resume (reversible: stop_event is NOT set) --------------------
    def pause(self, reason="captcha"):
        """Block outgoing dispatch synchronously without killing the bot.

        Both dispatch paths are held: the Sender thread refuses to send while a pause reason is
        set, and the Scheduler stops picking tasks. ``_resume_event`` is cleared so a caller can
        block on ``wait_until_resumed()``. The gateway connection and its heartbeat keep running
        """
        self.farming_paused = True
        if str(reason).startswith("captcha"):
            bot_state.update("captcha_last_event", {"event": "detected", "at": time.time()})    # p08
        self._resume_event.clear()
        sender = getattr(self, "sender", None)
        if sender is not None:
            sender.pause(reason)
        if self.scheduler is not None:
            self.scheduler.pause(reason)
        _log.info("farming paused (%s)", reason)

    def resume(self, reason="captcha"):
        """Undo `pause()`: farming continues (scheduler + sender resume together)."""
        self.farming_paused = False
        if str(reason).startswith("captcha"):
            bot_state.update("captcha_last_event", {"event": "resolved", "at": time.time()})    # p08
        if self.scheduler is not None:
            self.scheduler.resume(reason)
        sender = getattr(self, "sender", None)
        if sender is not None:
            sender.resume(reason)
        self._resume_event.set()
        _log.info("farming resumed (%s)", reason)

    def wait_until_resumed(self, timeout=None) -> bool:
        """Block until `resume()` is called. False on timeout.

        Dispatch is already blocked by `pause()`; this is for callers (and tests) that need to
        wait for the pause to end synchronously.
        """
        return self._resume_event.wait(timeout)

    def apply_captcha_stop_policy(self, reason="failed"):
        """Q-STOP-POLICY=b: pause, set the sticky flag, never auto-retry.

        Idempotent: a second call for the same reason changes nothing and logs nothing.
        Returns True when the policy was applied by this call.
        """
        reason = str(reason or "failed")
        lock = getattr(self, "_captcha_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            if getattr(self, "captcha_flag", None) == reason:
                return False
            self.captcha_flag = reason
            self._captcha_since = time.monotonic()
            if getattr(self, "events", None) is not None:
                self.events.captcha_detected = True
            try:
                self.pause("captcha_" + reason)
                sender = getattr(self, "sender", None)
                if hasattr(sender, "pause_rejecting"):
                    sender.pause_rejecting("captcha_" + reason)
            except Exception:
                _log.exception("[captcha_episode] pause failed while applying the stop policy")
        finally:
            if lock is not None:
                lock.release()
        _log.error("[captcha_episode] stop policy applied (reason=%s): farming stays paused, "
                   "no automatic retry -- resolve it manually and resume", reason)
        return True

    def clear_captcha_flag(self):
        """Clear the sticky flag (confirmed success only)."""
        if getattr(self, "captcha_flag", None) is None:
            return False
        self.captcha_flag = None
        _log.info("[captcha_episode] sticky flag cleared")
        return True

    def report_captcha_failure(self, result=None, reason=None):
        """Announce an unsuccessful captcha episode (farming stays paused)."""
        status = getattr(result, "status", None)
        status_value = getattr(status, "value", status) or "unknown"
        detail = reason or getattr(result, "reason", None) or "unknown"
        _log.error("[captcha] NOT SOLVED status=%s reason=%s", status_value, detail)
        bot_state.update("captcha_last_event", {"event": "failed", "at": time.time()})
        ui_system.err("[captcha] not solved (%s: %s) - farming stays paused"
                      % (status_value, detail))

    def notify_human_required(self, result=None, reason=None):
        """The owner has to finish the captcha by hand: beep + a console line."""
        status = getattr(result, "status", None)
        status_value = getattr(status, "value", status) or "unknown"
        detail = reason or getattr(result, "reason", None) or "unknown"
        _log.error("[captcha] human required (status=%s reason=%s)", status_value, detail)
        ui_system.err("[captcha] HUMAN REQUIRED (%s: %s) - finish it in Discord, then restart"
                      % (status_value, detail))
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass

    def resume_after_captcha(self):
        """The person solved the captcha: OwO confirmed it, or they said so in the app. Nothing is sent at once. False when
        no captcha is waiting."""
        with self._captcha_lock:
            flag = self.captcha_flag
            if flag is None or self.should_stop():
                return False
            self.captcha_flag = None
            if self.events is not None:
                self.events.captcha_detected = False      # the next warning counts as a new one
            self.sender.reset_unanswered()
            if self.scheduler is not None:
                self.scheduler.restart_staggered()
            self.resume("captcha_" + flag)
            elapsed = time.monotonic() - self._captcha_since
            app_link.send(captcha=False)
        ui_system.info("captcha solved - the tasks restart one after the other")
        threading.Thread(target=_webhook.notify_captcha, args=(self, "captcha_resolved", elapsed),
                         name="captcha-webhook", daemon=True).start()
        return True
    def is_captcha_mode(self) -> bool:
        return bool(self.events and (getattr(self.events, "_is_solving", False) or self.events.captcha_detected))

    def should_stop(self) -> bool:
        return self.stop_event.is_set() or self.config.stopped

    def emergency_pause(self, wait_for_scheduler=False):
        """Atomically prevent any new outgoing action before doing cleanup.
        Same contract as before (stop_event / config.stopped / running flags + scheduler stop); p02 adds the
        pause("captcha") of the scheduler and the sender, so even a task that is mid-send cannot send."""
        self.stop_event.set()
        self.config.stopped = True
        self.running = False

        sender = getattr(self, "sender", None)
        if sender is not None:
            sender.pause("captcha")

        if self.scheduler:
            self.scheduler.pause("captcha")
            self.scheduler.stop()
            if wait_for_scheduler:
                self.scheduler.wait_stopped(timeout=5.0)

    def at(self):
        """Wall-clock time (was the uptime, which looked like a clock)."""
        return time.strftime("%H:%M:%S")

    def get_user_info(self):
        try:
            user = getattr(self.discord_bot.gateway.session, "user", {})
            if not isinstance(user, dict):
                user = {}
            return {
                'username': user.get('username', 'Unknown'),
                'discriminator': user.get('discriminator', '0000'),
                'id': user.get('id', 'Unknown')
            }
        except Exception:
            _log.exception("get_user_info failed")
            return None

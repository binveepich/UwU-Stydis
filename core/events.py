import asyncio
import time
import os
import random
import threading
import ctypes
import ctypes.wintypes  # used by _trigger_alert (window centering)
from utils.helpers import UI
from utils.constants import BotConstants
from core.log import get_logger, cli
from core import app_link
from core import webhook as _webhook   # p05b
from core.replies import components_text

log = get_logger("events")
ui_gateway = cli("gateway")


class EventHandler:
    _solving_lock = False
    _is_solving = False
    _captcha_loop = None
    _captcha_thread = None

    def __init__(self, bot):
        self.bot = bot
        self.ui = UI()
        self.is_ready = False
        self.captcha_detected = False
        self._solve_task = None
        self._is_solving = False
        self._captcha_loop = None
        self._captcha_thread = None
        self._dm_watch_task = None
        self._user_confirmed_exit = False
        self._solving_lock = False
        self._last_message_id = None
        self._current_user_id = None
        self._settings_displayed = False
        self._missing_gem_hooks = set()

    def connect(self):
        @self.bot.discord_bot.gateway.command
        def on_ready(resp):
            # every READY (also after a reconnect with a new session) and RESUMED is handled here
            if resp.event.ready:
                self._on_ready_dispatch(resp)
            elif resp.raw.get('t') == 'RESUMED':
                self._on_resumed()

        @self.bot.discord_bot.gateway.command
        def security(resp):
            self._security(resp)

    def display_settings(self):
        """Log the basic account information (was a boxed console banner)."""
        try:
            if self._settings_displayed:
                return

            session_user = getattr(self.bot.discord_bot.gateway.session, "user", {})

            if not isinstance(session_user, dict) or not session_user:
                log.warning("cannot retrieve user information from the session")
                return

            modules = self.enabled_modules()

            log.info("account %s#%s (id %s) | channel %s | guild %s | version %s | modules %s",
                     session_user.get('username', 'Unknown'),
                     session_user.get('discriminator', '0000'),
                     session_user.get('id', 'Unknown'),
                     self.bot.config.channel,
                     getattr(self.bot.config, 'guildID', None) or 'unknown',
                     BotConstants.VERSION, ", ".join(modules))

            self._settings_displayed = True

        except Exception:
            log.exception("failed to display settings")

    def show_info(self):
        """Fallback kept for compatibility: same information as display_settings()."""
        self.display_settings()

    def enabled_modules(self):
        """Names of the features that are switched on in settings.json (hunt/battle always)."""
        cfg = self.bot.config
        mods = ["Hunt"]
        if cfg.gems_enabled == "YES":
            mods.append("Gems")
        if cfg.weapons_enabled == "YES":
            mods.append("Weapons")
        if cfg.pray_enabled == "YES":
            mods.append(cfg.pray_action.title())
        if cfg.chat_exp_enabled == "YES":
            mods.append("Exp")
        if cfg.daily == "YES":
            mods.append("Daily")
        if isinstance(cfg.sell, dict) and cfg.sell.get('enable') == "YES":
            mods.append("Sell")
        return mods

    def verify_channel(self):
        """Is the configured channel visible to this account?
        Returns (status, detail) with status 'ok' | 'NOT FOUND' | 'unverified'.
        READY/GUILD_CREATE data is checked first, then one REST call (READY may not carry channel lists)."""
        chan = str(self.bot.config.channel)
        try:
            session = self.bot.discord_bot.gateway.session
            for gid, guild in (session.guilds or {}).items():
                if isinstance(guild, dict) and chan in (guild.get('channels') or {}):
                    self.bot.config.guildID = gid
                    return "ok", "found in gateway data"
            if chan in (session.settings_ready.get('private_channels') or {}):
                self.bot.config.guildID = None
                return "ok", "found in DM list"
        except Exception:
            log.exception("channel lookup in gateway data failed")

        try:
            resp = self.bot.discord_bot.getChannel(chan)
        except Exception:
            log.exception("channel lookup via REST failed")
            return "unverified", "REST call raised"
        if resp is None:
            return "unverified", "no response (network)"
        if resp.status_code == 200:
            try:
                data = resp.json()
                self.bot.config.guildID = data.get('guild_id') if isinstance(data, dict) else None
            except Exception:
                self.bot.config.guildID = None
            return "ok", "found via REST"
        if resp.status_code in (401, 403, 404):
            return "NOT FOUND", "HTTP %s" % resp.status_code
        return "unverified", "HTTP %s" % resp.status_code

    def _on_ready_dispatch(self, resp):
        """READY handler: stores the user, releases main (start-up gate) and logs reconnects."""
        gateway = self.bot.discord_bot.gateway
        session_user = getattr(gateway.session, "user", {})
        first = self.bot.on_ready_event(session_user if isinstance(session_user, dict) else None)
        if first:
            self.is_ready = True
            self._on_ready(resp)
        else:
            gap = getattr(gateway, 'last_reconnect_gap', None)
            ui_gateway.info("reconnected after %s s (new session, scheduler keeps running)"
                            % ("%.1f" % gap if gap is not None else "?"))

    def _on_resumed(self):
        gap = getattr(self.bot.discord_bot.gateway, 'last_reconnect_gap', None)
        ui_gateway.info("reconnected after %s s (session resumed)" % ("%.1f" % gap if gap is not None else "?"))

    def _on_ready(self, resp):
        """Handle the first READY (no network calls here: they would block an event thread)."""
        try:
            self.bot.config.guildID = None

            # DM info
            try:
                self.bot.config.dmsID = None
                dm_ids = getattr(self.bot.discord_bot.gateway.session, "DMIDs", [])
                dms = getattr(self.bot.discord_bot.gateway.session, "DMs", {})
                for dm_id in dm_ids:
                    dm_data = dms.get(dm_id, {})
                    recipients = dm_data.get('recipients', {})
                    if self.bot.config.OwOID in recipients:
                        self.bot.config.dmsID = dm_id
                        break
            except Exception:
                log.exception("could not look up the DM channel with OwO")

            self.display_settings()
            log.info("bot is ready; press Ctrl+C to stop")

        except Exception:
            log.exception("error in _on_ready")

    def _security(self, resp):
        try:
            if not resp.event.message:
                return

            m = resp.parsed.auto()
            if not isinstance(m, dict):
                return

            # Deduplicate the same gateway message, never discard a different
            # security warning merely because it arrived within one second.
            message_id = m.get('id')
            if message_id and message_id == self._last_message_id:
                return
            self._last_message_id = message_id

            if self.captcha_detected and self._is_verified_notice(m):
                self.bot.resume_after_captcha()
                return

            result = self._issue_checker(m)
            if result == "captcha" and not self.captcha_detected and not self._solving_lock:
                self.captcha_detected = True
                log.warning("CAPTCHA/BAN message from OwO detected - pausing farming for the in-process solve")
                self.bot.pause("captcha_detected")
                app_link.send(captcha=True)
                threading.Thread(target=self._run_captcha_thread, name="captcha-handle", daemon=True).start()
                return

            if self.bot.gems and self.bot.config.gems_enabled == "YES":
                content = m.get('content', '')
                author = m.get('author', {})
                author_id = author.get('id')

                if author_id == self.bot.config.OwOID and content:
                    if 'hunt is empowered by' in content.lower():
                        self._call_gem_hook('check_and_use_gems_from_hunt', content)

                    if 'already have an active' in content.lower() or 'you do not own this gem' in content.lower():
                        self._call_gem_hook('handle_use_response', content)

        except Exception:
            log.exception("security hook failed")

    def _call_gem_hook(self, name, content):
        # S5: GemModule has no such methods; warn once instead of raising on every OwO message
        hook = getattr(self.bot.gems, name, None)
        if hook is None:
            if name not in self._missing_gem_hooks:
                self._missing_gem_hooks.add(name)
                log.warning("GemModule.%s does not exist (audit S5) - gem hook skipped", name)
            return
        hook(content)

    # ---- captcha episode (p05/p06: in-process, one at a time) ---------------------------
    def _run_captcha_thread(self):
        """Thread target of the captcha hand-off: never lets an exception escape the thread."""
        try:
            self._handle_captcha()
        except Exception:
            log.exception("[captcha] episode thread crashed")

    def _handle_captcha(self):
        """Run ONE in-process captcha episode (no os.execv, no subprocess hand-off)."""
        bot = self.bot
        if getattr(bot, "_captcha_episode_in_progress", False):
            log.info("[captcha] episode already in progress, ignoring")
            return

        bot._captcha_episode_in_progress = True
        self._solving_lock = True
        self._is_solving = True
        try:
            self._trigger_alert()

            if not self._captcha_available():
                log.error("[captcha] no provider enabled - captcha solving disabled")
                self._apply_captcha_stop_policy("operator_required")
                self._captcha_notify("captcha_detected")
                self._operator_action_required()
                return

            loop = self._ensure_captcha_loop()
            future = asyncio.run_coroutine_threadsafe(self._captcha_episode(), loop)
            self._await_episode(future)
        except Exception:
            log.exception("[captcha] episode crashed")
        finally:
            bot._captcha_episode_in_progress = False
            self._finish_captcha_episode()

    def _await_episode(self, future, poll_seconds=5.0):
        """Block until the solve phase finishes, but never forever if the loop thread died."""
        while True:
            try:
                future.result(timeout=poll_seconds)
                return
            except TimeoutError:
                if future.done():
                    raise
                thread = self._captcha_thread
                if thread is None or not thread.is_alive():
                    log.error("[captcha] captcha loop died during the episode")
                    return

    def _captcha_available(self) -> bool:
        check = getattr(self.bot, "has_captcha_resolver", None)
        if callable(check):
            try:
                return bool(check())
            except Exception:
                log.exception("[captcha] has_captcha_resolver() failed")
                return True
        return True

    def _operator_action_required(self):
        log.error("[captcha] operator_action_required: check config/captcha.json providers, "
                  "then restart")

    def _ensure_captcha_loop(self):
        """Start (once) the dedicated asyncio loop the captcha subsystem runs on."""
        loop = self._captcha_loop
        thread = self._captcha_thread
        if loop is not None and not loop.is_closed() and thread is not None and thread.is_alive():
            return loop
        loop = asyncio.new_event_loop()
        self._captcha_loop = loop
        self._captcha_thread = threading.Thread(target=self._captcha_loop_main, args=(loop,),
                                                name="captcha-loop", daemon=True)
        self._captcha_thread.start()
        return loop

    def _captcha_loop_main(self, loop):
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        except Exception:
            log.exception("[captcha] captcha loop crashed")

    async def _captcha_episode(self):
        from utils.captcha_solver.base import CaptchaStatus
        from utils.captcha_solver.config_loader import ConfigError, load_captcha_config
        from utils.captcha_solver.dm_watcher import watch_dm_confirmation
        from utils.captcha_solver.failover import run_failover

        episode_start = time.monotonic()
        try:
            cfg = load_captcha_config()
        except ConfigError as exc:
            log.error("[captcha] config invalid: %s - captcha NOT solved, farming stays paused", exc)
            self.bot.report_captcha_failure(None, reason="config_invalid")
            self.bot.notify_human_required(None, reason="config_invalid")
            self._operator_action_required()
            self._captcha_notify("captcha_failed", episode_start)
            return

        if not cfg.enabled:
            log.warning("[captcha] disabled in config, skipping")
            return

        self.bot.pause("captcha_detected")
        self._captcha_notify("captcha_detected", episode_start)
        log.info("[captcha] episode start | deadline=%.0fs per_attempt=%.0fs providers=%s",
                 cfg.deadline_seconds, cfg.per_attempt_timeout,
                 ",".join(p.name for p in cfg.providers) or "none")

        self._captcha_deadline_handled = False
        deadline_task = asyncio.create_task(
            self._captcha_deadline_task(cfg.deadline_seconds, episode_start))
        solve_task = asyncio.create_task(run_failover(
            bot=self.bot,
            discord_token=getattr(self.bot, "token", "") or "",
            user_id=getattr(self.bot, "user_id", "") or "",
            sitekey=cfg.website_key,
            url="https://owobot.com",
            cfg=cfg))
        self._captcha_solve_task = solve_task
        try:
            result = await solve_task
        except asyncio.CancelledError:
            log.warning("[captcha] episode cancelled by the deadline task")
            return
        except Exception:
            log.exception("[captcha] failover crashed")
            self.bot.report_captcha_failure(None, reason="exception")
            self.bot.notify_human_required(None, reason="exception")
            self._operator_action_required()
            self._captcha_notify("captcha_failed", episode_start)
            return
        finally:
            self._captcha_solve_task = None
            deadline_task.cancel()
            try:
                await deadline_task
            except (asyncio.CancelledError, Exception):
                pass

        if result.status is CaptchaStatus.SOLVED:
            self._captcha_notify("captcha_resolved", episode_start)
            cooldown = random.uniform(3.7, 8.6)
            log.info("[captcha] solved by %s in %.1fs, resuming farming in %.1fs",
                     result.provider, result.elapsed_seconds, cooldown)
            await asyncio.sleep(cooldown)
            self.bot.resume("captcha_detected")
            self._finish_captcha_episode()
            task = asyncio.create_task(
                watch_dm_confirmation(self.bot, result, cfg, since=episode_start))
            self._dm_watch_task = task
            task.add_done_callback(self._on_dm_watch_done)
        else:
            self.bot.report_captcha_failure(result)
            self.bot.notify_human_required(result)
            if result.status is CaptchaStatus.DEADLINE_EXCEEDED:
                self._captcha_deadline_expired(episode_start)
            else:
                self._apply_captcha_stop_policy(getattr(result, "reason", None) or "failed")
                self._captcha_notify("captcha_failed", episode_start)
            if result.status in (CaptchaStatus.MISCONFIGURED, CaptchaStatus.NEEDS_HUMAN):
                self._operator_action_required()

    def _on_dm_watch_done(self, task):
        """Consume the T3 task result so a failure is logged (and never 'never retrieved')."""
        try:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.error("[captcha] dm watcher crashed", exc_info=exc)
                return
            res = task.result()
            log.info("[captcha] T3_result confirmed=%s provider=%s",
                     bool(getattr(res, "t3_confirmed", False)),
                     getattr(res, "provider", None))
        except Exception:
            log.exception("[captcha] dm watcher callback failed")

    def _captcha_notify(self, event="captcha_detected", episode_start=None, status=None):
        """Notify the operator while dispatch stays paused."""
        try:
            elapsed = (time.monotonic() - episode_start) if episode_start is not None else None
            threading.Thread(target=_webhook.notify_captcha,
                             args=(self.bot, event, elapsed, status),
                             name="captcha-webhook", daemon=True).start()
        except Exception:
            log.exception("[captcha] could not start the security notification")

    async def _captcha_deadline_task(self, seconds, episode_start):
        """Sleep the episode deadline, then fail the episode (idempotent)."""
        try:
            await asyncio.sleep(max(0.0, float(seconds)))
        except asyncio.CancelledError:
            return
        solve_task = getattr(self, "_captcha_solve_task", None)
        if solve_task is not None and not solve_task.done():
            solve_task.cancel()
            try:
                await asyncio.wait_for(solve_task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._captcha_deadline_expired(episode_start)

    def _captcha_deadline_expired(self, episode_start=None):
        """Deadline expiry -> sticky flag + timeout webhook + stop policy (idempotent)."""
        if getattr(self, "_captcha_deadline_handled", False):
            return False
        self._captcha_deadline_handled = True
        log.error("[captcha_episode] deadline expired: episode exceeded the wall-clock budget")
        self._apply_captcha_stop_policy("deadline_exceeded")
        self._captcha_notify("captcha_timeout", episode_start, status="timeout")
        return True

    def _apply_captcha_stop_policy(self, reason="failed"):
        """Pause + sticky flag, never auto-retry. Idempotent."""
        helper = getattr(self.bot, "apply_captcha_stop_policy", None)
        if callable(helper):
            try:
                return helper(reason)
            except Exception:
                log.exception("[captcha_episode] stop policy failed")
        try:
            self.bot.captcha_flag = str(reason or "failed")
        except Exception:
            pass
        return True

    def _finish_captcha_episode(self):
        """Close the episode: re-arm detection so the next captcha notice starts a new one."""
        self._is_solving = False
        self._solving_lock = False
        if getattr(self.bot, "captcha_flag", None) is None:
            self.captcha_detected = False

    def _trigger_alert(self):
        try:
            if os.name == "nt":
                try:
                    user32 = ctypes.windll.user32
                    kernel32 = ctypes.windll.kernel32

                    hwnd = kernel32.GetConsoleWindow()
                    if hwnd:
                        user32.FlashWindow(hwnd, True)

                        screen_width = user32.GetSystemMetrics(0)
                        screen_height = user32.GetSystemMetrics(1)

                        rect = ctypes.wintypes.RECT()
                        user32.GetWindowRect(hwnd, ctypes.byref(rect))

                        win_width = rect.right - rect.left
                        win_height = rect.bottom - rect.top

                        x = int((screen_width - win_width) / 2)
                        y = int((screen_height - win_height) / 2)

                        user32.MoveWindow(hwnd, x, y, win_width, win_height, True)
                        user32.SetForegroundWindow(hwnd)
                except:
                    pass

            print('\a')
            print('\a')

        except:
            pass

    @staticmethod
    def _text(m):
        """OwO may send a notice as Components V2 text instead of `content`: both."""
        try:
            extra = components_text(m.get("components")) or ""
        except Exception:
            extra = ""
        return (m.get("content") or "") + ("\n" + extra if extra else "")

    def _is_verified_notice(self, m):
        """OwO's own message, in the DM with this account, that the person solved the captcha."""
        dm_id = getattr(getattr(self.bot, "watch", None), "dm", None) or getattr(self.bot.config, "dmsID", None)
        return bool(dm_id and str(m.get("channel_id") or "") == str(dm_id)
                    and (m.get("author") or {}).get("id") == self.bot.config.OwOID
                    and "verified that you are human" in self._text(m).casefold())

    def _issue_checker(self, m):
        try:
            content = m.get('content', '')
            author = m.get('author', {})
            author_id = author.get('id')

            if self.captcha_detected or self.bot.config.stopped:
                return None

            if author_id != self.bot.config.OwOID:
                return None

            import re

            session_user = getattr(self.bot.discord_bot.gateway.session, "user", {})
            my_id = session_user.get('id') if isinstance(session_user, dict) else None

            if not my_id:
                return None

            self._current_user_id = my_id

            combined = self._text(m)

            mention_pattern = r'<@!?(\d+)>'
            mentions = re.findall(mention_pattern, combined)

            # a message in the OwO DM channel is addressed to this account even without a mention
            channel_id = str(m.get('channel_id') or '')
            dm_id = getattr(getattr(self.bot, "watch", None), "dm", None) or getattr(self.bot.config, 'dmsID', None)
            is_dm = bool(dm_id and channel_id == str(dm_id))

            if is_dm:
                try:
                    from utils.captcha_solver.dm_watcher import classify_dm
                    phrase = getattr(getattr(getattr(self.bot, "captcha_cfg", None), "dm_confirmation", None), "phrase", None)
                    if classify_dm(combined, phrase) is not None:
                        return None
                except Exception:
                    pass
                note = combined.casefold()
                if any(phrase in note for phrase in (
                    "verified that you are human",
                    "please make sure to solve captchas within",
                )):
                    return None

            is_mentioned = (str(my_id) in mentions) or is_dm

            if not is_mentioned:
                return None

            clean = combined
            for zwc in ['\u200b', '\u200c', '\u200d', '\ufeff']:
                clean = clean.replace(zwc, '')
            clean = clean.lower()

            security_phrases = (
                "captcha",
                "are you a real human",
                "verify that you are human",
                "please complete",
                "macros or botting",
                "you have been banned",
            )
            if any(phrase in clean for phrase in security_phrases):
                watched = {str(self.bot.config.channel)}
                if dm_id:
                    watched.add(str(dm_id))
                if channel_id in watched:
                    return "captcha"

            return None

        except Exception:
            log.exception("_issue_checker failed")
            return None

    def disconnect(self):
        loop = getattr(self, "_captcha_loop", None)
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        self._captcha_loop = None
        try:
            self.bot.discord_bot.gateway.close()
        except Exception:
            log.exception("gateway.close() failed")

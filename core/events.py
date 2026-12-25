import os
import threading
import ctypes
import ctypes.wintypes  # used by _trigger_alert (window centering)
from utils.helpers import UI
from utils.constants import BotConstants
from core.log import get_logger, cli
from core import app_link
from core import webhook as _webhook   # p05b

log = get_logger("events")
ui_gateway = cli("gateway")


class EventHandler:
    def __init__(self, bot):
        self.bot = bot
        self.ui = UI()
        self.is_ready = False
        self.captcha_detected = False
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
            if result == "captcha":
                self.captcha_detected = True
                self.bot.apply_captcha_stop_policy("operator_required")
                self._trigger_alert()
                self._captcha_notify()
                app_link.send(captcha=True)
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
    def _captcha_notify(self):
        """Notify the operator while dispatch stays paused."""
        try:
            threading.Thread(target=_webhook.notify_captcha, args=(self.bot, "captcha_detected"),
                             name="captcha-webhook", daemon=True).start()
        except Exception:
            log.exception("could not start the security notification")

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

    def _is_verified_notice(self, m):
        """OwO's own message, in the DM with this account, that the person solved the captcha."""
        dm_id = getattr(getattr(self.bot, "watch", None), "dm", None) or getattr(self.bot.config, "dmsID", None)
        return bool(dm_id and str(m.get("channel_id") or "") == str(dm_id)
                    and (m.get("author") or {}).get("id") == self.bot.config.OwOID
                    and "verified that you are human" in str(m.get("content") or "").casefold())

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

            # OwO may send the notice as Components V2 text instead of `content`: scan both
            comp_text = ""
            try:
                from core.replies import components_text
                comp_text = components_text(m.get("components")) or ""
            except Exception:
                pass
            combined = content + ("\n" + comp_text if comp_text else "")

            mention_pattern = r'<@!?(\d+)>'
            mentions = re.findall(mention_pattern, combined)

            # a message in the OwO DM channel is addressed to this account even without a mention
            channel_id = str(m.get('channel_id') or '')
            dm_id = getattr(getattr(self.bot, "watch", None), "dm", None) or getattr(self.bot.config, 'dmsID', None)
            is_dm = bool(dm_id and channel_id == str(dm_id))

            if is_dm:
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
        try:
            self.bot.discord_bot.gateway.close()
        except Exception:
            log.exception("gateway.close() failed")

"""The bot watches exactly TWO channels: the spam channel (settings 'channel') and the DM channel with the OwO bot.

`ChannelWatch.is_watched()` is the only place that decides it (p07: plus `on_foreign_owo`, see gateway_filter). `gateway_filter()` is installed on the gateway
(`gateway.event_filter`) and runs on the websocket thread BEFORE the payload is deep-copied / parsed, so traffic
from every other channel costs almost nothing.

p04 - the DM channel is no longer a setting. Where it comes from, in this order:
  1. data/dm_channels.json  {"<account id>": "<DM channel id>"}, read at start-up, before READY (the account id comes
     from the token check, or from the token itself);
  2. READY (the private channels of the gateway data): it always wins and is written back to the file;
  3. DM_FALLBACK, the old default: only while neither 1 nor 2 knows the channel.
"""
import base64
import json
import os
import threading

from core.log import get_logger

log = get_logger("channels")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DM_CACHE_PATH = os.path.join(BASE_DIR, "data", "dm_channels.json")
DM_FALLBACK = "954287617363546142"      # used only when neither the cache file nor READY knows the DM channel
_DM_CACHE_LOCK = threading.RLock()

# events whose payload carries d.channel_id: dropped when the channel is not watched
CHANNEL_SCOPED = frozenset((
    "MESSAGE_CREATE", "MESSAGE_UPDATE", "MESSAGE_DELETE", "MESSAGE_DELETE_BULK", "MESSAGE_ACK",
    "TYPING_START",
    "MESSAGE_REACTION_ADD", "MESSAGE_REACTION_REMOVE", "MESSAGE_REACTION_REMOVE_ALL", "MESSAGE_REACTION_REMOVE_EMOJI",
    "CHANNEL_PINS_UPDATE", "CHANNEL_UNREAD_UPDATE",
))
# high-volume guild noise nothing in this project reads
NOISE_EVENTS = frozenset((
    "PRESENCE_UPDATE", "GUILD_MEMBER_LIST_UPDATE", "VOICE_STATE_UPDATE", "VOICE_CHANNEL_STATUS_UPDATE",
))


def user_id_from_token(token):
    """The account id a Discord token starts with (base64 of the id, before the first dot). None when it is not one."""
    try:
        head = str(token or "").strip().split(".")[0]
        raw = base64.b64decode(head + "=" * (-len(head) % 4)).decode("ascii")
    except Exception:
        return None
    return raw if raw.isdigit() else None


def account_user_id(config):
    """The account id: from the token check (config.account_id), else from the token. None when neither is known."""
    uid = getattr(config, "account_id", None)
    if uid:
        return str(uid)
    return user_id_from_token(getattr(config, "token", None))


def _read_cache(path):
    with _DM_CACHE_LOCK:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
    return data if isinstance(data, dict) else {}


def load_dm_cache(user_id, path=None):
    """The cached DM channel id of this account, or None."""
    if not user_id:
        return None
    value = _read_cache(path or DM_CACHE_PATH).get(str(user_id))
    return str(value) if value else None


def save_dm_cache(user_id, dm_channel, path=None):
    """Writes {account id: DM channel id}; the entries of other accounts are kept. False when it cannot be written."""
    if not user_id or not dm_channel:
        return False
    path = path or DM_CACHE_PATH
    # one lock for the whole read-modify-write: two threads must not lose each other's entry. The temp file name is unique
    # per process + thread, so a second writer can never replace or delete the first writer's temp file.
    with _DM_CACHE_LOCK:
        data = _read_cache(path)
        data[str(user_id)] = str(dm_channel)
        tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as exc:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            log.warning("could not save the DM channel cache (%s)", type(exc).__name__)
            return False
    return True


class ChannelWatch:
    def __init__(self, channel, owo_id, dm_channel=None, user_id=None, cache_path=None):
        self.channel = str(channel) if channel is not None else ""
        self.owo_id = str(owo_id)
        self.user_id = str(user_id) if user_id else None
        self.cache_path = cache_path or DM_CACHE_PATH
        self.dm = None
        self.dm_source = None           # "given" | "cached" | "default" | "READY"
        explicit = str(dm_channel).strip() if dm_channel is not None else ""
        if explicit and explicit.lower() != "auto":
            self.dm, self.dm_source = explicit, "given"
        else:
            cached = load_dm_cache(self.user_id, self.cache_path)
            if cached:
                self.dm, self.dm_source = cached, "cached"
                log.info("DM channel: %s (cached)", cached)
            else:
                self.dm, self.dm_source = DM_FALLBACK, "default"
                log.info("DM channel: %s (default, waiting for READY)", DM_FALLBACK)
        self.dropped = 0           # events of other channels dropped before parsing
        self.dropped_noise = 0
        self.passed = 0
        self._lock = threading.Lock()
        self.on_dm_change = None   # optional callback(old, new)
        self.on_foreign_owo = None  # p07: optional callback(event_type, d) for OwO component messages of other channels
        self.foreign_owo = 0        # how many such messages the hook was given

    # ---- the one decision ----------------------------------------------------------
    def is_watched(self, channel_id):
        if channel_id is None:
            return False
        cid = str(channel_id)
        return cid == self.channel or (self.dm is not None and cid == self.dm)

    @property
    def ignored_total(self):
        return self.dropped + self.dropped_noise

    # ---- DM channel discovery --------------------------------------------------------
    def _owo_dm_in(self, channels):
        """First private channel whose only recipient is the OwO bot. `channels` is the raw READY list or a dict."""
        items = channels.values() if isinstance(channels, dict) else (channels or [])
        for ch in items:
            if not isinstance(ch, dict):
                continue
            if ch.get("type") not in (1, "dm", "private"):
                continue
            ids = set()
            if ch.get("recipient_ids"):
                ids = {str(x) for x in ch["recipient_ids"]}
            elif isinstance(ch.get("recipients"), dict):
                ids = {str(k) for k in ch["recipients"].keys()}
            elif ch.get("recipients"):
                ids = {str(r.get("id")) for r in ch["recipients"] if isinstance(r, dict)}
            if ids == {self.owo_id}:
                return str(ch.get("id"))
        return None

    def _adopt(self, found, source):
        """A DM channel from the gateway data replaces the cached / default one and goes to the cache file."""
        old = self.dm
        if found != old:
            log.info("DM channel: %s (%s)", found, source)
        self.dm, self.dm_source = found, source
        if self.user_id and load_dm_cache(self.user_id, self.cache_path) != found:
            save_dm_cache(self.user_id, found, self.cache_path)
        if old != found and self.on_dm_change:
            try:
                self.on_dm_change(old, found)
            except Exception:
                log.exception("on_dm_change failed")
        return found

    def on_ready(self, data):
        """Look at READY's private channels (raw payload `d` or the parsed dict). Called on the websocket thread."""
        data = data if isinstance(data, dict) else {}
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        if not self.user_id and user.get("id"):
            self.user_id = str(user["id"])
        found = self._owo_dm_in(data.get("private_channels"))
        if found:
            self._adopt(found, "READY")
        else:
            log.info("no DM channel with OwO in READY; keeping %s (%s)", self.dm, self.dm_source)
        return self.dm

    # ---- gateway filter ---------------------------------------------------------------
    def gateway_filter(self, response):
        """Return True to DROP the dispatch payload (it is not parsed, not deep-copied, no hook sees it)."""
        t = response.get("t")
        if t is None:
            return False
        if t == "READY":
            self.on_ready(response.get("d"))
            return False
        if t == "CHANNEL_CREATE":
            d = response.get("d")
            if isinstance(d, dict):
                found = self._owo_dm_in([d])
                if found and found != self.dm:
                    self._adopt(found, "CHANNEL_CREATE")
            return False
        if t in CHANNEL_SCOPED:
            d = response.get("d")
            cid = d.get("channel_id") if isinstance(d, dict) else None
            if cid is None or self.is_watched(cid):
                self.passed += 1
                return False
            self.dropped += 1
            hook = self.on_foreign_owo
            if hook is not None and (t == "MESSAGE_CREATE" or t == "MESSAGE_UPDATE") and isinstance(d, dict):
                # p07: a component message from OwO in a channel we do not watch can be a guild boss. One
                # dict lookup + one int-string compare for every other message; the hook sees OwO's only.
                author = d.get("author")
                if isinstance(author, dict) and str(author.get("id")) == self.owo_id and d.get("components"):
                    self.foreign_owo += 1
                    try:
                        hook(t, d)
                    except Exception:
                        log.exception("foreign OwO hook failed")
            return True
        if t in NOISE_EVENTS:
            self.dropped_noise += 1
            return True
        return False

    def install(self, gateway):
        gateway.event_filter = self.gateway_filter

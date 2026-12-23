import websocket
import json
import time
import random
import zlib
import copy
import logging # PATCH p01
import threading # PATCH p01
from concurrent.futures import ThreadPoolExecutor # PATCH p01

try:
	import thread
except ImportError:
	import _thread as thread

_glog = logging.getLogger("owo.gateway") # PATCH p01: gateway events go to the bot's log even with Client(log=False)

# PATCH p01: close-code policy (https://discord.com/developers/docs/topics/opcodes-and-status-codes)
FATAL_CLOSE_CODES = frozenset((4004, 4010, 4011, 4012, 4013, 4014)) # auth failed / invalid shard / sharding / api version / intents: never retry
NON_RESUMABLE_CLOSE_CODES = frozenset((4003, 4007, 4009)) # not authenticated / invalid seq / session timed out: reconnect with a fresh IDENTIFY
BACKOFF_STEPS = (5, 10, 20, 40, 80, 120) # seconds, last value is the cap
ZOMBIE_CLOSE_STATUS = 4000 # any non-1000/1001 code keeps the session resumable on Discord's side

def classifyClose(close_code):
	'''PATCH p01: returns "fatal" (stop, no retry), "identify" (reconnect + fresh IDENTIFY) or "resume" (reconnect + RESUME if possible)'''
	if close_code in FATAL_CLOSE_CODES:
		return "fatal"
	if close_code in NON_RESUMABLE_CLOSE_CODES:
		return "identify"
	return "resume"

#session data, response object, requests, and parsing
from .session import Session
from .response import Resp
from .request import Request
from .parse import Parse

#log to console/file
from ..logger import LogLevel, Logger

#dynamic imports
from ..importmanager import Imports
imports = Imports(
	{
		"User": "discum.user.user",
		"GuildCombo": "discum.gateway.guild.combo",
		"UserCombo": "discum.gateway.user.combo",
	}
)

#exceptions
class InvalidSessionException(Exception):
	pass

class NeedToReconnectException(Exception):
	pass

class ConnectionResumableException(Exception): #for certain close codes. "exception"
	pass

class ConnectionManuallyClosedException(Exception):
	pass

def exceptionChecker(e, types): #this is an A or B or ... check
	for i in types:
		if isinstance(e,i):
			return True
	return False

#gateway class
class GatewayServer:

	__slots__ = ['token', 'super_properties', 'auth', 'RESTurl', 'sessionobj', 'proxy_host', 'proxy_port', 'proxy_type', 'proxy_auth', 'keepData', 'log', 'interval', 'session_id', 'sequence', 'READY', 'session', 'ws', '_after_message_hooks', '_last_err', '_last_close_event', 'connected', 'resumable', 'voice_data', 'memberFetchingStatus', 'resetMembersOnSessionReconnect', 'updateSessionData', 'guildMemberSearches', '_last_ack', 'latency', 'request', 'parse', '_zlib', 'connectionKwargs',
	'state', 'stop_event', 'ready_event', '_manual_close', '_fatal', '_conn_gen', '_send_lock', '_awaiting_ack', '_reconnect_reason', '_backoff_idx', '_pool', '_down_since', '_connect_started', '_ready_at', 'reconnect_count', 'last_disconnect_time', 'last_reconnect_gap', '_failed_attempts', '_opened', 'event_filter', 'blocked_ops'] # PATCH p01: new fields after 'connectionKwargs'; PATCH p02: event_filter, blocked_ops

	class OPCODE:
		# Name                         Code  Client Action   Description
		DISPATCH =                     0  #  Receive         dispatches an event
		HEARTBEAT =                    1  #  Send/Receive    used for ping checking
		IDENTIFY =                     2  #  Send            used for client handshake
		PRESENCE_UPDATE =              3  #  Send            used to update the client status
		VOICE_STATE_UPDATE =           4  #  Send            used to join/move/leave voice channels
		VOICE_SERVER_PING =            5  #  Send            used for voice ping checking
		RESUME =                       6  #  Send            used to resume a closed connection
		RECONNECT =                    7  #  Receive         used to tell when to reconnect (sometimes...)
		REQUEST_GUILD_MEMBERS =        8  #  Send            used to request guild members (when searching for members in the search bar of a guild)
		INVALID_SESSION =              9  #  Receive         used to notify client they have an invalid session id
		HELLO =                        10 #  Receive         sent immediately after connecting, contains heartbeat and server debug information
		HEARTBEAT_ACK =                11 #  Sent            immediately following a client heartbeat that was received
		#GUILD_SYNC =                  12 #  Receive         guild_sync but not used anymore
		DM_UPDATE =                    13 #  Send            used to get dm features
		LAZY_REQUEST =                 14 #  Send            discord responds back with GUILD_MEMBER_LIST_UPDATE type SYNC...
		LOBBY_CONNECT =                15 #  ??
		LOBBY_DISCONNECT =             16 #  ??
		LOBBY_VOICE_STATES_UPDATE =    17 #  Receive
		STREAM_CREATE =                18 #  ??
		STREAM_DELETE =                19 #  ??
		STREAM_WATCH =                 20 #  ??
		STREAM_PING =                  21 #  Send
		STREAM_SET_PAUSED =            22 #  ??
		REQUEST_APPLICATION_COMMANDS = 24 #  Send            request application/bot cmds (user, message, and slash cmds)

	def __init__(self, websocketurl, token, super_properties, sessionobj=None, RESTurl="", log={"console":True, "file":False}): #session obj needed for proxies and some combo gateway functions (that also require http api wraps)
		self.token = token
		self.super_properties = super_properties
		self.auth = {
				"token": self.token,
				"capabilities": 509,
				"properties": self.super_properties,
				"presence": {
					"status": "online",
					"since": 0,
					"activities": [],
					"afk": False
				},
				"compress": False,
				"client_state": {
					"guild_hashes": {},
					"highest_last_message_id": "0",
					"read_state_version": 0,
					"user_guild_settings_version": -1,
					"user_settings_version": -1
				}
			}
		self.RESTurl = RESTurl #for helper http requests
		self.sessionobj = sessionobj #for helper http requests

		self.proxy_type, self.proxy_auth, self.proxy_host, self.proxy_port = [None]*4
		if sessionobj and sessionobj.proxies:
			# PATCH p22: parse with urlsplit so user:pass@host:port (and a missing scheme) work
			from urllib.parse import urlsplit
			self.proxy_type = proxy_type = list(sessionobj.proxies.keys())[0]
			proxy_url = str(sessionobj.proxies[proxy_type] or "")
			if "://" not in proxy_url:
				proxy_url = "http://" + proxy_url
			parsed_proxy = urlsplit(proxy_url)
			self.proxy_host = parsed_proxy.hostname
			self.proxy_port = str(parsed_proxy.port) if parsed_proxy.port is not None else None
			if parsed_proxy.username is not None or parsed_proxy.password is not None:
				self.proxy_auth = (parsed_proxy.username or "", parsed_proxy.password or "")
			elif sessionobj.auth:
				self.proxy_auth = (sessionobj.auth.username, sessionobj.auth.password)

		self.keepData = ("guilds") #keep data even after leaving "dms", "guilds", or "guild_channels"
		self.log = log

		self.interval = None
		self.session_id = None
		self.sequence = None # PATCH p01: last dispatch sequence number ("s") sent by Discord, None until the first dispatch
		self.READY = False #becomes True once READY_SUPPLEMENTAL is received
		self.session = Session({},{}) #not the same as sessionobj

		# PATCH p01: connection state
		self.state = "idle" # idle|connecting|identifying|resuming|ready|backoff|closed|fatal
		self.stop_event = threading.Event() # set by close() / on fatal errors; wakes the backoff sleep
		self.ready_event = threading.Event() # set while a READY/RESUMED session is established
		self._manual_close = False
		self._fatal = None # (close_code, reason) when Discord told us not to retry
		self._conn_gen = 0 # incremented on every close; stops the old heartbeat thread
		self._send_lock = threading.Lock() # PATCH p22: heartbeat thread and dispatch threads never interleave ws.send
		self._awaiting_ack = False
		self._reconnect_reason = None
		self._backoff_idx = 0
		self._failed_attempts = 0
		self._opened = False
		self._down_since = None
		self._connect_started = None
		self._ready_at = None
		self.reconnect_count = 0
		self.last_disconnect_time = None
		self.last_reconnect_gap = None
		self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gw-evt") # PATCH p01: bounded event dispatch
		# PATCH p02: callable(response_dict) -> True drops a dispatch payload before it is deep-copied / parsed / handed to any hook.
		self.event_filter = None
		# PATCH p02: outgoing opcodes that are never sent (14 = guild subscription / member list, 8 = request guild members).
		# The bot only watches one channel and one DM, so it never needs them. Counted in `blocked_ops`.
		self.blocked_ops = {14: 0, 8: 0}

		#websocket.enableTrace(True) #for debugging
		self.ws = self._get_ws_app(websocketurl)

		self._after_message_hooks = []
		self._last_err = None
		self._last_close_event = None

		self.connected = False
		self.resumable = False

		self.voice_data = {} #voice connections dependent on current (connected) session

		self.memberFetchingStatus = {"first": []}
		self.resetMembersOnSessionReconnect = True #reset members after each session
		self.updateSessionData = True
		self.guildMemberSearches = {}

		#latency
		self._last_ack = None
		self.latency = None

		#gateway requests and parsing
		self.request = Request(self)
		self.parse = Parse

		#extra gateway connection kwargs
		self.connectionKwargs = {}

	#WebSocketApp, more info here: https://github.com/websocket-client/websocket-client/blob/master/websocket/_app.py#L84
	def _get_ws_app(self, websocketurl):
		headers = {
			"Accept-Encoding": "gzip, deflate, br",
			"Accept-Language": "en-US,en;q=0.9",
			"Cache-Control": "no-cache",
			"Pragma": "no-cache",
			"Sec-WebSocket-Extensions": "permessage-deflate; client_max_window_bits",
			"User-Agent": self.super_properties["browser_user_agent"]
		} #more info: https://stackoverflow.com/a/40675547

		ws = websocket.WebSocketApp(websocketurl,
									header = headers,
									on_open=lambda ws: self.on_open(ws),
									on_message=lambda ws, msg: self.on_message(ws, msg),
									on_error=lambda ws, msg: self.on_error(ws, msg),
									on_close=lambda ws, close_code, close_msg: self.on_close(ws, close_code, close_msg)
									)
		return ws

	def decompress(self, bmessage): #input is byte message
		data = self._zlib.decompress(bmessage)
		jsonmessage = json.loads(data.decode("UTF8"))
		return jsonmessage

	def on_open(self, ws):
		self.connected = True
		self._opened = True
		self._awaiting_ack = False
		self._reconnect_reason = None
		self.memberFetchingStatus = {"first": []}
		Logger.log("[gateway] Connected to websocket.", None, self.log)
		# PATCH p01: RESUME only when we really have a session id and a sequence number
		can_resume = bool(self.resumable and self.session_id and self.sequence is not None)
		if not can_resume:
			self.resumable = False
			self.state = "identifying"
			_glog.info("websocket open, sending IDENTIFY")
			#send presences if 1 or more activites in previous session. Whether or not you're invisible doesn't matter apparently.
			if len(self.session.settings_ready) != 0:
				if self.session.userSettings.get("activities") not in (None, {}):
					self.auth["presence"]["status"] = self.session.userSettings.get("status")
					self.auth["presence"]["activities"] = imports.UserCombo(self).constructActivitiesList()
			self.send({"op": self.OPCODE.IDENTIFY, "d": self.auth})
			self.send({"op": self.OPCODE.VOICE_STATE_UPDATE, "d": {"guild_id": None, "channel_id": None, "self_mute": True, "self_deaf": False, "self_video": False}})

		else:
			self.resumable = False
			self.state = "resuming"
			_glog.info("websocket open, sending RESUME (session %s..., seq %s)", str(self.session_id)[:6], self.sequence)
			self.send({"op": self.OPCODE.RESUME, "d": {"token": self.token, "session_id": self.session_id, "seq": self.sequence}}) # PATCH p01: seq is the last "s" received

	# PATCH p01: called on READY / RESUMED
	def _sessionEstablished(self, how):
		self._backoff_idx = 0
		self._failed_attempts = 0
		self._ready_at = time.time()
		self.state = "ready"
		if self._down_since is not None:
			self.last_reconnect_gap = time.time() - self._down_since
			self.reconnect_count += 1
			self._down_since = None
		self.ready_event.set()
		_glog.info("gateway %s", how)

	def on_message(self, ws, message):
		try:
			response = self.decompress(message)
		except Exception:
			# a broken zlib-stream cannot be recovered: reconnect with a new stream
			_glog.exception("could not decode a gateway message")
			self._requestReconnect("undecodable message", ZOMBIE_CLOSE_STATUS)
			return
		# PATCH p01: remember Discord's own sequence number ("s"); do not count messages
		if response.get('s') is not None:
			self.sequence = response['s']
		# PATCH p02: drop events of channels the bot does not watch BEFORE the (expensive) deep copies below
		flt = self.event_filter
		if flt is not None and response.get('op') == 0:
			try:
				if flt(response):
					return
			except Exception:
				_glog.exception("event filter failed (event passes)")
		resp = Resp(copy.deepcopy(response))
		Logger.log('[gateway] < {}'.format(response), LogLevel.RECEIVE, self.log)
		if response['op'] == self.OPCODE.HELLO: #only happens once, first message sent to client
			self.interval = (response["d"]["heartbeat_interval"])/1000 #if this fails make an issue and I'll revert it back to the old method (slightly smaller wait time than heartbeat)
			self._awaiting_ack = False
			threading.Thread(target=self._heartbeat, args=(self._conn_gen,), name="gw-heartbeat", daemon=True).start() # PATCH p01: one heartbeat thread per connection
		elif response['op'] == self.OPCODE.HEARTBEAT_ACK:
			self._awaiting_ack = False # PATCH p01
			if self._last_ack != None:
				self.latency = time.perf_counter() - self._last_ack
		elif response['op'] == self.OPCODE.HEARTBEAT:
			self.send({"op": self.OPCODE.HEARTBEAT,"d": self.sequence})
		elif response['op'] == self.OPCODE.INVALID_SESSION:
			Logger.log("[gateway] Invalid session.", None, self.log)
			self._last_err = InvalidSessionException("Invalid Session Error.")
			# PATCH p01: "d" tells whether the session can still be resumed
			can_resume = bool(response.get('d')) and bool(self.session_id)
			self.resumable = can_resume
			if not can_resume:
				self.sequence = None
				self.session_id = None
			self._requestReconnect("invalid session (resumable=%s)" % can_resume, ZOMBIE_CLOSE_STATUS if can_resume else 1000)
		elif response['op'] == self.OPCODE.RECONNECT:
			Logger.log("[gateway] Received opcode 7 (reconnect).", None, self.log)
			self._last_err = NeedToReconnectException("Discord sent an opcode 7 (reconnect).")
			self.resumable = bool(self.session_id)
			self._requestReconnect("server sent opcode 7 (reconnect)", ZOMBIE_CLOSE_STATUS)
		if self.interval == None:
			Logger.log("[gateway] Identify failed.", None, self.log)
			self._requestReconnect("no HELLO received", ZOMBIE_CLOSE_STATUS)
		if resp.event.ready:
			self._last_err = None
			self.session_id = response['d']['session_id']
			settings_ready = resp.parsed.ready() #parsed
			if not self.resetMembersOnSessionReconnect and self.session.read()[0]:
				for guildID in settings_ready['guilds']:
					settings_ready['guilds'][guildID]['members'] = self.session.guild(guildID).members
			self.session.setSettingsReady(settings_ready)
			self._sessionEstablished("READY")
		elif response.get('t') == 'RESUMED': # PATCH p01
			self._last_err = None
			self._sessionEstablished("RESUMED")
		elif resp.event.ready_supplemental:
			settings_ready_supp = resp.parsed.ready_supplemental() #parsed
			self.session.setSettingsReadySupp(settings_ready_supp)
			self.READY = True
		if self.updateSessionData:
			self.sessionUpdates(resp)
		# PATCH p01: bounded pool instead of one new thread per event. deepcopy above is kept: handlers
		# (and sessionUpdates) may mutate resp.raw / resp.parsed while other handlers read them.
		try:
			self._pool.submit(self._safeResponseLoop, resp)
		except RuntimeError: # pool already shut down
			pass

	def on_error(self, ws, error):
		Logger.log('[gateway] < {}'.format(error), LogLevel.WARNING, self.log)
		self._last_err = error
		_glog.warning("websocket error: %r", error) # PATCH p01

	def on_close(self, ws, close_code, close_msg):
		was_open = self._opened
		self._opened = False
		self.connected = False
		self.READY = False #reset self.READY
		self.ready_event.clear()
		self._conn_gen += 1 # PATCH p01: tells the heartbeat thread of this connection to exit
		self.last_disconnect_time = time.time()
		if self._down_since is None and self._ready_at is not None:
			self._down_since = self.last_disconnect_time
		# PATCH p01: close_code may be None (abnormal close without a close frame)
		code = close_code if isinstance(close_code, int) else None
		self._last_close_event = {"code": code, "reason": close_msg}
		Logger.log("[gateway] close status code: " + str(code), None, self.log)
		Logger.log("[gateway] close message: " + str(close_msg), None, self.log)
		if self._manual_close:
			self.state = "closed"
		elif not was_open and code is None:
			_glog.debug("connection attempt ended without an open websocket (close code %s)", code) # the error was logged by on_error
		else:
			kind = classifyClose(code)
			if kind == "fatal":
				self._fatal = (code, str(close_msg))
				self.state = "fatal"
				self.resumable = False
				self.stop_event.set()
				_glog.error("gateway closed with fatal code %s (%s): will NOT reconnect. %s", code, close_msg,
					"Token rejected (authentication failed) - check the token in settings.json." if code == 4004 else "")
			elif kind == "identify":
				self.resumable = False
				self.sequence = None
				self.session_id = None
				_glog.warning("gateway closed (code %s, %s): reconnecting with a fresh IDENTIFY", code, close_msg)
			else:
				# PATCH p22: closed while a RESUME was pending (e.g. 1006/transport error): the session may be gone, so fall back
				# to a fresh IDENTIFY instead of looping on a RESUME that cannot work
				if self.state == "resuming":
					self.resumable = False
					self.sequence = None
					self.session_id = None
					_glog.warning("gateway closed during RESUME (code %s, %s%s): falling back to fresh IDENTIFY",
						code, close_msg, ", " + self._reconnect_reason if self._reconnect_reason else "")
				else:
					self.resumable = bool(self.session_id and self.sequence is not None)
					_glog.warning("gateway closed (code %s, %s%s): reconnecting, %s", code, close_msg,
						", " + self._reconnect_reason if self._reconnect_reason else "",
						"will RESUME" if self.resumable else "fresh IDENTIFY")
		Logger.log('[gateway] websocket closed', None, self.log)

	#Discord needs heartbeats, or else connection will sever
	def _heartbeat(self, gen=None):
		Logger.log("[gateway] entering heartbeat", None, self.log)
		if gen is None:
			gen = self._conn_gen
		while self.connected and gen == self._conn_gen and not self.stop_event.is_set():
			if self.interval == None: #can't replicate the issue so consider this a temp patch
				self.interval = 41.25
			self.stop_event.wait(self.interval) # PATCH p01: was time.sleep, wakes on close()
			if not self.connected or gen != self._conn_gen or self.stop_event.is_set():
				break
			if self._awaiting_ack:
				# PATCH p01: the previous heartbeat was never acknowledged -> zombie connection
				_glog.warning("no HEARTBEAT_ACK within %.1f s: connection is a zombie, closing it to reconnect", self.interval)
				self._requestReconnect("missed heartbeat ACK", ZOMBIE_CLOSE_STATUS)
				break
			# PATCH p22: arm the ack tracking BEFORE sending, so an ACK that arrives immediately is never overwritten
			self._awaiting_ack = True
			self._last_ack = time.perf_counter()
			try:
				self.send({"op": self.OPCODE.HEARTBEAT,"d": self.sequence})
			except Exception as e:
				self._awaiting_ack = False
				_glog.warning("could not send heartbeat: %r", e)
				self._requestReconnect("heartbeat send failed", ZOMBIE_CLOSE_STATUS)
				break
		return

	#just a wrapper for ws.send
	def send(self, payload):
		# PATCH p02: guild subscription (op 14) and guild member requests (op 8) are never sent
		op = payload.get("op") if isinstance(payload, dict) else None
		if op in self.blocked_ops:
			self.blocked_ops[op] += 1
			_glog.debug("blocked outgoing gateway opcode %s", op)
			return
		encoded = json.dumps(payload)
		with self._send_lock: # PATCH p22: one frame at a time
			Logger.log('[gateway] > {}'.format(payload), LogLevel.SEND, self.log)
			self.ws.send(encoded)

	# PATCH p01: internal close that makes run() reconnect (as opposed to close(), which stops the gateway)
	def _requestReconnect(self, reason, status=ZOMBIE_CLOSE_STATUS):
		self._reconnect_reason = reason
		self.connected = False
		self.READY = False
		self.ready_event.clear()
		_glog.info("closing websocket to reconnect: %s", reason)
		try:
			self.ws.close(status=status)
		except Exception:
			_glog.debug("ws.close failed during reconnect request", exc_info=True)

	def close(self):
		# PATCH p01: public close = stop the gateway for good (run() returns)
		self._manual_close = True
		self._conn_gen += 1 # PATCH p22: stops the heartbeat thread of the closed connection right away
		self.stop_event.set()
		self.connected = False
		self.READY = False #reset self.READY
		self.ready_event.clear()
		self.state = "closed"
		self._last_err = ConnectionManuallyClosedException("Disconnection initiated by client using close function.")
		Logger.log('[gateway] websocket closed', None, self.log) #don't worry if this message prints twice
		try:
			self.ws.close()
		except Exception:
			_glog.debug("ws.close failed", exc_info=True)

	def command(self, func):
		if callable(func):
			self._after_message_hooks.append(func)
			return func
		elif isinstance(func, dict): #because I can't figure out out to neatly pass params to decorators :(. Normal behavior still works; use as usual.
			priority = func.pop('priority', len(self._after_message_hooks))
			self._after_message_hooks.insert(priority, func)
			return func['function']

	#kinda influenced by https://github.com/scrubjay55/Reddit_ChatBot_Python/blob/master/Reddit_ChatBot_Python/WebSockClient.py (Apache License 2.0)
	def _response_loop(self, resp): #thx ToasterUwU for bringing up dummy threads
		commandslist = self._after_message_hooks[:] #create a copy
		for func in commandslist:
			# PATCH p01: one failing hook must not stop the others, and the error must be visible
			try:
				if callable(func):
					func(resp)
				elif isinstance(func, dict):
					function = func['function']
					params = func['params'] if 'params' in func else {}
					function(resp, **params)
			except Exception:
				_glog.exception("gateway hook failed (event %s)", resp.raw.get('t') if hasattr(resp, 'raw') else '?')
		return

	# PATCH p01: entry point used by the thread pool
	def _safeResponseLoop(self, resp):
		try:
			self._response_loop(resp)
		except Exception:
			_glog.exception("gateway event dispatch failed")

	def removeCommand(self, func, exactMatch=True, allMatches=False):
		try:
			if exactMatch:
				self._after_message_hooks.index(func) #for raising the value error
				if allMatches:
					self._after_message_hooks = [i for i in self._after_message_hooks if i!=func]
				else: #simply remove first found
					del self._after_message_hooks[self._after_message_hooks.index(func)]
			else:
				commandsCopy = [i if callable(i) else i['function'] for i in self._after_message_hooks] #list of just functions
				commandsCopy.index(func) #for raising the value error
				if allMatches:
					self._after_message_hooks = [i for (i,j) in zip(self._after_message_hooks, commandsCopy) if j!=func]
				else:
					del self._after_message_hooks[commandsCopy.index(func)]
		except ValueError:
			Logger.log('{} not found in _after_message_hooks.'.format(func), None, self.log)
			pass

	def clearCommands(self):
		self._after_message_hooks = []

	def resetSession(self): #just resets some variables that in-turn, resets the session (client side). Do not run this while running run().
		self.interval = None
		self.session_id = None
		self.sequence = None # PATCH p01 (was 0)
		self.READY = False #becomes True once READY_SUPPLEMENTAL is received
		self._last_err = None
		self.voice_data = {}
		self.resumable = False #you can't resume anyways without session_id and sequence
		self._last_ack = None
		self._awaiting_ack = False
		self.memberFetchingStatus = {"first": []}

	# PATCH p01: reconnect delay. Returns (base, delay): base is 5,10,20,40,80,120,120... ; delay adds up to 20% jitter and never exceeds 120 s
	def _nextBackoff(self):
		base = BACKOFF_STEPS[min(self._backoff_idx, len(BACKOFF_STEPS)-1)]
		self._backoff_idx += 1
		delay = min(float(BACKOFF_STEPS[-1]), base + random.uniform(0, base*0.2))
		return base, delay

	# PATCH p01: sleep between reconnect attempts; returns True when the gateway was asked to stop meanwhile
	def _waitBackoff(self, delay):
		return self.stop_event.wait(delay)

	# PATCH p01: after repeated failures to get a session, find out whether the token is simply dead (HTTP 401 on GET users/@me).
	# Returns False only on a definite 401; any other outcome (network error, 5xx...) returns True.
	def _tokenStillValid(self):
		try:
			if self.sessionobj is None:
				return True
			r = self.sessionobj.get(self.RESTurl + "users/@me", timeout=(10, 15))
			return r.status_code != 401
		except Exception as e:
			_glog.debug("token check failed: %r", e)
			return True

	def _stopWithFatal(self, code, reason):
		self._fatal = (code, reason)
		self.state = "fatal"
		self.stop_event.set()

	#kinda influenced by https://github.com/scrubjay55/Reddit_ChatBot_Python (Apache License 2.0)
	def run(self, auto_reconnect=True):
		# PATCH p01: proper reconnect loop (exponential backoff, fatal close codes, resume/identify decision).
		# Returns when the gateway was closed manually, a fatal close code arrived or auto_reconnect is False.
		self._fatal = None
		while True:
			self._connect_started = time.time()
			self.state = "resuming" if self.resumable else "connecting"
			_glog.info("connecting to gateway (%s)", "resume" if self.resumable else "identify")
			try:
				self._zlib = zlib.decompressobj()
				self.ws.run_forever(
					ping_interval=10,
					ping_timeout=5,
					http_proxy_host=self.proxy_host,
					http_proxy_port=self.proxy_port,
					http_proxy_auth=self.proxy_auth,
					proxy_type=self.proxy_type,
					**self.connectionKwargs
				)
			except KeyboardInterrupt:
				self._last_err = KeyboardInterrupt("Keyboard Interrupt Error")
				Logger.log("[gateway] Connection forcibly closed using Keyboard Interrupt.", None, self.log)
				self.state = "closed"
				break
			except Exception as e:
				_glog.warning("websocket loop raised %r", e)
				self._last_err = e
			self.connected = False
			self.READY = False
			self.ready_event.clear()
			if self._manual_close or (self.stop_event.is_set() and not self._fatal):
				Logger.log("[gateway] Connection forcibly closed using close function.", None, self.log)
				self.state = "closed"
				break
			if self._fatal:
				_glog.info("gateway stopped, close code %s (%s)", self._fatal[0], self._fatal[1])
				break
			if not auto_reconnect:
				self.state = "closed"
				break
			# a connection that never produced a session counts as a failed attempt
			if self._ready_at is None or self._ready_at < self._connect_started:
				self._failed_attempts += 1
				if self._failed_attempts >= 3 and self._failed_attempts % 3 == 0 and not self._tokenStillValid():
					_glog.error("GET users/@me returned 401: the token is invalid. Not reconnecting.")
					self._stopWithFatal(401, "token invalid (HTTP 401)")
					break
			if not self.resumable:
				self.resetSession()
			base, delay = self._nextBackoff()
			self.state = "backoff"
			_glog.warning("disconnected (%s); reconnecting in %.0f s (base %ds, %s)",
				self._reconnect_reason or (repr(self._last_err) if self._last_err else "no close frame"),
				delay, base, "RESUME" if self.resumable else "fresh IDENTIFY")
			self._reconnect_reason = None
			if self._waitBackoff(delay):
				if not self._fatal:
					self.state = "closed"
				break
		# PATCH p22: run() is over for good: do not leave the event pool's worker threads behind
		try:
			self._pool.shutdown(wait=False, cancel_futures=True)
		except Exception:
			_glog.debug("event pool shutdown failed", exc_info=True)
	######################################################
	def sessionUpdates(self, resp):
		#***guilds
		#guild created
		if resp.event.guild:
			my_user_id = self.session.user.get('id') if isinstance(self.session.user, dict) else None
			guildData = resp.parsed.guild_create(my_user_id=my_user_id) #user id needed for updating personal roles in that guild
			guildID = guildData.get('id')
			if guildID:
				voiceStateData = guildData.pop('voice_states', [])
				if not self.resetMembersOnSessionReconnect and guildID in self.session.guildIDs:
					guildData['members'] = self.session.guild(guildID).members
				self.session.setGuildData(guildID, guildData)
				self.session.setVoiceStateData(guildID, voiceStateData)
		#guild deleted
		elif resp.event.guild_deleted:
			guildID = (resp.raw.get('d') or {}).get('id')
			if guildID:
				if "guilds" in self.keepData:
					if guildID in self.session.guildIDs:
						self.session.guild(guildID).updateData({"removed": True})  #add the indicator
				else:
					self.session.removeGuildData(guildID)

		#***channels (dms and guilds)
		#channel created (either dm or guild channel)
		elif resp.event.channel:
			channelData = resp.parsed.channel_create()
			channelID = channelData.get('id')
			if channelID:
				if channelData.get("type") in ("dm", "group_dm"): #dm
					self.session.setDmData(channelID, channelData)
				else: #other channels
					guildID = channelData.pop("guild_id", None)
					if guildID and guildID in self.session.guildIDs:
						self.session.guild(guildID).setChannelData(channelID, channelData)
		#channel deleted (either dm or guild channel)
		elif resp.event.channel_deleted:
			channelData = resp.parsed.channel_delete() #updated data :) ...unlike guild_delete events
			channelData["removed"] = True #add the indicator
			channelID = channelData.get("id")
			if channelID:
				if channelData.get("type") in ("dm", "group_dm"): #dm
					if "dms" in self.keepData:
						if channelID in self.session.DMIDs:
							self.session.DM(channelID).updateData(channelData)
					else:
						self.session.removeDmData(channelID)
				else: #other channels (guild channels)
					guildID = channelData.pop("guild_id", None)
					if guildID and guildID in self.session.guildIDs:
						if "guild_channels" in self.keepData:
							self.session.guild(guildID).updateChannelData(channelID, channelData)
						else:
							self.session.guild(guildID).removeChannelData(channelID)

		#***user updates
		#user settings updated
		elif resp.event.settings_updated:
			self.session.updateUserSettings(resp.raw['d'])
		#user session replaced (useful for syncing activities btwn client and server)
		elif resp.event.session_replaced:
			newStatus = resp.parsed.sessions_replace(session_id=self.session_id) #contains both status and activities
			self.session.updateUserSettings(newStatus)
	######################################################

	'''
	Guild/Server stuff
	'''
	#op14 related stuff
	def getMemberFetchingParams(self, targetRangeStarts): #more for just proof of concept. targetRangeStarts must not contain duplicates and must be a list of integers
		targetRangeStarts = {i:1 for i in targetRangeStarts} #remove duplicates but preserve order
		if targetRangeStarts.get(0)!=None and targetRangeStarts.get(100)!=None:
			keys = list(targetRangeStarts)
			if keys.index(100)<keys.index(0):
				targetRangeStarts.pop(0) #needs to be removed or else fetchMembers will enter an infinite loop because of how discord responds to member list requests
		startIndex = 1 #can't start at 0 because can't divide by 0. No need to specify a stop index since fetchMembers continues until end of multipliers
		method = [0] #because startIndex is 1
		for index,i in enumerate(targetRangeStarts):
			method.append(i/(index+1))
		return startIndex, method #return startIndex and multipliers

	def fetchMembers(self, guild_id, channel_id, method="overlap", keep=[], considerUpdates=True, startIndex=0, stopIndex=1000000000, reset=True, wait=None, priority=0):
		if guild_id in self.memberFetchingStatus and reset:
			del self.memberFetchingStatus[guild_id] #just resetting tracker on the specific guild_id
		self.command(
			{
				"function": imports.GuildCombo(self).fetchMembers,
				"priority": priority,
				"params": {
					"guild_id": guild_id,
					"channel_id": channel_id,
					"method": method,
					"keep": keep,
					"considerUpdates": considerUpdates,
					"startIndex": startIndex,
					"stopIndex": stopIndex,
					"reset": reset,
					"wait": wait
				},
			}
		)


	def finishedMemberFetching(self, guild_id):
		return self.memberFetchingStatus.get(guild_id) == "done"

	def findVisibleChannels(self, guildID, types=['guild_text', 'dm', 'guild_voice', 'group_dm', 'guild_category', 'guild_news', 'guild_store', 'guild_news_thread', 'guild_public_thread', 'guild_private_thread', 'guild_stage_voice'], findFirst=False):
		if len(self.session.read()[0]) == 0: #if never connected to gateway
			return
		return imports.GuildCombo(self).findVisibleChannels(guildID, types, findFirst)

	#sends a series of opcode 14s to tell discord that you're looking at guild channels
	def subscribeToGuildEvents(self, onlyLarge=False, wait=None):
		imports.GuildCombo(self).subscribeToGuildEvents(onlyLarge, wait)

	#op8 related stuff
	def queryGuildMembers(self, guildIDs, query, saveAsQueryOverride=None, limit=10, presences=True, keep=[]):
		if isinstance(guildIDs, str):
			guildIDs = [guildIDs]
		imports.GuildCombo(self).searchGuildMembers(guildIDs, query, saveAsQueryOverride, limit, presences, None, keep)

	def checkGuildMembers(self, guildIDs, userIDs, presences=True, keep=[]):
		if isinstance(guildIDs, str):
			guildIDs = [guildIDs]
		imports.GuildCombo(self).searchGuildMembers(guildIDs, "", None, 10, presences, userIDs, keep)

	def finishedGuildSearch(self, guildIDs, query="", saveAsQueryOverride=None, userIDs=None, keep=False):
		if isinstance(guildIDs, str):
			guildIDs = [guildIDs]
		saveAsQuery = query.lower() if saveAsQueryOverride==None else saveAsQueryOverride.lower()
		command = {
			"function": imports.GuildCombo(self).handleGuildMemberSearches,
			"params": {
				"guildIDs": guildIDs,
				"saveAsQuery": saveAsQuery,
				"isQueryOverridden": saveAsQueryOverride != None,
				"userIDs": userIDs,
				"keep": keep
			},
		}
		if keep == False: #if keep param not provided, look if params are subset of command_list function params
			command["params"].pop("keep")
			for c in self._after_message_hooks:
				if isinstance(c, dict):
					if c.get("function").__func__ == imports.GuildCombo(self).handleGuildMemberSearches.__func__:
						d1 = command["params"]
						d2 = c.get("params", {})
						if all(key in d2 and d2[key] == d1[key] for key in d1): #https://stackoverflow.com/a/41579450/14776493
							return False #not finished yet with guild search
			return True
		else:
			return command not in self._after_message_hooks

	'''
	User stuff
	'''
	def setStatus(self, status): #can only be run while connected to gateway
		imports.User(self.RESTurl,self.sessionobj,self.log).setStatusHelper(status)
		imports.UserCombo(self).setStatus(status)

	def setPlayingStatus(self, game): #can only be run while connected to gateway, will update metadata later
		if not self.session.userSettings['show_current_game']:
			imports.User(self.RESTurl,self.sessionobj,self.log).enableActivityDisplay(enable=True)
		imports.UserCombo(self).setPlayingStatus(game)

	def removePlayingStatus(self): #can only be run while connected to gateway
		imports.UserCombo(self).removePlayingStatus()

	def setStreamingStatus(self, stream, url): #can only be run while connected to gateway, will update metadata later
		if not self.session.userSettings['show_current_game']:
			imports.User(self.RESTurl,self.sessionobj,self.log).enableActivityDisplay(enable=True)
		imports.UserCombo(self).setStreamingStatus(stream, url)

	def removeStreamingStatus(self): #can only be run while connected to gateway
		imports.UserCombo(self).removeStreamingStatus()

	def setListeningStatus(self, song): #can only be run while connected to gateway, will update metadata later
		if not self.session.userSettings['show_current_game']:
			imports.User(self.RESTurl,self.sessionobj,self.log).enableActivityDisplay(enable=True)
		imports.UserCombo(self).setListeningStatus(song)

	def removeListeningStatus(self): #can only be run while connected to gateway
		imports.UserCombo(self).removeListeningStatus()

	def setWatchingStatus(self, show): #can only be run while connected to gateway, will update metadata later
		if not self.session.userSettings['show_current_game']:
			imports.User(self.RESTurl,self.sessionobj,self.log).enableActivityDisplay(enable=True)
		imports.UserCombo(self).setWatchingStatus(show)

	def removeWatchingStatus(self): #can only be run while connected to gateway
		imports.UserCombo(self).removeWatchingStatus()

	def setCustomStatus(self, customstatus, emoji=None, animatedEmoji=False, expires_at=None): #can only be run while connected to gateway
		imports.User(self.RESTurl,self.sessionobj,self.log).setStatusHelper(self.session.userSettings['status'])
		imports.User(self.RESTurl,self.sessionobj,self.log).setCustomStatusHelper(customstatus, emoji, expires_at)
		imports.UserCombo(self).setCustomStatus(customstatus, emoji, animatedEmoji)

	def removeCustomStatus(self):
		imports.User(self.RESTurl,self.sessionobj,self.log).setCustomStatusHelper("")
		imports.UserCombo(self).removeCustomStatus()

	def clearActivities(self):
		if self.session.userSettings['custom_status'] != None:
			imports.User(self.RESTurl,self.sessionobj,self.log).setCustomStatusHelper("", emoji=None, expires_at=None)
		imports.UserCombo(self).clearActivities()

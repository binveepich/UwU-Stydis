#handles building the superproperties dictionary. also includes getting the build number (since this is part of the super properties)

import re
import time
import logging
import threading

from ..RESTapiwrap import Wrapper
from ..logger import Logger

_log = logging.getLogger("owo.discum") # PATCH p01

# PATCH p01: ua_parser is only needed on the legacy path (no client profile given); it is imported lazily there.

class SuperProperties:
	'''
	https://luna.gitlab.io/discord-unofficial-docs/science.html#super-properties-object
	'''
	__slots__ = ['s', 'editedS', 'buildnum', 'log', 'fallback', 'profile', 'on_build_number']
	def __init__(self, s, buildnum="request", log={"console":True, "file":False}, fallback=117300, profile=None, on_build_number=None):
		self.s = s
		self.editedS = Wrapper.editedReqSession(s, {"remove": ["Authorization", "X-Super-Properties", "X-Fingerprint"]})
		self.buildnum = buildnum
		self.log = log
		self.fallback = fallback # PATCH p01: used when the scrape fails (core/bot.py build_number_fallback)
		self.profile = profile   # PATCH p01: core/client_profile.PROFILE
		self.on_build_number = on_build_number # PATCH p02: callable(int) called after a successful scrape (the bot saves it to data/state.json)

	# PATCH p02: the build number is found the way discord.py-self does it (discord/utils.py _get_build_number):
	# 1. GET https://discord.com/login, collect every  assets/<name>.js  script name  (regex  assets/([a-z0-9.]+)\.js)
	# 2. walk the scripts from the LAST to the first, GET each one and search  build_number:"(\d+)"; the first hit wins.
	# The old scrape took the 2nd-from-last script and read 6 characters after the text "buildNumber": that stopped matching
	# (IndexError) when Discord changed its bundles.
	ASSET_RE = re.compile(r'assets/([a-z0-9.]+)\.js')
	BUILD_PATTERNS = (
		re.compile(r'build_number:"(\d+)"'),                    # pattern used by discord.py-self
		re.compile(r'buildNumber["\']?\s*[:=]\s*["\']?(\d{5,7})'),  # older bundles
	)
	MAX_ASSETS = 8

	def _get(self, url, mods=None):
		# one attempt, short timeouts; a separate method so tests can replace the network
		res = Wrapper.sendRequest(self.editedS, 'get', url, headerModifications=mods or {}, timeout=(4, 6), attempts=1, log=False)
		if res is None:
			raise RuntimeError("no response from "+url)
		return res

	def _scrapeBuildNumber(self, deadline=None):
		extraMods = {"update":{"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate","Sec-Fetch-Site": "none"}}
		res = self._get("https://discord.com/login", extraMods)
		try:
			self.s.cookies.update(res.cookies)
		except Exception:
			pass
		assets = self.ASSET_RE.findall(res.text)
		if not assets:
			raise RuntimeError("no script assets found on discord.com/login")
		seen = set()
		order = []
		for a in reversed(assets): # duplicates removed, last script first
			if a not in seen:
				seen.add(a)
				order.append(a)
		for asset in order[:self.MAX_ASSETS]:
			if deadline is not None and time.monotonic() > deadline:
				raise RuntimeError("time budget used up while searching the scripts")
			body = self._get('https://discord.com/assets/'+asset+'.js').text # big file: never logged
			for pattern in self.BUILD_PATTERNS:
				m = pattern.search(body)
				if m:
					return int(m.group(1))
		raise RuntimeError("build number pattern not found in the first %d scripts" % min(len(order), self.MAX_ASSETS))

	def requestBuildNumber(self, total_timeout=10):
		# PATCH p01: never blocks startup for more than `total_timeout` seconds, single attempt,
		# any failure -> one WARNING and None (caller uses the fallback number).
		Logger.log("Retrieving Discord's build number...", None, self.log)
		result = {}
		started = time.monotonic()
		deadline = started + total_timeout - 0.5
		def work():
			try:
				result["n"] = self._scrapeBuildNumber(deadline)
			except Exception as e:
				result["err"] = e
		t = threading.Thread(target=work, name="build-number-scrape", daemon=True)
		t.start()
		t.join(total_timeout)
		if "n" in result:
			Logger.log('Discord is currently on build number '+str(result["n"]), None, self.log)
			_log.info("Discord client build number %s retrieved in %.1f s", result["n"], time.monotonic()-started) # PATCH p02
			if self.on_build_number is not None:
				try:
					self.on_build_number(result["n"])
				except Exception:
					_log.exception("saving the build number failed")
			return result["n"]
		if t.is_alive():
			reason = "timeout after %s s" % total_timeout
		else:
			reason = repr(result.get("err"))
		_log.warning("could not retrieve Discord build number (%s, %.1f s): using fallback %s", reason, time.monotonic()-started, self.fallback)
		return None

	def getSuperProperties(self, user_agent, locale):
		if self.profile:
			# PATCH p01: everything comes from one consistent profile
			sp = {
				"os": self.profile["os"],
				"browser": self.profile["browser"],
				"device": "",
				"system_locale": locale,
				"browser_user_agent": self.profile["user_agent"],
				"browser_version": self.profile["browser_version"],
				"os_version": self.profile["os_version"],
				"referrer": "",
				"referring_domain": "",
				"referrer_current": "",
				"referring_domain_current": "",
				"release_channel": "stable",
				"client_build_number": self.fallback,
				"client_event_source": None
			}
		else:
			import ua_parser.user_agent_parser # legacy path only
			parseduseragent = ua_parser.user_agent_parser.Parse(user_agent)
			browser_ver_list = [parseduseragent["user_agent"]["major"], parseduseragent["user_agent"]["minor"], parseduseragent["user_agent"]["patch"]]
			os_ver_list = [parseduseragent["os"]["major"], parseduseragent["os"]["minor"], parseduseragent["os"]["patch"]]
			sp = {
				"os": parseduseragent["os"]["family"],
				"browser": parseduseragent["user_agent"]["family"],
				"device": "",
				"system_locale": locale,
				"browser_user_agent": parseduseragent["string"],
				"browser_version": ".".join(filter(None, browser_ver_list)),
				"os_version": ".".join(filter(None, os_ver_list)),
				"referrer": "",
				"referring_domain": "",
				"referrer_current": "",
				"referring_domain_current": "",
				"release_channel": "stable",
				"client_build_number": self.fallback,
				"client_event_source": None
			}
		if locale == None:
			sp.pop("system_locale")
		if self.buildnum == "request":
			reqbuildnum = self.requestBuildNumber()
			if reqbuildnum != None:
				sp["client_build_number"] = reqbuildnum
		else:
			sp["client_build_number"] = int(self.buildnum)
		return sp

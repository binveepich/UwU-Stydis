import json
import inspect
import time
import requests

from .logger import LogLevel, Logger

# PATCH p01: every HTTP request gets a default (connect, read) timeout, otherwise a stalled
# connection blocks the calling thread forever.
DEFAULT_TIMEOUT = (10, 30)

class TimeoutSession(requests.Session):
	# PATCH p01: session that applies DEFAULT_TIMEOUT when the caller passed none
	def request(self, method, url, **kwargs):
		if kwargs.get("timeout") is None:
			kwargs["timeout"] = DEFAULT_TIMEOUT
		return super().request(method, url, **kwargs)

#functions for REST requests in Wrapper class
class Wrapper:
	#returns formatted log string and color for REST requests
	@staticmethod
	def logFormatter(function, data, part):
		# [+] (<class->function) Method -> url
		if part == "url":
			text = "{} -> {}".format(data[0].title(), data[1])
			color = LogLevel.SEND
		# [+] (<class->function) body
		elif part == "body":
			try:
				text = json.dumps(data)
			except:
				text = str(data)
			color = LogLevel.SEND
		# [+] (<class->function) Response <- response.text
		elif part == "response":
			text = "Response <- {}".format(data.encode('utf-8'))
			color = LogLevel.RECEIVE
		formatted = " [+] {} {}".format(function, text)
		return formatted, color

	#decompression for brotli
	@staticmethod
	def brdecompress(payload, log):
		try:
			import brotli
			data = brotli.decompress(payload)
			return data
		except:
			return payload

	#header modifications, like endpoints that don't need auth, superproperties, etc; also for updating headers like xfingerprint
	@staticmethod
	def editedReqSession(reqsession, headerModifications):
		edited = TimeoutSession() # PATCH p01: was requests.Session()
		edited.headers.update(reqsession.headers.copy())
		edited.proxies.update(reqsession.proxies.copy())
		edited.cookies.update(reqsession.cookies.copy())
		if headerModifications not in ({}, None):
			if "update" in headerModifications:
				edited.headers.update(headerModifications["update"])
			if "remove" in headerModifications:
				for header in headerModifications["remove"]:
					if header in edited.headers:
						del edited.headers[header]
		return edited

	#only for "Connection reset by peer" errors. Influenced by praw's retry code
	@staticmethod
	def retryLogic(reqMethod, url, data, log, attempts=3): # PATCH p01: attempts param
		remaining_attempts = attempts
		while True:
			try:
				return reqMethod(url=url, **data)
			except requests.exceptions.ConnectionError:
				if log:
					Logger.log("Connection reset by peer. Retrying...", None, log)
					time.sleep(0.3)
				remaining_attempts -= 1
				if remaining_attempts == 0:
					break
			except Exception:
				break
		return None

	#headerModifications = {"update":{}, "remove":[]}
	@staticmethod
	def sendRequest(reqsession, method, url, body=None, headerModifications=None, timeout=None, log=None, attempts=3):
		#https://stackoverflow.com/a/6794329/14776493 + ty dolfies
		# PATCH p22: no mutable default args. headerModifications is mutated below (['remove']), so the caller's dict is copied.
		if headerModifications:
			headerModifications = {
				k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
				for k, v in headerModifications.items()
			}
		else:
			headerModifications = {}
		if timeout is None:
			timeout = DEFAULT_TIMEOUT # PATCH p01: never wait forever
		if log is None:
			log = {"console":True, "file":False}
		#rest of stuff
		if hasattr(reqsession, method): #just checks if post, get, whatever is a valid requests method
			# 1. find function
			stack = inspect.stack(0) # PATCH p01: context=0, do not read source files on every request
			caller_self = stack[1][0].f_locals.get('self', 'module') if len(stack) > 1 else 'module'
			caller_func = stack[1][3] if len(stack) > 1 else '<module>'
			function_name = "({}->{})".format(str(caller_self).split(' ')[0], caller_func)
			# 2. edit request session if needed
			if body == None:
				if headerModifications.get('remove', None) == None:
					headerModifications['remove'] = ['Content-Type']
				elif 'Content-Type' not in headerModifications['remove']:
					headerModifications['remove'].append('Content-Type')

			s = Wrapper.editedReqSession(reqsession, headerModifications)
			# 3. log url
			text, color = Wrapper.logFormatter(function_name, [method, url], part="url")
			Logger.log(text, color, log)
			# 4. format body and log
			data = {} #now onto the body (if exists)
			if body != None:
				if isinstance(body, dict):
					data = {'data': json.dumps(body)}
				else:
					data = {'data': body}
				if log:
					text, color = Wrapper.logFormatter(function_name, body, part="body")
					Logger.log(text, color, log)
			# 5. put timeout in data if needed (when we don't want to wait for a response from discord)
			if timeout != None:
				data['timeout'] = timeout
			# 6. the request
			response = Wrapper.retryLogic(getattr(s, method), url, data, log, attempts)
			# 7. brotli decompression of response
			if response and response.headers.get('Content-Encoding') == "br": #decompression; gzip/deflate is automatically handled by requests module
				response._content = Wrapper.brdecompress(response.content, log)
			# 8. log response
			if response != None:
				text, color = Wrapper.logFormatter(function_name, response.text, part="response")
				Logger.log(text, color, log)
				# 9. update cookies
				reqsession.cookies.update(response.cookies)
			# 10. return response object with decompressed content
			return response
		else:
			Logger.log('Invalid request method.', None, log)

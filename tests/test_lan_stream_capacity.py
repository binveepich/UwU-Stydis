"""Exercise the LAN stream limit with Cheroot's real worker pool."""
import threading
import time

import requests
from cheroot import wsgi

from web import bot_state, server as dashboard
from web.lan import LanConfig, MAX_LOG_STREAMS, SERVER_WORKERS


def test_cheroot_reserves_workers_when_streams_are_full(monkeypatch):
    monkeypatch.setattr(dashboard, "SSE_KEEPALIVE_SECONDS", 0.1)
    lan = LanConfig("127.0.0.1", "unused", "unused", "test-password-long-enough")
    app = dashboard.create_app(lan=lan)

    # The test uses loopback HTTP, while the WSGI scheme represents the HTTPS
    # transport configured in production. It exercises Cheroot's actual pool.
    def https_environ(environ, start_response):
        environ["wsgi.url_scheme"] = "https"
        return app(environ, start_response)

    server = wsgi.Server(("127.0.0.1", 0), https_environ,
                         numthreads=SERVER_WORKERS, max=SERVER_WORKERS, accepted_queue_size=32)
    server.prepare()
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % server.bind_addr[1]
    origin = base.replace("http:", "https:")
    client = requests.Session()
    client.trust_env = False
    streams = []
    try:
        login = client.post(base + "/login", headers={"Origin": origin},
                            data={"password": lan.password}, allow_redirects=False, timeout=3)
        assert login.status_code == 303
        cookie = login.headers["Set-Cookie"].split(";", 1)[0]
        headers = {"Cookie": cookie}
        for _ in range(MAX_LOG_STREAMS):
            stream = client.get(base + "/api/logs/stream", headers=headers, stream=True, timeout=3)
            assert stream.status_code == 200
            streams.append(stream)

        for _ in range(SERVER_WORKERS):
            extra = client.get(base + "/api/logs/stream", headers=headers, timeout=3)
            assert extra.status_code == 503
            assert extra.json()["error"] == "too_many_log_streams"

        assert client.get(base + "/api/status", headers=headers, timeout=3).status_code == 200
        assert client.get(base + "/login", timeout=3).status_code == 200
        assert client.post(base + "/logout", headers={**headers, "Origin": origin},
                           allow_redirects=False, timeout=3).status_code == 303

        streams.pop().close()
        deadline = time.monotonic() + 5
        while True:
            bot_state.append_log("wake disconnected stream")
            replacement = client.get(base + "/api/logs/stream", headers=headers, stream=True, timeout=3)
            if replacement.status_code == 200:
                streams.append(replacement)
                break
            replacement.close()
            assert time.monotonic() < deadline, "disconnected stream did not release its worker slot"
            time.sleep(0.1)
    finally:
        app.extensions["dashboard_closing"].set()
        bot_state.close_log_streams()
        for stream in streams:
            stream.close()
        client.close()
        server.stop()
        thread.join(timeout=5)

import io
import json
import re
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from preview_dashboard import create_preview_app, emit, main, populate_fake_data, seed_log_history
from web import bot_state


class PreviewTest(unittest.TestCase):
    def setUp(self):
        populate_fake_data(7270)
        seed_log_history()
        self.client = create_preview_app().test_client()
        self.addCleanup(bot_state.reset)

    def settings(self, client=None):
        response = (client or self.client).get("/api/settings")
        self.assertEqual(response.status_code, 200)
        return {
            item["key"]: item["value"]
            for section in response.json
            for item in section["keys"]
        }

    def test_pages_and_assets(self):
        for path in ("/", "/settings"):
            with self.subTest(path=path):
                with self.client.get(path) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(b"Stydis Dashboard Preview", response.data)
        for name in ("motion.js", "app.js", "settings.js", "style.css"):
            with self.subTest(name=name):
                with self.client.get("/static/" + name) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.data)

    def test_reduced_motion_covers_pseudo_elements(self):
        with self.client.get("/static/style.css") as response:
            css = response.get_data(as_text=True)
        # Browsers drop pseudo-elements inside :is() and :where(), so such a rule silently misses them
        self.assertIsNone(re.search(r":(?:is|where)\([^)]*::", css))
        rule = css.split("@media (prefers-reduced-motion: reduce)")[1].split("{")[1]
        for part in ("*", "*::before", "*::after"):
            self.assertIn(':root:not([data-motion="full"]) ' + part, [item.strip() for item in rule.split(",")])

    def test_page_shows_the_current_number_of_settings(self):
        with self.client.get("/") as response:
            self.assertIn(("Tìm trong %d cài đặt" % len(self.settings())).encode(), response.data)

    def test_every_setting_has_vietnamese_text(self):
        with self.client.get("/static/settings-text.js") as response:
            text = response.get_data(as_text=True)
        missing = [key for key in self.settings()
                   if '"%s": [' % key not in text and "\n    %s: [" % key not in text]
        self.assertEqual(missing, [])

    def test_status_and_recent_logs_are_seeded(self):
        status = self.client.get("/api/status")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json["state"], "farming")

        logs = self.client.get("/api/logs?lines=3")
        self.assertEqual(logs.status_code, 200)
        self.assertEqual(len(logs.json["lines"]), 3)
        self.assertGreater(logs.json["total_lines"], 3)
        self.assertGreaterEqual(logs.json["last_seq"], 3)
        self.assertIsNone(logs.json["log_file"])

    def test_log_stream_sends_new_line_after_cursor(self):
        history = self.client.get("/api/logs").json
        run, _, seq = history["cursor"].partition(":")
        emit("INFO", "preview", "sample stream update")

        with self.client.get("/api/logs/stream", query_string={"after": history["cursor"]}, buffered=False) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/event-stream")
            chunks = iter(response.response)
            self.assertTrue(next(chunks).startswith(b"retry:"))
            frame = next(chunks)
            self.assertTrue(frame.endswith(b"\n\n"))
            event_id, event_data = frame.removesuffix(b"\n\n").splitlines()
            self.assertEqual(event_id, f"id: {run}:{int(seq) + 1}".encode())
            self.assertIn("sample stream update", json.loads(event_data.removeprefix(b"data: "))["line"])

    def test_reconnect_in_same_run_uses_header_and_preserves_repeated_lines(self):
        history = self.client.get("/api/logs").json
        run, _, seq = history["cursor"].partition(":")
        bot_state.append_log("already received")
        first = bot_state.append_log("repeated line")
        second = bot_state.append_log("repeated line")
        with self.client.get(
            "/api/logs/stream",
            query_string={"after": history["cursor"]},
            headers={"Last-Event-ID": f"{run}:{int(seq) + 1}"},
            buffered=False,
        ) as response:
            chunks = iter(response.response)
            next(chunks)
            for event_seq in (first, second):
                event = next(chunks)
                self.assertIn(f"id: {run}:{event_seq}\n".encode(), event)
                self.assertIn(b'"line": "repeated line"', event)

    def test_reconnect_resets_old_cursor_even_if_sequence_is_reused(self):
        old = self.client.get("/api/logs").json
        populate_fake_data(7270)
        seed_log_history()
        new = self.client.get("/api/logs").json
        self.assertEqual(old["last_seq"], new["last_seq"])
        self.assertNotEqual(old["cursor"], new["cursor"])
        with self.client.get(
            "/api/logs/stream", headers={"Last-Event-ID": old["cursor"]}, buffered=False,
        ) as response:
            chunks = iter(response.response)
            next(chunks)
            self.assertEqual(next(chunks), b"event: reset\ndata: {}\n\n")
            self.assertIsNone(next(chunks, None))

    def test_open_stream_reports_reset_without_reconnecting(self):
        cursor = self.client.get("/api/logs").json["cursor"]
        with self.client.get("/api/logs/stream", query_string={"after": cursor}, buffered=False) as response:
            chunks = iter(response.response)
            next(chunks)
            bot_state.reset()
            self.assertEqual(next(chunks), b"event: reset\ndata: {}\n\n")

    def test_valid_settings_survive_reload_only_for_current_preview(self):
        key = "reply_timeout_seconds"
        default = self.settings()[key]
        response = self.client.post("/api/settings", json={key: 12})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["applied"], [key])
        self.assertEqual(self.settings()[key], 12)
        self.assertEqual(self.settings(create_preview_app().test_client())[key], default)

    def test_mixed_settings_request_is_rejected_without_partial_change(self):
        key = "reply_timeout_seconds"
        default = self.settings()[key]
        for invalid in ({"token": "demo-value"}, {"dashboard.port": 0}):
            with self.subTest(invalid=invalid):
                response = self.client.post("/api/settings", json={key: 12, **invalid})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.settings()[key], default)
        self.assertNotIn("token", self.settings())

    def test_preview_accepts_only_loopback_host_headers(self):
        self.assertEqual(self.client.get("/", headers={"Host": "127.0.0.1:7270"}).status_code, 200)
        self.assertEqual(self.client.get("/api/status", headers={"Host": "preview.invalid"}).status_code, 400)

    def test_cli_binds_to_loopback_without_opening_browser(self):
        with (
            patch("preview_dashboard._make_server") as make_server,
            patch("preview_dashboard.threading.Thread"),
            patch("preview_dashboard.webbrowser.open") as open_browser,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["--port", "8080", "--no-browser"]), 0)
        self.assertEqual(make_server.call_args.args[:2], ("127.0.0.1", 8080))
        make_server.return_value.server_close.assert_called_once()
        open_browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()

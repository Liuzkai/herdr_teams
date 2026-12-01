"""Tests for quotas.py. Run from the repository root: python -m unittest -v"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import quotas

ROOT = Path(__file__).resolve().parent
NOW = dt.datetime(2026, 12, 1, 10, 5, tzinfo=dt.timezone.utc)
FRESH = "2026-12-01T10:00:00Z"
PAST = "2026-12-01T09:00:00Z"
FUTURE = "2026-12-01T13:00:00Z"


def snap(windows, captured=FRESH):
    return {"captured_at": captured, "windows": windows}


def fetched(windows, captured=FRESH):
    return {"data": snap(windows, captured), "error": None}


def make_config(codex_source=None):
    file_source = {"type": "file", "path": "unused.json"}
    return {
        "pools": {
            "codex": {"provider": "codex_app_server", "windows": ["5h", "weekly"],
                      "max_concurrency": 2, "source": codex_source or file_source},
            "gemini": {"provider": "gemini_cli", "windows": ["daily"],
                       "max_concurrency": 1, "source": dict(file_source)},
        },
        "routes": [
            {"name": "codex-high", "agent": "codex", "pool": "codex", "model": "large",
             "argv": ["codex", "exec", "--model", "{model}"], "roles": ["worker"],
             "difficulties": ["high"], "priority": 10},
            {"name": "gemini-any", "agent": "gemini", "pool": "gemini", "model": "small",
             "argv": ["gemini", "--model", "{model}"], "roles": ["worker", "reviewer"],
             "difficulties": ["*"], "priority": 20},
        ],
    }


def healthy():
    return {
        "codex": fetched({"5h": {"remaining": 10}, "weekly": {"status": "ok", "remaining": 99}}),
        "gemini": fetched({"daily": {"remaining": 5}}),
    }


class WindowStatusTests(unittest.TestCase):
    def test_positive_remaining_is_ok(self):
        self.assertEqual(quotas.window_status({"remaining": 3}, NOW), quotas.OK)

    def test_zero_remaining_is_exhausted(self):
        window = {"remaining": 0, "resets_at": FUTURE}
        self.assertEqual(quotas.window_status(window, NOW), quotas.EXHAUSTED)

    def test_exhausted_without_reset_time(self):
        self.assertEqual(quotas.window_status({"status": "exhausted"}, NOW), quotas.EXHAUSTED)

    def test_passed_reset_time_becomes_stale(self):
        window = {"status": "exhausted", "resets_at": PAST}
        self.assertEqual(quotas.window_status(window, NOW), quotas.STALE)

    def test_declared_stale_and_unknown(self):
        self.assertEqual(quotas.window_status({"status": "stale"}, NOW), quotas.STALE)
        self.assertEqual(quotas.window_status({"status": "unknown"}, NOW), quotas.UNKNOWN)

    def test_unrecognised_status_is_unknown(self):
        self.assertEqual(quotas.window_status({"status": "maybe", "remaining": 4}, NOW),
                         quotas.UNKNOWN)

    def test_missing_data_is_unknown(self):
        self.assertEqual(quotas.window_status({}, NOW), quotas.UNKNOWN)
        self.assertEqual(quotas.window_status(None, NOW), quotas.UNKNOWN)

    def test_boolean_is_not_a_count(self):
        self.assertEqual(quotas.window_status({"remaining": True}, NOW), quotas.UNKNOWN)


class EvaluatePoolTests(unittest.TestCase):
    def setUp(self):
        self.pool = make_config()["pools"]["codex"]

    def test_old_snapshot_marks_every_window_stale(self):
        state = quotas.evaluate_pool("codex", self.pool, fetched({
            "5h": {"remaining": 9}, "weekly": {"remaining": 9}}, captured=PAST), NOW)
        self.assertEqual(state["windows"], {"5h": quotas.STALE, "weekly": quotas.STALE})
        self.assertEqual(state["status"], quotas.BLOCKED)

    def test_missing_window_is_unknown(self):
        state = quotas.evaluate_pool("codex", self.pool, fetched({"5h": {"remaining": 3}}), NOW)
        self.assertEqual(state["windows"]["weekly"], quotas.UNKNOWN)
        self.assertEqual(state["status"], quotas.BLOCKED)

    def test_missing_captured_at_is_unknown(self):
        entry = {"data": {"windows": {"5h": {"remaining": 3}, "weekly": {"remaining": 3}}},
                 "error": None}
        state = quotas.evaluate_pool("codex", self.pool, entry, NOW)
        self.assertEqual(set(state["windows"].values()), {quotas.UNKNOWN})

    def test_failed_fetch_is_unknown_with_error(self):
        entry = {"data": None, "error": "command bridge: timed out"}
        state = quotas.evaluate_pool("codex", self.pool, entry, NOW)
        self.assertEqual(set(state["windows"].values()), {quotas.UNKNOWN})
        self.assertEqual(state["error"], "command bridge: timed out")

    def test_one_exhausted_window_blocks_pool(self):
        state = quotas.evaluate_pool("codex", self.pool, fetched({
            "5h": {"remaining": 9}, "weekly": {"status": "exhausted", "resets_at": FUTURE}}), NOW)
        self.assertEqual(state["windows"], {"5h": quotas.OK, "weekly": quotas.EXHAUSTED})
        self.assertEqual(state["status"], quotas.BLOCKED)


class SelectRouteTests(unittest.TestCase):
    def test_selects_highest_priority_route(self):
        route = quotas.select_route(make_config(), "worker", "high", {}, now=NOW,
                                    snapshots=healthy())
        self.assertEqual(route["route"], "codex-high")
        self.assertEqual(route["agent"], "codex")
        self.assertEqual(route["pool"], "codex")
        self.assertEqual(route["model"], "large")
        self.assertEqual(route["argv"], ["codex", "exec", "--model", "large"])
        self.assertIn("codex-high", route["reason"])
        self.assertEqual(route["rejected"], [])

    def test_falls_back_when_pool_window_exhausted(self):
        snaps = healthy()
        snaps["codex"] = fetched({"5h": {"status": "exhausted", "resets_at": FUTURE},
                                  "weekly": {"remaining": 9}})
        route = quotas.select_route(make_config(), "worker", "high", {}, now=NOW, snapshots=snaps)
        self.assertEqual(route["route"], "gemini-any")
        self.assertEqual(len(route["rejected"]), 1)
        self.assertIn("codex-high", route["rejected"][0])
        self.assertIn("5h=exhausted", route["rejected"][0])

    def test_stale_snapshot_is_not_routable(self):
        snaps = healthy()
        snaps["codex"] = fetched({"5h": {"remaining": 9}, "weekly": {"remaining": 9}}, captured=PAST)
        route = quotas.select_route(make_config(), "worker", "high", {}, now=NOW, snapshots=snaps)
        self.assertEqual(route["route"], "gemini-any")
        self.assertIn("stale", route["rejected"][0])

    def test_shared_account_concurrency_limit(self):
        route = quotas.select_route(make_config(), "worker", "high", {"codex": 2}, now=NOW,
                                    snapshots=healthy())
        self.assertEqual(route["route"], "gemini-any")
        self.assertIn("concurrency full (2/2)", route["rejected"][0])

    def test_reason_counts_the_new_run(self):
        route = quotas.select_route(make_config(), "worker", "high", {"codex": 1}, now=NOW,
                                    snapshots=healthy())
        self.assertEqual(route["route"], "codex-high")
        self.assertIn("concurrency 2/2", route["reason"])

    def test_no_eligible_route_raises_with_reasons(self):
        snaps = {"codex": fetched({"5h": {"remaining": 0, "resets_at": FUTURE},
                                   "weekly": {"remaining": 9}}),
                 "gemini": fetched({"daily": {"remaining": 0, "resets_at": FUTURE}})}
        with self.assertRaises(ValueError) as ctx:
            quotas.select_route(make_config(), "worker", "high", {}, now=NOW, snapshots=snaps)
        self.assertIn("codex-high", str(ctx.exception))
        self.assertIn("gemini-any", str(ctx.exception))

    def test_unknown_role_raises(self):
        with self.assertRaises(ValueError):
            quotas.select_route(make_config(), "auditor", "high", {}, now=NOW, snapshots=healthy())

    def test_invalid_occupied_raises(self):
        for bad in ({"nope": 1}, {"codex": -1}, {"codex": True}, ["codex"]):
            with self.subTest(occupied=bad), self.assertRaises(ValueError):
                quotas.select_route(make_config(), "worker", "high", bad, now=NOW,
                                    snapshots=healthy())

    def test_naive_now_raises(self):
        with self.assertRaises(ValueError):
            quotas.select_route(make_config(), "worker", "high", {}, now=dt.datetime(2026, 1, 1),
                                snapshots=healthy())

    def test_returned_route_is_detached_from_config(self):
        config = make_config()
        route = quotas.select_route(config, "worker", "high", {}, now=NOW, snapshots=healthy())
        route["argv"].append("mutated")
        self.assertEqual(config["routes"][0]["argv"], ["codex", "exec", "--model", "{model}"])

    def test_file_bridge_used_when_snapshots_not_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.json"
            path.write_text(json.dumps(snap({"5h": {"remaining": 4}, "weekly": {"remaining": 4}})),
                            encoding="utf-8")
            config = make_config({"type": "file", "path": str(path)})
            route = quotas.select_route(config, "worker", "high", {}, now=NOW)
        self.assertEqual(route["route"], "codex-high")


class ValidateConfigTests(unittest.TestCase):
    def assertInvalid(self, mutate):
        config = make_config()
        mutate(config)
        with self.assertRaises(ValueError):
            quotas.validate_config(config)

    def test_valid_config_passes(self):
        config = make_config()
        self.assertIs(quotas.validate_config(config), config)

    def test_credential_keys_rejected(self):
        self.assertInvalid(lambda c: c["pools"]["codex"].update(api_key="x"))
        self.assertInvalid(lambda c: c["pools"]["codex"]["source"].update(token="x"))

    def test_userinfo_in_url_rejected(self):
        self.assertInvalid(lambda c: c["pools"]["codex"].update(
            source={"type": "http", "url": "http://user:pw@127.0.0.1:1/q"}))

    def test_non_http_scheme_rejected(self):
        self.assertInvalid(lambda c: c["pools"]["codex"].update(
            source={"type": "http", "url": "file:///tmp/x"}))

    def test_unknown_provider_and_bridge_rejected(self):
        self.assertInvalid(lambda c: c["pools"]["codex"].update(provider="mystery"))
        self.assertInvalid(lambda c: c["pools"]["codex"].update(source={"type": "ssh"}))

    def test_route_must_reference_pool(self):
        self.assertInvalid(lambda c: c["routes"][0].update(pool="missing"))

    def test_argv_must_be_string_list(self):
        self.assertInvalid(lambda c: c["routes"][0].update(argv=["codex", 3]))

    def test_duplicate_route_names_rejected(self):
        self.assertInvalid(lambda c: c["routes"][1].update(name="codex-high"))

    def test_zero_concurrency_rejected(self):
        self.assertInvalid(lambda c: c["pools"]["codex"].update(max_concurrency=0))


class BridgeTests(unittest.TestCase):
    def test_missing_file_is_unknown_and_safe(self):
        config = make_config({"type": "file", "path": "does/not/exist.json"})
        result = quotas.collect_snapshots(config, ["codex"])
        self.assertIsNone(result["codex"]["data"])
        self.assertTrue(result["codex"]["error"].startswith("file bridge"))

    def test_command_bridge_reads_stdout_json(self):
        code = "import json; print(json.dumps(%s))" % json.dumps(snap({"5h": {"remaining": 4}}))
        config = make_config({"type": "command", "argv": [sys.executable, "-c", code]})
        result = quotas.collect_snapshots(config, ["codex"])
        self.assertIsNone(result["codex"]["error"])
        self.assertEqual(result["codex"]["data"]["windows"]["5h"]["remaining"], 4)

    def test_command_failure_does_not_leak_stderr(self):
        code = "import sys; sys.stderr.write('NOT_A_REAL_SECRET_MARKER'); sys.exit(3)"
        config = make_config({"type": "command", "argv": [sys.executable, "-c", code]})
        error = quotas.collect_snapshots(config, ["codex"])["codex"]["error"]
        self.assertEqual(error, "command bridge: exited with status 3")
        self.assertNotIn("NOT_A_REAL_SECRET_MARKER", error)

    def test_command_timeout_is_unknown(self):
        code = "import time; time.sleep(5)"
        config = make_config({"type": "command", "argv": [sys.executable, "-c", code],
                              "timeout_s": 0.5})
        self.assertEqual(quotas.collect_snapshots(config, ["codex"])["codex"]["error"],
                         "command bridge: timed out")

    def test_invalid_json_is_unknown(self):
        config = make_config({"type": "command", "argv": [sys.executable, "-c", "print('nope')"]})
        self.assertEqual(quotas.collect_snapshots(config, ["codex"])["codex"]["error"],
                         "bridge returned invalid JSON")

    def test_http_bridge_reads_local_endpoint(self):
        body = json.dumps(snap({"5h": {"remaining": 7}})).encode()
        with serve(200, body) as url:
            config = make_config({"type": "http", "url": url, "timeout_s": 5})
            result = quotas.collect_snapshots(config, ["codex"])
        self.assertIsNone(result["codex"]["error"])
        self.assertEqual(result["codex"]["data"]["windows"]["5h"]["remaining"], 7)

    def test_http_error_status_is_unknown(self):
        with serve(500, b"{}") as url:
            config = make_config({"type": "http", "url": url, "timeout_s": 5})
            self.assertEqual(quotas.collect_snapshots(config, ["codex"])["codex"]["error"],
                             "http bridge: request failed")


class _Handler(BaseHTTPRequestHandler):
    reply_status = 200
    reply_body = b"{}"

    def do_GET(self):
        self.send_response(self.reply_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.reply_body)))
        self.end_headers()
        self.wfile.write(self.reply_body)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def serve(status, body):
    handler = type("Handler", (_Handler,), {"reply_status": status, "reply_body": body})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/quota"
    finally:
        server.shutdown()
        server.server_close()


class ExampleConfigTests(unittest.TestCase):
    def setUp(self):
        self.config = quotas.load_config(ROOT / "config.example.json")

    def select(self, role, difficulty, occupied=None):
        return quotas.select_route(self.config, role, difficulty, occupied or {}, now=NOW)

    def test_high_difficulty_uses_codex(self):
        self.assertEqual(self.select("worker", "high")["route"], "codex-high")

    def test_low_difficulty_with_one_codex_run_uses_standard(self):
        route = self.select("worker", "low", {"codex-main": 1})
        self.assertEqual(route["route"], "codex-standard")
        self.assertEqual(route["argv"], ["codex", "exec", "--model", "example-small"])

    def test_all_pools_blocked_raises(self):
        with self.assertRaises(ValueError):
            self.select("worker", "high", {"codex-main": 2})

    def test_stale_fixture_is_reported(self):
        states = quotas.evaluate_pools(self.config, now=NOW, names=["cc-switch-pool"])
        self.assertEqual(states["cc-switch-pool"]["windows"]["5h"], quotas.STALE)

    def test_cli_prints_route(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = quotas.main(["--config", str(ROOT / "config.example.json"), "--role", "worker",
                                "--difficulty", "high", "--now", "2026-12-01T10:05:00Z"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["route"], "codex-high")

    def test_cli_error_exit_code(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = quotas.main(["--config", str(ROOT / "config.example.json"), "--role", "worker",
                                "--difficulty", "high", "--occupied", '{"codex-main": 2}',
                                "--now", "2026-12-01T10:05:00Z"])
        self.assertEqual(code, 2)
        self.assertIn("no eligible route", err.getvalue())


if __name__ == "__main__":
    unittest.main()

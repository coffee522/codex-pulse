import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codexpulse import AppServer, PulseError, Settings, State, decide, model_available, ping, poll, read_quota

NOW = 1_800_000_000
WINDOW = 18_000
WEEK = 10_080


def window(minutes, used, reset):
    return {"windowDurationMins": minutes, "usedPercent": used, "resetsAt": reset}


def payload(reset=NOW + 600, short=20, weekly=30):
    return {"rateLimitsByLimitId": {"codex": {
        "limitId": "codex",
        "primary": window(WEEK, weekly, NOW + 86_400),
        "secondary": window(300, short, reset),
    }}}


class AllowanceTests(unittest.TestCase):
    def test_duration_identifies_reversed_windows_and_legacy_response(self):
        data = payload()
        modern = read_quota(data)
        legacy = read_quota({"rateLimits": data["rateLimitsByLimitId"]["codex"]})
        self.assertEqual(modern, legacy)
        self.assertEqual(modern.windows["codex", 300].used, 20)
        self.assertEqual(modern.windows["codex", WEEK].used, 30)
        self.assertIsNone(modern.blocker(NOW))

    def test_additional_bucket_never_replaces_primary_and_can_block(self):
        data = payload()
        data["rateLimitsByLimitId"]["model_pool"] = {"primary": window(300, 1, NOW + 20)}
        quota = read_quota(data)
        self.assertIn(("model_pool", 300), quota.windows)
        self.assertIsNone(quota.blocker(NOW))
        data["rateLimitsByLimitId"]["model_pool"]["primary"]["usedPercent"] = 100
        self.assertIn("reached", read_quota(data).blocker(NOW))
        del data["rateLimitsByLimitId"]["codex"]
        self.assertIn("missing", read_quota({"rateLimitsByLimitId": {}}).blocker(NOW))

    def test_invalid_fields_unknown_windows_and_ambiguous_windows(self):
        for value in (
            None, {}, window(15, 3, NOW), window(300, True, NOW), window(300, float("nan"), NOW),
            window(300, 5, None), window(WEEK, 10, NOW + 20), window(300, 5, 10**25),
        ):
            with self.subTest(value=value):
                data = payload()
                data["rateLimitsByLimitId"]["codex"]["secondary"] = value
                self.assertIsNotNone(read_quota(data).blocker(NOW))

    def test_server_status_blocks(self):
        data = payload()
        data["rateLimitsByLimitId"]["codex"]["rateLimitReachedType"] = "future_server_value"
        self.assertIn("reached", read_quota(data).blocker(NOW))

    def test_wait_then_rollover_once(self):
        reset = NOW + 600
        armed, candidate, _ = decide(read_quota(payload(reset)), State(), NOW)
        self.assertEqual(armed.observed_reset, reset)
        self.assertIsNone(candidate)
        for now, data in (
            (reset - 1, payload(reset, 0)), (reset + 20, payload(reset + WINDOW, 0)),
            (reset + 90, payload(reset, 0)), (reset + 90, payload(reset + WINDOW, 1)),
            (reset + 90, payload(reset + 1000, 0)), (reset + 1900, payload(reset + WINDOW, 0)),
        ):
            with self.subTest(now=now, data=data):
                self.assertIsNone(decide(read_quota(data), armed, now)[1])
        fresh = read_quota(payload(reset + WINDOW, 0))
        after, candidate, _ = decide(fresh, armed, reset + 90)
        self.assertEqual(candidate, reset)
        self.assertEqual(after.handled_reset, reset)
        self.assertIsNone(decide(fresh, after, reset + 120)[1])
        self.assertIsNone(decide(fresh, State(), reset + 120)[1])

    def test_weekly_exhaustion_and_short_retry_cooldown(self):
        reset = NOW + 600
        state, candidate, reason = decide(read_quota(payload(reset + WINDOW, 0, 100)), State(reset), reset + 90)
        self.assertIsNone(candidate)
        self.assertEqual(state.handled_reset, reset)
        self.assertIn("weekly allowance exhausted", reason)
        self.assertIsNone(decide(read_quota(payload(reset + WINDOW, 0)), State(reset, 0, NOW), reset + 90)[1])

    def test_state_survives_restart_and_fails_closed_on_corruption(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "schedule.json")
            self.assertEqual(State.load(path), State())
            State(0, NOW, NOW + 90).save(path)
            self.assertEqual(State.load(path), State(0, NOW, NOW + 90))
            path.write_text(json.dumps({"observed_reset": True}), encoding="utf-8")
            with self.assertRaisesRegex(PulseError, "Invalid scheduling state"):
                State.load(path)


class TransportTests(unittest.TestCase):
    def app_server(self, mode, stop=None):
        fake = Path(__file__).with_name("fake_codex.py")
        return AppServer([sys.executable, str(fake), mode], None, 0.3, stop or threading.Event())

    def test_handshake_notifications_and_wrong_id(self):
        with self.app_server("ok") as server:
            self.assertEqual(server.call("account/read", {"refreshToken": False}), {"account": None})
            self.assertEqual(server.call("account/rateLimits/read"), {"rateLimits": {}})
        self.assertIsNotNone(server.proc.returncode)

    def test_failure_timeout_bad_json_and_eof(self):
        for mode, message in (("error", "failed in Codex"), ("timeout", "timed out"),
                              ("malformed", "malformed"), ("eof", "ended")):
            with self.subTest(mode=mode), self.app_server(mode) as server:
                with self.assertRaisesRegex(PulseError, message) as error:
                    server.call("account/rateLimits/read")
                self.assertNotIn("private-test-value", str(error.exception))
            self.assertIsNotNone(server.proc.returncode)

    def test_stop_cancels_rpc(self):
        stop = threading.Event()
        with self.app_server("timeout", stop) as server:
            stop.set()
            with self.assertRaisesRegex(PulseError, "Stopping"):
                server.call("account/rateLimits/read")


class PollTests(unittest.TestCase):
    def setUp(self):
        self.reset = NOW + 600
        self.settings = Settings.read({"CODEXPULSE_PING_ENABLED": "true"})
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name, "schedule.json")
        self.stop = threading.Event()

    def test_disabled_and_logged_out_never_run_model(self):
        fake = Mock()
        fake.__enter__ = Mock(return_value=fake)
        fake.__exit__ = Mock(return_value=None)
        fake.call.side_effect = [{"account": {"type": "chatgpt"}}, payload(), {"account": None}]
        with patch("codexpulse.AppServer", return_value=fake), patch("codexpulse.ping") as run:
            poll(Settings.read({}), self.directory.name, self.path, self.stop)
            self.assertFalse(self.path.exists())
            with self.assertRaisesRegex(PulseError, "login required"):
                poll(self.settings, self.directory.name, self.path, self.stop)
            run.assert_not_called()
        self.assertEqual([call.args[0] for call in fake.call.call_args_list],
                         ["account/read", "account/rateLimits/read", "account/read"])

    def test_attempt_persisted_before_failure_and_not_repeated(self):
        State(self.reset).save(self.path)
        fresh = payload(self.reset + WINDOW, 0)
        fake = Mock()
        fake.__enter__ = Mock(return_value=fake)
        fake.__exit__ = Mock(return_value=None)
        account = {"account": {"type": "chatgpt"}}
        fake.call.side_effect = [account, fresh, fresh, account, fresh]

        def fail(*args):
            self.assertEqual(State.load(self.path), State(0, self.reset, self.reset + 90))
            raise PulseError("simulated model failure")

        with patch("codexpulse.AppServer", return_value=fake), patch("codexpulse.model_available", return_value=True), \
             patch("codexpulse.time.time", return_value=self.reset + 90), patch("codexpulse.ping", side_effect=fail) as run:
            with self.assertRaisesRegex(PulseError, "simulated model failure"):
                poll(self.settings, self.directory.name, self.path, self.stop)
            poll(self.settings, self.directory.name, self.path, self.stop)
            run.assert_called_once()

    def test_model_list_paginates_and_rejects_unsupported_effort(self):
        server = Mock()
        entry = {"model": "gpt-6-luna", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
        server.call.side_effect = [{"data": [], "nextCursor": "next"}, {"data": [entry]}, {"data": [entry]}]
        self.assertTrue(model_available(server, "gpt-6-luna", "low"))
        self.assertEqual(server.call.call_args.args[1]["cursor"], "next")
        self.assertFalse(model_available(server, "gpt-6-luna", "high"))

    def test_preflight_allowance_change_or_missing_model_skips_ping(self):
        for available in (False, True):
            with self.subTest(available=available):
                State(self.reset).save(self.path)
                fake = Mock()
                fake.__enter__ = Mock(return_value=fake)
                fake.__exit__ = Mock(return_value=None)
                fake.call.side_effect = [
                    {"account": {"type": "chatgpt"}}, payload(self.reset + WINDOW, 0),
                    payload(self.reset + WINDOW, 0, weekly=100),
                ]
                with patch("codexpulse.AppServer", return_value=fake), patch("codexpulse.ping") as run, \
                     patch("codexpulse.time.time", return_value=self.reset + 90), \
                     patch("codexpulse.model_available", return_value=available):
                    if available:
                        poll(self.settings, self.directory.name, self.path, self.stop)
                    else:
                        with self.assertRaisesRegex(PulseError, "unavailable"):
                            poll(self.settings, self.directory.name, self.path, self.stop)
                run.assert_not_called()
                self.assertEqual(State.load(self.path).handled_reset, self.reset)

    def test_real_subprocess_pong_failure_and_timeout(self):
        for script, error in (("print('Pong')", None), ("print('unexpected-data'); raise SystemExit(1)", "Ping failed"),
                              ("import time; time.sleep(30)", "Ping timed out")):
            with self.subTest(script=script), patch("codexpulse.ping_command", return_value=[sys.executable, "-c", script]):
                settings = Settings.read({"CODEXPULSE_PING_TIMEOUT_SECONDS": "1"})
                if error:
                    with self.assertRaisesRegex(PulseError, error):
                        ping(settings, self.directory.name, self.stop)
                else:
                    ping(settings, self.directory.name, self.stop)

    def test_defaults_environment_overrides_and_invalid_input(self):
        default = Settings.read({})
        self.assertEqual(default, Settings(180, False, "gpt-6-luna", "low", 15, 60))
        self.assertEqual(Settings.read({
            "CODEXPULSE_INTERVAL_SECONDS": "30", "CODEXPULSE_PING_ENABLED": "TRUE",
            "CODEXPULSE_MODEL": "test-model", "CODEXPULSE_REASONING_EFFORT": "medium",
            "CODEXPULSE_RPC_TIMEOUT_SECONDS": "4", "CODEXPULSE_PING_TIMEOUT_SECONDS": "9",
        }), Settings(30, True, "test-model", "medium", 4, 9))
        for key, value in (("CODEXPULSE_INTERVAL_SECONDS", "0"), ("CODEXPULSE_MODEL", "--oss"),
                           ("CODEXPULSE_REASONING_EFFORT", "all"), ("CODEXPULSE_PING_ENABLED", "yes")):
            with self.subTest(key=key), self.assertRaises(PulseError):
                Settings.read({key: value})

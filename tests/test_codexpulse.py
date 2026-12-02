import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from codexpulse import AppServer, PulseError, Settings, State, decide, model_available, ping, poll, read_quota

NOW = 1_800_000_000
WINDOW = 18_000
WEEK = 10_080
NAS_LOG = (
    ("17:58:05", 100, "18:01:06"),
    ("18:01:05", 100, "18:01:06"),
    ("18:04:06", 0, "23:04:05"),
    ("18:07:06", 0, "23:07:05"),
    ("18:10:06", 0, "23:10:06"),
    ("18:16:06", 0, "23:16:06"),
    ("18:25:05", 0, "23:25:05"),
    ("18:31:05", 0, "23:31:05"),
    ("18:34:46", 0, "23:34:46"),
)


def window(minutes, used, reset):
    return {"windowDurationMins": minutes, "usedPercent": used, "resetsAt": reset}


def payload(reset=NOW + 600, short=20, weekly=30, weekly_reset=NOW + 86_400):
    return {"rateLimitsByLimitId": {"codex": {
        "limitId": "codex",
        "primary": window(WEEK, weekly, weekly_reset),
        "secondary": window(300, short, reset),
    }}}


def nas_sample(entry):
    at, used, reset = entry
    at = int(datetime.fromisoformat(f"2026-12-02T{at}+08:00").timestamp())
    reset = int(datetime.fromisoformat(f"2026-12-02T{reset}+08:00").timestamp())
    week = int(datetime.fromisoformat("2026-12-09T13:01:06+08:00").timestamp())
    return at, payload(reset, used, 16, week)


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
        data["rateLimitsByLimitId"]["model_pool"] = {"primary": window(15, 1, NOW + 20)}
        quota = read_quota(data)
        self.assertIn(("model_pool", 15), quota.windows)
        self.assertIsNone(quota.blocker(NOW))
        self.assertIn("stale", quota.blocker(NOW + 20))
        data["rateLimitsByLimitId"]["model_pool"]["primary"]["usedPercent"] = 100
        self.assertIn("reached", read_quota(data).blocker(NOW))
        data["rateLimitsByLimitId"]["model_pool"]["primary"]["resetsAt"] = None
        self.assertIn("unsupported", read_quota(data).blocker(NOW))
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
        armed, reason = decide(read_quota(payload(reset)), State(), NOW)
        self.assertEqual(armed.observed_reset, reset)
        self.assertIn("in use", reason)
        samples = [
            (reset - 1, payload(reset, 0)),
            (reset + 20, payload(reset, 0)),
            (reset + 90, payload(reset + 90 + WINDOW, 0)),
        ]
        for now, data in samples:
            armed, reason = decide(read_quota(data), armed, now)
            self.assertIsNotNone(reason)
        now = reset + 270
        _, reason = decide(read_quota(payload(now + WINDOW, 0)), armed, now)
        self.assertIsNone(reason)

    def test_weekly_exhaustion_and_short_retry_cooldown(self):
        state = State(observed_reset=NOW - 300, handled_reset=NOW - 900, last_attempt=NOW - 900,
                      zero_at=NOW - 180, zero_reset=NOW - 180 + WINDOW)
        saved, reason = decide(read_quota(payload(NOW + WINDOW, 0, 100)), state, NOW)
        self.assertIn("weekly allowance exhausted", reason)
        self.assertEqual(saved.zero_at, 0)
        _, reason = decide(read_quota(payload(NOW + WINDOW, 0)), state, NOW)
        self.assertIn("minimum interval", reason)

    def test_fixed_zero_and_in_use_are_never_eligible(self):
        fixed = NOW + WINDOW
        for used in (0, 1):
            state = State()
            for offset in (0, 180, 360, 540, 720):
                state, reason = decide(read_quota(payload(fixed, used)), state, NOW + offset)
                self.assertIsNotNone(reason)
            self.assertEqual(state.observed_reset, fixed)
        for offset in (WINDOW + 90, WINDOW + 270):
            now = NOW + offset
            state, reason = decide(read_quota(payload(now + WINDOW, 0)), state, now)
        self.assertIsNone(reason)

    def test_short_poll_interval_requires_separated_samples(self):
        state = State()
        for offset in range(31):
            now = NOW + offset
            state, reason = decide(read_quota(payload(now + WINDOW, 0)), state, now)
            self.assertEqual(reason is None, offset == 30)

    def test_state_survives_restart_and_fails_closed_on_corruption(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "schedule.json")
            self.assertEqual(State.load(path), State())
            State(0, NOW, NOW + 90).save(path)
            self.assertEqual(State.load(path), State(0, NOW, NOW + 90))
            path.write_text(json.dumps({"observed_reset": NOW + WINDOW, "handled_reset": NOW, "last_attempt": NOW}),
                            encoding="utf-8")
            self.assertEqual(State.load(path), State(NOW + WINDOW, NOW, NOW))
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

    def poll_at(self, now, first, refreshed=None, *, enabled=True, available=True, elapsed=0):
        fake = Mock()
        fake.__enter__ = Mock(return_value=fake)
        fake.__exit__ = Mock(return_value=None)
        entry = {"model": "gpt-6-luna", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
        rates = iter([first, refreshed] if refreshed is not None else [first])
        fake.call.side_effect = lambda method, *args: {
            "account/read": lambda: {"account": {"type": "chatgpt"}},
            "account/rateLimits/read": lambda: next(rates),
            "model/list": lambda: {"data": [entry] if available else []},
        }[method]()
        with patch("codexpulse.AppServer", return_value=fake), patch("codexpulse.time") as clock:
            clock.time.side_effect = [now, now, now + elapsed]
            clock.monotonic.side_effect = [0, 0, elapsed]
            poll(self.settings if enabled else Settings.read({}), self.directory.name, self.path, self.stop)
        return [call.args[0] for call in fake.call.call_args_list]

    def test_first_enable_after_nas_rollover_without_any_state(self):
        now, first = nas_sample(NAS_LOG[-1])
        self.assertFalse(self.path.exists())
        with patch("codexpulse.ping") as run:
            calls = self.poll_at(now, first)
            self.assertNotIn("model/list", calls)
            run.assert_not_called()
            next_poll = now + 180
            first = payload(next_poll + WINDOW, 0, 16, next_poll + 585_000)
            refreshed = payload(next_poll + WINDOW + 3, 0, 16, next_poll + 585_001)
            calls = self.poll_at(next_poll, first, refreshed, elapsed=4)
            self.assertEqual(calls.count("account/rateLimits/read"), 2)
            run.assert_called_once()
            self.assertEqual(State.load(self.path).last_attempt, next_poll + 4)

    def test_nas_log_monitoring_records_boundary_and_enable_is_single_attempt(self):
        with patch("codexpulse.ping") as run:
            for entry in NAS_LOG[:-1]:
                self.poll_at(*nas_sample(entry), enabled=False)
            boundary = nas_sample(NAS_LOG[0])[1]["rateLimitsByLimitId"]["codex"]["secondary"]["resetsAt"]
            self.assertEqual(State.load(self.path).observed_reset, boundary)
            run.assert_not_called()
            now, first = nas_sample(NAS_LOG[-1])
            self.poll_at(now, first, first)
            run.assert_called_once()
            for entry in range(1, 240):
                later = now + 180 * entry
                self.poll_at(later, payload(later + WINDOW, 0, 16, later + 580_000))
            run.assert_called_once()

    def test_natural_rollover_after_legacy_attempt_with_fixed_zero(self):
        self.path.write_text(json.dumps({"observed_reset": 0, "handled_reset": NOW - 180,
                                         "last_attempt": NOW}), encoding="utf-8")
        with patch("codexpulse.ping") as run:
            for offset in (180, 360, 540):
                self.poll_at(NOW + offset, payload(NOW + WINDOW, 0))
            self.assertEqual(State.load(self.path).observed_reset, NOW + WINDOW)
            for offset in (WINDOW + 90, WINDOW + 270):
                now = NOW + offset
                self.poll_at(now, payload(now + WINDOW, 0), payload(now + WINDOW, 0))
            run.assert_called_once()

    def test_disabled_and_logged_out_never_run_model(self):
        with patch("codexpulse.ping") as run:
            self.assertEqual(self.poll_at(NOW, payload(), enabled=False), ["account/read", "account/rateLimits/read"])
            self.assertEqual(State.load(self.path).observed_reset, self.reset)
            fake = Mock()
            fake.__enter__ = Mock(return_value=fake)
            fake.__exit__ = Mock(return_value=None)
            fake.call.return_value = {"account": None}
            with patch("codexpulse.AppServer", return_value=fake):
                with self.assertRaisesRegex(PulseError, "login required"):
                    poll(self.settings, self.directory.name, self.path, self.stop)
            fake.call.assert_called_once_with("account/read", {"refreshToken": False})
            run.assert_not_called()

    def test_attempt_persisted_before_failure_and_not_repeated(self):
        attempt = NOW + 180
        for message in ("simulated model failure", "Ping timed out"):
            with self.subTest(message=message):
                self.path.unlink(missing_ok=True)
                self.poll_at(NOW, payload(NOW + WINDOW, 0))
                fresh = payload(attempt + WINDOW, 0)

                def fail(*args):
                    self.assertEqual(State.load(self.path), State(0, attempt, attempt))
                    raise PulseError(message)

                with patch("codexpulse.ping", side_effect=fail) as run:
                    with self.assertRaisesRegex(PulseError, message):
                        self.poll_at(attempt, fresh, fresh)
                    for delay in (180, 360, WINDOW + 180, WINDOW + 360):
                        now = attempt + delay
                        self.poll_at(now, payload(now + WINDOW, 0))
                    run.assert_called_once()

    def test_model_list_paginates_and_rejects_unsupported_effort(self):
        server = Mock()
        entry = {"model": "gpt-6-luna", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
        server.call.side_effect = [{"data": [], "nextCursor": "next"}, {"data": [entry]}, {"data": [entry]}]
        self.assertTrue(model_available(server, "gpt-6-luna", "low"))
        self.assertEqual(server.call.call_args.args[1]["cursor"], "next")
        self.assertFalse(model_available(server, "gpt-6-luna", "high"))

    def test_preflight_allowance_change_or_missing_model_skips_ping(self):
        now = NOW + 180
        for reason, refreshed, elapsed in (
            ("weekly exhaustion", payload(now + WINDOW, 0, weekly=100), 0),
            ("new short-window usage", payload(now + WINDOW, 1), 0),
            ("fixed active deadline", payload(now + WINDOW - 180, 0), 0),
            ("deadline stopped moving", payload(now + WINDOW, 0), 12),
            ("model unavailable", None, 0),
        ):
            with self.subTest(reason=reason), patch("codexpulse.ping") as run:
                State(zero_at=NOW, zero_reset=NOW + WINDOW).save(self.path)
                if refreshed is None:
                    with self.assertRaisesRegex(PulseError, "unavailable"):
                        self.poll_at(now, payload(now + WINDOW, 0), available=False)
                else:
                    self.poll_at(now, payload(now + WINDOW, 0), refreshed, elapsed=elapsed)
                run.assert_not_called()
                self.assertEqual(State.load(self.path).last_attempt, 0)
                if reason == "new short-window usage":
                    self.assertEqual(State.load(self.path).observed_reset, now + WINDOW)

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

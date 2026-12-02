"""Monitor Codex allowance via the official App Server."""

import json
import logging
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

VERSION = "0.1.1"
SHORT = 300
SHORT_SECONDS = SHORT * 60
WEEK = 10080
GRACE = 60
MAX_RESET_DELAY = 1800
MIN_IDLE_OBSERVATION = 30
MIN_FIXED_OBSERVATION = 300
RESET_JITTER = 5
LOG = logging.getLogger("codexpulse")
AUTH_CONFIG = ("-c", 'cli_auth_credentials_store="file"', "-c", 'forced_login_method="chatgpt"')
PROMPT = "Reply with exactly Pong. Do not use any tools or do anything else."


class PulseError(Exception):
    """An error with a message safe to log."""


@dataclass(frozen=True)
class Settings:
    interval: int
    enabled: bool
    model: str
    effort: str
    rpc_timeout: int
    ping_timeout: int

    @classmethod
    def read(cls, env):
        def seconds(key, default):
            value = env.get(key, str(default))
            if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 86400:
                raise PulseError(f"{key} must be an integer from 1 to 86400")
            return int(value)

        enabled = env.get("CODEXPULSE_PING_ENABLED", "false").lower()
        if enabled not in {"true", "false"}:
            raise PulseError("CODEXPULSE_PING_ENABLED must be true or false")
        model = env.get("CODEXPULSE_MODEL", "gpt-6-luna")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", model):
            raise PulseError("CODEXPULSE_MODEL must be a model identifier")
        effort = env.get("CODEXPULSE_REASONING_EFFORT", "low")
        if effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
            raise PulseError("CODEXPULSE_REASONING_EFFORT is invalid")
        return cls(
            seconds("CODEXPULSE_INTERVAL_SECONDS", 180), enabled == "true", model, effort,
            seconds("CODEXPULSE_RPC_TIMEOUT_SECONDS", 15), seconds("CODEXPULSE_PING_TIMEOUT_SECONDS", 60),
        )


def terminate(proc):
    # The CLI can start helpers. In Linux, terminate its entire process group.
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        if os.name != "posix":
            proc.kill()
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


class AppServer:
    def __init__(self, command, cwd, timeout, stop):
        self.command, self.cwd, self.timeout, self.stop = command, cwd, timeout, stop
        self.inbox = queue.Queue()
        self.next_id = 0

    def __enter__(self):
        self.proc = subprocess.Popen(
            self.command, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
        )
        self.reader = threading.Thread(target=self.read_lines, daemon=True)
        self.reader.start()
        try:
            self.call("initialize", {"clientInfo": {"name": "codexpulse", "version": VERSION}})
            self.send({"method": "initialized"})
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        terminate(self.proc)
        self.proc.stdin.close()
        self.reader.join(timeout=1)
        self.proc.stdout.close()

    def read_lines(self):
        try:
            for line in self.proc.stdout:
                self.inbox.put(json.loads(line))
        except (ValueError, OSError, RecursionError):
            pass
        finally:
            self.inbox.put(None)

    def send(self, message):
        try:
            self.proc.stdin.write(json.dumps(message).encode("ascii") + b"\n")
            self.proc.stdin.flush()
        except OSError:
            raise PulseError("App Server connection closed") from None

    def call(self, method, params=None):
        self.next_id += 1
        request = {"id": self.next_id, "method": method}
        if params is not None:
            request["params"] = params
        self.send(request)
        deadline = time.monotonic() + self.timeout
        while not self.stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PulseError(f"{method} timed out")
            try:
                message = self.inbox.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if not isinstance(message, dict):
                raise PulseError(f"{method} response stream ended or was malformed")
            if "method" in message:
                if "id" in message:
                    self.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported request"}})
                continue
            if type(message.get("id")) is not int or message["id"] != self.next_id:
                continue
            if "error" in message:
                raise PulseError(f"{method} failed in Codex; check connectivity and login")
            if isinstance(message.get("result"), dict):
                return message["result"]
            raise PulseError(f"{method} returned an invalid result")
        raise PulseError("Stopping")


@dataclass(frozen=True)
class Window:
    bucket: str
    minutes: int
    used: float
    reset: int

    def current(self, now):
        return now < self.reset <= now + self.minutes * 60 + GRACE


@dataclass
class Quota:
    windows: dict
    unknown: bool
    limited: bool

    def blocker(self, now):
        if any(window.minutes == WEEK and window.used >= 100 for window in self.windows.values()):
            return "weekly allowance exhausted"
        if self.limited or any(window.used >= 100 for window in self.windows.values()):
            return "a reported allowance has been reached"
        if self.unknown or not {("codex", SHORT), ("codex", WEEK)} <= self.windows.keys():
            return "required allowance data is missing or unsupported"
        if any(not window.current(now) for window in self.windows.values()):
            return "a reported reset is stale or outside its window"
        return None


def read_quota(result):
    buckets = result.get("rateLimitsByLimitId")
    if buckets is None:
        legacy = result.get("rateLimits")
        buckets = {"codex": legacy} if isinstance(legacy, dict) and legacy.get("limitId") in (None, "codex") else {}
    if not isinstance(buckets, dict):
        return Quota({}, True, False)
    quota = Quota({}, False, False)
    for bucket, snapshot in buckets.items():
        if (
            not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", bucket) or not isinstance(snapshot, dict)
            or snapshot.get("limitId") not in (None, bucket)
        ):
            quota.unknown = True
            continue
        quota.limited |= snapshot.get("rateLimitReachedType") is not None
        found = False
        for name in ("primary", "secondary"):
            raw = snapshot.get(name)
            if raw is None:
                continue
            found = True
            if not isinstance(raw, dict):
                quota.unknown = True
                continue
            minutes, used, reset = (raw.get(key) for key in ("windowDurationMins", "usedPercent", "resetsAt"))
            if (
                type(minutes) is not int or minutes <= 0
                or type(used) not in (int, float) or not 0 <= used <= 100
                or type(reset) is not int or not 0 < reset < 253402214400
                or (bucket, minutes) in quota.windows
            ):
                quota.unknown = True
                continue
            quota.windows[bucket, minutes] = Window(bucket, minutes, used, reset)
        quota.unknown |= not found
    return quota


@dataclass(frozen=True)
class State:
    observed_reset: int = 0
    handled_reset: int = 0
    last_attempt: int = 0
    zero_at: int = 0
    zero_reset: int = 0

    @classmethod
    def load(cls, path):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            original = {"observed_reset", "handled_reset", "last_attempt"}
            if not isinstance(raw, dict) or set(raw) not in (original, original | {"zero_at", "zero_reset"}):
                raise ValueError
            if any(type(value) is not int or not 0 <= value < 253402214400 for value in raw.values()):
                raise ValueError
            state = cls(**raw)
            if bool(state.zero_at) != bool(state.zero_reset):
                raise ValueError
            return state
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            raise PulseError("Invalid scheduling state; automatic Ping suspended") from None

    def save(self, path):
        temp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8")
        temporary = Path(temp.name)
        try:
            with temp:
                json.dump(vars(self), temp)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temporary, path)
            if os.name == "posix":
                fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def decide(quota, state, now):
    """Return updated observations and a skip reason, or None when eligible."""
    window = quota.windows.get(("codex", SHORT))
    blocker = quota.blocker(now)
    cleared = replace(state, zero_at=0, zero_reset=0)
    if window is None or not window.current(now):
        return cleared, blocker or "waiting for a current five-hour window"
    if window.used > 0:
        if window.reset > max(state.observed_reset, state.handled_reset):
            cleared = replace(cleared, observed_reset=window.reset)
        return cleared, blocker or "five-hour window is in use"
    if blocker:
        return cleared, blocker

    observation = replace(state, zero_at=now, zero_reset=window.reset)
    elapsed = now - state.zero_at
    if not state.zero_at or not 0 < elapsed <= MAX_RESET_DELAY:
        return observation, "waiting for a second zero-usage observation"
    if elapsed < MIN_IDLE_OBSERVATION:
        return state, "waiting for a separated zero-usage observation"

    advance = window.reset - state.zero_reset
    if abs(advance) <= RESET_JITTER:
        if elapsed < MIN_FIXED_OBSERVATION:
            return state, "zero usage with a fixed reset time"
        # A small request can round down to zero. A stable deadline can
        # establish an active window, but can never authorize a Ping.
        if window.reset > max(state.observed_reset, state.handled_reset):
            observation = replace(observation, observed_reset=window.reset)
        return observation, "zero usage with a fixed reset time"
    if (
        abs(advance - elapsed) > RESET_JITTER
        or not near_full_window(state.zero_at, state.zero_reset)
        or not near_full_window(now, window.reset)
    ):
        return observation, "waiting for consistent zero-usage reset times"

    old = state.observed_reset
    if old and state.zero_at < old + GRACE:
        return observation, "waiting for two observations after the five-hour boundary"
    if state.last_attempt:
        if now - state.last_attempt < SHORT_SECONDS:
            return observation, "waiting for the minimum interval between attempts"
        if old <= state.handled_reset or now > old + MAX_RESET_DELAY:
            return observation, "waiting for a new observed five-hour boundary after the last attempt"
    return observation, None


def near_full_window(now, reset):
    return abs(reset - now - SHORT_SECONDS) <= GRACE


def preflight_blocker(first, refreshed, now, fresh_now):
    blocker = refreshed.blocker(fresh_now)
    if blocker:
        return blocker
    window = first.windows["codex", SHORT]
    latest = refreshed.windows["codex", SHORT]
    elapsed = fresh_now - now
    if (
        not 0 <= elapsed <= GRACE
        or latest.used != 0
        or not near_full_window(fresh_now, latest.reset)
        or abs(latest.reset - window.reset - elapsed) > RESET_JITTER
        or first.windows.keys() != refreshed.windows.keys()
    ):
        return "allowance changed during preflight"
    return None


def model_available(server, model, effort):
    cursor = None
    seen = set()
    while True:
        args = {"limit": 100, "includeHidden": False}
        if cursor is not None:
            args["cursor"] = cursor
        result = server.call("model/list", args)
        entries = result.get("data")
        if not isinstance(entries, list):
            return False
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("model") != model or entry.get("hidden"):
                continue
            efforts = entry.get("supportedReasoningEfforts")
            return isinstance(efforts, list) and any(
                isinstance(option, dict) and option.get("reasoningEffort") == effort for option in efforts
            )
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 10:
            return False
        seen.add(cursor)


def ping_command(settings):
    return [
        "codex", "exec", *AUTH_CONFIG, "--ephemeral", "--ignore-user-config", "--ignore-rules",
        "--skip-git-repo-check", "--sandbox", "read-only", "--disable", "shell_tool",
        "--disable", "apps", "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
        "-c", "analytics.enabled=false", "-c", f"model_reasoning_effort={json.dumps(settings.effort)}",
        "--model", settings.model, "--color", "never", PROMPT,
    ]


def ping(settings, cwd, stop):
    with tempfile.TemporaryFile() as output:
        with subprocess.Popen(
            ping_command(settings), cwd=cwd, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
        ) as proc:
            try:
                deadline = time.monotonic() + settings.ping_timeout
                while proc.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PulseError("Ping timed out; this reset will not be retried")
                    if stop.wait(min(remaining, 0.2)):
                        raise PulseError("Ping interrupted; this reset will not be retried")
                output.seek(0)
                answer = output.read(257)
                if proc.returncode or len(answer) > 256 or answer.strip() != b"Pong":
                    raise PulseError("Ping failed or returned an unexpected answer; this reset will not be retried")
                LOG.info("Ping succeeded: Pong")
            finally:
                terminate(proc)


def poll(settings, cwd, state_path, stop):
    started_wall, started_mono = time.time(), time.monotonic()
    command = ["codex", "app-server", "--listen", "stdio://", *AUTH_CONFIG]
    with AppServer(command, cwd, settings.rpc_timeout, stop) as server:
        account = server.call("account/read", {"refreshToken": False}).get("account")
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            raise PulseError("ChatGPT login required; run the Device Code login command")
        quota = read_quota(server.call("account/rateLimits/read"))
        now = int(time.time())
        for window in quota.windows.values():
            reset = datetime.fromtimestamp(window.reset).astimezone().isoformat(timespec="seconds")
            label = {SHORT: "5h", WEEK: "weekly"}.get(window.minutes, f"{window.minutes}min")
            LOG.info("%s %s: %g%% used, reset %s", window.bucket, label, window.used, reset)
        if abs((now - started_wall) - (time.monotonic() - started_mono)) > RESET_JITTER:
            raise PulseError("Clock changed during polling; Ping skipped")

        previous = State.load(state_path)
        state, reason = decide(quota, previous, now)
        if state != previous:
            state.save(state_path)
        if not settings.enabled:
            LOG.info("Ping disabled; %s", quota.blocker(now) or "allowances available")
            return
        if reason:
            LOG.info("Ping skipped: %s", reason)
            return

        if not model_available(server, settings.model, settings.effort):
            raise PulseError("Configured model or reasoning effort is unavailable; Ping skipped")
        refreshed = read_quota(server.call("account/rateLimits/read"))
        fresh_now = int(time.time())
        if abs((fresh_now - started_wall) - (time.monotonic() - started_mono)) > RESET_JITTER:
            raise PulseError("Clock changed during polling; Ping skipped")
        reason = preflight_blocker(quota, refreshed, now, fresh_now)
        if reason:
            # Keep evidence of activity, but start zero-usage confirmation over.
            state, _ = decide(refreshed, state, fresh_now)
            replace(state, zero_at=0, zero_reset=0).save(state_path)
            LOG.info("Ping skipped after preflight: %s", reason)
            return
    if not stop.is_set():
        # Record the attempt before starting the CLI, including ambiguous failures.
        handled = max(state.handled_reset, state.observed_reset, fresh_now)
        State(handled_reset=handled, last_attempt=fresh_now).save(state_path)
        LOG.info("Sending one scheduled Ping")
        ping(settings, cwd, stop)


def main():
    import fcntl

    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z")
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    try:
        settings = Settings.read(os.environ)
        home = Path(os.environ["CODEX_HOME"])
        with (home.parent / "monitor.lock").open("a") as lock, tempfile.TemporaryDirectory() as cwd:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PulseError("Another monitor is using this volume") from None
            LOG.info("CodexPulse %s started; interval %ss; Ping %s", VERSION, settings.interval,
                     "enabled" if settings.enabled else "disabled")
            while not stop.is_set():
                started = time.monotonic()
                try:
                    poll(settings, cwd, home.parent / "schedule.json", stop)
                except PulseError as error:
                    if not stop.is_set():
                        LOG.warning("%s", error)
                except (OSError, OverflowError, ValueError):
                    LOG.warning("Local process, clock, or state error; Ping skipped")
                stop.wait(max(0, settings.interval - (time.monotonic() - started)))
        LOG.info("CodexPulse stopped")
        return 0
    except (PulseError, OSError, KeyError) as error:
        LOG.error("%s", error if isinstance(error, PulseError) else "Could not initialize the volume or runtime")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

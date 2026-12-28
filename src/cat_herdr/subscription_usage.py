"""Opt-in subscription observations from Claude Code and the local Codex CLI."""

import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .native import db_path

STALE_AFTER = 300
REFRESH_EVERY = 60
PROBE_TIMEOUT = 10
MAX_REPLY_BYTES = 256 * 1024
CLAUDE_WINDOWS = {"five_hour": 300, "seven_day": 10080}
CLAUDE_SOURCE = "Claude Code status line or /usage"
CODEX_SOURCE = "Codex CLI app-server"
BUCKET_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,47}")
LOCALE_KEYS = ("LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_TIME",
               "LC_COLLATE", "LC_MONETARY", "LC_NUMERIC")


def mapping(value):
    return value if isinstance(value, dict) else {}


def timestamp(value):
    # Leave room for local time conversion near datetime's upper bound.
    return type(value) in (int, float) and 0 < value < 253402214400


@dataclass(frozen=True)
class Window:
    minutes: int
    percent: float
    reset: Optional[float]
    observed: float
    bucket: str = ""

    def expired(self, now):
        return self.reset is not None and self.reset <= now

    def stale(self, now):
        return now - self.observed > STALE_AFTER

    def duration(self):
        for minutes, suffix in ((1440, "d"), (60, "h")):
            if self.minutes % minutes == 0:
                return f"{self.minutes // minutes}{suffix}"
        return f"{self.minutes}m"


def window(minutes, percent, reset, observed, bucket=""):
    if (type(minutes) is int and 0 < minutes <= 5256000
            and type(percent) in (int, float) and 0 <= percent <= 100
            and (reset is None or timestamp(reset)) and timestamp(observed)):
        return Window(minutes, percent, reset, observed, bucket)
    return None


def claude_path():
    return db_path().with_name("claude-subscription.json")


def save_claude(rate_limits):
    observed = time.time()
    records = {}
    for label, minutes in CLAUDE_WINDOWS.items():
        raw = mapping(mapping(rate_limits).get(label))
        reading = window(minutes, raw.get("used_percentage"), raw.get("resets_at"), observed)
        if reading:
            records[label] = [reading.percent, reading.reset, reading.observed]
    if not records:
        return
    path = claude_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # All known windows in this observation become visible together.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = stream.name
        try:
            json.dump(records, stream)
            stream.close()
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def read_claude():
    try:
        with claude_path().open("rb") as stream:
            data = mapping(json.loads(stream.read(4096)))
    except (OSError, ValueError, RecursionError):
        return ()
    windows = []
    for label, minutes in CLAUDE_WINDOWS.items():
        record = data.get(label)
        if isinstance(record, list) and len(record) == 3:
            reading = window(minutes, *record)
            if reading:
                windows.append(reading)
    return tuple(windows)


def child_environment():
    env = {key: os.environ[key] for key in LOCALE_KEYS if key in os.environ}
    for key in ("HOME", "CODEX_HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        value = os.environ.get(key, "")
        if os.path.isabs(value):
            env[key] = value
    cwd = os.path.realpath(os.getcwd())
    env["PATH"] = os.pathsep.join(
        entry for entry in os.environ.get("PATH", "").split(os.pathsep)
        if os.path.isabs(entry) and os.path.realpath(entry) != cwd
    )
    return env


def provider_cli(name, env):
    cwd = os.path.realpath(os.getcwd())
    for entry in env["PATH"].split(os.pathsep):
        if entry:
            executable = shutil.which(name, path=entry)
            if executable and os.path.dirname(os.path.realpath(executable)) != cwd:
                return executable
    return None


def codex_windows(result):
    default = mapping(result.get("rateLimits"))
    default_id = default.get("limitId", "codex")
    buckets = mapping(result.get("rateLimitsByLimitId")).copy()
    if default and isinstance(default_id, str) and not mapping(buckets.get(default_id)):
        buckets[default_id] = default
    observed = time.time()
    windows = []
    multiple = len(buckets) > 1
    for key, bucket in buckets.items():
        if not BUCKET_LABEL.fullmatch(key):
            continue
        bucket = mapping(bucket)
        name = bucket.get("limitName")
        name = name if isinstance(name, str) and BUCKET_LABEL.fullmatch(name) else key
        label = name if multiple or key != "codex" or name != "codex" else ""
        for slot in ("primary", "secondary"):
            raw = mapping(bucket.get(slot))
            reading = window(raw.get("windowDurationMins"), raw.get("usedPercent"),
                             raw.get("resetsAt"), observed, label)
            if reading:
                windows.append(reading)
    return tuple(sorted(windows, key=lambda item: (item.bucket, item.minutes)))


@dataclass(frozen=True)
class Provider:
    status: str
    windows: tuple = ()


class ProtocolError(Exception):
    pass


class AccountChanged(ProtocolError):
    pass


class CodexProtocol:
    """Read newline-delimited JSON within one deadline and byte budget."""

    def __init__(self, process, selector, stop, deadline):
        self.process = process
        self.selector = selector
        self.stop = stop
        self.deadline = deadline
        self.remaining = MAX_REPLY_BYTES
        self.buffer = bytearray()

    def send(self, message):
        data = json.dumps(message).encode() + b"\n"
        if self.stop.is_set() or time.monotonic() >= self.deadline:
            raise ProtocolError
        if os.write(self.process.stdin.fileno(), data) != len(data):
            raise ProtocolError

    def reply(self, request_id, watch_account):
        while not self.stop.is_set() and time.monotonic() < self.deadline:
            line_end = self.buffer.find(b"\n")
            if line_end >= 0:
                reply = mapping(json.loads(self.buffer[:line_end]))
                del self.buffer[:line_end + 1]
                if watch_account and reply.get("method") == "account/updated" and "id" not in reply:
                    raise AccountChanged
                if reply.get("id") == request_id and "method" not in reply:
                    if "error" in reply or not isinstance(reply.get("result"), dict):
                        raise ProtocolError
                    return reply["result"]
                continue
            if not self.remaining:
                break
            remaining_time = self.deadline - time.monotonic()
            if not self.selector.select(max(0, min(0.1, remaining_time))):
                continue
            chunk = os.read(self.process.stdout.fileno(), min(8192, self.remaining))
            if not chunk:
                break
            self.remaining -= len(chunk)
            self.buffer.extend(chunk)
        raise ProtocolError

    def request(self, request_id, method, **params):
        self.send(dict(id=request_id, method=method, params=params))
        return self.reply(request_id, watch_account=method == "account/rateLimits/read")


def reap(process):
    # The installed CLI can be a launcher with a separate app-server child.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def claude_reset(text, now):
    match = re.fullmatch(r"([A-Z][a-z]{2}) (\d{1,2})(?:, (\d{4}))? at (\d{1,2})(?::(\d{2}))?(am|pm) \(([^()\s]+)\)", text)
    if not match:
        return None
    month, day, stated_year, hour, minute, period, zone = match.groups()
    try:
        tz = ZoneInfo(zone)
        number = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split().index(month) + 1
        if not 1 <= int(hour) <= 12:
            return None
        hour = int(hour) % 12 + (12 if period == "pm" else 0)
        year = datetime.fromtimestamp(now, tz).year
        for y in (int(stated_year),) if stated_year else (year, year + 1):
            reset = datetime(y, number, int(day), hour, int(minute or 0), tzinfo=tz).timestamp()
            if now < reset <= now + 8 * 86400:
                return reset
    except (ValueError, ZoneInfoNotFoundError):
        return None


def claude_usage(result, now):
    if not isinstance(result, str) or "using your subscription to power your Claude Code usage" not in result:
        return {}
    limits = {}
    for line in result.splitlines():
        match = re.fullmatch(r"Current (session|week \(all models\)): (\d+(?:\.\d+)?)% used(?: · .*)?", line.strip())
        if not match:
            continue
        label = "five_hour" if match[1] == "session" else "seven_day"
        reset = claude_reset(line.partition(" · resets ")[2].strip(), now)
        percent = float(match[2])
        if percent <= 100:
            limits[label] = dict(used_percentage=percent, resets_at=reset)
    return limits


def refresh_claude(executable, env, previous, stop):
    # Without USER the macOS CLI returns per-turn costs instead of subscription windows.
    if os.environ.get("USER"):
        env = dict(env, USER=os.environ["USER"])
    try:
        with tempfile.TemporaryDirectory(prefix="cat-herdr-claude-", dir="/tmp") as cwd:
            with subprocess.Popen(
                [executable, "-p", "/usage", "--output-format", "json", "--setting-sources", "project",
                 "--strict-mcp-config"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
            ) as process:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        deadline = time.monotonic() + PROBE_TIMEOUT
                        data = bytearray()
                        while not stop.is_set() and time.monotonic() < deadline and len(data) <= MAX_REPLY_BYTES:
                            if not selector.select(0.1):
                                continue
                            chunk = os.read(process.stdout.fileno(), 8192)
                            if not chunk:
                                if process.wait(timeout=0.25) == 0:
                                    limits = claude_usage(mapping(json.loads(data)).get("result"), time.time())
                                    if "seven_day" in limits and read_claude() == previous:
                                        save_claude(limits)
                                return
                            data.extend(chunk)
                finally:
                    reap(process)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        return


class SubscriptionUsage:
    def __init__(self):
        self.claude = Provider("awaiting Claude reading")
        self.codex = Provider("checking account")
        self._account = None
        self._worker = None
        self._stop = threading.Event()
        self._refresh_at = 0
        self._route = None
        self._claude_cli = False
        self._claude_worker = None

    def _account_changed(self, account):
        # Keep only a transient fingerprint of the account metadata the CLI reports.
        identity = [account.get(key) for key in ("type", "email", "planType", "accountId")]
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).digest()
        if fingerprint != self._account:
            self.codex = Provider("checking rate limits")
            self._account = fingerprint

    def _probe(self, executable, env):
        try:
            with tempfile.TemporaryDirectory(prefix="cat-herdr-codex-", dir="/tmp") as cwd:
                deadline = time.monotonic() + PROBE_TIMEOUT
                if self._stop.is_set():
                    return
                process = subprocess.Popen(
                    [executable, "app-server", "--listen", "stdio://"], cwd=cwd, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                with process:
                    try:
                        with selectors.DefaultSelector() as selector:
                            os.set_blocking(process.stdin.fileno(), False)
                            selector.register(process.stdout, selectors.EVENT_READ)
                            self._read_codex(CodexProtocol(process, selector, self._stop, deadline))
                    finally:
                        reap(process)
        except AccountChanged:
            self._account = None
            self.codex = Provider("unavailable")
        except (OSError, ProtocolError, ValueError, RecursionError):
            self.codex = Provider("unavailable", self.codex.windows)

    def _read_codex(self, protocol):
        protocol.request(1, "initialize", clientInfo={
            "name": "cat-herdr", "title": "Cat Herdr", "version": "1",
        })
        protocol.send({"method": "initialized"})
        result = protocol.request(2, "account/read", refreshToken=False)
        if "account" not in result:
            raise ProtocolError
        raw = result["account"]
        account = mapping(raw)
        if account.get("type") == "apiKey":
            status = "API key"
        elif raw is None:
            status = "signed out"
        elif account.get("type") != "chatgpt" or result.get("requiresOpenaiAuth") is False:
            status = "unavailable for this account type"
        else:
            self._account_changed(account)
            windows = codex_windows(protocol.request(3, "account/rateLimits/read"))
            self.codex = Provider("" if windows else "unavailable", windows)
            return
        self._account = None
        self.codex = Provider(status)

    def poll(self):
        now = time.monotonic()
        if now < self._refresh_at or self.refreshing:
            return
        self._refresh_at = now + REFRESH_EVERY
        env = child_environment()
        self._claude_cli = provider_cli("claude", env)
        previous = read_claude()
        if self._claude_cli and previous and all(item.stale(time.time()) for item in previous):
            self._claude_worker = threading.Thread(target=refresh_claude,
                                                  args=(self._claude_cli, env, previous, self._stop), daemon=True)
            self._claude_worker.start()
        executable = provider_cli("codex", env)
        route = executable, env.get("HOME"), env.get("CODEX_HOME"), env.get("XDG_CONFIG_HOME")
        if route != self._route:
            self._account = None
            self.codex = Provider("checking account")
            self._route = route
        if not executable:
            self.codex = Provider("missing CLI")
            return
        self._worker = threading.Thread(target=self._probe, args=(executable, env), daemon=True)
        self._worker.start()

    def read_statusline(self):
        windows = read_claude()
        status = "" if windows else "awaiting Claude reading"
        if not windows and not self._claude_cli:
            status += " (CLI missing)"
        self.claude = Provider(status, windows)

    @property
    def refreshing(self):
        return any(worker and worker.is_alive() for worker in (self._worker, self._claude_worker))

    def close(self):
        self._stop.set()
        for worker in (self._worker, self._claude_worker):
            if worker:
                worker.join(timeout=0.25)

    def detail(self, now=None):
        now = time.time() if now is None else now

        def local_time(value):
            return datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%d %H:%M %Z")

        for name, source, provider in (("Claude", CLAUDE_SOURCE, self.claude),
                                       ("Codex", CODEX_SOURCE, self.codex)):
            yield f"{name} · {provider.status}" if provider.status else name
            yield f"Source: {source}"
            if not provider.windows:
                yield "Observed: unknown"
            for item in provider.windows:
                bucket = f"{item.bucket} · " if item.bucket else ""
                usage = "expired" if item.expired(now) else f"{item.percent:g}% used"
                stale = " · stale" if item.stale(now) else ""
                yield f"{bucket}{item.duration()} · {usage}{stale}"
                yield f"Reset: {local_time(item.reset) if item.reset is not None else 'unknown'}"
                yield f"Observed: {local_time(item.observed)}"

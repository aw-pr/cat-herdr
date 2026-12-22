"""Read usage and model observations for a displayed Claude or Codex chat."""

import json
import os
import re
import threading
import time
from collections import namedtuple
from pathlib import Path
from typing import NamedTuple, Optional

from .als_runs import EFFORT_TAGS, seat_label
from .native import claude_context_left, claude_model, identifier, model_observation, published_identity


NO_MODEL = ("", None)
CLAUDE_MODEL = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?(?:\[1m\])?")
CODEX_MODEL = re.compile(r"gpt-(\d+(?:\.\d+)*)(?:-(astra|sol|terra|luna))?")


class Usage(NamedTuple):
    total: Optional[int] = None
    remaining: Optional[int] = None
    uncached: Optional[int] = None

    def compact(self):
        parts = []
        if self.total is not None:
            if self.total >= 1_000_000:
                whole, tenth = divmod((self.total + 50_000) // 100_000, 10)
                parts.append(f"{whole}.{tenth}M")
            elif self.total >= 1000:
                parts.append(f"{(self.total + 500) // 1000}k")
            else:
                parts.append(str(self.total))
        if self.remaining is not None:
            parts.append(f"{self.remaining}%")
        return " ".join(parts)

    def detail(self):
        parts = []
        if self.total is not None:
            parts.append(f"{self.total:,} tok")
        if self.remaining is not None:
            parts.append(f"{self.remaining}% left")
        return " · ".join(parts)


def read_record(line):
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def records(stream):
    for line in stream:
        record = read_record(line)
        if record is not None:
            yield record


def token_count(block, key="total_tokens"):
    total = block.get(key) if isinstance(block, dict) else None
    return total if type(total) is int else None


def codex_uncached(block):
    """Fresh input plus output, as an Autometta receipt counts it."""
    counts = [token_count(block, key) for key in ("input_tokens", "cached_input_tokens", "output_tokens")]
    if None in counts or counts[1] > counts[0]:
        return None
    return counts[0] - counts[1] + counts[2]


def codex_readings(stream, latest=Usage(), model=None):
    for line in stream:
        record = read_record(line)
        if not record:
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = record.get("type")
        if kind == "turn_context" and line.endswith(b"\n"):
            observed = model_observation(payload.get("model"), payload.get("effort"))
            if observed[0]:
                model = observed
        if kind != "event_msg" or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        total = token_count(info.get("total_token_usage"))
        if total is not None and total < 0:
            total = None
        last = token_count(info.get("last_token_usage"))
        window = info.get("model_context_window")
        remaining = None
        if last is not None and type(window) is int and window > 0:
            remaining = round(100 * min(window, max(0, window - last)) / window)
        if total is not None or remaining is not None:
            latest = Usage(total, remaining, codex_uncached(info.get("total_token_usage")))
    return latest, model


CLAUDE_COUNTS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


CLAUDE_UNCACHED = ("input_tokens", "cache_creation_input_tokens", "output_tokens")


class ClaudeTotals:
    """The running totals of one Claude transcript. A message repeated on later lines counts once, as last seen."""

    def __init__(self, sid):
        self.sid = sid
        self.by_message = {}
        self.total = self.fresh = 0
        self.model = NO_MODEL

    def read(self, stream):
        for line in stream:
            record = read_record(line)
            message = record.get("message") if record else None
            if not record or record.get("type") != "assistant" or not isinstance(message, dict):
                continue
            if (line.endswith(b"\n") and record.get("sessionId", self.sid) == self.sid
                    and not record.get("isSidechain") and not record.get("isApiErrorMessage")
                    and not record.get("error")):
                effort = record.get("perTurnEffort") or record.get("effort")
                name, level = model_observation(message.get("model"), effort)
                match = CLAUDE_MODEL.fullmatch(name)
                if match:
                    family, major, minor = match.groups()
                    version = f"{major}.{minor}" if minor else major
                    self.model = (f"{family.title()} {version}", level)
            message_id, usage = message.get("id"), message.get("usage")
            if not isinstance(message_id, str) or not message_id or not isinstance(usage, dict):
                continue
            counts = [usage[key] for key in CLAUDE_COUNTS if key in usage]
            if counts and all(type(count) is int and count >= 0 for count in counts):
                before = self.by_message.get(message_id, (0, 0))
                now = sum(counts), sum(usage.get(key, 0) for key in CLAUDE_UNCACHED)
                self.by_message[message_id] = now
                self.total += now[0] - before[0]
                self.fresh += now[1] - before[1]

    def readings(self):
        usage = Usage(self.total, None, self.fresh) if self.by_message else Usage()
        return usage, self.model


class CodexTotals:
    """The latest figures and model of one Codex rollout."""

    def __init__(self, sid):
        self.usage, self.model = Usage(), None

    def read(self, stream):
        usage, model = codex_readings(stream, self.usage, self.model)
        self.usage, self.model = usage, model

    def readings(self):
        return self.usage, self.model if self.model is not None else NO_MODEL


LOG_TAIL = 65536
JOIN = 256


class LogReader:
    """Reads one growing log. Appended lines are read once; a replaced, rewritten or shortened log starts again.

    An edit in place that also adds lines is noticed only when it changes the JOIN bytes before the last read's end.
    """

    def __init__(self, source, path):
        self.source, self.path = source, path
        self.lock = threading.Lock()
        self.key = None
        self.restart()

    def restart(self):
        self.totals = (ClaudeTotals if self.source == "cc" else CodexTotals)(self.path.stem)
        self.offset, self.join = 0, b""

    def read(self, stat):
        key = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
        with self.lock:
            if key != self.key:
                try:
                    self.result = self.read_on(stat)
                except BaseException:
                    # Some lines may be counted and others lost, so the next read starts from the top.
                    self.key = None
                    raise
                self.key = key
            return self.result

    def read_on(self, stat):
        with self.path.open("rb") as stream:
            # An append always grows the file, so the same size with a new time is a rewrite.
            if (self.key is None or self.key[:2] != (stat.st_dev, stat.st_ino) or self.key[2] == stat.st_size
                    or not self.continues(stream)):
                self.restart()
                if self.source == "codex" and stat.st_size > LOG_TAIL:
                    # The usual case has both cumulative usage and a turn near the end.
                    # Fall back to the whole log for sparse rollouts.
                    stream.seek(stat.st_size - LOG_TAIL)
                    stream.readline()
                    self.offset = stream.tell()
                    self.read_lines(stream)
                    if self.totals.usage == Usage() or self.totals.model is None:
                        self.restart()
            stream.seek(self.offset)
            unfinished = self.read_lines(stream)
        if not unfinished:
            return self.totals.readings()
        # The last line is still being written. Count what it says now, and read it again when it is whole.
        return self.with_unfinished(unfinished)

    def continues(self, stream):
        if not self.offset:
            return False
        stream.seek(self.offset - len(self.join))
        return stream.read(len(self.join)) == self.join

    def read_lines(self, stream):
        """Take every whole line from here, and return the unfinished one after them."""
        unfinished = []

        def whole():
            for line in stream:
                if not line.endswith(b"\n"):
                    unfinished.append(line)
                    return
                self.offset += len(line)
                self.join = (self.join + line)[-JOIN:]
                yield line

        self.totals.read(whole())
        return unfinished

    def with_unfinished(self, lines):
        if self.source == "codex":
            totals = CodexTotals("")
            totals.usage, totals.model = self.totals.usage, self.totals.model
            totals.read(lines)
            return totals.readings()
        last = ClaudeTotals(self.path.stem)
        last.read(lines)
        usage, model = self.totals.readings()
        for message_id, (total, fresh) in last.by_message.items():
            before = self.totals.by_message.get(message_id, (0, 0))
            usage = Usage((usage.total or 0) + total - before[0], None, (usage.uncached or 0) + fresh - before[1])
        return usage, model


CacheInfo = namedtuple("CacheInfo", "hits misses maxsize currsize")


def find_log(root, pattern):
    """The first file `pattern` matches. A name directly under each project folder needs no directory walk."""
    folder, _, name = pattern.partition("/")
    if folder != "*" or set(name) & set("*?[/"):
        return next(root.glob(pattern), None)
    try:
        folders = os.listdir(root)
    except OSError:
        return None
    base = os.fspath(root)
    return next((root / each / name for each in folders if os.path.exists(f"{base}/{each}/{name}")), None)


class LogPaths:
    """Where each chat's log is.

    Each search walks every project or day folder. A running dashboard therefore searches again for a log that
    is not there after a wait that doubles up to MISS_LIMIT, and a chat's first log shows within that wait.
    """

    MISS_FIRST, MISS_LIMIT = 2, 8

    def __init__(self):
        self.cache_clear()

    def __call__(self, root, pattern):
        key = root, pattern
        path = self.found.get(key)
        if path is not None:
            self.hits += 1
            return path
        self.misses += 1
        until, wait = self.missing.get(key, (0, 0))
        if held.on and time.monotonic() < until:
            raise StopIteration
        path = find_log(root, pattern)
        if path is None:
            wait = min(self.MISS_LIMIT, wait * 2 or self.MISS_FIRST)
            self.missing[key] = time.monotonic() + wait, wait
            raise StopIteration
        self.missing.pop(key, None)
        self.found[key] = path
        return path

    def forget(self, path):
        """Drop one path that has moved or gone; the others stay known."""
        for key, found in list(self.found.items()):
            if found == path:
                self.found.pop(key, None)

    def cache_clear(self):
        self.found, self.missing = {}, {}
        self.hits = self.misses = 0

    def cache_info(self):
        return CacheInfo(self.hits, self.misses, None, len(self.found))


log_path = LogPaths()
_readers = {}


def read_log(source, path):
    return _readers.setdefault((source, path), LogReader(source, path)).read(path.stat())


class HeldReadings:
    """What the dashboard last read from chat logs, so that drawing never waits for a file.

    While on, a reading asked for before is answered from memory, and refresh() reads it again on the
    refresh thread. While off, every reading is made when asked for.
    """

    UNUSED = 30

    def __init__(self):
        self.busy = threading.Lock()
        self.stop()

    def start(self):
        self.stop()
        self.on = True

    def stop(self):
        self.on = False
        self.values, self.asked, self.round = {}, {}, 0

    def get(self, key, read, *args):
        if not self.on:
            return read(*args)
        self.asked[key] = self.round, read, args
        values = self.values
        try:
            return values[key]
        except KeyError:
            return values.setdefault(key, read(*args))

    def refresh(self):
        """Read again what was asked for lately, and let go of what was not."""
        if not self.on or not self.busy.acquire(blocking=False):
            return
        try:
            values, asked = self.values, self.asked
            self.round += 1
            for key, (last, read, args) in list(asked.items()):
                if self.round - last > self.UNUSED:
                    asked.pop(key, None)
                    values.pop(key, None)
                else:
                    values[key] = read(*args)
        finally:
            self.busy.release()


held = HeldReadings()


def session_log(source, sid):
    if source == "codex":
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        pattern = f"**/rollout-*-{sid}.jsonl"
    else:
        root = Path.home() / ".claude" / "projects"
        pattern = f"*/{sid}.jsonl"
    path = None
    try:
        path = log_path(root, pattern)
        return read_log(source, path)
    except FileNotFoundError:
        log_path.forget(path)
    except (OSError, StopIteration):
        pass
    return Usage(), NO_MODEL


def transcript_identity(record):
    """The chat whose transcript describes this record, for display only.

    A restored Codex chat has no live hook, so it must never be bound or acted on through this identity.
    """
    identity = published_identity(record)
    if identity is None and record.get("source") == "codex":
        sid = identifier(record.get("restored_session_id"))
        return ("codex", sid) if sid else None
    return identity


def session_usage(record):
    identity = transcript_identity(record)
    if not identity or identity[0] not in ("cc", "codex"):
        return Usage()
    return held.get(("usage", identity), read_usage, *identity)


def read_usage(source, sid):
    usage, _ = session_log(source, sid)
    if source == "cc":
        return Usage(usage.total, claude_context_left(sid), usage.uncached)
    return usage


def chat_effort(provider, sid):
    """The thinking level a chat last reported, such as "high", or "" when none is known."""
    if provider == "claude":
        _, effort = claude_model(sid)
    elif provider == "codex":
        _, (_, effort) = session_log("codex", sid)
    else:
        return ""
    return effort or ""


def session_model(record):
    identity = transcript_identity(record)
    if not identity or identity[0] not in ("cc", "codex"):
        return ""
    return held.get(("model", identity), read_model, *identity)


def read_model(source, sid):
    if source == "cc":
        model, effort = claude_model(sid)
        if not model:
            _, (model, effort) = session_log(source, sid)
    else:
        _, (model, effort) = session_log(source, sid)
        match = CODEX_MODEL.fullmatch(model)
        if match:
            version, tier = match.groups()
            model = f"GPT-{version}" + (f" {tier.title()}" if tier else "")
    return seat_label(model, EFFORT_TAGS.get(effort))

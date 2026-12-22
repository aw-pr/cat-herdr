"""Read usage and model observations for a displayed Claude or Codex chat."""

import json
import os
import re
from functools import lru_cache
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


def codex_readings(stream):
    latest = Usage()
    model = None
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


def claude_readings(stream, sid):
    """Read the last observed turn alongside token totals in the same cached pass."""
    by_message, fresh = {}, {}
    model = NO_MODEL
    for line in stream:
        record = read_record(line)
        if not record:
            continue
        message = record.get("message")
        if record.get("type") != "assistant" or not isinstance(message, dict):
            continue
        if (line.endswith(b"\n") and record.get("sessionId", sid) == sid
                and not record.get("isSidechain") and not record.get("isApiErrorMessage")
                and not record.get("error")):
            effort = record.get("perTurnEffort") or record.get("effort")
            name, level = model_observation(message.get("model"), effort)
            match = CLAUDE_MODEL.fullmatch(name)
            if match:
                family, major, minor = match.groups()
                version = f"{major}.{minor}" if minor else major
                model = (f"{family.title()} {version}", level)
        message_id, usage = message.get("id"), message.get("usage")
        if not isinstance(message_id, str) or not message_id or not isinstance(usage, dict):
            continue
        counts = [usage[key] for key in CLAUDE_COUNTS if key in usage]
        if counts and all(type(count) is int and count >= 0 for count in counts):
            by_message[message_id] = sum(counts)
            fresh[message_id] = sum(usage.get(key, 0) for key in CLAUDE_UNCACHED)
    usage = Usage(sum(by_message.values()), None, sum(fresh.values())) if by_message else Usage()
    return usage, model


@lru_cache(maxsize=256)
def log_path(root, pattern):
    # Cache successes only. A new chat may acquire its first log on the next refresh.
    return next(root.glob(pattern))


@lru_cache(maxsize=256)
def read_log(source, path, modified, size):
    with path.open("rb") as stream:
        if source == "cc":
            return claude_readings(stream, path.stem)
        # The usual case has both cumulative usage and a turn near the end.
        # Fall back to the whole log for sparse rollouts.
        if size > 65536:
            stream.seek(size - 65536)
            stream.readline()
            usage, model = codex_readings(stream)
            if usage != Usage() and model is not None:
                return usage, model
            stream.seek(0)
        usage, model = codex_readings(stream)
        return usage, model if model is not None else NO_MODEL


def session_log(source, sid):
    if source == "codex":
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        pattern = f"**/rollout-*-{sid}.jsonl"
    else:
        root = Path.home() / ".claude" / "projects"
        pattern = f"*/{sid}.jsonl"
    try:
        path = log_path(root, pattern)
        stat = path.stat()
        return read_log(source, path, stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        log_path.cache_clear()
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
    source, sid = identity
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
    source, sid = identity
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

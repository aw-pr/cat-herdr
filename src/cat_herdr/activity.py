"""Recent messages and assistant steps across several Claude Code and Codex chats, newest last."""

import os
import re
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path

from . import saved
from .native import identifier, published_identity
from .usage import log_path, read_record


TAIL_BYTES = 262144
FEED_LOOKBACK = 64 * 1024 * 1024
ACTIVITY_LINES = 3
STEP_LIMIT = 200
TEXT_LIMIT = 512
# A step's text is cut to this many characters before it is cleaned, so one huge reply stays cheap.
RAW_TEXT_LIMIT = 4 * TEXT_LIMIT
CACHED_FILES = 32
LABELS = dict(done="Done", error="Error")
SUPPORTED = ("cc", "codex")
TERMINAL_CONTROL = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])"
                              r"|\x9b[0-?]*[ -/]*[@-~]")
FRACTION = re.compile(r"T\d\d:\d\d:\d\d(\.\d+)")

_cache = OrderedDict()
# Each transcript's latest prompt step, or None, with the end of the last whole record read by then.
_prompts = OrderedDict()


def safe_line(text):
    """One terminal-safe line of at most TEXT_LIMIT characters: no escape sequences or control characters."""
    return saved.plain_line(TERMINAL_CONTROL.sub(" ", text[:RAW_TEXT_LIMIT]), TEXT_LIMIT)


def moment(value):
    """UTC epoch seconds of a record's timestamp, keeping its fraction; None when it is not a time."""
    whole = saved.iso_epoch(value)
    if whole is None:
        return None
    fraction = FRACTION.search(value)
    return whole + float(fraction[1]) if fraction else whole


def claude_steps(entry):
    if entry.get("type") != "assistant":
        return []
    message = entry.get("message")
    if entry.get("isApiErrorMessage") is True or entry.get("error"):
        # The text of an error record is the raw error payload.
        return [("error", LABELS["error"])]
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        content = [dict(type="text", text=content)]
    steps = []
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            steps.append(("text", block["text"]))
        elif block.get("type") == "tool_use" and isinstance(block.get("name"), str):
            steps.append(("tool", block["name"]))
    if message.get("stop_reason") == "end_turn":
        steps.append(("done", LABELS["done"]))
    return steps


def codex_steps(entry):
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return []
    kind = payload.get("type")
    if entry.get("type") == "event_msg":
        if kind == "task_complete":
            return [("done", LABELS["done"])]
        if kind == "error":
            return [("error", LABELS["error"])]
        return []
    if entry.get("type") != "response_item":
        return []
    if kind == "message" and payload.get("role") == "assistant":
        content = payload.get("content")
        if not isinstance(content, list):
            return []
        return [("text", " ".join(block["text"] for block in content if isinstance(block, dict)
                                  and block.get("type") == "output_text" and isinstance(block.get("text"), str)))]
    if kind in ("function_call", "custom_tool_call") and isinstance(payload.get("name"), str):
        return [("tool", payload["name"])]
    if kind == "local_shell_call":
        return [("tool", "shell")]
    return []


def complete_lines(data, cut):
    """The newline-terminated lines of data; with cut, the first line is the tail of a record and is left out."""
    lines = data.split(b"\n")[:-1]
    return lines[1:] if cut else lines


def feed_prompt(provider, entry):
    """Use human message records, avoiding model inputs that include injected context."""
    if provider == "cc":
        attachment = entry.get("attachment")
        if entry.get("type") == "attachment" and isinstance(attachment, dict):
            origin = attachment.get("origin")
            if (attachment.get("type") == "queued_command" and attachment.get("commandMode") == "prompt"
                    and isinstance(origin, dict) and origin.get("kind") == "human"):
                return saved.block_text(attachment.get("prompt"), "text")
        return saved.typed_prompt("claude", entry)[0]
    record, kind, payload = saved.codex_message(entry)
    if record == "event_msg":
        item = payload.get("item")
        if kind == "item_completed" and isinstance(item, dict) and item.get("type") == "UserMessage":
            return saved.block_text(item.get("content"), "text")
        return saved.typed_prompt("codex", entry)[0]
    return ""


def transcript_steps(provider, data, cut, *, text_only=False):
    """(at, kind, text) for the newest STEP_LIMIT steps of the complete, dated records in data, oldest first."""
    steps_of = claude_steps if provider == "cc" else codex_steps
    steps = []
    claude_done = done_at = None
    for line in complete_lines(data, cut):
        entry = read_record(line)
        at = moment(entry.get("timestamp")) if entry else None
        if at is None:
            continue
        if text_only:
            prompt = safe_line(feed_prompt(provider, entry))
            if prompt:
                steps.append((at, "prompt", prompt))
                continue
        for kind, text in steps_of(entry):
            if text_only and kind != "text":
                continue
            text = safe_line(text)
            if not text:
                continue
            if provider == "cc" and kind == "done":
                # Claude repeats a message's stop reason on each record that carries one of its blocks,
                # so a message is done once, after its last block.
                message_id = entry["message"].get("id")
                if message_id is not None and message_id == claude_done and done_at is not None:
                    del steps[done_at]
                claude_done, done_at = message_id, len(steps)
            steps.append((at, kind, text))
    steps.sort(key=lambda step: step[0])
    if text_only and len(steps) > STEP_LIMIT and not any(e[1] == "prompt" for e in steps[-STEP_LIMIT:]):
        for event in reversed(steps[:-STEP_LIMIT]):
            if event[1] == "prompt":
                return (event, *steps[1 - STEP_LIMIT:])
    return tuple(steps[-STEP_LIMIT:])


def read_tail(path, size):
    """At most the last TAIL_BYTES of the first `size` bytes, and whether a record may be cut at their start.

    A cut tail's first byte stands in for the byte before a record, so a record just after it is whole.
    """
    start = max(0, size - TAIL_BYTES)
    with path.open("rb") as stream:
        stream.seek(start)
        return stream.read(size - start), start > 0


def earlier_messages(provider, path, size, tail, steps, known=None):
    """Fill the three visible slots across tool-heavy transcript boundaries.

    `known` is what `_prompts` holds from an earlier read of this file: the search for a prompt stops
    where that read ended, so a growing transcript is not searched whole again."""
    find_prompt = not any(event[1] == "prompt" for event in steps)
    missing = ACTIVITY_LINES - int(not find_prompt) - sum(event[1] == "text" for event in steps)
    if not find_prompt and missing <= 0:
        return ()
    start = max(0, size - FEED_LOOKBACK)
    # Include the record crossing the left edge, never an unfinished write at the right.
    first_break = tail.find(b"\n")
    end = size - len(tail) + first_break if first_break >= 0 else size
    markers = (b'"user"', b'"queued_command"') if provider == "cc" else (b'"user_message"', b'"UserMessage"')
    batches = []
    with path.open("rb") as stream:
        lines = saved.lines_from_end(stream, start=start, end=end)
        if first_break < 0:
            next(lines, None)
        left = end
        for raw in lines:
            left -= len(raw)
            if find_prompt and known and left < known[0]:
                find_prompt = False
                missing -= int(bool(known[1]))
                if missing <= 0:
                    break
            if not ((find_prompt and any(marker in raw for marker in markers))
                    or (missing > 0 and b'"assistant"' in raw)):
                continue
            messages = transcript_steps(provider, raw + b"\n", False, text_only=True)
            if not messages:
                continue
            if messages[0][1] == "prompt":
                if not find_prompt:
                    continue
                find_prompt = False
            batches.append(messages)
            missing -= len(messages)
            if not find_prompt and missing <= 0:
                break
    found = tuple(event for batch in reversed(batches) for event in batch)
    if known and known[1] and not any(event[1] == "prompt" for event in found + tuple(steps)):
        return (known[1], *found)
    return found


def file_steps(provider, path, *, text_only=False):
    """The steps of one transcript, read again only after it is appended to, replaced or truncated."""
    stat = path.stat()
    key = (provider, str(path), text_only, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    data, cut = read_tail(path, stat.st_size)
    steps = transcript_steps(provider, data, cut, text_only=text_only)
    if text_only and cut:
        file = key[:2] + key[3:5]
        known = _prompts.pop(file, None)
        if known and known[0] > stat.st_size:
            known = None
        earlier = earlier_messages(provider, path, stat.st_size, data, steps, known)
        if earlier:
            steps = tuple(sorted(earlier + steps, key=lambda step: step[0]))
        whole = data.rfind(b"\n") + 1
        if whole:
            prompt = next((step for step in reversed(steps) if step[1] == "prompt"), None)
            _prompts[file] = stat.st_size - len(data) + whole, prompt
            while len(_prompts) > CACHED_FILES:
                _prompts.popitem(last=False)
    _cache[key] = steps
    while len(_cache) > CACHED_FILES:
        _cache.popitem(last=False)
    return steps


def transcript_path(identity):
    """The transcript of a chat, after its id is checked so that it cannot widen the search; None when there is none."""
    provider, sid = identity
    if provider not in SUPPORTED or not identifier(sid):
        return None
    try:
        if provider == "cc":
            return log_path(Path.home() / ".claude/projects", f"*/{sid}.jsonl")
        return log_path(saved.codex_sessions_dir(), f"**/rollout-*-{sid}.jsonl")
    except (StopIteration, OSError):
        return None


def chat_steps(identity, *, text_only=False):
    path = transcript_path(identity)
    if path is None:
        return ()
    try:
        return file_steps(identity[0], path, text_only=text_only)
    except FileNotFoundError:
        # A found transcript has moved or gone, so its remembered path is stale.
        log_path.forget(path)
    except OSError:
        pass
    return ()


def checked(provider, sid):
    provider = "cc" if provider == "claude" else provider
    sid = identifier(sid)
    return (provider, sid) if provider in SUPPORTED and sid else None


def identities(rows, records):
    """The (provider, session id) of each row, or None when it names no readable chat.

    A published identity comes first. A chat in tmux falls back to its pane's saved-chat resolution, reading
    the pane marks once and the open Codex session files once for every row that still has no id.
    """
    found = [None] * len(rows)
    unnamed = {}
    for index, row in enumerate(rows):
        record = records.get(row.get("key"))
        record = record if isinstance(record, dict) else {}
        identity = published_identity(record)
        if identity and identity[0] in SUPPORTED:
            found[index] = identity
        elif isinstance(row.get("tmux"), dict):
            provider, sid, _ = saved.row_chat(row, record)
            found[index] = checked(provider, sid)
            if found[index] is None and provider in ("claude", "codex"):
                unnamed[index] = (provider, record)
    if unnamed:
        marks = saved.pane_marks()
        for index, (_, record) in unnamed.items():
            found[index] = checked(*saved.row_chat(rows[index], record, marks)[:2])
    wanted = [(index, rows[index]["tmux"]) for index, (provider, _) in unnamed.items()
              if found[index] is None and provider == "codex" and saved.process_ids(rows[index]["tmux"])]
    if wanted:
        for index, (sid, _) in saved.open_file_chats(wanted).items():
            found[index] = checked("codex", sid)
    return found


def restored_threads(rows, native, ended_ids):
    """{pane id: thread id} of the live Codex panes reopened on a thread whose only hook record says ended.

    The resume argument and Cat Herdr's mark must name the same thread, and no other live Codex pane may name
    it in either. The marks are read only when an ended thread is on a command line.
    """
    labels = defaultdict(list)
    for item in native:
        if item["provider"] == "codex":
            labels[item["sid"]].append(item["label"])
    ended = {sid for sid, found in labels.items() if found == ["ended"] and ("codex", sid) not in ended_ids}
    panes = [row["tmux"] for row in rows]
    resumed = [identifier(saved.resume_id(pane.get("args"))) for pane in panes]
    if ended.isdisjoint(resumed):
        return {}
    marks = saved.pane_marks()
    marked = [marks.get(pane.get("pane")) for pane in panes]
    claims = Counter()
    for sid, mark in zip(resumed, marked):
        claims.update({f"codex:{sid}", mark})
    return {pane["pane"]: sid for pane, sid, mark in zip(panes, resumed, marked)
            if sid in ended and mark == f"codex:{sid}" and claims[mark] == 1}


def bind_codex_panes(rows, records, native, ended_ids):
    """Match server-side Codex hooks by thread, since they lack per-client pane coordinates.

    A pane restored on an ended thread only gets restored_session_id, which names the transcript to display.
    """
    candidates = [row for row in rows if row.get("tmux") and records[row["key"]].get("source") == "codex"
                  and not published_identity(records[row["key"]])]
    if not candidates:
        return
    resolved = identities(candidates, records)
    published = defaultdict(list)
    for row in rows:
        identity = published_identity(records[row["key"]])
        if identity:
            published[identity].append(row)
    unavailable = ended_ids | {("codex", item["sid"]) for item in native
                               if item["provider"] == "codex" and item["label"] in ("ended", "detached")}
    counts = Counter(resolved)
    restored = restored_threads([row for row in rows if row.get("tmux")
                                 and records[row["key"]].get("source") == "codex"], native, ended_ids)
    for row, identity in zip(candidates, resolved):
        if not identity or counts[identity] != 1:
            continue
        matches = published.get(identity, ())
        if identity in unavailable:
            # merge_rows drops a single loose record of an ended thread, so it cannot compete with the pane.
            if (restored.get(row["tmux"].get("pane")) == identity[1] and not row.get("cctop_session_id")
                    and len(matches) <= 1 and not any(match.get("tmux") for match in matches)):
                records[row["key"]]["restored_session_id"] = identity[1]
            continue
        if matches:
            # A shared app-server can report its own pane instead of the client's.
            # Keep the live pane's key and jump target, and only absorb a single loose record.
            if len(matches) != 1 or matches[0].get("tmux") or row.get("cctop_session_id"):
                continue
            other = matches[0]
            records[row["key"]] = records.pop(other["key"])
            row["cctop_session_id"] = other["cctop_session_id"]
            row["status"] = other["status"]
            rows.remove(other)
        else:
            records[row["key"]]["harness_session_id"] = identity[1]


def collect(rows, records, *, text_only=False):
    """The newest STEP_LIMIT steps of the rows' chats, oldest first, as dicts of key, at, kind and text.

    Steps sort by transcript time, a chat's own steps keep their order on a tie and chats tie in row order.
    A chat shown by several rows counts once, under the first.
    """
    seen = set()
    steps = []
    for row, identity in zip(rows, identities(rows, records)):
        if identity is None or identity in seen:
            continue
        seen.add(identity)
        steps.extend(dict(key=row["key"], at=at, kind=kind, text=text)
                     for at, kind, text in chat_steps(identity, text_only=text_only))
    steps.sort(key=lambda step: step["at"])
    if text_only and len(steps) > STEP_LIMIT:
        # Reserve each chat's latest messages before filling the remaining scrollback.
        counts = Counter()
        prompts = set()
        slots = [[] for _ in range(ACTIVITY_LINES + 1)]
        for index in reversed(range(len(steps))):
            key = steps[index]["key"]
            if steps[index]["kind"] == "prompt" and key not in prompts:
                prompts.add(key)
                priority = min(counts[key], 1)
            else:
                priority = min(counts[key], ACTIVITY_LINES)
            slots[priority].append(index)
            counts[key] += 1
        keep = [index for slot in slots for index in slot][:STEP_LIMIT]
        return [steps[index] for index in sorted(keep)]
    return steps[-STEP_LIMIT:]

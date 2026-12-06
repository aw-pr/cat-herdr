"""Save tmux chats with a known provider session ID and working directory."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import native

MARK = "@cat-herdr-chat"
PROGRAMS = {"claude": "claude", "codex": "codex"}
OPEN_COMMANDS = {"claude": ("claude", "--resume"), "codex": ("codex", "resume")}


def claude_session(pid):
    if type(pid) is not int or pid <= 0:
        return {}
    path = Path.home() / ".claude" / "sessions" / f"{pid}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def tmux_server(pane):
    parts = (pane.get("key") or "").rsplit(":", 3)
    if len(parts) != 4:
        return ""
    location, server, pane_id, pid = parts
    prefix, _, socket = location.partition(":")
    return f"{socket}:{server}" if prefix == "tmux" and all((socket, server, pane_id, pid)) else ""


def write_save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, indent=2)
            stream.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def pane_order(row):
    pane = row["tmux"]
    return pane.get("session") or "", pane.get("address") or ""


def save_path():
    return native.db_path().with_name("saved-chats.json")


def run_tmux(*words):
    try:
        return subprocess.run(["tmux", *words], capture_output=True, text=True)
    except OSError:
        return None


def tmux_lines(*words):
    done = run_tmux(*words)
    return done.stdout.splitlines() if done is not None and done.returncode == 0 else []


def pane_marks():
    """{pane id: "provider:session id"} for the panes Cat Herdr marked when it reopened a chat."""
    marks = {}
    for line in tmux_lines("list-panes", "-a", "-F", "#{pane_id} #{" + MARK + "}"):
        pane_id, _, value = line.partition(" ")
        if pane_id and value.strip():
            marks[pane_id] = value.strip()
    return marks


def row_chat(row, record, marks=None):
    """(provider, session id, Claude registry entry) for a chat in tmux; the id is "" when none is known."""
    pane = row["tmux"]
    source = record.get("source") or pane.get("source") or ""
    provider = "claude" if source == "cc" else source
    registry = claude_session(pane.get("pid")) if provider == "claude" else {}
    session_id = registry.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        session_id = native.identifier(record.get("harness_session_id"))
    if not session_id and marks:
        marked_provider, _, marked = (marks.get(pane.get("pane")) or "").partition(":")
        if marked_provider == provider:
            session_id = native.identifier(marked)
    return provider, session_id, registry


def save_chats(rows, records):
    path = save_path()
    chats, not_saved = [], []
    server = ""
    marks = None
    for row in sorted((row for row in rows if row.get("tmux")), key=pane_order):
        pane = row["tmux"]
        record = records.get(row["key"], {})
        provider, session_id, registry = row_chat(row, record, marks)
        chat = dict(provider=provider, tmux_session=pane.get("session") or "", name=row["name"])
        if provider not in ("claude", "codex"):
            not_saved.append(dict(chat, reason="provider not covered"))
            continue

        if not session_id and marks is None and path.exists():
            marks = pane_marks()
            provider, session_id, registry = row_chat(row, record, marks)
        if not session_id:
            not_saved.append(dict(chat, reason="no session id"))
            continue

        folders = (registry.get("cwd"), record.get("project_path"), pane.get("cwd"))
        folder = next((value for value in folders if isinstance(value, str) and os.path.isabs(value)), "")
        if not folder:
            not_saved.append(dict(chat, reason="no folder"))
            continue

        if not chats:
            server = tmux_server(pane)
        chats.append(dict(chat, session_id=session_id, folder=folder))

    if chats:
        saved_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        write_save(path, dict(version=1, saved_at=saved_at, tmux_server=server, chats=chats, not_saved=not_saved))
    return path, chats, not_saved


def chat_count(count):
    return f"{count} chat" if count == 1 else f"{count} chats"


def dashboard_message(rows, records):
    try:
        _, chats, not_saved = save_chats(rows, records)
    except OSError as error:
        return f"Could not save chats: {error}"
    if not chats and not not_saved:
        return "No chats to save"
    message = f"Saved {chat_count(len(chats))}" if chats else "No chats saved"
    if not_saved:
        message += f" · {len(not_saved)} not saved · ? explains"
    return message


def command(args, pane):
    if args:
        print("usage: cat-herdr save", file=sys.stderr)
        return 2
    rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    try:
        path, chats, not_saved = save_chats(rows, records)
    except OSError as error:
        print(f"Could not save chats: {error}", file=sys.stderr)
        return 1
    for chat in chats:
        print(f"saved {chat['provider']} {chat['name']} · {chat['folder']}")
    for chat in not_saved:
        reason = chat["reason"]
        if chat["provider"] == "codex" and reason == "no session id":
            reason += " · Set up the Codex status feed with cat-herdr hook-adapter codex"
        print(f"not saved {chat['provider']} {chat['name']} · {reason}")
    if not chats:
        sys.stdout.flush()
        print("No chats to save", file=sys.stderr)
        return 1
    print(f"Saved {chat_count(len(chats))} to {path}")
    return 0


def read_save():
    """(saved_at, chats) from the save file; no chats when it is missing, unreadable or not version 1."""
    try:
        data = json.loads(save_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", []
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("chats"), list):
        return "", []
    fields = ("session_id", "tmux_session", "folder", "name")
    chats = [chat for chat in data["chats"]
             if isinstance(chat, dict) and chat.get("provider") in PROGRAMS
             and all(isinstance(chat.get(field), str) and (chat[field] or field == "name") for field in fields)]
    saved_at = data.get("saved_at")
    return saved_at if isinstance(saved_at, str) else "", chats


def chat_mark(chat):
    return f"{chat['provider']}:{chat['session_id']}"


def restore_plan(rows, records):
    """[(chat, state)] for the saved chats; the state is running, no folder, no <program> or open.

    Marked panes are read only when a saved chat is not matched by id in the rows.
    """
    saved_at, chats = read_save()
    if not chats:
        return dict(saved_at=saved_at, entries=[])
    live = set()
    for row in rows:
        if row.get("tmux"):
            provider, session_id, _ = row_chat(row, records.get(row["key"], {}))
            live.add((provider, session_id))
    marked = None
    entries = []
    for chat in chats:
        running = (chat["provider"], chat["session_id"]) in live
        if not running:
            if marked is None:
                marked = set(pane_marks().values())
            running = chat_mark(chat) in marked
        program = PROGRAMS[chat["provider"]]
        if running:
            state = "running"
        elif not os.path.isdir(chat["folder"]):
            state = "no folder"
        elif not shutil.which(program):
            state = f"no {program}"
        else:
            state = "open"
        entries.append((chat, state))
    return dict(saved_at=saved_at, entries=entries)


def openable(plan):
    return [chat for chat, state in plan["entries"] if state == "open"]


def open_chat(chat, sessions):
    """Open one chat in tmux and mark its pane; the new pane's id, or "" when tmux refused."""
    program, flag = OPEN_COMMANDS[chat["provider"]]
    command = [program, flag, chat["session_id"]]
    name = chat["tmux_session"]
    if name in sessions:
        words = ["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={name}:", "-c", chat["folder"], *command]
    else:
        words = ["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", name, "-c", chat["folder"], *command]
    done = run_tmux(*words)
    pane_id = done.stdout.strip() if done is not None and done.returncode == 0 else ""
    if not pane_id:
        return ""
    sessions.add(name)
    run_tmux("set-option", "-p", "-t", pane_id, MARK, chat_mark(chat))
    return pane_id


def restore_chats(plan):
    """Open the chats in the open state, in file order; [(chat, state, opened)] for every saved chat."""
    sessions = set(tmux_lines("list-sessions", "-F", "#{session_name}")) if openable(plan) else set()
    panes = {}
    for chat in openable(plan):
        panes[id(chat)] = open_chat(chat, sessions)
    if any(panes.values()):
        time.sleep(1)
        existing = set(tmux_lines("list-panes", "-a", "-F", "#{pane_id}"))
        panes = {key: pane_id if pane_id in existing else "" for key, pane_id in panes.items()}
    return [(chat, state, bool(panes.get(id(chat)))) for chat, state in plan["entries"]]


def restore_message(results):
    opened = sum(opened for _, _, opened in results)
    missed = sum(1 for _, state, opened in results if state != "running" and not opened)
    message = f"Opened {chat_count(opened)}"
    if missed:
        message += f" · {missed} not opened · R lists why"
    return message


def restore_notice(plan):
    entries = plan["entries"]
    if not entries:
        return "No saved chats · S saves the chats in tmux"
    if all(state == "running" for _, state in entries):
        return "The saved chat is running" if len(entries) == 1 else f"All {len(entries)} saved chats are running"
    return ""


def home_path(folder):
    home = str(Path.home())
    if folder == home or folder.startswith(home.rstrip("/") + "/"):
        return "~" + folder[len(home.rstrip("/")):]
    return folder


def saved_ago(saved_at, now=None):
    try:
        then = datetime.strptime(saved_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    seconds = max(0, int(((now or datetime.now(timezone.utc)) - then).total_seconds()))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"Saved {seconds // size}{unit} ago"
    return "Saved just now"


def entry_line(chat, state):
    return f"{state:<9}  {chat['provider']:<6}  {chat['name']}  {home_path(chat['folder'])}"


def restore_command(args, pane):
    if args not in ([], ["-n"], ["--dry-run"]):
        print("usage: cat-herdr restore [-n]", file=sys.stderr)
        return 2
    rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    plan = restore_plan(rows, records)
    if not plan["entries"]:
        print("No saved chats", file=sys.stderr)
        return 1
    if args:
        for chat, state in plan["entries"]:
            print(f"{state:<9} {chat['provider']} {chat['name']} {chat['folder']}")
        return 0
    results = restore_chats(plan)
    for chat, state, opened in results:
        word = "opened" if opened else "not opened" if state == "open" else state
        print(f"{word:<10} {chat['provider']} {chat['name']} {chat['folder']}")
    first = next((chat for chat, _, opened in results if opened), None)
    print(f"Opened {chat_count(sum(opened for _, _, opened in results))}")
    if first:
        print(f"tmux attach -t {first['tmux_session']}")
    return 0 if all(opened for _, state, opened in results if state == "open") else 1

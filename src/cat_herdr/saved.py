"""Save tmux chats with a known provider session ID and working directory."""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import native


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


def save_chats(rows, records):
    path = native.db_path().with_name("saved-chats.json")
    chats, not_saved = [], []
    server = ""
    for row in sorted((row for row in rows if row.get("tmux")), key=pane_order):
        pane = row["tmux"]
        record = records.get(row["key"], {})
        source = record.get("source") or pane.get("source") or ""
        provider = "claude" if source == "cc" else source
        chat = dict(provider=provider, tmux_session=pane.get("session") or "", name=row["name"])
        if provider not in ("claude", "codex"):
            not_saved.append(dict(chat, reason="provider not covered"))
            continue

        registry = claude_session(pane.get("pid")) if provider == "claude" else {}
        session_id = registry.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            session_id = native.identifier(record.get("harness_session_id"))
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

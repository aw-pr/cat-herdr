"""Provider hook ingestion and exact-session Agents rows."""

import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .als_runs import EFFORT_TAGS
from .als_tmux import parent_pids
from .config import ConfigError, config_path, load_settings

PROVIDERS = ("claude", "codex", "opencode", "pi")
ASSETS = Path(__file__).with_name("adapters")
LABELS = {"reply": "waiting_input", "approve": "waiting_permission"}
ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
# Provider hooks time out after 3 seconds, so the process read must give up well before that.
PROCESS_READ_SECONDS = 1
ANCESTRY_HOPS = 64
LIFECYCLE = {"SessionStart": "start", "UserPromptSubmit": "working", "Stop": "idle",
             "SessionEnd": "ended", "Interrupt": "idle"}


def identifier(value):
    return value if isinstance(value, str) and ID.fullmatch(value) else ""


def model_observation(model, effort):
    if not isinstance(model, str) or len(model) > 80 or not model.isprintable():
        return "", None
    model = model.strip()
    if not any(char.isalnum() for char in model):
        return "", None
    level = effort if isinstance(effort, str) and effort in EFFORT_TAGS else None
    return model, level


def transition(provider, event):
    """Return only the session, action, request class and opaque request ID."""
    if provider == "opencode":
        kind = event.get("type")
        action = None
        props = event.get("properties")
        if not isinstance(props, dict):
            return None
        sid = identifier(props.get("sessionID"))
        if kind in ("session.created", "session.deleted"):
            info = props.get("info") or {}
            info_id = identifier(info.get("id"))
            if sid and info_id and sid != info_id:
                return None
            sid = sid or info_id
            action = "start" if kind == "session.created" else "ended"
        elif kind == "session.status":
            action = {"busy": "busy", "retry": "busy", "idle": "idle"}.get(
                (props.get("status") or {}).get("type"))
        elif kind in ("session.idle", "chat.message", "adapter.dispose"):
            action = {"session.idle": "idle", "chat.message": "busy",
                      "adapter.dispose": "detached"}[kind]
        elif kind in ("question.asked", "question.replied", "question.rejected",
                      "permission.asked", "permission.replied"):
            category, verb = kind.split(".")
            asking = verb == "asked"
            rid = identifier(props.get("id" if asking else "requestID"))
            if sid and rid:
                return sid, "ask" if asking else "resolve", category, rid
    elif provider == "pi":
        sid = identifier(event.get("session_id"))
        action = {"session_start": "start", "agent_start": "working",
                  "agent_end": "idle", "session_shutdown": "ended"}.get(event.get("type"))
        if action == "start" and event.get("reason") in ("resume", "startup", "reload"):
            action = "resume"
    else:
        if event.get("agent_id"):
            return None
        sid = identifier(event.get("session_id"))
        kind = event.get("hook_event_name")
        action = LIFECYCLE.get(kind)
        if action == "start" and event.get("source") == "resume":
            action = "resume"
        if provider == "claude":
            if kind == "Interrupt":
                action = None
            question = event.get("tool_name") == "AskUserQuestion"
            rid = identifier(event.get("tool_use_id"))
            category = "question" if question else "permission"
            if kind == "PermissionRequest" or (kind == "PreToolUse" and question):
                return (sid, "ask", category, rid) if sid else None
            if kind in ("PostToolUse", "PostToolUseFailure") and rid:
                return (sid, "resolve", category, rid) if sid else None
    return (sid, action, "", "") if sid else None


def db_path():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base).absolute() / "cat-herdr" / "native.sqlite3"


def writable_db():
    path = db_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    return sqlite3.connect(path, timeout=1.5)


def statusline_claude():
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
    except (ValueError, RecursionError, OSError):
        return
    sid = identifier(event.get("session_id"))
    context, model, effort = (event.get(key) for key in ("context_window", "model", "effort"))
    remaining = context.get("remaining_percentage") if isinstance(context, dict) else None
    has_context = type(remaining) in (int, float) and 0 <= remaining <= 100
    name, level = model_observation(model.get("display_name") if isinstance(model, dict) else None,
                                    effort.get("level") if isinstance(effort, dict) else None)
    if sid and (has_context or name):
        try:
            with closing(writable_db()) as db, db:
                if has_context:
                    db.execute("CREATE TABLE IF NOT EXISTS claude_context (sid TEXT PRIMARY KEY, remaining INTEGER)")
                    db.execute("INSERT OR REPLACE INTO claude_context VALUES (?, ?)", (sid, round(remaining)))
                if name:
                    db.execute("CREATE TABLE IF NOT EXISTS claude_models (sid TEXT PRIMARY KEY, model TEXT, effort TEXT)")
                    db.execute("INSERT OR REPLACE INTO claude_models VALUES (?, ?, ?)", (sid, name, level))
        except (sqlite3.Error, OSError):
            pass
    try:
        settings = load_settings(config_path())
        if settings and settings.subscription_usage:
            from .subscription_usage import save_claude
            save_claude(event.get("rate_limits"))
    except (ConfigError, OSError):
        # A status line must keep working even when the feed is unavailable.
        pass


def claude_reading(query, sid):
    path = db_path()
    try:
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute(query, (sid,)).fetchone()
    except (OSError, sqlite3.Error):
        pass
    return None


def claude_context_left(sid):
    row = claude_reading("SELECT remaining FROM claude_context WHERE sid=?", sid)
    return row[0] if row else None


def claude_model(sid):
    row = claude_reading("SELECT model, effort FROM claude_models WHERE sid=?", sid)
    return model_observation(*row) if row else ("", None)


def update_request(db, key, action, category, rid):
    """Return the new display label only if the pending set changed."""
    provider, _ = key
    request_key = (*key, category, rid)
    predicate = "provider=? AND sid=? AND category=? AND rid=?"
    known = db.execute(f"SELECT pending FROM requests WHERE {predicate}", request_key).fetchone()
    if action == "ask":
        # Claude may announce an identified question again in an
        # ID-less permission callback for the same AskUserQuestion.
        if provider == "claude" and category == "question" and not rid and db.execute(
            "SELECT 1 FROM requests WHERE provider=? AND sid=? AND category=? AND pending=1",
            (*key, category),
        ).fetchone():
            return None
        if known:
            return None
        db.execute("INSERT INTO requests VALUES (?, ?, ?, ?, 1)", request_key)
    elif known == (1,):
        db.execute(f"UPDATE requests SET pending=0 WHERE {predicate}", request_key)
    else:
        return None
    pending = db.execute("""SELECT category FROM requests WHERE provider=? AND sid=?
                            AND pending=1 ORDER BY rowid DESC LIMIT 1""", key).fetchone()
    return {"question": "reply", "permission": "approve"}[pending[0]] if pending else "working"


def hook_location(provider):
    # A server-side plugin can serve several TUIs. Only local interactive
    # Claude and Pi hooks can supply a per-client tmux location.
    socket = pane = ""
    pid = 0
    if provider in ("claude", "pi"):
        socket = os.environ.get("TMUX", "").rsplit(",", 2)[0]
        pane = os.environ.get("TMUX_PANE", "")
        raw_pid = os.environ.get("CAT_HERDR_HOOK_PID", "")
        pid = int(raw_pid) if re.fullmatch(r"[0-9]{1,10}", raw_pid) else 0
        if not pid or not os.path.isabs(socket) or not re.fullmatch(r"%\d+", pane):
            socket = pane = ""
    return socket, pane, pid


def process_ancestors(pid):
    """Ancestor PIDs of pid, nearest first. Empty when the process table cannot be read in time."""
    try:
        parents = parent_pids(timeout=PROCESS_READ_SECONDS)
    except Exception:
        # Parentage is optional; a hook must still record its event.
        return ()
    found, current = [], pid
    for _ in range(ANCESTRY_HOPS):
        current = parents.get(current, 0)
        if current <= 1 or current == pid or current in found:
            break
        found.append(current)
    return tuple(found)


def record_process_parent(db, key, ancestors):
    """Link to the one live session at the nearest ancestor PID that any live session holds."""
    for ancestor in ancestors:
        holders = db.execute("""SELECT provider, sid FROM sessions WHERE pid=?
                                AND label NOT IN ('ended', 'detached')
                                AND NOT (provider=? AND sid=?)""", (ancestor, *key)).fetchall()
        if len(holders) > 1:
            return
        if holders:
            db.execute("""CREATE TABLE IF NOT EXISTS process_parents (
                provider TEXT, sid TEXT, parent_provider TEXT, parent_sid TEXT, PRIMARY KEY (provider, sid))""")
            db.execute("INSERT OR REPLACE INTO process_parents VALUES (?, ?, ?, ?)", (*key, *holders[0]))
            return


def ingest(provider, event):
    change = transition(provider, event)
    if not change:
        return "unknown"
    sid, action, category, rid = change
    thread = identifier(os.environ.get("CODEX_THREAD_ID"))
    parent = thread if thread != sid else ""
    socket, pane, pid = hook_location(provider)
    # Read the process table before taking the write lock, so a slow read never holds up other hooks.
    ancestors = process_ancestors(pid) if pid else ()
    if not action and not parent and not ancestors:
        return "unknown"
    with closing(writable_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            provider TEXT, sid TEXT, label TEXT, activity TEXT, socket TEXT, pane TEXT, pid INTEGER, observer TEXT,
            PRIMARY KEY (provider, sid))""")
        if parent:
            db.execute("""CREATE TABLE IF NOT EXISTS codex_parents (
                provider TEXT, sid TEXT, thread TEXT, PRIMARY KEY (provider, sid))""")
            db.execute("INSERT OR REPLACE INTO codex_parents VALUES (?, ?, ?)", (provider, sid, parent))
        if ancestors:
            record_process_parent(db, (provider, sid), ancestors)
        if not action:
            return "unknown"
        db.execute("""CREATE TABLE IF NOT EXISTS requests (
            provider TEXT, sid TEXT, category TEXT, rid TEXT, pending INTEGER,
            PRIMARY KEY (provider, sid, category, rid))""")
        key = (provider, sid)
        observer = identifier(os.environ.get("CAT_HERDR_OBSERVER")) if provider == "opencode" else ""
        old = db.execute("SELECT label, observer FROM sessions WHERE provider=? AND sid=?", key).fetchone()
        label = old[0] if old else "unknown"
        if label == "ended" and action != "resume":
            return label
        if action == "detached" and (not old or old[1] != observer):
            return label
        if label == "detached" and (old[1] == observer or action == "resolve"):
            return label
        if action in ("ask", "resolve"):
            updated = update_request(db, key, action, category, rid)
            if updated is None:
                return label
            label = updated
        elif action == "busy" and label in ("approve", "reply"):
            return label
        elif action == "start" and old and label not in ("ended", "detached"):
            return label
        else:
            db.execute("UPDATE requests SET pending=0 WHERE provider=? AND sid=? AND pending=1", key)
            db.execute("DELETE FROM requests WHERE provider=? AND sid=? AND rid=''", key)
            label = {"start": "idle", "resume": "idle", "busy": "working"}.get(action, action)
        now = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (*key, label, now, socket, pane, pid, observer))
    return label


def snapshots():
    path = db_path()
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM sessions ORDER BY provider, sid").fetchall()
    except sqlite3.Error:
        return []


def pane_hints(native):
    for item in native:
        if item["pane"] and item["label"] not in ("ended", "detached"):
            mux = dict(name="tmux", socket=item["socket"], pane_id=item["pane"])
            yield dict(source="cc" if item["provider"] == "claude" else item["provider"],
                       pid=item["pid"], terminal=dict(multiplexer=mux))


def published_identity(record):
    source = record.get("source")
    sid = identifier(record.get("harness_session_id"))
    if sid and source in ("cc", "codex", "opencode", "pi"):
        return source, sid
    return None


def parent_links(db, query):
    try:
        return {("cc" if provider == "claude" else provider, sid): parent
                for provider, sid, *parent in db.execute(query)}
    except sqlite3.Error:
        # A database with no parent observations of this kind has no relationship table.
        return {}


def link_parents(rows, records):
    """Resolve hook identities against the surviving rows, after native and published rows merge.

    A recorded process parent takes precedence: while its row is gone the child stays top-level
    rather than falling back to its Codex thread."""
    path = db_path()
    if not rows or not path.is_file():
        return
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            threads = parent_links(db, "SELECT provider, sid, thread FROM codex_parents")
            processes = parent_links(db, "SELECT provider, sid, parent_provider, parent_sid FROM process_parents")
    except sqlite3.Error:
        return
    by_identity = {}
    for row in rows:
        identity = published_identity(records[row["key"]])
        if identity:
            by_identity.setdefault(identity, []).append(row["key"])
    for row in rows:
        identity = published_identity(records[row["key"]])
        if identity in processes:
            provider, sid = processes[identity]
            matches = by_identity.get(("cc" if provider == "claude" else provider, sid), ())
        elif identity in threads:
            matches = by_identity.get(("codex", threads[identity][0]), ())
        else:
            continue
        if len(matches) == 1 and matches[0] != row["key"]:
            row["parent_key"] = matches[0]


def merge_rows(rows, records, native, ended_ids, activity_time):
    """Prefer the harness session ID. Bind local hooks only to unique pane coordinates."""
    by_session = {}
    for row in rows:
        identity = published_identity(records[row["key"]])
        if identity:
            by_session.setdefault(identity, []).append(row)
    locations = {}
    for item in native:
        if item["pane"] and item["label"] not in ("ended", "detached"):
            loc = (item["provider"], item["socket"], item["pane"])
            locations[loc] = locations.get(loc, 0) + 1

    for item in native:
        provider, sid, label = item["provider"], item["sid"], item["label"]
        source = "cc" if provider == "claude" else provider
        identity = (source, sid)
        matches = by_session.get(identity, [])
        if identity in ended_ids:
            continue
        if label in ("ended", "detached"):
            for row in matches:
                records.pop(row["key"])
                rows.remove(row)
            continue
        loc = (provider, item["socket"], item["pane"])
        if not matches and locations.get(loc) == 1:
            matches = [row for row in rows if row.get("tmux") and not row.get("cctop_session_id")
                       and row["tmux"].get("source") == source
                       and row["tmux"].get("pid") == item["pid"]
                       and (row["tmux"].get("socket"), row["tmux"].get("pane")) == loc[1:]]
        if len(matches) == 1:
            row = matches[0]
        else:
            key = f"native/{provider}/{sid}"
            row = dict(key=key, name=sid, tmux=None)
            rows.append(row)
            records[key] = {}
        row["status"] = LABELS.get(label, label)
        record = records[row["key"]]
        record.update(source=source, harness_session_id=sid)
        previous = activity_time(record.get("last_activity"))
        if previous is None or activity_time(item["activity"]) >= previous:
            record["last_activity"] = item["activity"]


def command(args):
    if len(args) != 2 or args[1] not in PROVIDERS:
        raise SystemExit("usage: cat-herdr (hook-event|hook-adapter) {claude,codex,opencode,pi}")
    verb, provider = args
    if verb == "hook-adapter":
        suffix = {"claude": "json", "codex": "json", "opencode": "js", "pi": "ts"}[provider]
        sys.stdout.write((ASSETS / f"{provider}.{suffix}").read_text(encoding="utf-8"))
        return
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError
        print(ingest(provider, event))
    except (ValueError, TypeError, AttributeError, sqlite3.Error, OSError):
        raise SystemExit("cat-herdr: invalid hook event or unavailable native state") from None

"""Save tmux chats with a known provider session ID and working directory."""

import calendar
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, native
from .als_runs import EFFORT_TAGS
from .usage import chat_effort
from .als_tmux import output

MARK = "@cat-herdr-chat"
LAUNCHER_MARK = "@cat-herdr-launcher"
LAUNCHER_MARK_VALUE = re.compile(r"[A-Za-z0-9_]{1,16}")
PROGRAMS = {"claude": "claude", "codex": "codex"}
ROLLOUT_NAME = re.compile(r"-([0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})\.jsonl$")
LAUNCH_FLAGS = {
    "claude": dict(
        valued=("--model", "--effort", "--permission-mode", "--add-dir"),
        alone=("--dangerously-skip-permissions", "--remote-control"),
    ),
    "codex": dict(
        valued=("-m", "--model", "-s", "--sandbox", "-a", "--ask-for-approval", "-p", "--profile", "-c"),
        alone=("--dangerously-bypass-approvals-and-sandbox",),
    ),
}
CODEX_EFFORT_KEY = "model_reasoning_effort="
LAUNCHER_FIELDS = ("base", "name", "session_id", "folder", "provider", "effort")
LAUNCHER_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
LAUNCHER_TIMEOUT = 20


def launch_flags(provider, args):
    """The allowlisted flags of an agent command line, with their values, in their original order."""
    allowed = LAUNCH_FLAGS.get(provider)
    if allowed is None or not isinstance(args, (list, tuple)):
        return []
    words = [word for word in args if isinstance(word, str)][1:]

    def kept(flag, value):
        return flag != "-c" or value.startswith(CODEX_EFFORT_KEY)

    launch, index = [], 0
    while index < len(words):
        word = words[index]
        flag, joined, value = word.partition("=")
        index += 1
        if word in allowed["alone"]:
            launch.append(word)
        elif joined and flag in allowed["valued"] and flag != "-c":
            launch.append(word)
        elif word in allowed["valued"]:
            following = words[index] if index < len(words) else ""
            if following and not following.startswith("-") and kept(word, following):
                launch.extend((word, following))
                index += 1
    return launch


def chat_launch(chat):
    launch = chat.get("launch")
    return launch if isinstance(launch, list) and all(isinstance(word, str) for word in launch) else []


def launch_model_effort(chat):
    """(model, effort) from the flags a chat was started with; each is "" when not given."""
    launch, model, effort = chat_launch(chat), "", ""
    for index, word in enumerate(launch):
        flag, joined, value = word.partition("=")
        if not joined:
            value = launch[index + 1] if index + 1 < len(launch) else ""
            flag = word
        if flag in ("--model", "-m"):
            model = value
        elif flag == "--effort":
            effort = value
        elif flag == "-c" and value.startswith(CODEX_EFFORT_KEY):
            effort = value[len(CODEX_EFFORT_KEY):].strip("\"'")
    return model, effort


def launch_summary(chat):
    """The model and effort a chat was started with, as words to show after its provider."""
    return " ".join(part for part in launch_model_effort(chat) if part)


def restore_effort(chat):
    """The thinking level to reopen a chat at: the level it last reported, else the one it was started with."""
    effort = chat.get("effort")
    if isinstance(effort, str) and effort in EFFORT_TAGS:
        return effort
    return launch_model_effort(chat)[1]


def open_command(chat):
    launch = chat_launch(chat)
    if chat["provider"] == "claude":
        return ["claude", *launch, "--resume", chat["session_id"]]
    return ["codex", "resume", *launch, chat["session_id"]]


def claude_session(pid):
    if type(pid) is not int or pid <= 0:
        return {}
    path = Path.home() / ".claude" / "sessions" / f"{pid}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def process_ids(pane):
    """The pane's own pid then its descendants, leaving out anything that is not a pid."""
    descendants = pane.get("descendants")
    ids = [pane.get("pid"), *(descendants if isinstance(descendants, (list, tuple)) else ())]
    return [pid for pid in ids if type(pid) is int and pid > 0]


def claude_registry(pane):
    """The first registry file of the pane's process or its descendants that holds a session id."""
    for pid in process_ids(pane):
        data = claude_session(pid)
        if isinstance(data.get("sessionId"), str) and data["sessionId"]:
            return data
    return {}


def resume_id(args):
    """The session id after `resume` on a Codex command line, "" when there is none."""
    words = [word for word in args if isinstance(word, str)] if isinstance(args, (list, tuple)) else []
    if "resume" not in words:
        return ""
    return next((found for word in words[words.index("resume") + 1:] if (found := native.identifier(word))), "")


def tmux_server(pane):
    parts = (pane.get("key") or "").rsplit(":", 3)
    if len(parts) != 4:
        return ""
    location, server, pane_id, pid = parts
    prefix, _, socket = location.partition(":")
    return f"{socket}:{server}" if prefix == "tmux" and all((socket, server, pane_id, pid)) else ""


def write_save(path, data):
    write_private_json(path, data)


def write_private_json(path, data):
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


HISTORY_SECONDS = 604800


def history_dir():
    return save_path().with_name("saves")


def saved_epoch(saved_at):
    try:
        return calendar.timegm(time.strptime(saved_at, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def history_entries():
    """[(path, data)] for the valid saves in the history, newest first."""
    found = []
    try:
        names = sorted(history_dir().glob("*.json"))
    except OSError:
        return []
    for path in names:
        data = load_save(path)
        if data and saved_epoch(data.get("saved_at")) is not None:
            found.append((path, data))
    found.sort(key=lambda item: (item[1]["saved_at"], item[0].name), reverse=True)
    return found


def chat_identities(data):
    return {(chat.get("provider"), chat.get("session_id"), chat.get("tmux_session"))
            for chat in data.get("chats", ()) if isinstance(chat, dict)}


def history_path(saved_at):
    stem = saved_at.replace(":", "-")
    directory = history_dir()
    path, number = directory / f"{stem}.json", 1
    while path.exists():
        number += 1
        path = directory / f"{stem}-{number}.json"
    return path


def write_history(data, kind):
    entries = history_entries()
    if kind == "automatic" and entries and chat_identities(entries[0][1]) == chat_identities(data):
        return
    write_private_json(history_path(data["saved_at"]), dict(data, kind=kind))
    cutoff = time.time() - HISTORY_SECONDS
    newest = history_entries()[0][0]
    for path, entry in history_entries():
        if path != newest and saved_epoch(entry["saved_at"]) < cutoff:
            path.unlink(missing_ok=True)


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


def launcher_marks():
    """{pane id: launcher key} for the panes a launcher marked with a value of the allowed grammar."""
    marks = {}
    for line in tmux_lines("list-panes", "-a", "-F", "#{pane_id} #{" + LAUNCHER_MARK + "}"):
        pane_id, _, value = line.partition(" ")
        if pane_id and LAUNCHER_MARK_VALUE.fullmatch(value):
            marks[pane_id] = value
    return marks


def row_chat(row, record, marks=None):
    """(provider, session id, Claude registry entry) for a chat in tmux; the id is "" when none is known."""
    pane = row["tmux"]
    source = record.get("source") or pane.get("source") or ""
    provider = "claude" if source == "cc" else source
    registry = claude_registry(pane) if provider == "claude" else {}
    session_id = registry.get("sessionId") or native.identifier(record.get("harness_session_id"))
    if not session_id and provider == "codex":
        session_id = resume_id(pane.get("args"))
    if not session_id and marks:
        marked_provider, _, marked = (marks.get(pane.get("pane")) or "").partition(":")
        if marked_provider == provider:
            session_id = native.identifier(marked)
    return provider, session_id, registry


def codex_sessions_dir():
    configured = os.environ.get("CODEX_HOME")
    return (Path(configured) if configured else Path.home() / ".codex") / "sessions"


def open_session_files(pids):
    """{pid: [session file path]} for the Codex session files these processes hold open."""
    sessions = codex_sessions_dir()
    prefixes = {str(sessions) + os.sep, os.path.realpath(sessions) + os.sep}
    held, current = {}, None
    for line in output("lsof", "-Fn", "-p", ",".join(map(str, pids))).splitlines():
        if line.startswith("p") and line[1:].isdecimal():
            current = int(line[1:])
        elif line.startswith("n") and current is not None:
            name = line[1:]
            if name.startswith(tuple(prefixes)) and ROLLOUT_NAME.search(name):
                held.setdefault(current, []).append(name)
    return held


def file_session(path):
    """(session id, working folder) of a Codex session file named for its id; the id is "" when the name has none."""
    named = ROLLOUT_NAME.search(path)
    session_id = native.identifier(named.group(1)) if named else ""
    if not session_id:
        return "", ""
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            first = json.loads(stream.readline())
        folder = first["payload"]["cwd"]
    except (OSError, ValueError, KeyError, TypeError):
        return session_id, ""
    return session_id, folder if isinstance(folder, str) else ""


def open_file_chats(wanted):
    """{index: (session id, folder)} for the Codex chats whose open session files agree on one id.

    wanted is [(index, pane)]; one lsof runs for all of them.
    """
    pids = {pid for _, pane in wanted for pid in process_ids(pane)}
    held = open_session_files(sorted(pids)) if pids else {}
    found = {}
    for index, pane in wanted:
        files = [(file_session(path)) for pid in process_ids(pane) for path in held.get(pid, ())]
        files = [file for file in files if file[0]]
        if len({session_id for session_id, _ in files}) == 1:
            session_id = files[0][0]
            found[index] = (session_id, next((folder for found_id, folder in files if folder), ""))
    return found


def save_chats(rows, records, *, automatic_plan=None):
    path = save_path()
    chats, not_saved = [], []
    server = ""
    marks = automatic_plan.get("marks") if automatic_plan is not None else None
    live = set()
    found = []
    pane_launchers = automatic_plan.get("launcher_marks") if automatic_plan is not None else None
    for row in sorted((row for row in rows if row.get("tmux")), key=pane_order):
        pane = row["tmux"]
        record = records.get(row["key"], {})
        # Pane IDs are local to a server. A thin snapshot can supply a feed ID
        # without enough information to attribute a tmux mark to its pane.
        can_read_mark = automatic_plan is None or bool(tmux_server(pane))
        provider, session_id, registry = row_chat(row, record, marks if can_read_mark else None)
        if provider in ("claude", "codex") and not session_id and can_read_mark and marks is None and path.exists():
            marks = pane_marks()
            provider, session_id, registry = row_chat(row, record, marks)
        found.append([row, provider, session_id, registry, ""])

    wanted = [(index, item[0]["tmux"]) for index, item in enumerate(found)
              if item[1] == "codex" and not item[2] and process_ids(item[0]["tmux"])]
    if wanted:
        for index, (session_id, folder) in open_file_chats(wanted).items():
            found[index][2], found[index][4] = session_id, folder

    for row, provider, session_id, registry, file_folder in found:
        pane = row["tmux"]
        record = records.get(row["key"], {})
        chat = dict(provider=provider, tmux_session=pane.get("session") or "", name=row["name"])
        if provider not in ("claude", "codex"):
            not_saved.append(dict(chat, reason="provider not covered"))
            continue
        if not session_id:
            not_saved.append(dict(chat, reason="no session id"))
            continue

        live.add(f"{provider}:{session_id}")
        folders = (registry.get("cwd"), record.get("project_path"), file_folder, pane.get("cwd"))
        folder = next((value for value in folders if isinstance(value, str) and os.path.isabs(value)), "")
        if not folder:
            not_saved.append(dict(chat, reason="no folder"))
            continue

        if not chats:
            server = tmux_server(pane)
        entry = dict(chat, session_id=session_id, folder=folder)
        if isinstance(pane.get("args"), (list, tuple)) and pane["args"]:
            entry["launch"] = launch_flags(provider, pane["args"])
        effort = chat_effort(provider, session_id)
        if effort:
            entry["effort"] = effort
        if automatic_plan is None or tmux_server(pane):
            if pane_launchers is None:
                pane_launchers = launcher_marks()
            if pane.get("pane") in pane_launchers:
                entry["launcher"] = pane_launchers[pane["pane"]]
        chats.append(entry)

    if chats and automatic_plan is not None and waiting_chats(path, server, automatic_plan, live, marks):
        return path, [], not_saved
    if chats:
        saved_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        data = dict(version=1, saved_at=saved_at, tmux_server=server, chats=chats, not_saved=not_saved)
        write_save(path, data)
        write_history(data, "manual" if automatic_plan is None else "automatic")
    return path, chats, not_saved


class DashboardAutosave:
    def __init__(self):
        self.snapshot = None
        self.plan = {}
        self.last_attempt = None
        self.error_shown = False
        self.launchers, self.panes_read = {}, set()

    def read_launcher_marks(self):
        """Read the launcher marks when a save is due or a pane appeared since the last read, so a save at exit needs no tmux."""
        rows, records = self.snapshot
        panes = {row["tmux"]["key"] for row in rows if row.get("tmux") and tmux_server(row["tmux"])
                 and row_chat(row, records.get(row["key"], {}))[1]}
        if panes and (self.due() or not panes <= self.panes_read):
            self.launchers, self.panes_read = launcher_marks(), panes

    def remember(self, rows, records):
        self.snapshot = rows, records
        self.plan = {}

    def due(self):
        return self.last_attempt is None or time.monotonic() - self.last_attempt >= 900

    def refresh(self):
        self.plan = restore_plan(*self.snapshot)
        self.read_launcher_marks()
        if not self.due():
            return len(openable(self.plan)), ""
        written, error = self.save()
        return (0 if written else len(openable(self.plan))), error

    def refresh_when_due(self):
        """The refresh of a page that shows no restore count: the saved chats are planned only for a save."""
        return self.refresh()[1] if self.due() else ""

    def save(self):
        if self.snapshot is None:
            return False, ""
        try:
            _, chats, _ = save_chats(*self.snapshot, automatic_plan=dict(self.plan, launcher_marks=self.launchers))
            return bool(chats), ""
        except Exception as error:
            if not self.error_shown:
                self.error_shown = True
                return False, f"Could not save chats: {error}"
            return False, ""
        finally:
            self.last_attempt = time.monotonic()

    def manual_save(self, rows, records):
        try:
            _, chats, not_saved = save_chats(rows, records)
        except OSError as error:
            return f"Could not save chats: {error}"
        if chats:
            self.last_attempt = time.monotonic()
        if not chats and not not_saved:
            return "No chats to save"
        message = f"Saved {chat_count(len(chats))}" if chats else "No chats saved"
        if not_saved:
            message += f" · {len(not_saved)} not saved · ? explains"
        return message


def chat_count(count):
    return f"{count} chat" if count == 1 else f"{count} chats"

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


def load_save(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("chats"), list):
        return {}
    return data


def saved_entries(data):
    fields = ("session_id", "tmux_session", "folder", "name")
    return [chat for chat in data.get("chats", ())
             if isinstance(chat, dict) and chat.get("provider") in ("claude", "codex")
             and all(isinstance(chat.get(field), str) and (chat[field] or field == "name") for field in fields)]


def read_save(data=None):
    if data is None:
        data = load_save(save_path())
    saved_at = data.get("saved_at")
    return saved_at if isinstance(saved_at, str) else "", saved_entries(data)


def chat_mark(chat):
    return f"{chat['provider']}:{chat['session_id']}"


def chat_identity(chat):
    return chat["provider"], chat["session_id"]


def waiting_chats(path, server, plan, live, marks):
    data = load_save(path)
    previous = data.get("tmux_server")
    if not isinstance(previous, str) or not previous or previous == server:
        return False
    if data["chats"] == plan.get("data", {}).get("chats"):
        return any(state != "running" for _, state in plan["entries"])
    # The save can change between the refresh and the quit trigger.
    known = live.union((marks or {}).values())
    return any(chat_mark(chat) not in known for chat in saved_entries(data))


def restore_plan(rows, records, data=None, shared=None):
    """[(chat, state)] for the saved chats; the state is running, no folder, no <program> or open.

    Marked panes are read only when a saved chat is not matched by id in the rows. Plans made
    from one snapshot can be given the same `shared` dict, and then read them once between them.
    """
    shared = {} if shared is None else shared
    if "current" not in shared:
        shared["current"] = load_save(save_path())
    current = shared["current"]
    data = current if data is None else data
    saved_at, chats = read_save(data)
    plan = dict(data=data, current=current, saved_at=saved_at, entries=[], marks=None)
    if not chats:
        return plan
    folders, programs = shared.setdefault("folders", {}), shared.setdefault("programs", {})
    if "live" not in shared:
        shared["live"] = set()
        for row in rows:
            if row.get("tmux"):
                provider, session_id, _ = row_chat(row, records.get(row["key"], {}))
                shared["live"].add((provider, session_id))
    for chat in chats:
        running = chat_identity(chat) in shared["live"]
        if not running:
            if "marks" not in shared:
                shared["marks"] = pane_marks()
                shared["marked"] = set(shared["marks"].values())
            plan["marks"] = shared["marks"]
            running = chat_mark(chat) in shared["marked"]
        program = PROGRAMS[chat["provider"]]
        if running:
            state = "running"
        elif not looked_up(folders, chat["folder"], os.path.isdir):
            state = "no folder"
        elif not looked_up(programs, program, shutil.which):
            state = f"no {program}"
        else:
            state = "open"
        plan["entries"].append((chat, state))
    return plan


def looked_up(cache, key, find):
    if key not in cache:
        cache[key] = find(key)
    return cache[key]


def openable(plan):
    return [chat for chat, state in plan["entries"] if state == "open"]


def choose(plan, chats=None):
    """The plan narrowed to these saved chats, all of them when none are given.

    A chat saved twice, with one provider and session id, is kept once, so a restore never opens it twice.
    """
    wanted = None if chats is None else {id(chat) for chat in chats}
    seen, entries = set(), []
    for chat, state in plan["entries"]:
        if (wanted is None or id(chat) in wanted) and chat_identity(chat) not in seen:
            seen.add(chat_identity(chat))
            entries.append((chat, state))
    return dict(plan, entries=entries)


def named_chats(plan, names):
    """(the plan's chats whose name or tmux session is one of the names, the names that match none)."""
    chats = [chat for chat, _ in plan["entries"] if chat["name"] in names or chat["tmux_session"] in names]
    known = {word for chat in chats for word in (chat["name"], chat["tmux_session"])}
    return chats, [name for name in dict.fromkeys(names) if name not in known]


def launcher_words(value):
    """The words of a launcher command, with its first `~` expanded; ValueError when the command is unusable."""
    try:
        words = shlex.split(value)
    except ValueError:
        raise ValueError("bad launcher command") from None
    if not words or any(name not in LAUNCHER_FIELDS for word in words for name in LAUNCHER_PLACEHOLDER.findall(word)):
        raise ValueError("bad launcher command")
    if words[0] == "~" or words[0].startswith("~/"):
        words[0] = str(Path.home()) + words[0][1:]
    return words


def configured_launchers():
    try:
        settings = config.load_settings(config.config_path())
    except config.ConfigError:
        return ()
    return settings.launchers if settings else ()


def chat_launcher(chat, launchers):
    """(key, command) of the configured launcher the chat was saved with, or None."""
    key = chat.get("launcher")
    return next(((name, command) for name, command in launchers if name == key), None) if isinstance(key, str) else None


def launcher_base(session, key):
    """The tmux session name without a trailing -key, when something is left before it."""
    ending = "-" + key
    return session[:-len(ending)] if session.endswith(ending) and len(session) > len(ending) else session


def launcher_vias(plan, launchers=None, sessions=None):
    """{id(chat): launcher key} for the chats in the open state that restore would open through a launcher.

    tmux is asked for its session names unless the caller already holds them.
    """
    launchers = configured_launchers() if launchers is None else launchers
    chats = openable(plan) if launchers else []
    if sessions is not None:
        sessions = set(sessions)
    else:
        sessions = set(tmux_lines("list-sessions", "-F", "#{session_name}")) if chats else set()
    vias = {}
    for chat in chats:
        name = chat["tmux_session"]
        found = chat_launcher(chat, launchers)
        if found and name not in sessions:
            vias[id(chat)] = found[0]
        sessions.add(name)
    return vias


def last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def launcher_open(chat, key, command):
    """(pane id, "") when the user's launcher opened the chat's session, else ("", the reason)."""
    name = chat["tmux_session"]
    try:
        words = launcher_words(command)
    except ValueError as error:
        return "", str(error)
    values = dict(base=launcher_base(name, key), name=name, session_id=chat["session_id"],
                  folder=chat["folder"], provider=chat["provider"], effort=restore_effort(chat))
    argv = [LAUNCHER_PLACEHOLDER.sub(lambda found: values[found.group(1)], word) for word in words]
    try:
        done = subprocess.run(argv, cwd=chat["folder"], capture_output=True, text=True, timeout=LAUNCHER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "", "launcher timed out"
    except OSError as error:
        return "", f"launcher could not start: {error.strerror or error}"
    if done.returncode != 0:
        return "", last_line(done.stderr) or f"launcher exited {done.returncode}"
    panes = tmux_lines("list-panes", "-t", f"={name}", "-F", "#{pane_id}")
    if not panes:
        return "", "launcher left no tmux session"
    return panes[0], ""


def open_chat(chat, sessions, launchers=(), reasons=None):
    """Open one chat in tmux and mark its pane; the new pane's id, or "" when it did not open.

    The reason a chat did not open is stored in reasons under id(chat).
    """
    name = chat["tmux_session"]
    found = chat_launcher(chat, launchers) if name not in sessions else None
    if found:
        pane_id, reason = launcher_open(chat, *found)
        if reasons is not None and reason:
            reasons[id(chat)] = reason
    else:
        command = open_command(chat)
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


def session_names():
    return set(tmux_lines("list-sessions", "-F", "#{session_name}"))


def clashing_sessions(plan, sessions=None):
    """The tmux session names, in file order, that chats in the open state would join and tmux already has."""
    chats = openable(plan)
    if not chats:
        return []
    sessions = session_names() if sessions is None else sessions
    return list(dict.fromkeys(chat["tmux_session"] for chat in chats if chat["tmux_session"] in sessions))


def keeps_ending(chat, launchers):
    """True when the chat's launcher is configured and its tmux session name ends with -<launcher>."""
    found = chat_launcher(chat, launchers)
    return bool(found) and launcher_base(chat["tmux_session"], found[0]) != chat["tmux_session"]


def numbered_name(chat, taken, launchers=None):
    """The first of name-2, name-3 ... not in taken; a launcher's ending stays last (base-2-key)."""
    launchers = configured_launchers() if launchers is None else launchers
    name = chat["tmux_session"]
    base = launcher_base(name, chat["launcher"]) if keeps_ending(chat, launchers) else name
    tail = name[len(base):]
    number = 2
    while f"{base}-{number}{tail}" in taken:
        number += 1
    return f"{base}-{number}{tail}"


def new_session_names(plan, clashes, sessions):
    """{clashing session: the name restore would use instead}; every name is distinct and unused in tmux or the plan."""
    chats = openable(plan)
    taken = set(sessions) | {chat["tmux_session"] for chat in chats}
    launchers = configured_launchers()
    names = {}
    for name in clashes:
        named = [chat for chat in chats if chat["tmux_session"] == name]
        chat = next((chat for chat in named if keeps_ending(chat, launchers)), dict(tmux_session=name))
        names[name] = numbered_name(chat, taken, launchers)
        taken.add(names[name])
    return names


def restore_chats(plan, renames=None):
    """Open the chats in the open state, in file order; [(chat, state, opened)] for every saved chat.

    A chat whose tmux session exists opens as a new window in it, and is listed in plan["clashed"],
    unless renames maps that session to another name, which the chat then opens under.
    """
    chats = openable(plan)
    sessions = session_names() if chats else set()
    panes = {}
    launchers = configured_launchers() if chats else ()
    plan["reasons"] = {}
    plan["clashed"] = [chat for chat in chats if chat["tmux_session"] in sessions]
    for chat in chats:
        renamed = chat if not renames or chat["tmux_session"] not in renames else dict(chat, tmux_session=renames[chat["tmux_session"]])
        reasons = {}
        panes[id(chat)] = open_chat(renamed, sessions, launchers, reasons)
        if id(renamed) in reasons:
            plan["reasons"][id(chat)] = reasons[id(renamed)]
    if any(panes.values()):
        time.sleep(1)
        existing = set(tmux_lines("list-panes", "-a", "-F", "#{pane_id}"))
        panes = {key: pane_id if pane_id in existing else "" for key, pane_id in panes.items()}
    if chats:
        release_restore_guard(plan)
    return [(chat, state, bool(panes.get(id(chat)))) for chat, state in plan["entries"]]


def release_restore_guard(plan):
    done = run_tmux("display-message", "-p", "#{socket_path}:#{pid}")
    server = done.stdout.strip() if done is not None and done.returncode == 0 else ""
    data = plan["current"]
    if server and data and server != data.get("tmux_server"):
        path = save_path()
        if load_save(path) == data:
            try:
                write_save(path, dict(data, tmux_server=server))
            except OSError:
                pass


def restore_message(results):
    opened = sum(opened for _, _, opened in results)
    missed = sum(1 for _, state, opened in results if state != "running" and not opened)
    message = f"Opened {chat_count(opened)}"
    if missed:
        message += f" · {missed} not opened · ? explains"
    return message


def home_path(folder):
    home = str(Path.home())
    if folder == home or folder.startswith(home.rstrip("/") + "/"):
        return "~" + folder[len(home.rstrip("/")):]
    return folder


def entry_line(chat, state, via=""):
    shown = launch_summary(chat)
    provider = f"{chat['provider']} {shown}" if shown else chat["provider"]
    state = f"{state} via {via}" if via else state
    return f"{state:<9}  {provider:<6}  {chat['name']}  {home_path(chat['folder'])}"


def saves_command(args):
    if args:
        print("usage: cat-herdr saves", file=sys.stderr)
        return 2
    entries = history_entries()
    if not entries:
        print("No saves", file=sys.stderr)
        return 1
    for number, (_, data) in enumerate(entries, 1):
        print(f"{number}  {save_line(entries, number - 1, '%Y-%m-%d %H:%M')}")
    return 0


def history_chat_ids(data):
    return {(chat.get("provider"), chat.get("session_id"))
            for chat in data.get("chats", ()) if isinstance(chat, dict)}


def saved_time(data):
    return datetime.fromtimestamp(saved_epoch(data["saved_at"]))


def save_line(entries, index, clock):
    """One save of the history: its local time, kind, chat count, and the chats added and removed since the save before."""
    data = entries[index][1]
    line = f"{saved_time(data).strftime(clock)}  {data.get('kind', '')}  {chat_count(len(data['chats']))}"
    if index + 1 < len(entries):
        now, before = (history_chat_ids(entry) for entry in (data, entries[index + 1][1]))
        line += f"  +{len(now - before)} \u2212{len(before - now)}"
    return line


def day_label(day, today):
    age = (today - day).days
    if age <= 1:
        return "Yesterday" if age == 1 else "Today"
    return f"{age} days ago" if age < 7 else day.isoformat()


def session_rows(plan, vias, owner):
    """The tmux session rows of a plan, each holding its chat rows, in the order the chats first appear."""
    groups = {}
    for number, (chat, state) in enumerate(plan["entries"]):
        name = chat["tmux_session"]
        if name not in groups:
            groups[name] = dict(kind="session", key=("session", owner, name), rows=[], plan=plan, chats=[])
        groups[name]["chats"].append(chat)
        groups[name]["rows"].append(dict(kind="chat", key=("chat", owner, number), state=state, plan=plan,
                                         chats=[chat], text=entry_line(chat, state, vias.get(id(chat), ""))))
    for name, group in groups.items():
        group["text"] = f"{name}  {chat_count(len(group['chats']))}"
    return list(groups.values())


def saves_tree(rows, records, sessions=(), transcripts=None):
    """The saves of the history as nested rows, newest first: days, their saves, each save's tmux sessions, their chats.

    A row is a dict of kind, key, text and rows, the rows under it. Save, session and chat rows
    also hold the plan of their save and the saved chats under them, which is what restore_row takes.
    `sessions` are the tmux session names the caller holds, for the launcher labels.
    With `transcripts` false or true, the last row is Recent transcripts, which lists the chats found in
    transcripts only when it is true.
    """
    entries = history_entries()
    today, shared, launchers = datetime.now().date(), {}, configured_launchers()
    days = []
    for index, (path, data) in enumerate(entries):
        day = saved_time(data).date()
        if not days or days[-1]["key"] != ("day", day.isoformat()):
            days.append(dict(kind="day", key=("day", day.isoformat()), text=day_label(day, today), rows=[]))
        plan = restore_plan(rows, records, data, shared)
        vias = launcher_vias(plan, launchers, sessions)
        save = dict(kind="save", key=("save", path.name), text=save_line(entries, index, "%H:%M"), rows=[],
                    plan=plan, chats=[chat for chat, _ in plan["entries"]])
        save["rows"] = session_rows(plan, vias, path.name)
        days[-1]["rows"].append(save)
    if transcripts is None:
        return days
    return days + [transcripts_row(rows, records, sessions, launchers, shared) if transcripts else
                   dict(kind="transcripts", key=("transcripts",), text=TRANSCRIPTS_TEXT, rows=[], lazy=True)]


def transcripts_row(rows, records, sessions, launchers, shared):
    plan = transcript_plan(rows, records, shared)
    row = dict(kind="transcripts", key=("transcripts",), text=TRANSCRIPTS_TEXT, lazy=True,
               rows=session_rows(plan, launcher_vias(plan, launchers, sessions), "transcripts"),
               plan=plan, chats=[chat for chat, _ in plan["entries"]])
    return row


def restorable(row):
    """How many chats a restore of this tree row would open."""
    return len(openable(choose(row["plan"], row["chats"]))) if row.get("plan") else 0


def nothing_to_open_message(row):
    """Why a tree row has no chat in the open state to restore."""
    entries = choose(row["plan"], row["chats"])["entries"] if row.get("plan") else []
    if entries and all(state == "running" for _, state in entries):
        return "1 chat is already running" if len(entries) == 1 else f"All {len(entries)} chats are already running"
    return "Nothing to restore here"


def restore_row_plan(row, rows, records):
    """The chats under a tree row from its save, planned again from this snapshot."""
    return choose(restore_plan(rows, records, row["plan"]["data"]), row["chats"])


def restore_row(row, rows, records, renames=None):
    """Open the chats under a tree row from its save; restore_chats' results."""
    return restore_chats(restore_row_plan(row, rows, records), renames)


TRANSCRIPTS_TEXT = "Recent transcripts"
TRANSCRIPT_SECONDS = 604800
TRANSCRIPT_LIMIT = 30
TRANSCRIPT_HEAD_LINES = 50


def head_lines(path, count):
    """The first `count` lines of a transcript that parse as JSON objects; unreadable lines are skipped."""
    found = []
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            for _ in range(count):
                line = stream.readline()
                if not line:
                    break
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if isinstance(data, dict):
                    found.append(data)
    except OSError:
        pass
    return found


def claude_candidate(path):
    ident = native.identifier(path.stem)
    head = head_lines(path, TRANSCRIPT_HEAD_LINES)
    if not ident or not any(line.get("entrypoint") == "cli" for line in head):
        return None
    folder = next((line["cwd"] for line in head if isinstance(line.get("cwd"), str)), "")
    return dict(provider="claude", session_id=ident, folder=folder, path=path)


def codex_candidate(path):
    first = head_lines(path, 1)
    payload = first[0].get("payload") if first else None
    if not isinstance(payload, dict) or payload.get("source") != "cli":
        return None
    ident, folder = native.identifier(payload.get("id")), payload.get("cwd")
    if not ident or not isinstance(folder, str):
        return None
    return dict(provider="codex", session_id=ident, folder=folder, path=path)


def claude_title(path):
    title = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "customTitle" not in line:
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if isinstance(data, dict) and isinstance(data.get("customTitle"), str) and data["customTitle"]:
                    title = data["customTitle"]
    except OSError:
        pass
    return title


def recent_files(pattern_root, pattern):
    cutoff, found = time.time() - TRANSCRIPT_SECONDS, []
    try:
        for path in pattern_root.glob(pattern):
            try:
                stamp = path.stat().st_mtime
            except OSError:
                continue
            if stamp >= cutoff and path.is_file():
                found.append((stamp, path))
    except OSError:
        pass
    return found


def transcript_candidates():
    """Recent interactive Claude and Codex chats found in transcripts, newest first, as saved-chat dicts.

    Each also holds `modified`, the transcript's modification time. Transcripts are only read.
    """
    found = [(stamp, claude_candidate, path) for stamp, path in recent_files(Path.home() / ".claude" / "projects", "*/*.jsonl")]
    found += [(stamp, codex_candidate, path) for stamp, path in recent_files(codex_sessions_dir(), "*/*/*/rollout-*.jsonl")]
    found.sort(key=lambda item: (item[0], str(item[2])), reverse=True)
    chats, seen = [], set()
    for stamp, read, path in found:
        chat = read(path)
        if not chat or not os.path.isdir(chat["folder"]) or (chat["provider"], chat["session_id"]) in seen:
            continue
        seen.add((chat["provider"], chat["session_id"]))
        base = os.path.basename(chat["folder"].rstrip("/"))
        chats.append(dict(chat, modified=stamp, name=base, tmux_session=re.sub(r"[^A-Za-z0-9_-]", "-", base)))
    return chats


def transcript_plan(rows, records, shared=None):
    """The restore plan of the recent transcripts: chats already running are left out, and at most 30 are kept."""
    chats = transcript_candidates()
    plan = restore_plan(rows, records, dict(version=1, saved_at="", chats=chats), shared)
    kept = [(chat, state) for chat, state in plan["entries"] if state != "running"][:TRANSCRIPT_LIMIT]
    for chat, _ in kept:
        if chat["provider"] == "claude":
            chat["name"] = claude_title(chat["path"]) or chat["name"]
    return dict(plan, entries=kept)


def age_text(seconds):
    seconds = max(0, int(seconds))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def parse_pick(text):
    """The numbers of a --pick list, or None when it is not whole numbers separated by commas."""
    words = text.split(",")
    return [int(word) for word in words] if all(word.isascii() and word.isdigit() for word in words) else None


def from_disk_command(plan, pick, dry_run):
    entries = plan["entries"]
    if not entries:
        print("No recent chats found", file=sys.stderr)
        return 1
    if pick is None or dry_run:
        now = time.time()
        for number, (chat, _) in enumerate(entries, 1):
            print(f"{number:>2}  {chat['provider']:<6}  {chat['name']}  {home_path(chat['folder'])}  "
                  f"{age_text(now - chat['modified'])}")
        return 0
    missing = next((number for number in pick if not 1 <= number <= len(entries)), None)
    if missing is not None:
        print(f"No candidate {missing}", file=sys.stderr)
        return 1
    return print_restore(choose(plan, [entries[number - 1][0] for number in pick]))


def restore_options(args):
    """(dry_run, from_text, names, from_disk, pick) or None when the arguments are not valid.

    pick is the list of --pick numbers, None when there is no --pick.
    """
    dry_run, source, names, rest = False, None, [], list(args)
    from_disk, pick = False, None
    while rest:
        word = rest.pop(0)
        if word in ("-n", "--dry-run"):
            dry_run = True
        elif word == "--from" and rest and source is None:
            source = rest.pop(0)
        elif word == "--from-disk" and not from_disk:
            from_disk = True
        elif word == "--pick" and rest and pick is None:
            pick = parse_pick(rest.pop(0))
            if pick is None:
                return None
        elif word.startswith("-"):
            return None
        else:
            names.append(word)
    if pick is not None and not from_disk or from_disk and (source is not None or names):
        return None
    return dry_run, source, names, from_disk, pick


def restore_command(args, pane):
    options = restore_options(args)
    if options is None:
        print("usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]", file=sys.stderr)
        return 2
    args, source, names = ["-n"] if options[0] else [], options[1], options[2]
    if options[3]:
        rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
        return from_disk_command(transcript_plan(rows, records), options[4], options[0])
    entry = None
    if source is not None:
        entries = history_entries()
        if not (source.isascii() and source.isdigit() and 1 <= int(source) <= len(entries)):
            print(f"No save {source} \u00b7 cat-herdr saves lists them", file=sys.stderr)
            return 1
        entry = entries[int(source) - 1][1]
    rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    plan = restore_plan(rows, records, entry)
    chats, unknown = named_chats(plan, names) if names else (None, [])
    for name in unknown:
        print(f"No saved chat named {name}", file=sys.stderr)
    if unknown:
        return 1
    if not plan["entries"]:
        print("No saved chats", file=sys.stderr)
        return 1
    plan = choose(plan, chats)
    if args:
        sessions = session_names() if openable(plan) else set()
        vias = launcher_vias(plan, sessions=sessions)
        for chat, state in plan["entries"]:
            shown = launch_summary(chat)
            via = f" via {vias[id(chat)]}" if id(chat) in vias else ""
            if state == "open" and chat["tmux_session"] in sessions:
                via += " exists"
            print(f"{state + via:<9} {chat['provider']}{' ' + shown if shown else ''} {chat['name']} {chat['folder']}")
        return 0
    return print_restore(plan)


def print_restore(plan):
    results = restore_chats(plan)
    opened_chats = {id(chat) for chat, _, opened in results if opened}
    for chat in plan["clashed"]:
        if id(chat) in opened_chats:
            print(f"warning: session {chat['tmux_session']} exists \u00b7 opened as a new window in it")
    for chat, state, opened in results:
        word = "opened" if opened else "not opened" if state == "open" else state
        reason = plan.get("reasons", {}).get(id(chat))
        print(f"{word:<10} {chat['provider']} {chat['name']} {chat['folder']}" + (f" · {reason}" if reason else ""))
    first = next((chat for chat, _, opened in results if opened), None)
    print(f"Opened {chat_count(sum(opened for _, _, opened in results))}")
    if first:
        print(f"tmux attach -t {first['tmux_session']}")
    return 0 if all(opened for _, state, opened in results if state == "open") else 1

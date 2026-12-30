"""Save tmux chats with a known provider session ID and working directory."""

import calendar
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

from . import config, native
from .als_runs import EFFORT_TAGS
from .usage import chat_effort, find_log
from .als_tmux import PS_COLUMNS, output, pane_attach, process_rows, then_login_shell

MARK = "@cat-herdr-chat"
LAUNCHER_MARK = "@cat-herdr-launcher"
DASHBOARD_MARK = "@cat-herdr-dashboard"
LAUNCHER_MARK_VALUE = re.compile(r"[A-Za-z0-9_]{1,16}")
PROGRAMS = {"claude": "claude", "codex": "codex"}
THREAD_ID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
ROLLOUT_NAME = re.compile(r"-(" + THREAD_ID.pattern + r")\.jsonl$")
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
SAVE_VERSION = 1
UNKNOWN_VERSION = "Unknown save file version · automatic saves off · S on Saved chats replaces it"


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
    """The thread id after `resume` on a Codex command line, "" when there is none.

    Options and their values may come before the id, so only a word shaped like a thread id counts.
    """
    words = [word for word in args if isinstance(word, str)] if isinstance(args, (list, tuple)) else []
    if "resume" not in words:
        return ""
    return next((word for word in words[words.index("resume") + 1:] if THREAD_ID.fullmatch(word)), "")


def tmux_server(pane):
    parts = (pane.get("key") or "").rsplit(":", 3)
    if len(parts) != 4:
        return ""
    location, server, pane_id, pid = parts
    prefix, _, socket = location.partition(":")
    return f"{socket}:{server}" if prefix == "tmux" and all((socket, server, pane_id, pid)) else ""


@contextmanager
def save_lock():
    """Hold the state directory lock, which decides who writes the save and its history.

    list_view.py takes the same lock. Run no program under it: another dashboard waits for it without a limit.
    """
    path = save_path().parent
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield
    finally:
        os.close(directory)


class LayoutError(Exception):
    pass


class AlreadyThere(LayoutError, ValueError):
    """A restore is refused because all it was asked for is running or in tmux already."""


class SettingsError(LayoutError):
    """The settings a restore follows cannot be loaded or used."""


class SaveChanged(LayoutError):
    """The dated save picked in Saved chats has gone or reads differently."""


class ReviewChanged(LayoutError):
    """What a restore would do is no longer what its review said."""


class SessionExists(AlreadyThere):
    """A restore of one session is refused because a session of that name is in tmux and nothing said what to do."""


class ReplaceStopped(LayoutError):
    """A replace that did not happen; the message says how the two sessions were left."""


RESTORE_BUSY = "Another Cat Herdr is restoring"


@contextmanager
def restore_lock():
    """Hold restore.lock, which lets one Cat Herdr restore at a time; LayoutError at once when another holds it.

    Python opens the file so that no started program inherits it. The file is never deleted: two restores could
    otherwise each lock a file of their own. save_lock may be taken under this lock, never the other way round.
    """
    path = save_path().with_name("restore.lock")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise LayoutError(f"could not open {path.name}: {error.strerror or error}") from error
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LayoutError(RESTORE_BUSY) from None
        except OSError as error:
            raise LayoutError(f"could not lock {path.name}: {error.strerror or error}") from error
        try:
            yield
        finally:
            # Closing is not enough: a program another thread is just starting shares the lock until it runs.
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)


def without_server(data):
    """What a save holds apart from its tmux server, as text that is equal for equal contents."""
    return json.dumps({key: value for key, value in data.items() if key != "tmux_server"}, sort_keys=True)


def save_contents():
    """What the save file holds now, to be compared with what it holds later; "" when it cannot be read.

    The tmux server is left out: a file that differs in nothing else holds the same chats and windows.
    """
    try:
        raw = save_path().read_bytes()
    except OSError:
        return ""
    try:
        data = json.loads(raw)
        return without_server(data) if isinstance(data, dict) else raw
    except (ValueError, RecursionError):
        return raw


def write_save(path, data):
    """Write one file of the state directory. The caller holds save_lock, or the same lock in list_view.py."""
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


def utc_now():
    """This moment as saved_at writes it."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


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
    found.sort(key=lambda item: (item[1]["saved_at"], history_number(item[0], item[1]["saved_at"]), item[0].name),
               reverse=True)
    return found


def history_number(path, saved_at):
    """Where a history file stands among the saves of its second: 1 for the plain name, N for the name ending -N."""
    numbered = re.fullmatch(re.escape(saved_at.replace(":", "-")) + r"(?:-(\d+))?\.json", path.name)
    return int(numbered.group(1) or 1) if numbered else 0


def chat_identities(data):
    return {(chat.get("provider"), chat.get("session_id"), chat.get("tmux_session"))
            for chat in data.get("chats", ()) if isinstance(chat, dict)}


LAYOUT_CHECKSUM = re.compile(r"[0-9a-f]{4},(.*)", re.S)
LAYOUT_LEAF = re.compile(r"(\d+x\d+,\d+,\d+),\d+(?=[,}\]]|$)")
# tmux 3.8 writes a layout as JSON: I is a pane's id, a marks the focused pane and l the one focused before it.
LAYOUT_PASSING_KEYS = ("I", "a", "l")


def without_passing_keys(cell):
    if isinstance(cell, dict):
        return {key: without_passing_keys(value) for key, value in cell.items() if key not in LAYOUT_PASSING_KEYS}
    return [without_passing_keys(item) for item in cell] if isinstance(cell, list) else cell


def layout_shape(layout):
    """A window layout's splits and sizes, without its pane ids, its focused pane and its checksum."""
    if not isinstance(layout, str):
        return layout
    try:
        cells = json.loads(layout)
    except ValueError:
        cells = None
    if isinstance(cells, (dict, list)):
        return json.dumps(without_passing_keys(cells), sort_keys=True)
    checked = LAYOUT_CHECKSUM.fullmatch(layout)
    return LAYOUT_LEAF.sub(r"\1", checked.group(1) if checked else layout)


def windows_shape(data):
    """What a save's windows hold that outlasts a refresh; None for a save without windows."""
    windows = data.get("windows")
    if windows is None:
        return None
    try:
        return [(window["session"], window["window"], layout_shape(window["layout"]),
                 [(pane["folder"], pane["command"], pane.get("chat"), pane.get("dashboard"), pane.get("shows"))
                  for pane in window["panes"]])
                for window in windows]
    except (KeyError, TypeError):
        return json.dumps(windows, sort_keys=True, default=str)


def same_save(before, after):
    return chat_identities(before) == chat_identities(after) and windows_shape(before) == windows_shape(after)


def history_path(saved_at):
    """The next name for a save of this second: above every number taken, so it sorts as the newest of them."""
    stem = saved_at.replace(":", "-")
    directory = history_dir()
    try:
        taken = [history_number(path, saved_at) for path in directory.iterdir()]
    except OSError:
        taken = []
    number = max(taken, default=0) + 1
    path = directory / (f"{stem}.json" if number == 1 else f"{stem}-{number}.json")
    while path.exists():
        number += 1
        path = directory / f"{stem}-{number}.json"
    return path


def write_history(data, kind):
    """Add a save to the history and prune it. The caller holds save_lock."""
    entries = history_entries()
    if kind == "automatic" and entries and same_save(entries[0][1], data):
        return
    write_private_json(history_path(data["saved_at"]), dict(data, kind=kind))
    cutoff = time.time() - HISTORY_SECONDS
    entries = history_entries()
    kept = {entries[0][0], next((path for path, entry in entries if from_another_server(entry, data)), None)}
    kept.update(path for path, _, following in saves_before_restarts(entries)
                if saved_epoch(following["saved_at"]) >= cutoff)
    for path, entry in entries:
        if path not in kept and saved_epoch(entry["saved_at"]) < cutoff:
            path.unlink(missing_ok=True)


def keep_replaced_save(path, server):
    """Put the save an automatic save of this tmux server is about to replace in the history, unless it is there.

    Only a save of another server needs it. The caller holds save_lock and replaces nothing when this raises.
    """
    data = load_save(path)
    previous = named_server(data)
    if previous in ("", server) or saved_epoch(data.get("saved_at")) is None:
        return
    if not any(named_server(entry) == previous and same_save(entry, data) for _, entry in history_entries()):
        write_private_json(history_path(data["saved_at"]), dict(data, kind="automatic"))


def named_server(data):
    """The tmux server a save was made on, or "" when it names none."""
    server = data.get("tmux_server")
    return server if isinstance(server, str) else ""


def from_another_server(entry, data):
    """Whether a history entry was saved on another tmux server than this save.

    The newest such entry is the save a restart left behind. It has no age limit: a save older than the
    history lasts would otherwise go the moment it is replaced. A save that names no server is on another
    server than every entry that names one.
    """
    return named_server(entry) not in ("", named_server(data))


def saves_before_restarts(entries, server=""):
    """[(path, data, the save that came next)] for the last save on each tmux server before one of another.

    `entries` are history_entries() and the result keeps their order, newest first. With the live server, the
    newest entry counts too when it was made on another; no save came after it, so its third item is None.
    An entry that names no server cannot show a restart and is passed over.
    """
    found, following = [], None
    for path, data in entries:
        made_on = named_server(data)
        if not made_on:
            continue
        if server not in ("", made_on):
            found.append((path, data, following))
        server, following = made_on, data
    return found


def restored_path():
    return save_path().with_name("restored-saves.json")


def restored_times():
    """{tmux server: when a restore from one of its saves last finished}; {} when the record cannot be read.

    The caller holds save_lock.
    """
    try:
        data = json.loads(restored_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def record_restore(data):
    """Remember that something was restored from this save, which ends the notice for its tmux server.

    A save of the live server is not recorded: tmux can use a server id again, and the record would cover
    saves that nothing was restored from. A record that cannot be written leaves the notice and fails nothing.
    """
    made_on = named_server(data)
    # tmux is asked before the lock is taken: no program runs under it.
    if not made_on or live_server() in ("", made_on):
        return
    try:
        with save_lock():
            write_save(restored_path(), {**restored_times(), made_on: utc_now()})
    except OSError:
        pass


def chats_restored(results):
    """Whether these results of a chat restore end the notice: a chat opened or all were running, and none failed."""
    tried = [(state, opened) for _, state, opened in results if state != DROPPED]
    if any(state == "open" and not opened for state, opened in tried):
        return False
    return any(opened for _, opened in tried) or bool(tried) and all(state == "running" for state, _ in tried)


def sessions_restored(results):
    """Whether these results of restore_all end the notice: none failed, and not every session was skipped."""
    outcomes = {result.outcome for result in results}
    return FAILED not in outcomes and bool(outcomes - {SKIPPED})


def file_stamp(path):
    """What tells a file from its earlier contents without reading it; None when it is not there."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def history_stamp():
    """What changes whenever a save is added to the history, replaced or removed."""
    try:
        names = sorted(os.listdir(history_dir()))
    except OSError:
        return []
    return [(name, file_stamp(history_dir() / name)) for name in names]


SEPARATOR = " \u00b7 "
EARLIER_SAVE = "Save from before the restart"


class EarlierSaves:
    """The saves from before a restart that nothing was restored from, newest first, as the pages show them.

    `saves` is [(history path, data)]. A save of the live tmux server is never one of them. Refreshing runs
    no program, and reads the history only when it, the record of restores or the live server has changed.
    """

    def __init__(self):
        self.server = ""
        self.saves = []
        self.seen = None

    def refresh(self, rows):
        """Take the live tmux server from these chat rows; rows that name none leave the last one."""
        self.server = next(filter(None, (tmux_server(row["tmux"]) for row in rows if row.get("tmux"))), self.server)
        self.read()

    def read(self):
        if not self.server:
            return
        seen = self.server, history_stamp(), file_stamp(restored_path())
        if seen == self.seen:
            return
        self.seen = seen
        found = [(path, data) for path, data, _ in saves_before_restarts(history_entries(), self.server)
                 if named_server(data) != self.server]
        restored = {}
        if found:
            try:
                with save_lock():
                    restored = restored_times()
            except OSError:
                pass
        self.saves = [(path, data) for path, data in found
                      if (saved_epoch(restored.get(named_server(data))) or 0) < saved_epoch(data["saved_at"])]

    def ask_server(self):
        """Ask tmux once for the live server when no row has named it and the history holds a save."""
        if not self.server and history_entries():
            self.server = live_server()
        self.read()

    def next_path(self, path):
        """The history path of the save after this one, round to the newest again; the newest for any other path."""
        paths = [path for path, _ in self.saves]
        return paths[(paths.index(path) + 1) % len(paths)] if path in paths else paths[0] if paths else None

    def notice(self, key, room=None):
        """The line that names the newest of these saves and ends with `key`; "" when there is none.

        Where it is wider than `room` it loses the windows, the chats, the count of older saves and the time,
        in that order, and then the end of its first words, so that the key stays readable.
        """
        if not self.saves:
            return ""
        data = self.saves[0][1]
        windows = data.get("windows")
        parts = dict(name=EARLIER_SAVE, time=saved_time(data).strftime("%Y-%m-%d %H:%M"),
                     chats=chat_count(len(data["chats"])),
                     windows=window_count(len(windows)) if isinstance(windows, list) and windows else "",
                     older=f"{len(self.saves) - 1} older" if len(self.saves) > 1 else "", key=key)
        line = SEPARATOR.join(filter(None, parts.values()))
        for part in ("windows", "chats", "older", "time"):
            if room is None or len(line) <= room:
                return line
            parts[part] = ""
            line = SEPARATOR.join(filter(None, parts.values()))
        if len(line) <= room:
            return line
        return EARLIER_SAVE[:max(0, room - len(key) - len(SEPARATOR) - 1)] + "\u2026" + SEPARATOR + key


def pane_order(row):
    pane = row["tmux"]
    return pane.get("session") or "", pane.get("address") or ""


def save_path():
    return native.db_path().with_name("saved-chats.json")


def run_tmux(*words, **options):
    try:
        return subprocess.run(["tmux", *words], capture_output=True, text=True, **options)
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


@contextmanager
def dashboard_mark():
    """Keep this process id in a tmux option of the pane the dashboard runs in, so that a save can tell the pane.

    The mark goes at the end only while it is still this one: another dashboard may have marked the pane since.
    A mark that tmux refuses or does not answer for never stops the dashboard.
    """
    pane = os.environ.get("TMUX_PANE") if os.environ.get("TMUX") else ""
    if not pane:
        yield
        return
    own = str(os.getpid())

    def ask(*words):
        try:
            done = run_tmux(*words, timeout=INVENTORY_TIMEOUT)
        except (ValueError, subprocess.SubprocessError):
            return ""
        return done.stdout.strip() if done is not None and done.returncode == 0 else ""

    try:
        ask("set-option", "-p", "-t", pane, DASHBOARD_MARK, own)
        yield
    finally:
        if ask("display-message", "-p", "-t", pane, "#{" + DASHBOARD_MARK + "}") == own:
            ask("set-option", "-p", "-u", "-t", pane, DASHBOARD_MARK)


def live_dashboard(mark):
    """True for a dashboard mark that names a process that exists; a killed dashboard leaves its mark behind."""
    if not re.fullmatch(r"[0-9]{1,19}", mark) or not int(mark):
        return False
    try:
        os.kill(int(mark), 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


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


INVENTORY_IDS = (("session_id", r"\$\d+"), ("window_index", r"\d+"), ("window_id", r"@\d+"), ("pane_id", r"%\d+"),
                 ("pane_index", r"\d+"), ("window_panes", r"\d+"), ("pid", r"\d+"))
INVENTORY_TEXT = ("session_name", "window_name", "window_layout", "pane_current_command", "pane_current_path",
                  "socket_path", "pane_tty")
INVENTORY_TIMEOUT = 5


def utf8_client_environment():
    """The environment of a tmux client whose output keeps tabs and text beyond ASCII.

    tmux prints _ for both to a client it takes for other than UTF-8: one outside tmux whose locale names no UTF-8.
    """
    environment = dict(os.environ)
    if "TMUX" not in environment:
        locale = next((environment[name] for name in ("LC_ALL", "LC_CTYPE", "LANG") if environment.get(name)), "")
        if "UTF-8" not in locale.upper() and "UTF8" not in locale.upper():
            environment["LC_ALL"] = "C.UTF-8"
    return environment


def tmux_listing(*words):
    """What a tmux list command prints, or None when it fails or does not answer in time."""
    try:
        done = subprocess.run(["tmux", *words], capture_output=True, encoding="utf-8", errors="surrogateescape",
                              timeout=INVENTORY_TIMEOUT, env=utf8_client_environment())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 and isinstance(done.stdout, str) else None


def read_inventory():
    """Every window of the tmux server from one list-panes -a: dict(server, windows), or None when it fails.

    Each line is fenced by a word made for this call, so text a pane supplies cannot pass for a line of its own.
    The dashboard mark comes after the closing fence: whatever it holds, the rest of the line can be read.
    A valid inventory is followed by one list-clients, which gives a pane the session a nested client shows in it.
    """
    fence = secrets.token_hex(8)
    fields = [name for name, _ in INVENTORY_IDS] + list(INVENTORY_TEXT)
    template = "\t".join([fence, *("#{" + name + "}" for name in fields), fence, "#{" + DASHBOARD_MARK + "}"])
    inventory = parse_inventory(tmux_listing("list-panes", "-a", "-F", template) or "", fence)
    if inventory:
        shown = shown_sessions()
        for window in inventory["windows"]:
            for pane in window["panes"]:
                session = shown.get(pane["tty"])
                if session and session != window["session"]:
                    pane["shows"] = session
    return inventory


def shown_sessions():
    """{terminal: session name} for the clients of the tmux server; empty when they cannot be read."""
    fence = secrets.token_hex(8)
    template = "\t".join([fence, "#{client_tty}", "#{client_session}", fence])
    return parse_clients(tmux_listing("list-clients", "-F", template) or "", fence)


def parse_clients(text, fence):
    """{terminal: session name} from fenced list-clients lines.

    A terminal that two lines name is left out, and so is one whose line cannot be read for certain.
    """
    found = {}
    for line in text.split("\n"):
        parts = line.split("\t")
        if parts[0] != fence or len(parts) < 2:
            continue
        whole = len(parts) == 4 and parts[-1] == fence and encodable(line)
        found.setdefault(parts[1], []).append(parts[2] if whole else "")
    return {tty: sessions[0] for tty, sessions in found.items() if tty and len(sessions) == 1 and sessions[0]}


def encodable(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def parse_inventory(text, fence):
    """dict(server, windows) from fenced list-panes lines, or None for an inventory that cannot be saved.

    A pane whose dashboard mark, the text after the closing fence, names a live process has dashboard=True.

    A window with a line that cannot be read for certain, or whose lines disagree or are not all there, is
    left out whole. The inventory fails when its lines name more than one server, when no window is left, or
    when a window that is left has a blank layout, no panes, or a pane without an absolute folder or a command.
    """
    ids = len(INVENTORY_IDS)
    width = ids + len(INVENTORY_TEXT) + 2

    def shaped(words, shapes):
        return len(words) == len(shapes) and all(re.fullmatch(shape, word) for (_, shape), word in zip(shapes, words))

    found, doubtful, servers = {}, set(), set()
    for line in text.split("\n"):
        parts = line.split("\t")
        parts, mark = parts[:width], "\t".join(parts[width:])
        if parts[0] != fence or not shaped(parts[1:3], INVENTORY_IDS[:2]):
            continue
        key = (parts[1], int(parts[2]))
        if len(parts) != width or parts[-1] != fence or not shaped(parts[1:1 + ids], INVENTORY_IDS) \
                or not encodable("".join(parts)):
            doubtful.add(key)
            continue
        window_id, pane_id, pane_index, window_panes, pid = parts[3:1 + ids]
        session, window, layout, command, folder, socket, tty = parts[1 + ids:-1]
        servers.add((socket, pid))
        found.setdefault(key, []).append(dict(
            shared=(window_id, int(window_panes), session, window, layout), id=pane_id, index=int(pane_index),
            folder=folder, command=command.rsplit("/", 1)[-1], tty=tty, mark=mark))
    if len(servers) != 1:
        return None
    socket, pid = servers.pop()
    if not socket:
        return None
    windows = []
    for key, panes in found.items():
        shared = panes[0]["shared"]
        _, count, session, window, layout = shared
        if key in doubtful or not session or any(pane["shared"] != shared for pane in panes) or count != len(panes) \
                or len({pane["id"] for pane in panes}) != count or len({pane["index"] for pane in panes}) != count:
            continue
        panes.sort(key=lambda pane: pane["index"])
        windows.append((session, key[1], dict(session=session, window=window, layout=layout, panes=[
            dict(id=pane["id"], folder=pane["folder"], command=pane["command"], tty=pane["tty"],
                 **(dict(dashboard=True) if live_dashboard(pane["mark"]) else {})) for pane in panes])))
    windows = [window for _, _, window in sorted(windows, key=lambda item: item[:2])]
    return dict(server=f"{socket}:{pid}", windows=windows) if complete_windows(windows) else None


def complete_windows(windows):
    """True for at least one window when each has a layout, a pane, and an absolute folder and a command for every pane."""
    return bool(windows) and all(
        window["layout"].strip() and window["panes"]
        and all(os.path.isabs(pane["folder"]) and pane["command"] for pane in window["panes"])
        for window in windows)


def saved_windows(inventory, rows, pane_chats):
    """The windows of a save, each chat joined to its pane by pane id; None when the inventory is not this snapshot's.

    Pane ids are local to a server, so an inventory of another server than a row's is left out whole.
    A pane without a chat keeps the dashboard mark, or else the session a nested tmux client shows in it.
    pane_chats is {(server, pane id): "provider:session id"}, with "" where two chats claim one pane.
    """
    if not inventory:
        return None
    server = inventory["server"]
    if {tmux_server(row["tmux"]) for row in rows if row.get("tmux")} - {"", server}:
        return None
    windows = []
    for window in inventory["windows"]:
        panes = []
        for pane in window["panes"]:
            entry = dict(folder=pane["folder"], command=pane["command"])
            if pane_chats.get((server, pane["id"])):
                entry["chat"] = pane_chats[(server, pane["id"])]
            elif pane.get("dashboard"):
                entry["dashboard"] = True
            elif pane.get("shows"):
                entry["shows"] = pane["shows"]
            panes.append(entry)
        windows.append(dict(session=window["session"], window=window["window"], layout=window["layout"], panes=panes))
    return windows


class Save(NamedTuple):
    path: Path
    chats: list
    not_saved: list
    windows: list
    inventory: Optional[dict]


def save_chats(rows, records, *, automatic_plan=None):
    return save_tmux(rows, records, automatic_plan=automatic_plan)[:3]


def unknown_chat_is_saved(path, unknown, live):
    """True when the save holds a chat that is not running under its id and that a chat without an id may be."""
    return any((chat["provider"], chat["tmux_session"]) in unknown and chat_mark(chat) not in live
               for chat in saved_entries(load_save(path)))


def save_tmux(rows, records, *, automatic_plan=None, found_ids=None, dashboard=None):
    """Save the chats in tmux and, when they can be read, the windows of their server.

    A manual save reads the windows itself and may hold windows without a chat. An automatic save writes
    nothing without a chat: it uses the windows its plan carries, or, for a plan that says read_windows,
    reads them once it has a chat on a known server to write.

    An automatic save does not replace a save file of an unknown version; a manual save does. Before it
    replaces the save of another tmux server it makes sure that save is in the history.

    found_ids is {pane key: (provider, session id, folder)}, kept by the caller between saves: a save writes
    there each id it finds from a chat mark or an open session file, under the key that names the pane's
    server, id and process, so a pane id used again is another pane. A plan that says cached_only runs no
    program: it takes those ids, and keeps the earlier save when a chat it cannot name may be one saved there.

    dashboard is the DashboardAutosave that saves. Its automatic save writes nothing when the save file has
    changed since it began to read its chats or its windows. tmux is read before the lock is taken, and what
    decides the write is judged under it.
    """
    path = save_path()

    def windows_now():
        began = save_contents()
        found = read_inventory()
        if found and dashboard is not None:
            dashboard.inventory, dashboard.windows_read_at = found, began
        return found

    chats, not_saved = [], []
    server = ""
    cached_only = automatic_plan is not None and bool(automatic_plan.get("cached_only"))
    reads_late = automatic_plan is not None and automatic_plan.get("read_windows") and not cached_only
    inventory = None if reads_late else automatic_plan.get("inventory") if automatic_plan is not None else windows_now()
    pane_chats = {}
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
        provider, session_id, registry = row_chat(row, record)
        unnamed = provider in ("claude", "codex") and not session_id
        file_folder = ""
        if unnamed and cached_only:
            cached = (found_ids or {}).get(pane.get("key")) if tmux_server(pane) else None
            if cached and cached[0] == provider:
                session_id, file_folder = cached[1:]
            elif marks and can_read_mark:
                session_id = row_chat(row, record, marks)[1]
        elif unnamed and can_read_mark:
            if marks is None and path.exists():
                marks = pane_marks()
            session_id = row_chat(row, record, marks)[1]
        found.append([row, provider, session_id, registry, file_folder, unnamed])

    wanted = [(index, item[0]["tmux"]) for index, item in enumerate(found)
              if item[1] == "codex" and not item[2] and process_ids(item[0]["tmux"])]
    if wanted and not cached_only:
        for index, (session_id, folder) in open_file_chats(wanted).items():
            found[index][2], found[index][4] = session_id, folder
    if found_ids is not None and not cached_only:
        for row, provider, session_id, _, file_folder, unnamed in found:
            pane = row["tmux"]
            found_ids.pop(pane.get("key"), None)
            if unnamed and session_id and tmux_server(pane):
                found_ids[pane["key"]] = (provider, session_id, file_folder)
    unknown = {(item[1], item[0]["tmux"].get("session") or "") for item in found if item[5] and not item[2]}

    for row, provider, session_id, registry, file_folder, _ in found:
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
                pane_launchers = {} if cached_only else launcher_marks()
            if pane.get("pane") in pane_launchers:
                entry["launcher"] = pane_launchers[pane["pane"]]
        chats.append(entry)
        where = (tmux_server(pane), pane.get("pane"))
        if where[0]:
            pane_chats[where] = "" if where in pane_chats else chat_mark(entry)

    kept = Save(path, [], not_saved, [], inventory)
    if reads_late and pane_chats:
        inventory = windows_now()
        kept = kept._replace(inventory=inventory)
    windows = saved_windows(inventory, rows, pane_chats) or []
    if not chats and not (windows and automatic_plan is None):
        return kept
    with save_lock():
        before = save_contents()
        if automatic_plan is not None:
            if unknown_version(path):
                return kept
            if dashboard is not None and not dashboard.has_read(before):
                return kept
            if cached_only and unknown and unknown_chat_is_saved(path, unknown, live):
                return kept
        # The time is taken under the lock, so a save that waited for it still sorts as the newest.
        data = dict(version=SAVE_VERSION, saved_at=utc_now(), tmux_server=server if chats else inventory["server"],
                    chats=chats, not_saved=not_saved)
        if windows:
            data["windows"] = windows
        if automatic_plan is not None:
            keep_replaced_save(path, data["tmux_server"])
        write_save(path, data)
        if dashboard is not None:
            dashboard.wrote(before, without_server(data))
        write_history(data, "manual" if automatic_plan is None else "automatic")
    return Save(path, chats, not_saved, windows, inventory)


class DashboardAutosave:
    def __init__(self):
        self.snapshot = None
        self.plan = {}
        self.last_attempt = None
        self.error_shown = False
        self.launchers, self.panes_read = {}, set()
        self.inventory = None
        self.found_ids = {}
        # What the save file held when the read of the chats and of the windows began.
        self.chats_read_at = self.windows_read_at = save_contents()

    def has_read(self, contents):
        """True when the save file has not changed since either read began."""
        return self.chats_read_at == contents == self.windows_read_at

    def wrote(self, before, after):
        """Its own save makes nothing it had read old, and nothing that was old fresh."""
        if self.chats_read_at == before:
            self.chats_read_at = after
        if self.windows_read_at == before:
            self.windows_read_at = after

    def read_launcher_marks(self):
        """Read the launcher marks when a save is due or a pane appeared since the last read, so a save at exit needs no tmux."""
        rows, records = self.snapshot
        panes = {row["tmux"]["key"] for row in rows if row.get("tmux") and tmux_server(row["tmux"])
                 and row_chat(row, records.get(row["key"], {}))[1]}
        if panes and (self.due() or not panes <= self.panes_read):
            self.launchers, self.panes_read = launcher_marks(), panes

    def remember(self, rows, records, read_at=None):
        """Keep a snapshot of the chats. read_at is the save_contents() from before its read began; without it, now."""
        self.snapshot = rows, records
        self.chats_read_at = save_contents() if read_at is None else read_at
        self.plan = {}

    def due(self):
        return self.last_attempt is None or time.monotonic() - self.last_attempt >= 900

    def refresh(self):
        self.plan = restore_plan(*self.snapshot)
        self.read_launcher_marks()
        if not self.due():
            return len(openable(self.plan)), ""
        written, error = self.save(read_windows=True)
        if not written and not error and unknown_version(save_path()):
            error = UNKNOWN_VERSION
        return (0 if written else len(openable(self.plan))), error

    def refresh_when_due(self):
        """The refresh of a page that shows no restore count: the saved chats are planned only for a save."""
        return self.refresh()[1] if self.due() else ""

    def save(self, read_windows=False):
        """Save the last snapshot. A due refresh reads the tmux windows and finds the ids of chats whose feed
        gives none; a save at exit reuses both and runs no program."""
        if self.snapshot is None:
            return False, ""
        try:
            plan = dict(self.plan, launcher_marks=self.launchers, inventory=self.inventory, read_windows=read_windows,
                        cached_only=not read_windows)
            _, chats, _, _, self.inventory = save_tmux(*self.snapshot, automatic_plan=plan, found_ids=self.found_ids,
                                                       dashboard=self)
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
            _, chats, not_saved, windows, self.inventory = save_tmux(rows, records, found_ids=self.found_ids,
                                                                     dashboard=self)
        except OSError as error:
            return f"Could not save chats: {error}"
        if chats or windows:
            self.last_attempt = time.monotonic()
        if not chats and not windows and not not_saved:
            return "No chats to save"
        message = f"Saved {chat_count(len(chats))}" if chats or windows else "No chats saved"
        if windows:
            message += f" · {window_count(len(windows))}"
        if not_saved:
            message += f" · {len(not_saved)} not saved · ? explains"
        return message


def chat_count(count):
    return f"{count} chat" if count == 1 else f"{count} chats"


def window_count(count):
    return f"{count} window" if count == 1 else f"{count} windows"


def command(args, pane):
    if args:
        print("usage: cat-herdr save", file=sys.stderr)
        return 2
    rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    try:
        path, chats, not_saved, windows, _ = save_tmux(rows, records)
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
    if not chats and not windows:
        sys.stdout.flush()
        print("No chats to save", file=sys.stderr)
        return 1
    print(f"Saved {chat_count(len(chats))}{' and ' + window_count(len(windows)) if windows else ''} to {path}")
    return 0


def load_save(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != SAVE_VERSION or not isinstance(data.get("chats"), list):
        return {}
    return data


def unknown_version(path):
    """True for a save file of a version load_save does not know; a damaged file has no version to go by."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and data.get("version") != SAVE_VERSION


def valid_saved_chat(chat):
    fields = ("session_id", "tmux_session", "folder", "name")
    return (isinstance(chat, dict) and chat.get("provider") in ("claude", "codex")
            and all(isinstance(chat.get(field), str) and (chat[field] or field == "name") for field in fields))


def saved_entries(data):
    return [chat for chat in data.get("chats", ()) if valid_saved_chat(chat)]


def read_save(data=None):
    if data is None:
        data = load_save(save_path())
    saved_at = data.get("saved_at")
    return saved_at if isinstance(saved_at, str) else "", saved_entries(data)


def chat_mark(chat):
    return f"{chat['provider']}:{chat['session_id']}"


def chat_identity(chat):
    return chat["provider"], chat["session_id"]


def restore_plan(rows, records, data=None, shared=None):
    """[(chat, state)] for the saved chats; the state is running, no folder, no <program> or open.

    Marked panes are read only when a saved chat is not matched by id in the rows. Plans made
    from one snapshot can be given the same `shared` dict, and then read them once between them.
    """
    shared = {} if shared is None else shared
    if "current" not in shared:
        shared["current"] = load_save(save_path())
    data = shared["current"] if data is None else data
    saved_at, chats = read_save(data)
    plan = dict(data=data, saved_at=saved_at, entries=[], marks=None)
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


DROPPED = "dropped"


def openable(plan):
    return [chat for chat, state in plan["entries"] if state == "open"]


def dropped_chats(entries):
    """{id(dropped chat): kept chat}: the first chat of each provider and session id is kept, every later one dropped."""
    kept, dropped = {}, {}
    for chat, _ in entries:
        first = kept.setdefault(chat_identity(chat), chat)
        if first is not chat:
            dropped[id(chat)] = first
    return dropped


def choose(plan, chats=None):
    """The plan narrowed to these saved chats, all of them when none are given.

    A chat saved twice, with one provider and session id, is opened once: dropping is decided over the
    whole plan, so a dropped chat is never among the entries even when only it is asked for. `dropped`
    holds (dropped chat, kept chat) for the dropped chats asked for, and `listed` holds (chat, state)
    for every chat asked for, with the state dropped for those, in save order.
    """
    wanted = None if chats is None else {id(chat) for chat in chats}
    kept_by = dropped_chats(plan["entries"])
    entries, dropped, listed = [], [], []
    for chat, state in plan["entries"]:
        if wanted is not None and id(chat) not in wanted:
            continue
        if id(chat) in kept_by:
            dropped.append((chat, kept_by[id(chat)]))
            listed.append((chat, DROPPED))
        else:
            entries.append((chat, state))
            listed.append((chat, state))
    return dict(plan, entries=entries, dropped=dropped, listed=listed)


def dropped_reason(kept):
    return f" \u00b7 same chat as {kept['name']}"


def listed_entries(plan):
    """[(chat, state)] for the chats a restore reports, dropped ones included, in save order."""
    return plan.get("listed", plan["entries"])


def kept_chats(plan):
    """{id(dropped chat): kept chat} for the dropped chats of a chosen plan."""
    return {id(chat): kept for chat, kept in plan.get("dropped", ())}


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


def restore_settings():
    try:
        return config.load_settings(config.config_path()) or config.Settings()
    except config.ConfigError:
        return config.Settings()


def configured_launchers(settings=None):
    return (settings or restore_settings()).launchers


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


def named_sessions(name):
    """The ids of the tmux sessions called name; None when tmux could not be read."""
    try:
        listed = layout_tmux("list-sessions", "-F", "#{session_id} #{session_name}", allow_absent=True)
    except LayoutError:
        return None
    return {line.split(" ", 1)[0] for line in listed.splitlines() if line.split(" ", 1)[1:] == [name]}


def launcher_open(chat, key, command, *, literal_destination=False, appeared=None):
    """(pane id, "") when the user's launcher opened the chat's session, else ("", the reason).

    A caller that passes `appeared` is given the ids of the sessions of the chat's name that came into
    being while the launcher ran, whether or not it handed back a pane, so that it knows them as its own.
    """
    name = chat["tmux_session"]
    try:
        words = launcher_words(command)
    except ValueError as error:
        return "", str(error)
    values = dict(base=name if literal_destination else launcher_base(name, key), name=name, session_id=chat["session_id"],
                  folder=chat["folder"], provider=chat["provider"], effort=restore_effort(chat))
    argv = [LAUNCHER_PLACEHOLDER.sub(lambda found: values[found.group(1)], word) for word in words]
    before = named_sessions(name) if appeared is not None else None

    def ended(pane_id, reason):
        after = named_sessions(name) if before is not None else None
        if after:
            appeared.extend(sorted(after - before))
        return pane_id, reason

    try:
        done = subprocess.run(argv, cwd=chat["folder"], capture_output=True, text=True, timeout=LAUNCHER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return ended("", "launcher timed out")
    except OSError as error:
        return "", f"launcher could not start: {error.strerror or error}"
    if done.returncode != 0:
        return ended("", last_line(done.stderr) or f"launcher exited {done.returncode}")
    target = f"={name}:" if literal_destination else f"={name}"
    panes = tmux_lines("list-panes", "-t", target, "-F", "#{pane_id}")
    if not panes:
        return ended("", "launcher left no tmux session")
    return ended(panes[0], "")


def open_chat(chat, sessions, launchers=(), reasons=None, *, placement=None, appeared=None):
    """Open one chat in tmux and mark its pane; the new pane's id, or "" when it did not open.

    The reason a chat did not open is stored in reasons under id(chat). `appeared` is handed to launcher_open.
    """
    name = chat["tmux_session"]
    if placement:
        # Address the verified session by ID so a replacement cannot take its window.
        target, found = placement.session, placement.launcher
    else:
        target = f"={name}" if name in sessions else ""
        found = chat_launcher(chat, launchers) if not target else None
    if found:
        pane_id, reason = launcher_open(chat, *found, literal_destination=placement is not None,
                                         appeared=appeared)
        if reasons is not None and reason:
            reasons[id(chat)] = reason
    else:
        command = open_command(chat)
        folder = chat["folder"].replace("#", "##") if placement else chat["folder"]
        if target:
            words = ["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"{target}:", "-c", folder, *command]
        else:
            words = ["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", name, "-c", folder, *command]
        done = run_tmux(*words)
        pane_id = done.stdout.strip() if done is not None and done.returncode == 0 else ""
    if not pane_id or (placement and not re.fullmatch(r"%[0-9]+", pane_id)):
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


def running_now(chat, snapshot=None):
    """Whether a chat is running at this moment, as restore_plan judges it; by the chat marks alone without a snapshot."""
    rows, records = snapshot() if snapshot else ((), {})
    selected = dict(chats=[chat])
    return restore_plan(rows, records, selected, dict(current=selected))["entries"][0][1] == "running"


def restore_chats(plan, renames=None, snapshot=None):
    """Open the chats in the open state, in file order; [(chat, state, opened)] for every saved chat.

    It holds the restore lock throughout: LayoutError, and nothing opened, when another Cat Herdr holds it.
    `snapshot` takes a fresh (rows, records) just before each chat opens. A chat that is running by then is
    not opened, and counts in every way as one that was running when the plan was made.

    A chat that choose dropped is never opened and is listed with the state dropped.

    A chat whose tmux session exists opens as a new window in it, and is listed in plan["clashed"],
    unless renames maps that session to another name, which the chat then opens under.
    """
    with restore_lock():
        return open_chats(plan, renames, snapshot)


def open_chats(plan, renames, snapshot, record=True):
    """restore_chats, for a caller that holds the restore lock; without `record` it leaves record_restore to it."""
    chats = openable(plan)
    sessions = session_names() if chats else set()
    panes, running = {}, set()
    launchers = configured_launchers() if chats else ()
    plan["reasons"] = {}
    plan["clashed"] = [chat for chat in chats if chat["tmux_session"] in sessions]
    for chat in chats:
        if running_now(chat, snapshot):
            running.add(id(chat))
            continue
        renamed = chat if not renames or chat["tmux_session"] not in renames else dict(chat, tmux_session=renames[chat["tmux_session"]])
        reasons = {}
        panes[id(chat)] = open_chat(renamed, sessions, launchers, reasons)
        if id(renamed) in reasons:
            plan["reasons"][id(chat)] = reasons[id(renamed)]
    if any(panes.values()):
        time.sleep(1)
        existing = set(tmux_lines("list-panes", "-a", "-F", "#{pane_id}"))
        panes = {key: pane_id if pane_id in existing else "" for key, pane_id in panes.items()}
    plan["clashed"] = [chat for chat in plan["clashed"] if id(chat) not in running]
    results = [(chat, "running" if id(chat) in running else state, bool(panes.get(id(chat))))
               for chat, state in listed_entries(plan)]
    if record and chats_restored(results):
        record_restore(plan["data"])
    return results


def live_server():
    done = run_tmux("display-message", "-p", "#{socket_path}:#{pid}")
    return done.stdout.strip() if done is not None and done.returncode == 0 else ""


def restore_message(results):
    opened = sum(opened for _, _, opened in results)
    missed = sum(1 for _, state, opened in results if state not in ("running", DROPPED) and not opened)
    dropped = sum(1 for _, state, _ in results if state == DROPPED)
    message = f"Opened {chat_count(opened)}"
    if missed:
        message += f" · {missed} not opened · ? explains"
    if dropped:
        message += f" · {dropped} dropped"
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


class SessionAction(NamedTuple):
    kind: str
    rule: str
    argv: tuple


def session_windows(data):
    windows = data.get("windows")
    for index, window in enumerate(windows if isinstance(windows, list) else []):
        if isinstance(window, dict) and isinstance(window.get("session"), str) and window["session"]:
            yield index, window


def window_sessions(data):
    """{session name: the folder of its first saved pane, or ""} for the sessions with saved windows, in save order."""
    found = {}
    for _, window in session_windows(data):
        panes = window.get("panes")
        first = panes[0] if isinstance(panes, list) and panes else None
        folder = first.get("folder") if isinstance(first, dict) else None
        found.setdefault(window["session"], folder if isinstance(folder, str) else "")
    return found


def skipped_folder(windows, folders):
    """Return the first pane's matching rule only when every pane is covered."""
    first = ""
    for window in windows:
        panes = window.get("panes")
        if not isinstance(panes, list) or not panes:
            return ""
        for pane in panes:
            folder = pane.get("folder") if isinstance(pane, dict) else None
            if not isinstance(folder, str) or not os.path.isabs(folder) or "\0" in folder:
                return ""
            path = Path(os.path.normpath(folder))
            match = next((rule for rule, root in folders if path.is_relative_to(root)), "")
            if not match:
                return ""
            first = first or match
    return first


def session_actions(data, settings):
    """Classify sessions in save order. Only settings can supply command words."""
    groups = {}
    for _, window in session_windows(data):
        groups.setdefault(window["session"], []).append(window)
    with_chats = set()
    for chat in data.get("chats", ()):
        name = chat.get("tmux_session") if isinstance(chat, dict) else None
        if isinstance(name, str) and name:
            groups.setdefault(name, [])
            with_chats.add(name)

    rules = dict(settings.sessions)
    prefixes = sorted((key for key in rules if key.endswith("*")), key=len, reverse=True)
    folders = [(rule, Path(os.path.normpath(rule))) for rule in settings.skip_folders]
    actions = dict.fromkeys(groups, SessionAction("restore", "", ()))
    for name, windows in groups.items():
        if name in with_chats:
            continue
        key = name if name in rules else next((p for p in prefixes if name.startswith(p[:-1])), None)
        if key is not None:
            value = rules[key]
            actions[name] = SessionAction("skip", key, ()) if value == "skip" else SessionAction("command", key, value)
        elif folders and (folder := skipped_folder(windows, folders)):
            actions[name] = SessionAction("skip", folder, ())
    return actions


def session_rows(plan, vias, owner, settings=config.Settings()):
    """Keep chat order and append informational panes, including sessions with no chats."""
    groups = {}

    def session(name):
        if name not in groups:
            groups[name] = dict(kind="session", key=("session", owner, name), name=name, rows=[], plan=plan, chats=[])
        return groups[name]

    kept_by = dropped_chats(plan["entries"])
    for number, (chat, state) in enumerate(plan["entries"]):
        group = session(chat["tmux_session"])
        group["chats"].append(chat)
        if id(chat) in kept_by:
            state, text = DROPPED, entry_line(chat, DROPPED) + dropped_reason(kept_by[id(chat)])
        else:
            text = entry_line(chat, state, vias.get(id(chat), ""))
        group["rows"].append(dict(kind="chat", key=("chat", owner, number), state=state, plan=plan,
                                  chats=[chat], text=text))
    for index, window in session_windows(plan["data"]):
        group = session(window["session"])
        if not isinstance(window.get("panes"), list) or not isinstance(window.get("window"), str):
            continue
        for number, pane in enumerate(window["panes"]):
            if not isinstance(pane, dict) or "chat" in pane:
                continue
            command, folder = pane.get("command"), pane.get("folder")
            if isinstance(command, str) and isinstance(folder, str):
                group["rows"].append(dict(kind="shell", key=("shell", owner, index, number), text="shell",
                                          fields=(window["window"], command, home_path(folder))))
    actions = session_actions(plan["data"], settings) if settings.sessions or settings.skip_folders else {}
    for name, group in groups.items():
        group["text"] = f"{name}  {chat_count(len(group['chats']))}"
        if name in actions and actions[name].kind == "skip":
            group["text"] += " · skipped by settings"
        elif name in actions and actions[name].kind == "command":
            group["text"] += " · rebuilt by settings"
    return list(groups.values())


def saves_tree(rows, records, sessions=(), transcripts=None, shared=None):
    """The history as nested rows, newest first: days, saves, tmux sessions, chats and shell panes.

    A row is a dict of kind, key, text and rows, the rows under it. Save, session and chat rows
    also hold the plan of their save and the saved chats under them, which is what restore_row takes.
    `sessions` are the tmux session names the caller holds, for the launcher labels.
    With `transcripts` false or true, the last row is Recent transcripts, which lists the chats found in
    transcripts only when it is true. `shared` is the dict restore_plan takes.
    """
    entries = history_entries()
    settings = restore_settings()
    shared = {} if shared is None else shared
    today, launchers = datetime.now().date(), configured_launchers(settings)
    days = []
    for index, (path, data) in enumerate(entries):
        day = saved_time(data).date()
        if not days or days[-1]["key"] != ("day", day.isoformat()):
            days.append(dict(kind="day", key=("day", day.isoformat()), text=day_label(day, today), rows=[]))
        plan = restore_plan(rows, records, data, shared)
        plan["history_path"] = path
        vias = launcher_vias(choose(plan), launchers, sessions)
        save = dict(kind="save", key=("save", path.name), text=save_line(entries, index, "%H:%M"), rows=[],
                    plan=plan, chats=[chat for chat, _ in plan["entries"]])
        save["rows"] = session_rows(plan, vias, path.name, settings)
        days[-1]["rows"].append(save)
    if transcripts is None:
        return days
    return days + [transcripts_row(rows, records, sessions, launchers, shared) if transcripts else
                   dict(kind="transcripts", key=("transcripts",), text=TRANSCRIPTS_TEXT, rows=[], lazy=True)]


def transcripts_row(rows, records, sessions, launchers, shared):
    plan = transcript_plan(rows, records, shared)
    row = dict(kind="transcripts", key=("transcripts",), text=TRANSCRIPTS_TEXT, lazy=True,
               rows=session_rows(plan, launcher_vias(choose(plan), launchers, sessions), "transcripts"),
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


def found_running(row):
    """Record a restore of a tree row whose chats were all running already; nothing is opened for it."""
    if row.get("plan") and chats_restored([(chat, state, False) for chat, state in
                                           listed_entries(choose(row["plan"], row["chats"]))]):
        record_restore(row["plan"]["data"])


def restore_row_plan(row, rows, records):
    """The chats under a tree row from its save, planned again from this snapshot."""
    dated = {key: path for key, path in row["plan"].items() if key == "history_path"}
    return dict(choose(restore_plan(rows, records, row["plan"]["data"]), row["chats"]), **dated)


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


def recent_files(pattern_root, pattern, seconds=TRANSCRIPT_SECONDS):
    """[(modification time, path)] for the files changed in the last `seconds`, all of them when it is None."""
    cutoff, found = None if seconds is None else time.time() - seconds, []
    try:
        for path in pattern_root.glob(pattern):
            try:
                stamp = path.stat().st_mtime
            except OSError:
                continue
            if (cutoff is None or stamp >= cutoff) and path.is_file():
                found.append((stamp, path))
    except OSError:
        pass
    return found


def transcript_candidates(seconds=TRANSCRIPT_SECONDS):
    """Recent interactive Claude and Codex chats found in transcripts, newest first, as saved-chat dicts.

    Each also holds `modified`, the transcript's modification time. Transcripts are only read.
    With `seconds` None, a transcript of any age counts.
    """
    found = [(stamp, claude_candidate, path)
             for stamp, path in recent_files(Path.home() / ".claude" / "projects", "*/*.jsonl", seconds)]
    found += [(stamp, codex_candidate, path)
              for stamp, path in recent_files(codex_sessions_dir(), "*/*/*/rollout-*.jsonl", seconds)]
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


ARCHIVE_TITLE_CHARS = 200
ARCHIVE_PROMPT_CHARS = 2000
ARCHIVE_TAIL_BLOCK = 65536
ISO_TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d))?(?:\.\d+)?(?:Z|([+-])(\d\d):?(\d\d))?")
LAST_SHOWN_SECOND = 253402300799


def iso_epoch(value):
    """Seconds since the epoch of an ISO 8601 time, taken as UTC when it names no zone; None when it is not one."""
    found = ISO_TIME.fullmatch(value.strip()) if isinstance(value, str) else None
    if not found:
        return None
    *fields, sign, hours, minutes = found.groups()
    try:
        moment = datetime(*(int(field or 0) for field in fields), tzinfo=timezone.utc).timestamp()
    except (ValueError, OverflowError):
        return None
    if sign:
        moment -= (1 if sign == "+" else -1) * (int(hours) * 3600 + int(minutes) * 60)
    return moment if 0 <= moment <= LAST_SHOWN_SECOND else None


def plain_line(text, limit=None):
    """A text, or its first `limit` characters, as one line a terminal shows as written: no control or format ones."""
    return " ".join("".join(char if char.isprintable() else " " for char in text[:limit]).split())


def transcript_line(raw):
    """A transcript line as a dict, {} when it is not a JSON object."""
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


PROVIDER_TAGS = dict(
    claude=frozenset(("command-name", "command-message", "command-args", "local-command-stdout",
                      "local-command-stderr", "local-command-caveat", "bash-input", "bash-stdout", "bash-stderr",
                      "task-notification", "system-reminder", "user-prompt-submit-hook")),
    codex=frozenset(("environment_context", "user_instructions", "turn_aborted", "skill", "subagent_notification",
                     "user_action", "user_shell_command", "send_user_message_question_reply")))
OPENING_TAG = re.compile(r"\s*<([A-Za-z][\w-]*)(?=[\s>])")
CODEX_IMAGE_MARK = re.compile(r"\s*</?image(\s[^<>]*)?>\s*")


def provider_added(provider, text):
    """True for text that opens with a tag the provider writes for itself: a command's output, or added context.

    The tag is matched whole and as the provider spells it, so any other text is the user's, markup included.
    Codex marks an attached image with blocks that hold an image tag and nothing more.
    """
    found = OPENING_TAG.match(text)
    return bool(found) and found.group(1) in PROVIDER_TAGS[provider] or \
        provider == "codex" and bool(CODEX_IMAGE_MARK.fullmatch(text))


def block_text(content, kind, added=None):
    """The text of a message's content, less the blocks `added` is true for."""
    if isinstance(content, str):
        content = [dict(type=kind, text=content)]
    if not isinstance(content, list):
        return ""
    texts = (block["text"] for block in content if isinstance(block, dict)
             and block.get("type") == kind and isinstance(block.get("text"), str))
    return " ".join(text for text in texts if not (added and added(text))).strip()


def codex_message(line):
    """(record type, payload type, payload) of a Codex transcript line."""
    payload = line.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    return line.get("type"), payload.get("type"), payload


def message_epoch(provider, line):
    """When a user or assistant message was written, None for a line that is not one or gives no time.

    Session headers, titles, snapshots and tool records also carry times; those say nothing of the last message.
    """
    if provider == "claude":
        message = line.get("type") in ("user", "assistant") and isinstance(line.get("message"), dict)
    else:
        record, kind, _ = codex_message(line)
        message = (record == "event_msg" and kind in ("user_message", "agent_message")) or \
            (record == "response_item" and kind == "message")
    return iso_epoch(line.get("timestamp")) if message else None


def typed_prompt(provider, line):
    """(text, certain) for a line holding what the user typed, ("", False) for any other line.

    A Codex prompt is certain only from the event that records it, which holds nothing else; the same turn's model
    input may be added context. Elsewhere the blocks a provider added are left out and the rest is the prompt.
    """
    def added(text):
        return provider_added(provider, text)

    if provider == "claude":
        message = line.get("message")
        if line.get("type") != "user" or not isinstance(message, dict) or \
                any(line.get(flag) for flag in ("isMeta", "isSidechain", "isCompactSummary")):
            return "", False
        return block_text(message.get("content"), "text", added), True
    record, kind, payload = codex_message(line)
    if record == "event_msg" and kind == "user_message":
        return block_text(payload.get("message"), ""), True
    if record == "response_item" and kind == "message" and payload.get("role") == "user":
        return block_text(payload.get("content"), "input_text", added), False
    return "", False


def lines_from_end(stream, *, start=0, end=None):
    """Read binary lines backwards, dropping a possibly cut first line in a bounded range."""
    position = stream.seek(0, os.SEEK_END) if end is None else end
    block, rest = ARCHIVE_TAIL_BLOCK, b""
    while position > start:
        size = min(block, position - start)
        position -= size
        stream.seek(position)
        lines = (stream.read(size) + rest).split(b"\n")
        rest = lines.pop(0)
        yield from reversed(lines)
        block *= 2
    if not start:
        yield rest


def last_message_epoch(provider, path):
    """When the last message of a transcript was written, None when no message gives a time."""
    try:
        with open(path, "rb") as stream:
            for raw in lines_from_end(stream):
                if b"timestamp" in raw:
                    moment = message_epoch(provider, transcript_line(raw))
                    if moment is not None:
                        return moment
    except OSError:
        pass
    return None


def first_dated_epoch(path):
    """When the first line of a transcript that gives a time was written, a message or not; None when none does."""
    try:
        with open(path, "rb") as stream:
            for raw in stream:
                if b"timestamp" in raw:
                    moment = iso_epoch(transcript_line(raw).get("timestamp"))
                    if moment is not None:
                        return moment
    except OSError:
        pass
    return None


def local_date(epoch):
    """The local date of a moment as 2026-11-03, or "" for one the platform cannot show."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(epoch))
    except (OverflowError, OSError, ValueError):
        return ""


class TranscriptFinder:
    """Where the transcripts of saved chats are.

    The folders are taken from the environment as it is made, so a thread can search them later without reading it.
    """

    def __init__(self):
        self.claude, self.codex = Path.home() / ".claude" / "projects", codex_sessions_dir()
        self.rollouts = None

    def path(self, chat):
        """The transcript of a saved chat, None when there is none. A chat found in a transcript names its own."""
        if chat.get("path"):
            return Path(chat["path"])
        ident = chat["session_id"]
        # The id becomes part of a file name, so only the form the providers write is searched for.
        if not THREAD_ID.fullmatch(ident):
            return None
        if chat["provider"] == "claude":
            return find_log(self.claude, f"*/{ident}.jsonl")
        if self.rollouts is None:
            self.rollouts = {}
            for _, path in recent_files(self.codex, "*/*/*/rollout-*.jsonl", None):
                named = ROLLOUT_NAME.search(path.name)
                if named:
                    self.rollouts.setdefault(named.group(1).lower(), path)
        return self.rollouts.get(ident.lower())


def chat_times(chat, finder):
    """(when its last message was written, when its first dated line was) from a saved chat's transcript.

    Each is None when the transcript does not say; the file's own modification time is never used.
    """
    path = finder.path(chat)
    if path is None:
        return None, None
    return last_message_epoch(chat["provider"], path), first_dated_epoch(path)


def latest_title(path):
    """The last custom title in the end of a Claude transcript, which repeats it as it grows, or ""."""
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4 * ARCHIVE_TAIL_BLOCK))
            for raw in reversed(stream.read().split(b"\n")):
                if b"customTitle" in raw:
                    title = transcript_line(raw).get("customTitle")
                    if isinstance(title, str) and title:
                        return title
    except OSError:
        pass
    return ""


def title_and_prompt(provider, path):
    """(last custom title, first prompt the user typed) of a transcript, whole and as written, "" for one it lacks.

    Only lines that can hold either are parsed. A Codex transcript has no title, so its read stops at the prompt.
    """
    title = prompt = spare = ""
    # Every Claude line names a userType, so only the quoted word marks a user's line there.
    user = b'"user"' if provider == "claude" else b"user"
    try:
        with open(path, "rb") as stream:
            for raw in stream:
                titled = provider == "claude" and b"customTitle" in raw
                if not titled and (prompt or user not in raw):
                    continue
                line = transcript_line(raw)
                if titled and isinstance(line.get("customTitle"), str) and line["customTitle"]:
                    title = line["customTitle"]
                if not prompt:
                    text, certain = typed_prompt(provider, line)
                    if certain:
                        prompt = text
                    else:
                        spare = spare or text
                if prompt and provider != "claude":
                    break
    except OSError:
        pass
    return title, prompt or spare


def archive_chats(rows, records):
    """Every interactive chat kept in transcripts that is not running, newest message first, as saved-chat dicts.

    The rules are those of the recent transcripts without their limits of age and number. Each chat also holds
    `title` and `prompt`, the start of its last custom title and of the first prompt typed, `search`, the whole
    of every text a filter looks through, `stamp`, when its last message was written, and `dated`, False when no
    message gives a time and `stamp` is the transcript's modification time.
    Transcripts are only read, and nothing read is kept for a later call.
    """
    plan = restore_plan(rows, records, dict(version=1, saved_at="", chats=transcript_candidates(None)))
    chats = []
    for chat, state in plan["entries"]:
        if state == "running":
            continue
        title, prompt = map(plain_line, title_and_prompt(chat["provider"], chat["path"]))
        # What a row shows is cut short; a filter still has to find text past the cut.
        chat["search"] = tuple(field.casefold()
                               for field in (chat["name"], title, chat["folder"], home_path(chat["folder"]), prompt))
        chat["title"], chat["prompt"] = title[:ARCHIVE_TITLE_CHARS].rstrip(), prompt[:ARCHIVE_PROMPT_CHARS].rstrip()
        chat["name"] = chat["title"] or chat["name"]
        moment = last_message_epoch(chat["provider"], chat["path"])
        chat["stamp"], chat["dated"] = (chat["modified"], False) if moment is None else (moment, True)
        chats.append(chat)
    chats.sort(key=lambda chat: (chat["stamp"], str(chat["path"])), reverse=True)
    return chats


def archive_time(chat):
    """An archive chat's time in UTC; one taken from the transcript file rather than a message says mtime."""
    shown = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(chat["stamp"]))
    return shown if chat["dated"] else shown + " mtime"


def archive_matches(chat, query):
    """True when the query, as typed but in either case, is part of the chat's name, title, folder or first prompt."""
    wanted = query.casefold()
    return any(wanted in field for field in chat["search"])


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


def from_disk_command(plan, pick, dry_run, pane):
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
    return print_restore(choose(plan, [entries[number - 1][0] for number in pick]), pane)


def legacy_layout(layout):
    """Read a checksummed tmux layout into the same cells as the JSON format."""
    match = LAYOUT_CHECKSUM.fullmatch(layout)
    if not match:
        raise LayoutError("missing tmux layout checksum")
    text = match[1]
    checksum = 0
    for char in text:
        checksum = ((checksum >> 1) + ((checksum & 1) << 15) + ord(char)) & 0xffff
    if layout[:4] != f"{checksum:04x}":
        raise LayoutError("invalid tmux layout checksum")

    header = re.compile(r"([0-9]+)x([0-9]+),([0-9]+),([0-9]+)(?:,([0-9]+)|([\{\[]))")

    def cell(pos):
        found = header.match(text, pos)
        if not found:
            raise LayoutError("invalid tmux layout cell")
        w, h, x, y, ident, opening = found.groups()
        node = dict(w=int(w), h=int(h), x=int(x), y=int(y))
        pos = found.end()
        if ident is not None:
            return dict(node, t="p", I="%" + ident), pos
        axis, closing = ("h", "}") if opening == "{" else ("v", "]")
        children = []
        while True:
            child, pos = cell(pos)
            children.append(child)
            if text[pos:pos + 1] == closing:
                return dict(node, t=axis, c=children), pos + 1
            if text[pos:pos + 1] != ",":
                raise LayoutError("unterminated tmux layout")
            pos += 1

    root, end = cell(0)
    if end != len(text):
        raise LayoutError("trailing text in tmux layout")
    return root


class Geometry(NamedTuple):
    width: int
    height: int
    splits: list


def layout_geometry(layout, count):
    """Validate the entire tree and translate its cuts to pane ordinals, never saved tmux targets."""
    if not isinstance(layout, str) or not layout.strip():
        raise LayoutError("missing tmux layout")
    native_json = layout.lstrip().startswith("{")
    ids = set()
    indices = []

    def visit(node, x, y):
        if not isinstance(node, dict) or any(type(node.get(k)) is not int for k in ("w", "h", "x", "y")):
            raise LayoutError("invalid tmux layout dimensions")
        w, h, axis = node["w"], node["h"], node.get("t")
        if (node["x"], node["y"]) != (x, y) or not (1 <= w <= 10000 and 1 <= h <= 10000):
            raise LayoutError("invalid tmux layout size or position")
        if axis == "p":
            ident = node.get("I")
            if "c" in node or not isinstance(ident, str) or not re.fullmatch(r"%[0-9]+", ident) or ident in ids:
                raise LayoutError("invalid or duplicate layout pane")
            ids.add(ident)
            if native_json:
                index = node.get("i")
                if type(index) is not int or index < 0 or (indices and index != indices[-1] + 1):
                    raise LayoutError("invalid layout pane order")
                indices.append(index)
            return []
        children = node.get("c")
        if axis not in ("h", "v") or not isinstance(children, list) or len(children) < 2:
            raise LayoutError("invalid tmux split")
        # Cut off each remaining group before subdividing the child on its left or above it.
        horizontal = axis == "h"
        remaining = w if horizontal else h
        cuts, nested = [], []
        for index, child in enumerate(children):
            first = len(ids)
            nested.extend(visit(child, x, y))
            if (horizontal and child["h"] != h) or (not horizontal and child["w"] != w):
                raise LayoutError("misaligned tmux split")
            size = child["w"] if horizontal else child["h"]
            remaining -= size
            if index + 1 < len(children):
                remaining -= 1
                cuts.append((first, len(ids), "-" + axis, remaining))
                if horizontal:
                    x += size + 1
                else:
                    y += size + 1
        if remaining:
            raise LayoutError("tmux split sizes do not fill the window")
        return cuts + nested

    try:
        if native_json:
            saved = json.loads(layout)
            if type(saved.get("V")) is not int or saved["V"] != 2:
                raise LayoutError("unsupported tmux layout version")
            root = saved.get("L")
        else:
            root = legacy_layout(layout)
        splits = visit(root, 0, 0)
    except (ValueError, RecursionError) as error:
        raise LayoutError("malformed tmux layout") from error
    if len(ids) != count:
        raise LayoutError("layout pane count does not match saved panes")
    return Geometry(root["w"], root["h"], splits)


class LayoutPane(NamedTuple):
    """One pane of a planned layout: a chat, the dashboard, a client of another session, a recipe or a shell.

    shows is the checked name of the session a tmux client in the pane showed, "" for a name that is not safe
    and None for a pane that showed none. reason says why such a pane opens a shell, and socket names the
    tmux server for the client of one that does not.
    """
    folder: str
    chat: Optional[dict]
    program: tuple = ()
    dashboard: bool = False
    shows: Optional[str] = None
    reason: str = ""
    socket: str = ""

    @property
    def attaches(self):
        return bool(self.shows) and not self.reason


class LayoutWindow(NamedTuple):
    name: str
    geometry: Geometry
    panes: list


def layout_word(value):
    # A trailing semicolon is a tmux command separator even in a separate argv element.
    return isinstance(value, str) and value.isprintable() and not value.endswith(";")


def valid_resume_flags(chat):
    launch = chat_launch(chat)
    return (chat.get("launch", []) == launch and all(layout_word(word) for word in launch)
            and launch == launch_flags(chat["provider"], [chat["provider"], *launch]))


def check_session_name(name):
    if not re.fullmatch(r"\w[\w -]*", name) or name != name.strip():
        raise LayoutError("unsafe tmux session name")


def safe_session_name(name):
    try:
        check_session_name(name)
    except (LayoutError, TypeError):
        return False
    return True


def layout_windows(name, data, recipes=None, shells=None):
    """The windows of one saved session, checked whole. recipes is {program name: argv} from the settings:
    a pane without a chat whose saved program name is one of those keys, letter for letter, gets that argv.

    A pane without a chat that ran the dashboard, or showed another session, is marked so and gets no recipe.
    Whether a client attaches again depends on live tmux: settle_shows decides it.

    shells is given only by a restore of everything: the marks of this session's chats that must not be
    resumed here. A pane that refers to one of them, or again to a chat already placed, then opens a shell
    in its saved folder, and a later copy of a chat of this session is passed over. Without it both are refused.
    """
    check_session_name(name)
    windows = data.get("windows")
    if not isinstance(windows, list) or not windows:
        raise LayoutError("no saved windows, choose a save with a tmux layout")
    chats = {}
    for chat in data["chats"]:
        if not isinstance(chat, dict) or chat.get("tmux_session") != name:
            continue
        if not valid_saved_chat(chat) or not native.identifier(chat["session_id"]) \
                or chat["session_id"].startswith("-") or not chat["name"].isprintable():
            raise LayoutError("invalid saved chat identity")
        mark = chat_mark(chat)
        if shells is not None and (mark in shells or mark in chats):
            continue
        if mark in chats:
            raise LayoutError(f"duplicate saved chat {mark}")
        if not valid_resume_flags(chat):
            raise LayoutError(f"invalid saved launch flags for {mark}")
        chats[mark] = chat

    placed = set()
    selected = []
    for window in windows:
        if not isinstance(window, dict) or not isinstance(window.get("session"), str):
            raise LayoutError("invalid saved window record")
        if window["session"] != name:
            continue
        title, panes = window.get("window"), window.get("panes")
        if not layout_word(title) or not title.strip() or ";" in title or "#" in title:
            raise LayoutError("unsafe tmux window name")
        if not isinstance(panes, list) or not panes:
            raise LayoutError(f"no panes saved for {title}")
        geometry = layout_geometry(window.get("layout"), len(panes))
        actions = []
        for item in panes:
            if not isinstance(item, dict) or not isinstance(item.get("command"), str) or not item["command"]:
                raise LayoutError(f"invalid saved pane in {title}")
            chat = None
            if "chat" in item:
                ref = item["chat"]
                if isinstance(ref, str) and ref in chats:
                    chat = chats.pop(ref)
                    placed.add(ref)
                elif shells is None or not isinstance(ref, str) or ref not in shells and ref not in placed:
                    raise LayoutError(f"unknown or repeated chat reference in {title}")
            folder = chat["folder"] if chat else item.get("folder")
            if not layout_word(folder) or not os.path.isabs(folder):
                raise LayoutError(f"invalid folder in {title}")
            if "chat" in item:
                actions.append(LayoutPane(folder, chat))
            elif item.get("dashboard") is True:
                actions.append(LayoutPane(folder, None, dashboard=True))
            elif "shows" in item:
                shows = item["shows"] if safe_session_name(item["shows"]) else ""
                actions.append(LayoutPane(folder, None, shows=shows, reason="" if shows else UNSAFE_NAME))
            else:
                actions.append(LayoutPane(folder, None, recipes.get(item["command"], ()) if recipes else ()))
        selected.append(LayoutWindow(title, geometry, actions))
    if not selected:
        raise LayoutError(f"no saved layout for session {name}")
    if chats:
        raise LayoutError(f"no pane for saved chat {next(iter(chats))}")
    return selected


def layout_tmux(*words, allow_absent=False):
    try:
        done = run_tmux(*words, timeout=INVENTORY_TIMEOUT, env=utf8_client_environment())
    except subprocess.TimeoutExpired as error:
        raise LayoutError(f"tmux {words[0]} timed out") from error
    if done is None:
        raise LayoutError(f"could not run tmux {words[0]}")
    if done.returncode:
        reason = last_line(done.stderr)
        if allow_absent and (reason.startswith("no server running on ") or
                             reason.startswith("error connecting to ") and reason.endswith("(No such file or directory)")):
            return ""
        raise LayoutError(f"tmux {words[0]} failed: {reason or done.returncode}")
    return done.stdout.rstrip("\n")


UNSAFE_NAME = "unsafe session name"
CLIENT_WAIT = 3


class LiveShows(NamedTuple):
    """Live tmux at one moment, as a pane that showed a session needs it.

    links is {session name: the sessions that clients in its panes show}, terminals {pane id: terminal} and
    clients holds (terminal, session name) for each client. socket is "" when no server runs.
    """
    socket: str
    sessions: frozenset
    links: dict
    terminals: dict
    clients: frozenset


def fenced_rows(fields, *words):
    """These fields of each line of a tmux list command; none when no server runs.

    Each line is fenced by a word made for this call, so text a session supplies cannot pass for a line of
    its own. LayoutError when the command fails or a line cannot be read for certain.
    """
    fence = secrets.token_hex(8)
    template = "\t".join([fence, *("#{" + field + "}" for field in fields), fence])
    listed = layout_tmux(*words, "-F", template, allow_absent=True)
    rows = [line.split("\t") for line in listed.split("\n")] if listed else []
    if any(len(row) != len(fields) + 2 or row[0] != fence or row[-1] != fence for row in rows):
        raise LayoutError(f"cannot read tmux {words[0]}")
    return [row[1:-1] for row in rows]


def live_shows():
    """LiveShows of this moment. LayoutError when the panes, the clients or the server's socket cannot be read."""
    panes = fenced_rows(("socket_path", "pane_id", "pane_tty", "session_name"), "list-panes", "-a")
    clients = fenced_rows(("client_tty", "client_session"), "list-clients") if panes else []
    sockets = {socket for socket, _, _, _ in panes}
    if panes and (len(sockets) != 1 or not all(layout_word(socket) and os.path.isabs(socket) for socket in sockets)):
        raise LayoutError("cannot tell the socket of the tmux server")
    owner = {terminal: session for _, _, terminal, session in panes if terminal}
    links = {}
    for terminal, session in clients:
        if terminal in owner and session:
            links.setdefault(owner[terminal], set()).add(session)
    return LiveShows(sockets.pop() if sockets else "", frozenset(session for _, _, _, session in panes), links,
                     {pane_id: terminal for _, pane_id, terminal, _ in panes}, frozenset(map(tuple, clients)))


def reaches(links, start, goal):
    """Whether following what sessions show, from start, arrives at goal."""
    seen, ahead = set(), [start]
    while ahead:
        name = ahead.pop()
        if name == goal:
            return True
        if name not in seen:
            seen.add(name)
            ahead.extend(links.get(name, ()))
    return False


def settle_shows(layouts, coming=(), made=None):
    """Decide for each pane that showed a session whether a client attaches to it again.

    layouts is {session name: windows} for the sessions about to be built, in save order, and comes back with
    each such pane given a socket or the reason it opens a shell. A pane is refused when its own session could
    be reached again from the one it shows: by the links of live clients, by those of `made` ({session: the
    sessions it shows} from earlier in this restore, whose clients may not be up yet) and by the links
    accepted so far. The session it shows must be in tmux or among `coming`, those still to be made.
    tmux is read only when a pane asks for a session.
    """
    if not any(pane.attaches for windows in layouts.values() for window in windows for pane in window.panes):
        return layouts
    try:
        live = live_shows()
    except LayoutError:
        live = None
    links = {name: set(shown) for name, shown in live.links.items()} if live else {}
    for name, shown in (made or {}).items():
        links.setdefault(name, set()).update(shown)
    settled = {}
    for name, windows in layouts.items():
        settled[name] = []
        for window in windows:
            panes = []
            for pane in window.panes:
                if pane.attaches:
                    if live is None:
                        pane = pane._replace(reason="could not read tmux clients")
                    elif reaches(links, pane.shows, name):
                        pane = pane._replace(reason="would show itself")
                    elif pane.shows not in live.sessions and pane.shows not in coming:
                        pane = pane._replace(reason=f"session {pane.shows} missing")
                    else:
                        links.setdefault(name, set()).add(pane.shows)
                        pane = pane._replace(socket=live.socket)
                panes.append(pane)
            settled[name].append(window._replace(panes=panes))
    return settled


def shown_sessions_of(windows):
    """The sessions these windows attach a client to, in pane order."""
    return [pane.shows for window in windows for pane in window.panes if pane.attaches]


def await_clients(windows, built):
    """The windows as built: a pane whose client is not in list-clients after about CLIENT_WAIT seconds says so.

    `built` holds the pane ids build_layout returned. Such a client is left alone, since one that is only slow
    still attaches. A tmux that cannot be read counts as a client that did not appear, never as a failed build.
    """
    if not shown_sessions_of(windows):
        return windows
    wanted = {pane_id: pane.shows for window, ids in zip(windows, built)
              for pane, pane_id in zip(window.panes, ids) if pane.attaches}
    deadline = time.monotonic() + CLIENT_WAIT
    while True:
        try:
            live = live_shows()
            absent = {pane_id for pane_id, name in wanted.items() if (live.terminals.get(pane_id), name) not in live.clients}
        except LayoutError:
            absent = set(wanted)
        if not absent or time.monotonic() >= deadline:
            break
        time.sleep(.1)
    return [window._replace(panes=[pane._replace(reason=f"could not attach {pane.shows}") if pane_id in absent else pane
                                   for pane, pane_id in zip(window.panes, ids)])
            for window, ids in zip(windows, built)]


def unattached_lines(windows):
    """A line for each pane that showed a session and is a shell now, with the reason."""
    return [f"  shell  {pane.folder}{SEPARATOR}{pane.reason}" for window in windows for pane in window.panes if pane.reason]


def not_attached(count):
    return f"{SEPARATOR}{count} not attached" if count else ""


def layout_summary(name, windows, replaced=False):
    """The last line of a rebuilt session, from the windows it was built with."""
    where = f"session {name}, replacing the old one" if replaced else f"detached session {name}"
    return f"Restored {window_count(len(windows))} in {where}" + not_attached(len(unattached_lines(windows)))


SHELLS = frozenset(("sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"))
READERS = frozenset(("tmux", "ps", "lsof", "git", "yq"))
UNKNOWN_PROGRAM = "something unknown"
IF_EXISTS = ("replace", "rename", "leave")
BUILDS_BESIDE = ("replace", "rename")


class Existing(NamedTuple):
    """A session that is in tmux, as a restore of the saved session of its name judges it.

    busy names the first program in front of one of its panes that a replace would end, and is "" for a
    session that may be replaced. windows holds (window name, the kind of each pane) in window order, a kind
    being chat, dashboard, ("shows", session name) or "". server and ident tell this session from a later one
    of the same name; panes and terminals are those of its panes.
    """
    name: str
    server: str
    ident: str
    busy: str
    windows: tuple
    panes: frozenset
    terminals: frozenset

    def same(self, other):
        return other is not None and (self.server, self.ident) == (other.server, other.ident)


class Processes(NamedTuple):
    """One ps listing: {terminal: [(pid, whether it is in the foreground group)]}, {pid: parent pid} and
    {pid: program name}. All are empty when ps could not be read."""
    terminals: dict
    parents: dict
    names: dict


def program_name(comm):
    """What a message calls a program: its file name, without the - a login shell bears."""
    name = "claude" if "/claude/versions/" in comm else comm.rpartition("/")[2].lstrip("-")
    return plain_line(name, 40)


def read_processes():
    """The process table as agent_panes reads it, for the programs in front of each terminal."""
    terminals, parents, names = {}, {}, {}
    for pid, group, front, terminal, comm, parent, _ in process_rows(output("ps", "-axo", PS_COLUMNS,
                                                                            timeout=INVENTORY_TIMEOUT)):
        pid = int(pid)
        names[pid] = program_name(comm)
        if parent:
            parents[pid] = int(parent)
        if terminal not in ("?", "??"):
            terminals.setdefault(terminal.removeprefix("/dev/"), []).append((pid, group == front))
    return Processes(terminals, parents, names)


def above(pid, parents):
    """A process and every process above it."""
    found = set()
    while pid and pid not in found:
        found.add(pid)
        pid = parents.get(pid)
    return found


def reads_for(pid, owner, processes):
    """Whether this is one of READERS that `owner` started, itself or through another of them."""
    for _ in range(4):
        if processes.names.get(pid) not in READERS:
            return False
        pid = processes.parents.get(pid)
        if pid == owner:
            return True
    return False


def front_program(terminal, first, mark, clients, processes):
    """The first program in front of a pane that a replace would end; "" when it holds none.

    In front is the foreground process group of the pane's terminal. Left out of it are the pane's first
    process when that is a shell, the tmux clients on the terminal (`clients`, their pids) and this restore,
    each with the processes above it, and a dashboard whose `mark` names a process on this very terminal,
    with the processes above it. What READERS the dashboard or this restore started to read something is
    left out too. A terminal without a process in front cannot be judged, so it holds something unknown.
    """
    rows = processes.terminals.get(terminal.removeprefix("/dev/"), ())
    front = [pid for pid, in_front in rows if in_front]
    if not front:
        return UNKNOWN_PROGRAM
    own = os.getpid()
    spared, owners = above(own, processes.parents), [own]
    for client in clients:
        spared |= above(client, processes.parents)
    if re.fullmatch(r"[0-9]{1,19}", mark) and int(mark) in {pid for pid, _ in rows}:
        spared |= above(int(mark), processes.parents)
        owners.append(int(mark))
    for pid in front:
        name = processes.names.get(pid, "")
        if pid in spared or pid == first and name in SHELLS or any(reads_for(pid, owner, processes) for owner in owners):
            continue
        return name or UNKNOWN_PROGRAM
    return ""


def existing_sessions(names=None):
    """{session name: Existing} for the sessions in tmux, or for those of them that `names` holds.

    This is the one judgement of a session that is in the way of a saved one: the command and the pages all
    take it from here. One list-panes, one list-clients and one ps serve every session. LayoutError when
    tmux cannot be read for certain; a process table that cannot be read makes every session busy.
    """
    fields = ("pid", "session_id", "session_name", "window_id", "window_index", "window_name", "pane_id", "pane_tty",
              "pane_pid", "pane_dead", MARK, DASHBOARD_MARK)
    rows = [row for row in fenced_rows(fields, "list-panes", "-a") if names is None or row[2] in names]
    if not rows:
        return {}
    clients = {}
    for terminal, pid, session in fenced_rows(("client_tty", "client_pid", "client_session"), "list-clients"):
        if terminal:
            clients.setdefault(terminal, []).append((int(pid) if pid.isdecimal() else 0, session))
    processes = read_processes()
    found = {}
    for server, ident, name, window, index, title, pane_id, terminal, first, dead, chat, mark in rows:
        entry = found.setdefault(name, dict(server=server, ident=ident, busy="", windows={}, panes=set(), terminals=set()))
        shown = [session for _, session in clients.get(terminal, ()) if session and session != name]
        kind = "chat" if chat.strip() else "dashboard" if live_dashboard(mark.strip()) else \
            ("shows", shown[0]) if shown else ""
        entry["windows"].setdefault(window, (int(index) if index.isdecimal() else 0, title, []))[2].append(kind)
        entry["panes"].add(pane_id)
        entry["terminals"].add(terminal)
        if dead != "1" and not entry["busy"]:
            entry["busy"] = front_program(terminal, int(first) if first.isdecimal() else 0, mark.strip(),
                                          [pid for pid, _ in clients.get(terminal, ())], processes)
    return {name: Existing(name, entry["server"], entry["ident"], entry["busy"],
                           tuple((title, tuple(kinds)) for _, title, kinds in
                                 sorted(entry["windows"].values(), key=lambda window: window[0])),
                           frozenset(entry["panes"]), frozenset(entry["terminals"]))
            for name, entry in found.items()}


def existing_session(name):
    """The session of this name in tmux as existing_sessions judges it, or None when there is none."""
    return existing_sessions((name,)).get(name)


def saved_kind(pane):
    """The kind of a saved pane, as Existing names the kinds of live ones."""
    if "chat" in pane:
        return "chat"
    if pane.get("dashboard") is True:
        return "dashboard"
    return ("shows", pane["shows"]) if "shows" in pane else ""


def is_back(existing, windows):
    """Whether a session in tmux is the saved one come back: its windows have the saved names in the saved
    order, with as many panes, each of the saved kind. Folders, programs and split sizes are not compared."""
    return list(existing.windows) == [(window["window"], tuple(saved_kind(pane) for pane in window["panes"]))
                                      for window in windows]


def renamed_session(name, taken):
    """The name a saved session is restored under beside the one in tmux: the first of name-2, name-3 ... free."""
    return numbered_name(dict(tmux_session=name), taken, ())


def holds_own_pane(existing):
    """Whether the pane this process runs in is a pane of that session."""
    pane = os.environ.get("TMUX_PANE") if os.environ.get("TMUX") else ""
    return bool(pane) and pane in existing.panes


def session_clients(session):
    """(the name switch-client takes, terminal) of each client attached to a session."""
    return [(name or terminal, terminal)
            for name, terminal in fenced_rows(("client_name", "client_tty"), "list-clients", "-t", session)]


class Swap(NamedTuple):
    """A saved session that has taken the place of one in tmux, whose old session is still to be closed.

    old is that session as last judged, new the id of the session built, aside the name the old one bears now.
    """
    name: str
    old: Existing
    new: str
    aside: str


REPLACE_FAILURES = (LayoutError, OSError, ValueError, RecursionError, subprocess.SubprocessError, KeyboardInterrupt)


def check_swap(name, spare, targets, existing):
    """LayoutError unless the session in tmux is still the one judged, still holds nothing a replace would
    end, and handing its clients to the new session, built as `spare`, would let no session show itself."""
    old = existing_session(name)
    if old is None or not old.same(existing):
        raise LayoutError(f"session {name} is no longer the one that was there")
    if old.busy:
        raise LayoutError(f"session {name} is now running {old.busy}")
    links = {session: set(shown) for session, shown in live_shows().links.items()}
    if any(reaches(links, target, name) for target in {*targets, *links.get(spare, ())}):
        raise LayoutError(f"session {name} would show itself")


def replace_session(name, windows, existing):
    """Put a saved session in the place of the one in tmux, up to the moving of its clients: (windows as
    built, Swap). close_replaced then ends the old session.

    The new session is built whole under a spare name while the old one is untouched. tmux is then looked at
    again, the new session is given the name, the old one is put aside under another spare name, and every
    client of the old one is switched over, whichever terminal or pane it is in. ReplaceStopped when any of
    that fails: the clients are moved back, the old session has its name again and the new one is removed.
    When part of that undoing fails as well, neither session is closed and the message names both.
    Ctrl-C is undone the same way and then passed on.
    """
    spare, aside = (f"{name}-{word}-{secrets.token_hex(3)}" for word in ("new", "old"))
    old_name, new_name = name, spare
    created, moved, new = [], [], ""
    try:
        targets = shown_sessions_of(windows)
        built = build_layout(spare, windows, created)
        new = created[0]
        windows = await_clients(windows, built)
        check_swap(name, spare, targets, existing)
        layout_tmux("rename-session", "-t", existing.ident, aside)
        old_name = aside
        layout_tmux("rename-session", "-t", new, name)
        new_name = name
        for client, _ in session_clients(existing.ident):
            layout_tmux("switch-client", "-c", client, "-t", new)
            moved.append(client)
    except REPLACE_FAILURES as error:
        undone = True
        for client in moved:
            try:
                layout_tmux("switch-client", "-c", client, "-t", existing.ident)
            except LayoutError:
                undone = False
        try:
            if undone and new_name == name:
                layout_tmux("rename-session", "-t", new, spare)
                new_name = spare
            if undone and old_name == aside:
                layout_tmux("rename-session", "-t", existing.ident, name)
                old_name = name
        except LayoutError:
            undone = False
        undone = undone and remove_created(created)
        left = f"session {name} is as it was" if undone else \
            f"both sessions are kept: the old one as {old_name}, the new one as {new_name}"
        if isinstance(error, KeyboardInterrupt):
            # Ctrl-C ends the whole restore, once the two sessions are as they were or are named.
            if not undone:
                print(f"Session {name}{SEPARATOR}{left}", file=sys.stderr)
            raise
        raise ReplaceStopped(f"{error}{SEPARATOR}{left}") from error
    return windows, Swap(name, existing, new, aside)


def close_replaced(swap):
    """End the old session of a replace, by the id tmux gave it; "" or why it is still there.

    One more look comes first: a client that has attached to it since is moved to the new session, and an
    old session that is busy by now is kept. It then stays under its spare name. What starts after this
    look is not seen.
    """
    old = swap.old
    try:
        sessions = existing_sessions().values()
        current = next((session for session in sessions if session.same(old)), None)
        if current is None:
            return ""
        if current.busy:
            return f"old session kept as {current.name}{SEPARATOR}running {current.busy}"
        new = next((session for session in sessions if (session.server, session.ident) == (old.server, swap.new)), None)
        if new is None:
            return f"old session kept as {current.name}{SEPARATOR}the new one is gone"
        for client, terminal in session_clients(old.ident):
            if terminal in new.terminals:
                raise LayoutError("a client of it is in a pane of the new session")
            layout_tmux("switch-client", "-c", client, "-t", swap.new)
        layout_tmux("kill-session", "-t", old.ident)
    except LayoutError as error:
        if session_alive(old.ident):
            return f"old session not closed, it is now {swap.aside}{SEPARATOR}{error}"
    return ""


DESTINATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


class Placement(NamedTuple):
    identity: tuple
    name: str
    server: str
    session: str
    launcher: Optional[tuple]
    folder: tuple
    program: tuple


def placement_inventory(name):
    """Read the exact destination and all chat marks together. A failed read must not look like a free name."""
    template = "#{pid}\t#{session_id}\t#{session_name}\t#{pane_id}\t#{" + MARK + "}"
    live = layout_tmux("list-panes", "-a", "-F", template, allow_absent=True)
    server, session, marks = "", "", {}
    for line in live.splitlines():
        fields = line.split("\t")
        if len(fields) != 5 or not fields[0].isdecimal() or not re.fullmatch(r"\$[0-9]+", fields[1]) \
                or not fields[2] or not re.fullmatch(r"%[0-9]+", fields[3]):
            raise ValueError("Cannot verify tmux sessions and chat marks")
        server, session_id, current, pane, mark = fields
        if current == name:
            session = session_id
        marks[pane] = mark.strip()
    return server, session, marks


def placement_plan(chat, history_path, name, rows, records):
    """Recheck only the selected save entry or transcript, independent of the current list order."""
    if not DESTINATION.fullmatch(name):
        raise ValueError("Use 1–64 ASCII letters, digits, _ or -, starting with a letter or digit")
    if (not valid_saved_chat(chat) or not native.identifier(chat["session_id"])
            or chat["session_id"].startswith("-") or not valid_resume_flags(chat)):
        raise ValueError("Invalid chat identity or launch flags")
    if history_path is not None:
        if chat not in saved_entries(load_save(history_path)):
            raise ValueError("Saved chat missing or changed")
    else:
        read = claude_candidate if chat["provider"] == "claude" else codex_candidate
        current = read(chat["path"])
        if not current or chat_identity(current) != chat_identity(chat) or current["folder"] != chat["folder"]:
            raise ValueError("Transcript missing or changed")
    folder = chat["folder"]
    if not layout_word(folder) or not os.path.isabs(folder) or not os.access(folder, os.X_OK):
        raise ValueError("Chat folder unavailable")
    server, session, marks = placement_inventory(name)
    selected = dict(chats=[chat])
    shared = dict(current=selected, marks=marks, marked=set(marks.values()))
    state = restore_plan(rows, records, selected, shared)["entries"][0][1]
    if state != "open":
        if state == "running":
            raise AlreadyThere("Chat is already running")
        raise ValueError(f"Cannot restore chat · {state}")
    launcher = chat_launcher(chat, configured_launchers()) if history_path and not session else None
    directory = os.stat(folder)
    program = shared["programs"][PROGRAMS[chat["provider"]]]
    executable = os.stat(program)
    return Placement(chat_identity(chat), name, server, session, launcher, (folder, directory.st_dev, directory.st_ino),
                     (program, executable.st_dev, executable.st_ino, executable.st_mtime_ns))


def place_chat(chat, history_path, preview, rows, records):
    with restore_lock():
        if placement_plan(chat, history_path, preview.name, rows, records) != preview:
            raise ValueError("Destination, launcher, folder or program changed · preview again")
        selected = dict(chat, tmux_session=preview.name)
        reasons = {}
        pane = open_chat(selected, set(), reasons=reasons, placement=preview)
        if not pane:
            raise ValueError(reasons.get(id(selected), "Could not open chat in tmux"))
        check_started_pane(pane, "Chat", chat_mark(selected))
        if history_path is not None:
            record_restore(load_save(history_path))


def layout_settings(programs, sessions=False):
    """The settings a layout restore runs under; with programs, every recipe's executable must also be there,
    and with sessions every rebuild command's too."""
    try:
        path = config.config_path()
        settings = config.checked_settings(path, check_sessions=sessions) if programs else config.load_settings(path)
        return settings or config.Settings()
    except config.ConfigError as error:
        raise SettingsError(f"check configuration with cat-herdr config --check: {error}") from error


class LayoutPlan(NamedTuple):
    """The windows to build for one saved session, the session of its name in tmux when the restore builds
    beside one, and the name the windows are built under: the saved one, or a free one for a rename."""
    windows: list
    existing: Optional[Existing]
    target: str


def saved_session_names(data):
    """Every session name a save holds, in its windows or its chats."""
    chats = data.get("chats")
    return {window["session"] for _, window in session_windows(data)} | {
        chat["tmux_session"] for chat in (chats if isinstance(chats, list) else ())
        if isinstance(chat, dict) and isinstance(chat.get("tmux_session"), str)}


def layout_plan(name, data, pane, programs, if_exists=None):
    """A LayoutPlan from the settings and live tmux of this moment; LayoutError when any part is unfit.

    A session of that name in tmux is a refusal unless if_exists is replace or rename. A replace is refused
    when that session is busy. The panes that showed a session are settled under the saved name either way,
    as if the new session already had it.
    """
    settings = layout_settings(programs)
    windows = layout_windows(name, data, dict(settings.programs) if programs else None)
    sessions, existing = check_layout(name, windows, pane, settings, if_exists in BUILDS_BESIDE)
    if existing is not None and existing.busy and if_exists == "replace":
        raise LayoutError(f"session {name} is running {existing.busy}, so it is not replaced")
    target = renamed_session(name, sessions | saved_session_names(data)) if existing and if_exists == "rename" else name
    return LayoutPlan(settle_shows({name: windows})[name], existing, target)


def layout_chats(windows, settings):
    """The chats these windows resume, once each folder is there, a program can start and no chat needs a launcher."""
    chats = []
    for window in windows:
        for folder, chat, program, dashboard, *_ in window.panes:
            if not os.path.isdir(folder) or not os.access(folder, os.X_OK):
                raise LayoutError(f"folder unavailable: {folder}")
            if (program or dashboard) and not os.path.isabs(sys.executable or ""):
                raise LayoutError("cannot start programs: the path of this Python is unknown")
            if dashboard and not all(layout_word(word) for word in dashboard_command()):
                raise LayoutError("cannot start the dashboard: tmux cannot be given its path")
            if chat:
                found = chat_launcher(chat, settings.launchers)
                if found:
                    raise LayoutError(f"{chat['name']} uses launcher {found[0]}, use single-chat restore instead")
                chats.append(chat)
    return chats


def live_marks(taken=None):
    """(session names, {pane id: chat mark}) of live tmux, read together; none when no server runs.

    A read that fails, or a line that cannot be told apart, is an error and never an empty tmux.
    `taken` is a session name that must be free.
    """
    template = "#{session_name}\t#{pane_id}\t#{" + MARK + "}"
    live = layout_tmux("list-panes", "-a", "-F", template, allow_absent=True)
    sessions, marks = set(), {}
    for line in live.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            raise LayoutError("cannot verify live tmux sessions and chat marks")
        session, pane_id, mark = fields
        if session == taken:
            raise SessionExists(f"session {taken} already exists, choose a different session or restore individual chats")
        sessions.add(session)
        marks[pane_id] = mark.strip()
    return sessions, marks


def check_layout(name, windows, pane, settings, beside=False):
    """(the session names in tmux, the session of this name there as judged), once every chat of these
    windows can be resumed. A session of the name in tmux is refused unless the restore builds `beside` it."""
    chats = layout_chats(windows, settings)
    if chats:
        rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    existing = existing_session(name) if beside else None
    sessions, marks = live_marks(None if existing else name)
    if name not in sessions:
        existing = None
    if chats:
        selected = dict(chats=chats)
        shared = dict(current=selected, marks=marks, marked=set(marks.values()))
        entries = restore_plan(rows, records, selected, shared)["entries"]
        all_running = all(state == "running" for _, state in entries) and all(
            action.chat for window in windows for action in window.panes)
        for chat, state in entries:
            if state != "open":
                raise (AlreadyThere if all_running else LayoutError)(f"cannot resume {chat_mark(chat)}: {state}")
    return sessions, existing


PROGRAM_START = "import os, sys; argv = bytes.fromhex(sys.argv[1]).split(b'\\0'); os.execv(argv[0], argv)"


def program_command(argv):
    """The tmux words that start a recipe with exactly its argv, and no shell.

    tmux gives a command of one word to a shell and reads a final ; in any word as the end of a command,
    so the recipe travels as one word of hex digits and this interpreter starts it.
    """
    return [sys.executable, "-I", "-S", "-c", PROGRAM_START, "\0".join(argv).encode("utf-8").hex()]


def check_started_pane(pane, started, mark=""):
    # A provider or program can exit just after tmux reports success.
    time.sleep(1)
    template = "#{pane_id} #{pane_dead}" + (" #{" + MARK + "}" if mark else "")
    expected = f"{pane} 0" + (f" {mark}" if mark else "")
    if layout_tmux("display-message", "-p", "-t", pane, template) != expected:
        reason = "exited or could not be marked" if mark else "exited during restore"
        raise LayoutError(f"{started} {reason}")


def login_shell():
    """The user's shell when it can be started, else /bin/sh."""
    shell = os.environ.get("SHELL", "")
    return shell if layout_word(shell) and os.path.isabs(shell) and os.access(shell, os.X_OK) else "/bin/sh"


DASHBOARD_START = ("import sys; folder = sys.argv.pop(1); folder in sys.path or sys.path.append(folder); "
                   "from cat_herdr.cli import run; sys.exit(run())")


def dashboard_command():
    """The words that start the Cat Herdr this module is part of as a dashboard, with the Python that runs it.

    A checkout starts its own launcher, which finds its modules beside itself. The installed package is named
    by the folder that holds it, since a pane inherits no PYTHONPATH. Neither lets a file in the pane's folder
    be imported: -m puts that folder first on the module path, and so does -c without -I.
    """
    package = Path(__file__).resolve().parent
    launcher = package.parents[1] / "cat-herdr"
    if __name__.partition(".")[0] == "src" and launcher.is_file():
        return [sys.executable, "-E", str(launcher), "--dash"]
    return [sys.executable, "-I", "-c", DASHBOARD_START, str(package.parent), "--dash"]


def create_layout_pane(action, *words, created=None):
    """Start one pane; (session id, window id, pane id). `created` is told the session id as soon as tmux has made the pane."""
    folder, chat, program = action[:3]
    if chat:
        command = open_command(chat)
    elif action.dashboard:
        command = then_login_shell(dashboard_command(), login_shell())
    elif action.attaches and action.socket:
        # The = holds tmux to the exact name: without it a longer name that starts alike would do.
        command = pane_attach(["tmux", "-S", action.socket], "=" + action.shows, login_shell())
    elif program:
        command = program_command(program)
    else:
        # Omitting the command can run a program from tmux's default-command option.
        command = [login_shell(), "-l"]
    # tmux expands formats in -c. A saved path must remain literal.
    result = layout_tmux(*words, "-d", "-P", "-F", "#{session_id} #{window_id} #{pane_id}",
                         "-c", folder.replace("#", "##"), *command)
    if not re.fullmatch(r"\$[0-9]+ @[0-9]+ %[0-9]+", result):
        raise LayoutError(f"tmux {words[0]} did not return new pane coordinates")
    session, window, pane = result.split()
    if created is not None:
        created.append(session)
    if chat:
        layout_tmux("set-option", "-p", "-t", pane, MARK, chat_mark(chat))
    started = f"chat {chat_mark(chat)}" if chat else f"program {program[0]}" if program else ""
    if started:
        check_started_pane(pane, started)
    return session, window, pane


def build_layout(name, windows, created=None):
    """Build the windows in a new session; the pane ids of each window, in pane order.

    `created` is told the id of that session once tmux has made it.
    """
    session, built = None, []
    for title, geometry, panes in windows:
        size = ["-x", str(geometry.width), "-y", str(geometry.height)]
        if session is None:
            session, window, first = create_layout_pane(panes[0], "new-session", "-s", name, "-n", title, *size,
                                                        created=created)
        else:
            owner, window, first = create_layout_pane(panes[0], "new-window", "-t", session + ":", "-n", title)
            if owner != session:
                raise LayoutError(f"session changed while opening {title}")
            layout_tmux("resize-window", "-t", window, *size)
        created = {0: first}
        for target, index, direction, length in geometry.splits:
            owner, parent, new = create_layout_pane(panes[index], "split-window", "-t", created[target],
                                                    direction, "-l", str(length))
            if (owner, parent) != (session, window) or new in created.values():
                raise LayoutError(f"window changed while splitting {title}")
            created[index] = new
        live = layout_tmux("list-panes", "-t", window, "-F", "#{pane_id} #{pane_dead}").splitlines()
        if live != [f"{created[index]} 0" for index in range(len(panes))]:
            raise LayoutError(f"panes changed while restoring {title}")
        layout = layout_tmux("display-message", "-p", "-t", first, "#{window_layout}")
        if layout_geometry(layout, len(panes)) != geometry:
            raise LayoutError(f"tmux could not reproduce the geometry of {title}")
        built.append([created[index] for index in range(len(panes))])
    return built


def layout_preview(windows):
    for title, geometry, panes in windows:
        yield f"  Window {title} ({geometry.width}x{geometry.height})"
        for pane in panes:
            folder, chat, program = pane[:3]
            action = f"resume {chat['provider']} {chat['name']}" if chat else "dashboard" if pane.dashboard else \
                f"attach {pane.shows}" if pane.attaches else f"run {program[0]}" if program else "shell"
            yield f"    {action}  {folder}" + (SEPARATOR + pane.reason if pane.reason else "")


def check_selected_save(history_path, data):
    """LayoutError unless the dated save picked in Saved chats is still there and unchanged."""
    if load_save(history_path) != data:
        raise SaveChanged("Selected save missing or changed. Reopen Saved chats.")


def session_there(name, data):
    """Whether this session of the save is in tmux, for a layout refused before tmux was looked at."""
    try:
        return name in session_actions(data, config.Settings()) and name in live_marks()[0]
    except LayoutError:
        return False


class Rebuilt(NamedTuple):
    """One saved session as a restore built it, or as a dry run would.

    name is the session that holds the windows: the saved name, or the new one of a rename. existing is the
    session of the saved name that was in tmux when the restore builds beside it. problem says why the old
    session of a replace is still there, under which name.
    """
    windows: list
    name: str
    existing: Optional[Existing] = None
    replaced: bool = False
    problem: str = ""

    @property
    def summary(self):
        return layout_summary(self.name, self.windows, self.replaced)


def run_layout(name, data, dry_run, pane, programs=False, *, history_path=None, if_exists=None, announce=None):
    """Validate and optionally build the selected layout; a Rebuilt. A browser selection pins one dated copy.

    The windows of a build say which panes that showed a session are shells, for layout_summary.
    if_exists says what to do when a session of that name is in tmux: replace it, rename the saved one, or
    leave it, which is a refusal and what None means too. `announce` is called with the Rebuilt of a build:
    for a replace of the session this process runs in, that is before the old session is closed.

    Building holds the restore lock from before the first check to the last window.
    """
    if dry_run:
        return checked_layout(name, data, True, pane, programs, history_path, if_exists)
    with restore_lock():
        try:
            return checked_layout(name, data, False, pane, programs, history_path, if_exists, announce)
        except AlreadyThere:
            record_restore(data)
            raise


def checked_layout(name, data, dry_run, pane, programs, history_path, if_exists=None, announce=None):
    """run_layout, for a caller that holds the restore lock unless it is a dry run.

    AlreadyThere when the session is in tmux, or is nothing but chats that all run.
    """
    def check_source():
        if history_path is not None:
            check_selected_save(history_path, data)

    sourced = building = False
    target, swapped = name, None
    try:
        check_source()
        sourced = True
        plan = layout_plan(name, data, pane, programs, if_exists)
        replacing = plan.existing is not None and if_exists == "replace"
        if dry_run:
            return Rebuilt(plan.windows, plan.target, plan.existing, replacing)
        # tmux, settings and the history can change while the first plan is checked.
        plan = layout_plan(name, data, pane, programs, if_exists)
        replacing = plan.existing is not None and if_exists == "replace"
        check_source()
        if replacing:
            windows, swapped = replace_session(name, plan.windows, plan.existing)
            record_restore(data)
        else:
            building, target = True, plan.target
            built = build_layout(target, plan.windows)
            record_restore(data)
            windows = await_clients(plan.windows, built)
    except ReplaceStopped as error:
        raise LayoutError(f"Cannot restore layout: {error}") from error
    except (LayoutError, OSError, ValueError, RecursionError) as error:
        prefix = f"Restore stopped, check {target} for partial work" if building else "Cannot restore layout"
        there = sourced and not building and (isinstance(error, AlreadyThere) or not dry_run and session_there(name, data))
        kind = SessionExists if isinstance(error, SessionExists) else AlreadyThere if there else LayoutError
        raise kind(f"{prefix}: {error}") from error
    done = Rebuilt(windows, target, plan.existing, replacing)
    # The session this process runs in is closed only once all there is to say has been said.
    last = swapped is not None and holds_own_pane(swapped.old)
    if swapped and not last:
        done = done._replace(problem=close_replaced(swapped))
    if announce:
        announce(done)
    if last:
        done = done._replace(problem=close_replaced(swapped))
    return done


def session_layout(row, pane, *, dry_run, if_exists=None, announce=None):
    plan = row["plan"]
    if "history_path" not in plan:
        raise LayoutError("Recent transcripts have no saved layout")
    return run_layout(row["name"], plan["data"], dry_run, pane, programs=False, history_path=plan["history_path"],
                      if_exists=if_exists, announce=announce)


def on_terminal():
    """Whether a question can be put: standard input and output are both terminals."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def answer(question, on_enter):
    """Ask once on the terminal: `on_enter` for Enter, rename for n and leave for l, for any other answer,
    for the end of input and for Ctrl-C."""
    print(question, end="", flush=True)
    try:
        line = sys.stdin.readline()
    except KeyboardInterrupt:
        line = ""
    if not line.endswith("\n"):
        print(flush=True)
    return {"": on_enter, "n": "rename"}.get(line.rstrip("\r\n"), "leave") if line else "leave"


def one_question(name, target, busy=""):
    if busy:
        return f"Session {name} is running {busy}. n restores it as {target}{SEPARATOR}Enter leaves it: "
    return f"Session {name} exists. Enter replaces it{SEPARATOR}n restores it as {target}{SEPARATOR}l leaves it: "


IF_EXISTS_HINT = f"{SEPARATOR}--if-exists replace or --if-exists rename restores it"


def restore_layout(name, data, dry_run, pane, programs=False, if_exists=None):
    """Rebuild one saved session. Only programs=True starts the recipes of [restore.programs].

    Without if_exists a session of that name in tmux is asked about once, before the restore lock is taken,
    when there is a terminal to ask on and this is no dry run. Otherwise it is left.
    """
    def said(built):
        print("\n".join([*unattached_lines(built.windows), built.summary]), flush=True)

    asked = if_exists is not None
    try:
        if not asked and not dry_run and on_terminal():
            # What a rename would do is what can be done at all, so a restore that cannot run asks nothing.
            found = run_layout(name, data, True, pane, programs, if_exists="rename")
            if found.existing:
                busy = found.existing.busy
                if_exists, asked = answer(one_question(name, found.name, busy), "leave" if busy else "replace"), True
        done = run_layout(name, data, dry_run, pane, programs, if_exists=if_exists, announce=said)
    except LayoutError as error:
        print(f"{error}{IF_EXISTS_HINT}" if isinstance(error, SessionExists) and not asked else error, file=sys.stderr)
        return 1
    if dry_run:
        heading = f"Session {name}"
        if done.existing:
            heading += f"{SEPARATOR}replaces the one in tmux" if done.replaced else f"{SEPARATOR}restored as {done.name}"
        print(heading)
        for line in layout_preview(done.windows):
            print(line)
        return 0
    if done.problem:
        print(f"Session {name}{SEPARATOR}{done.problem}", file=sys.stderr)
        return 1
    return 0


RESTORED, SKIPPED, FAILED = "restored", "skipped", "failed"


class AllStep(NamedTuple):
    """One saved session in a restore of everything: its review lines and what the action would do.

    kind is exists, skip, command, layout, replace, rename, chats or unfit. work is what that kind needs:
    (argv, folder), the windows, ([(chat, state)] in save order, whether a launcher is used) or the reason it
    is unfit. dropped holds (dropped chat, kept chat) for the session's dropped chats.
    existing is the session of that name in tmux when the saved one can be built beside it: for an exists
    step that makes it an offered one, which a replace or a rename may take. target is the name a rename uses.
    busy names the program that keeps an exists step from being offered.
    """
    name: str
    kind: str
    lines: list
    work: object = None
    dropped: tuple = ()
    existing: Optional[Existing] = None
    target: str = ""
    busy: str = ""


class AllResult(NamedTuple):
    """What a restore of everything did with one saved session; the outcome is "" for one it left alone.

    unattached counts its panes that showed a session and are shells now. shows names the sessions its panes
    were given a client of, whether or not that client is up yet. swap is a replace whose old session is
    still to be closed, and problem says why the old session of a replace is still there. exists marks a
    session left alone because tmux has it.
    """
    name: str
    outcome: str
    lines: list
    unattached: int = 0
    shows: tuple = ()
    swap: Optional[Swap] = None
    problem: str = ""
    exists: bool = False


class AllLive(NamedTuple):
    """Live tmux for a restore of everything. existing judges the sessions that bear a saved name with
    windows, and taken holds every name a renamed session must not take."""
    sessions: set
    entries: list
    kept_by: dict
    existing: dict = {}
    taken: frozenset = frozenset()


def session_count(count):
    return f"{count} session" if count == 1 else f"{count} sessions"


def all_live(data, pane):
    """Live tmux session names and the state of every saved chat, from one read of tmux and one snapshot."""
    rows, records = [], {}
    if saved_entries(data):
        rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    sessions, marks = live_marks()
    shared = dict(current=data, marks=marks, marked=set(marks.values()))
    entries = restore_plan(rows, records, data, shared)["entries"]
    there = {window["session"] for _, window in session_windows(data)} & sessions
    return AllLive(sessions, entries, dropped_chats(entries), existing_sessions(there) if there else {},
                   frozenset(sessions | saved_session_names(data)))


def command_folder(windows):
    """The first saved pane folder of a session, or the home folder when that is not a directory to start in."""
    panes = windows[0].get("panes") if windows else None
    first = panes[0] if isinstance(panes, list) and panes else None
    folder = first.get("folder") if isinstance(first, dict) else None
    if layout_word(folder) and os.path.isabs(folder) and os.path.isdir(folder) and os.access(folder, os.X_OK):
        return folder
    return str(Path.home())


def all_step(name, action, data, settings, live, if_exists=None, only=None):
    """Plan one saved session against live tmux; None for a name that holds nothing to restore.

    A session in tmux is left alone whatever the settings say, unless it is offered and if_exists is replace
    or rename: then the saved one is built beside it. `only`, when given, holds the names that answer covers.
    A chat that is running or dropped is never resumed: in a rebuilt layout its pane opens a shell.
    """
    chats = [(chat, state) for chat, state in live.entries if chat["tmux_session"] == name]
    kept = [(chat, state) for chat, state in chats if id(chat) not in live.kept_by]
    dropped = tuple((chat, live.kept_by[id(chat)]) for chat, _ in chats if id(chat) in live.kept_by)
    dropped_lines = ["  " + preview_line(chat, DROPPED, dropped_reason(first)) for chat, first in dropped]
    windows = [window for _, window in session_windows(data) if window["session"] == name]
    title = f"Session {name}"
    by_launcher = any(chat_launcher(chat, settings.launchers) for chat, state in kept if state != "running")
    if name in live.sessions:
        stopped = sum(state != "running" for _, state in kept)
        waiting = f" \u00b7 {chat_count(stopped)} not running" if stopped else ""
        ending, busy, judged, layout = "", "", live.existing.get(name), None
        if judged and windows and action.kind == "restore" and not by_launcher:
            try:
                layout = rebuilt_windows(name, kept, dropped, data, settings)
            except LayoutError:
                layout = None
        if layout and judged.busy:
            busy = judged.busy
            ending = f" \u00b7 running {busy}"
        elif layout and not is_back(judged, windows):
            target = renamed_session(name, live.taken or live.sessions)
            if if_exists in BUILDS_BESIDE and (only is None or name in only):
                heading = f"{title} \u00b7 replaces the one in tmux" if if_exists == "replace" else \
                    f"{title} \u00b7 restored as {target}"
                return layout_step(name, layout, dropped, if_exists, heading, judged, target)
            ending = f" \u00b7 can be replaced or restored as {target}"
            return AllStep(name, "exists", [f"{title} \u00b7 exists{waiting}{ending}", *dropped_lines], dropped=dropped,
                           existing=judged, target=target)
        return AllStep(name, "exists", [f"{title} \u00b7 exists{waiting}{ending}", *dropped_lines], dropped=dropped, busy=busy)
    if action.kind == "skip":
        return AllStep(name, "skip", [f"{title} \u00b7 skipped by settings ({action.rule})"])
    try:
        if action.kind == "command":
            check_session_name(name)
            if not os.path.isabs(sys.executable or ""):
                raise LayoutError("cannot start programs: the path of this Python is unknown")
            return AllStep(name, "command", [f"{title} \u00b7 command {' '.join(action.argv)}"],
                           (action.argv, command_folder(windows)))
        if windows and not by_launcher:
            return layout_step(name, rebuilt_windows(name, kept, dropped, data, settings), dropped)
    except LayoutError as error:
        return AllStep(name, "unfit", [f"{title} \u00b7 cannot be rebuilt \u00b7 {error}", *dropped_lines], str(error), dropped)
    if not chats:
        return None
    vias = launcher_vias(dict(entries=kept), settings.launchers, live.sessions)
    lines = [title + (" \u00b7 layout not rebuilt (launcher)" if by_launcher else "")]
    entries = []
    for chat, state in chats:
        if id(chat) in live.kept_by:
            state, ending = DROPPED, dropped_reason(live.kept_by[id(chat)])
            shown = state
        else:
            shown, ending = state + (f" via {vias[id(chat)]}" if id(chat) in vias else ""), ""
        entries.append((chat, state))
        lines.append("  " + preview_line(chat, shown, ending))
    return AllStep(name, "chats", lines, (entries, by_launcher), dropped)


def rebuilt_windows(name, kept, dropped, data, settings):
    """The windows a restore of everything builds for a session whose chats need no launcher: a pane whose
    chat runs or was dropped opens a shell. LayoutError when the layout or one of its chats is unfit."""
    placed = {chat_mark(chat) for chat, _ in kept}
    shells = {chat_mark(chat) for chat, state in kept if state == "running"} \
        | {chat_mark(chat) for chat, _ in dropped} - placed
    layout = layout_windows(name, data, dict(settings.programs), shells)
    states = {id(chat): state for chat, state in kept}
    for chat in layout_chats(layout, settings):
        if states.get(id(chat)) != "open":
            raise LayoutError(f"cannot resume {chat_mark(chat)}: {states.get(id(chat), 'not saved')}")
    return layout


def layout_step(name, windows, dropped, kind="layout", heading=None, existing=None, target=""):
    """The step that builds a session from these windows: a new one, or one beside a session in tmux."""
    lines = [heading or f"Session {name}", *layout_preview(windows),
             *("  " + preview_line(chat, DROPPED, dropped_reason(first)) for chat, first in dropped)]
    return AllStep(name, kind, lines, windows, dropped, existing, target)


def builds_layout(step):
    """Whether this step builds windows from the save."""
    return step.kind == "layout" or step.kind in BUILDS_BESIDE


def offered(step):
    """Whether this step leaves alone a session that a replace or a rename could take."""
    return step.kind == "exists" and step.existing is not None


def makes_session(step):
    """Whether carrying out this step would put its session in tmux."""
    return builds_layout(step) or step.kind == "command" \
        or step.kind == "chats" and any(state == "open" for _, state in step.work[0])


def can_restore(step):
    """Whether this step would bring its session back, on its own or once a question about it is answered."""
    return makes_session(step) or offered(step)


def holds_dashboard(windows):
    """Whether one of these saved windows has a pane that restores as the dashboard."""
    for window in windows:
        panes = window.get("panes")
        for pane in panes if isinstance(panes, list) else ():
            if isinstance(pane, dict) and "chat" not in pane and pane.get("dashboard") is True:
                return True
    return False


def turn_order(steps, data):
    """The steps in the order a restore takes them.

    That is save order with the sessions that hold a dashboard pane moved to the end, and before each session
    the ones its panes will attach to, and before those the ones they attach to. Without either it is save order.
    """
    by_name = {step.name: step for step in steps}
    shows = {step.name: shown_sessions_of(step.work) for step in steps if builds_layout(step)}
    last = {window["session"] for _, window in session_windows(data) if holds_dashboard([window])}
    ordered, placed = [], set()
    for first in [*(step for step in steps if step.name not in last), *(step for step in steps if step.name in last)]:
        if first.name in placed:
            continue
        opened, path = {first.name}, [(first.name, iter(shows.get(first.name, ())))]
        while path:
            name, targets = path[-1]
            target = next((target for target in targets if target in by_name and target not in placed | opened), None)
            if target is None:
                path.pop()
                placed.add(name)
                ordered.append(by_name[name])
            else:
                opened.add(target)
                path.append((target, iter(shows.get(target, ()))))
    return ordered


def plan_all(data, settings, live, waiting=None, made=None, if_exists=None, only=None, coming=()):
    """An AllStep for each saved session that holds something to restore, in the order a restore takes them.

    `waiting` limits the plan to those names: the sessions a restore under way has not come to, or the ones
    chosen. `coming` names sessions that will be there by then although no step makes them. `made` is what
    the sessions it built show, for settle_shows. The panes that showed a session are settled across all the
    steps together, in save order, so that of two sessions that show each other the one saved first is attached.
    A session built beside one in tmux is settled under its saved name, as if it already had it.
    if_exists and `only` are all_step's.
    """
    steps = [all_step(name, action, data, settings, live, if_exists, only)
             for name, action in session_actions(data, settings).items() if waiting is None or name in waiting]
    steps = [step for step in steps if step]
    layouts = {step.name: step.work for step in steps if builds_layout(step)}
    settled = settle_shows(layouts, {step.name for step in steps if makes_session(step)} | set(coming), made)
    if settled is not layouts:
        steps = [layout_step(step.name, settled[step.name], step.dropped, step.kind, step.lines[0], step.existing,
                             step.target) if builds_layout(step) else step for step in steps]
    return turn_order(steps, data)


def restore_ground(data, pane):
    """(settings, live) that plan_all judges the sessions of a save by, read now.

    SettingsError when the settings are unfit, LayoutError when live tmux cannot be read.
    """
    settings = layout_settings(True, sessions=True)
    return settings, all_live(data, pane)


def review_all(data, pane, if_exists=None):
    """The review of a restore of everything: an AllStep for each saved session, in the order of turn_order.

    Nothing is changed. LayoutError when the settings are unfit or live tmux cannot be read.
    """
    return plan_all(data, *restore_ground(data, pane), if_exists=if_exists)


def review_chosen(plan, names, ground):
    """review_all for these sessions of a save alone, restored after the open chats of a chosen plan."""
    return plan_all(plan["data"], *ground, names, coming={chat["tmux_session"] for chat in openable(plan)})


def review_lines(steps):
    """The lines cat-herdr restore --all -n prints for these steps."""
    return [line for step in steps for line in step.lines]


def session_alive(session):
    try:
        done = run_tmux("has-session", "-t", session, timeout=INVENTORY_TIMEOUT)
    except subprocess.SubprocessError:
        return False
    return done is not None and done.returncode == 0


def remove_created(created):
    """Kill the sessions this call made, by the ids tmux gave them; True when none is left."""
    left = False
    for session in created:
        try:
            run_tmux("kill-session", "-t", session, timeout=INVENTORY_TIMEOUT)
        except subprocess.SubprocessError:
            pass
        left = left or session_alive(session)
    return not left


def build_command(name, argv, folder, created):
    """A detached session whose one pane runs a command from the settings, word for word and without a shell.

    The command may hand the pane over or build more windows and end, so what counts is that the session is
    still there a moment later.
    """
    result = layout_tmux("new-session", "-d", "-P", "-F", "#{session_id}", "-s", name,
                         "-c", folder.replace("#", "##"), *program_command(argv))
    if not re.fullmatch(r"\$[0-9]+", result):
        raise LayoutError("tmux new-session did not return a new session")
    created.append(result)
    time.sleep(1)
    if not session_alive(result):
        raise LayoutError(f"command {argv[0]} exited during restore")


def open_session_chats(chats, launchers):
    """Open the chats of one session that is not in tmux, as a chat restore does.

    ({id(chat): opened}, reasons, the ids of the sessions this call made, whether that list is sure).
    The first makes the session, through its launcher when it has one, and the others open as windows of it.
    tmux refuses a session name that has been taken meanwhile, so a session of another's making gains nothing.
    A session counts as made here when it is new since the first chat was opened, bears the saved name and
    either holds a pane this call opened or came into being while a launcher of this call ran. Any other
    new session of that name may be anyone's, so the list is then not sure.
    """
    name = chats[0]["tmux_session"] if chats else ""
    try:
        before = set(layout_tmux("list-sessions", "-F", "#{session_id}", allow_absent=True).splitlines())
    except LayoutError:
        before = None
    sessions, panes, reasons, appeared = set(), {}, {}, []
    for chat in chats:
        joining = name in sessions
        pane_id = open_chat(chat, sessions, launchers, reasons, appeared=appeared)
        if joining and not pane_id and not session_alive(f"={name}"):
            # The chats opened so far all exited and took the session with them, so this one makes it again.
            # Their panes are gone even if a new tmux server hands their ids out again.
            sessions.discard(name)
            panes = dict.fromkeys(panes, "")
            pane_id = open_chat(chat, sessions, launchers, reasons, appeared=appeared)
        panes[id(chat)] = pane_id
    if any(panes.values()):
        time.sleep(1)
    found = [line.split(" ", 2) for line in tmux_lines("list-panes", "-a", "-F", "#{pane_id} #{session_id} #{session_name}")]
    found = [parts for parts in found if len(parts) == 3]
    existing = {pane_id for pane_id, _, _ in found}
    panes = {key: pane_id if pane_id in existing else "" for key, pane_id in panes.items()}
    opened = {key: bool(pane_id) for key, pane_id in panes.items()}
    if before is None:
        return opened, reasons, [], False
    ours = set(panes.values())
    new = {session for _, session, owner in found if session not in before and owner == name}
    made = list(dict.fromkeys(session for pane_id, session, _ in found
                              if session in new and (pane_id in ours or session in appeared)))
    return opened, reasons, made, new == set(made)


def open_all_chats(step, settings):
    """Open the chats of a session without a layout. When one does not open, the session this call made is removed."""
    entries, by_launcher = step.work
    kept_by = {id(chat): first for chat, first in step.dropped}
    openable = [chat for chat, state in entries if state == "open"]
    opened, reasons, made, sure = open_session_chats(openable, settings.launchers)
    missed = sum(not opened[id(chat)] for chat in openable)
    removed = bool(missed) and remove_created(made)
    lines = []
    for chat, state in entries:
        word = ("closed" if removed else "opened") if opened.get(id(chat)) else "not opened" if state == "open" else state
        reason = reasons.get(id(chat))
        ending = dropped_reason(kept_by[id(chat)]) if id(chat) in kept_by else f" \u00b7 {reason}" if reason else ""
        lines.append("  " + result_line(chat, word, ending))
    title = f"Session {step.name}"
    stuck = sum(state not in ("open", "running", DROPPED) for _, state in entries)
    if missed:
        left = "" if removed and sure else f" \u00b7 check {step.name} for partial work"
        return AllResult(step.name, FAILED, [f"{title} \u00b7 failed \u00b7 {chat_count(missed)} not opened{left}", *lines])
    if openable:
        return AllResult(step.name, RESTORED, [step.lines[0], *lines])
    if stuck:
        return AllResult(step.name, FAILED, [f"{title} \u00b7 failed \u00b7 {chat_count(stuck)} cannot open", *lines])
    return AllResult(step.name, "", [title, *lines])


def run_all_step(step, settings):
    """Carry out one planned session. A session this call made and could not finish is removed again."""
    name, title = step.name, f"Session {step.name}"
    dropped = ["  " + result_line(chat, DROPPED, dropped_reason(first)) for chat, first in step.dropped]
    if step.kind == "exists":
        return AllResult(name, "", [step.lines[0], *dropped], exists=True)
    if step.kind == "skip":
        return AllResult(name, SKIPPED, step.lines)
    if step.kind == "unfit":
        return AllResult(name, FAILED, [f"{title} \u00b7 failed \u00b7 {step.work}", *dropped])
    if step.kind == "chats":
        return open_all_chats(step, settings)
    if step.kind == "replace":
        return replace_step(step, dropped)
    created, windows = [], []
    target = step.target if step.kind == "rename" else name
    try:
        if step.kind == "command":
            build_command(name, *step.work, created)
            done = step.lines[0]
        else:
            built = build_layout(target, step.work, created)
            done = f"{title} \u00b7 restored {window_count(len(step.work))}" + (f" as {target}" if target != name else "")
    except (LayoutError, OSError, ValueError, RecursionError) as error:
        reason = str(error) if remove_created(created) else f"{error} \u00b7 check {target} for partial work"
        return AllResult(name, FAILED, [f"{title} \u00b7 failed \u00b7 {reason}", *dropped])
    shows = ()
    if builds_layout(step):
        # A client that is slow to appear may still come, so its link counts for the sessions built after this one.
        shows = tuple(shown_sessions_of(step.work))
        windows = await_clients(step.work, built)
    shells = unattached_lines(windows)
    return AllResult(name, RESTORED, [done, *shells, *dropped], len(shells), shows)


def replace_step(step, dropped):
    """Carry out a replace. The old session is closed here, unless this process runs in it: then the result
    holds the Swap, for the caller to close once everything else is done and said."""
    title = f"Session {step.name}"
    shows = tuple(shown_sessions_of(step.work))
    try:
        windows, swapped = replace_session(step.name, step.work, step.existing)
    except ReplaceStopped as error:
        return AllResult(step.name, FAILED, [f"{title} \u00b7 failed \u00b7 {error}", *dropped])
    shells = unattached_lines(windows)
    done = f"{title} \u00b7 restored {window_count(len(windows))}, replacing the old one"
    if holds_own_pane(swapped.old):
        return AllResult(step.name, RESTORED, [done, *shells, *dropped], len(shells), shows, swapped)
    problem = close_replaced(swapped)
    return AllResult(step.name, RESTORED, [done + (SEPARATOR + problem if problem else ""), *shells, *dropped],
                     len(shells), shows, problem=problem)


def restore_all(data, pane, report=None, *, if_exists=None, only=None, summary=None):
    """Restore every session of a save that is not in tmux; an AllResult for each saved session, in the order
    of turn_order.

    The settings are checked before anything is built (LayoutError). Each session is planned again from
    live tmux just before its turn, so one that has appeared since a review is left alone. `report` is
    called with each result as soon as it is known.
    With if_exists replace or rename, the saved session is built beside each offered one in tmux, of those
    `only` names when it is given. `summary` is called with the results once every session has had its
    turn. A replaced session that this process runs in is closed after that, last of all; when it then
    stays, one more result says why.
    The restore lock is held throughout: LayoutError, and nothing built, when another Cat Herdr holds it.
    """
    with restore_lock():
        return restore_sessions(data, pane, report, if_exists, only, summary)


def check_chosen(plan, names, lines, pane):
    """SaveChanged unless the save of a chosen plan is still there and unchanged, and ReviewChanged unless
    the review of these sessions of it still reads as `lines`. A plan from no dated save has none to check."""
    if "history_path" in plan:
        check_selected_save(plan["history_path"], plan["data"])
    if names and review_lines(review_chosen(plan, names, restore_ground(plan["data"], pane))) != lines:
        raise ReviewChanged("Changed since the review")


def restore_chosen(plan, names, lines, pane, snapshot, *, renames=None, if_exists=None, only=None, summary=None):
    """Restore the chats of a chosen plan, then these sessions of its save as restore_all does; the results of
    restore_chats and of restore_all.

    check_chosen comes first, under the one restore lock that is held to the end, and nothing opens when it
    fails. The chats come first so that a pane finds the session it shows. renames and snapshot are
    restore_chats', if_exists and `only` restore_all's, and `summary` is called with both results before a
    session this process runs in is closed. The restore is recorded when neither kind failed.
    """
    with restore_lock():
        check_chosen(plan, names, lines, pane)
        chats = open_chats(plan, renames, snapshot, record=not names) if listed_entries(plan) else []
        if not names:
            return chats, []
        said = (lambda results: summary(chats, results)) if summary else None
        try:
            return chats, restore_sessions(plan["data"], pane, None, if_exists, only, said, names,
                                           not chats or chats_restored(chats))
        except LayoutError as error:
            # The settings were fit before the chats opened, so what did open must still be told.
            return chats, [AllResult(name, FAILED, [], problem="" if number else str(error))
                           for number, name in enumerate(names)]


def restore_sessions(data, pane, report, if_exists=None, only=None, summary=None, names=None, record=True):
    """restore_all, for a caller that holds the restore lock; `names` limits it to those sessions, and
    without `record` it is not recorded."""
    settings = layout_settings(True, sessions=True)
    waiting = [name for name in session_actions(data, settings) if names is None or name in names]
    results, made = [], {}
    while waiting:
        try:
            steps = plan_all(data, settings, all_live(data, pane), waiting, made, if_exists, only)
            if not steps:
                break
            # The sessions the first one shows have had their turn, so what it attaches to is in tmux by now.
            waiting = [step.name for step in steps]
            result = run_all_step(steps[0], settings)
        except LayoutError as error:
            result = AllResult(waiting[0], FAILED, [f"Session {waiting[0]} \u00b7 failed \u00b7 {error}"])
        waiting = waiting[1:]
        made[result.name] = result.shows
        results.append(result)
        if report:
            report(result)
    if record and sessions_restored(results):
        record_restore(data)
    if summary:
        summary(results)
    for swapped in [result.swap for result in results if result.swap]:
        problem = close_replaced(swapped)
        if problem:
            late = AllResult(swapped.name, "", [f"Session {swapped.name}{SEPARATOR}{problem}"], problem=problem)
            results.append(late)
            if report:
                report(late)
    return results


def all_summary(results):
    counts = {outcome: sum(result.outcome == outcome for result in results) for outcome in (RESTORED, SKIPPED, FAILED)}
    text = f"Restored {session_count(counts[RESTORED])}"
    for outcome in (SKIPPED, FAILED):
        if counts[outcome]:
            text += f" \u00b7 {counts[outcome]} {outcome}"
    return text + not_attached(sum(result.unattached for result in results))


def all_question(steps):
    """The one question about every offered session of a review, and their names; ("", []) when there is none."""
    found = [step for step in steps if offered(step)]
    if len(found) == 1:
        return one_question(found[0].name, found[0].target), [found[0].name]
    names = [step.name for step in found]
    return (f"Sessions {', '.join(names)} exist. Enter replaces them{SEPARATOR}n restores them under new names"
            f"{SEPARATOR}l leaves them: " if found else ""), names


def restore_all_command(data, dry_run, pane, if_exists=None):
    """Restore a whole save, or review that with a dry run.

    Without if_exists the offered sessions are asked about once, before the restore lock is taken, when
    there is a terminal to ask on and this is no dry run. Otherwise they are left.
    """
    def show(item):
        print("\n".join(item.lines), flush=True)

    def total(results):
        if not results:
            print("No saved sessions", file=sys.stderr)
        print(all_summary(results), flush=True)

    only = None
    try:
        if dry_run:
            listed = review_all(data, pane, if_exists)
            if listed:
                print("\n".join(review_lines(listed)), flush=True)
            else:
                print("No saved sessions", file=sys.stderr)
            return 0
        if if_exists is None and on_terminal():
            question, names = all_question(review_all(data, pane))
            if question:
                if_exists, only = answer(question, "replace"), set(names)
        listed = restore_all(data, pane, show, if_exists=if_exists, only=only, summary=total)
    except LayoutError as error:
        print(f"Cannot restore: {error}", file=sys.stderr)
        return 1
    return 1 if any(result.outcome == FAILED or result.problem for result in listed) else 0


class LayoutRequest(NamedTuple):
    dry_run: bool
    source: Optional[str]
    name: str
    programs: bool = False
    if_exists: Optional[str] = None


class AllRequest(NamedTuple):
    dry_run: bool
    source: Optional[str]
    if_exists: Optional[str] = None


def restore_options(args):
    """LayoutRequest, AllRequest, (dry_run, from_text, names, from_disk, pick) or None for invalid arguments.

    pick is the list of --pick numbers, None when there is no --pick. --programs is valid only with --layout.
    --all takes only --from, -n and --if-exists, which goes with --layout or --all and with nothing else.
    """
    dry_run, source, names, rest = False, None, [], list(args)
    from_disk, pick, layout, programs, everything, if_exists = False, None, None, False, False, None
    while rest:
        word = rest.pop(0)
        if word in ("-n", "--dry-run"):
            dry_run = True
        elif word == "--from" and rest and source is None:
            source = rest.pop(0)
        elif word == "--layout" and rest and layout is None and not rest[0].startswith("-"):
            layout = rest.pop(0)
        elif word == "--programs":
            programs = True
        elif word == "--all" and not everything:
            everything = True
        elif word == "--if-exists" and rest and if_exists is None and rest[0] in IF_EXISTS:
            if_exists = rest.pop(0)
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
    if everything:
        alone = not names and layout is None and not programs and not from_disk and pick is None
        return AllRequest(dry_run, source, if_exists) if alone else None
    if pick is not None and not from_disk or from_disk and (source is not None or names):
        return None
    if layout is not None:
        fit = layout and not names and not from_disk
        return LayoutRequest(dry_run, source, layout, programs, if_exists) if fit else None
    if programs or if_exists is not None:
        return None
    return dry_run, source, names, from_disk, pick


def restore_command(args, pane):
    if list(args) == ["--dismiss"]:
        print("Saves are no longer held, so there is nothing to dismiss")
        return 0
    options = None if "--dismiss" in args else restore_options(args)
    if options is None:
        print("usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]"
              " | --layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
              " | --all [--from N] [-n|--dry-run]", file=sys.stderr)
        return 2
    dry_run, source = options[:2]
    entry = None
    if source is not None:
        entries = history_entries()
        try:
            number = int(source) if source.isascii() and source.isdigit() else 0
        except ValueError:
            number = 0
        if not 1 <= number <= len(entries):
            print(f"No save {source} \u00b7 cat-herdr saves lists them", file=sys.stderr)
            return 1
        entry = entries[number - 1][1]
    if isinstance(options, LayoutRequest):
        return restore_layout(options.name, entry if entry is not None else load_save(save_path()), dry_run, pane,
                              options.programs, options.if_exists)
    if isinstance(options, AllRequest):
        return restore_all_command(entry if entry is not None else load_save(save_path()), dry_run, pane,
                                   options.if_exists)
    names, from_disk, pick = options[2:]
    rows, records, _ = pane.session_snapshot(pane.dashboard_settings().cctop)
    if from_disk:
        return from_disk_command(transcript_plan(rows, records), pick, dry_run, pane)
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
    if dry_run:
        sessions = session_names() if openable(plan) else set()
        vias, kept_by = launcher_vias(plan, sessions=sessions), kept_chats(plan)
        for chat, state in listed_entries(plan):
            via = f" via {vias[id(chat)]}" if id(chat) in vias else ""
            if state == "open" and chat["tmux_session"] in sessions:
                via += " exists"
            print(preview_line(chat, state + via, dropped_reason(kept_by[id(chat)]) if id(chat) in kept_by else ""))
        return 0
    return print_restore(plan, pane)


def preview_line(chat, state, ending=""):
    """One chat of a restore preview: what would happen to it, its provider and launch flags, name and folder."""
    shown = launch_summary(chat)
    return f"{state:<9} {chat['provider']}{' ' + shown if shown else ''} {chat['name']} {chat['folder']}{ending}"


def result_line(chat, word, ending=""):
    """One chat of a restore's output: what happened to it, its provider, name and folder."""
    return f"{word:<10} {chat['provider']} {chat['name']} {chat['folder']}{ending}"


def print_restore(plan, pane):
    try:
        results = restore_chats(plan, snapshot=lambda: pane.session_snapshot(pane.dashboard_settings().cctop)[:2])
    except LayoutError as error:
        print(error, file=sys.stderr)
        return 1
    opened_chats = {id(chat) for chat, _, opened in results if opened}
    for chat in plan["clashed"]:
        if id(chat) in opened_chats:
            print(f"warning: session {chat['tmux_session']} exists \u00b7 opened as a new window in it")
    kept_by = kept_chats(plan)
    for chat, state, opened in results:
        word = "opened" if opened else "not opened" if state == "open" else state
        reason = plan.get("reasons", {}).get(id(chat))
        print(result_line(chat, word, dropped_reason(kept_by[id(chat)]) if id(chat) in kept_by else
                          f" · {reason}" if reason else ""))
    first = next((chat for chat, _, opened in results if opened), None)
    print(f"Opened {chat_count(sum(opened for _, _, opened in results))}")
    if first:
        print(f"tmux attach -t {first['tmux_session']}")
    return 0 if all(opened for _, state, opened in results if state == "open") else 1

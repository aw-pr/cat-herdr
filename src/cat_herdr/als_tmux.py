"""Live agent panes on the current tmux server."""

import os
import re
import subprocess
from collections import Counter
from pathlib import Path

PROVIDER_COMMANDS = {"claude": "cc", "codex": "codex", "pi": "pi", "opencode": "opencode"}

# How many lines up from the bottom the live status area can reach. Enough for
# the input box and the line above it, short enough to exclude transcript.
STATUS_LINES = 12

# A working turn draws a spinner line: "✽ Noodling… (3m 3s · ↓ 9.0k tokens)".
# The ellipsis followed by a bracketed elapsed time is the stable part; the
# verb and the glyph both vary. "esc to interrupt" is kept for builds that
# print it instead.
WORKING = re.compile(r"…\s*\(\s*(?:\d+m\s*)?\d+s\b|esc to interrupt", re.I)
# An agent at rest still draws its input box and permission line.
RESTING = re.compile(r"^\s*❯|bypass permissions on", re.M)

def state_of(text, agent):
    tail = "\n".join([l for l in text.splitlines() if l.strip()][-STATUS_LINES:])
    if WORKING.search(tail):
        return "working"
    if RESTING.search(tail) or (agent == "codex" and re.search(r"^\s*›", tail, re.M)):
        return "idle"
    return "?"


def output(*args, timeout=2):
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace",
                              timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def nested_attach(tmux, target):
    """argv for a second client of the server `tmux` names, to run from inside tmux."""
    return ["env", "-u", "TMUX", "-u", "TMUX_PANE", *tmux, "attach-session", "-t", target]


# The login shell and the program's words follow as arguments, so sh reads nothing of theirs as script.
# The traps keep sh alive when Ctrl+C or Ctrl+\ ends the program; exec gives the shell the default handling back.
RUN_THEN_SHELL = 'trap : INT QUIT; shell=$1; shift; "$@"; exec "$shell" -l'


def then_login_shell(argv, shell):
    """argv for a pane that runs a program and becomes a login shell in its folder when the program ends."""
    return ["/bin/sh", "-c", RUN_THEN_SHELL, "sh", shell, *argv]


def pane_attach(tmux, target, shell=None):
    """argv for a pane holding a nested client that leaves a login shell behind when it ends."""
    return then_login_shell(nested_attach(tmux, target), shell or os.environ.get("SHELL") or "/bin/sh")


# BSD ps cuts every column but the last to its heading's width, and a blank heading is
# 16 characters: a long comm would lose its path. Naming comm with a wide heading keeps it whole.
PS_COLUMNS = "pid=,pgid=,tpgid=,tty=,comm=" + "_" * 256 + ",ppid=,args="
# pid pgid tpgid tty comm, then the parent pid and the command line when ps gave them.
PS_ROW = re.compile(r"(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(.*?)(?:\s+(\d+)(?:\s+(.*))?)?$")
PACKAGE_PATHS = (("/@anthropic-ai/claude-code/", "cc"), ("/@openai/codex/", "codex"))


def process_rows(table):
    """(pid, pgid, tpgid, tty, comm, ppid, args) for each process line of a PS_COLUMNS listing."""
    for line in table.splitlines():
        row = PS_ROW.match(line.strip())
        if row and row[1].isdecimal():
            yield row.groups()


def parent_pids(timeout=2):
    """Each process's parent PID from one ps listing; empty when ps fails or overruns timeout."""
    return {int(pid): int(parent) for pid, _, _, _, _, parent, _
            in process_rows(output("ps", "-axo", PS_COLUMNS, timeout=timeout)) if parent}


def command_line_source(words):
    """cc or codex when the first or second word of a command line names that agent, else ""."""
    for position, word in enumerate(words[:2]):
        name = Path(word).name
        if name in ("claude", "codex"):
            return PROVIDER_COMMANDS[name]
        if position == 1:
            for fragment, source in PACKAGE_PATHS:
                if fragment in word:
                    return source
    return ""


def descendants_of(pid, children, depth=4):
    """Process ids below pid, breadth first, at most depth levels down."""
    found, level = [], [pid]
    for _ in range(depth):
        level = [child for parent in level for child in sorted(children.get(parent, ()))]
        found.extend(level)
    return tuple(found)


def agent_panes(records=(), *, report_failure=False):
    """An empty inventory is valid. A failed scan can be reported separately to the dashboard."""
    fields = ("socket_path", "pid", "pane_id", "pane_tty", "session_name", "window_index",
              "pane_index", "@agent", "pane_current_path", "pane_title", "pane_dead")
    lines = output("tmux", "list-panes", "-aF", "\t".join("#{" + f + "}" for f in fields))
    if not lines.strip():
        return None if report_failure else []
    # Pi can run under Node. Use its recorded process only when the cctop
    # socket and pane agree with tmux and that PID owns the foreground tty.
    reported = {}
    for record in records:
        mux = tmux_location(record)
        pid, source = record.get("pid"), record.get("source")
        if mux and type(pid) is int and source in PROVIDER_COMMANDS.values():
            reported.setdefault(mux, set()).add((pid, source))

    # tmux may report a version string for Claude, or a shell as the pane PID.
    # Use the terminal's foreground process group; background jobs don't own the pane.
    agents = {}
    foreground_pids = {}
    command_lines = {}
    children = {}
    table = output("ps", "-axo", PS_COLUMNS)
    if not table.strip():
        return None if report_failure else []
    for pid, group, foreground, tty, exe, parent, command in process_rows(table):
        words = (command or "").split()
        command_lines[int(pid)] = words
        if parent:
            children.setdefault(int(parent), []).append(int(pid))
        binary = Path(exe).name
        if group != foreground or tty in ("?", "??"):
            continue
        tty = tty.removeprefix("/dev/")
        pid = int(pid)
        foreground_pids.setdefault(tty, set()).add(pid)
        source = PROVIDER_COMMANDS.get(binary)
        if "/claude/versions/" in exe:
            source = "cc"
        source = source or command_line_source(words)
        if not source:
            continue
        if tty not in agents or str(pid) == group:
            agents[tty] = (pid, source)
    panes = {}
    for line in lines.splitlines():
        parts = line.split("\t")
        if len(parts) != len(fields):
            continue
        socket, server, pane, tty, session, win, index, tag, cwd, title, dead = parts
        tty_name = tty.removeprefix("/dev/")
        agent = agents.get(tty_name)
        live_pids = foreground_pids.get(tty_name, ())
        if not agent and reported:
            location = (os.path.realpath(socket), pane)
            candidates = [(pid, source) for pid, source in reported.get(location, ()) if pid in live_pids]
            if len(candidates) == 1:
                agent = candidates[0]
        if not agent or dead == "1" or pane in panes:
            continue
        pid, source = agent
        panes[pane] = dict(key=f"tmux:{socket}:{server}:{pane}:{pid}", socket=socket, pane=pane,
                           tty=tty, pid=pid, source=source, cwd=cwd, title=title, session=session,
                           tag=tag, name=tag or session, address=f"{session}:{win}.{index}",
                           foreground_pids=tuple(sorted(live_pids)),
                           args=command_lines.get(pid, []), descendants=descendants_of(pid, children))
    session_counts = Counter(p["session"] for p in panes.values())
    for p in panes.values():
        if not p["tag"] and session_counts[p["session"]] > 1:
            p["name"] = p["address"]
    return list(panes.values())


def terminal_info(record):
    terminal = record.get("terminal")
    return terminal if isinstance(terminal, dict) else {}


def tmux_location(record):
    mux = terminal_info(record).get("multiplexer")
    if isinstance(mux, dict) and mux.get("name") == "tmux":
        socket, pane = mux.get("socket"), mux.get("pane_id")
        if isinstance(socket, str) and os.path.isabs(socket) and isinstance(pane, str):
            return os.path.realpath(socket), pane
    return None


def pane_matches(pane, record):
    if pane["source"] != record.get("source"):
        return False
    terminal = terminal_info(record)
    tty = terminal.get("tty")
    if terminal.get("multiplexer") is not None:
        pid = record.get("pid")
        return (tmux_location(record) == (os.path.realpath(pane["socket"]), pane["pane"])
                and (not tty or tty == pane["tty"])
                and (type(pid) is not int or pid in pane.get("foreground_pids", (pane.get("pid"),))))
    if record.get("pid") == pane["pid"] or tty == pane["tty"]:
        return True
    # Remote Codex clients share one app-server PID. Only pair a named thread
    # when the complete title and the resolved working directory both agree.
    title = re.sub(r"^[\u2800-\u28ff]\s*", "", pane["title"]).partition(" | ")[0]
    return (pane["source"] == "codex" and title == record.get("session_name")
            and bool(record.get("project_path"))
            and os.path.realpath(pane["cwd"]) == os.path.realpath(record["project_path"]))


def fallback_state(pane):
    screen = output("tmux", "-S", pane["socket"], "capture-pane", "-p", "-t", pane["pane"])
    if re.search(r"^\s*(?:⚠\s*\d+ hooks need review before they can run\.|Hooks need review)\s*$", screen, re.M):
        return "needs_attention"
    return state_of(screen, pane["source"])

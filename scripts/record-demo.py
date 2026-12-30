#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow==12.1.1", "pyte==0.8.2"]
# ///
"""Regenerate the README media with uv run scripts/record-demo.py.

Requires tmux 3.2+, yq v4 and a monospace font (use --font if needed).
The provider processes are stand-ins that write the transcripts, hook events
and status lines a real chat would, and the quota files and Autometta state
are seeded. Cat Herdr discovers, opens, saves and restores the tmux panes
through its normal UI.
"""

import argparse
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import time

import pyte
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
COLS, ROWS = 136, 40
# The list keeps the left of the window. Two chats sit one above the other on the right.
CHAT_COLS = 57
LIST_COLS = COLS - CHAT_COLS - 1
MODELS = {
    "opus": ("claude", "claude-opus-5-6", "Opus 5.6"),
    "fable": ("claude", "claude-fable-5-2", "Fable 5.2"),
    "sonnet": ("claude", "claude-sonnet-5-6", "Sonnet 5.6"),
    "gpt": ("codex", "gpt-6.3-astra", "GPT-6.3 Astra"),
}
# name, model, effort, minutes since the last turn, tokens used, context left, what it is doing now,
# then the conversation. Each line starts with its kind: > prompt, * reply, - list item, $ tool call,
# + passing check, ~ closing note.
DESK = (
    ("atlas-api", "opus", "high", 4, 111_700_000, 41, "Migrating… (3m 12s · ↓ 9.0k tokens)", """
> Move the orders endpoint to cursor pagination
* The orders endpoint returns every row in one response. I'll add a cursor and keep the old `page` parameter working for one release.
$ Read 4 files
$ Ran 2 shell commands
* The handler and the query are changed. The contract tests are running against a copy of the live data.
"""),
    ("atlas-web", "opus", "high", 2, 58_200_000, 66, "", """
> Does the orders table still load after the API change?
$ Ran 3 shell commands
* Yes. The orders table loads and pages correctly against the new endpoint.
- **What I checked:** the first page, the next page and an empty result, in a browser.
- **One change:** the table asks for 50 rows a page instead of all of them.
- **Still open:** the export button uses the old endpoint until `atlas-api` ships.
~ Baked for 23s
"""),
    ("checkout-flow", "gpt", "high", 5, 41_200_000, 64, "", """
> Add tests for the discount code import
$ pytest -q tests/test_import.py
+ Read a valid file
+ Skip empty rows
+ Report a missing column
* The import tests pass. Three cases cover a valid file, empty rows and a missing column.
"""),
    ("docs-site", "gpt", "high", 9, 23_800_000, 74, "Working (48s • esc to interrupt)", """
> Rewrite the install page for the new command line tool
$ Read docs/install.md
* The page opens with one command for each platform. I'm moving the manual steps to their own page and checking every link.
"""),
    ("ingest-worker", "fable", "medium", 12, 78_700_000, 28, "Profiling… (1m 48s · ↓ 4.2k tokens)", """
> Why does the nightly import take two hours?
$ Ran 5 shell commands
* Most of the time goes on one query. It reads the whole events table for each customer, and there are 4,100 customers.
- **Evidence:** 91 of the 118 minutes are inside `load_events`.
- **Next:** I'm adding an index to a copy of the table to measure the difference.
"""),
    ("search-index", "sonnet", "medium", 25, 1_200_000, 92, "", """
> Rename the `q` parameter to `query` everywhere
$ Updated 12 files
$ Ran 1 shell command
* Renamed in 12 files, and 148 tests pass. The old name still works and logs a warning, so existing links keep working.
~ Churned for 37s
"""),
    ("mobile-auth", "opus", "medium", 64, 9_600_000, 81, "", """
> Review the token refresh change before I merge it
$ Read 6 files
* Two things to fix before this merges.
- **Race:** two refreshes can run at once, and the second one signs the user out.
- **Logging:** the new error message includes the refresh token.
* The rest reads well. The retry limit and the tests for an expired token are right.
~ Baked for 41s
"""),
    ("flaky-tests", "fable", "medium", 121, 14_800_000, 77, "", """
> Find out why the upload test fails one run in ten
$ Ran 8 shell commands
* The upload test shares a temporary folder with the resize test. When they run together, one deletes the other's file.
- **Fix:** each test now makes its own folder.
- **Proof:** 200 runs in a row passed.
~ Baked for 1m 12s
"""),
    ("billing-export", "gpt", "medium", 302, 6_700_000, 88, "", """
> Add a CSV export to the invoices page
$ Updated 3 files
* The invoices page has an Export button. It downloads the rows you have filtered, with one row for each invoice.
"""),
    ("design-tokens", "sonnet", "medium", 1408, 214_000, 97, "", """
> Check the dark theme colours for contrast
$ Read 2 files
* Two of the 24 pairs fail. Muted text on the card background is 3.9 to 1, and the disabled button label is 2.8 to 1.
"""),
    ("infra-plan", "opus", "high", 1450, 113_700_000, 35, "", """
> Plan the move to the new database cluster
* The plan has four steps, and each one can be undone until the last.
- **Copy:** replicate to the new cluster and compare row counts.
- **Read:** point read-only traffic at it for a day.
- **Write:** switch writes in a ten minute window.
- **Retire:** keep the old cluster for a week, then remove it.
"""),
    ("release-notes", "fable", "medium", 1570, 1_100_000, 95, "", """
> Draft the release notes for 2.4
$ Ran 2 shell commands
* The draft covers 31 merged changes in three groups: new, fixed and removed. Two changes need a sentence from you on why they matter.
"""),
    ("perf-profile", "fable", "high", 1690, 46_100_000, 52, "", """
> Profile the first load of the dashboard
$ Ran 4 shell commands
* The first load takes 2.8 seconds, and 1.9 of that is one chart library. Loading it when the chart scrolls into view brings the page to 1.1 seconds.
"""),
    ("onboarding", "gpt", "medium", 4380, 1_400_000, 93, "", """
> Shorten the sign-up form
$ Updated 2 files
* The form is down from nine fields to four. Company size and role move to the first screen after sign-up.
"""),
)
BACKGROUND = "#101a2d"
INK = "#e4edf9"
MUTED = "#aabbd5"
GOLD = "#f2c776"
COLOURS = {
    "black": "#273754", "red": "#ee8e92", "green": "#88dcaa", "brown": GOLD,
    "blue": "#83b6ff", "magenta": "#c7a1ff", "cyan": "#87def2", "white": INK,
    "brightblack": MUTED, "brightred": "#ffa3a7", "brightgreen": "#acf3bd",
    "brightbrown": "#ffe497", "brightblue": "#abccff", "brightmagenta": "#d7baff",
    "brightcyan": "#a9f0ff", "brightwhite": "#ffffff",
}
# Stands in for the user's tmux.conf: a bar naming each session, as most desks have.
TMUX_LOOK = (
    ("-g", "status-style", "bg=colour179,fg=colour234"), ("-g", "status-left", " #S "),
    ("-g", "status-left-length", "40"), ("-g", "status-right", ""),
    ("-gw", "window-status-format", ""), ("-gw", "window-status-current-format", ""),
    ("-gw", "pane-border-style", "fg=colour238"), ("-gw", "pane-active-border-style", "fg=colour179"),
)
VIEW_LOOK = (("status-position", "top"), ("status-style", "bg=colour52,fg=colour223"),
             ("status-left", " view  0:agents "), ("prefix", "C-M-a"))


def chats():
    found = []
    for index, (name, model, effort, minutes, tokens, left, doing, talk) in enumerate(DESK, 1):
        provider, model_id, model_name = MODELS[model]
        body = talk.strip("\n").split("\n")
        found.append(dict(
            name=name, provider=provider, model_id=model_id, model=model_name, effort=effort, minutes=minutes,
            tokens=tokens, left=left, doing=doing, body=body, thread=f"{index:08d}-0000-4000-8000-{index:012d}",
            prompt=next(line[2:] for line in body if line.startswith(">")),
            reply=next(line[2:] for line in reversed(body) if line.startswith("*")).replace("**", "").replace("`", "")))
    return found


CHATS = chats()
NAMES = [chat["name"] for chat in CHATS]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def executable(path, body, interpreter="/bin/sh"):
    write(path, f"#!{interpreter}\n{body}\n")
    path.chmod(0o700)


class Terminal(pyte.Screen):
    def report_device_status(self, *args, **kwargs):
        # tmux probes the terminal at startup. The recorder only renders its output.
        pass

    def select_graphic_rendition(self, *attrs, **kwargs):
        # pyte drops faint text. No program here blinks, so that flag carries faint instead.
        super().select_graphic_rendition(*attrs, **kwargs)
        faint = self.cursor.attrs.blink
        codes = iter(attrs or (0,))
        for code in codes:
            if code in (38, 48):
                for _ in range({5: 1, 2: 3}.get(next(codes, None), 0)):
                    next(codes, None)
            elif code in (0, 2, 22):
                faint = code == 2
        self.cursor.attrs = self.cursor.attrs._replace(blink=faint)


class Desk:
    def __init__(self, home, tmux, yq):
        self.home = home
        self.bin = home / "bin"
        self.socket = str(home / "demo.sock")
        self.env = {
            "HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
            "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
            "TMPDIR": str(home), "TMUX_TMPDIR": str(home), "SHELL": "/bin/sh",
            "TERM": "xterm-256color", "LC_ALL": "en_US.UTF-8", "TZ": "UTC",
            "PYTHONPATH": str(home / "src"), "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": os.pathsep.join((str(self.bin), "/usr/bin", "/bin")),
        }
        shutil.copytree(ROOT / "src/cat_herdr", home / "src/cat_herdr",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(ROOT / "pyproject.toml", home / "pyproject.toml")
        executable(self.bin / "tmux", f"""
unset TMUX TMUX_PANE
case "${{1-}}" in
  -S) [ "${{2-}}" = {shlex.quote(self.socket)} ] || exit 2; shift 2 ;;
  -L) exit 2 ;;
esac
exec {shlex.quote(tmux)} -f /dev/null -S {shlex.quote(self.socket)} "$@"
""")
        (self.bin / "yq").symlink_to(yq)
        executable(self.bin / "cat-herdr",
                   f'exec {shlex.quote(sys.executable)} -m cat_herdr "$@"')
        for provider in ("claude", "codex"):
            executable(self.bin / provider, STAND_IN, sys.executable)
        write(home / "chats.json", CHATS)
        write(home / "config/cat-herdr/config.toml", """
[display]
preview = "open"

[integrations]
cctop = false

[tmux]
jump = "popup"

[restore.sessions]
dashboard = "skip"
""".lstrip())
        now = datetime.now(timezone.utc)
        for vendor, windows in (("claude", (("5-hour", 46, 2.2), ("Weekly", 20, 99))), ("codex", (("Weekly", 8, 149),))):
            write(home / "state/ai-quota" / f"{vendor}.json", dict(observed_at=now.isoformat(), windows=[
                dict(label=label, utilization=used, resets_at=(now + timedelta(hours=hours)).isoformat())
                for label, used, hours in windows]))

    def run(self, program, *args, check=True):
        return subprocess.run([str(self.bin / program), *args], capture_output=True, text=True,
                              cwd=self.home, env=self.env, check=check, timeout=15)

    def tmux(self, *args, check=True):
        return self.run("tmux", *args, check=check).stdout.strip()

    def started(self):
        log = self.home / "started"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def start_chats(self):
        now = datetime.now(timezone.utc)
        for chat in CHATS:
            folder = self.home / chat["name"]
            folder.mkdir()
            write_transcript(folder, chat, now)
            args = ["--resume", chat["thread"]] if chat["provider"] == "claude" else ["resume", chat["thread"]]
            pane = self.tmux("new-session", "-dP", "-F", "#{pane_id}", "-x", str(LIST_COLS - 4), "-y", str(ROWS - 2),
                             "-s", chat["name"], "-n", "chat", "-c", str(folder), chat["provider"], *args)
            self.tmux("set-option", "-p", "-t", pane, "@cat-herdr-chat", f"{chat['provider']}:{chat['thread']}")
        self.look()
        self.wait(lambda: self.started() == len(CHATS))
        # A hook stamps the moment it ran. Give each chat the age of its last turn instead.
        with closing(sqlite3.connect(self.home / "state/cat-herdr/native.sqlite3")) as db, db:
            for chat in CHATS:
                db.execute("UPDATE sessions SET activity=? WHERE sid=?",
                           ((now - timedelta(minutes=chat["minutes"])).isoformat(), chat["thread"]))

    def look(self, view=False):
        for scope, option, value in TMUX_LOOK:
            self.tmux("set-option", scope, option, value)
        for option, value in VIEW_LOOK if view else ():
            self.tmux("set-option", "-t", "=view:", option, value)

    def start_view(self):
        self.tmux("new-session", "-d", "-s", "view", "-n", "agents", "-x", str(COLS), "-y", str(ROWS), "cat-herdr")
        self.look(view=True)
        self.tmux("split-window", "-dh", "-l", str(CHAT_COLS), "-t", "=view:", "/bin/sh")
        self.tmux("split-window", "-dv", "-t", "=view:.1", "/bin/sh")

    def start_dashboard(self):
        self.tmux("new-session", "-d", "-s", "dashboard", "-n", "agents", "-x", str(COLS), "-y", str(ROWS),
                  "cat-herdr")
        self.look()
        self.tmux("set-option", "-t", "=dashboard:", "status", "off")

    @contextmanager
    def attach(self, session):
        master, terminal = pty.openpty()
        try:
            self.client_tty = os.ttyname(terminal)
            fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
            client = subprocess.Popen([str(self.bin / "tmux"), "attach-session", "-t", f"={session}"],
                                      stdin=terminal, stdout=terminal, stderr=terminal,
                                      cwd=self.home, env=self.env)
        finally:
            os.close(terminal)
        os.set_blocking(master, False)
        self.screen = Terminal(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.session = session
        try:
            self.wait(lambda: session in self.tmux("list-clients", "-F", "#{client_session}").splitlines(), master)
            yield master
        finally:
            os.close(master)
            if client.poll() is None:
                client.terminate()
                try:
                    client.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    client.kill()
                    client.wait()

    def feed(self, client):
        try:
            data = os.read(client, 65536)
        except BlockingIOError:
            return False
        self.stream.feed(data)
        return bool(data)

    def wait(self, predicate, client=None, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if client is not None:
                self.feed(client)
            if result := predicate():
                return result
            time.sleep(0.1)
        raise RuntimeError("Timed out waiting for demo state")

    def keys(self, *keys):
        self.tmux("send-keys", "-t", f"={self.session}:.0", *keys)

    def see(self, client, *words, ready=None, seconds=20):
        """The attached client's screen once it shows every word, passes ready and has stopped changing.

        capture-pane omits popups and neighbouring panes, so every picture is read from the client.
        """
        end = time.monotonic() + seconds
        still = None
        while time.monotonic() < end:
            if self.feed(client):
                still = None
                continue
            rows = self.screen.display
            text = "\n".join(rows)
            if all(word in text for word in words) and (ready is None or ready(rows)):
                still = still or time.monotonic()
                if time.monotonic() - still >= 0.4:
                    return self.shorthand(deepcopy(self.screen))
            else:
                still = None
            time.sleep(0.05)
        raise RuntimeError(f"Expected {words!r}\n" + "\n".join(self.screen.display))

    def shorthand(self, screen):
        """Write the temporary home folder as ~, as the dashboard's own lists do."""
        home = str(self.home)
        for y in range(screen.lines):
            while home in (text := screen.display[y]):
                row, start = screen.buffer[y], text.index(home)
                cells = [row[x] for x in range(screen.columns)]
                cells[start:start + len(home)] = [cells[start]._replace(data="~")]
                for x in range(screen.columns):
                    row[x] = cells[x] if x < len(cells) else screen.default_char
        return screen

    def select(self, client, name):
        """Move the list's selection to a chat and return the screen once its live terminal shows below."""
        def marks(rows):
            listed = [row[:LIST_COLS] for row in rows if re.search(r" \S+ \(\d+\)", row[:LIST_COLS])]
            chosen = [index for index, row in enumerate(listed) if row.startswith("›")]
            wanted = [index for index, row in enumerate(listed) if f" {name} (" in row]
            return (chosen + [None])[0], (wanted + [None])[0]

        chosen, wanted = marks(self.see(client, ready=lambda rows: None not in marks(rows)).display)
        if wanted != chosen:
            self.keys(*["Down" if wanted > chosen else "Up"] * abs(wanted - chosen))
        return self.see(client, f"tmux · {name}:", ready=lambda rows: len(set(marks(rows))) == 1)

    def beside(self, client, *words, top, bottom, ready=None):
        """The screen once the two panes beside the list show these chats, by the session name in each pane's bar."""
        def shown(rows):
            panes = ["\n".join(row[LIST_COLS:] for row in part) for part in (rows[:ROWS // 2 + 1], rows[ROWS // 2:])]
            return all(f" {name} " in pane for name, pane in zip((top, bottom), panes)) and (ready is None or ready(rows))

        return self.see(client, *words, ready=shown)

    def stop(self):
        # A dashboard saves as it closes. Wait for each pane's program so nothing writes after the home is removed.
        programs = [int(pid) for pid in self.tmux("list-panes", "-a", "-F", "#{pane_pid}", check=False).split()]
        self.tmux("kill-server", check=False)
        for pid in programs:
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)

    def seed_runs(self):
        repo = self.home / "checkout-flow"
        controller = self.home / ".autometta"
        write(controller / "subscribers/checkout-flow.yaml", {"repo_path": str(repo), "enabled": True})
        stage = "02-test-the-import"
        write(repo / "state/state.yaml", {"stages": [
            {"id": stage, "run_id": "import-check", "status": "pending",
             "worker": "Codex", "verifier": "Claude Sonnet"},
            {"id": "03-review-empty-state", "run_id": "import-check", "status": "pending",
             "worker": "Claude Sonnet", "verifier": "Codex"},
        ]})
        write(repo / "stage-cards" / f"{stage}.md",
              "# Test the import\n\n## Objective\n\nCheck empty, valid and invalid imports.\n")


STAND_IN = r"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

home = Path.home()
chat = next((chat for chat in json.loads((home / "chats.json").read_text()) if chat["thread"] in sys.argv), None)
if chat is None:
    raise SystemExit("unknown demo thread")
claude = chat["provider"] == "claude"


def report(*words, **event):
    subprocess.run(["cat-herdr", *words], input=json.dumps(event), text=True, capture_output=True,
                   env={**os.environ, "CAT_HERDR_HOOK_PID": str(os.getpid())})


if claude:
    registry = home / ".claude" / "sessions" / f"{os.getpid()}.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"sessionId": chat["thread"], "cwd": str(Path.cwd())}))
    report("hook-event", "claude", session_id=chat["thread"], hook_event_name="SessionStart", source="resume")
    if chat["doing"]:
        report("hook-event", "claude", session_id=chat["thread"], hook_event_name="UserPromptSubmit")
    report("statusline", "claude", session_id=chat["thread"], model={"display_name": chat["model"]},
           effort={"level": chat["effort"]}, context_window={"remaining_percentage": chat["left"]})

OFF, BOLD, FAINT, GREEN, AMBER, CYAN = (f"\033[{code}m" for code in (0, 1, 2, 32, 33, 36))
mark, dot = ("❯", "●") if claude else ("›", "•")


def wrap(text, width, first, rest, ink=""):
    lines, line, used, bold = [], ink + first, len(first), False
    for word in text.split():
        plain = word.replace("**", "").replace("`", "")
        if used + len(plain) > width and used > len(rest):
            lines.append(line)
            line, used = ink + rest, len(rest)
        bold = bold or word.startswith("**")
        line += f"{BOLD if bold else ''}{CYAN if '`' in word else ''}{plain}{OFF}{ink} "
        used += len(plain) + 1
        bold = bold and not word.endswith("**")
    return [*lines, line + OFF]


def screen(width):
    lines = [f"{BOLD}{CYAN}{'Claude Code' if claude else 'Codex'}{OFF}{FAINT} · {chat['model']} · ~/{chat['name']}{OFF}", ""]
    before = ""
    for entry in chat["body"]:
        kind, text = entry[:1], entry[2:]
        if before and (kind != before or kind in ">*"):
            lines.append("")
        before = kind
        if kind == ">":
            lines += wrap(text, width, mark + " ", "  ", CYAN)
        elif kind == "*":
            lines += wrap(text, width, dot + " ", "  ")
        elif kind == "-":
            lines += wrap(text, width, "  - ", "    ")
        elif kind == "$":
            lines += wrap(text, width, "  └ " if claude else "  $ ", "    ", FAINT)
        elif kind == "+":
            lines.append(f"    {GREEN}PASS{OFF}  {text}")
        else:
            lines.append(f"{FAINT}✻ {text}{OFF}")
    if chat["doing"]:
        lines += ["", f"{AMBER}{'✽' if claude else '•'} {chat['doing']}{OFF}"]
    rule = f"{FAINT}{'─' * width}{OFF}"
    foot = f"{FAINT}  {chat['model']} · {chat['effort']} · {chat['left']}% context left{OFF}"
    return [*lines, "", rule, f"{mark} ", rule, foot] if claude else [*lines, "", f"{mark} ", "", foot]


def draw(*_):
    size = shutil.get_terminal_size()
    sys.stdout.write("\033[H\033[2J\033[3J" + "\r\n".join(screen(size.columns - 1)[-size.lines:]))
    sys.stdout.flush()


signal.signal(signal.SIGWINCH, draw)
draw()
with (home / "started").open("a") as stream:
    print(chat["name"], os.environ.get("TMUX_PANE"), file=stream)
while True:
    signal.pause()
"""


def write_transcript(folder, chat, now):
    latest = now - timedelta(minutes=chat["minutes"])
    started_at = (latest - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    replied_at = latest.strftime("%Y-%m-%dT%H:%M:%SZ")
    cwd, thread, tokens = str(folder), chat["thread"], chat["tokens"]
    fresh, written = tokens // 110, tokens // 900
    if chat["provider"] == "claude":
        path = folder.parent / ".claude" / "projects" / folder.name / f"{thread}.jsonl"
        usage = dict(input_tokens=fresh // 10, cache_creation_input_tokens=fresh - fresh // 10,
                     cache_read_input_tokens=tokens - fresh - written, output_tokens=written)
        records = [
            dict(type="user", timestamp=started_at, cwd=cwd, entrypoint="cli",
                 message=dict(role="user", content=chat["prompt"])),
            dict(type="assistant", timestamp=replied_at, effort=chat["effort"],
                 message=dict(id=f"msg_{thread[:8]}", role="assistant", model=chat["model_id"],
                              content=chat["reply"], usage=usage)),
        ]
    else:
        label = latest.strftime("%Y-%m-%dT%H-%M-%S")
        directory = latest.strftime("%Y/%m/%d")
        path = folder.parent / ".codex" / "sessions" / directory / f"rollout-{label}-{thread}.jsonl"
        window = 400_000
        counts = dict(total_tokens=tokens, input_tokens=tokens - written, cached_input_tokens=tokens - written - fresh,
                      output_tokens=written)
        records = [
            dict(type="session_meta", timestamp=started_at, payload=dict(id=thread, cwd=cwd, source="cli")),
            dict(type="turn_context", timestamp=started_at,
                 payload=dict(model=chat["model_id"], effort=chat["effort"])),
            dict(type="event_msg", timestamp=started_at, payload=dict(type="user_message", message=chat["prompt"])),
            dict(type="response_item", timestamp=replied_at, payload=dict(type="message", role="assistant",
                 content=[dict(type="output_text", text=chat["reply"])])),
            dict(type="event_msg", timestamp=replied_at, payload=dict(type="token_count", info=dict(
                total_token_usage=counts, model_context_window=window,
                last_token_usage=dict(total_tokens=window * (100 - chat["left"]) // 100)))),
        ]
    write(path, "".join(json.dumps(record) + "\n" for record in records))


def colour(name, default):
    if name in COLOURS:
        return COLOURS[name]
    return "#" + name if re.fullmatch(r"[0-9a-f]{6}", name) else default


def blend(ink, paper, share=0.45):
    mixed = (round(int(ink[i:i + 2], 16) * (1 - share) + int(paper[i:i + 2], 16) * share) for i in (1, 3, 5))
    return "#" + "".join(f"{part:02x}" for part in mixed)


def terminal_image(screen, title, fonts, keys=""):
    font, bold = fonts
    cell = round(font.getlength("M"))
    line_height, pad, header = 15, 14, 42
    image = Image.new("RGB", (COLS * cell + 2 * pad, ROWS * line_height + header + pad), BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, image.width, header - 1), fill="#1a2943")
    heading = font.font_variant(size=16)
    draw.text((pad, 12), "CAT HERDR", font=heading, fill=GOLD)
    left = pad + 14 * cell
    if keys:
        right = left + round(heading.getlength(keys)) + 20
        draw.rounded_rectangle((left, 7, right, 34), radius=5, fill=GOLD)
        draw.text((left + 10, 12), keys, font=heading, fill=BACKGROUND)
        left = right + 14
    draw.text((left, 12), title, font=heading, fill=INK)
    for y, row in screen.buffer.items():
        for x, char in row.items():
            fg, bg = colour(char.fg, INK), colour(char.bg, BACKGROUND)
            if char.reverse:
                fg, bg = bg, fg
            if char.blink:
                fg = blend(fg, bg)
            left, top = pad + x * cell, header + y * line_height
            if bg != BACKGROUND:
                draw.rectangle((left, top, left + cell - 1, top + line_height - 1), fill=bg)
            if char.data.strip():
                # The bold face has no box drawing or symbols.
                heavy = char.bold and ord(char.data[0]) < 0x2000
                draw.text((left, top), char.data, fill=fg, font=bold if heavy else font)
    return image


def record(desk):
    shots, stills = [], {}

    def shot(screen, keys, title, milliseconds):
        shots.append((screen, keys, title, milliseconds))
        return screen

    desk.start_chats()
    desk.start_view()
    with desk.attach("view") as client:
        desk.see(client, f"AGENTS {len(CHATS)}", *NAMES)
        for name, number in (("atlas-api", 2), ("checkout-flow", 3)):
            desk.select(client, name)
            desk.keys(str(number), "n")
            desk.see(client, f"Opened {name} in pane {number}")
        desk.tmux("select-pane", "-t", "=view:.0")
        listed = desk.beside(client, top="atlas-api", bottom="checkout-flow").display
        order = [name for row in listed for name in NAMES if f" {name} (" in row[:LIST_COLS]]
        desk.select(client, order[0])
        shot(desk.beside(client, top="atlas-api", bottom="checkout-flow"), "",
             "Every Claude Code and Codex chat in one tmux window", 2200)
        following = "The selected chat’s live terminal follows below the list"
        for name in order[1:6]:
            shot(desk.select(client, name), "↓", following, 750)
        shot(desk.select(client, "mobile-auth"), "↓", following, 1100)
        desk.keys("2", "n")
        shot(desk.beside(client, "Opened mobile-auth in pane 2", top="mobile-auth", bottom="checkout-flow"),
             "2n", "Put the selected chat in pane 2", 1900)
        desk.tmux("select-pane", "-t", "=view:.0")
        desk.select(client, "flaky-tests")
        desk.keys("3", "n")
        shot(desk.beside(client, "Opened flaky-tests in pane 3", top="mobile-auth", bottom="flaky-tests"),
             "3n", "And another in pane 3", 1900)
        desk.tmux("select-pane", "-t", "=view:.0")
        shot(desk.select(client, "ingest-worker"), "↑", "Pick a chat that is still working", 1000)
        desk.keys("Enter")
        shot(desk.see(client, "┌", "Profiling…", ready=lambda rows: "┘" in rows[-1][:LIST_COLS + 1]),
             "Enter", "Open it in a popup over the list", 2200)
        os.write(client, b"\x02d")
        shot(desk.beside(client, top="mobile-auth", bottom="flaky-tests", ready=lambda rows: "┌" not in "".join(rows)),
             "Ctrl-b  d", "Close the popup and carry on", 1100)
        desk.keys("Left", "c")
        stills["agents"] = shot(desk.see(client, "c:chat off", "Chat: messages under agents", CHATS[-1]["reply"][:40]),
                                "←  c", "Show each chat’s latest prompt and reply", 2000)
        desk.keys("c", "Right")
        desk.see(client, "c:chat on", "tmux · ingest-worker:")
        saved = desk.run("cat-herdr", "save").stdout
        if f"Saved {len(CHATS)} chats" not in saved:
            raise RuntimeError(saved)

    desk.stop()
    desk.start_dashboard()
    with desk.attach("dashboard") as client:
        shot(desk.see(client, "AGENTS 0", "s:restore"), "", "After saving and restarting tmux", 1100)
        desk.keys("s")
        desk.see(client, "Saved chats")
        desk.keys("B")
        desk.see(client, "Save from before the restart")
        desk.keys("a")
        stills["saved-chats"] = shot(desk.see(client, "Restore all", "ticked", *NAMES),
                                     "s  B  a", "Choose chats and panes to restore", 1800)
        desk.keys("Enter")
        desk.see(client, "y yes")
        desk.keys(*["Down"] * 40)
        shot(desk.see(client, "y yes", "Session view"), "Enter", "Review the saved layout", 1800)
        desk.keys("y")
        desk.wait(lambda: set(desk.tmux("list-sessions", "-F", "#{session_name}").splitlines())
                  == {"dashboard", "view", *NAMES}, client, seconds=60)
        desk.wait(lambda: desk.started() == 2 * len(CHATS), client, seconds=60)
        desk.keys("Escape")
        desk.see(client, *NAMES)
        desk.look(view=True)
        desk.tmux("switch-client", "-c", desk.client_tty, "-t", "=view:")
        desk.session = "view"
        shot(desk.beside(client, f"AGENTS {len(CHATS)}", top="mobile-auth", bottom="flaky-tests"),
             "y", "Every chat is back, in the same panes", 3000)

    desk.seed_runs()
    # Availability of the optional integration is set when the dashboard opens.
    desk.tmux("respawn-pane", "-k", "-t", "=dashboard:", "cat-herdr")
    with desk.attach("dashboard") as client:
        desk.see(client, *NAMES, "r:runs")
        desk.keys("r")
        desk.see(client, "RUNS", "checkout-flow", "02-test-the-import")
        desk.keys("Down")
        stills["runs"] = desk.see(client, "Check empty, valid and invalid imports.")
    return shots, stills


def social_preview(agents, path, font_path):
    image = Image.new("RGB", (1280, 640), BACKGROUND)
    draw = ImageDraw.Draw(image)
    lion = Image.open(ROOT / "assets/lion-badge.png").convert("RGBA")
    lion.thumbnail((85, 85))
    image.paste(lion, (49, 34), lion)
    draw.text((155, 33), "Cat Herdr", font=ImageFont.truetype(font_path, 48), fill=INK)
    draw.text((157, 93), "Switch between agents. Restore your tmux workspace.",
              font=ImageFont.truetype(font_path, 23), fill=GOLD)
    screen = agents.copy()
    screen.thumbnail((1180, 470), Image.Resampling.LANCZOS)
    image.paste(screen, ((1280 - screen.width) // 2, 150))
    image.save(path, optimize=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font", type=Path,
                        help="monospace TTF or TTC (defaults to Menlo on macOS, or DejaVu Sans Mono with fontconfig)")
    parser.add_argument("--bold-font", type=Path, help="bold face of --font (defaults to the second face of a TTC)")
    parser.add_argument("--output", type=Path, default=ROOT / "assets/screenshots")
    args = parser.parse_args()
    tmux, yq = shutil.which("tmux"), shutil.which("yq")
    if not tmux or not yq:
        parser.error("tmux and yq v4 must be on PATH")
    font_path = args.font or Path("/System/Library/Fonts/Menlo.ttc")
    if args.font is None and not font_path.is_file() and shutil.which("fc-match"):
        font_path = Path(subprocess.check_output(["fc-match", "-f", "%{file}", "DejaVu Sans Mono"], text=True))
    if not font_path.is_file():
        parser.error("pass the path to a monospace font with --font")
    font = ImageFont.truetype(font_path, 13)
    if args.bold_font:
        bold = ImageFont.truetype(args.bold_font, 13)
    else:
        bold = ImageFont.truetype(font_path, 13, index=1) if font_path.suffix == ".ttc" else font
    fonts = font, bold

    with tempfile.TemporaryDirectory(prefix="cat-herdr-demo-", dir="/tmp") as home:
        desk = Desk(Path(home).resolve(), tmux, yq)
        try:
            shots, stills = record(desk)
        finally:
            desk.stop()

    frames = [terminal_image(screen, title, fonts, keys) for screen, keys, title, _ in shots]
    args.output.mkdir(parents=True, exist_ok=True)
    for name, title in (("agents", "Agents  /  demo data"), ("saved-chats", "Saved chats  /  demo data"),
                        ("runs", "Autometta runs  /  demo data")):
        terminal_image(stills[name], title, fonts).save(args.output / f"{name}.png", optimize=True)
    gif = [frame.quantize(colors=128) for frame in frames]
    gif[0].save(args.output / "demo.gif", save_all=True, append_images=gif[1:],
                duration=[milliseconds for *_, milliseconds in shots], loop=0, optimize=True)
    social_preview(frames[0], args.output / "social-preview.png", font_path)


if __name__ == "__main__":
    main()

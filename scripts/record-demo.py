#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow==12.1.1", "pyte==0.8.2"]
# ///
"""Regenerate the README media with uv run scripts/record-demo.py.

Requires tmux 3.2+, yq v4 and a monospace font (use --font if needed).
Only the provider processes and Autometta state are scripted. Cat Herdr
discovers, opens, saves and restores the tmux panes through its normal UI.
"""

import argparse
from contextlib import contextmanager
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
import struct
import subprocess
import sys
import tempfile
import termios
import time

import pyte
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
COLS, ROWS = 128, 23
CHATS = {
    "lantern": ("claude", "10000000-0000-4000-8000-000000000001", "Review the keyboard shortcuts", "The help now groups keys by task."),
    "orchard": ("codex", "20000000-0000-4000-8000-000000000002", "Add tests for the import", "The import tests pass."),
    "tidepool": ("claude", "30000000-0000-4000-8000-000000000003", "Check the empty-state message", "The empty view now explains what to do."),
}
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
preview = "hidden"

[integrations]
cctop = false

[tmux]
jump = "popup"

[restore.sessions]
dashboard = "skip"
""".lstrip())

    def run(self, program, *args, check=True):
        return subprocess.run([str(self.bin / program), *args], capture_output=True, text=True,
                              cwd=self.home, env=self.env, check=check, timeout=15)

    def tmux(self, *args, check=True):
        return self.run("tmux", *args, check=check).stdout.strip()

    def start_chats(self):
        for index, (name, (provider, thread, prompt, reply)) in enumerate(CHATS.items(), 1):
            folder = self.home / name
            folder.mkdir()
            write_transcript(folder, provider, thread, prompt, reply, index)
            args = ["--resume", thread] if provider == "claude" else ["resume", thread]
            pane = self.tmux("new-session", "-dP", "-F", "#{pane_id}", "-x", str(COLS), "-y", str(ROWS),
                             "-s", name, "-n", "chat", "-c", str(folder), provider, *args)
            self.tmux("set-option", "-p", "-t", pane, "@cat-herdr-chat", f"{provider}:{thread}")

    def start_dashboard(self):
        self.tmux("new-session", "-d", "-s", "dashboard", "-n", "agents", "-x", str(COLS), "-y", str(ROWS),
                  "cat-herdr")
        self.tmux("set-option", "-g", "status", "off")

    @contextmanager
    def attach(self):
        master, terminal = pty.openpty()
        try:
            self.client_tty = os.ttyname(terminal)
            fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
            client = subprocess.Popen([str(self.bin / "tmux"), "attach-session", "-t", "=dashboard"],
                                      stdin=terminal, stdout=terminal, stderr=terminal,
                                      cwd=self.home, env=self.env)
        finally:
            os.close(terminal)
        os.set_blocking(master, False)
        self.screen = Terminal(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        try:
            self.wait(lambda: "dashboard" in self.tmux("list-clients", "-F", "#{client_session}").splitlines(), master)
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

    def wait(self, predicate, client=None):
        end = time.monotonic() + 12
        while time.monotonic() < end:
            if client is not None:
                try:
                    self.stream.feed(os.read(client, 65536))
                except BlockingIOError:
                    pass
            if result := predicate():
                return result
            time.sleep(0.1)
        raise RuntimeError("Timed out waiting for demo state")

    def keys(self, *keys):
        self.tmux("send-keys", "-t", "=dashboard:", *keys)

    def terminal(self, client, ready):
        # capture-pane omits popups and neighbouring panes. Read the attached client instead.
        try:
            self.wait(lambda: ready(self.screen.display), client)
        except RuntimeError as exc:
            raise RuntimeError("Incomplete tmux window\n" + "\n".join(self.screen.display)) from exc
        return deepcopy(self.screen)

    def window(self, client, *text, top, bottom=None):
        def ready(rows):
            for name, start in ((top, 0), (bottom, ROWS // 2 + 1)):
                if name:
                    pane = "\n".join(row[COLS // 2 + 1:] for row in rows[start:start + ROWS // 2])
                    if f"/  {name}  /" not in pane or CHATS[name][3] not in pane:
                        return False
            dashboard = "\n".join(row[:COLS // 2] for row in rows)
            return all(word in dashboard for word in text)

        return self.terminal(client, ready)

    def capture(self, *text, target="=dashboard:", client=None):
        def capture_if_ready():
            frame = self.run("tmux", "capture-pane", "-epN", "-t", target).stdout.removesuffix("\n")
            visible = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", frame)
            # Use the same home shorthand here that the dashboard uses in its lists.
            if all(word in visible for word in text):
                return pane_screen(frame.replace(str(self.home), "~"))

        try:
            return self.wait(capture_if_ready, client)
        except RuntimeError as exc:
            plain = self.tmux("capture-pane", "-p", "-t", target)
            raise RuntimeError(f"Expected {text!r} on {target}\n{plain}") from exc

    def stop(self):
        self.tmux("kill-server", check=False)

    def seed_runs(self):
        repo = self.home / "orchard"
        controller = self.home / ".autometta"
        write(controller / "subscribers/orchard.yaml", {"repo_path": str(repo), "enabled": True})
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
import signal
import sys

home = Path.home()
chats = json.loads((home / "chats.json").read_text())
name = Path.cwd().name
provider, thread, prompt, reply = chats[name]
if thread not in sys.argv:
    raise SystemExit("unknown demo thread")
if provider == "claude":
    registry = home / ".claude" / "sessions" / f"{os.getpid()}.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"sessionId": thread, "cwd": str(Path.cwd())}))
if os.environ.get("TMUX_PANE"):
    resumed = home / "started"
    with resumed.open("a") as stream:
        print(name, os.environ["TMUX_PANE"], file=stream)
label, mark = ("Claude Code", "❯") if provider == "claude" else ("Codex", "›")
print(f"\033[1;36m{label}\033[0m  /  {name}  /  demo session\n")
print(f"\033[36m{mark} {prompt}\033[0m\n")
if name == "orchard":
    print("  $ pytest -q tests/test_import.py")
    for case in ("Read a valid file", "Skip empty rows", "Report a missing column"):
        print(f"  \033[32mPASS\033[0m  {case}")
print(f"  {reply}")
print(f"\033[32m{mark}\033[0m", flush=True)
while True:
    signal.pause()
"""


def write_transcript(folder, provider, thread, prompt, reply, index):
    created = datetime.now(timezone.utc) - timedelta(hours=index)
    latest = created + timedelta(minutes=10)
    started_at = created.strftime("%Y-%m-%dT%H:%M:%SZ")
    replied_at = latest.strftime("%Y-%m-%dT%H:%M:%SZ")
    cwd = str(folder)
    if provider == "claude":
        path = folder.parent / ".claude" / "projects" / folder.name / f"{thread}.jsonl"
        records = [
            dict(type="user", timestamp=started_at, cwd=cwd, entrypoint="cli",
                 message=dict(role="user", content=prompt)),
            dict(type="assistant", timestamp=replied_at, message=dict(role="assistant", content=reply)),
        ]
    else:
        label = created.strftime("%Y-%m-%dT%H-%M-%S")
        directory = created.strftime("%Y/%m/%d")
        path = folder.parent / ".codex" / "sessions" / directory / f"rollout-{label}-{thread}.jsonl"
        records = [
            dict(type="session_meta", timestamp=started_at, payload=dict(id=thread, cwd=cwd, source="cli")),
            dict(type="event_msg", timestamp=started_at, payload=dict(type="user_message", message=prompt)),
            dict(type="response_item", timestamp=replied_at, payload=dict(type="message", role="assistant",
                 content=[dict(type="output_text", text=reply)])),
        ]
    write(path, "".join(json.dumps(record) + "\n" for record in records))


def colour(name, default):
    if name in COLOURS:
        return COLOURS[name]
    return "#" + name if re.fullmatch(r"[0-9a-f]{6}", name) else default


def pane_screen(frame):
    screen = pyte.Screen(COLS, ROWS)
    parser = pyte.Stream(screen)
    for y, line in enumerate(frame.split("\n")[:ROWS]):
        parser.feed(f"\x1b[{y + 1};1H" + line)
    return screen


def terminal_image(screen, title, font, keys=""):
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
            left, top = pad + x * cell, header + y * line_height
            if bg != BACKGROUND:
                draw.rectangle((left, top, left + cell - 1, top + line_height - 1), fill=bg)
            if char.data.strip():
                draw.text((left, top), char.data, fill=fg, font=font)
    return image


def record(desk):
    desk.start_chats()
    desk.capture("demo session", target="=orchard:")
    desk.start_dashboard()
    with desk.attach() as client:
        selected = desk.capture(*CHATS, "#n:pane #", CHATS["orchard"][3], client=client)
        replies = [chat[3] for chat in CHATS.values()]
        desk.keys("V")
        feed = desk.capture("Activity: shared feed", *replies, client=client)
        desk.keys("Right")
        preview = desk.capture("← latest", "Report a missing column", CHATS["orchard"][3], client=client)
        desk.keys("Enter")
        popup = desk.terminal(client, lambda rows: "┌" in rows[1] and "┘" in rows[-1]
                              and CHATS["orchard"][3] in "\n".join(rows[:12]))
        os.write(client, b"\x02d")
        back = desk.terminal(client, lambda rows: "orchard" in rows[1] and "┘" not in rows[-1]
                             and CHATS["orchard"][3] in "\n".join(rows[12:]))
        desk.keys("Left", "V", "V")
        compact = desk.capture("Activity: off", client=client)
        desk.keys("c")
        detail = desk.capture(*replies, "c:chat off", client=client)
        desk.keys("t")
        tree = desk.capture(*replies, "t:flat", client=client)
        desk.keys("t")
        desk.capture("t:tree", *replies, client=client)

        desk.tmux("rename-session", "-t", "=dashboard", "view")
        desk.tmux("set-option", "-t", "=view:", "prefix", "C-M-a")
        desk.tmux("split-window", "-dh", "-t", "=view:", "/bin/sh")
        desk.tmux("split-window", "-dv", "-t", "=view:.1", "/bin/sh")
        panes = []
        for name, number in (("orchard", 2), ("lantern", 3), ("tidepool", 3)):
            desk.tmux("select-pane", "-t", "=view:.0")
            keys = [] if name == "orchard" else ["Down"]
            desk.tmux("send-keys", "-t", "=view:.0", *keys, str(number), "n")
            panes.append(desk.window(client, f"Opened {name} in pane {number}", top="orchard",
                                     bottom=name if number == 3 else None))
        saved = desk.run("cat-herdr", "save").stdout
        if "Saved 3 chats" not in saved:
            raise RuntimeError(saved)

    desk.stop()
    desk.start_dashboard()
    with desk.attach() as client:
        empty = desk.capture("No agents", client=client)
        desk.keys("s")
        desk.capture("Saved chats", client=client)
        desk.keys("B")
        desk.capture("Save from before the restart", client=client)
        desk.keys("a")
        grid = desk.capture("Restore all", "ticked", "1h ago", *CHATS, client=client)
        desk.keys("Enter")
        review = desk.capture("y yes", client=client)
        desk.keys("y")
        desk.wait(lambda: set(desk.tmux("list-sessions", "-F", "#{session_name}").splitlines())
                  == {"dashboard", "view", *CHATS}, client)
        desk.wait(lambda: len((desk.home / "started").read_text().splitlines()) == 6, client)
        desk.keys("Escape")
        desk.capture(*CHATS, "#n:pane #", client=client)
        desk.tmux("switch-client", "-c", desk.client_tty, "-t", "=view:")
        desk.window(client, "AGENTS 3", top="orchard", bottom="tidepool")
        desk.tmux("send-keys", "-t", "=view:.0", "c")
        restored = desk.window(client, *replies, top="orchard", bottom="tidepool")

    desk.seed_runs()
    # Availability of the optional integration is set when the dashboard opens.
    desk.tmux("respawn-pane", "-k", "-t", "=dashboard:", "cat-herdr")
    with desk.attach() as client:
        desk.capture(*CHATS, "r:runs", client=client)
        desk.keys("r")
        desk.capture("RUNS", "orchard", "02-test-the-import", client=client)
        desk.keys("Down")
        runs = desk.capture("Check empty, valid and invalid imports.", client=client)
    return (selected, feed, preview, popup, back, compact, detail, tree, *panes, empty, grid, review, restored, runs)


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

    with tempfile.TemporaryDirectory(prefix="cat-herdr-demo-", dir="/tmp") as home:
        desk = Desk(Path(home).resolve(), tmux, yq)
        try:
            captures = record(desk)
        finally:
            desk.stop()

    scenes = [
        ("", "Follow the selected chat", 1000),
        ("V", "Watch all chats below the list", 1500),
        ("→", "See the selected chat’s live terminal below", 1700),
        ("Enter", "Open the chat in a tmux popup", 1700),
        ("Ctrl-b  d", "Return to the same chat", 1000),
        ("←  V  V", "Switch to the compact list", 1000),
        ("c", "Show each chat’s latest prompt and reply", 1500),
        ("t", "Group chats by repository", 1100),
        ("2n", "Open Codex in pane 2 of a split tmux window", 1400),
        ("3n", "Open Claude Code in pane 3", 1500),
        ("3n", "Switch pane 3 to a different chat", 1400),
        ("", "After saving and restarting tmux", 800),
        ("s  B  a", "Choose chats and panes to restore", 1200),
        ("Enter", "Review the saved layout", 1200),
        ("y", "Back in the same panes", 2000),
    ]
    frames = [terminal_image(screen, title, font, keys)
              for screen, (keys, title, _) in zip(captures[:-1], scenes, strict=True)]
    runs = terminal_image(captures[-1], "Autometta runs  /  demo data", font)
    args.output.mkdir(parents=True, exist_ok=True)
    for name, image in {"agents.png": frames[6], "saved-chats.png": frames[-3], "runs.png": runs}.items():
        image.save(args.output / name, optimize=True)
    gif = [frame.quantize(colors=128) for frame in frames]
    gif[0].save(args.output / "demo.gif", save_all=True, append_images=gif[1:],
                duration=[duration for _, _, duration in scenes], loop=0, optimize=True)
    social_preview(frames[9], args.output / "social-preview.png", font_path)


if __name__ == "__main__":
    main()

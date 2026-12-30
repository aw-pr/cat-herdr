import calendar
import curses
import io
import itertools
import json
import signal
import os
import sqlite3
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_alerts
import als_pane
import als_runs
import als_tmux
from src.cat_herdr import als_pane as packaged_pane
from src.cat_herdr import als_tmux as packaged_tmux
from src.cat_herdr import als_runs as packaged_runs
from src.cat_herdr import native, saved
from src.cat_herdr.usage import Usage, session_model, session_usage


class RecordingTmux:
    """Stands in for subprocess.run: answers what a jump reads from tmux and records every argv, so no server is reached."""

    def __init__(self, version="tmux 3.8", version_code=0, clients="%9 200 /dev/ttys009\n%8 900 /dev/ttys021\n",
                 sessions=None, socket="/tmp/own", created="", failing=(), pane="60 20"):
        self.version, self.version_code, self.clients, self.socket = version, version_code, clients, socket
        self.pane = pane
        self.sessions = {"%9": "$1", "%7": "$2", "$2": "$2"} if sessions is None else sessions
        self.created, self.failing, self.calls = created, failing, []

    @staticmethod
    def command(argv):
        words = argv[3:] if argv[1:2] == ["-S"] else argv[1:]
        return words[0] if words else ""

    def __call__(self, argv, **options):
        argv = list(argv)
        self.calls.append(argv)
        command, code, told = self.command(argv), 0, ""
        if command == "-V":
            code, told = self.version_code, "" if self.version_code else self.version + "\n"
        elif command in self.failing:
            code = 1
        elif command == "list-clients":
            told = self.clients
        elif command == "display-message" and "pane_width" in argv[-1]:
            told = self.pane + "\n"
        elif command == "display-message":
            told = (self.socket if "socket_path" in argv[-1] else self.sessions.get(argv[-2], "")) + "\n"
        elif command == "new-session":
            told = self.created + "\n"
        return subprocess.CompletedProcess(argv, code, told, "")

    def of(self, *commands):
        return [argv for argv in self.calls if self.command(argv) in commands]

    def changes(self):
        """Every command that is not a read."""
        return [argv for argv in self.calls if self.command(argv) not in ("-V", "list-clients", "display-message")]


POPUP_SIZE = ["display-message", "-p", "-t", "%9", "#{pane_width} #{pane_height}"]
POPUP_SHAPE = ["-t", "%9", "-w", "58", "-h", "19", "-x", "#{e|+|:#{popup_pane_left},2}", "-y", "#{popup_pane_bottom}"]
POPUP_COLOURS = ["-s", "fg=terminal,bg=terminal", "-S", "fg=terminal,bg=terminal"]


def popup_argv(tmux, nested, shape=POPUP_SHAPE, colours=POPUP_COLOURS):
    """The display-popup a jump sends for a 60 by 20 dashboard pane %9 on tmux 3.8."""
    return [*tmux, "display-popup", "-c", "/dev/ttys009", "-E", *shape, *colours, nested]


def painted(screen, width):
    """The frame a Mock screen was sent, as one string per line."""
    lines = {}
    for call in screen.addstr.call_args_list:
        y, x, value = call.args[:3]
        line = lines.setdefault(y, list(" " * width))
        line[x:x + len(value)] = value
    return {y: "".join(line).rstrip() for y, line in sorted(lines.items())}


def chosen(frame):
    return next((line for line in frame.values() if line.startswith("›")), "")


def chat_rows(in_tmux=12, without=("long",)):
    """Chats with a tmux pane to preview, then chats without one."""
    window = dict(attached="1", windows={"%1": ("%1", 0, 0, 80, 24)})
    rows = [dict(key=f"c{n:02d}", name=f"c{n:02d}", status="idle", tmux={"session": f"c{n:02d}"}, preview=window)
            for n in range(in_tmux)]
    return rows + [dict(key=name, name=name, status="idle") for name in without]


def chat_records(rows):
    """A Claude record for each row; a chat without tmux can be reopened, so its last turn is read."""
    return {row["key"]: dict(source="cc", **({} if row.get("tmux") else {"reopen": ("cc", row["key"])}))
            for row in rows}


def list_frame(pane, rows, selected, pages, size, page="agents", records=None, reply="", **options):
    """One drawn frame: its lines, the detail rule's line, the rows hit and the preview's top and height.

    The keys sit under the list, in the line(s) just above the rule; `listed` counts the list's lines.
    """
    screen = Mock()
    screen.getmaxyx.return_value = size
    with patch.object(pane, "paint_window", return_value={}) as paint, \
         patch.object(pane, "reopen_identity", side_effect=lambda record: record.get("reopen")), \
         patch.object(pane, "last_turn", return_value=("Question", reply)):
        hits, _, offered = pane.draw(screen, rows, selected, chat_records(rows) if records is None else records,
                                     "", "", {}, pages, page, {}, **options)
    lines = painted(screen, size[1])
    rule = next((y for y, line in lines.items() if 0 < y < size[0] - 1 and line == "─" * size[1]), None)
    preview = paint.call_args.args[2:4] if paint.called else None
    footer_y = rule - 1 if rule else (preview[0] - 1 if preview else size[0] - 1)
    spare = footer_y - 1 not in hits and size[0] >= pane.FOOTER_TWO_ROWS_HEIGHT
    end = footer_y - spare if rule else None
    return dict(lines=lines, rule=rule, hits=hits, offered=offered, footer_y=footer_y, footer=lines.get(footer_y, ""),
                listed=end - 1 if rule else None,
                calls=[call.args for call in screen.addstr.call_args_list],
                preview=paint.call_args.args[2:4] if paint.called else None)


def footer_of(frame):
    """The main key row of a painted frame: the line above the full-width detail rule, else the last line."""
    width = max(map(len, frame.values()))
    rule = next((y for y, line in frame.items() if y and len(line) == width and set(line) == {"─"}), None)
    return frame.get(rule - 1, "") if rule else frame[max(frame)]


def footer_rows(frame):
    """The key rows of a frame: those directly above the detail rule (or the preview), main row last."""
    rows = [frame["footer"]]
    above = frame["lines"].get(frame["footer_y"] - 1, "")
    if above and frame["footer_y"] - 1 not in frame["hits"] and "↑↓ move" in above:
        rows.insert(0, above)
    return rows


def keep_folded(pages, records, expanded, seen_live):
    """Stands in for unfold_new_live_runs where a test drives runs from folded."""
    return seen_live


def replay_runs(pane, keys, size=(24, 100), *, history_only=False, refresh_live_as=None, unfold_live=False):
    """Drive the dashboard over one live run and two finished ones, an old and a recent.

    A string key clicks the first row showing that text. Returns the frame before each key,
    the card viewer and the process launcher. Live runs start folded unless unfold_live.
    """
    now = datetime.now(timezone.utc)
    live = dict(key="live", name="project · 02", status="worker", section="runs", waiting=False)
    new = dict(key="new", name="project · run-new", status="run_done", section="finished")
    old = dict(key="old", name="archive · run-old", status="run_halted", section="finished")
    records = dict(live=dict(repo="/project", run_id="run-x", stage="02-b", card_ids=("01-a", "02-b")),
                   new=dict(repo="/project", run_id="run-new", state="done", done=2, total=2,
                            card_ids=("01-a", "02-b"),
                            started=now - timedelta(hours=3), finished=now - timedelta(hours=2), figures=(1000, 50)),
                   old=dict(repo="/archive", run_id="run-old", state="halted", done=1, total=2,
                            card_ids=("01-a", "02-b"),
                            started=now - timedelta(days=3, hours=1), finished=now - timedelta(days=3),
                            figures=(None, None)))
    pages = dict(agents=[], runs=[] if history_only else [live], finished=[new, old], alerts=[], failures=[])
    cards = [dict(id=card, state=state, total=None, percent=None, attempts=0, path=f"cards/{card}.md",
                  objective=f"Objective of {card}.") for card, state in (("01-a", "completed"), ("02-b", "pending"))]
    screen, mouse = Mock(), Mock()
    screen.getmaxyx.return_value = size
    frames, pending = [], iter(keys)

    def read_key():
        frames.append(painted(screen, size[1]))
        screen.addstr.reset_mock()
        key = next(pending, ord("q"))
        if isinstance(key, str):
            y = min(y for y, line in frames[-1].items() if y and key in line)
            mouse.return_value = (0, 4, y, 0, pane.curses.BUTTON1_CLICKED)
            return pane.curses.KEY_MOUSE
        return key

    screen.getch.side_effect = read_key

    def refresh_from_help(*args, **kwargs):
        if refresh_live_as:
            pages["runs"] = [dict(live, key=refresh_live_as)]
            records[refresh_live_as] = records.pop("live")

    with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
         patch.object(pane.curses, "has_colors", return_value=False), \
         patch.object(pane.curses, "getmouse", new=mouse), \
         patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
         patch.object(pane, "tmux_sessions", return_value=({}, set())), \
         patch.object(pane, "show_help", side_effect=refresh_from_help), \
         patch.object(pane, "run_card_rows", return_value=(cards, None)), \
         patch.object(pane, "view_card", return_value="") as viewer, \
         patch.object(pane.subprocess, "Popen") as launcher, \
         patch.object(Path, "read_text", return_value="Full card body."), \
         patch.object(pane, "unfold_new_live_runs", new=pane.unfold_new_live_runs if unfold_live else keep_folded):
        pane.run(screen)
    return frames, viewer, launcher


class SaveChatsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.state = self.home / "state" / "cat-herdr"
        self.path = self.state / "saved-chats.json"
        self.registry = self.home / ".claude" / "sessions"
        self.registry.mkdir(parents=True)
        env = patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.state.parent)})
        env.start()
        self.addCleanup(env.stop)

    def row(self, name, **pane):
        return dict(key=name, name=name, status="idle", tmux=dict(session=name, **pane))

    def test_claude_registry_id_and_folder_have_independent_fallbacks(self):
        row = self.row("web", source="cc", pid=4321, cwd="/pane")
        record = dict(harness_session_id="feed-id", project_path="/project")
        path = self.registry / "4321.json"
        for contents, session_id, folder in (
            (None, "feed-id", "/project"),
            (b"\xff", "feed-id", "/project"),
            (b"[]", "feed-id", "/project"),
            (b'{"cwd":"/registry"}', "feed-id", "/project"),
            (b'{"sessionId":"registry-id"}', "registry-id", "/project"),
            (b'{"sessionId":"registry-id","cwd":"/registry"}', "registry-id", "/registry"),
        ):
            with self.subTest(contents=contents):
                if contents is not None:
                    path.write_bytes(contents)
                _, chats, missed = saved.save_chats([row], {"web": record})
                self.assertEqual(chats, [dict(provider="claude", name="web", tmux_session="web",
                                              session_id=session_id, folder=folder)])
                self.assertEqual(missed, [])

        _, chats, missed = saved.save_chats([self.row("web", source="cc", cwd="/pane")],
                                            {"web": dict(harness_session_id="feed-id")})
        self.assertEqual([(chat["session_id"], chat["folder"]) for chat in chats], [("feed-id", "/pane")])
        self.assertEqual(missed, [])

    def test_codex_only_uses_a_valid_feed_id_and_ignores_the_claude_registry(self):
        (self.registry / "4321.json").write_text('{"sessionId":"claude-id","cwd":"/registry"}')
        row = self.row("dev", source="codex", pid=4321, cwd="/pane")
        records = {"dev": dict(session_id="unverified-id", project_path="/project")}
        for bad_id in (None, "bad id", "x" * 257):
            with self.subTest(bad_id=bad_id):
                records["dev"]["harness_session_id"] = bad_id
                _, chats, missed = saved.save_chats([row], records)
                self.assertEqual(chats, [])
                self.assertEqual(missed, [dict(provider="codex", name="dev", tmux_session="dev",
                                               reason="no session id")])

        records["dev"]["harness_session_id"] = "feed:id"
        for folder, expected in (("/project", "/project"), ("", "/pane")):
            with self.subTest(project_path=folder):
                records["dev"]["project_path"] = folder
                _, chats, missed = saved.save_chats([row], records)
                self.assertEqual(chats, [dict(provider="codex", name="dev", tmux_session="dev",
                                              session_id="feed:id", folder=expected)])
                self.assertEqual(missed, [])

    def test_unsupported_providers_and_chats_without_a_pane(self):
        rows = [self.row("open", source="opencode"), self.row("pi", source="cc"),
                self.row("outside", source="cc"), self.row("thin", source="codex")]
        rows[2]["tmux"] = None
        records = {"pi": dict(source="pi", harness_session_id="reported"),
                   "outside": dict(harness_session_id="outside", project_path="/outside"),
                   "thin": dict(harness_session_id="thin")}
        _, chats, missed = saved.save_chats(rows, records)
        self.assertEqual(chats, [])
        self.assertEqual(missed, [
            dict(provider="opencode", name="open", tmux_session="open", reason="provider not covered"),
            dict(provider="pi", name="pi", tmux_session="pi", reason="provider not covered"),
            dict(provider="codex", name="thin", tmux_session="thin", reason="no folder"),
        ])
        self.assertFalse(self.state.exists())

    def test_replaces_a_nonempty_save_and_preserves_an_existing_directory_mode(self):
        self.state.mkdir(parents=True)
        self.state.chmod(0o750)
        self.path.write_bytes(b"old save\n")
        self.path.chmod(0o644)
        old = self.path.stat()
        row = self.row("dev", source="codex", cwd="/project")
        saved.save_chats([row], {"dev": dict(harness_session_id="feed-id")})
        self.assertEqual(json.loads(self.path.read_text())["chats"][0]["session_id"], "feed-id")
        self.assertNotEqual(self.path.stat().st_ino, old.st_ino)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o750)
        before = self.path.stat(), self.path.read_bytes()
        for rows in ([], [row]):
            saved.save_chats(rows, {})
            self.assertEqual((self.path.stat().st_ino, self.path.stat().st_mtime_ns, self.path.read_bytes()),
                             (before[0].st_ino, before[0].st_mtime_ns, before[1]))

    def test_failed_replacement_keeps_the_old_file_and_removes_the_temporary_file(self):
        self.state.mkdir(parents=True)
        self.path.write_bytes(b"old save\n")
        row = self.row("dev", source="codex", cwd="/project")
        with patch.object(Path, "replace", side_effect=PermissionError("permission denied")):
            with self.assertRaisesRegex(PermissionError, "permission denied"):
                saved.save_chats([row], {"dev": dict(harness_session_id="feed-id")})
        self.assertEqual(self.path.read_bytes(), b"old save\n")
        self.assertEqual(list(self.state.iterdir()), [self.path])

    def dashboard(self, pane, rows, records, keys, *, autometta=False, clock=None):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 100)
        frames, pending, manual_saves = [], iter(keys), []

        def read_key():
            frames.append(painted(screen, 100))
            screen.addstr.reset_mock()
            key = next(pending, ord("q"))
            if isinstance(key, KeyboardInterrupt):
                raise key
            if isinstance(key, signal.Signals):
                signal.getsignal(key)(key, None)
                return -1
            if key == ord("S") and frames[-1].get(0, "").startswith("Saved chats"):
                manual_saves.append(key)
            return key

        screen.getch.side_effect = read_key
        with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
             patch.object(pane.curses, "has_colors", return_value=False), \
             patch.object(pane, "session_snapshot", return_value=(rows, records, "")) as snapshot, \
             patch.object(pane, "tmux_sessions", return_value=({}, set())), \
             patch.object(pane, "autometta_live", return_value=True), \
             patch.object(pane, "active_runs", return_value=[]), \
             patch.object(pane, "finished_runs", return_value=[]), \
             patch.object(pane, "current_alerts", return_value=[]), \
             patch.object(pane, "orchestrators", return_value={}), \
             patch.object(pane.time, "monotonic", side_effect=clock, return_value=0):
            pane.run(screen, pane.Settings(autometta=autometta))
        if clock is None:
            self.assertEqual(snapshot.call_count, 1 + len(manual_saves))
        return ["\n".join(frame.values()) for frame in frames]

    def test_dashboard_save_messages(self):
        ready = [self.row(name, source="codex", cwd="/project") for name in ("one", "two", "three")]
        skipped = [self.row(name, source="codex") for name in ("four", "five")]
        records = {row["key"]: dict(harness_session_id=row["key"]) for row in ready}
        for pane in (als_pane, packaged_pane):
            for rows, expected in (
                (ready[:1], "Saved 1 chat"),
                (ready, "Saved 3 chats"),
                (ready + skipped, "Saved 3 chats · 2 not saved · ? explains"),
                (skipped, "No chats saved · 2 not saved · ? explains"),
                ([], "No chats to save"),
            ):
                with self.subTest(pane=pane.__name__, expected=expected):
                    *_, after = self.dashboard(pane, rows, records, [ord("s"), ord("S"), 3])
                    self.assertIn(expected, after.splitlines()[-2])
            with self.subTest(pane=pane.__name__), \
                 patch.object(Path, "replace", side_effect=PermissionError("permission denied")):
                *_, after = self.dashboard(pane, ready, records, [ord("s"), ord("S"), 3])
                self.assertIn("Could not save chats: permission denied", after.splitlines()[-2])

    def test_save_key_does_nothing_on_the_runs_page(self):
        row = self.row("dev", source="codex", cwd="/project")
        for pane in (als_pane, packaged_pane):
            with self.subTest(pane=pane.__name__), patch.object(saved, "write_save", wraps=saved.write_save) as write:
                def keys():
                    yield ord("r")
                    yield ord("S")
                    write.assert_called_once()
                    yield ord("q")

                _, runs, after = self.dashboard(pane, [row], {"dev": dict(harness_session_id="feed-id")}, keys(),
                                                autometta=True)
                self.assertIn("No Autometta runs", runs)
                self.assertEqual(runs, after)
                self.assertEqual(write.call_count, 2)

    def test_start_fifteen_minutes_and_manual_save_reset(self):
        row = self.row("dev", source="codex", cwd="/project")
        records = {"dev": dict(harness_session_id="feed-id")}
        for pane in (als_pane, packaged_pane):
            clock = Mock(return_value=0)
            with self.subTest(pane=pane.__name__), patch.object(saved, "write_save", wraps=saved.write_save) as write:
                def keys():
                    write.assert_called_once()
                    for when, key, writes in ((898, -1, 1), (900, -1, 2), (1000, ord("s"), 2), (1000, ord("S"), 3),
                                              (1898, -1, 3), (1900, -1, 4), (1900, 27, 4)):
                        clock.return_value = when
                        yield key
                        self.assertEqual(write.call_count, writes)
                    yield ord("q")

                frames = self.dashboard(pane, [row], records, keys(), clock=clock)
                self.assertEqual(write.call_count, 5)
                self.assertNotIn("Saved", frames[0])
                self.assertNotIn("Saved", frames[2])

    def test_shutdown_signals_save_once_and_hand_the_handlers_back(self):
        row = self.row("dev", source="codex", cwd="/project")
        records = {"dev": dict(harness_session_id="feed-id")}
        for pane in (als_pane, packaged_pane):
            for number in (signal.SIGTERM, signal.SIGHUP, None):
                earlier = {each: signal.getsignal(each) for each in (signal.SIGTERM, signal.SIGHUP)}
                with self.subTest(pane=pane.__name__, signal=number), \
                        patch.object(saved, "write_save", wraps=saved.write_save) as write:
                    self.dashboard(pane, [row], records, [-1, number or ord("q")])
                    self.assertEqual(write.call_count, 2)
                    self.assertEqual(write.call_args.args[1]["chats"][0]["session_id"], "feed-id")
                    for each, handler in earlier.items():
                        self.assertIs(signal.getsignal(each), handler)

    def test_automatic_save_boundary_is_nine_hundred_seconds(self):
        row = self.row("dev", source="codex", cwd="/project")
        for pane in (als_pane, packaged_pane):
            for when, writes in ((899, 1), (900, 2)):
                clock = Mock(return_value=0)
                with self.subTest(pane=pane.__name__, when=when), \
                        patch.object(saved, "write_save", wraps=saved.write_save) as write:
                    def keys():
                        clock.return_value = when
                        yield -1
                        self.assertEqual(write.call_count, writes)
                        yield ord("q")

                    self.dashboard(pane, [row], {"dev": dict(harness_session_id="feed-id")}, keys(), clock=clock)

    def test_quit_and_interrupt_save_from_the_last_snapshot(self):
        row = self.row("dev", source="codex", cwd="/project")
        records = {"dev": dict(harness_session_id="feed-id")}
        for pane in (als_pane, packaged_pane):
            for key in (ord("q"), 3, KeyboardInterrupt()):
                raised = isinstance(key, KeyboardInterrupt)
                with (
                    self.subTest(pane=pane.__name__, key=key),
                    patch.object(saved, "write_save", wraps=saved.write_save) as write,
                ):
                    def run():
                        self.dashboard(pane, [row], records, [ord("r"), key], autometta=True)

                    if raised:
                        with self.assertRaises(KeyboardInterrupt):
                            run()
                    else:
                        run()
                    self.assertEqual(write.call_count, 2)
                    self.assertEqual(write.call_args.args[1]["chats"][0]["session_id"], "feed-id")

    def test_automatic_save_replaces_any_save_and_needs_a_chat(self):
        row = self.row("dev", source="codex", cwd="/project", key="tmux:sock:1:%1:4000")
        records = {"dev": dict(harness_session_id="feed-id")}
        for pane in (als_pane, packaged_pane):
            for rows, server, session_id, manual, allowed in (
                ([], "sock:1", "old-id", False, False),
                ([], "elsewhere:2", "old-id", False, False),
                ([row], "elsewhere:2", "old-id", False, True),
                ([row], "elsewhere:2", "old-id", True, True),
                ([row], "elsewhere:2", "feed-id", False, True),
                ([row], "sock:1", "old-id", False, True),
            ):
                with (
                    self.subTest(pane=pane.__name__, server=server, session_id=session_id, manual=manual),
                    patch.object(saved, "pane_marks", return_value={}),
                    patch.object(saved, "write_save", wraps=saved.write_save) as write,
                ):
                    chat = dict(provider="codex", session_id=session_id, tmux_session="dev", folder="/missing", name="dev")
                    self.state.mkdir(parents=True, exist_ok=True)
                    self.path.write_text(json.dumps(dict(version=1, tmux_server=server, chats=[chat], not_saved=[])))
                    before = self.path.read_bytes()
                    clock = Mock(return_value=0)

                    def keys():
                        self.assertEqual(write.call_count, int(allowed))
                        clock.return_value = 1800
                        yield -1
                        self.assertEqual(write.call_count, 2 * int(allowed))
                        if manual:
                            yield ord("s")
                            yield ord("S")
                            self.assertEqual(write.call_count, 3)
                        yield ord("q")

                    self.dashboard(pane, rows, records, keys(), clock=clock)
                    if allowed or manual:
                        self.assertEqual(json.loads(self.path.read_text())["chats"][0]["session_id"], "feed-id")
                    else:
                        write.assert_not_called()
                        self.assertEqual(self.path.read_bytes(), before)

    def test_automatic_save_error_clears_at_the_next_key_and_is_shown_once(self):
        row = self.row("dev", source="codex", cwd="/project")
        for pane in (als_pane, packaged_pane):
            clock = Mock(return_value=0)

            def keys():
                yield -1
                yield ord("u")
                clock.return_value = 1800
                yield -1
                yield ord("q")

            with (
                self.subTest(pane=pane.__name__),
                patch.object(saved, "write_save", side_effect=PermissionError("permission denied")) as write,
            ):
                frames = self.dashboard(pane, [row], {"dev": dict(harness_session_id="feed-id")}, keys(), clock=clock)
                self.assertEqual(write.call_count, 3)
                message = "Could not save chats: permission denied"
                self.assertEqual([message in frame for frame in frames], [True, True, False, False])


class SessionUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.codex = self.home / "custom-codex"
        env = patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.codex),
                                      "XDG_CONFIG_HOME": str(self.home / "config"),
                                      "XDG_STATE_HOME": str(self.home / "state")})
        env.start()
        self.addCleanup(env.stop)

    def rollout(self, sid, total, last, window):
        path = self.codex / "sessions" / "2026" / "12" / "01" / f"rollout-date-{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        info = dict(total_token_usage=dict(total_tokens=total), last_token_usage=dict(total_tokens=last),
                    model_context_window=window)
        with path.open("a") as stream:
            print(json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=info))), file=stream)
        return path

    def test_codex_home_latest_valid_event_and_percentage_bounds(self):
        record = dict(source="codex", harness_session_id="chat")
        self.assertEqual(session_usage(record), Usage())
        self.rollout("chat", 500, 5, 10)
        self.assertEqual(session_usage(record), Usage(500, 50))
        path = self.rollout("chat", 700, 20, 10)
        with path.open("ab") as stream:
            stream.write(b'{"type":"tool_output","text":"' + b"x" * 70000 + b'"}\n')
            stream.write(b'\xff\nnull\n{"type":"event_msg","payload":[]}\n')
        self.assertEqual(session_usage(record), Usage(700, 0))
        self.rollout("chat", 800, -1, 10)
        self.assertEqual(session_usage(record), Usage(800, 100))
        self.rollout("chat", 900, 5, 0)
        self.assertEqual(session_usage(record), Usage(900))

    def test_codex_uncached_leaves_out_cached_input_as_a_receipt_does(self):
        record = dict(source="codex", harness_session_id="fresh")
        path = self.codex / "sessions" / "2026" / "12" / "03" / "rollout-date-fresh.jsonl"
        path.parent.mkdir(parents=True)
        for total in (dict(total_tokens=1000, input_tokens=900, cached_input_tokens=800, output_tokens=100),
                      dict(total_tokens=1000, input_tokens=100, cached_input_tokens=800, output_tokens=100)):
            info = dict(total_token_usage=total, last_token_usage=dict(total_tokens=10), model_context_window=100)
            with path.open("a") as stream:
                print(json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=info))), file=stream)
            usage = session_usage(record)
        # The second event's cached share exceeds its input, so its fresh count is unknown.
        self.assertEqual(usage, Usage(1000, 90, None))
        path.write_text("")
        info = dict(total_token_usage=dict(total_tokens=1000, input_tokens=900, cached_input_tokens=800,
                                           output_tokens=100))
        path.write_text(json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=info))) + "\n")
        self.assertEqual(session_usage(record).uncached, 200)

    def test_refresh_reads_only_visible_agent_logs_and_reuses_unchanged_data(self):
        visible = self.rollout("visible", 1000, 50, 100)
        self.rollout("hidden", 1234, 10, 100)
        self.rollout("run", 2222, 40, 100)
        agents = [dict(key=sid, name=sid, status="idle", section="agents") for sid in ("visible", "hidden")]
        run = dict(key="run", name="run", status="worker", section="runs")
        pages = dict(agents=agents, runs=[run], alerts=[], failures=[])
        # Since stage 20 a run claims a visible row of its own under the Autometta
        # heading, rather than sharing a row budget interleaved with chats.
        rows = [agents[0], agents[1], run]
        records = {row["key"]: dict(source="codex", harness_session_id=row["key"]) for row in rows}
        screen = Mock()
        screen.getmaxyx.return_value = (4, 80)
        with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
            for _ in range(2):
                hits, _, _ = als_pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents")
                self.assertEqual(list(hits.values()), [0, 2])
            screen.getmaxyx.return_value = (5, 80)
            als_pane.draw(screen, [run], 0, records, "", "", {}, pages, "runs")
            self.assertEqual([call.args[0] for call in opened.call_args_list], [visible])

        # Either size or mtime alone must invalidate the cached figures.
        stamp = visible.stat().st_mtime_ns
        self.rollout("visible", 2000, 0, 100)
        os.utime(visible, ns=(stamp, stamp))
        self.assertEqual(session_usage(records["visible"]), Usage(2000, 100))
        visible.write_bytes(visible.read_bytes().replace(b"2000", b"3000"))
        os.utime(visible, ns=(stamp, stamp + 2_000_000_000))
        self.assertEqual(session_usage(records["visible"]), Usage(3000, 100))

    def test_claude_distinct_messages_and_session_specific_feed(self):
        project = self.home / ".claude" / "projects" / "example"
        project.mkdir(parents=True)
        transcript = project / "one.jsonl"
        usage = dict(input_tokens=10, cache_creation_input_tokens=100, cache_read_input_tokens=200,
                     output_tokens=3)
        with transcript.open("w") as stream:
            for mid in ("m1", "m2", "m1"):
                print(json.dumps(dict(type="assistant", message=dict(id=mid, usage=usage))), file=stream)
            print('{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":"unknown"}}}', file=stream)
        one = dict(source="cc", harness_session_id="one")
        # Uncached counts fresh input and cache writes, as an Autometta receipt does.
        self.assertEqual(session_usage(one), Usage(626, None, 226))
        self.assertFalse((self.home / "state").exists())
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=str(root / "src"))
        for launcher, sid in (([str(root / "cat-herdr")], "one"), (["-m", "cat_herdr"], "two")):
            for payload in ("", "garbage", "[]", '{"context_window":[]}',
                            json.dumps(dict(session_id=sid, context_window=dict(remaining_percentage=61.4)))):
                result = subprocess.run([sys.executable, "-B", *launcher, "statusline", "claude"],
                                        input=payload, capture_output=True, text=True, cwd=self.home, env=env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            self.assertEqual(session_usage(dict(source="cc", harness_session_id=sid)).remaining, 61)
        self.assertEqual(session_usage(one), Usage(626, 61, 226))
        self.assertEqual(session_usage(dict(source="cc", harness_session_id="other")), Usage())

    def test_claude_model_observations_replace_effort_and_keep_context_private(self):
        def feed(display_name, effort, sid="one", **fields):
            event = dict(session_id=sid, model=dict(display_name=display_name), effort=dict(level=effort),
                         transcript_path="/fixture/private", **fields)
            with patch("sys.stdin", new=io.StringIO(json.dumps(event))):
                native.statusline_claude()

        one = dict(source="cc", harness_session_id="one")
        two = dict(source="cc", harness_session_id="two")
        self.assertEqual(session_model(one), "")
        feed("Claude Sonnet 5.5", "low", sid="two", context_window=dict(remaining_percentage=51))
        for level, tag in (("minimal", "min"), ("low", "L"), ("medium", "M"),
                           ("high", "H"), ("xhigh", "xH"), ("max", "max")):
            feed("Claude Opus 5.5", level)
            self.assertEqual(session_model(one), f"Opus 5.5 {tag}")
        for invalid in (None, [], "\x1b[0mBad", "Model\nUntrusted", "a" * 81, "   "):
            feed(invalid, "medium", context_window=dict(remaining_percentage=61))
            self.assertEqual(session_model(one), "Opus 5.5 max")
        for unsupported in (None, ["high"], "turbo"):
            feed("Claude Opus 5.5", unsupported)
            self.assertEqual(session_model(one), "Opus 5.5")
        self.assertEqual(session_model(two), "Sonnet 5.5 L")
        self.assertEqual(session_model(dict(two, source="opencode")), "")
        self.assertEqual(session_usage(one).remaining, 61)
        self.assertEqual(session_usage(two).remaining, 51)
        path = native.db_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT * FROM claude_models ORDER BY sid").fetchall(),
                             [("one", "Claude Opus 5.5", None), ("two", "Claude Sonnet 5.5", "low")])
        self.assertNotIn(b"/fixture/private", path.read_bytes())

    def test_claude_transcript_model_and_turn_effort_follow_complete_main_chat_messages(self):
        project = self.home / ".claude/projects/example"
        project.mkdir(parents=True)
        path = project / "one.jsonl"
        record = dict(source="cc", harness_session_id="one")

        def assistant(model, **fields):
            return json.dumps(dict(type="assistant", message=dict(model=model), **fields))

        path.write_text(assistant("claude-fable-5-2", sessionId="one", effort="medium", perTurnEffort="xhigh") + "\n")
        self.assertEqual(session_model(record), "Fable 5.2 xH")
        self.assertEqual(session_model(dict(record, harness_session_id="other")), "")
        with path.open("a") as stream:
            for fields in (dict(isSidechain=True), dict(isApiErrorMessage=True), dict(sessionId="other")):
                print(assistant("claude-haiku-4-5", **fields), file=stream)
            print(assistant("<synthetic>"), file=stream)
            print(assistant("claude-opus-5-5\x1b[0m"), file=stream)
            stream.write(assistant("claude-sonnet-5-5", effort="medium"))
        self.assertEqual(session_model(record), "Fable 5.2 xH")
        with path.open("a") as stream:
            stream.write("\n")
        self.assertEqual(session_model(record), "Sonnet 5.5 M")
        with path.open("a") as stream:
            print(assistant("claude-opus-4-5-20251101"), file=stream)
        self.assertEqual(session_model(record), "Opus 4.5")
        payload = dict(session_id="one", model=dict(display_name="Claude Opus 5.5"), effort=dict(level="high"))
        with patch("sys.stdin", new=io.StringIO(json.dumps(payload))):
            native.statusline_claude()
        self.assertEqual(session_model(record), "Opus 5.5 H")

    def test_claude_model_and_effort_without_statusline_render_in_both_dashboards(self):
        project = self.home / ".claude/projects/example"
        project.mkdir(parents=True)
        rows = chat_rows(3, ())
        records = {}
        for row, family, effort in zip(rows, ("fable-5-2", "opus-5-5", "sonnet-5-5"), ("xhigh", "high", "medium")):
            key = row["key"]
            records[key] = dict(source="cc", harness_session_id=key)
            event = dict(type="assistant", message=dict(model="claude-" + family), effort=effort)
            (project / f"{key}.jsonl").write_text(json.dumps(event) + "\n")
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in PANES:
            frame = list_frame(pane, rows, 0, pages, (30, 158), records=records)
            for i, expected in enumerate(("Fable 5.2 xH", "Opus 5.5 H", "Sonnet 5.5 M")):
                self.assertIn(expected, frame["lines"][i + 1])

    def test_open_agents_dashboard_picks_up_complete_turns_and_keeps_sessions_separate(self):
        def turn(**payload):
            return json.dumps(dict(type="turn_context", payload=payload))

        other = self.rollout("other", 42000, 5, 100)
        with other.open("a") as stream:
            print(turn(model="gpt-6.2-sol", effort="medium"), file=stream)
        names = ("switch", "other")
        rows = [dict(key=name, name=name, status="idle", tmux=dict(session=name)) for name in names]
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=12, seconds=30)).isoformat()
        records = {name: dict(source="codex", harness_session_id=name, last_activity=stamp) for name in names}
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                path = other.with_name("rollout-date-switch.jsonl")
                path.write_text(turn(model="gpt-6.1-sol", effort="max") + "\n" +
                                json.dumps(dict(type="response_item", payload=dict(text="a" * 70000))) + "\n")
                complete = turn(model="gpt-6.2-astra", effort="high")
                additions = ("", complete, "\n", turn(model="gpt-6.2-astra") + "\n", None)
                expected = ("GPT-6.1 Sol max", "GPT-6.1 Sol max", "GPT-6.1 Sol max", "GPT-6.2 Astra H", "GPT-6.2 Astra")
                steps = iter(zip(additions, expected))
                screen = Mock()
                screen.getmaxyx.return_value = (20, 100)

                def next_key():
                    append, model = next(steps)
                    frame = painted(screen, 100)
                    screen.addstr.reset_mock()
                    self.assertTrue(frame[0].startswith("AGENTS"))
                    self.assertIn(f"12m {model} idle", " ".join(frame[1].split()))
                    self.assertRegex(frame[2], r"12m\s+GPT-6\.2 Sol M\s+idle\s+42k 95%$")
                    if append is None:
                        return ord("q")
                    if append:
                        with path.open("a") as stream:
                            stream.write(append)
                    return -1

                screen.getch.side_effect = next_key
                with (
                    patch.object(curses, "curs_set"), patch.object(curses, "mousemask"),
                    patch.object(pane, "terminal_palette", return_value={}),
                    patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")),
                    patch.object(pane, "tmux_sessions", return_value=({}, set())),
                ):
                    pane.run(screen, pane.Settings(autometta=False))
                self.assertEqual(screen.getch.call_count, len(additions))

    def test_unattached_detail_follows_only_the_latest_conversation_turn(self):
        for source in ("cc", "codex"):
            if source == "cc":
                path = self.home / ".claude/projects/project/chat.jsonl"
            else:
                path = self.codex / "sessions/date/rollout-date-chat.jsonl"
            path.parent.mkdir(parents=True)

            def append(role, content):
                if source == "cc":
                    entry = dict(type=role, message=dict(role=role, content=content))
                else:
                    entry = dict(type="response_item", payload=dict(type="message", role=role, content=content))
                with path.open("a") as stream:
                    print(json.dumps(entry), file=stream)

            def detail():
                row = dict(name="chat", status="idle", tmux=None)
                record = dict(source=source, harness_session_id="chat", last_tool="Activity fallback")
                lines = als_pane.selection_details(row, record, "agents", 40, 10, False, {}, Usage(500, 75))
                return "\n".join(line[0] for line in lines)

            with self.subTest(provider=source):
                self.assertIn("Activity fallback", detail())
                user_text = "text" if source == "cc" else "input_text"
                answer_text = "text" if source == "cc" else "output_text"
                append("user", [dict(type=user_text, text="old question")])
                append("assistant", [dict(type=answer_text, text="old reply")])
                append("user", [dict(type=user_text, text="latest prompt")])
                append("assistant", [dict(type="thinking", text="secret")])
                self.assertIn("You\n  latest prompt", detail())
                self.assertNotIn("old", detail())
                self.assertNotIn("secret", detail())
                append("assistant", [dict(type=answer_text, text="latest reply")])
                append("assistant", [dict(type="tool_use", text="tool call")])
                append("user", [dict(type="tool_result", content="tool output")])
                shown = detail()
                for expected in ("500 tok", "75% left", "latest prompt", "latest reply"):
                    self.assertIn(expected, shown)
                for excluded in ("old", "secret", "tool call", "tool output", "Activity fallback"):
                    self.assertNotIn(excluded, shown)
                append("user", [dict(type=user_text, text="next prompt")])
                self.assertIn("next prompt", detail())
                self.assertNotIn("latest reply", detail())

    def test_figures_fit_beside_status_and_remain_in_selected_detail(self):
        self.rollout("chat", 5_098_540, 16, 100)
        agent = dict(key="chat", name="reviewer", status="idle")
        pages = dict(agents=[agent], runs=[], alerts=[], failures=[])
        record = dict(source="codex", harness_session_id="chat")
        screen = Mock()
        for pane in (als_pane, packaged_pane):
            for width, name, fits in ((100, "reviewer", True), (64, "reviewer", True),
                                      (64, "x" * 52, False), (48, "reviewer", False), (34, "reviewer", False)):
                with self.subTest(renderer=pane.__name__, width=width, name=name):
                    agent["name"] = name
                    screen.getmaxyx.return_value = (18, width)

                    def render(data):
                        screen.addstr.reset_mock()
                        pane.draw(screen, [agent], 0, {"chat": data}, "", "", {}, pages, "agents")
                        return {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}

                    plain = render(dict(source="codex"))
                    shown = render(record)
                    row = {x: text for (y, x), text in shown.items() if y == 1}
                    expected = {x: text for (y, x), text in plain.items() if y == 1}
                    figure_x = width - 1 - len("5.1M 84%")
                    if fits:
                        expected[figure_x] = "5.1M 84%"
                    # A chat with a session ID can reopen in tmux, and its selected row says so
                    # after its status. Short of room the hint takes the figures' place, then the status's.
                    status_x = next(x for x, text in expected.items() if text == "idle")
                    hint_x = status_x + len("idle") + 2
                    if hint_x + len("↵ tmux") < (figure_x if fits else width - 1) - 1:
                        expected[hint_x] = "↵ tmux"
                    elif hint_x + len("↵ tmux") < width - 2:
                        expected.pop(figure_x, None)
                        expected[hint_x] = "↵ tmux"
                    elif status_x + len("↵ tmux") < width - 1:
                        expected.pop(figure_x, None)
                        expected[status_x] = "↵ tmux"
                    else:
                        # With no room left the hint covers the end of the row.
                        expected.pop(figure_x, None)
                        expected.pop(status_x)
                        expected[width - 1 - len("↵ tmux") - 1] = " ↵ tmux"
                    self.assertTrue({"↵ tmux", " ↵ tmux"} & set(row.values()))
                    self.assertEqual(row, expected)
                    self.assertIn("Codex · 5,098,540 tok · 84% left", shown.values())


class DashboardTests(unittest.TestCase):
    def test_flat_and_tree_paint_codex_children_under_parent_from_another_folder(self):
        parent = dict(key="host", name="Host chat", status="idle", tmux={"session": "host"})
        child = dict(key="child", name="Child chat", status="working", parent_key="host")
        sibling = dict(key="sibling", name="Next chat", status="idle", parent_key="host")
        loner = dict(key="loner", name="Lone chat", status="working")
        pages = dict(agents=[sibling, child, loner, parent], runs=[], alerts=[], failures=[])
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__), tempfile.TemporaryDirectory() as home:
                records = {row["key"]: {"project_path": str(Path(home) / folder)}
                           for row, folder in ((parent, "host-repo"), (child, "child-repo"),
                                               (sibling, "child-repo"), (loner, "other-repo"))}
                screen = Mock()
                screen.getmaxyx.return_value = (24, 100)
                frames = []
                keys = iter("tuq")

                def read_key():
                    frames.append(painted(screen, 100))
                    screen.addstr.reset_mock()
                    return ord(next(keys))

                screen.getch.side_effect = read_key
                with patch.dict(os.environ, {"XDG_STATE_HOME": home, "XDG_CONFIG_HOME": home}), \
                     patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                     patch.object(pane.curses, "has_colors", return_value=False), \
                     patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())):
                    pane.run(screen, pane.Settings(autometta=False))

                flat, tree, all_shown = frames
                for frame in frames:
                    y = next(y for y, line in frame.items() if "Host chat" in line)
                    self.assertIn("↳ Child chat", frame[y + 1])
                    self.assertIn("↳ Next chat", frame[y + 2])
                    self.assertEqual(frame[y].index("Host chat"), frame[y + 1].index("↳ "))
                for frame in (flat, tree):
                    self.assertIn("u:no tmux 1", footer_of(frame))
                    self.assertFalse(any("Lone chat" in line for line in frame.values()))
                for frame in (tree, all_shown):
                    heading = next(y for y, line in frame.items() if "host-repo · 3 chats (" in line)
                    self.assertIn("Host chat", frame[heading + 1])
                    self.assertFalse(any("child-repo" in line for line in frame.values()))
                self.assertTrue(any("Lone chat" in line for line in all_shown.values()))

    def test_child_and_grandchild_share_the_same_arrow_column(self):
        root = dict(key="root", name="Root chat", status="idle", tmux={"session": "root"})
        child = dict(key="child", name="Child chat", status="idle", parent_key="root")
        grandchild = dict(key="grandchild", name="Grandchild chat", status="working", parent_key="child")
        pages = dict(agents=[grandchild, child, root], runs=[], alerts=[], failures=[])
        records = {row["key"]: {} for row in (root, child, grandchild)}
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__), tempfile.TemporaryDirectory() as home:
                screen = Mock()
                screen.getmaxyx.return_value = (24, 100)
                frames = []

                def read_key():
                    frames.append(painted(screen, 100))
                    return ord("q")

                screen.getch.side_effect = read_key
                with patch.dict(os.environ, {"XDG_STATE_HOME": home, "XDG_CONFIG_HOME": home}), \
                     patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                     patch.object(pane.curses, "has_colors", return_value=False), \
                     patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())):
                    pane.run(screen, pane.Settings(autometta=False))

                frame = frames[0]
                y = next(y for y, line in frame.items() if "Root chat" in line)
                name_x = frame[y].index("Root chat")
                self.assertEqual(frame[y + 1][name_x:].split("Child chat")[0], "↳ ")
                self.assertEqual(frame[y + 2][name_x:].split("Grandchild chat")[0], "↳ ")

    def test_every_chat_on_a_parent_cycle_is_listed_top_level_once(self):
        pair = [dict(key="a", name="A", status="idle", parent_key="b", tmux={"session": "a"}),
                dict(key="b", name="B", status="working", parent_key="a", tmux={"session": "b"})]
        ring = [dict(key="c", name="C", status="idle", parent_key="e"),
                dict(key="d", name="D", status="idle", parent_key="c"),
                dict(key="e", name="E", status="idle", parent_key="d")]
        selfish = dict(key="f", name="F", status="idle", parent_key="f")
        leaf = dict(key="g", name="G", status="idle", parent_key="a")
        listed = packaged_pane.agent_list([*pair, *ring, selfish, leaf], True)
        keys = [row["key"] for row in listed]
        self.assertEqual(sorted(keys), list("abcdefg"))
        self.assertEqual({row["key"]: row["depth"] for row in listed},
                         dict(a=0, b=0, c=0, d=0, e=0, f=0, g=1))
        self.assertEqual(keys[keys.index("a") + 1], "g")
        self.assertEqual(als_pane.agent_list([*pair, *ring, selfish, leaf], True), listed)

    def test_child_of_managed_parent_follows_top_level_visibility(self):
        child = dict(key="child", name="Child chat", status="working", parent_key="managed")
        self.assertEqual(packaged_pane.agent_list([child], False), [])
        self.assertEqual(packaged_pane.agent_list([child], True), [dict(child, depth=0)])
        pane_child = dict(child, tmux={"session": "child"})
        self.assertEqual(packaged_pane.agent_list([pane_child], False), [dict(pane_child, depth=0)])

    def test_an_empty_agents_list_says_how_to_fill_it(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(pane=pane.__name__):
                with patch.object(pane.shutil, "which", return_value="/usr/bin/tmux"):
                    self.assertIn("start claude or codex", pane.no_agents_hint())
                with patch.object(pane.shutil, "which", return_value=None):
                    self.assertIn("tmux not found", pane.no_agents_hint())

    def test_visible_agents_and_runs_share_status_column_after_resize(self):
        # The two wide characters and one combining mark occupy five cells with "e".
        long_name = "a" * 27 + "東京e\u0301"
        agents = [dict(key=name, name=name, status=status) for name, status in
                  (("rex", "idle"), ("promo-agent", "working"), (long_name, "waiting_input"))]
        run = dict(key="run", name="build", status="verifier")
        rows = agents + [run]
        pages = dict(agents=agents, runs=[run], alerts=[], failures=[])
        screen = Mock()
        for width, selected, column in ((80, 0, 53), (34, 2, 26), (80, 3, 53)):
            with self.subTest(width=width, selected=selected):
                screen.getmaxyx.return_value = (20, width)
                screen.addstr.reset_mock()
                hits, _, _ = als_pane.draw(screen, rows, selected, {}, "", "", {}, pages, "agents")
                writes = {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}
                self.assertEqual([writes[y, column] for y in hits], ["idle", "working", "reply", "verify"])
                long_y = next(y for y, index in hits.items() if index == 2)
                if width == 34:
                    self.assertEqual(writes[long_y, 4], "aaaaaaaaaa…京e\u0301 (3)")
                    self.assertIn(long_name, [text for (_, x), text in writes.items() if x == 0])
                else:
                    self.assertEqual(writes[long_y, 4], long_name + (" (3) 1" if selected else " (3) 2"))

    def test_hidden_counts_mark_each_sections_cut_edges(self):
        groups = [(None, 3), ("Autometta", 6)]
        self.assertEqual(als_pane.hidden_counts(groups, [0, 1, 2, "Autometta", 3, 4]), {4: {"↓": 4}})
        self.assertEqual(als_pane.hidden_counts(groups, [1, "Autometta", 5, 6]),
                         {1: {"↑": 1, "↓": 1}, 5: {"↑": 2}, 6: {"↓": 2}})
        self.assertEqual(als_pane.hidden_counts(groups, [0, 1, 2, "Autometta", *range(3, 9)]), {})

    def test_cut_off_list_counts_the_rest_in_a_divided_field_on_an_undimmed_row(self):
        agents = [dict(key=f"a{n}", name=f"chat-{n}", status="idle") for n in range(12)]
        pages = dict(agents=agents, runs=[], alerts=[], failures=[])
        screen = Mock()
        screen.getmaxyx.return_value = (10, 60)
        hits, _, _ = als_pane.draw(screen, agents, 0, {}, "", "", {}, pages, "agents")
        last_y = max(hits)
        writes = {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}
        hidden = len(agents) - 1 - hits[last_y]
        tag = f"│ ↓ {hidden} more"
        self.assertGreater(hidden, 0)
        self.assertEqual(writes[last_y, 59 - len(tag)], tag)
        marker = next(call.args for call in screen.addstr.call_args_list if call.args[:2] == (last_y, 59 - len(tag)))
        self.assertTrue(marker[3] & curses.A_BOLD)
        self.assertFalse(marker[3] & curses.A_DIM)
        name = next(call.args for call in screen.addstr.call_args_list if call.args[:2] == (last_y, 4))
        self.assertFalse(name[3] & curses.A_DIM)
        first = next(call.args for call in screen.addstr.call_args_list if call.args[:2] == (min(hits), 4))
        self.assertFalse(first[3] & curses.A_DIM)

    def test_list_jump_follows_vim(self):
        jump = als_pane.list_jump
        shown = {4, 5, 6, 7, 8}
        for key, count, expected in ((ord("g"), 0, 0), (ord("G"), 0, 19), (ord("G"), 5, 4),
                                     (ord("G"), 99, 19), (ord("H"), 0, 4), (ord("M"), 0, 6),
                                     (ord("L"), 0, 8), (4, 0, 8), (21, 0, 4),
                                     (curses.KEY_NPAGE, 0, 11), (curses.KEY_PPAGE, 0, 1)):
            with self.subTest(key=key, count=count):
                self.assertEqual(jump(key, 6, shown, 20, count), expected)
        self.assertEqual(jump(curses.KEY_PPAGE, 2, shown, 20), 0)

    def test_finished_run_state_times_and_note(self):
        done = dict(status="completed", started_at="2026-12-03T23:46:00Z", completed_at="2026-12-04T10:00:00Z")
        late = dict(status="completed", started_at="2026-12-04T12:00:00Z",
                    integration=dict(state="merged", recorded_at="2026-12-04T14:58:00Z"))
        self.assertEqual(als_runs.finished_state([done, late]), "done")
        self.assertEqual(als_runs.finished_state([done, dict(status="verifier_failed")]), "failed")
        self.assertEqual(als_runs.finished_state([done, dict(status="pending")]), "halted")
        self.assertEqual(als_runs.finished_state([done, dict(status="completed", integration=dict(state="awaiting"))]),
                         "halted")
        started, finished = als_runs.run_times([done, late, dict(status="pending")])
        self.assertEqual((started.isoformat(), finished.isoformat()),
                         ("2026-12-03T23:46:00+00:00", "2026-12-04T14:58:00+00:00"))
        self.assertEqual(als_pane.run_span(started, finished), "15h12m")
        self.assertEqual(als_pane.run_span(started, started + timedelta(days=2, hours=3)), "2d3h")
        self.assertEqual(als_pane.run_span(started, started + timedelta(minutes=9)), "9m")
        self.assertEqual(als_pane.run_span(None, finished), "")
        record = dict(done=11, total=11, started=started, finished=finished)
        full = als_pane.finished_note(record, 40)
        self.assertTrue(full.startswith("11 of 11  ") and full.endswith("15h12m"))
        self.assertEqual(als_pane.finished_note(record, 12), "11 of 11")
        self.assertEqual(als_pane.finished_note(record, 4), "")

    def test_runs_with_only_history_are_reachable_from_empty_agents(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__), patch.object(pane, "controller_home", return_value=Path("/nonexistent-fixture")):
                frames, _, _ = replay_runs(pane, [ord("r"), ord("r"), ord("q")], history_only=True)
                main, runs, back = frames
                self.assertFalse(any("Finished" in line for line in main.values()))
                self.assertIn("r:runs", main[0])
                self.assertTrue(runs[0].startswith("RUNS 0 · 2 finished"))
                self.assertTrue(any("archive" in line and "halted" in line for line in runs.values()))
                self.assertEqual(back, main)

    def test_runs_page_shows_finished_run_fields_and_actions(self):
        live = dict(key="live", name="promo-flow · 91", status="worker", section="runs")
        moment = datetime.now(timezone.utc) - timedelta(hours=1)
        old = dict(key="old", name="batch · run-1", status="run_done", section="finished", repo="/r/batch")
        records = dict(old=dict(repo="/r/batch", run_id="run-1", state="done", done=3, total=3,
                                started=moment - timedelta(minutes=75), finished=moment, figures=(1000, 50)))
        pages = dict(agents=[], runs=[live], finished=[old], alerts=[], failures=[])
        for pane in (als_pane, packaged_pane):
            for selected in (0, 1):
                with self.subTest(module=pane.__name__, selected=selected):
                    screen = Mock()
                    screen.getmaxyx.return_value = (20, 108)
                    hits, _, _ = pane.draw(screen, [live, old], selected, records, "", "", {}, pages, "runs")
                    frame = painted(screen, 108)
                    old_y = next(y for y, i in hits.items() if i == 1)
                    head_y = next(y for y, line in frame.items() if line.startswith("─ Finished ─"))
                    self.assertLess(next(y for y, i in hits.items() if i == 0), head_y)
                    self.assertLess(head_y, old_y)
                    fields = frame[old_y].split()
                    clock = pane.run_clock(moment)
                    note = ["3", "of", "3", *clock.split(), "1h15m"]
                    hint = ["↵", "cards"] if selected else []
                    self.assertEqual(fields, [*(["›"] if selected else []), "✓", "batch", "(2)", *([] if selected else ["1"]), "done", *note, *hint,
                                              "50%", "1k"])
                    self.assertTrue(frame[0].startswith("RUNS 1 · 1 finished"))
                    if selected:
                        self.assertIn("run-1 · batch", frame.values())
                        self.assertIn("↵ cards", footer_of(frame))
                        self.assertNotIn("dash", footer_of(frame))

    def test_a_narrow_finished_row_drops_length_then_finish_time_then_cards_done(self):
        live = dict(key="live", name="promo-flow · 91", status="worker", section="runs")
        moment = datetime.now(timezone.utc) - timedelta(hours=1)
        old = dict(key="old", name="batch · run-1", status="run_failed", section="finished")
        records = dict(old=dict(repo="/r/batch", run_id="run-1", state="failed", done=2, total=3,
                                started=moment - timedelta(minutes=75), finished=moment, figures=(1000, 50)))
        pages = dict(agents=[], runs=[live], finished=[old], alerts=[], failures=[])
        clock = als_pane.run_clock(moment)
        figures = "50% 1k"
        # While the figures fit, the note beside them loses its length, then its finish time,
        # then its cards done. Once they no longer fit, the cards done take the room they leave.
        steps = [(f"2 of 3 {clock} 1h15m", True), (f"2 of 3 {clock}", True), ("2 of 3", True), ("", True),
                 ("2 of 3", False), ("", False)]
        for pane in (als_pane, packaged_pane):
            for page in ("agents", "runs"):
                reached = []
                for width in range(110, 39, -1):
                    screen = Mock()
                    screen.getmaxyx.return_value = (20, width)
                    hits, _, _ = pane.draw(screen, [live, old], 0, records, "", "", {}, pages, page)
                    line = painted(screen, width)[next(y for y, i in hits.items() if i == 1)]
                    self.assertTrue(line.startswith("  ✗ batch (2) 1 "), line)
                    rest = " ".join(line.split()[4:])
                    self.assertTrue(rest.startswith("failed"), line)
                    step = (rest[len("failed"):].removesuffix(figures).strip(), rest.endswith(figures))
                    if not reached or reached[-1] != step:
                        reached.append(step)
                with self.subTest(module=pane.__name__, page=page):
                    self.assertEqual(reached, steps)

    def test_agent_age_boundaries(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for delta, expected in (
            (timedelta(minutes=-1), "<1m"), (timedelta(seconds=59), "<1m"),
            (timedelta(minutes=1), "1m"), (timedelta(minutes=59), "59m"),
            (timedelta(hours=1), "1h0m"), (timedelta(hours=23, minutes=59), "23h59m"),
            (timedelta(days=1), "1d0h"), (timedelta(days=99, hours=23), "99d23h"),
            (timedelta(days=100, hours=9), "100d9h"), (timedelta(days=100, hours=10), "100d"),
            (timedelta(days=999, hours=23), "999d"), (timedelta(days=1000), "1000d+"),
        ):
            with self.subTest(delta=delta):
                self.assertEqual(als_pane.list_age((now - delta).isoformat(), now), expected)

    def test_agent_age_column_tracks_visible_records_and_resize(self):
        agents = [dict(key=i, name=str(i), status="idle") for i in range(3)]
        pages = dict(agents=agents, runs=[], alerts=[], failures=[])
        records = {0: {"last_activity": ["invalid"]}, 2: {"last_activity": "2000-01-01T00:00:00Z"}}
        screen = Mock()

        def displayed_ages(height, width):
            screen.getmaxyx.return_value = (height, width)
            screen.addstr.reset_mock()
            hits, _, _ = als_pane.draw(screen, agents, 0, records, "", "", {}, pages, "agents")
            writes = (call.args for call in screen.addstr.call_args_list)
            return [text for y, _, text, _ in writes if y in hits and text.strip() in {"—", "1000d+", "<1m"}]

        self.assertEqual(displayed_ages(3, 80), [])
        self.assertEqual(displayed_ages(12, 48), ["     —", "     —", "1000d+"])
        self.assertEqual(displayed_ages(12, 47), [])
        records[2]["last_activity"] = "2099-01-01T00:00:00Z"
        self.assertEqual(displayed_ages(12, 80), ["     —", "     —", "   <1m"])
        records[2]["last_activity"] = "malformed"
        self.assertEqual(displayed_ages(12, 80), [])

    def test_hidden_agent_and_failure_message_do_not_move_status(self):
        agents = [dict(key="short", name="short", status="working"),
                  dict(key="long", name="x" * 100, status="idle")]
        failure = dict(key="failure", kind="failed", repo="y" * 100)
        pages = dict(agents=agents, runs=[], failures=[failure], alerts=[])
        screen = Mock()
        screen.getmaxyx.return_value = (5, 80)
        hits, _, _ = als_pane.draw(screen, agents + [failure], 0, {}, "", "", {}, pages, "agents")
        writes = {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}
        self.assertEqual(list(hits.values()), [0, 2])
        self.assertEqual(writes[1, 49], "working")

    def test_narrow_selected_name_keeps_its_ends_and_wraps_in_detail(self):
        name = "principle-agent-東京-validation-e\u0301-verifier 28-11"
        agent = dict(key="agent", name=name, status="working")
        pages = dict(agents=[agent], runs=[], alerts=[], failures=[])
        screen = Mock()
        screen.getmaxyx.return_value = (18, 34)
        hits, _, _ = als_pane.draw(screen, [agent], 0, {"agent": {"source": "codex"}},
                                   "", "", {}, pages, "agents")
        writes = {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}
        self.assertEqual(hits, {1: 0})
        self.assertEqual(writes[1, 26], "working")
        self.assertEqual(writes[1, 4], "principle-…-11 (1)")
        separator = next(y for (y, x), text in writes.items() if text == "─" * 34)
        self.assertEqual(writes[separator + 1, 0] + writes[separator + 2, 0], name)

    def test_run_brief_uses_card_objective_then_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "81-planet.md"
            self.assertEqual(als_runs.card_brief(card), "")
            card.write_text("# Stage card 81-planet: Satellites\n\n## Metadata\nWorker: example\n")
            self.assertEqual(als_runs.card_brief(card), "Satellites")
            with card.open("a") as stream:
                stream.write("\n## Objective\n\nAdd satellites to the `/topics` map.\n"
                             "Show the count.\n\n## Inputs\nDo not include this section.\n")
            self.assertEqual(als_runs.card_brief(card), "Add satellites to the /topics map. Show the count.")

    def test_run_cards_counts_unique_ids_and_rounds_halves_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            queue = repo / "state/state.yaml"
            queue.parent.mkdir(parents=True)
            queue.write_text(json.dumps({"stages": [
                dict(id="01-a", run_id="run-x", status="completed"),
                dict(id="02-b", run_id="run-x", status="completed", integration={"state": "awaiting"}),
                dict(id="03-c", run_id="run-x", status="pending"),
                dict(id="04-d", run_id="other-run", status="completed"),
            ]}))
            cards = als_runs.run_cards(repo, "run-x")
            self.assertEqual([c["id"] for c in cards], ["01-a", "02-b", "03-c"])
            self.assertEqual([als_runs.card_state(c) for c in cards], ["completed", "awaiting", "pending"])
            self.assertEqual(als_runs.card_progress(cards), (1, 3, 33))
            self.assertIsNone(als_runs.card_progress(als_runs.run_cards(repo, "")))
            self.assertEqual(als_runs.run_cards(repo, None), [])
            self.assertEqual(als_runs.run_cards(repo, "missing-run"), [])

    def test_run_cards_dedupes_repeated_stage_ids_keeping_queue_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            queue = repo / "state/state.yaml"
            queue.parent.mkdir(parents=True)
            queue.write_text(json.dumps({"stages": [
                dict(id="01-a", run_id="run-x", status="pending"),
                dict(id="02-b", run_id="run-x", status="in_progress"),
                dict(id="01-a", run_id="run-x", status="completed"),
            ]}))
            cards = als_runs.run_cards(repo, "run-x")
            self.assertEqual([c["id"] for c in cards], ["01-a", "02-b"])
            self.assertEqual(als_runs.card_state(cards[0]), "completed")
            self.assertEqual(als_runs.card_progress(cards), (1, 2, 50))

    def test_run_figures_cover_a_stage_or_the_whole_run(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / "state").mkdir()
                (repo / "state/state.yaml").write_text(json.dumps({"stages": [
                    dict(id="01-a", run_id="run-x", status="completed", worker="m", verifier="m"),
                    dict(id="02-b", run_id="run-x", status="pending", worker="m", verifier="m"),
                ]}))
                self.assertEqual(runs.run_figures(repo, "run-x"), (None, None))

                def receipt(stage, role, uncached, total, run_id="run-x"):
                    return dict(stage_id=stage, run_id=run_id, role=role, identity="m",
                                input_tokens=uncached, output_tokens=0, total_tokens=total)
                log = [receipt("00-old", "worker", 100, 900, "run-old"),
                       receipt("00-old", "verifier", 100, 900, "run-old"),
                       receipt("01-a", "worker", 120, 1000), receipt("01-a", "verifier", 30, 500)]
                (repo / "state/cost-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log))
                # Estimates are medians over the whole log: worker 110, verifier 65.
                self.assertEqual(runs.run_figures(repo, "run-x", "01-a"), (1500, 86))
                self.assertEqual(runs.run_figures(repo, "run-x", "02-b"), (None, None))
                self.assertEqual(runs.run_figures(repo, "run-x"), (1500, 43))

    def test_stage_models_give_each_seat_its_own_share_of_its_estimate(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / "state").mkdir()
                (repo / "state/state.yaml").write_text(json.dumps({"stages": [
                    dict(id="01-a", run_id="run-x", status="completed", worker="W <w@local>",
                         verifier="Claude Opus 5.5 <v@local>"),
                    dict(id="02-b", run_id="run-x", status="in_progress", worker="W <w@local>",
                         verifier="Claude Opus 5.5 <v@local>"),
                ]}))

                def receipt(stage, role, identity, uncached):
                    return dict(stage_id=stage, run_id="run-x", role=role, identity=identity,
                                input_tokens=uncached, output_tokens=0, total_tokens=uncached * 10)
                log = [receipt("01-a", "worker", "W <w@local>", 100),
                       receipt("01-a", "verifier", "Claude Opus 5.5 <v@local>", 40),
                       receipt("02-b", "worker", "W <w@local>", 150)]
                (repo / "state/cost-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log))
                # Worker estimate is the median 125; verifier 40. The verifier at work has no receipt yet.
                self.assertEqual(runs.stage_models(repo, "run-x", "02-b", "verifier"),
                                 [("worker", "W", 120, False), ("verifier", "Opus 5.5", None, True)])
                self.assertEqual(runs.stage_models(repo, "run-x", "02-b", "verifier", live_spent=30),
                                 [("worker", "W", 120, False), ("verifier", "Opus 5.5", 75, True)])
                # A fixer sits in the worker seat and adds its live spend to the worker's receipts.
                self.assertEqual(runs.stage_models(repo, "run-x", "02-b", "fixer", live_spent=100)[0],
                                 ("worker", "W", 200, True))
                # A waiting run names its next card's models with neither active.
                self.assertEqual([seat[3] for seat in runs.stage_models(repo, "run-x", "", "waiting")],
                                 [False, False])
                self.assertEqual(runs.stage_models(repo, "run-x", "09-gone", "worker"), [])

    def test_leaving_tmux_repaints_at_once_and_keeps_its_exit_line_off_screen(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane), \
                 patch.object(pane.curses, "def_prog_mode"), patch.object(pane.curses, "endwin"), \
                 patch.object(pane.curses, "reset_prog_mode") as resume, \
                 patch.object(pane.curses, "doupdate") as repaint, \
                 patch.object(pane.subprocess, "run", return_value=Mock(returncode=0)) as run:
                repaint.side_effect = lambda: self.assertTrue(resume.called)
                self.assertEqual(pane.attach_here(["tmux"], "work"), "")
                run.assert_called_once_with(["tmux", "attach-session", "-t", "work"],
                                            stdout=pane.subprocess.DEVNULL)
                repaint.assert_called_once_with()
                # Without a live screen the repaint is skipped, not raised.
                repaint.side_effect = pane.curses.error("no screen")
                self.assertEqual(pane.run_in_terminal(["vim"]), 0)

    def test_the_selected_row_says_what_enter_does(self):
        chat = dict(key="chat", name="chat", status="idle", section="agents", tmux={"session": "s"})
        run = dict(key="run", name="flow · 02", status="worker", section="runs")
        card = dict(key=("card", "c"), id="02-b", state="pending", total=None, percent=None, attempts=0,
                    section="cards", target=("/r", "run-x", "flow · 02"), name="02-b")
        records = {"chat": dict(source="codex"), "run": dict(repo="/r", run_id="run-x")}
        for pane in (als_pane, packaged_pane):
            for pages, rows, selected, hint in (
                    (dict(agents=[chat], runs=[run], alerts=[], failures=[]), [chat, run], 0, "↵ jump"),
                    (dict(agents=[chat], runs=[run], alerts=[], failures=[]), [chat, run], 1, "↵ cards"),
                    (dict(agents=[], runs=[run], alerts=[], failures=[], tree=[card]), [run, card], 0, "↵ fold"),
                    (dict(agents=[], runs=[run], alerts=[], failures=[], tree=[card]), [run, card], 1, "↵ open")):
                for width, viewer in ((80, None), (120, None), (140, "vim")):
                    with self.subTest(module=pane, hint=hint, width=width), patch.object(pane, "card_viewer", return_value=viewer):
                        screen = Mock()
                        screen.getmaxyx.return_value = (14, width)
                        hits, _, _ = pane.draw(screen, rows, selected, records, "", "", {}, pages, "agents")
                        row_y = next(y for y, i in hits.items() if i == selected)
                        on_row = [call.args[2] for call in screen.addstr.call_args_list if call.args[0] == row_y]
                        if hint == "↵ open" and width >= 120:
                            self.assertIn("↵ open card", on_row)
                            self.assertIn("← fold run", on_row)
                            self.assertEqual("v vim" in on_row, bool(viewer))
                        else:
                            self.assertIn(hint, on_row)
                        others = [call.args[2] for call in screen.addstr.call_args_list
                                  if call.args[0] != row_y and call.args[0] != 13]
                        self.assertFalse([text for text in others if text.startswith("↵")], others)

    def test_chat_resize_preserves_wide_cell_names_and_restores_observations(self):
        names = ("研究-status-line-cards-cxa", "short-other", "no-model", "lapsed")
        rows = [dict(key=i, name=name, status="waiting_input", tmux={"session": name}, listening=i != 3)
                for i, name in enumerate(names)]
        labels = ("GPT-6.2 Sol", "Experimental Beta Engine", "", "")
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=3, seconds=10)).isoformat()
        records = {i: dict(source="codex", last_activity=stamp, model=model) for i, model in enumerate(labels)}
        pages = dict(agents=rows, runs=[], finished=[], alerts=[], failures=[])
        for pane in PANES:
            screen = Mock()
            wide = None
            with patch.object(packaged_pane, "session_model", side_effect=lambda record: record["model"]), \
                 patch.object(pane, "session_usage", return_value=Usage(46700000, 61, 3000)):
                for width in (140, 69, 140):
                    screen.getmaxyx.return_value = (20, width)
                    screen.addstr.reset_mock()
                    hits, _, _ = pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents")
                    writes = [call.args for call in screen.addstr.call_args_list]
                    by_row = {index: {text: x for y, x, text, *_ in writes if y == line}
                              for line, index in hits.items()}
                    # The selected row may give its status to the Enter hint; the others keep one column.
                    self.assertEqual(len({row["reply"] for index, row in by_row.items() if index}), 1)
                    picked = by_row[0]
                    self.assertIn("›", picked)
                    numbered = names[0] + " (1)"
                    self.assertLessEqual(picked[numbered] + sum(map(pane.cell_width, numbered)), picked["3m"])
                    self.assertIn("not listening", by_row[3])
                    if width == 69:
                        self.assertTrue({"Sol", "GPT-6.2 Sol"} & picked.keys(), picked)
                        self.assertIn("↵ jump", picked)
                        self.assertNotIn("46.7M 61%", picked)
                        self.assertIn("46.7M 61%", by_row[1])
                        self.assertTrue(all("Experimental" not in text for text in by_row[1]))
                        values = [call.args[2] for call in screen.addstr.call_args_list]
                        self.assertTrue(any(str(value).endswith("GPT-6.2 Sol 46,700,000 tok · 61% left 3,000 uncached tok")
                                            for value in values), values)
                    else:
                        self.assertIn(labels[0], picked)
                        self.assertIn(labels[1], by_row[1])
                        self.assertIn("46.7M 61%", by_row[2])
                        self.assertEqual(wide or by_row, by_row)
                        wide = by_row

    def test_unobserved_chat_recovers_context_when_the_shared_status_column_moves(self):
        names = ("研究-status-line-cards-cxa", "cat-orch-cl")
        rows = [dict(key=i, name=name, status="waiting_input") for i, name in enumerate(names)]
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        records = {i: dict(source="codex", last_activity=stamp, model=model)
                   for i, model in enumerate(("GPT-6.2 Sol", ""))}
        for pane in PANES:
            with self.subTest(module=pane.__name__), \
                 patch.object(packaged_pane, "session_model", side_effect=lambda record: record["model"]), \
                 patch.object(pane, "session_usage", return_value=pane.Usage(46700000, 61)):
                screen = Mock()
                screen.getmaxyx.return_value = (17, 64)
                pages = dict(agents=rows, runs=[], failures=[], alerts=[])
                hits, _, _ = pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents")
                lines = painted(screen, 64)
                line = next(lines[y] for y, i in hits.items() if i == 1)
                self.assertIn("cat-orch-cl", line)
                self.assertIn("61%", line)
                self.assertNotIn("Sol", line)

    def test_run_row_compacts_both_models_before_falling_back_to_the_active_seat(self):
        run = dict(key="run", name="flow · 02", status="verifier", section="runs")
        pages = dict(agents=[], runs=[run], alerts=[], failures=[])
        records = {"run": dict(models=[("worker", "GPT-6.2 Astra", 120, False),
                                       ("verifier", "Opus 5.5", 40, True)],
                               figures=(8400000, 72))}
        blue = object()
        wide = ("GPT-6.2 Astra", "Opus 5.5 40%")
        for pane in PANES:
            screen = Mock()
            first = None
            for width, shown in ((80, wide), (64, wide), (52, ("Astra", "Opus 40%")),
                                 (42, ("Astra", "Opus")), (40, ("Opus 40%",)), (80, wide)):
                with self.subTest(module=pane, width=width):
                    screen.getmaxyx.return_value = (12, width)
                    screen.addstr.reset_mock()
                    hits, _, _ = pane.draw(screen, [run], 0, records, "", "", {curses.COLOR_BLUE: blue},
                                           pages, "agents")
                    y = next(iter(hits))
                    writes = [call.args for call in screen.addstr.call_args_list if call.args[0] == y]
                    self.assertEqual(tuple(text for _, _, text, _ in writes if text in
                                           (*wide, "Astra", "Opus", "Opus 40%")), shown)
                    self.assertIn((shown[-1], blue), [(text, style) for _, _, text, style in writes])
                    self.assertTrue(all(x + sum(map(pane.cell_width, text)) <= width - 1
                                        for _, x, text, _ in writes))
                    frame = painted(screen, width)
                    self.assertTrue(frame[y].startswith("›"))
                    detail = " ".join(line for row, line in frame.items() if y < row < 11)
                    for value in ("GPT-6.2 Astra", "Opus 5.5", "40% of estimate", "8,400,000 tok", "72%"):
                        self.assertIn(value, detail)
                    if width == 80:
                        self.assertEqual(first or frame, frame)
                        first = frame

    def test_card_rows_and_stage_models_tag_each_model_with_its_card_effort(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / "state").mkdir()
                (repo / "state/state.yaml").write_text(json.dumps({"stages": [
                    dict(id=stage, run_id="run-x", status="pending", worker="GPT-6.2 Sol <w@local>",
                         verifier="Claude Opus 5.5 <v@local>") for stage in ("01-a", "02-b", "03-c")]}))
                (repo / "stage-cards").mkdir()
                (repo / "stage-cards/01-a.md").write_text(
                    "- **Worker effort:** xhigh\n- **Verifier effort:** low\n\n## Objective\n\nA.\n")
                (repo / "stage-cards/02-b.md").write_text(
                    "- **Worker effort:** medium\n- **Verifier effort:** <<low|medium|high>>\n")
                rows, _ = runs.run_card_rows(repo, "run-x")
                labels = {row["id"]: (row["worker"], row["verifier"]) for row in rows}
                self.assertEqual(labels["01-a"], ("GPT-6.2 Sol xH", "Opus 5.5 L"))
                # An unfilled template value or a card without the fields leaves the bare name.
                self.assertEqual(labels["02-b"], ("GPT-6.2 Sol M", "Opus 5.5"))
                self.assertEqual(labels["03-c"], ("GPT-6.2 Sol", "Opus 5.5"))
                self.assertEqual([seat[1] for seat in runs.stage_models(repo, "run-x", "01-a", "worker")],
                                 ["GPT-6.2 Sol xH", "Opus 5.5 L"])
                self.assertEqual([runs.seat_label("Claude Sonnet 5.5 <s@local>", tag) for tag in ("H", "max", None)],
                                 ["Sonnet 5.5 H", "Sonnet 5.5 max", "Sonnet 5.5"])

    def test_run_card_rows_finds_card_file_without_a_state_path(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                queue = repo / "state/state.yaml"
                queue.parent.mkdir(parents=True)
                queue.write_text(json.dumps({"stages": [
                    dict(id="01-a", run_id="run-x", status="pending", card="cards/custom.md"),
                    dict(id="02-b", run_id="run-x", status="pending"),
                    dict(id="03-c", run_id="run-x", status="pending"),
                    dict(id="04-d", run_id="run-x", status="pending"),
                ]}))
                (repo / "cards/custom.md").parent.mkdir(parents=True)
                (repo / "cards/custom.md").write_text("## Objective\n\nRecorded path objective.\n")
                (repo / "stage-cards").mkdir()
                (repo / "stage-cards/02-b.md").write_text("## Objective\n\nStage-cards objective.\n")
                (repo / "docs/stages").mkdir(parents=True)
                (repo / "docs/stages/03-c.md").write_text("## Objective\n\nDocs objective.\n")
                rows, _ = runs.run_card_rows(repo, "run-x")
                by_id = {row["id"]: row for row in rows}
                self.assertEqual(by_id["01-a"]["path"], "cards/custom.md")
                self.assertEqual(by_id["01-a"]["objective"], "Recorded path objective.")
                self.assertEqual(by_id["02-b"]["path"], "stage-cards/02-b.md")
                self.assertEqual(by_id["02-b"]["objective"], "Stage-cards objective.")
                self.assertEqual(by_id["03-c"]["path"], "docs/stages/03-c.md")
                self.assertEqual(by_id["03-c"]["objective"], "Docs objective.")
                self.assertIsNone(by_id["04-d"]["path"])
                self.assertEqual(by_id["04-d"]["objective"], "")

    def test_card_tree_builds_the_rows_under_a_live_or_finished_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            queue = repo / "state/state.yaml"
            queue.parent.mkdir(parents=True)
            queue.write_text(json.dumps({"stages": [
                dict(id="01-a", run_id="run-x", status="completed"),
                dict(id="02-b", run_id="run-x", status="in_progress"),
                dict(id="09-z", run_id="run-old", status="failed"),
            ]}))
            live = dict(key="live", name="demo · 02", status="verifier", section="runs", waiting=False)
            done = dict(key="done", name="demo · run-old", status="run_failed", section="finished")
            bare = dict(key="bare", name="bare", status="worker")
            pages = dict(agents=[], runs=[live], finished=[done], alerts=[], failures=[])
            records = dict(live=dict(repo=str(repo), run_id="run-x", stage="02-b"),
                           done=dict(repo=str(repo), run_id="run-old"))
            for pane in (als_pane, packaged_pane):
                with self.subTest(module=pane.__name__):
                    rows = pane.card_tree(pages, records, live)
                    self.assertEqual([(r["id"], r["state"], r["live"], r["section"]) for r in rows],
                                     [("01-a", "completed", None, "cards"), ("02-b", "in progress", "verifier", "cards")])
                    self.assertEqual({r["target"] for r in rows}, {(str(repo), "run-x", "demo · 02")})
                    self.assertEqual(rows[0]["key"], ("card", (str(repo), "run-x", "01-a")))
                    past = pane.card_tree(pages, records, done)
                    self.assertEqual([(r["id"], r["state"], r["live"]) for r in past], [("09-z", "failed", None)])
                    self.assertEqual(pane.card_tree(pages, records, bare), [])
                    # The same tree hangs under its run on either page, cards under the run that owns them.
                    trees = {(str(repo), "run-x"): rows, (str(repo), "run-old"): past}
                    self.assertEqual([r["key"] for r in pane.run_tree([live, done], records, trees, {})],
                                     ["live", *(r["key"] for r in rows), "done", *(r["key"] for r in past)])
                    self.assertEqual(pane.run_tree([live, done], records, {}, {}), [live, done])
                    self.assertFalse(hasattr(pane, "cards_page") or hasattr(pane, "draw_cards"))

    def test_tree_detail_pane_follows_the_selected_card_on_both_pages(self):
        run = dict(key="run", name="demo · 02", status="worker", section="runs")
        target = ("/r", "run-x", "demo · 02")
        cards = [dict(key=("card", "a"), id="02-done", state="completed", total=4242424, percent=None, attempts=1,
                      objective="Heron objective for this card.", section="cards", target=target, name="02-done"),
                 dict(key=("card", "b"), id="83-arc", state="pending", total=None, percent=None, attempts=0,
                      objective="Osprey objective for this card.", section="cards", target=target, name="83-arc")]
        pages = dict(agents=[], runs=[run], alerts=[], failures=[], tree=cards)
        records = {"run": dict(repo="/r", run_id="run-x")}
        rows = [run, *cards]
        for pane in (als_pane, packaged_pane):
            for page in ("agents", "runs"):
                with self.subTest(module=pane.__name__, page=page):
                    screen = Mock()
                    screen.getmaxyx.return_value = (24, 34)
                    hits, _, _ = pane.draw(screen, rows, 1, records, "", "", {}, pages, page)
                    detail = "\n".join(line for y, line in painted(screen, 34).items() if y > max(hits))
                    self.assertIn("02-done", detail)
                    self.assertIn("Heron", detail)
                    self.assertNotIn("Osprey", detail)
                    self.assertIn("estimate", detail.lower())
                    self.assertIn("attempt", detail.lower())

                    screen = Mock()
                    screen.getmaxyx.return_value = (24, 34)
                    hits, _, _ = pane.draw(screen, rows, 2, records, "", "", {}, pages, page)
                    frame = painted(screen, 34)
                    detail = "\n".join(line for y, line in frame.items() if y > max(hits))
                    self.assertIn("Osprey", detail)
                    self.assertNotIn("Heron", detail)
                    self.assertIn("83-arc", chosen(frame))
                    self.assertIn("↵ open card", footer_of(frame))

                    wide = list_frame(pane, rows, 2, pages, (24, 159), page=page, records=records)
                    self.assertIn("← fold run", wide["footer"])

                    short = Mock()
                    short.getmaxyx.return_value = (6, 34)
                    hits, _, _ = pane.draw(short, rows, 2, records, "", "", {}, pages, page)
                    self.assertNotIn("Osprey", "\n".join(painted(short, 34).values()))
                    self.assertIn(2, hits.values())

    def test_a_run_unfolds_its_cards_on_enter_or_a_click_on_both_pages(self):
        for pane in (als_pane, packaged_pane):
            down, left = pane.curses.KEY_DOWN, pane.curses.KEY_LEFT
            for page, opening in (("AGENTS", []), ("RUNS", [ord("r")])):
                with self.subTest(module=pane.__name__, page=page):
                    keys = [10, down, 10, ord("b"), ord("v"), left, " worker", "02-b", 10, ord("b"), ord("h"), 10, 10]
                    frames, viewer, launcher = replay_runs(pane, opening + keys)
                    frames = frames[len(opening):]
                    for i, frame in enumerate(frames):
                        self.assertEqual(frame[0].startswith(page), i not in (3, 9), frame[0])
                    self.assertRegex(chosen(frames[0]), r" project · 2 cards \(\d\) ")
                    self.assertIn("↵ cards", chosen(frames[0]))
                    self.assertIn("↵ cards", footer_of(frames[0]))
                    self.assertFalse(any("01-a" in line for line in frames[0].values()))
                    # Enter unfolds the cards in queue order and stays on the run.
                    unfolded = frames[1]
                    first, second = (next(y for y, line in unfolded.items() if card in line) for card in ("01-a", "02-b"))
                    run_y = next(y for y, line in unfolded.items() if line.startswith("›"))
                    self.assertLess(run_y, first)
                    self.assertLess(first, second)
                    self.assertIn("done", unfolded[first])
                    self.assertIn("worker", unfolded[second])
                    self.assertIn("↵ fold", chosen(unfolded))
                    self.assertIn("↵ fold", footer_of(unfolded))
                    # Down selects a card, Enter opens it, Back returns to it and v views it.
                    self.assertIn("01-a", chosen(frames[2]))
                    self.assertIn("↵ open card", footer_of(frames[2]))
                    self.assertIn("Objective of 01-a.", frames[2].values())
                    self.assertIn("Full card body.", frames[3].values())
                    self.assertIn("01-a", chosen(frames[4]))
                    viewer.assert_called_once_with(Path("/project/cards/01-a.md"))
                    # Left folds the cards onto their run.
                    self.assertRegex(chosen(frames[6]), r" project · 2 cards \(\d\) ")
                    self.assertFalse(any("01-a" in line for line in frames[6].values()))
                    # A click on the run unfolds it; a click on a card only selects it.
                    self.assertRegex(chosen(frames[7]), r" project · 2 cards \(\d\) ")
                    self.assertTrue(any("01-a" in line for line in frames[7].values()))
                    self.assertIn("02-b", chosen(frames[8]))
                    self.assertNotIn("Full card body.", frames[8].values())
                    self.assertIn("Full card body.", frames[9].values())
                    self.assertIn("02-b", chosen(frames[10]))
                    # h folds from a card; Enter on the run unfolds and Enter again folds.
                    self.assertRegex(chosen(frames[11]), r" project · 2 cards \(\d\) ")
                    self.assertFalse(any("01-a" in line for line in frames[11].values()))
                    self.assertTrue(any("01-a" in line for line in frames[12].values()))
                    self.assertFalse(any("01-a" in line for line in frames[13].values()))
                    launcher.assert_not_called()

    def test_run_label_fits_after_the_repo_and_leaves_the_status_visible(self):
        row = dict(key="live", name="orchard · run-live", repo="/orchard", status="waiting", section="runs")
        pages = dict(agents=[], runs=[row], finished=[], alerts=[], failures=[])
        one = ("38-pane-width-and-model-labels",)
        many = ("01-first", "02-second", "03-third")
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                self.assertEqual(pane.run_name_suffix(one, 40), " · 38 pane width and model labels")
                self.assertEqual(pane.run_name_suffix(one, 14), " · 38 pane wi…")
                self.assertEqual(pane.run_name_suffix(one, 4), "")
                self.assertEqual(pane.run_name_suffix(many, 10), " · 3 cards")
                self.assertEqual(pane.run_name_suffix(many, 9), "")
                self.assertEqual(pane.run_name_suffix((), 40), "")

                record = dict(repo="/orchard", run_id="run-live", card_ids=many)
                frame = list_frame(pane, [row], 0, pages, (16, 100), "agents", {"live": record})
                y = next(y for y, i in frame["hits"].items() if i == 0)
                self.assertIn("orchard · 3 cards (1)", frame["lines"][y])
                self.assertIn((y, frame["lines"][y].index(" · 3 cards"), " · 3 cards", curses.A_DIM),
                              frame["calls"])
                self.assertTrue(any(text == "orchard" for line, _, text, _ in frame["calls"] if line == y))

                frame = list_frame(pane, [row], 0, pages, (16, 34), "runs", {"live": dict(record, card_ids=one)})
                y = next(y for y, i in frame["hits"].items() if i == 0)
                self.assertIn("waiting", frame["lines"][y])
                detail = " ".join(frame["lines"][y] for y in frame["lines"] if frame["rule"] < y < 15)
                self.assertIn("run-live", detail)
                self.assertIn("38panewidthandmodellabels", "".join(detail.split()))

    def test_agents_opens_live_runs_and_keeps_recent_finished_runs_folded(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frames, _, _ = replay_runs(pane, [10, ord("r")], unfold_live=True)
                opened, folded, runs = frames
                self.assertIn("↵ fold", chosen(opened))
                self.assertTrue(any("01-a" in line for line in opened.values()))
                self.assertTrue(any(" done " in line and "2 of 2" in line for line in opened.values()))
                self.assertNotIn("archive", "".join(opened.values()))
                self.assertFalse(any("01-a" in line for line in folded.values()))
                self.assertTrue(any("archive" in line for line in runs.values()))
                self.assertFalse(any("01-a" in line for line in runs.values()))

    def test_unfold_new_live_runs_opens_each_run_once_and_folds_it_when_it_finishes(self):
        records = {"a": dict(repo="/r", run_id="a"), "b": dict(repo="/r", run_id="b")}
        expanded = set()
        seen = packaged_pane.unfold_new_live_runs(dict(runs=[dict(key="a")]), records, expanded, set())
        self.assertEqual(expanded, {("/r", "a")})
        expanded.discard(("/r", "a"))
        seen = packaged_pane.unfold_new_live_runs(dict(runs=[dict(key="a"), dict(key="b")]), records, expanded, seen)
        self.assertEqual(expanded, {("/r", "b")})
        packaged_pane.unfold_new_live_runs(dict(runs=[dict(key="a")]), records, expanded, seen)
        self.assertEqual(expanded, set())

    def test_recent_finished_keeps_six_hours(self):
        now = datetime.now(timezone.utc)
        rows = [dict(key=k) for k in ("new", "edge", "old", "unknown")]
        records = dict(new=dict(finished=now - timedelta(hours=2)), edge=dict(finished=now - timedelta(hours=6)),
                       old=dict(finished=now - timedelta(days=1)), unknown=dict(finished=None))
        kept = packaged_pane.recent_finished(dict(finished=rows), records, now)
        self.assertEqual([row["key"] for row in kept], ["new"])

    def test_finished_runs_only_appear_on_the_runs_page(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                right = pane.curses.KEY_RIGHT
                frames, _, launcher = replay_runs(
                    pane, [ord("f"), ord("r"), ord("f"), right, ord("l"), ord("j"), right, ord("l"), 10, ord("j"), 10])
                main, runs = frames[0], frames[2]

                def finished(frame):
                    head = next(y for y, line in frame.items() if line.startswith("─ Finished"))
                    return [line for y, line in frame.items() if y > head and (" done " in line or " halted " in line)]

                self.assertTrue(any(line.startswith("─ Autometta ─") for line in main.values()))
                self.assertFalse(any(line.startswith("─ Finished") for line in main.values()))
                self.assertTrue(runs[0].startswith("RUNS 1 · 2 finished"))
                self.assertTrue(any(line.startswith("─ Finished ─") for line in runs.values()))
                self.assertEqual([" ".join(line.split()[1:6]) for line in finished(runs)],
                                 ["project · 2 cards (2)", "archive · 2 cards (3)"])
                self.assertEqual(chosen(runs).split(), chosen(main).split())
                # f is no longer a toggle, and Right and l open nothing on a run row, live or finished.
                self.assertEqual(frames[1], main)
                for frame in frames[3:6]:
                    self.assertEqual(frame, runs)
                for frame in frames[7:9]:
                    self.assertEqual(frame, frames[6])
                self.assertRegex(chosen(frames[6]), r" project · 2 cards \(\d\) ")
                self.assertIn("run-new · project", frames[6].values())
                for frame in frames[:9]:
                    self.assertFalse(any(word in footer_of(frame) for word in ("dash", "f all", "f 24h", "l cards")), footer_of(frame))
                    self.assertFalse(any("CARDS" in line for line in frame.values()))
                # Enter unfolds a finished run too, and its cards open like any other.
                self.assertTrue(frames[9][0].startswith("RUNS"))
                self.assertTrue(any("01-a" in line for line in frames[9].values()))
                self.assertIn("↵ fold", footer_of(frames[9]))
                self.assertIn("01-a", chosen(frames[10]))
                self.assertIn("Full card body.", frames[11].values())
                launcher.assert_not_called()

    def test_runs_page_scrolls_its_finished_runs_and_says_when_it_has_none(self):
        now = datetime.now(timezone.utc)
        live = dict(key="live", name="demo · 02", status="worker", section="runs")
        past = [dict(key=f"p{i}", name=f"demo · run-{i}", status="run_done", section="finished") for i in range(12)]
        records = {row["key"]: dict(repo="/demo", run_id=f"run-{i}", state="done", done=1, total=1,
                                    started=None, finished=now - timedelta(days=i), figures=(None, None))
                   for i, row in enumerate(past)}
        pages = dict(agents=[], runs=[live], finished=past, alerts=[], failures=[])
        rows = [live, *past]
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (12, 60)
                hits, _, _ = pane.draw(screen, rows, 0, records, "", "", {}, pages, "runs")
                frame = painted(screen, 60)
                shown = sorted(set(hits.values()))
                self.assertEqual(shown[:2], [0, 1])
                self.assertLess(len(shown), len(rows))
                self.assertTrue(frame[max(hits)].endswith(f"↓ {len(rows) - len(shown)} more"))
                screen = Mock()
                screen.getmaxyx.return_value = (12, 60)
                hits, _, _ = pane.draw(screen, rows, len(rows) - 1, records, "", "", {}, pages, "runs")
                frame = painted(screen, 60)
                self.assertIn(len(rows) - 1, hits.values())
                self.assertIn(0, hits.values())
                self.assertRegex(chosen(frame), r"^› ✓ demo \(13\) ")
                self.assertTrue(any(line.endswith("more") and "↑" in line for line in frame.values()))
                empty = Mock()
                empty.getmaxyx.return_value = (12, 60)
                quiet = dict(agents=[], runs=[], finished=[], alerts=[], failures=[])
                self.assertEqual(pane.draw(empty, [], 0, {}, "", "No Autometta runs", {}, quiet, "runs")[0], {})
                frame = painted(empty, 60)
                self.assertEqual(frame[1], "No Autometta runs")
                self.assertEqual(frame[11], "? Help  t:tree  m:manage  Esc back  r/a/o  q")

    def test_runs_page_tree_updates_on_refresh_and_folds(self):
        curses = als_pane.curses
        run_row = dict(key="dispatch", name="project · 02", status="worker")
        pages = dict(agents=[], runs=[run_row], alerts=[], failures=[])
        records = {"dispatch": dict(repo="/project", run_id="run-x", stage="02-b")}
        live = dict(id="01-a", run_id="run-x", status="pending")

        def fake_run_cards(repo, run_id):
            self.assertEqual((repo, run_id), (Path("/project"), "run-x"))
            return [live, dict(id="02-b", run_id="run-x", status="in_progress")]

        def fake_run_card_rows(repo, run_id):
            cards = fake_run_cards(repo, run_id)
            rows = [dict(id=c["id"], state=als_runs.card_state(c), total=None, percent=None,
                         attempts=0, path=None) for c in cards]
            return rows, als_runs.card_progress(cards)

        keys = iter([ord("r"), 10, ord("j"), ord("k"), ord("h"), ord("q")])
        screen = Mock()
        screen.getmaxyx.return_value = (18, 60)
        frames = []

        def read_key():
            frames.append(painted(screen, 60))
            screen.addstr.reset_mock()
            if len(frames) == 4:
                live["status"] = "completed"
            return next(keys)

        screen.getch.side_effect = read_key
        with patch.object(curses, "curs_set"), patch.object(curses, "mousemask"), \
             patch.object(curses, "has_colors", return_value=False), \
             patch.object(als_pane, "dashboard_snapshot", return_value=(pages, records, "")), \
             patch.object(als_pane, "unfold_new_live_runs", new=keep_folded), \
             patch.object(als_pane, "tmux_sessions", return_value=({}, set())), \
             patch.object(als_pane, "run_cards", side_effect=fake_run_cards), \
             patch.object(als_pane, "run_card_rows", side_effect=fake_run_card_rows), \
             patch.object(als_pane.time, "monotonic", side_effect=itertools.count(step=3)):
            als_pane.run(screen)

        def card(frame, name):
            return next((line for line in frame.values() if name in line and "cards complete" not in line), "")

        self.assertIn("0 of 2 cards complete (0%)", frames[1].values())
        self.assertFalse(card(frames[1], "01-a"))
        for frame in frames[2:5]:
            self.assertTrue(frame[0].startswith("RUNS"))
            self.assertTrue(card(frame, "01-a"))
            self.assertIn("worker", card(frame, "02-b"))
        self.assertIn("pending", card(frames[3], "01-a"))
        self.assertIn("done", card(frames[4], "01-a"))
        self.assertTrue(frames[5][0].startswith("RUNS"))
        self.assertFalse(card(frames[5], "01-a"))
        self.assertIn("1 of 2 cards complete (50%)", frames[5].values())

    def test_selected_run_description_bounds_to_two_lines_on_main_and_runs_pages(self):
        row = dict(key="worker", name="promo-flow · 81", status="worker")
        objective = "Give each planet a satellite for every piece and show its count beside its title."
        records = {"worker": dict(source="cc", stage="81-planet", branch="run-1", description=objective)}
        pages = dict(agents=[], runs=[row], alerts=[], failures=[])
        for page in ("agents", "runs"):
            screen = Mock()
            screen.getmaxyx.return_value = (18, 34)
            hits, _, _ = als_pane.draw(screen, [row], 0, records, "", "", {}, pages, page)
            writes = {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}
            divider = next(y for (y, _), text in writes.items() if text == "─" * 34)
            self.assertLess(max(hits), divider)
            self.assertEqual(writes[divider + 1, 0], "81-planet")
            # The automatic preview is bounded to two lines, not the full objective.
            preview = " ".join(writes[y, 0].strip() for y in (divider + 2, divider + 3))
            self.assertTrue(objective.startswith(preview.rstrip("…")))
            self.assertLess(len(preview), len(objective))
            self.assertRegex(writes[divider + 4, 0], r"(?i)cards?|detail|more|expand")
            self.assertIn("run-1", writes[divider + 5, 0])

    def test_active_run_markers_are_filled_and_labels_share_role_colour(self):
        worker = dict(key="worker", name="promo-flow · 81", status="worker")
        verifier = dict(key="verifier", name="viewer · 80", status="verifier")
        agent = dict(key="agent", name="operator", status="idle")
        pages = dict(agents=[agent], runs=[worker, verifier], alerts=[], failures=[])
        records = {row["key"]: dict(source="codex", last_tool_detail="Running checks")
                   for row in (worker, verifier)}
        curses = als_pane.curses
        cyan, magenta = 1 << 8, 2 << 8
        provider_ink = 3 << 8
        palette = {curses.COLOR_CYAN: cyan, curses.COLOR_MAGENTA: magenta, ("provider", "codex"): provider_ink}
        markers = {"worker": ("●", cyan), "verifier": ("●", magenta), "idle": ("○", 0)}
        for page, rows in (("agents", [agent, worker, verifier]), ("runs", [worker, verifier])):
            for width in (16, 34, 80):
                with self.subTest(page=page, width=width):
                    screen = Mock()
                    screen.getmaxyx.return_value = (18, width)
                    hits, _, _ = als_pane.draw(screen, rows, rows.index(worker), records,
                                               "", "", palette, pages, page)
                    for i, row in enumerate(rows):
                        writes = [(text, style & curses.A_COLOR) for y, _, text, style in
                                  (call.args for call in screen.addstr.call_args_list) if hits.get(y) == i]
                        glyph, colour = markers[row["status"]]
                        self.assertIn((glyph, colour), writes)
                        label = als_pane.STATES[row["status"]][0]
                        if width >= 17:
                            self.assertIn((label, colour), writes)
                        if width >= 30 and row["key"] in records:
                            provider = "CX" if width < 40 else "Codex"
                            self.assertIn((provider, provider_ink), writes)

    def test_main_list_shows_an_autometta_heading_between_chats_and_failures(self):
        chat = dict(key="chat", name="chat", status="idle", section="agents")
        dispatch = dict(key="dispatch", name="arc · 03", status="worker", section="runs", waiting=False)
        waiting = dict(key="waiting", name="bay · run-bay", status="waiting", section="runs", waiting=True)
        failure = dict(key="fail1", repo="/svc", kind="failed", stage="9", summary="boom", section="failures")
        pages = dict(agents=[chat], runs=[dispatch, waiting], alerts=[], failures=[failure])
        rows = [chat, dispatch, waiting, failure]
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane):
                screen = Mock()
                screen.getmaxyx.return_value = (18, 60)
                pane.draw(screen, rows, 0, {}, "", "", {}, pages, "agents")
                ordered = [(call.args[0], call.args[2]) for call in screen.addstr.call_args_list]
                autometta_y = next(y for y, text in ordered if "Autometta" in text)
                failures_y = next(y for y, text in ordered if "Failures" in text)
                chat_y = next(y for y, text in ordered if text == "chat (1)")
                dispatch_y = next(y for y, text in ordered if "arc · 03" in text)
                waiting_y = next(y for y, text in ordered if "bay · run-bay" in text)
                self.assertLess(chat_y, autometta_y)
                self.assertLess(autometta_y, dispatch_y)
                self.assertLess(dispatch_y, waiting_y)
                self.assertLess(waiting_y, failures_y)

    def test_run_row_right_and_l_leave_selection_and_offer_no_right_hint(self):
        run_row = dict(key="run_r", name="run_r", status="worker", section="runs",
                       description="A long enough run description to overflow two lines of preview.")
        pages = dict(agents=[], runs=[run_row], alerts=[], failures=[])
        records = {"run_r": dict(repo="/svc", run_id="rid", stage="83-arc", description=run_row["description"])}
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane):
                screen = Mock()
                screen.getmaxyx.return_value = (18, 60)
                pane.draw(screen, [run_row], 0, records, "", "", {}, pages, "agents")
                writes = [call.args[2] for call in screen.addstr.call_args_list]
                footer = writes[-1]
                self.assertIn("cards", footer)
                self.assertNotIn("→", footer)
                body = "\n".join(writes)
                self.assertNotIn("l/→", body)
                self.assertNotIn("→ cards", body)

    def test_provider_colour_stops_before_detail_age_and_branch(self):
        row = dict(key="agent", name="review", status="working")
        pages = dict(agents=[row], runs=[], alerts=[], failures=[])
        for pane in (als_pane, packaged_pane):
            for source in ("cc", "codex", "opencode", "pi", "orange"):
                with self.subTest(renderer=pane.__name__, source=source):
                    screen = Mock()
                    screen.getmaxyx.return_value = (18, 48)
                    palette = {("provider", key): (i + 1) << 8 for i, key in enumerate(pane.PROVIDERS)}
                    palette["orange"] = 5 << 8
                    record = dict(source=source, branch="topic", last_activity="2000-01-01T00:00:00Z")
                    pane.draw(screen, [row], 0, {"agent": record}, "", "", palette, pages, "agents")
                    writes = [call.args for call in screen.addstr.call_args_list]
                    detail_y = next(y for y, _, text, _ in writes if "topic" in text)
                    cells = {}
                    for y, x, text, attr in writes:
                        if y == detail_y:
                            cells.update((col, attr & pane.curses.A_COLOR) for col in range(x, x + len(text)))
                    label = pane.PROVIDERS.get(source, source)
                    colour = palette.get(("provider", source), 0)
                    self.assertEqual([cells[i] for i in range(len(label))], [colour] * len(label))
                    self.assertTrue(all(attr == 0 for col, attr in cells.items() if col >= len(label)))

    def test_compact_main_keeps_both_groups_visible_and_selection_reachable(self):
        groups = [(None, 5), ("Autometta", 2), ("Alerts", 3)]
        for selected in range(10):
            layout = als_pane.visible_rows(groups, selected, lines=5)
            agent, divider, run, alerts, alert = layout
            self.assertLess(agent, 5)
            self.assertEqual(divider, "Autometta")
            self.assertIn(run, range(5, 7))
            self.assertEqual(alerts, "Alerts")
            self.assertIn(alert, range(7, 10))
            self.assertIn(selected, layout)
        self.assertEqual(als_pane.visible_rows([(None, 2), ("Autometta", 1)], 0, 7), [0, 1, "Autometta", 2])
        self.assertEqual(als_pane.visible_rows([(None, 2), ("Alerts", 0)], 0, 7), [0, 1])

    def test_preview_opens_in_place_then_follows_until_hidden(self):
        curses = als_pane.curses
        down, up = curses.KEY_DOWN, curses.KEY_UP
        left, right = curses.KEY_LEFT, curses.KEY_RIGHT
        first = dict(key="first", name="first", status="idle", tmux={"session": "first"})
        second = dict(key="second", name="second", status="idle", tmux={"session": "second"})
        detached = dict(key="detached", name="detached", status="idle")
        run = dict(key="run", name="run", status="idle")
        pages = dict(agents=[first, second, detached], runs=[run], alerts=[], failures=[])
        sessions = {str(i): dict(name=name, attached="0", windows={f"%{i}": (f"%{i}", 0, 0, 80, 24)})
                    for i, name in enumerate(("first", "second"), 1)}
        cases = [
            ((12, 34), [right, ord("q")], [("first", None), ("first", "%1")]),
            ((12, 34), [down, up, down, right, left, ord("q")],
             [("first", None), ("second", None), ("first", None), ("second", None),
              ("second", "%2"), ("second", None)]),
            ((12, 34), [right, down, left, up, ord("j"), right, down, up, ord("r"), ord("r"), ord("q")],
             [("first", None), ("first", "%1"), ("second", "%2"), ("second", None), ("first", None),
              ("second", None), ("second", "%2"), ("run", None),
              ("second", "%2"), ("run", None), ("second", "%2")]),
            ((4, 34), [down, ord("q")], [("first", None), ("second", None)]),
        ]
        vim_keys = {down: ord("j"), up: ord("k"), left: ord("h"), right: ord("l")}
        cases += [(size, [vim_keys.get(key, key) for key in keys], expected)
                  for size, keys, expected in cases]

        for size, keys, expected in cases:
            with self.subTest(size=size):
                screen = Mock()
                screen.getmaxyx.return_value = size
                frames = []
                sequence = iter(keys)

                with patch.object(curses, "curs_set"), patch.object(curses, "mousemask"), \
                     patch.object(curses, "has_colors", return_value=False), \
                     patch.object(als_pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                     patch.object(als_pane, "tmux_sessions", return_value=(sessions, set())), \
                     patch.object(als_pane, "draw", wraps=als_pane.draw) as draw, \
                     patch.object(als_pane, "paint_window", return_value={}) as paint:

                    def read_key():
                        _, rows, selected, *_ = draw.call_args.args
                        pane = next(iter(paint.call_args.args[0]))[0] if paint.called else None
                        frames.append((rows[selected]["key"], pane))
                        if size[0] == 12 and rows[selected]["key"] in ("first", "second"):
                            hint = "← hide preview" if pane else "→ preview"
                            self.assertTrue(any(hint in call.args[2] for call in screen.addstr.call_args_list))
                        screen.addstr.reset_mock()
                        paint.reset_mock()
                        return next(sequence)

                    screen.getch.side_effect = read_key
                    als_pane.run(screen)

                self.assertEqual(frames, expected)

    def test_activity_rank_orders_active_attention_idle_then_the_rest(self):
        bands = {
            0: ("working", "worker", "verifier", "compacting"),
            1: ("waiting_input", "waiting_permission", "needs_attention"),
            2: ("idle",),
            3: ("waiting", "unknown", "new_state"),
        }
        for rank, statuses in bands.items():
            for status in statuses:
                with self.subTest(status=status):
                    self.assertEqual(als_pane.activity_rank(status), rank)

    def test_activity_bands_and_identity_routing_survive_a_status_driven_reorder(self):
        idle_a = dict(key="idle_a", name="idle_a", status="idle", section="agents", tmux={"session": "a"})
        wait_b = dict(key="wait_b", name="wait_b", status="waiting_input", section="agents")
        work_c = dict(key="work_c", name="work_c", status="working", section="agents", tmux={"session": "c"})
        run_r = dict(key="run_r", name="run_r", status="idle", section="runs")
        failure = dict(key="fail1", repo="/svc", kind="failed", stage="9", summary="boom", section="failures")
        records = {"run_r": dict(repo="", run_id="rid")}
        first = dict(agents=[idle_a, wait_b, work_c], runs=[run_r], alerts=[], failures=[failure])
        reordered = dict(agents=[idle_a, wait_b, work_c], runs=[dict(run_r, status="worker")],
                          alerts=[], failures=[failure])

        for pane in (als_pane, packaged_pane):
            screen = Mock()
            screen.getmaxyx.return_value = (24, 40)
            snapshots = itertools.chain([first], itertools.repeat(reordered))
            keys = iter([ord("u"), pane.curses.KEY_DOWN, pane.curses.KEY_DOWN, pane.curses.KEY_DOWN,
                         ord("o"), 27, 10, ord("q")])
            screen.getch.side_effect = lambda: next(keys)

            with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                 patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot",
                              side_effect=lambda *a, **k: (next(snapshots), records, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "current_notices", return_value=[]), \
                 patch.object(pane, "draw", wraps=pane.draw) as draw:
                pane.run(screen)

            with self.subTest(pane=pane.__name__):
                # Since stage 20 a run's own Autometta section keeps it fixed after the
                # chats regardless of status, so only chat activity bands can reorder.
                first_call, last_call = draw.call_args_list[0], draw.call_args_list[-1]
                self.assertEqual([row["key"] for row in first_call.args[1]],
                                 ["work_c", "idle_a", "run_r", "fail1"])
                self.assertEqual(first_call.args[2], 0)
                self.assertEqual([row["key"] for row in last_call.args[1]],
                                 ["work_c", "idle_a", "wait_b", "run_r", "fail1"])
                self.assertEqual(last_call.args[1][last_call.args[2]]["key"], "run_r")
                # Enter on the run expands its cards in place instead of leaving the main list.
                self.assertEqual(last_call.args[8], "agents")

    def test_alert_date_uses_local_time_and_keeps_unknown_time_explicit(self):
        stamp = "2026-11-22T20:30:30+00:00"
        local = datetime.fromisoformat(stamp).astimezone()
        alert = dict(created=stamp, kind="verifier_failed", repo="/example", stage="70-verify")
        self.assertEqual(als_pane.alert_label(alert), local.strftime("%d/%m %H:%M") + " v-fail 70 example")
        self.assertEqual(als_pane.alert_time(alert, full=True), local.strftime("%d %b %Y %H:%M %Z"))
        self.assertEqual(als_pane.alert_time(dict(created=None)), "time unknown")

    def test_inline_actions_follow_section_boundaries(self):
        groups = {"agents": ["agent"], "runs": ["worker"], "alerts": ["failure", "halt"], "failures": ["failure"]}
        self.assertEqual([als_pane.row_page(groups, "agents", i) for i in range(3)],
                         ["agents", "runs", "failures"])
        groups["runs"] = []
        self.assertEqual(als_pane.row_page(groups, "agents", 1), "failures")
        self.assertEqual(als_pane.row_page(groups, "alerts", 1), "alerts")

    def test_failure_card_matches_queue_run_and_keeps_escalation_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "state").mkdir(parents=True)
            cards = []
            for run in ("first", "second"):
                card = repo / f"{run}.md"
                card.write_text(f"# {run} card\n\n## Objective\nInspect {run}.\n")
                cards.append(dict(id="42", status="failed", run_id=run, card=card.name))
            (repo / "state/state.yaml").write_text(json.dumps(dict(stages=cards)))
            inbox = Path(tmp) / "pending"
            inbox.mkdir()
            for run in ("first", "second"):
                (inbox / f"{run}.md").write_text(
                    f'---\nrepo: "{repo}"\nstage: "42"\nkind: failed\nrun_id: {run}\n---\n'
                    f"Summary\n\n{run} evidence\n")
            with patch.dict(os.environ, dict(AUTOMETTA_HOME=tmp, AUTOMETTA_ESCALATIONS=tmp)):
                events = als_alerts.current_alerts()
            self.assertEqual(len(events), 2)
            for event in events:
                run = event["run_id"]
                self.assertEqual(event["summary"], "Summary")
                self.assertEqual(event["body"], f"Summary\n\n{run} evidence")
                for reader in (als_runs, packaged_runs):
                    self.assertEqual(reader.failure_card(event), (f"{run} card", f"Inspect {run}."))
                    self.assertEqual(reader.failure_card(dict(event, run_id="absent")), ("", ""))

    def test_main_failure_rows_drop_fields_at_cell_width_boundaries(self):
        stamp = "2026-12-01T20:13:00+00:00"
        clock = datetime.fromisoformat(stamp).astimezone().strftime("%d/%m %H:%M")
        rows = [dict(key="failure", repo="/west/東京-east", stage="179-verify",
                     kind="verifier_failed", created=stamp),
                dict(key="halt", repo="/ops", kind="halted", created=stamp)]
        pages = dict(agents=[], runs=[], alerts=rows, failures=rows)
        cases = (
            (34, f"東京-east 179 {clock} v-fail", f"ops {clock} halted"),
            (33, "東京-east 179 v-fail", f"ops {clock} halted"),
            (24, "東京-east 179 v-fail", f"ops {clock} halted"),
            (23, "東京-east 179 v-fail", "ops halted"),
            (22, "東京-east 179 v-fail", "ops halted"),
            (21, "東京-east v-fail", "ops halted"),
            (18, "東京-east v-fail", "ops halted"),
            (17, "東京…ast v-fail", "ops halted"),
        )
        for pane in (als_pane, packaged_pane):
            for width, failure, halt in cases:
                with self.subTest(pane=pane.__name__, width=width):
                    screen = Mock()
                    screen.getmaxyx.return_value = (24, width)
                    hits, _, _ = pane.draw(screen, rows, 0, {}, "", "", {}, pages, "agents")
                    writes = {call.args[:2]: call.args[2] for call in screen.addstr.call_args_list}
                    self.assertEqual([writes[y, 2] for y in hits], [failure, halt])

    def test_main_failure_panel_scroll_click_back_and_reopen(self):
        first = dict(key="first", repo="/west/service", stage="42", kind="failed",
                     body="First evidence\n" + "more\n" * 12 + "Last evidence")
        halt = dict(key="halt", repo="/east/service", stage="", kind="halted", summary="Budget exhausted")
        pages = dict(agents=[], runs=[], alerts=[first, halt], failures=[first, halt])
        for pane in (als_pane, packaged_pane):
            screen = Mock()
            screen.getmaxyx.return_value = (24, 32)
            keys = iter([10, pane.curses.KEY_NPAGE, pane.curses.KEY_MOUSE, ord("b"), 10, ord("q")])
            frames = []
            def read_key():
                frames.append([c.args for c in screen.addstr.call_args_list])
                screen.addstr.reset_mock()
                return next(keys)

            def click_halt():
                y = next(y for y, x, text, _ in frames[-1] if x == 2 and "halted" in text)
                return 0, 2, y, 0, pane.curses.BUTTON1_CLICKED

            screen.getch.side_effect = read_key
            with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                 patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane.curses, "getmouse", side_effect=click_halt), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "failure_card", return_value=("", "")), \
                 patch.object(pane.subprocess, "Popen") as launcher:
                pane.run(screen)
            launcher.assert_not_called()
            frames = ["\n".join(text for _, _, text, _ in frame) for frame in frames]
            self.assertIn("service 42 time unknown failed", frames[0])
            self.assertIn("Card title unavailable", frames[1])
            self.assertIn("First evidence", frames[1])
            self.assertNotIn("Last evidence", frames[1])
            self.assertIn("Last evidence", frames[2])
            for frame in (frames[3], frames[5]):
                self.assertIn("/east/service", frame)
                self.assertIn("No stage or card recorded", frame)
                self.assertIn("Budget exhausted", frame)
                self.assertNotIn("Last evidence", frame)
            self.assertNotIn("/east/service", frames[4])

    def test_main_failures_have_a_rolling_cutoff_and_full_alert_view_is_preserved(self):
        now = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
        cutoff = now - timedelta(hours=72)
        at_cutoff = cutoff.astimezone(timezone(timedelta(hours=1))).isoformat()
        alerts = [
            dict(kind="halted", created=at_cutoff, repo="/boundary"),
            dict(kind="halted", created=now.isoformat(), repo="/recent", stage=""),
            dict(kind="halted", created=(cutoff - timedelta(microseconds=1)).isoformat(), repo="/old"),
            dict(kind="halted", created=(now + timedelta(seconds=1)).isoformat(), repo="/future"),
            dict(kind="halted", created="unknown", repo="/unknown"),
            dict(kind="halted", created="2026-10-27T11:00:00", repo="/naive"),
            dict(kind="halted", created=now.isoformat(), repo="/stage", stage="42"),
            dict(kind="failed", created=now.isoformat(), repo="/failed", stage="43"),
            dict(kind="stalled", created=now.isoformat(), repo="/stalled"),
        ]
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                self.assertEqual(pane.recent_failures(alerts, now), alerts[:2])
                self.assertEqual(pane.recent_failures(alerts, now + timedelta(microseconds=1)), alerts[1:2])
                with patch.object(pane, "session_snapshot", return_value=([], {}, "")), \
                     patch.object(pane, "active_runs", return_value=[]), \
                     patch.object(pane, "finished_runs", return_value=[]), \
                     patch.object(pane, "orchestrators", return_value={}), \
                     patch.object(pane, "current_alerts", return_value=alerts), \
                     patch.object(pane, "datetime", wraps=datetime) as clock:
                    clock.now.return_value = now
                    pages, _, _ = pane.dashboard_snapshot(set())
                self.assertEqual([row["repo"] for row in pages["failures"]], ["/boundary", "/recent"])
                self.assertEqual([row["repo"] for row in pages["alerts"]], [alert["repo"] for alert in alerts])

    def test_main_failures_exclude_card_failures_with_or_without_a_run_id(self):
        now = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
        for pane in (als_pane, packaged_pane):
            for kind in ("failed", "verifier_failed"):
                alert = dict(kind=kind, created=now.isoformat(), repo="/repo", stage="42")
                for failure in (alert, dict(alert, run_id="run-1")):
                    with self.subTest(module=pane.__name__, kind=kind, run_id=failure.get("run_id")):
                        self.assertEqual(pane.recent_failures([failure], now), [])

    def test_main_failures_keep_only_the_repo_halt_inside_the_window(self):
        now = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
        recent = dict(kind="halted", created=(now - timedelta(days=2)).isoformat(), repo="/recent")
        old = dict(kind="halted", created=(now - timedelta(days=4)).isoformat(), repo="/old")
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                self.assertEqual(pane.recent_failures([old, recent], now), [recent])

    def test_alert_detail_scrolls_and_closes_on_back_or_selection_change(self):
        failure = dict(key="failed", repo="/west/first", stage="42-report", kind="failed",
                       body="First evidence\n" + "More evidence\n" * 12 + "Last evidence")
        waiting = dict(key="waiting", repo="/east/second", stage="43-review", kind="awaiting",
                       summary="Integration is waiting")
        pages = dict(agents=[], runs=[], alerts=[failure, waiting], failures=[failure])
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (24, 48)
                keys = iter([ord("a"), 10, curses.KEY_NPAGE, curses.KEY_PPAGE, ord("b"), curses.KEY_RIGHT,
                             curses.KEY_MOUSE, 10, 27, ord("q")])
                frames = []

                def read_key():
                    frames.append(painted(screen, 48))
                    screen.addstr.reset_mock()
                    return next(keys)

                screen.getch.side_effect = read_key
                with patch.object(curses, "curs_set"), patch.object(curses, "mousemask"), \
                     patch.object(curses, "has_colors", return_value=False), \
                     patch.object(curses, "getmouse", return_value=(0, 2, 2, 0, curses.BUTTON1_CLICKED)), \
                     patch.object(pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                     patch.object(pane, "failure_card", side_effect=lambda row: (
                         ("Report", "Inspect the evidence") if row == failure else ("", ""))), \
                     patch.object(pane.subprocess, "Popen") as launch:
                    pane.run(screen)

                launch.assert_not_called()
                self.assertIn("↵ detail", footer_of(frames[1]))
                self.assertIn("time unknown", frames[1].values())
                for i in (2, 4, 6):
                    self.assertIn("Inspect the evidence", frames[i].values())
                    self.assertIn("First evidence", frames[i].values())
                    self.assertNotIn("time unknown", frames[i].values())
                    self.assertNotIn("Last evidence", frames[i].values())
                self.assertIn("Last evidence", frames[3].values())
                self.assertEqual(chosen(frames[5]), chosen(frames[2]))
                self.assertNotIn("/west/first", frames[5].values())
                self.assertTrue(chosen(frames[7]).endswith("second"))
                self.assertNotIn("/east/second", frames[7].values())
                self.assertNotIn("First evidence", frames[7].values())
                expected = ["/east/second", "43-review", "Card title unavailable", "Card objective unavailable",
                            "Integration is waiting"]
                self.assertEqual([line for y, line in frames[8].items() if 3 < y < 23 and line], expected)
                self.assertEqual(chosen(frames[9]), chosen(frames[8]))
                self.assertNotIn("/east/second", frames[9].values())

    def test_alert_help_describes_detail_keys(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                rows = pane.help_rows(pane.PAGE_HELP["alerts"], 80, True)
                actions = {row[0][1]: row[1][1] for row in rows if len(row) == 2}
                self.assertEqual(actions["Enter  → l"], "show the alert's detail below the list")
                self.assertEqual(actions["PgUp PgDn"], "scroll the detail")

    def test_split_targets_exact_live_pane_and_avoids_recursive_attach(self):
        row = {"tmux": {"socket": "/tmp/test", "pane": "%7"}}
        screen = Mock()
        screen.getmaxyx.return_value = (18, 34)
        with patch.dict(os.environ, {"TMUX_PANE": "%1"}), \
             patch.object(als_pane, "output", side_effect=["$1 @1", "$2 @2", "$1 @1", "$1 @2"]), \
             patch.object(als_pane.subprocess, "run") as launch:
            launch.return_value.returncode = 0
            self.assertEqual(als_pane.split_session(row, screen), "Opened session in split")
            self.assertEqual(launch.call_args.args[0],
                             ["tmux", "-S", "/tmp/test", "split-window", "-v", "-t", "%1",
                              *als_pane.pane_attach(["tmux", "-S", "/tmp/test"], "%7")])
            self.assertIn("Already in this session", als_pane.split_session(row, screen))
            launch.assert_called_once()

    def test_pane_less_agent_never_opens_finder_or_cctop(self):
        with patch.object(als_pane.subprocess, "run") as launch:
            self.assertIn("No live tmux pane", als_pane.focus_session({"cctop_session_id": "detached"}))
            launch.assert_not_called()

    def test_open_prompt_sits_on_the_selected_row_or_falls_back_to_the_footer(self):
        row = dict(key="loose", name="loose", status="working")
        pages = dict(agents=[row], runs=[], alerts=[], failures=[])
        for width, beside in ((100, True), (26, False)):
            screen = Mock()
            screen.getmaxyx.return_value = (24, width)
            als_pane.draw(screen, [row], 0, {"loose": {}}, "", "", {}, pages, "agents",
                          row_prompt="Open in tmux? y/n")
            drawn = {call.args[0]: call.args[2] for call in screen.addstr.call_args_list}
            self.assertEqual(any(y < 23 and "y/n" in text for y, text in drawn.items()), beside)
            self.assertEqual("y/n" in drawn.get(23, ""), not beside)
            # The prompt never replaces the keys, which stay right under the list.
            self.assertTrue(any(y < 23 and "? Help" in text for y, text in drawn.items()))

    def test_row_capture_cuts_the_row_for_the_prompt_and_replays_it_when_too_tight(self):
        for room, placed in ((60, True), (12, False)):
            screen = Mock()
            capture = als_pane.RowCapture(3)
            self.assertTrue(capture.holds(3, 0, "› name of a chat that is long", 1))
            self.assertFalse(capture.holds(4, 0, "other", 0))
            self.assertEqual(capture.paint(screen, "Kill x? y/n", room), placed)
            texts = [call.args[2] for call in screen.addstr.call_args_list]
            self.assertEqual("Kill x? y/n" in texts, placed)
            self.assertEqual(texts[-1], "Kill x? y/n" if placed else "› name of a chat that is long")

    def test_tmux_confirmation_survives_refresh_and_rechecks_the_original_chat(self):
        pane = als_pane
        for disappears in (False, True):
            row = dict(key="loose", name="loose", status="working")
            pages = dict(agents=[row], runs=[], alerts=[], failures=[])
            record = dict(source="codex", harness_session_id="requested")
            screen = Mock()
            screen.getmaxyx.return_value = (24, 34)
            keys = iter([ord("u"), 10, -1, ord("n"), 10, ord("q"), 10, ord("y"), ord("q")])
            footers = []
            asked = []
            now = 0

            def read_key():
                nonlocal now
                footers.append(screen.addstr.call_args.args[2])
                asked.append(any(call.args[2] == "Open in tmux? y/n" for call in screen.addstr.call_args_list))
                screen.addstr.reset_mock()
                key = next(keys)
                if key == -1:
                    now += 3
                if key == ord("y") and disappears:
                    pages["agents"] = []
                return key

            screen.getch.side_effect = read_key
            with self.subTest(disappears=disappears), patch.object(pane.curses, "curs_set"), \
                 patch.object(pane.curses, "mousemask"), patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane.time, "monotonic", side_effect=lambda: now), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, {"loose": record}, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "open_chat_in_tmux", return_value="Opened") as launch:
                pane.run(screen, pane.Settings(autometta=False))
                for index in (2, 3, 5, 7):
                    self.assertTrue(asked[index])
                    self.assertNotIn("y/n", footers[index])
                for index in (4, 6, 8):
                    self.assertFalse(asked[index])
                    self.assertNotIn("y/n", footers[index])
                if disappears:
                    launch.assert_not_called()
                    self.assertIn("no longer available", footers[-1])
                else:
                    launch.assert_called_once_with(("codex", "requested"), record, pane.Settings(autometta=False))
                    self.assertIn("Opened", footers[-1])

    def test_only_supported_provider_ids_offer_enter(self):
        for source, sid in (("pi", "chat"), ("opencode", "chat"), ("cc", ""), ("codex", None)):
            record = dict(source=source, session_id="display-id", harness_session_id=sid)
            row = dict(key="chat", name="chat", status="idle")
            pages = dict(agents=[row], runs=[], alerts=[], failures=[])
            screen = Mock()
            screen.getmaxyx.return_value = (24, 64)
            frames = []
            keys = iter([ord("u"), 10, ord("y"), ord("q")])

            def read_key():
                frames.append(painted(screen, 64))
                screen.addstr.reset_mock()
                return next(keys)

            screen.getch.side_effect = read_key
            with self.subTest(provider=source), patch.object(als_pane.curses, "curs_set"), \
                 patch.object(als_pane.curses, "mousemask"), patch.object(als_pane.curses, "has_colors", return_value=False), \
                 patch.object(als_pane, "dashboard_snapshot", return_value=(pages, {"chat": record}, "")), \
                 patch.object(als_pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(als_pane.subprocess, "run") as launch:
                als_pane.run(screen, als_pane.Settings(autometta=False))
                footers = [footer_of(frame) for frame in frames]
                self.assertEqual(len(footers), 4)
                self.assertTrue(all("↵" not in line and "y/n" not in line for line in footers))
                launch.assert_not_called()

    def test_tmux_launch_uses_pid_evidence_and_opens_the_created_session(self):
        cases = [
            ("cc", 123, None, ["claude", "--resume", "chat", "--fork-session"]),
            ("cc", 123, ProcessLookupError(), ["claude", "--resume", "chat"]),
            ("codex", 123, None, ["codex", "fork", "chat"]),
            ("codex", 123, ProcessLookupError(), ["codex", "resume", "chat"]),
            ("codex", 123, PermissionError(), ["codex", "fork", "chat"]),
            ("cc", None, None, ["claude", "--resume", "chat", "--fork-session"]),
        ]
        for source, pid, error, expected in cases:
            record = {"pid": pid, "project_path": "/example project"} if pid else {}
            popup = popup_argv(["tmux", "-S", "/tmp/own"], "env -u TMUX -u TMUX_PANE tmux -S /tmp/own attach-session -t '$7'")
            for caller, jump, action in (("%9", "popup", popup), ("%9", "switch", ["tmux", "switch-client", "-t", "$7"]),
                                         ("", "popup", ["tmux", "attach-session", "-t", "$7"])):
                tmux = RecordingTmux(created="$7")
                with self.subTest(command=expected, caller=caller, jump=jump), \
                     patch.dict(os.environ, TMUX_PANE=caller, TMUX="/tmp/own,1,0" if caller else ""), \
                     patch.object(os, "kill", side_effect=error) as probe, \
                     patch.object(als_pane.curses, "def_prog_mode"), patch.object(als_pane.curses, "endwin"), \
                     patch.object(als_pane.curses, "reset_prog_mode"), patch.object(subprocess, "run", tmux):
                    settings = als_pane.Settings(tmux_jump=jump)
                    self.assertEqual(als_pane.open_chat_in_tmux((source, "chat"), record, settings), "")
                    cwd = record.get("project_path", str(Path.home()))
                    self.assertEqual(tmux.changes(), [
                        ["tmux", "new-session", "-dP", "-F", "#{session_id}", "-c", cwd, *expected],
                        action,
                    ])
                    if pid:
                        probe.assert_called_once_with(pid, 0)
                    else:
                        probe.assert_not_called()

    def test_native_claude_chat_keeps_its_recorded_pid_without_a_pane(self):
        native = dict(provider="claude", sid="native-chat", label="idle", pid=123,
                      activity="2026-12-02T09:00:00Z", pane="", socket="")
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__), patch.object(pane, "snapshots", return_value=[native]), \
                 patch.object(pane, "agent_panes", return_value=[]):
                rows, records, _ = pane.session_snapshot(cctop=False)
                self.assertEqual(len(rows), 1)
                self.assertIsNone(rows[0]["tmux"])
                self.assertEqual(records[rows[0]["key"]]["pid"], 123)

    def test_attaches_from_plain_terminal_even_with_a_cctop_id(self):
        row = dict(cctop_session_id="hook", tmux={"socket": "/tmp/test", "pane": "%8"})
        with patch.dict(os.environ, {"TMUX_PANE": ""}), patch.object(als_pane.curses, "def_prog_mode"), \
             patch.object(als_pane.curses, "endwin"), patch.object(als_pane.curses, "reset_prog_mode"), \
             patch.object(als_pane.subprocess, "run") as launch:
            launch.return_value.returncode = 0
            self.assertEqual(als_pane.focus_session(row), "")
            self.assertEqual(launch.call_args.args[0], ["tmux", "-S", "/tmp/test", "attach-session", "-t", "%8"])

    def test_headless_worker_separate_from_chat_in_same_worktree(self):
        run = dict(key="dispatch", repo="/example", stage="81-planet", role="worker", run_id="run-1",
                   source="cc", pids={400, 401}, thread="worker-thread")
        agents = [dict(key=k, name=k, status="working") for k in ("worker", "operator")]
        records = {r["key"]: dict(source="cc", project_path="/example-run-81",
                   session_id=r["key"] + "-thread") for r in agents}
        known = set()
        with patch.object(als_pane, "session_snapshot", return_value=(agents, records, "")), \
             patch.object(als_pane, "active_runs", return_value=[run]) as runs, \
             patch.object(als_pane, "current_alerts", return_value=[]):
            pages, _, _ = als_pane.dashboard_snapshot(known)
            self.assertEqual([r["key"] for r in pages["agents"]], ["operator"])
            self.assertEqual([r["key"] for r in pages["all_agents"]], ["worker", "operator"])
            self.assertEqual([r["key"] for r in pages["runs"]], ["dispatch"])
            for state in ("waiting_permission", "waiting_input", "needs_attention", "compacting", "idle", "working"):
                agents[0]["status"] = state
                pages, _, _ = als_pane.dashboard_snapshot(known)
                self.assertEqual(pages["runs"][0]["status"], "worker" if state == "working" else state)
            runs.return_value = []
            pages, _, _ = als_pane.dashboard_snapshot(known)
            self.assertEqual([r["key"] for r in pages["agents"]], ["operator"])
            self.assertFalse(pages["runs"])

    def test_run_visibility_follows_queue_and_live_receipts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTOMETTA_HOME": tmp,
                                                                          "AUTOMETTA_ESCALATIONS": ""}):
            home = Path(tmp)
            repo = home / "project"
            registry = repo / "state/active-agents"
            registry.mkdir(parents=True)
            (home / "subscribers").mkdir()
            (home / "subscribers/project.yaml").write_text(json.dumps(dict(enabled=True, repo_path=str(repo))))
            receipt_path = registry / "agent.json"
            queue = repo / "state/state.yaml"
            first = dict(id="01-first", run_id="run-a", status="pending")
            second = dict(id="02-second", run_id="run-a", status="pending")
            receipt = dict(card_path="stage-cards/01-first.md", started_at="2026-11-29T18:00:00Z",
                           family="codex", pid=123)
            ps = "123 1 S Sun Nov 29 17:59:59 2026\n124 123 S Sun Nov 29 18:00:00 2026\n"
            actual_run = subprocess.run

            def process(args, **kwargs):
                if args[0] == "/bin/ps":
                    return subprocess.CompletedProcess(args, 0, stdout=ps)
                return actual_run(args, **kwargs)

            chat = dict(key="chat", name="chat", status="working")
            agent = dict(source="codex", project_path=str(repo), pid=124)

            def snapshot(status):
                queue.write_text(json.dumps({"stages": [first, second]}))
                with patch.object(als_runs.subprocess, "run", process), \
                     patch.object(als_pane, "session_snapshot", return_value=([chat], {"chat": agent}, "")):
                    pages, records, _ = als_pane.dashboard_snapshot(set())
                self.assertEqual([row["status"] for row in pages["runs"]], [status] if status else [])
                self.assertEqual([row["key"] for row in pages["agents"]],
                                 [] if status in ("worker", "verifier") else ["chat"])
                if status == "waiting":
                    row, = pages["runs"]
                    self.assertEqual(row["name"], "project · run-a")
                    self.assertFalse(als_runs.owns_agent(records[row["key"]], chat, agent))
                    return row["key"]

            waiting_key = snapshot("waiting")
            first.update(status="in_progress", worker_pid=123)
            receipt_path.write_text(json.dumps(dict(receipt, role="worker")))
            duplicate = registry / "duplicate.json"
            duplicate.write_bytes(receipt_path.read_bytes())
            snapshot("worker")
            duplicate.unlink()
            first["worker_pid"] = 456
            self.assertEqual(snapshot("waiting"), waiting_key)
            receipt_path.unlink()
            self.assertEqual(snapshot("waiting"), waiting_key)
            first["verifier_pid"] = 123
            receipt_path.write_text(json.dumps(dict(receipt, role="verifier")))
            snapshot("verifier")
            first.update(status="completed", integration={"state": "merged"})
            self.assertEqual(snapshot("waiting"), waiting_key)
            second.update(status="completed", integration={"state": "merged"})
            snapshot(None)

    def test_fix_loop_dispatches_stay_visible_and_halted_queues_hide(self):
        for runs_mod, pane_mod in ((als_runs, als_pane), (packaged_runs, packaged_pane)):
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTOMETTA_HOME": tmp,
                                                                              "AUTOMETTA_ESCALATIONS": ""}):
                home = Path(tmp)
                repo = home / "project"
                registry = repo / "state/active-agents"
                registry.mkdir(parents=True)
                (home / "subscribers").mkdir()
                (home / "subscribers/project.yaml").write_text(json.dumps(dict(enabled=True, repo_path=str(repo))))
                queue, budget = repo / "state/state.yaml", repo / "state/budget.json"
                receipt_path = registry / "agent.json"
                budget.write_text(json.dumps(dict(halted=False)))
                ps_table = [""]
                actual_run = subprocess.run

                def process(args, **kwargs):
                    if args[0] == "/bin/ps":
                        return subprocess.CompletedProcess(args, 0, stdout=ps_table[0])
                    return actual_run(args, **kwargs)

                def observe():
                    with patch.object(runs_mod.subprocess, "run", process), \
                         patch.object(pane_mod, "session_snapshot", return_value=([], {}, "")):
                        rows = [(r["role"], r["stage"]) for r in runs_mod.active_runs()]
                        pages, _, _ = pane_mod.dashboard_snapshot(set())
                        return rows, [r["status"] for r in pages["runs"]]

                open_loop = dict(state="open")

                # 1. a live fixer receipt lists as its own dispatch row, not a waiting row.
                queue.write_text(json.dumps({"stages": [dict(
                    id="14-x", run_id="run-1", status="verifier_failed", fix_loop=open_loop, fixer_pid=321)]}))
                receipt_path.write_text(json.dumps(dict(card_path="stage-cards/14-x.md",
                    started_at="2026-12-02T08:00:00Z", family="claude", pid=321, role="fixer")))
                ps_table[0] = "321 1 S Wed Dec  2 07:59:59 2026\n"
                self.assertEqual(observe(), ([("fixer", "14-x")], ["fixer"]))
                self.assertEqual(pane_mod.STATES["fixer"][0], "fix")
                self.assertEqual(pane_mod.activity_rank("fixer"), pane_mod.activity_rank("worker"))

                # A referee receipt names itself the same way.
                queue.write_text(json.dumps({"stages": [dict(
                    id="14-x", run_id="run-1", status="stalled", fix_loop=open_loop, referee_pid=654)]}))
                receipt_path.write_text(json.dumps(dict(card_path="stage-cards/14-x.md",
                    started_at="2026-12-02T08:00:00Z", family="claude", pid=654, role="referee")))
                ps_table[0] = "654 1 S Wed Dec  2 07:59:59 2026\n"
                self.assertEqual(observe(), ([("referee", "14-x")], ["referee"]))
                self.assertEqual(pane_mod.activity_rank("referee"), pane_mod.activity_rank("worker"))

                # 2. between repair rounds, with no live receipt, the run reads waiting.
                receipt_path.unlink()
                self.assertEqual(observe(), ([("waiting", "")], ["waiting"]))

                # A registered repair process that is no longer alive also reads waiting.
                queue.write_text(json.dumps({"stages": [dict(
                    id="14-x", run_id="run-1", status="failed", fix_loop=open_loop, fixer_pid=999)]}))
                receipt_path.write_text(json.dumps(dict(card_path="stage-cards/14-x.md",
                    started_at="2026-12-02T08:00:00Z", family="claude", pid=999, role="fixer")))
                ps_table[0] = ""
                self.assertEqual(observe(), ([("waiting", "")], ["waiting"]))

                # A stage with no open fix loop lists nothing, even failed/stalled.
                receipt_path.unlink()
                queue.write_text(json.dumps({"stages": [dict(
                    id="14-x", run_id="run-1", status="verifier_failed", fix_loop=dict(state="closed"))]}))
                self.assertEqual(observe(), ([], []))

                # Unless a live referee has been sent to it after the loop closed.
                receipt_path.write_text(json.dumps(dict(card_path="stage-cards/14-x.md",
                    started_at="2026-12-02T08:00:00Z", family="claude", pid=655, role="referee")))
                ps_table[0] = "655 1 S Wed Dec  2 07:59:59 2026\n"
                self.assertEqual(observe(), ([("referee", "14-x")], ["referee"]))
                receipt_path.unlink()

                # 3. a halted repo's queued stage contributes no waiting row.
                budget.write_text(json.dumps(dict(halted=True)))
                queue.write_text(json.dumps({"stages": [dict(id="20-z", run_id="run-1", status="pending")]}))
                self.assertEqual(observe(), ([], []))

                # A dispatch still alive in a halted repo stays listed until it exits.
                queue.write_text(json.dumps({"stages": [dict(
                    id="20-z", run_id="run-1", status="in_progress", verifier_pid=777)]}))
                receipt_path.write_text(json.dumps(dict(card_path="stage-cards/20-z.md",
                    started_at="2026-12-02T08:00:00Z", family="claude", pid=777, role="verifier")))
                ps_table[0] = "777 1 S Wed Dec  2 07:59:59 2026\n"
                self.assertEqual(observe(), ([("verifier", "20-z")], ["verifier"]))

    def test_hookless_panes_and_remote_shared_pid(self):
        def pane(n, name):
            return dict(key=f"pane-{n}", source="codex", pid=n, pane=f"%{n}", socket="/tmp/server",
                        tty=f"/dev/tty{n}", title=name + " | project",
                        name=name, address=name + ":0.0", cwd="/some/project")

        hook = dict(cctop_session_id="uuid", status="working", name="current")
        record = dict(source="codex", terminal={}, pid=999, session_name="current", project_path="/some/project")
        panes = [pane(1, "current"), pane(2, "older")]
        with patch.object(als_pane, "cctop_sessions", return_value=([hook], "")), \
             patch.object(als_pane, "details_for", return_value={"uuid": record}), \
             patch.object(als_pane, "agent_panes", return_value=panes), \
             patch.object(als_pane, "fallback_state", return_value="idle"):
            rows, _, _ = als_pane.session_snapshot()
            self.assertEqual([(r["key"], r["status"]) for r in rows],
                             [("pane-1", "working"), ("pane-2", "idle")])
            panes.append(pane(3, "current"))
            rows, _, _ = als_pane.session_snapshot()
            self.assertEqual({r["key"] for r in rows}, {"uuid", "pane-1", "pane-2", "pane-3"})
            with patch.object(als_pane, "cctop_sessions", return_value=([], "offline")):
                rows, _, _ = als_pane.session_snapshot()
                self.assertEqual(len(rows), 3)

    def test_pending_failures_and_live_decisions_clear_on_resolution(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTOMETTA_HOME": tmp,
                                                                          "AUTOMETTA_ESCALATIONS": ""}):
            home = Path(tmp)
            state = home / "example" / "state"
            inbox = home / "escalations" / "pending"
            subscribers = home / "subscribers"
            for path in (state, inbox, subscribers):
                path.mkdir(parents=True)
            (subscribers / "example.yaml").write_text(json.dumps(dict(enabled=True, repo_path=str(state.parent))))
            pending = inbox / "01.md"
            pending.write_text(f'---\nrepo: "{state.parent}"\nstage: "one"\nkind: "verifier_failed"\n---\n\nTest failed\n')
            stages = [dict(id="one", status="verifier_failed"),
                      dict(id="two", status="completed", integration={"state": "awaiting"})]
            queue = state / "state.yaml"
            queue.write_text(json.dumps({"stages": stages}))
            budget = state / "budget.json"
            budget.write_text('{"halted":true,"halt_reason":"token-cap"}')
            self.assertEqual({a["kind"] for a in als_alerts.current_alerts()},
                             {"verifier_failed", "halted", "awaiting"})
            with patch.object(als_pane, "session_snapshot", return_value=([], {}, "")):
                queued = dict(id="pending", status="pending", run_id="run-1")
                queue.write_text(json.dumps({"stages": stages + [queued]}))
                pages, _, _ = als_pane.dashboard_snapshot(set())
                self.assertEqual([row["status"] for row in pages["runs"]], [])
                self.assertEqual({a["kind"] for a in pages["alerts"]}, {"verifier_failed", "halted", "awaiting"})
            budget.write_text('{"halted":false}')
            stages[0]["status"] = "in_progress"
            stages[1]["integration"]["state"] = "merged"
            queue.write_text(json.dumps({"stages": stages}))
            self.assertEqual(als_alerts.current_alerts(), [])
            self.assertTrue(pending.exists())
            pending.write_text(f'---\nrepo: "{state.parent}"\nkind: "operator_input"\n---\n\nPlease review\n')
            self.assertEqual(als_alerts.current_alerts()[0]["summary"], "Please review")
            pending.unlink()
            self.assertEqual(als_alerts.current_alerts(), [])
            stages[-1].update(landing_action="queue-successor", run_id="run-2")
            queue.write_text(json.dumps({"stages": stages}))
            self.assertEqual(als_alerts.current_alerts()[0]["kind"], "queue-successor")
            stages.append(dict(id="three", run_id="run-2", status="pending"))
            queue.write_text(json.dumps({"stages": stages}))
            self.assertEqual(als_alerts.current_alerts(), [])

    def test_current_notices_filters_retention_subscribers_and_malformed_records(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTOMETTA_HOME": tmp,
                                                                            "AUTOMETTA_ESCALATIONS": ""}):
            home = Path(tmp)
            alpha, disabled = home / "alpha", home / "disabled"
            events = home / "lifecycle-events"
            events.mkdir(parents=True)
            (home / "subscribers").mkdir()
            for repo, enabled in ((alpha, True), (disabled, False)):
                (home / "subscribers" / f"{repo.name}.yaml").write_text(
                    json.dumps(dict(enabled=enabled, repo_path=str(repo))))
            now = datetime.now(timezone.utc).replace(microsecond=0)

            def event(name, notice_id, age, repo, kind, **fields):
                (events / f"{name}.json").write_text(json.dumps(
                    dict(id=notice_id, created_at=(now - age).isoformat(), repo=str(repo), kind=kind, **fields)))

            event("fresh", "fresh", timedelta(hours=1), alpha, "worker_started", summary="Fresh notice")
            event("stale", "fresh", timedelta(hours=5), alpha, "worker_started", summary="Stale duplicate")
            event("old", "old", timedelta(days=8), alpha, "run_finished", summary="Too old")
            event("other", "other", timedelta(hours=1), home / "other", "run_finished", summary="Unrelated")
            event("off", "off", timedelta(hours=1), disabled, "run_finished", summary="Disabled")
            event("bad", "bad", timedelta(hours=1), alpha, "run_halted", summary={"bad": "type"})
            event("bad-stage", "bad-stage", timedelta(hours=1), alpha, "run_halted", stage=42)
            event("quota-good", "qg", timedelta(hours=2), "fleet", "quota_window_cleared", summary="Quota reset")
            event("quota-bad", "qb", timedelta(hours=2), "fleet", "run_finished", summary="Unrelated fleet")
            (events / "broken.json").write_text("{not json")

            notices = als_alerts.current_notices()
            self.assertEqual([n["id"] for n in notices], ["fresh", "qg"])
            self.assertEqual(notices[0]["summary"], "Fresh notice")

    def test_notices_page_follows_integration_state_and_shows_a_populated_feed(self):
        curses = als_pane.curses
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTOMETTA_HOME": tmp,
                                                                            "AUTOMETTA_ESCALATIONS": ""}):
            home = Path(tmp)
            repo = home / "project"
            events = home / "lifecycle-events"
            events.mkdir(parents=True)
            (home / "subscribers").mkdir()
            (home / "subscribers" / "project.yaml").write_text(json.dumps(dict(enabled=True, repo_path=str(repo))))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            (events / "n.json").write_text(json.dumps(dict(
                id="n", created_at=now.isoformat(), repo=str(repo), kind="worker_started", stage="01-a")))
            pages = dict(agents=[], runs=[], alerts=[], failures=[])

            def drive(keys, settings=als_pane.Settings(), home_dir=home):
                screen = Mock()
                screen.getmaxyx.return_value = (18, 60)
                sequence = iter(map(ord, keys))
                screen.getch.side_effect = lambda: next(sequence)
                with patch.dict(os.environ, {"AUTOMETTA_HOME": str(home_dir)}), \
                     patch.object(curses, "curs_set"), patch.object(curses, "mousemask"), \
                     patch.object(curses, "has_colors", return_value=False), \
                     patch.object(als_pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                     patch.object(als_pane, "tmux_sessions", return_value=({}, set())), \
                     patch.object(als_pane.time, "monotonic", side_effect=itertools.count(step=3)):
                    als_pane.run(screen, settings)
                return [call.args[2] for call in screen.addstr.call_args_list]

            disabled = drive("o?bq", als_pane.Settings(autometta=False))
            self.assertFalse(any("notices" in w.lower() for w in disabled))

            absent = drive("o?bq", home_dir=home / "never-created")
            self.assertFalse(any("notices" in w.lower() for w in absent))

            active = drive("?boq")
            joined = " ".join(active).lower()
            self.assertIn("o open notices", joined)
            self.assertIn("worker_started", joined)
            self.assertIn("01-a", joined)

    def test_cctop_absent_stays_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(als_pane, "CCTOP", Path(tmp) / "never-installed"):
                self.assertEqual(als_pane.cctop_sessions(), ([], ""))

    def test_installed_cctop_row_appears_from_its_own_feed(self):
        pid = 4321
        started = calendar.timegm(time.strptime("Sun Nov 29 00:00:00 2026", "%a %b %d %H:%M:%S %Y"))
        lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(started))
        with tempfile.TemporaryDirectory() as tmp:
            cctop = Path(tmp) / ".cctop"
            (cctop / "sessions").mkdir(parents=True)
            session_id = "11111111-1111-1111-1111-111111111111"
            (cctop / "display-state.json").write_text(json.dumps({
                "version": 2, "app_running": True, "app_pid": pid, "app_start_time": started,
                "sessions": [{"name": "cat", "status": "working", "cctop_session_id": session_id}],
            }))
            (cctop / "sessions" / f"{session_id}.json").write_text(json.dumps({
                "cctop_session_id": session_id, "last_activity": "2026-11-29T00:00:00Z",
            }))
            ps_result = subprocess.CompletedProcess(args=["/bin/ps"], returncode=0, stdout=lstart, stderr="")
            with patch.object(als_pane, "CCTOP", cctop), \
                 patch.object(als_pane.subprocess, "run", return_value=ps_result) as launch:
                rows, message = als_pane.cctop_sessions()
                launch.assert_called_once_with(
                    ["/bin/ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                    text=True, env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
                )
                self.assertEqual([r["cctop_session_id"] for r in rows], [session_id])
                self.assertEqual(message, "No active sessions")
                with patch.object(als_pane, "agent_panes", return_value=[]):
                    snapshot_rows, _, empty = als_pane.session_snapshot()
                self.assertEqual([r["key"] for r in snapshot_rows], [session_id])
                self.assertEqual(empty, "No active sessions")

    def test_shared_server_exit_and_resume_with_unchanged_display_feed(self):
        published = [dict(cctop_session_id=name, name=name, status="waiting_input")
                     for name in ("archived", "waiting")]
        for reader in (als_pane, packaged_pane):
            with self.subTest(reader=reader.__name__), tempfile.TemporaryDirectory() as tmp:
                sessions = Path(tmp) / "sessions"
                sessions.mkdir()
                for row in published:
                    record = dict(row, source="codex", pid=200, pid_start_time=100,
                                  last_activity="2026-09-01T00:00:00Z", last_event="task_complete")
                    (sessions / (row["name"] + ".json")).write_text(json.dumps(record))
                path = sessions / "archived.json"
                record = json.loads(path.read_text())
                both = ["archived", "waiting"]
                phases = [(None, both), ("2026-11-29T19:12:34.129Z", ["waiting"]),
                          ("2026-02-30T00:00:00Z", both), ("2026-11-29", both),
                          (False, both), (None, both)]
                with patch.object(reader, "CCTOP", Path(tmp)), \
                     patch.object(reader, "cctop_sessions", return_value=(published, "")), \
                     patch.object(reader, "agent_panes", return_value=[]):
                    for tick, (stamp, expected) in enumerate(phases, 1):
                        record["ended_at"] = stamp
                        path.write_text(json.dumps(record))
                        os.utime(path, (tick, tick))
                        for refresh in range(2):
                            pages, details, _ = reader.dashboard_snapshot(set(), reader.Settings(autometta=False))
                            rows = pages["agents"]
                            self.assertEqual([row["key"] for row in rows], expected)
                            screen = Mock()
                            screen.getmaxyx.return_value = (18, 60)
                            reader.draw(screen, rows, 0, details, "", "", {}, pages, "agents")
                            self.assertIn(f"AGENTS {len(expected)}",
                                          [call.args[2] for call in screen.addstr.call_args_list])

    def test_cctop_0214_bundled_providers_display_working_then_idle(self):
        # v0.21.4 DisplayStateWriter v2 and SessionData, as separate files.
        providers = (("cc", "Claude"), ("codex", "Codex"), ("pi", "Pi"), ("opencode", "OpenCode"))
        started = 1795910400
        ps_result = Mock(stdout=time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(started)))
        with tempfile.TemporaryDirectory() as tmp:
            cctop = Path(tmp)
            (cctop / "sessions").mkdir()
            feed = dict(version=2, app_running=True, app_pid=4321, app_start_time=started)
            for status in ("idle", "working", "waiting_input", "idle"):
                feed["sessions"] = []
                for i, (source, label) in enumerate(providers, 1):
                    sid = f"{i:08d}-1111-4111-8111-{i:012d}"
                    feed["sessions"].append(dict(cctop_session_id=sid, name=f"project-{i}", status=status,
                                                 color="#23A554"))
                    record = dict(session_id=f"{source}-session", cctop_session_id=sid, source=source,
                                  project_path=f"/projects/{i}", status=status)
                    (cctop / "sessions" / f"{source}-session.json").write_text(json.dumps(record))
                (cctop / "display-state.json").write_text(json.dumps(feed))
                with patch.object(als_pane, "CCTOP", cctop), \
                     patch.object(als_pane.subprocess, "run", return_value=ps_result), \
                     patch.object(als_pane, "agent_panes", return_value=[]):
                    rows, records, _ = als_pane.session_snapshot()
                self.assertEqual(len({row["key"] for row in rows}), 4)
                self.assertEqual([row["status"] for row in rows], [status] * 4)
                screen = Mock()
                screen.getmaxyx.return_value = (12, 80)
                pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                hits, _, _ = als_pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents")
                for y, index in hits.items():
                    writes = {(col, value) for row, col, value, _ in
                              (call.args for call in screen.addstr.call_args_list) if row == y}
                    self.assertIn((21, providers[index][1]), writes)
                    self.assertTrue(any(value == als_pane.STATES[status][0] for _, value in writes))

    def test_cctop_tmux_binding_requires_exact_live_socket_and_pane(self):
        fields = ("/tmp/cctop-server", "900", "%7", "/dev/ttys017", "pi-work", "0", "0",
                  "", "/project", "project", "0")
        row = dict(cctop_session_id="fixture", name="project", status="working")
        mux = dict(name="tmux", socket=fields[0], pane_id=fields[2])
        base_record = dict(source="pi", pid=200, terminal=dict(tty=fields[3], multiplexer=mux))
        for name, changes, state in (
            ("live Node-hosted Pi", {}, "live"),
            ("different socket", {"socket": "/tmp/other-server"}, "live"),
            ("different pane", {"pane_id": "%17"}, "live"),
            ("missing socket", {"socket": None}, "live"),
            ("pane exited", {}, "dead"),
            ("stale hook process", {}, "stale"),
        ):
            with self.subTest(name=name):
                record = dict(base_record, terminal=dict(base_record["terminal"], multiplexer=dict(mux, **changes)))
                listing = "\t".join((*fields[:-1], "1" if state == "dead" else "0"))
                ps = "201 201 201 ttys017 /bin/zsh" if state == "stale" else "200 200 200 ttys017 /bin/node"
                with patch.object(als_tmux, "output", side_effect=[listing, ps]), \
                     patch.object(als_pane, "cctop_sessions", return_value=([row], "")), \
                     patch.object(als_pane, "details_for", return_value={"fixture": record}):
                    rows, _, _ = als_pane.session_snapshot()
                self.assertEqual(len(rows), 1)
                if name == "live Node-hosted Pi":
                    self.assertEqual(rows[0]["name"], rows[0]["tmux"]["name"])
                    self.assertEqual((rows[0]["tmux"]["socket"], rows[0]["tmux"]["pane"]), (fields[0], fields[2]))
                else:
                    self.assertEqual(rows[0]["name"], row["name"])
                    self.assertIsNone(rows[0]["tmux"])
                    self.assertEqual(als_pane.focus_session(rows[0]), "No live tmux pane for this session")

    def test_hook_setup_reports_only_installed_providers_without_a_current_feed(self):
        with patch.object(als_pane.sys, "platform", "darwin"), \
             patch.object(als_pane, "cctop_sessions", return_value=([{"cctop_session_id": "fixture"}], "")), \
             patch.object(als_pane, "details_for", return_value={"fixture": {"source": "opencode"}}), \
             patch.object(als_pane.shutil, "which", side_effect=lambda name: name if name != "pi" else None):
            lines = als_pane.hook_setup_lines()
        self.assertIn("Guide: docs/hooks.md", lines)
        self.assertEqual([line for line in lines if line.startswith("No current")],
                         ["No current cctop feed: Claude, Codex"])

    def test_linux_hook_setup_points_to_tmux_without_probing_cctop(self):
        with patch.object(als_pane.sys, "platform", "linux"), \
             patch.object(als_pane, "cctop_sessions") as feed:
            self.assertIn("Linux uses live tmux panes.", als_pane.hook_setup_lines())
        feed.assert_not_called()

    def test_installed_cctop_rejects_mismatched_start_time(self):
        pid = 4321
        started = calendar.timegm(time.strptime("Sun Nov 29 00:00:00 2026", "%a %b %d %H:%M:%S %Y"))
        other_lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(started + 60))
        with tempfile.TemporaryDirectory() as tmp:
            cctop = Path(tmp) / ".cctop"
            (cctop / "sessions").mkdir(parents=True)
            session_id = "11111111-1111-1111-1111-111111111111"
            (cctop / "display-state.json").write_text(json.dumps({
                "version": 2, "app_running": True, "app_pid": pid, "app_start_time": started,
                "sessions": [{"name": "cat", "status": "working", "cctop_session_id": session_id}],
            }))
            ps_result = subprocess.CompletedProcess(args=["/bin/ps"], returncode=0, stdout=other_lstart, stderr="")
            with patch.object(als_pane, "CCTOP", cctop), \
                 patch.object(als_pane.subprocess, "run", return_value=ps_result):
                rows, message = als_pane.cctop_sessions()
                self.assertEqual(rows, [])
                self.assertEqual(message, "Open cctop to see sessions")

    def test_cctop_publisher_probe_can_be_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cctop = Path(tmp)
            (cctop / "display-state.json").write_text(
                json.dumps(dict(version=2, app_running=True, app_pid=4321)))
            with patch.object(als_pane, "CCTOP", cctop), \
                 patch.object(als_pane.subprocess, "run", side_effect=PermissionError):
                self.assertEqual(als_pane.cctop_sessions(), ([], "Cannot verify cctop process"))

    def test_autometta_live_flag_tracks_content_and_prior_setup(self):
        empty_pages = dict(agents=[], runs=[], alerts=[], failures=[])
        with patch.dict(os.environ, {"AUTOMETTA_HOME": "/does/not/exist"}):
            self.assertFalse(als_pane.autometta_live(empty_pages))
            # A live failure makes Alerts/Runs relevant even without a configured home.
            self.assertTrue(als_pane.autometta_live(dict(empty_pages, failures=[{"kind": "failed"}])))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AUTOMETTA_HOME": tmp}):
            self.assertTrue(als_pane.autometta_live(empty_pages))

    def test_quiet_dashboard_ignores_alert_and_run_keys_without_autometta(self):
        curses = als_pane.curses
        pages = dict(agents=[dict(key="agent", name="agent", status="idle")], runs=[], alerts=[], failures=[])
        screen = Mock()
        screen.getmaxyx.return_value = (18, 60)
        keys = iter(map(ord, "arq"))
        screen.getch.side_effect = lambda: next(keys)
        with patch.dict(os.environ, {"AUTOMETTA_HOME": "/does/not/exist"}), \
             patch.object(curses, "curs_set"), patch.object(curses, "mousemask"), \
             patch.object(curses, "has_colors", return_value=False), \
             patch.object(als_pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
             patch.object(als_pane, "tmux_sessions", return_value=({}, set())):
            als_pane.run(screen)
        joined = " ".join(call.args[2] for call in screen.addstr.call_args_list).lower()
        self.assertIn("agents", joined)
        self.assertNotIn("alerts", joined)
        self.assertNotIn("autometta", joined)
        self.assertNotIn("runs", joined)

    def test_session_management_requires_confirmation_before_kill(self):
        sessions = {"$1": dict(name="work", attached="1", windows={}, pane="%1")}
        screen = Mock()
        screen.getmaxyx.return_value = (12, 40)
        keys = iter([ord("x"), ord("n"), ord("x"), ord("y"), ord("b")])
        screen.getch.side_effect = lambda: next(keys)
        with patch.object(als_pane, "tmux_sessions", return_value=(sessions, set())), \
             patch.object(als_pane, "session_snapshot", return_value=([], {}, "")), \
             patch.object(als_pane.subprocess, "run") as launch:
            launch.return_value.returncode = 0
            launch.return_value.stderr = ""
            als_pane.manage_sessions(screen, {})
        kills = [c.args[0] for c in launch.call_args_list if c.args[0][:2] == ["tmux", "kill-session"]]
        self.assertEqual(kills, [["tmux", "kill-session", "-t", "$1"]])
        self.assertTrue(any(call.args[2].startswith("Kill work?") for call in screen.addstr.call_args_list))

    def test_session_management_protects_the_dashboards_own_session(self):
        sessions = {"$1": dict(name="dash", attached="1", windows={}, pane="%1")}
        screen = Mock()
        screen.getmaxyx.return_value = (12, 40)
        keys = iter([ord("x"), ord("b")])
        screen.getch.side_effect = lambda: next(keys)
        with patch.object(als_pane, "tmux_sessions", return_value=(sessions, {"$1"})), \
             patch.object(als_pane, "session_snapshot", return_value=([], {}, "")), \
             patch.object(als_pane.subprocess, "run") as launch:
            als_pane.manage_sessions(screen, {})
        launch.assert_not_called()
        self.assertTrue(any("protected" in call.args[2] for call in screen.addstr.call_args_list))

    def selected_session_name(self, screen):
        lines = {}
        for call in screen.addstr.call_args_list:
            y, x, text = call.args[:3]
            lines.setdefault(y, {})[x] = text
        marked = next(y for y, row in lines.items() if row.get(0) == "›")
        return lines[marked][11]

    def test_manage_sessions_preselects_the_named_session(self):
        sessions = {"$1": dict(name="alpha", attached="0", windows={}, pane="%1"),
                    "$2": dict(name="bravo", attached="0", windows={}, pane="%2")}
        for pane in (als_pane, packaged_pane):
            with self.subTest(renderer=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (12, 40)
                keys = iter([ord("b")])
                screen.getch.side_effect = lambda: next(keys)
                with patch.object(pane, "tmux_sessions", return_value=(sessions, set())), \
                     patch.object(pane, "session_snapshot", return_value=([], {}, "")):
                    pane.manage_sessions(screen, {}, preselect="bravo")
                self.assertEqual(self.selected_session_name(screen), "bravo")

    def test_manage_sessions_falls_back_when_the_preselected_session_is_gone(self):
        sessions = {"$1": dict(name="alpha", attached="0", windows={}, pane="%1"),
                    "$2": dict(name="bravo", attached="0", windows={}, pane="%2")}
        for pane in (als_pane, packaged_pane):
            with self.subTest(renderer=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (12, 40)
                keys = iter([ord("b")])
                screen.getch.side_effect = lambda: next(keys)
                with patch.object(pane, "tmux_sessions", return_value=(sessions, set())), \
                     patch.object(pane, "session_snapshot", return_value=([], {}, "")):
                    pane.manage_sessions(screen, {}, preselect="ghost")
                self.assertEqual(self.selected_session_name(screen), "alpha")

    def manage_session_frame(self, pane, item, snapshot=((), {}, ""), width=100):
        screen = Mock()
        screen.getmaxyx.return_value = (12, width)
        screen.getch.return_value = ord("q")
        with patch.object(pane, "tmux_sessions", return_value=({"$1": item}, set())), \
             patch.object(pane, "session_snapshot", return_value=snapshot), \
             patch.object(pane, "paint_window"), \
             patch.object(packaged_pane, "session_model", side_effect=lambda record: record.get("model", "")), \
             patch.object(packaged_pane, "session_usage", side_effect=lambda record: record.get("usage", Usage())):
            pane.manage_sessions(screen, {})
        return painted(screen, width)

    def test_manage_sessions_reads_plain_session_activity_and_last_attachment(self):
        now = datetime.now(timezone.utc)
        for pane in (als_pane, packaged_pane):
            with self.subTest(renderer=pane.__name__):
                fields = dict(session_id="$1", session_name="shell", session_attached="0", window_index="0",
                              window_name="main", window_active="1", pane_id="%1", pane_index="0", pane_active="1",
                              pane_current_command="zsh", pane_left="0", pane_top="0", pane_width="60",
                              pane_height="20", window_zoomed_flag="0",
                              session_activity=str(int((now - timedelta(hours=2, seconds=10)).timestamp())),
                              session_last_attached=str(int((now - timedelta(days=1, seconds=10)).timestamp())))
                with patch.object(pane, "output", side_effect=lambda *args: "\t".join(
                        fields[field[2:-1]] for field in args[-1].split("\t"))):
                    sessions, _ = pane.tmux_sessions()
                frame = self.manage_session_frame(pane, sessions["$1"])
                self.assertRegex(frame[1], r"zsh\s+shell\s+2h0m\s+detached$")
                self.assertIn("last attached 1d0h ago", frame[2])

    def test_manage_sessions_renders_claude_and_codex_observations(self):
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=3, seconds=10)).isoformat()
        for source, provider, command, model in (
            ("cc", "Claude", "2.1.34", "Opus 5.5 H"),
            ("codex", "Codex", "node", "GPT-6.2 Sol M"),
        ):
            for pane in (als_pane, packaged_pane):
                with self.subTest(provider=provider, renderer=pane.__name__):
                    item = dict(name="work", command=command, attached="1", pane="%1", windows={},
                                activity="1", last_attached="0")
                    rows = [dict(key="chat", status="waiting_input", tmux=dict(session="work", pane="%1"))]
                    records = {"chat": dict(source=source, model=model, usage=Usage(1200, 60), last_activity=stamp)}
                    snapshot = (rows, records, "")
                    frame = self.manage_session_frame(pane, item, snapshot)
                    self.assertIn(provider, frame[1])
                    self.assertNotIn(command, frame[1])
                    self.assertIn(f"3m {model}", frame[1])
                    self.assertRegex(frame[1], r"reply\s+1k 60% attached$")
                    self.assertNotIn("last attached", frame[2])

    def test_manage_sessions_uses_most_recent_chat_when_active_pane_is_a_shell(self):
        now = datetime.now(timezone.utc)
        item = dict(name="work", command="zsh", attached="0", pane="%1", windows={})
        rows = [dict(key="recent", status="idle", tmux=dict(session="work", pane="%2")),
                dict(key="urgent", status="working", tmux=dict(session="work", pane="%3"))]
        records = {
            "recent": dict(source="cc", model="Opus 5.5 L", usage=Usage(800, 78),
                           last_activity=(now - timedelta(minutes=8, seconds=10)).isoformat()),
            "urgent": dict(source="codex", model="GPT-6.2 Sol H",
                           last_activity=(now - timedelta(hours=1)).isoformat()),
        }
        frame = self.manage_session_frame(packaged_pane, item, (rows, records, ""))
        self.assertRegex(frame[1], r"Claude\s+work\s+8m\s+Opus 5\.5 L\s+working\s+800 78% detached$")

    def test_manage_sessions_leaves_missing_tmux_times_blank(self):
        item = dict(name="shell", command="zsh", attached="0", pane="%1", windows={})
        frame = self.manage_session_frame(packaged_pane, item)
        self.assertRegex(frame[1], r"zsh\s+shell\s+detached$")
        self.assertNotIn("last attached", frame[2])

    def test_manage_sessions_reserves_attachment_on_narrow_panes(self):
        item = dict(name="work", attached="0", pane="%1", windows={})
        rows = [dict(key="chat", status="waiting_input", tmux=dict(session="work", pane="%1"))]
        records = {"chat": dict(source="codex", model="GPT-6.2 Sol M", usage=Usage(46_700_000, 61))}
        snapshot = (rows, records, "")
        for width in (40, 26):
            with self.subTest(width=width):
                frame = self.manage_session_frame(packaged_pane, item, snapshot, width)
                self.assertRegex(frame[1], r"work\s+.*reply\s+detached$")
        frame = self.manage_session_frame(packaged_pane, item, snapshot, 24)
        self.assertTrue(frame[1].endswith("work"))
        self.assertEqual(frame[2], "reply    detached")

    def _write_cost_log(self, repo, receipts):
        (repo / "state").mkdir(parents=True, exist_ok=True)
        (repo / "state/cost-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in receipts))

    def test_stage_spend_filters_explicit_run_ids_but_keeps_untagged_receipts(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [
                    dict(stage_id="80-retry", role="worker", run_id="run-b",
                         total_tokens=100, input_tokens=50, output_tokens=50, identity="W"),
                    dict(stage_id="80-retry", role="worker", run_id="run-a",
                         total_tokens=900, input_tokens=450, output_tokens=450, identity="W"),
                    dict(stage_id="80-retry", role="worker",
                         total_tokens=10, input_tokens=5, output_tokens=5, identity="W"),
                ])
                total, uncached, attempts = runs.stage_spend(repo, "80-retry", "run-b")
                self.assertEqual((total, uncached, attempts), (110, 110, 2))

    def test_stage_spend_distinguishes_unavailable_from_observed_zero(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [dict(stage_id="x", role="worker", total_tokens=None,
                                                  input_tokens=None, output_tokens=None, identity="W")])
                self.assertEqual(runs.stage_spend(repo, "x", None), (None, None, 1))
            with self.subTest(module=runs, case="total_only"), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [dict(stage_id="x", role="worker", total_tokens=250,
                                                  input_tokens=None, output_tokens=None, identity="W")])
                total, uncached, attempts = runs.stage_spend(repo, "x", None)
                self.assertEqual((total, attempts), (250, 1))
                self.assertIsNone(uncached)
            with self.subTest(module=runs, case="observed_zero"), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [dict(stage_id="x", role="worker", total_tokens=0,
                                                  input_tokens=0, output_tokens=0, identity="W")])
                self.assertEqual(runs.stage_spend(repo, "x", None), (0, 0, 1))

    def test_stage_spend_requires_every_receipt_for_a_cumulative_field(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs, case="zero_plus_unknown"), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [
                    dict(stage_id="x", role="worker", total_tokens=0,
                         input_tokens=0, output_tokens=0, identity="W"),
                    dict(stage_id="x", role="worker", total_tokens=None,
                         input_tokens=None, output_tokens=None, identity="W"),
                ])
                self.assertEqual(runs.stage_spend(repo, "x", None), (None, None, 2))
            with self.subTest(module=runs, case="positive_plus_unknown"), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [
                    dict(stage_id="x", role="worker", total_tokens=100,
                         input_tokens=50, output_tokens=50, identity="W"),
                    dict(stage_id="x", role="worker", total_tokens=None,
                         input_tokens=None, output_tokens=None, identity="W"),
                ])
                self.assertEqual(runs.stage_spend(repo, "x", None), (None, None, 2))
            with self.subTest(module=runs, case="positive_plus_total_only"), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [
                    dict(stage_id="x", role="worker", total_tokens=100,
                         input_tokens=50, output_tokens=50, identity="W"),
                    dict(stage_id="x", role="worker", total_tokens=250,
                         input_tokens=None, output_tokens=None, identity="W"),
                ])
                total, uncached, attempts = runs.stage_spend(repo, "x", None)
                self.assertEqual((total, attempts), (350, 2))
                self.assertIsNone(uncached)

    def test_role_estimate_excludes_receipts_without_uncached_breakdown(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [
                    dict(stage_id="a", role="worker", total_tokens=100,
                         input_tokens=50, output_tokens=50, identity="W"),
                    dict(stage_id="b", role="worker", total_tokens=250,
                         input_tokens=None, output_tokens=None, identity="W"),
                ])
                self.assertEqual(runs.role_estimate(repo, "worker", "W"), 100)

    def test_round_model_medians_before_combining_roles(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                receipts = [
                    dict(stage_id="x", role=role, identity=role, total_tokens=n,
                         input_tokens=n, output_tokens=0)
                    for role, samples in (("worker", [99, 100, 101, 200]),
                                          ("verifier", [100, 101]))
                    for n in samples
                ]
                self._write_cost_log(repo, receipts)
                stage = dict(worker="worker", verifier="verifier")
                self.assertEqual(runs.stage_estimate(repo, stage), 202)

    def test_role_estimate_fallback_matches_producer_upper_middle_convention(self):
        for runs in (als_runs, packaged_runs):
            with self.subTest(module=runs), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                self._write_cost_log(repo, [
                    dict(stage_id="a", role="worker", total_tokens=20,
                         input_tokens=5, output_tokens=5, identity="A"),
                    dict(stage_id="b", role="worker", total_tokens=180,
                         input_tokens=45, output_tokens=45, identity="B"),
                ])
                self.assertEqual(runs.role_estimate(repo, "worker", "unseen"), 90)

    def test_narrow_card_row_reserves_room_for_status_over_a_long_stage_id(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane):
                card = dict(id="05-keep-unfinished-runs-visible", state="pending",
                            total=None, percent=None, attempts=0)
                row = pane.card_row_text(card, "›", 33)
                self.assertIn("pending", row)
                own_id_card = dict(id="12-run-card-inspection", state="in progress",
                                    total=None, percent=None, attempts=0)
                self.assertIn("running", pane.card_row_text(own_id_card, "›", 33))

    def test_card_rows_line_up_in_named_columns(self):
        cards = [dict(id="224-contract-gate-end-marker", state="completed", total=4230684, percent=100,
                      attempts=1, ceiling=10, worker="GPT-6.2 Astra", verifier="Opus 5.5"),
                 dict(id="227-reaper", state="in progress", total=3659944, percent=57,
                      attempts=2, ceiling=None, worker="GPT-6.2 Astra", verifier="Opus 5.5"),
                 dict(id="228-fix-round-ceiling", state="pending", total=None, percent=None,
                      attempts=0, worker="GPT-6.2 Sol", verifier="Sonnet 5.5")]
        live = {"227-reaper": "verifier"}
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                layout = pane.card_layout(cards, live, 100)
                starts = {column: (x, size) for column, x, size in layout}
                rows = [pane.card_row_text(card, " ", 100, live.get(card["id"]), layout) for card in cards]
                self.assertEqual(list(starts), ["stage", "status", "try", "worker", "verifier", "tokens", "est"])
                self.assertFalse(hasattr(pane, "paint_card_header"))
                worker_x = starts["worker"][0]
                self.assertEqual({row[worker_x:].split("  ")[0] for row in rows}, {"GPT-6.2 Astra", "GPT-6.2 Sol"})
                end = sum(starts["est"])
                self.assertEqual({row.ljust(end)[end - 8:end] for row in rows}, {"100% est", " 57% est", "       —"})
                self.assertIn("try 1/10", rows[0])
                self.assertNotIn("attempt", rows[0])
                self.assertIn("  try 2  ", rows[1])
                self.assertNotIn("try", rows[2])
                self.assertIn("4.2M", rows[0])
                self.assertIn("verify", rows[1])
                narrow = pane.card_layout(cards, live, 60)
                self.assertEqual([column for column, _, _ in narrow], ["stage", "status", "try", "worker", "verifier"])
                row = pane.card_row_text(cards[1], " ", 60, "verifier", narrow)
                self.assertIn("Astra", row)
                self.assertIn("Opus", row)
                self.assertNotIn("GPT-", row)
                self.assertNotIn("57%", row)
                self.assertTrue(all(len(pane.card_row_text(c, " ", 60, live.get(c["id"]), narrow)) <= 60
                                    for c in cards))

    def test_tight_card_table_keeps_accounting_when_it_fits_and_labels_the_active_seat(self):
        cards = [dict(id="stage-worker", state="in progress", total=None, percent=None, attempts=1,
                      ceiling=10, worker="GPT-6.2 Astra M", verifier="Opus 5.5 xH"),
                 dict(id="stage-verifier", state="in progress", total=None, percent=None, attempts=2,
                      ceiling=10, worker="GPT-6.2 Sol M", verifier="Sonnet 5.5 M")]
        live = {"stage-worker": "fixer", "stage-verifier": "referee"}
        for pane in PANES:
            with self.subTest(module=pane):
                layout = pane.card_layout(cards, live, 64)
                self.assertEqual([column for column, _, _ in layout], ["stage", "status", "try", "worker", "verifier"])
                self.assertIn("Opus 5.5 xH", pane.card_row_text(cards[0], "›", 64, "fixer", layout))
                populated = [dict(card, total=8400000, percent=72) for card in cards]
                layout = pane.card_layout(populated, live, 64)
                self.assertEqual([column for column, _, _ in layout],
                                 ["stage", "status", "try", "worker", "verifier", "tokens", "est"])
                self.assertFalse(layout.labelled)
                line = pane.card_row_text(populated[0], "›", 64, "fixer", layout)
                for text in ("Astra M", "Opus xH", "8.4M", "72%"):
                    self.assertIn(text, line)

                wide_layout = pane.card_layout(populated, live, 140)
                starts = {column: x for column, x, _ in wide_layout}
                edge_room = starts["worker"] + len("V: Sonnet M")
                edge = pane.edge_card_columns(wide_layout, edge_room, populated[1], "referee")
                edge_line = pane.card_row_text(populated[1], "›", edge_room, "referee", edge)
                self.assertTrue(edge_line.endswith("V: Sonnet M"), edge_line)
                self.assertIn("2/10", edge_line)
                self.assertLessEqual(len(edge_line), edge_room)

                layout = pane.card_layout(cards, live, 45)
                self.assertEqual([column for column, _, _ in layout], ["stage", "status", "try", "seat"])
                for card, tag in zip(cards, ("W: Astra M", "V: Sonnet M")):
                    screen = Mock()
                    blue = 1 << 20
                    role = live[card["id"]]
                    pane.paint_card_row(screen, 0, 0, card, "›", 45, role, layout, {curses.COLOR_BLUE: blue}, 0)
                    self.assertIn((0, layout[-1][1], tag, blue), [call.args for call in screen.addstr.call_args_list])
                detail = " ".join(pane.card_detail_lines(populated[1], 45))
                for value in ("2/10", "8400000 tok", "72%", "GPT-6.2 Sol M", "Sonnet 5.5 M"):
                    self.assertIn(value, detail)

    def test_card_models_are_blue_at_work_and_green_once_done(self):
        blue, green = 1 << 20, 1 << 21
        card = dict(id="227-reaper", state="in progress", total=1, percent=1, attempts=1,
                    worker="GPT-6.2 Astra", verifier="Opus 5.5")
        done = dict(card, id="224-done", state="completed")
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                palette = {pane.curses.COLOR_BLUE: blue, pane.curses.COLOR_GREEN: green}
                layout = pane.card_layout([card, done], {"227-reaper": "verifier"}, 100)
                for row, live, expected in ((card, "verifier", {"GPT-6.2 Astra": green, "Opus 5.5": blue}),
                                            (card, "worker", {"GPT-6.2 Astra": blue}),
                                            (done, None, {"GPT-6.2 Astra": green, "Opus 5.5": green})):
                    screen = Mock()
                    pane.paint_card_row(screen, 0, 0, row, " ", 100, live, layout, palette, 0)
                    styles = {call.args[2]: call.args[3] for call in screen.addstr.call_args_list}
                    for model, ink in expected.items():
                        self.assertEqual(styles[model], ink)

    def test_card_figures_carry_their_own_labels_and_keep_the_figures_as_the_pane_narrows(self):
        card = dict(id="84-background-refresh", state="in progress", total=3300000, percent=72, attempts=2,
                    ceiling=10, worker="Opus 5.5 H", verifier="GPT-6.1 Sol H")
        waiting = dict(card, id="85-next", state="pending", total=None, percent=None, attempts=0)
        live = {card["id"]: "worker"}
        figures = ("2/10", "Opus 5.5 H", "GPT-6.1 Sol H", "3.3M", "72%")
        for pane in PANES:
            with self.subTest(module=pane):
                def table(width):
                    layout = pane.card_layout([card, waiting], live, width)
                    return layout, pane.card_row_text(card, " ", width, "worker", layout)

                needed = next(width for width in range(40, 200) if len(table(width)[0].labelled) == 2)
                seen = []
                for width in range(needed, 40, -1):
                    layout, row = table(width)
                    self.assertLessEqual(len(row), width)
                    if seen[-1:] != [sorted(layout.labelled)]:
                        seen.append(sorted(layout.labelled))
                    if layout.labelled or all(figure in row for figure in figures):
                        self.assertTrue(all(figure in row for figure in figures), (width, row))
                        self.assertEqual("try 2/10" in row, "try" in layout.labelled)
                        self.assertEqual("72% est" in row, "est" in layout.labelled)
                        self.assertIn(card["id"], row)
                # The words go one at a time, and every figure outlasts both of them.
                self.assertEqual(seen, [["est", "try"], ["est"], []])
                bare = next(width for width in range(needed, 40, -1) if not table(width)[0].labelled)
                self.assertTrue(all(figure in table(bare)[1] for figure in figures))
                self.assertFalse(table(bare)[0].compact)

                layout, row = table(needed)
                self.assertNotIn("est", pane.card_row_text(waiting, " ", needed, None, layout))
                self.assertNotIn("try", pane.card_row_text(waiting, " ", needed, None, layout))
                screen = Mock()
                pane.paint_card_row(screen, 0, 0, card, " ", needed, "worker", layout, {}, 0)
                starts = {column: x + size for column, x, size in layout}
                dim = {call.args[2]: call.args[1] for call in screen.addstr.call_args_list
                       if call.args[3] & curses.A_DIM}
                self.assertEqual(dim, {"try": starts["try"] - len("try 2/10"), "est": starts["est"] - len("est")})

                long_card = dict(card, id="84-a-stage-identifier-a-good-deal-longer-than-thirty")
                for width in range(60, 140):
                    layout = pane.card_layout([long_card], {}, width)
                    if layout.labelled:
                        self.assertIn(long_card["id"], pane.card_row_text(long_card, " ", width, None, layout))

                wide = pane.card_layout([card, waiting], {card["id"]: "verifier"}, 140)
                for room in range(8, 141):
                    edge = pane.edge_card_columns(wide, room, card, "verifier")
                    screen = Mock()
                    pane.paint_card_row(screen, 0, 0, card, " ", room, "verifier", edge, {}, 0)
                    for call in screen.addstr.call_args_list:
                        self.assertLessEqual(call.args[1] + len(call.args[2]), room, (room, call.args))

    def test_one_layout_serves_every_run_and_no_table_has_a_header(self):
        long_card = dict(id="01-a-considerably-longer-stage", state="completed", total=1, percent=1,
                         attempts=1, worker="Claude Fable 5.2", verifier="GPT-6.1 Sol", target="a")
        short_card = dict(long_card, id="05-x", state="pending", target="b")
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                layout = pane.card_layout([long_card, short_card], {}, 100)
                starts = {column: x for column, x, _ in layout}
                for card in (long_card, short_card):
                    text = pane.card_row_text(card, " ", 100, None, layout)
                    self.assertEqual(text[starts["status"]:].split()[0], pane.card_status(card)[0])
                alone = pane.card_layout([short_card], {}, 100)
                self.assertNotEqual({c: x for c, x, _ in alone}, starts)

    def test_run_card_rows_carry_models_and_the_attempt_ceiling(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "state").mkdir()
            (repo / "stage-cards").mkdir()
            (repo / "stage-cards/01-a.md").write_text("# Stage card 01-a: A\n\n- **Recovery attempts:** 10\n"
                                                       "- **Recovery attempt:** 1\n\n## Objective\nDo A.\n")
            (repo / "state/state.yaml").write_text(
                "stages:\n  - id: 01-a\n    run_id: run-x\n    status: pending\n"
                "    worker: GPT-6.2 Sol <gpt-6-2-sol@local>\n    verifier: Claude Opus 5.5 <claude-opus-5-5@local>\n")
            for runs in (als_runs, packaged_runs):
                with self.subTest(module=runs.__name__):
                    rows, _ = runs.run_card_rows(repo, "run-x")
                    self.assertEqual((rows[0]["worker"], rows[0]["verifier"], rows[0]["ceiling"]),
                                     ("GPT-6.2 Sol", "Opus 5.5", 10))

    def test_a_running_worker_counts_as_an_attempt_before_its_receipt_lands(self):
        def stage(**fields):
            return dict(dict(id="01-a", run_id="run-x", status="in_progress",
                             started_at="2026-12-07T16:49:08Z", worker_pid=20407), **fields)

        first_receipt = dict(stage_id="01-a", role="worker", ts="2026-12-07T16:55:54Z",
                             total_tokens=10, input_tokens=5, output_tokens=5, identity="W")
        cases = [
            ("first attempt running", stage(), [], 1),
            ("worker receipted, pid not yet cleared", stage(), [first_receipt], 1),
            ("verifier running", stage(worker_pid=None), [first_receipt], 1),
            ("second attempt running", stage(started_at="2026-12-07T17:20:00Z"), [first_receipt], 2),
            ("pending", stage(status="pending", worker_pid=None), [], 0),
        ]
        for runs in (als_runs, packaged_runs):
            for name, queued, receipts, attempts in cases:
                with self.subTest(module=runs.__name__, case=name), tempfile.TemporaryDirectory() as tmp:
                    repo = Path(tmp)
                    self._write_cost_log(repo, receipts)
                    (repo / "state/state.yaml").write_text(json.dumps({"stages": [queued]}))
                    rows, _ = runs.run_card_rows(repo, "run-x")
                    self.assertEqual(rows[0]["attempts"], attempts)

    def test_orchestrators_read_the_wake_registry_and_say_who_is_listening(self):
        now = 1000.0
        state = dict(version=1, enabled=True, owners={
            "fleet": dict(family="codex", session="f-1", expires_at=now + 60, closed=False),
            "/tmp/repo-a": dict(family="claude", session="a-1", expires_at=now + 60, closed=True),
            "/tmp/repo-b": dict(family="claude", session="b-1", expires_at=now - 1, closed=False),
            "broken": "nope"})
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "wakeups").mkdir()
            (Path(tmp) / "wakeups/state.json").write_text(json.dumps(state))
            with patch.dict(os.environ, {"AUTOMETTA_HOME": tmp}):
                for runs in (als_runs, packaged_runs):
                    with self.subTest(module=runs.__name__):
                        found = runs.orchestrators(now)
                        self.assertEqual(found["fleet"], dict(family="codex", session="f-1", listening=True))
                        self.assertFalse(found[os.path.realpath("/tmp/repo-a")]["listening"])
                        self.assertFalse(found[os.path.realpath("/tmp/repo-b")]["listening"])
                        self.assertNotIn("broken", found)
                (Path(tmp) / "wakeups/state.json").write_text(json.dumps(dict(state, enabled=False)))
                self.assertFalse(packaged_runs.orchestrators(now)["fleet"]["listening"])
            with patch.dict(os.environ, {"AUTOMETTA_HOME": tmp + "/missing"}):
                self.assertEqual(packaged_runs.orchestrators(now), {})

    def test_a_registered_session_finds_its_chat_and_prefers_the_tmux_row(self):
        claude = dict(key="cl", name="gen-cl", tmux={"session": "gen-cl"})
        hook_only = dict(key="hook", name="orch-cxa 03-12", tmux=None)
        codex_pane = dict(key="pane", name="orch-cxa", tmux={"session": "orch-cxa"})
        records = {"cl": dict(session_id="s-claude"),
                   "hook": dict(session_id="s-codex", session_name="orch-cxa 03-12"),
                   "pane": dict(source="codex")}
        agents = [claude, hook_only, codex_pane]
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                self.assertEqual(pane.registered_chat("s-claude", agents, records), "cl")
                self.assertEqual(pane.registered_chat("s-codex", agents, records), "pane")
                self.assertEqual(pane.registered_chat("s-codex", [hook_only], records), "hook")
                # A renamed Codex thread keeps its pane's tmux session but titles the pane anew.
                renamed = dict(key="renamed", name="Confirm run readiness", tmux=None)
                titled = dict(key="titled", name="batch-orch-cxa",
                              tmux={"session": "batch-orch-cxa", "title": "Confirm run readiness | batch"})
                named = dict(records, renamed=dict(session_id="s-new", session_name="Confirm run readiness"))
                self.assertEqual(pane.registered_chat("s-new", [renamed, titled], named), "titled")
                working = dict(titled, tmux=dict(titled["tmux"], title="⠧ Confirm run readiness | batch"))
                self.assertEqual(pane.registered_chat("s-new", [renamed, working], named), "titled")
                self.assertIsNone(pane.registered_chat("gone", agents, records))

    def test_a_lapsed_fleet_orchestrator_without_a_chat_is_not_listed(self):
        chat = dict(key="pane", name="orch-cxa", status="idle", section="agents", tmux={"session": "orch-cxa"})
        for pane in (als_pane, packaged_pane):
            for listening, has_chat, shown in ((False, False, False), (True, False, True),
                                               (False, True, True), (True, True, True)):
                with self.subTest(pane=pane.__name__, listening=listening, has_chat=has_chat):
                    owner = dict(family="codex", session="01a24aa4-0000", listening=listening)
                    row = pane.orchestrator_row("fleet", owner, chat if has_chat else None, {})
                    tree = pane.run_tree([], {}, {}, {"fleet": row})
                    self.assertEqual(tree, [row] if shown else [])

    def test_orchestrators_sit_in_the_autometta_section_and_enter_jumps_to_their_chat(self):
        chat = dict(key="pane", name="orch-cxa", status="idle", section="agents",
                    tmux={"session": "orch-cxa"})
        run_row = dict(key="run", name="repo-r · 228", status="verifier", section="runs", repo="/repo-r")
        owners = {"fleet": dict(family="codex", session="s-1", listening=True, chat="pane"),
                  os.path.realpath("/repo-r"): dict(family="codex", session="s-1", listening=False, chat="pane"),
                  "/elsewhere": dict(family="claude", session="s-9", listening=True, chat=None)}
        pages = dict(agents=[chat], runs=[run_row], alerts=[], failures=[], orchestrators=owners)
        records = {"pane": dict(source="codex"), "run": dict(repo="/repo-r", run_id="run-x")}
        card = dict(key=("/repo-r", "run-x", "01-a"), id="01-a", state="pending", total=None, percent=None,
                    attempts=0, path=None)
        for pane in (als_pane, packaged_pane):
            down, up, left = curses.KEY_DOWN, curses.KEY_UP, curses.KEY_LEFT
            screen = Mock()
            screen.getmaxyx.return_value = (24, 90)
            keys = iter([down, 10, down, 10, down, up, curses.KEY_MOUSE, 10, left, ord("q")])
            frames = []
            mouse = Mock()

            def read_key():
                frames.append([c.args for c in screen.addstr.call_args_list])
                screen.addstr.reset_mock()
                key = next(keys)
                if key == curses.KEY_MOUSE:
                    y = next(args[0] for args in frames[-1] if args[2] == "orchestrator")
                    mouse.return_value = (0, 6, y, 0, curses.BUTTON1_CLICKED)
                return key

            screen.getch.side_effect = read_key
            with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                 patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane.curses, "getmouse", mouse), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
                 patch.object(pane, "unfold_new_live_runs", new=keep_folded), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "paint_window", return_value={}), \
                 patch.object(pane, "run_card_rows", return_value=([card], None)), \
                 patch.object(pane, "focus_session", return_value="") as focus:
                pane.run(screen)

            def find(frame, prefix):
                return next((args for args in frame if str(args[2]).startswith(prefix)), None)

            def rules(frame):
                return {args[0]: args[1] for args in frame if str(args[2]).startswith("─" * 10)}

            with self.subTest(module=pane.__name__):
                folded = frames[0]
                fleet, run_at = find(folded, "fleet orch · orch-cxa"), find(folded, "repo-r")
                self.assertIsNone(find(folded, "orchestrator"))
                self.assertEqual(rules(folded)[fleet[0] + 1], 2)
                self.assertEqual(run_at[2], "repo-r")
                self.assertEqual(rules(folded)[run_at[0] + 1], 2)
                self.assertFalse(any("elsewhere" in str(args[2]) for args in folded))

                unfolded = frames[4]
                run_at, role = find(unfolded, "repo-r"), find(unfolded, "orchestrator")
                self.assertIsNone(find(unfolded, "    stage"))
                self.assertIsNone(find(unfolded, "┄"))
                below = next(args for args in unfolded if args[0] == role[0] and args[2] == "orch-cxa")
                last_card = find(unfolded, "  · 01-a")
                self.assertEqual([below[0], last_card[0]], [run_at[0] + 1, run_at[0] + 2])
                self.assertEqual(below[1], last_card[1] + 4)
                self.assertEqual(below[3] & pane.curses.A_DIM, pane.curses.A_DIM)
                self.assertIn("not listening", [args[2] for args in unfolded])
                self.assertIsNone(find(unfolded, "run-x"))
                self.assertEqual(rules(unfolded)[last_card[0] + 1], 2)

                self.assertEqual(find(frames[5], "›")[0], below[0])
                self.assertEqual(find(frames[7], "›")[0], below[0])
                self.assertEqual([call.args[0]["key"] for call in focus.call_args_list], ["pane", "pane"])
                self.assertEqual(find(frames[9], "›")[0], find(frames[9], "repo-r")[0])
                self.assertIsNone(find(frames[9], "  · 01-a"))
                self.assertIsNone(find(frames[9], "orchestrator"))

    def test_repo_orchestrator_follows_the_first_unfolded_run_of_its_repo(self):
        repo = os.path.realpath("/repo-r")
        first, second = dict(key="first", name="first"), dict(key="second", name="second")
        a, b = (repo, "first"), (repo, "second")
        records = {row["key"]: dict(repo=repo, run_id=row["key"]) for row in (first, second)}
        cards = {a: [dict(key="card-a")], b: [dict(key="card-b")]}
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                owner = dict(key="orch")
                for expanded, order, run in (
                    (cards, ["first", "orch", "card-a", "second", "card-b"], a),
                    ({b: cards[b]}, ["first", "second", "orch", "card-b"], b),
                ):
                    tree = pane.run_tree([first, second], records, expanded, {repo: owner})
                    self.assertEqual([row["key"] for row in tree], order)
                    self.assertEqual(owner["run"], run)

    def test_orchestrator_layout_clips_its_name_and_keeps_its_own_colour_and_chat_status(self):
        name = "An orchestrator chat with a long descriptive name"
        card = dict(id="01-a", state="pending", total=None, percent=None, attempts=0)
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__), \
                 patch.object(curses, "has_colors", return_value=True), \
                 patch.object(curses, "use_default_colors"), patch.object(curses, "init_pair"), \
                 patch.object(curses, "color_pair", side_effect=lambda pair: pair << 8), \
                 patch.object(curses, "COLORS", 256, create=True), \
                 patch.object(curses, "COLOR_PAIRS", 256, create=True):
                palette = pane.terminal_palette()
                ink = palette[pane.ORCHESTRATOR_COLOUR]
                card_colours = {state[2] for state in (*pane.CARD_STATES.values(), *pane.STATES.values())}
                self.assertNotIn(ink, {palette[colour] for colour in card_colours | {curses.COLOR_BLUE}})

                width = 64
                room = width - 3
                layout = pane.card_layout([card], {}, room, stage_names=[name])
                starts = {column: 2 + x for column, x, _ in layout}
                screen = Mock()

                def put(y, x, text, style, limit=None):
                    if limit is None or limit > 0:
                        screen.addstr(y, x, text if limit is None else pane.fit(text, limit), style)

                row = dict(name=name, status="waiting_input", listening=True)
                pane.paint_orchestrator_row(put, 0, 2, row, "4h25m", room, layout, ink)
                line = painted(screen, width)[0]
                self.assertEqual(line[4], "?")
                self.assertIn("…", line[starts["stage"]:starts["status"]])
                self.assertTrue(line[starts["status"]:].startswith("orchestrator"))
                self.assertTrue(line.endswith("4h25m  reply"))
                self.assertEqual(len(line), width - 1)
                self.assertTrue(all(call.args[3] == ink for call in screen.addstr.call_args_list))

    def test_narrow_card_title_reserves_room_for_status_on_a_missing_card(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane):
                title = pane.card_title("05-keep-unfinished-runs-visible", "pending", 33)
                self.assertIn("pending", title)

    def test_back_keys_go_back_one_level_and_never_quit(self):
        run_row = dict(key="run", name="repo · 01", status="worker", repo="/repo", section="runs", waiting=False)
        pages = {"agents": [], "runs": [run_row], "alerts": [], "failures": []}
        records = {"run": dict(repo="/repo", run_id="run-1", stage="01-a", source="cc")}
        for pane in (als_pane, packaged_pane):
            for back in (27, ord("b"), pane.curses.KEY_BACKSPACE, 127, pane.curses.KEY_DC):
                with self.subTest(module=pane.__name__, key=back):
                    screen = Mock()
                    screen.getmaxyx.return_value = (24, 80)
                    headings = []
                    keys = iter([ord("r"), back, back, ord("q")])

                    def read_key():
                        headings.append(next(call.args[2] for call in screen.addstr.call_args_list
                                             if call.args[0] == 0))
                        screen.addstr.reset_mock()
                        return next(keys)

                    screen.getch.side_effect = read_key
                    with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                         patch.object(pane.curses, "has_colors", return_value=False), \
                         patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
                         patch.object(pane, "tmux_sessions", return_value=({}, set())):
                        pane.run(screen)
                    self.assertEqual([heading.split()[0] for heading in headings],
                                     ["AGENTS", "RUNS", "AGENTS", "AGENTS"])

    def test_chat_turns_shrink_injected_skills_and_markup(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                prompt = ("<skill>\n<name>handoff</name>\n<path>/skills/handoff/SKILL.md</path>\n"
                          "---\nname: handoff\n---\n# Handoff\n</skill>\nplease **wrap** up")
                self.assertEqual(pane.tidy_turn(prompt), "[skill: handoff]\nplease wrap up")
                reply = ("Updated [HANDOFF.md](/repo/HANDOFF.md).\n\n> **Status:** idle\n"
                         "<oai-mem-citation>\nMEMORY.md:1\n</oai-mem-citation>")
                self.assertEqual(pane.tidy_turn(reply), "Updated HANDOFF.md.\n\nStatus: idle")
                code = "Edit __init__.py for Vec<u8> and <div>\n#!/bin/sh\n>= 3 runs\n# Plan\n> quoted"
                self.assertEqual(pane.tidy_turn(code),
                                 "Edit __init__.py for Vec<u8> and <div>\n#!/bin/sh\n>= 3 runs\nPlan\nquoted")
                self.assertEqual(pane.tidy_turn("<command-name>/clear</command-name>\n"
                                                "<command-message>clear</command-message>\n<command-args></command-args>"),
                                 "/clear")
                lines = pane.turn_paragraphs("one two three four five six\nseven", 12, 2)
                self.assertEqual(lines, ["  one two", "  three …"])

    def test_help_lists_keys_in_one_column_and_hides_autometta_keys_without_it(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                rows = pane.help_rows(pane.PAGE_HELP["agents"], 80, False)
                text = [" ".join(segment[1] for segment in row) for row in rows]
                self.assertIn("EVERYDAY KEYS", text)
                everyday = [line[0][1] for line in rows if line and line[0][0] == 2]
                self.assertEqual(everyday[everyday.index("t") + 1], "c")
                for hint in ("c:chat on", "[c]hat", "c:chat off"):
                    self.assertIn(hint, " ".join(text))
                self.assertFalse(any(row[:1] and row[0][1] in ("r", "a", "o") for row in rows))
                columns = {row[1][0] for row in rows if len(row) == 2}
                self.assertEqual(len(columns), 1)
                with_autometta = pane.help_rows(pane.PAGE_HELP["agents"], 80, True)
                self.assertTrue(any(row[:1] and row[0][1] == "o" for row in with_autometta))

    def test_paging_keys_move_by_page_half_page_and_to_either_end(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                curses = pane.curses
                cases = {curses.KEY_NPAGE: 30, ord(" "): 30, curses.KEY_PPAGE: 10, 4: 25, 21: 15,
                         ord("g"): 0, curses.KEY_HOME: 0, ord("G"): 99, curses.KEY_END: 99}
                for key, expected in cases.items():
                    self.assertEqual(pane.page_offset(key, 20, 10, 99), expected)
                self.assertTrue(set(cases) <= set(pane.PAGE_KEYS))

    def test_cards_show_a_live_dispatch_as_the_main_list_does(self):
        card = dict(id="88-judges", state="in progress", total=None, percent=None, attempts=0)
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                self.assertEqual(pane.card_status(card, "worker")[0], "worker")
                text = pane.card_row_text(card, "›", 80, "worker")
                self.assertTrue(text.startswith("› ● 88-judges  worker"))
                self.assertIn("running", pane.card_row_text(card, "›", 80))
                pending = dict(card, state="pending")
                self.assertEqual(pane.card_status(pending)[:2], ("pending", "·"))
                self.assertEqual(pane.card_status(dict(card, state="completed"))[:2], ("done", "✓"))
                run = dict(key="run", name="demo · 88", status="verifier", section="runs")
                target = ("/r", "run-x", "demo · 88")
                tree = [dict(row, key=("card", row["state"]), section="cards", target=target, name=row["id"], live=live)
                        for row, live in ((card, "verifier"), (pending, None))]
                pages = dict(agents=[], runs=[run], alerts=[], failures=[], tree=tree)
                for page in ("agents", "runs"):
                    screen = Mock()
                    screen.getmaxyx.return_value = (12, 80)
                    pane.draw(screen, [run, *tree], 1, {"run": dict(repo="/r", run_id="run-x")}, "", "", {}, pages, page)
                    self.assertTrue(any(line.startswith("›   ● 88-judges  verify")
                                        for line in painted(screen, 80).values()), page)

    def test_a_count_before_a_move_repeats_it(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                self.assertEqual(pane.count_digit(0, ord("3")), 3)
                self.assertEqual(pane.count_digit(1, ord("0")), 10)
                self.assertIsNone(pane.count_digit(0, ord("0")))
                self.assertIsNone(pane.count_digit(3, ord("j")))
                self.assertEqual(pane.count_digit(999, ord("9")), 999)
                rows = [dict(key=f"r{i}", name=f"r{i}", status="idle", section="agents", tmux={"session": f"r{i}"})
                        for i in range(6)]
                pages = {"agents": rows, "runs": [], "alerts": [], "failures": []}
                screen = Mock()
                screen.getmaxyx.return_value = (20, 80)
                chosen = []
                keys = iter([ord("h"), ord("3"), ord("j"), ord("1"), ord("2"), ord("j"), ord("2"),
                             pane.curses.KEY_UP, ord("q")])

                def read_key():
                    chosen.append(next(call.args[0] for call in screen.addstr.call_args_list
                                       if call.args[1] == 0 and call.args[2] == "›"))
                    screen.addstr.reset_mock()
                    return next(keys)

                screen.getch.side_effect = read_key
                with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                     patch.object(pane.curses, "has_colors", return_value=False), \
                     patch.object(pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())):
                    pane.run(screen)
                # Rows start on line 1: after h, 3j, 12j (clamped), then 2↑.
                self.assertEqual([chosen[i] for i in (1, 3, 6, 8)], [1, 4, 6, 4])

    def test_v_opens_the_card_read_only_in_vim_when_there_is_one(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__), tempfile.TemporaryDirectory() as tmp:
                card = Path(tmp) / "88.md"
                card.write_text("# Card\n")
                with patch.object(pane, "card_viewer", return_value=None):
                    self.assertIn("No nvim or vim", pane.view_card(card))
                with patch.object(pane, "card_viewer", return_value="/bin/vim"), \
                     patch.object(pane, "run_in_terminal", return_value=0) as terminal:
                    self.assertEqual(pane.view_card(card), "")
                    self.assertEqual(pane.view_card(Path(tmp) / "missing.md"), "No card file to open")
                terminal.assert_called_once_with(["/bin/vim", "-R", str(card)])
                self.assertEqual(pane.card_path((tmp, "run", "label"), dict(path="88.md")), card)
                self.assertIsNone(pane.card_path(None, dict(path="88.md")))

    def test_runs_repo_tree_groups_by_path_and_keeps_nested_rows(self):
        fleet = dict(key="fleet", section="agents", orch="fleet")
        owner = dict(key="owner", section="agents", run=("/alpha/service", "same"))
        card = dict(key="card", section="cards", target=("/alpha/service", "same"))
        live = dict(key="live", name="service live", section="runs")
        another_dispatch = dict(live, key="another")
        newer = dict(key="newer", name="service newer", section="finished")
        older = dict(key="older", name="service older", section="finished")
        records = {
            "live": dict(repo="/alpha/service", run_id="same", card_ids=("01-a", "02-b")),
            "another": dict(repo="/alpha/service", run_id="same", card_ids=("01-a", "02-b")),
            "newer": dict(repo="/beta/service", run_id="same", card_ids=("03-one-card",)),
            "older": dict(repo="/alpha/service", run_id="past", card_ids=("04-past-card",)),
        }
        tree = packaged_pane.RunRepoTree()
        flat = [fleet, live, owner, card, another_dispatch, newer, older]
        rows = tree.project(flat, records)
        alpha = tree.heading("/alpha/service")
        beta = tree.heading("/beta/service")
        self.assertEqual([row["key"] for row in rows], ["fleet", alpha, "live", "owner", "card", "older", beta, "newer"])
        self.assertEqual([(rows[i]["name"], rows[i]["run_count"]) for i in (1, 6)],
                         [("service · alpha", 2), ("service · beta", 1)])
        self.assertEqual([rows[i]["name"] for i in (2, 5, 7)], ["2 cards", "04 past card", "03 one card"])
        tree.closed.add(alpha)
        self.assertEqual([row["key"] for row in tree.project(flat, records)], ["fleet", alpha, beta, "newer"])
        self.assertEqual(tree.first[alpha], "live")
        self.assertEqual(tree.parents["card"], alpha)

    def test_runs_repo_tree_keys_and_run_selection_after_refresh(self):
        keys = "rtk", (10, curses.KEY_RIGHT, curses.KEY_RIGHT), "?", (
            curses.KEY_RIGHT, curses.KEY_LEFT, curses.KEY_LEFT), "t", "t", "g10j10G"
        keys = [key for group in keys for key in (map(ord, group) if isinstance(group, str) else group)]
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, {"XDG_STATE_HOME": state}):
                    frames, _, _ = replay_runs(pane, keys, refresh_live_as="new-dispatch")
                selected = [chosen(frame) for frame in frames]
                self.assertIn("project", selected[1])
                self.assertIn("2 cards", selected[2])
                self.assertRegex(selected[3], r"project · 2 runs \(\d\)")
                self.assertIn("▸", selected[4])
                self.assertIn("▾", selected[5])
                self.assertIn("worker", selected[6])
                self.assertEqual(selected[6], selected[7])
                self.assertTrue(any("01-a" in line for line in frames[8].values()))
                self.assertFalse(any("01-a" in line for line in frames[9].values()))
                self.assertRegex(selected[10], r"project · 2 runs \(\d\)")
                self.assertIn("project", selected[11])
                self.assertIn("worker", selected[12])
                self.assertIn("archive · 1 run (1)", selected[13])
                self.assertIn("done", selected[16])
                self.assertIn("done", selected[19])

    def test_minus_folds_everything_and_plus_unfolds_headings_and_live_runs(self):
        keys = [ord(key) for key in "rtj-+tjj-+=-" "r" "+-g"]
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, {"XDG_STATE_HOME": state}):
                    frames, _, _ = replay_runs(pane, keys)

                def shows(frame, text):
                    return any(text in line for line in frame.values())

                tree_shut, tree_open = frames[4], frames[5]
                self.assertTrue(shows(tree_shut, "▸ archive · 1 run (1)") and shows(tree_shut, "▸ project · 2 runs (2)"))
                self.assertFalse(shows(tree_shut, "2 cards"))
                # The selected finished run is hidden, so its heading takes the selection.
                self.assertIn("▸ project · 2 runs (2)", chosen(tree_shut))
                self.assertTrue(shows(tree_open, "▾ archive · 1 run (1)") and shows(tree_open, "▾ project · 2 runs ("))
                self.assertIn("▾ project · 2 runs (", chosen(tree_open))
                # Only the live run's cards open: finished runs stay folded.
                self.assertTrue(shows(tree_open, "01-a") and shows(tree_open, "02-b"))
                self.assertEqual(sum("0" in line and "-" in line and ("01-a" in line or "02-b" in line)
                                     for line in tree_open.values()), 2)

                on_card, flat_shut, flat_open = frames[8], frames[9], frames[10]
                self.assertIn("02-b", chosen(on_card))
                self.assertFalse(shows(flat_shut, "01-a"))
                self.assertIn("project · 2 cards (1)", chosen(flat_shut))
                self.assertTrue(shows(flat_open, "01-a"))
                self.assertIn("project · 2 cards (1)", chosen(flat_open))
                self.assertTrue(shows(frames[11], "01-a"))
                self.assertFalse(shows(frames[12], "01-a"))

                agents_open, agents_shut = frames[14], frames[15]
                self.assertTrue(agents_open[0].startswith("AGENTS"))
                self.assertTrue(shows(agents_open, "01-a"))
                self.assertFalse(shows(agents_shut, "01-a"))
                for page in ("agents", "runs"):
                    rows = pane.help_rows(pane.PAGE_HELP[page], 80, True)
                    self.assertIn("-  +", [row[0][1] for row in rows if len(row) == 2])

    def test_runs_help_describes_the_tree_and_no_cards_page_or_dashboard(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane.__name__):
                self.assertNotIn("cards", pane.PAGE_HELP)
                rows = pane.help_rows(pane.PAGE_HELP["runs"], 80, True)
                keys = [row[0][1] for row in rows if len(row) == 2]
                text = " ".join(segment[1] for row in rows for segment in row)
                self.assertIn("Enter", keys)
                self.assertIn("← h", keys)
                self.assertNotIn("f", keys)
                self.assertIn("→ l", keys)
                self.assertIn("t", keys)
                for gone in ("dashboard", "Cards page", "line 2"):
                    self.assertNotIn(gone, text)
                for kept in ("toggle a run's cards", "every finished run",
                             "nvim or vim", "fold the cards onto their run"):
                    self.assertIn(kept, text)

    def test_card_reader_help_is_defined_and_restores_navigation(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(module=pane):
                screen = Mock()
                screen.getmaxyx.return_value = (18, 60)
                screen.getch.return_value = 27
                pane.show_help(screen, "card")
                self.assertTrue(any("Help" in call.args[2] for call in screen.addstr.call_args_list))

    def test_main_list_right_and_enter_follow_the_selected_row_kind(self):
        ghost = dict(key="ghost", name="ghost", status="working", section="agents")
        real = dict(key="real", name="real", status="working", tmux={"session": "real"}, section="agents")
        run_r = dict(key="run_r", name="run_r", status="working", section="runs")
        failure = dict(key="fail1", repo="/svc", kind="failed", stage="9-x", summary="boom",
                       body="boom\ndetail", section="failures")
        pages = dict(agents=[ghost, real], runs=[run_r], alerts=[], failures=[failure])
        records = {"run_r": dict(repo="/svc", run_id="rid"), "ghost": dict(source="codex")}
        sessions = {"1": dict(name="real", attached="0", windows={"%1": ("%1", 0, 0, 80, 24)})}
        card_row = dict(key="c1", id="83-arc", state="pending", total=None, percent=None, attempts=0)
        height, width = 24, 64

        for pane in (als_pane, packaged_pane):
            right, left = pane.curses.KEY_RIGHT, pane.curses.KEY_LEFT
            down, enter = pane.curses.KEY_DOWN, 10
            screen = Mock()
            screen.getmaxyx.return_value = (height, width)
            keys = iter([ord("u"), left, down, right, enter, pane.curses.KEY_UP, ord("u"), down,
                         right, left, enter, left,
                         down, right, ord("b"), ord("q")])
            footers, bodies, selections = [], [], []

            with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                 patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
                 patch.object(pane, "unfold_new_live_runs", new=keep_folded), \
                 patch.object(pane, "tmux_sessions", return_value=(sessions, set())), \
                 patch.object(pane, "paint_window", return_value={}), \
                 patch.object(pane, "run_card_rows", return_value=([card_row], None)), \
                 patch.object(pane.subprocess, "run") as run_proc, \
                 patch.object(pane.subprocess, "Popen") as popen, \
                 patch.object(pane, "draw", wraps=pane.draw) as draw:

                def read_key():
                    rows, selected = draw.call_args.args[1], draw.call_args.args[2]
                    calls = screen.addstr.call_args_list
                    footers.append(footer_of(painted(screen, width)))
                    bodies.append("\n".join(c.args[2] for c in calls))
                    selections.append(rows[selected]["key"])
                    screen.addstr.reset_mock()
                    return next(keys)

                screen.getch.side_effect = read_key
                pane.run(screen)

            with self.subTest(module=pane):
                self.assertIn("u:no tmux 1", footers[0])
                self.assertIn("u:", footers[1])
                # A chat without a provider session ID has no Enter action.
                for i in (3, 4, 5):
                    self.assertEqual(selections[i], "ghost")
                    self.assertIn("no tmux pane", footers[i])
                    self.assertNotIn("↵", footers[i])
                    self.assertNotIn("jump", footers[i])
                    self.assertNotIn("preview", footers[i])
                run_proc.assert_not_called()
                popen.assert_not_called()
                # A matched chat keeps its preview tip.
                self.assertEqual(selections[7], "real")
                self.assertIn("→ preview", footers[7])
                self.assertIn("u:no tmux 1", footers[7])
                # A run row offers its cards on Enter only; Right leaves the row unchanged.
                # Enter expands the cards under the run, and Left collapses them again.
                self.assertEqual(selections[8:13], ["run_r"] * 5)
                self.assertIn("↵", footers[8])
                self.assertIn("cards", footers[8])
                self.assertNotIn("→", footers[8])
                self.assertNotIn("dash", footers[8])
                self.assertNotIn("83-arc", bodies[10])
                self.assertIn("83-arc", bodies[11])
                self.assertNotIn("83-arc", bodies[12])
                # A failure row opens its panel on Right as on Enter, and Back closes it.
                self.assertEqual(selections[13:], ["fail1"] * 3)
                self.assertIn("inspect", footers[13])
                self.assertNotIn("detail", bodies[13])
                self.assertIn("back", footers[14])
                self.assertIn("detail", bodies[14])
                self.assertNotIn("detail", bodies[15])
                run_proc.assert_not_called()
                popen.assert_not_called()


class PopupJumpTests(unittest.TestCase):
    """Inside tmux 3.2 or later a jump opens a popup over the dashboard; otherwise it switches the client as before."""

    AGENTS, OWN = ["tmux", "-S", "/tmp/agents"], ["tmux", "-S", "/tmp/own"]
    ROW = dict(key="alpha", name="alpha", tmux=dict(socket="/tmp/agents", pane="%7", session="work"))
    SWITCH = [*AGENTS, "switch-client", "-c", "/dev/ttys009", "-t", "%7"]

    def setUp(self):
        self.enterContext(patch.dict(os.environ, TMUX_PANE="%9", TMUX="/tmp/own,1,0"))

    def popup(self, tmux, target):
        return popup_argv(tmux, f"env -u TMUX -u TMUX_PANE {' '.join(tmux)} attach-session -t {target}")

    def focus(self, pane, tmux, settings=None, row=None):
        with patch.object(subprocess, "run", tmux):
            return pane.focus_session(row or self.ROW, *([settings] if settings else []))

    def manage(self, pane, tmux, settings=None):
        sessions = {"$1": dict(name="cat", attached="1", windows={}, pane="%9"),
                    "$2": dict(name="work", attached="1", windows={}, pane="%7")}
        screen = Mock()
        screen.getmaxyx.return_value = (12, 60)
        keys = iter([10, ord("b")])
        footers = []

        def read_key():
            footers.append(next(c.args[2] for c in reversed(screen.addstr.call_args_list) if c.args[0] == 11))
            return next(keys)

        screen.getch.side_effect = read_key
        with patch.object(pane, "tmux_sessions", return_value=(sessions, {"$1"})), \
             patch.object(pane, "session_snapshot", return_value=([], {}, "")), \
             patch.object(pane, "paint_window", return_value={}), patch.object(subprocess, "run", tmux):
            pane.manage_sessions(screen, {}, preselect="work", **(dict(settings=settings) if settings else {}))
        return footers[-1]

    def test_the_nested_client_is_built_once_for_the_split_and_the_popup(self):
        self.assertEqual(packaged_pane.nested_attach(self.AGENTS, "%7"),
                         ["env", "-u", "TMUX", "-u", "TMUX_PANE", "tmux", "-S", "/tmp/agents", "attach-session", "-t", "%7"])
        screen = Mock()
        screen.getmaxyx.return_value = (18, 34)
        for pane in PANES:
            tmux = RecordingTmux(sessions={"%9": "$1 @1", "%7": "$2 @2"})
            with self.subTest(module=pane.__name__), patch.object(subprocess, "run", tmux), \
                 patch.object(packaged_pane, "nested_attach", return_value=["nested", "client"]) as built, \
                 patch.object(als_pane, "nested_attach", built), \
                 patch.object(packaged_pane, "pane_attach", return_value=["shell", "client"]) as held, \
                 patch.object(als_pane, "pane_attach", held):
                self.assertEqual(pane.split_session(self.ROW, screen), "Opened session in split")
                self.assertEqual(tmux.changes(), [[*self.AGENTS, "split-window", "-v", "-t", "%9", "shell", "client"]])
                held.assert_called_once_with(self.AGENTS, "%7")
                tmux.calls.clear()
                self.assertEqual(pane.focus_session(self.ROW), "")
                self.assertEqual(tmux.changes()[-1][-1], "nested client")

    def test_a_split_pane_drops_to_a_login_shell_when_its_client_detaches(self):
        with patch.dict(os.environ, {"SHELL": "/bin/echo"}):
            argv = packaged_pane.pane_attach(self.AGENTS, "%7")
        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
        with patch.object(packaged_tmux, "nested_attach", return_value=["/usr/bin/true"]), \
             patch.dict(os.environ, {"SHELL": "/bin/echo"}):
            ran = subprocess.run(packaged_pane.pane_attach(self.AGENTS, "%7"), capture_output=True, text=True)
        self.assertEqual(ran.stdout, "-l\n")
        # The script is the same for every pane: the shell and the client follow it as words of their own.
        self.assertEqual(argv[2:], [packaged_tmux.RUN_THEN_SHELL, "sh", "/bin/echo",
                                    *packaged_pane.nested_attach(self.AGENTS, "%7")])
        self.assertIs(packaged_pane.pane_attach, packaged_tmux.pane_attach)

    def test_the_version_is_read_as_major_and_minor_integers(self):
        for told, code, popups in (("tmux 3.8", 0, True), ("tmux 3.2", 0, True), ("tmux 3.2a", 0, True),
                                   ("tmux 3.10", 0, True), ("tmux next-3.4", 0, True), ("tmux 4.0", 0, True),
                                   ("tmux 10.0", 0, True), ("tmux 3.1", 0, False), ("tmux 3.1c", 0, False),
                                   ("tmux 2.9", 0, False), ("tmux 1.8", 0, False), ("tmux master", 0, False),
                                   ("", 0, False), ("tmux 3.8", 1, False)):
            tmux = RecordingTmux(version=told, version_code=code)
            with self.subTest(told=told, code=code), patch.object(subprocess, "run", tmux):
                self.assertIs(packaged_pane.tmux_has_popups(), popups)
                self.assertEqual(tmux.calls, [["tmux", "-V"]])
        with patch.object(subprocess, "run", side_effect=FileNotFoundError("tmux")):
            self.assertIs(packaged_pane.tmux_has_popups(), False)

    def test_enter_on_an_agent_selects_its_pane_then_opens_the_popup_on_its_socket(self):
        for pane in PANES:
            tmux = RecordingTmux()
            with self.subTest(module=pane.__name__):
                self.assertEqual(self.focus(pane, tmux), "")
                self.assertEqual(tmux.calls, [
                    [*self.AGENTS, "list-clients", "-t", "%9", "-F", "#{pane_id} #{client_activity} #{client_tty}"],
                    ["tmux", "-V"],
                    [*self.AGENTS, "display-message", "-p", "-t", "%9", "#{session_id}"],
                    [*self.AGENTS, "display-message", "-p", "-t", "%7", "#{session_id}"],
                    [*self.AGENTS, "select-window", "-t", "%7"],
                    [*self.AGENTS, "select-pane", "-t", "%7"],
                    [*self.AGENTS, *POPUP_SIZE],
                    self.popup(self.AGENTS, "%7"),
                ])

    def test_a_popup_that_fails_says_so_and_never_switches(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                tmux = RecordingTmux(failing=("display-popup",))
                self.assertEqual(self.focus(pane, tmux), "Could not open tmux popup")
                self.assertEqual(tmux.of("switch-client"), [])
                tmux = RecordingTmux(failing=("display-popup",))
                self.assertIn("Could not open tmux popup", self.manage(pane, tmux))
                self.assertEqual(tmux.of("switch-client"), [])
        tmux = RecordingTmux(failing=("display-popup",), created="$7")
        with patch.object(subprocess, "run", tmux):
            self.assertEqual(packaged_pane.open_chat_in_tmux(("codex", "chat"), {}), "Could not open tmux popup")
        self.assertEqual(tmux.of("switch-client"), [])

    def test_an_agent_jump_switches_as_before_when_a_popup_cannot_be_used(self):
        cases = dict(
            setting=(dict(), packaged_pane.Settings(tmux_jump="switch"), []),
            old_tmux=(dict(version="tmux 3.1c"), None, []),
            own_session=(dict(sessions={"%9": "$1", "%7": "$1"}), None, []),
            caller_unknown=(dict(sessions={"%7": "$2"}), None, []),
            target_unknown=(dict(sessions={"%9": "$1"}), None, []),
            no_window=(dict(failing=("select-window",)), None, [[*self.AGENTS, "select-window", "-t", "%7"]]),
            no_pane=(dict(failing=("select-pane",)), None, [[*self.AGENTS, "select-window", "-t", "%7"],
                                                           [*self.AGENTS, "select-pane", "-t", "%7"]]),
        )
        for pane in PANES:
            for name, (server, settings, attempted) in cases.items():
                tmux = RecordingTmux(**server)
                with self.subTest(module=pane.__name__, case=name):
                    self.assertEqual(self.focus(pane, tmux, settings), "")
                    self.assertEqual(tmux.changes(), [*attempted, self.SWITCH])
                    self.assertEqual(len(tmux.of("-V")), 0 if name == "setting" else 1)
            tmux = RecordingTmux(failing=("switch-client",), version="tmux 3.1")
            with self.subTest(module=pane.__name__, case="switch fails"):
                self.assertEqual(self.focus(pane, tmux), "Could not switch tmux panes")

    def test_an_agent_jump_without_a_client_on_this_pane_keeps_its_message(self):
        for pane in PANES:
            for clients in ("", "%8 900 /dev/ttys021\n"):
                tmux = RecordingTmux(clients=clients)
                with self.subTest(module=pane.__name__, clients=clients):
                    self.assertEqual(self.focus(pane, tmux), "Attach to this pane to jump")
                    self.assertEqual(tmux.changes(), [])
                    self.assertEqual(tmux.of("-V"), [])

    def test_manage_opens_the_session_in_a_popup_on_the_dashboards_own_server(self):
        for pane in PANES:
            for variable, asked in (("/tmp/own,1,0", []), ("", [("tmux", "display-message", "-p", "#{socket_path}")])):
                tmux = RecordingTmux(socket="/tmp/own")
                with self.subTest(module=pane.__name__, TMUX=variable), patch.dict(os.environ, TMUX=variable):
                    self.assertEqual(self.manage(pane, tmux), "? Help  Esc back  ↑↓ move  ↵ jump  x close  q quit")
                    self.assertEqual(tmux.calls, [
                        ["tmux", "-V"],
                        *map(list, asked),
                        [*self.OWN, "list-clients", "-t", "%9", "-F", "#{pane_id} #{client_activity} #{client_tty}"],
                        [*self.OWN, "display-message", "-p", "-t", "%9", "#{session_id}"],
                        [*self.OWN, "display-message", "-p", "-t", "$2", "#{session_id}"],
                        [*self.OWN, *POPUP_SIZE],
                        self.popup(self.OWN, "'$2'"),
                    ])

    def test_manage_switches_as_before_when_a_popup_cannot_be_used(self):
        cases = dict(
            setting=(dict(), packaged_pane.Settings(tmux_jump="switch")),
            old_tmux=(dict(version="tmux 2.9"), None),
            own_session=(dict(sessions={"%9": "$2", "$2": "$2"}), None),
            lookup_fails=(dict(sessions={"%9": "$1"}), None),
            no_client=(dict(clients="%8 900 /dev/ttys021\n"), None),
            no_socket=(dict(socket=""), None),
        )
        for pane in PANES:
            for name, (server, settings) in cases.items():
                tmux = RecordingTmux(**server)
                with self.subTest(module=pane.__name__, case=name), \
                     patch.dict(os.environ, TMUX="" if name == "no_socket" else "/tmp/own,1,0"):
                    self.manage(pane, tmux, settings)
                    self.assertEqual(tmux.changes(), [["tmux", "switch-client", "-t", "$2"]])
                    self.assertEqual(len(tmux.of("-V")), 0 if name == "setting" else 1)

    def test_a_reopened_chat_opens_in_a_popup_without_a_session_check_or_selection(self):
        tmux = RecordingTmux(created="$7")
        with patch.object(subprocess, "run", tmux):
            self.assertEqual(packaged_pane.open_chat_in_tmux(("codex", "chat"), {"project_path": "/example"}), "")
        self.assertEqual(tmux.calls, [
            ["tmux", "new-session", "-dP", "-F", "#{session_id}", "-c", "/example", "codex", "fork", "chat"],
            ["tmux", "-V"],
            [*self.OWN, "list-clients", "-t", "%9", "-F", "#{pane_id} #{client_activity} #{client_tty}"],
            [*self.OWN, *POPUP_SIZE],
            self.popup(self.OWN, "'$7'"),
        ])

    def test_the_popup_covers_the_dashboard_pane_inset_from_its_top_left_in_terminal_colours(self):
        nested = "env -u TMUX -u TMUX_PANE tmux -S /tmp/agents attach-session -t %7"
        cover = ["-w", "90%", "-h", "90%"]
        cases = (("60 20", "tmux 3.8", POPUP_SHAPE, POPUP_COLOURS),
                 ("60 20", "tmux 3.3", POPUP_SHAPE, POPUP_COLOURS),
                 ("60 20", "tmux 3.2a", POPUP_SHAPE, []),
                 ("5 4", "tmux 3.8", ["-t", "%9", "-w", "3", "-h", "3", *POPUP_SHAPE[6:]], POPUP_COLOURS),
                 ("4 4", "tmux 3.8", cover, POPUP_COLOURS),
                 ("5 3", "tmux 3.8", cover, POPUP_COLOURS),
                 ("", "tmux 3.8", cover, POPUP_COLOURS),
                 ("60", "tmux 3.8", cover, POPUP_COLOURS),
                 ("wide tall", "tmux 3.2", cover, []))
        for pane in PANES:
            for size, version, shape, colours in cases:
                tmux = RecordingTmux(pane=size, version=version)
                with self.subTest(module=pane.__name__, size=size, version=version):
                    self.assertEqual(self.focus(pane, tmux), "")
                    self.assertEqual(tmux.of("display-popup"), [popup_argv(self.AGENTS, nested, shape, colours)])
                    self.assertEqual(len(tmux.of("-V")), 1)

    def test_a_reopened_chat_switches_as_before_when_a_popup_cannot_be_used(self):
        cases = dict(old_tmux=dict(version="tmux 3.1"), no_client=dict(clients=""))
        for name, server in cases.items():
            tmux = RecordingTmux(created="$7", **server)
            with self.subTest(case=name), patch.object(subprocess, "run", tmux):
                self.assertEqual(packaged_pane.open_chat_in_tmux(("codex", "chat"), {}), "")
                self.assertEqual(tmux.changes()[1:], [["tmux", "switch-client", "-t", "$7"]])

    def test_outside_tmux_a_jump_attaches_and_never_reads_the_version(self):
        for pane in PANES:
            tmux = RecordingTmux()
            with self.subTest(module=pane.__name__), patch.dict(os.environ, TMUX_PANE="", TMUX=""), \
                 patch.object(pane.curses, "def_prog_mode"), patch.object(pane.curses, "endwin"), \
                 patch.object(pane.curses, "reset_prog_mode"), patch.object(pane.curses, "doupdate"):
                self.assertEqual(self.focus(pane, tmux), "")
                self.manage(pane, tmux)
                self.assertEqual(tmux.calls, [[*self.AGENTS, "attach-session", "-t", "%7"],
                                              ["tmux", "attach-session", "-t", "$2"]])

    def test_split_preference_opens_live_agent_and_jumps_in_shared_session(self):
        for pane in PANES:
            screen = Mock()
            screen.getmaxyx.return_value = (24, 100)
            screen.getch.side_effect = [10, 10, ord("q")]
            pages = dict(agents=[dict(self.ROW, status="working")], runs=[], alerts=[], failures=[])
            settings = pane.Settings(autometta=False, tmux_jump="split")
            with self.subTest(module=pane.__name__), patch.object(pane.curses, "curs_set"), \
                 patch.object(pane.curses, "mousemask"), patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, {"alpha": dict(source="codex")}, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "paint_window", return_value={}), \
                 patch.object(pane, "output", side_effect=["$1 @1", "$2 @2", "$1 @1", "$1 @2"]), \
                 patch.object(pane.saved, "pane_marks", return_value={}), \
                 patch.object(pane.subprocess, "run", return_value=Mock(returncode=0)) as launch, \
                 patch.object(pane, "focus_session", return_value="") as focus:
                pane.run(screen, settings)
                launch.assert_called_once()
                self.assertIn("split-window", launch.call_args.args[0])
                self.assertEqual(launch.call_args.args[0][-3:], ["attach-session", "-t", "%7"])
                focus.assert_called_once_with(pages["agents"][0], pane.Settings(tmux_jump="switch"))
                self.assertIn("↵ split", str(screen.addstr.call_args_list))

    def test_split_preference_moves_the_popup_to_n(self):
        for pane in PANES:
            screen = Mock()
            screen.getmaxyx.return_value = (24, 100)
            screen.getch.side_effect = [ord("n"), ord("q")]
            pages = dict(agents=[dict(self.ROW, status="working")], runs=[], alerts=[], failures=[])
            settings = pane.Settings(autometta=False, tmux_jump="split")
            with self.subTest(module=pane.__name__), patch.object(pane.curses, "curs_set"), \
                 patch.object(pane.curses, "mousemask"), patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, {"alpha": dict(source="codex")}, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "paint_window", return_value={}), \
                 patch.object(pane, "split_session") as split, \
                 patch.object(pane, "focus_session", return_value="") as focus:
                pane.run(screen, settings)
                split.assert_not_called()
                focus.assert_called_once_with(pages["agents"][0], settings)
                painted = str(screen.addstr.call_args_list)
                self.assertIn("n popup", painted)
                self.assertIn("n:popup", painted)

    def test_the_dashboard_hands_its_settings_to_each_jump(self):
        row = dict(self.ROW, status="working")
        loose = dict(key="loose", name="loose", status="idle")
        pages = dict(agents=[row, loose], runs=[], alerts=[], failures=[])
        records = {"alpha": dict(source="codex"), "loose": dict(source="codex", harness_session_id="chat")}
        settings = packaged_pane.Settings(autometta=False, tmux_jump="switch")
        for pane in PANES:
            screen = Mock()
            screen.getmaxyx.return_value = (24, 80)
            screen.getch.side_effect = [10, ord("m"), ord("u"), curses.KEY_DOWN, 10, ord("y"), ord("q")]
            with self.subTest(module=pane.__name__), patch.object(pane.curses, "curs_set"), \
                 patch.object(pane.curses, "mousemask"), patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, records, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "paint_window", return_value={}), \
                 patch.object(pane, "focus_session", return_value="") as focus, \
                 patch.object(pane, "manage_sessions", return_value=None) as manage, \
                 patch.object(pane, "open_chat_in_tmux", return_value="") as reopen:
                pane.run(screen, settings)
                focus.assert_called_once_with(row, settings)
                self.assertIs(manage.call_args.kwargs["settings"], settings)
                reopen.assert_called_once_with(("codex", "chat"), records["loose"], settings)

    def zoom(self, tmux, flags, settings=packaged_pane.Settings()):
        """Run a zoom where tmux reports each of `flags` in turn as the window's zoom state."""
        answers = iter(flags)

        def run(argv, **options):
            if argv[-1] == "#{window_zoomed_flag}":
                return subprocess.CompletedProcess(argv, 0, next(answers) + "\n", "")
            return tmux(argv, **options)

        with patch.object(subprocess, "run", run):
            message = packaged_pane.zoom_session(self.ROW, settings)
        self.assertEqual(list(answers), [], "zoom state read fewer times than expected")
        return message

    SELECT = [[*AGENTS, "select-window", "-t", "%7"], [*AGENTS, "select-pane", "-Z", "-t", "%7"]]
    TOGGLE = [*AGENTS, "resize-pane", "-Z", "-t", "%7"]

    def full_popup(self):
        return popup_argv(self.AGENTS, f"env -u TMUX -u TMUX_PANE {' '.join(self.AGENTS)} attach-session -t %7",
                          ["-w", "100%", "-h", "100%", "-x", "0", "-y", "0"],
                          ["-B", "-s", "fg=terminal,bg=terminal"])

    def test_zoom_covers_the_client_and_undoes_only_its_own_zoom(self):
        cases = {"was not zoomed": (("0", "1"), [self.TOGGLE], [self.TOGGLE]),
                 "unzoomed by hand": (("0", "0"), [self.TOGGLE], []),
                 "already zoomed": (("1",), [], [])}
        for name, (flags, before, after) in cases.items():
            tmux = RecordingTmux()
            with self.subTest(case=name):
                self.assertEqual(self.zoom(tmux, flags), "")
                self.assertEqual(tmux.changes(), [*self.SELECT, *before, self.full_popup(), *after])

    def test_zoom_is_undone_when_the_popup_fails(self):
        tmux = RecordingTmux(failing=("display-popup",))
        self.assertEqual(self.zoom(tmux, ("0", "1")), "Could not open tmux popup")
        self.assertEqual(tmux.changes()[-1], self.TOGGLE)

    def test_zoom_switches_and_stays_zoomed_where_a_popup_cannot_open(self):
        cases = {"own session": (RecordingTmux(sessions={"%9": "$1", "%7": "$1"}), packaged_pane.Settings()),
                 "by setting": (RecordingTmux(), packaged_pane.Settings(tmux_jump="switch")),
                 "old tmux": (RecordingTmux(version="tmux 3.1"), packaged_pane.Settings())}
        for name, (tmux, settings) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.zoom(tmux, ("0",), settings), "")
                self.assertEqual(tmux.changes(), [*self.SELECT, self.TOGGLE, self.SWITCH])

    def test_zoom_outside_tmux_attaches_then_undoes_the_zoom(self):
        tmux = RecordingTmux()
        with patch.dict(os.environ, TMUX_PANE="", TMUX=""), patch.object(curses, "def_prog_mode"), \
             patch.object(curses, "endwin"), patch.object(curses, "reset_prog_mode"), patch.object(curses, "doupdate"):
            self.assertEqual(self.zoom(tmux, ("0", "1")), "")
        self.assertEqual(tmux.changes(), [*self.SELECT, self.TOGGLE, [*self.AGENTS, "attach-session", "-t", "%7"],
                                          self.TOGGLE])

    def test_zoom_without_a_live_pane_or_client_changes_nothing(self):
        self.assertEqual(packaged_pane.zoom_session({"key": "loose"}), "No live tmux pane for this session")
        tmux = RecordingTmux(clients="")
        self.assertEqual(self.zoom(tmux, ()), "Attach to this pane to zoom")
        self.assertEqual(tmux.changes(), [])

    def test_z_zooms_the_selected_agent_in_every_jump_mode(self):
        pages = dict(agents=[dict(self.ROW, status="working")], runs=[], alerts=[], failures=[])
        for pane, jump in itertools.product(PANES, ("popup", "switch", "split")):
            screen = Mock()
            screen.getmaxyx.return_value = (24, 100)
            screen.getch.side_effect = [ord("z"), ord("q")]
            settings = pane.Settings(autometta=False, tmux_jump=jump)
            with self.subTest(module=pane.__name__, jump=jump), patch.object(pane.curses, "curs_set"), \
                 patch.object(pane.curses, "mousemask"), patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, {"alpha": dict(source="codex")}, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane, "paint_window", return_value={}), \
                 patch.object(pane, "split_session") as split, patch.object(pane, "focus_session") as focus, \
                 patch.object(pane, "zoom_session", return_value="") as zoom:
                pane.run(screen, settings)
                zoom.assert_called_once_with(pages["agents"][0], settings)
                split.assert_not_called()
                focus.assert_not_called()

    def test_help_says_how_a_jump_opens_and_how_to_switch_instead(self):
        for pane in PANES:
            for page in ("agents", "sessions"):
                with self.subTest(module=pane.__name__, page=page):
                    text = " ".join(segment[1] for row in pane.help_rows(pane.PAGE_HELP[page], 80, True) for segment in row)
                    for phrase in ("tmux 3.2 or later", "popup", 'jump = "switch"', "[tmux]"):
                        self.assertIn(phrase, text)


PANES = (als_pane, packaged_pane)
LONG_REPLY = "\n".join(f"Reply line {n}." for n in range(90))


class FooterHintTests(unittest.TestCase):
    """The footer lists every key that acts now when the row has room, and shortens as it narrows."""

    def footer(self, pane, width, selected=0):
        rows = chat_rows(1, ("loose",))
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        frame = list_frame(pane, rows, selected, pages, (12, width), no_tmux_hint="u:hide no tmux")
        return frame["footer"]

    def test_chat_toggle_in_heading_footer_and_selected_agent_only(self):
        rows = chat_rows(2, ())
        rows[0]["name"] = "aut-loop-andreview-clf"
        rows[1]["name"] = "gen"
        for pane in PANES:
            for tree in (False, True):
                pages = dict(agents=rows, runs=[], alerts=[], failures=[], repo_toggle=True)
                if tree:
                    pages["agent_rows"] = rows
                toggle = "t:flat" if tree else "t:tree"
                for enabled in (False, True):
                    activity = pane.ActivityFeed()
                    if enabled:
                        activity.toggle_chat()
                    label = "c:chat off" if enabled else "c:chat on"
                    for width in (34, 64, 80, 87, 159):
                        for selected in (0, 1):
                            with self.subTest(module=pane.__name__, width=width, tree=tree, chat=enabled,
                                              selected=selected):
                                frame = list_frame(pane, rows, selected, pages, (34, width),
                                                   no_tmux_hint="u:no tmux 37", activity=activity,
                                                   preview_open=True)
                                lines, footer = frame["lines"], frame["footer"]
                                self.assertIn(toggle + "  " + label, lines[0])
                                self.assertTrue(label in footer or label.replace("chat ", "") in footer, footer)
                                self.assertEqual(footer.count("c:"), 1)
                                self.assertNotIn("[c]hat", lines[2 - selected])
                                if width == 159:
                                    self.assertIn(toggle + "  " + label, footer)
                                    self.assertIn("↵ jump  [n]ew  [c]hat", lines[selected + 1])
                                    self.assertIn("← hide preview", lines[selected + 1])
                                    self.assertIn("Shift+N:attach all", lines[0])
                                    self.assertIn("o:notices", lines[0])

    def test_selected_chat_actions_follow_preview_and_jump_mode(self):
        rows = chat_rows(2, ("loose",))
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in PANES:
            for opened in (True, False):
                with self.subTest(module=pane.__name__, opened=opened):
                    frame = list_frame(pane, rows, 0, pages, (30, 120), preview_open=opened)
                    lines = {i: frame["lines"][y] for y, i in frame["hits"].items()}
                    toggle = "← hide preview" if opened else "→ preview"
                    self.assertIn("↵ jump  [n]ew", lines[0])
                    self.assertIn(toggle, lines[0])
                    if not opened:
                        self.assertIn("m manage", lines[0])
                    self.assertNotIn("[n]ew", lines[1])
            split = list_frame(pane, rows, 0, dict(pages, split_agents=True), (30, 120))
            self.assertIn("↵ split  n popup", split["lines"][1])
            self.assertNotIn("[n]ew", split["lines"][1])
            rows[0].pop("preview")
            unavailable = list_frame(pane, rows, 0, pages, (30, 120))
            self.assertIn("n:new pane", unavailable["footer"])
            self.assertNotIn("preview", unavailable["footer"])
            rows[0]["preview"] = rows[1]["preview"]
            loose = list_frame(pane, rows, 2, pages, (30, 120))
            self.assertNotIn("[n]ew", loose["lines"][3])

    def test_chat_arrows_name_the_destination_on_the_selected_row_and_footer(self):
        rows = chat_rows(2, ())
        rows[0]["name"] = "long-research-chat"
        pages = dict(agents=rows, runs=[], alerts=[], failures=[], repo_toggle=True)
        for pane in PANES:
            activity = pane.ActivityFeed()
            activity.take([dict(key="c01", kind="text", text="Checking", at=1)])
            for mode, opened, expected in (("feed", False, "→ chat detail"), ("feed", True, "← latest (all)"),
                                           ("inline", True, "← inline"), ("off", True, "← hide preview")):
                activity.mode = mode
                for width in (88, 159):
                    with self.subTest(module=pane.__name__, mode=mode, opened=opened, width=width):
                        frame = list_frame(pane, rows, 0, pages, (30, width), preview_open=opened, activity=activity)
                        self.assertIn(expected, frame["lines"][1])
                        self.assertIn(expected, frame["footer"])
                        self.assertNotIn(expected, frame["lines"][2])
                        self.assertIn("↵ jump  [n]ew", frame["lines"][1])
                        self.assertIn("idle", frame["lines"][1])
            activity.mode = "feed"
            for opened, hint in ((False, "→ detail"), (True, "← latest")):
                frame = list_frame(pane, rows, 0, pages, (30, 34), preview_open=opened, activity=activity)
                self.assertIn(hint, frame["footer"])
            activity.take([])
            empty = list_frame(pane, rows, 0, pages, (30, 80), preview_open=True, activity=activity)
            self.assertIn("← hide preview", empty["footer"])
            self.assertNotIn("latest", empty["footer"])

    def test_tree_arrows_follow_repo_folding_and_preview_state(self):
        chats = [dict(row, section="agents") for row in chat_rows(1, ())]
        heading = dict(key="repo", section="repo_group", name="sample", folder="sample", folded=False, chat_count=1)
        rows = [heading, *chats]
        pages = dict(agents=chats, agent_rows=rows, runs=[], alerts=[], failures=[], repo_toggle=True)
        for pane in PANES:
            activity = pane.ActivityFeed()
            activity.mode = "inline"
            activity.take([dict(key="c00", kind="text", text="Ready", at=1)])
            for selected, opened, expected in ((0, False, "← fold  → first chat"), (1, False, "← repo → chat detail"),
                                                (1, True, "← latest (all)")):
                frame = list_frame(pane, rows, selected, pages, (30, 159), activity=activity, preview_open=opened)
                self.assertIn(expected, frame["lines"][selected + 1])
                self.assertIn(expected, frame["footer"])
                if opened:
                    self.assertNotIn("← repo", frame["footer"])
            folded = [dict(heading, folded=True)]
            frame = list_frame(pane, folded, 0, dict(pages, agent_rows=folded), (30, 80), activity=activity)
            for line in (frame["lines"][1], frame["footer"]):
                self.assertIn("→ expand", line)
                self.assertNotIn("← fold", line)

    def test_pane_action_stays_with_enter_across_chat_names(self):
        rows = chat_rows(2, ())
        rows[0].update(name="emerge-logistic-mandlebrot-clf", status="working")
        rows[1].update(name="gen-cl")
        pages = dict(agents=rows, runs=[], alerts=[], failures=[], repo_toggle=True)
        for pane in PANES:
            for index, total in enumerate((156400000, 3000000)):
                with self.subTest(module=pane.__name__, selected=index), patch.object(
                        pane, "session_usage", return_value=Usage(total)):
                    frame = list_frame(pane, rows, index, pages, (30, 95), preview_open=True)
                    line = frame["lines"][index + 1]
                    self.assertIn("↵ jump  [n]ew", line)
                    self.assertIn(Usage(total).compact(), line)
                    self.assertIn("Shift+N:attach all", frame["lines"][0])
                    self.assertIn("o:notices", frame["lines"][0])
            loose = chat_rows(0, ("loose",))
            frame = list_frame(pane, loose, 0, dict(pages, agents=loose), (30, 95))
            self.assertNotIn("attach all", frame["lines"][0])

    def test_heading_shows_fold_glyphs_only_when_there_is_something_to_fold(self):
        rows = chat_rows(2, ())
        runs = [{"key": "r", "name": "run"}]
        for pane in PANES:
            for pages, shown in ((dict(agents=rows, runs=runs, alerts=[], failures=[], repo_toggle=True), True),
                                 (dict(agents=rows, runs=[], alerts=[], failures=[], repo_toggle=True), False),
                                 (dict(agents=rows, runs=[], alerts=[], failures=[], agent_rows=rows), True)):
                with self.subTest(module=pane.__name__, runs=bool(pages["runs"]), tree="agent_rows" in pages):
                    heading = list_frame(pane, rows, 0, pages, (30, 95))["lines"][0]
                    self.assertEqual("+▾ -▸" in heading, shown)
                    self.assertIn("o:notices", heading)

    def test_a_wide_footer_names_every_key_and_a_narrow_one_stays_on_one_row(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                wide = self.footer(pane, 200)
                for hint in ("u:hide no tmux", "? Help", "↑↓ move", "↵ jump", "→ preview", "n:new pane", "m:manage",
                             "s:saved", "3G row 3", "r:runs", "a:alerts", "o:notices", "q:quit"):
                    self.assertIn(hint, wide)
                middle = self.footer(pane, 100)
                self.assertIn("n:new pane", middle)
                self.assertNotIn("o:notices", middle)
                self.assertTrue(middle.endswith("r/a/o  q"))
                for width in (20, 34, 56, 80, 100, 200):
                    self.assertLessEqual(len(self.footer(pane, width)), width - 1)

    def test_a_narrow_footer_keeps_the_tree_toggle_and_a_tall_one_takes_a_second_row(self):
        rows = chat_rows(1, ("loose",))
        pages = dict(agents=rows, runs=[], alerts=[], failures=[], repo_toggle=True)
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                short = list_frame(pane, rows, 0, pages, (12, 78), no_tmux_hint="u:no tmux 15")
                self.assertEqual(short["footer"], "u:no tmux 15  ? Help  ↵ jump  → preview  n:pane  t:tree  m:manage  r/a/o  q")
                self.assertEqual(footer_rows(short), [short["footer"]])
                self.assertIn(short["footer_y"] - 1, short["hits"])
                tall = list_frame(pane, rows, 0, pages, (30, 78), no_tmux_hint="u:no tmux 15")
                self.assertEqual(tall["footer"], short["footer"])
                self.assertEqual(footer_rows(tall), ["↑↓ move  z:zoom  Shift+N:attach all  s:saved chats  3G row 3", short["footer"]])

    def test_restore_leads_the_footer_at_every_width(self):
        rows = chat_rows(1, ())
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in PANES:
            for width in (64, 100, 200):
                with self.subTest(module=pane.__name__, width=width):
                    frame = list_frame(pane, rows, 0, pages, (12, width), no_tmux_hint="u:hide no tmux",
                                       restore_hint="s:restore 2")
                    self.assertTrue(frame["footer"].startswith("s:restore 2"))

    def test_card_alerts_and_notices_footers_grow_with_the_width(self):
        alert = dict(kind="failed", repo="/west/service", stage="42", summary="x", created_at="2026-12-01T00:00:00Z")
        screens = (
            ("card", lambda pane, screen: pane.draw_card(screen, "42", "done", ["line"], 0, {}, "")),
            ("alerts", lambda pane, screen: pane.draw_alerts(screen, [alert], 0, {}, "")),
            ("notices", lambda pane, screen: pane.draw_notices(screen, [alert], 0, {}, "")),
        )
        for pane in PANES:
            for name, draw in screens:
                footers = {}
                for width in (30, 60, 200):
                    screen = Mock()
                    screen.getmaxyx.return_value = (12, width)
                    with patch.object(pane, "card_viewer", return_value="vim"):
                        draw(pane, screen)
                    footers[width] = painted(screen, width)[11]
                with self.subTest(module=pane.__name__, screen=name):
                    self.assertIn("q quit", footers[200])
                    self.assertIn("o:", footers[200])
                    self.assertNotIn("·  ·", footers[200])
                    self.assertNotIn("    ", footers[200])
                    self.assertNotIn("o:", footers[60])
                    self.assertLessEqual(len(footers[30]), 29)

    def test_a_chat_without_a_pane_offers_neither_jump_nor_split(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                loose = self.footer(pane, 200, selected=1)
                self.assertIn("↵ tmux", loose)
                for hint in ("jump", "preview", "n:new pane"):
                    self.assertNotIn(hint, loose.replace("1-9 node", ""))


class ListSpaceTests(unittest.TestCase):
    """The list is sized first; the detail and the preview share what is left under it."""

    def frames(self, pane, rows, size, **options):
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        return [list_frame(pane, rows, i, pages, size, reply=LONG_REPLY, **options)
                for i in range(len(rows))]

    def mixed(self, chats=3):
        rows = chat_rows(chats, ()) + [dict(key="run", name="build", status="verifier"),
                                       dict(key="fail", repo="/west/service", stage="42", kind="failed", body="x")]
        return rows, dict(agents=rows[:chats], runs=[rows[chats]], alerts=[], failures=[rows[-1]])

    def test_hidden_preview_gives_the_list_all_but_three_lines_for_every_selected_row(self):
        rows = chat_rows()
        for pane in PANES:
            for size, want in (((40, 100), 13), ((16, 100), 11), ((16, 34), 11)):
                with self.subTest(module=pane.__name__, size=size):
                    frames = self.frames(pane, rows, size)
                    self.assertEqual({frame["listed"] for frame in frames}, {want})
                    self.assertEqual({frame["preview"] for frame in frames}, {None})
                    self.assertEqual({len(frame["hits"]) for frame in frames}, {want})
                    long = frames[-1]
                    self.assertTrue(all(long["lines"].get(y) for y in range(long["rule"] + 1, size[0])))

    def test_shown_preview_runs_from_under_a_short_detail_to_the_footer(self):
        rows = chat_rows()
        for pane in PANES:
            for size, want in (((40, 100), 13), ((24, 100), 11), ((57, 100), 13)):
                with self.subTest(module=pane.__name__, size=size):
                    for frame in self.frames(pane, rows, size, preview_open=True)[:12]:
                        self.assertEqual(frame["listed"], want)
                        top, tall = frame["preview"]
                        self.assertEqual(top + tall, size[0])
                        self.assertIn(top - frame["rule"] - 1, (1, 2, 3))
                        self.assertTrue(all(frame["lines"].get(y) for y in range(frame["rule"] + 1, top)))
                        self.assertTrue(frame["offered"])

    def test_shown_preview_cuts_a_long_detail_to_three_lines(self):
        rows = chat_rows(2, ())
        rows[0]["name"] = "a-very-long-chat-name-" * 6
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                hidden = list_frame(pane, rows, 0, pages, (40, 34))
                self.assertGreater(sum(bool(hidden["lines"].get(y)) for y in range(hidden["rule"] + 1, 40)), 3)
                shown = list_frame(pane, rows, 0, pages, (40, 34), preview_open=True)
                top, tall = shown["preview"]
                self.assertEqual(shown["rule"], hidden["rule"])
                self.assertEqual(top, shown["rule"] + 4)
                self.assertEqual(top + tall, 40)
                self.assertTrue(all(shown["lines"].get(y) for y in range(shown["rule"] + 1, top)))
                self.assertFalse(any(shown["lines"].get(y) for y in range(top, 40)))

    def test_row_without_a_preview_keeps_the_list_height_and_gives_remaining_lines_to_detail(self):
        rows = chat_rows(12, ("long", "tiny"))
        for pane in PANES:
            for size, preview_lines in (((40, 100), 14), ((24, 100), 11)):
                with self.subTest(module=pane.__name__, size=size):
                    frames = self.frames(pane, rows, size, preview_open=True)
                    self.assertEqual({frame["listed"] for frame in frames[:12]}, {preview_lines})
                    self.assertEqual([frame["listed"] for frame in frames[12:]], [preview_lines] * 2)
                    long = frames[12]
                    self.assertIsNone(long["preview"])
                    self.assertFalse(long["offered"])
                    self.assertTrue(all(long["lines"].get(y) for y in range(long["rule"] + 1, size[0])))
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    tiny = list_frame(pane, rows, 13, pages, size, reply="", preview_open=True)
                    self.assertIsNone(tiny["preview"])
                    self.assertEqual(tiny["listed"], preview_lines)
                    self.assertFalse(tiny["lines"].get(size[0] - 3))

    def test_shown_preview_never_takes_the_list_below_one_line_for_each_section(self):
        rows, pages = self.mixed()
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for selected in range(len(rows)):
                    frame = list_frame(pane, rows, selected, pages, (12, 100), preview_open=True)
                    if selected < 3:
                        self.assertEqual(frame["listed"], 5)
                        self.assertEqual(len(frame["hits"]), 3)
                        self.assertEqual(set(frame["hits"].values()), {selected, 3, 4})
                        top, tall = frame["preview"]
                        self.assertGreaterEqual(tall, 1)
                        self.assertEqual(top + tall, 12)
                        self.assertLessEqual(top - frame["rule"] - 1, 3)
                        self.assertTrue(all(frame["lines"].get(y) for y in range(frame["rule"] + 1, top)))
                    else:
                        self.assertEqual(frame["listed"], 5)
                        self.assertEqual(len(frame["hits"]), 3)
                        self.assertIsNone(frame["preview"])

    def test_preview_gives_way_when_under_five_lines_are_left_below_the_list(self):
        rows, pages = self.mixed()
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for selected in range(len(rows)):
                    frame = list_frame(pane, rows, selected, pages, (11, 100), preview_open=True)
                    self.assertEqual(frame["listed"], 6)
                    self.assertIsNone(frame["preview"])
                    self.assertFalse(frame["offered"])

    def test_no_detail_is_drawn_on_a_short_screen_an_empty_list_or_a_crowded_one(self):
        rows, pages = self.mixed(1)
        pair = chat_rows(2, ())
        pair_pages = dict(agents=pair, runs=[], alerts=[], failures=[])
        quiet = dict(agents=[], runs=[], alerts=[], failures=[])
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                short = list_frame(pane, pair, 0, pair_pages, (7, 60), preview_open=True)
                self.assertIsNone(short["rule"])
                self.assertEqual(short["preview"], (4, 3))
                self.assertEqual(short["lines"][3][:6], "? Help")
                self.assertEqual(sorted(short["hits"]), [1, 2])
                self.assertIsNone(list_frame(pane, [], 0, quiet, (20, 60))["rule"])
                crowded = list_frame(pane, rows, 0, pages, (8, 60))
                self.assertIsNone(crowded["rule"])
                self.assertEqual(len(crowded["hits"]), 3)

    def test_scroll_markers_are_bold_and_divided_at_34_columns_and_keep_name_styling(self):
        rows = chat_rows(14, ())
        rows[10]["listening"] = False
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        mixed, mixed_pages = self.mixed(5)

        def styles(frame, y, x):
            marker = next(args for args in frame["calls"] if args[0] == y and args[2].endswith(" more"))
            name = next(args for args in frame["calls"] if args[:2] == (y, x))
            return marker[3] & (curses.A_BOLD | curses.A_DIM), name[3] & curses.A_DIM

        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for selected, edge, tag, dimmed in ((0, 10, "↓ 3 more", curses.A_DIM), (13, 3, "↑ 3 more", 0)):
                    frame = list_frame(pane, rows, selected, pages, (16, 34))
                    y = next(y for y, index in frame["hits"].items() if index == edge)
                    self.assertTrue(frame["lines"][y].endswith("│ " + tag), frame["lines"][y])
                    self.assertEqual([line.endswith(" more") for line in frame["lines"].values()].count(True), 1)
                    self.assertEqual(styles(frame, y, 4), (curses.A_BOLD, dimmed))
                frame = list_frame(pane, mixed, 2, mixed_pages, (10, 34))
                y = next(y for y, index in frame["hits"].items() if index == 2)
                self.assertTrue(frame["lines"][y].endswith("│ ↑ 2 ↓ 2 more"), frame["lines"][y])
                self.assertEqual(styles(frame, y, 4), (curses.A_BOLD, 0))

    def test_run_rows_keep_their_status_and_count_beside_the_number_at_every_width(self):
        models = (("worker", "Fable 5.2", 12.0, True), ("verifier", "GPT-6.1 Sol", None, False))
        live = [dict(key=f"live{i}", name=f"live{i}", status="worker", section="runs") for i in range(2)]
        done = [dict(key="done", name="done", status="run_done", section="finished")]
        rows = live + done
        records = {"live0": dict(repo="/harbour", run_id="live0", source="codex", models=models, card_ids=("55-name-runs",)),
                   "live1": dict(repo="/orchard", run_id="live1", source="cc", models=models, card_ids=("1-a", "2-b")),
                   "done": dict(repo="/quarry", run_id="done", source="cc", done=3, total=3, card_ids=("1-a", "2-b", "3-c"))}
        for pane in PANES:
            for page in ("agents", "runs"):
                pages = dict(agents=[], runs=live, finished=done, alerts=[], failures=[])
                for width in range(30, 131):
                    for selected in range(3):
                        with self.subTest(module=pane.__name__, page=page, width=width, selected=selected):
                            frame = list_frame(pane, rows, selected, pages, (30, width), page, records)
                            line = {i: frame["lines"][y] for y, i in frame["hits"].items()}
                            for i, word in enumerate(("worker", "worker", "done")):
                                self.assertRegex(line[i], rf"\({i + 1}\)(?: \d)?\s+{word}(?:\s|$)")
                            # From 64 cells the run's figures come first, and the count returns once both fit.
                            if width in (58, 60, 62) or width >= 72:
                                self.assertIn("3 of 3", line[2])

    def test_a_name_that_fits_is_never_cut_for_its_row_number(self):
        for pane in PANES:
            for name in ("car-clf", "chat1", "quota-cl-2"):
                full = f"{name} (12) 3"
                row = dict(name=name, line=12, hop="3")
                with self.subTest(module=pane.__name__, name=name):
                    for room, expected in ((len(full), full), (len(full) - 1, f"{name} (12)"),
                                           (len(full) - 3, name), (len(name), name),
                                           (len(name) - 1, pane.name_layout(name, len(name) - 1))):
                        self.assertEqual(pane.row_name_layout(row, full, room), expected)
                    chosen = dict(row, hop=" ")
                    self.assertEqual(pane.row_name_layout(chosen, f"{name} (12)  ", len(name) + 5), f"{name} (12)")
            names = ("ledger-cxa", "promo-cl", "car-clf", "mcp-hub-cl", "quota-cl")
            rows = [dict(key=n, name=n, status="idle", tmux=dict(session=n)) for n in names]
            pages = dict(agents=rows, runs=[], alerts=[], failures=[])
            frame = list_frame(pane, rows, 2, pages, (4, 34))
            self.assertIn("car-clf (3)", "\n".join(frame["lines"].values()))

    def test_a_run_in_the_tree_sits_under_its_repo_heading(self):
        heading = dict(key="repo", name="harbour", section="repo_group", folder="/harbour", folded=False, run_count=1)
        run = dict(key="done", name="3 cards", status="run_done", section="finished")
        records = dict(done=dict(repo="/harbour", run_id="done", done=3, total=3))
        pages = dict(agents=[], runs=[], finished=[run], alerts=[], failures=[], runs_tree=True)
        for pane in PANES:
            for width in (40, 80, 140):
                with self.subTest(module=pane.__name__, width=width):
                    lines = list_frame(pane, [heading, run], 0, pages, (30, width), "runs", records)["lines"]
                    top = next(line for line in lines.values() if "harbour" in line)
                    child = next(line for line in lines.values() if "3 cards" in line)
                    self.assertEqual(child.index("✓"), top.index("▾") + 2)

    def test_finished_edge_reserves_a_marker_field_and_omits_a_whole_figure_when_needed(self):
        rows = [dict(key=f"done{i}", name=f"done{i}", status="run_done", section="finished")
                for i in range(14)]
        records = {row["key"]: dict(repo=f"/{row['name']}", run_id=row["key"],
                                    done=1, total=1, figures=(42000, 50)) for row in rows}
        pages = dict(agents=[], runs=[], finished=rows, alerts=[], failures=[])
        for pane in PANES:
            for width, figures in ((100, r"50%\s+42k"), (63, r"42k")):
                with self.subTest(module=pane.__name__, width=width):
                    frame = list_frame(pane, rows, 0, pages, (16, width), "runs", records)
                    edge = max(frame["hits"])
                    line = frame["lines"][edge]
                    self.assertRegex(line, rf"\bdone9 \(10\) 9 +done\s+(?:1 of 1\s+)?{figures} +│ ↓ 4 more$")
                    divider = line.index("│")
                    for y, x, text, style in frame["calls"]:
                        if y == edge and x < divider:
                            self.assertLess(x + sum(map(pane.cell_width, text)), divider)
                    self.assertTrue(any(y == edge and x == divider and style & curses.A_BOLD
                                        for y, x, _, style in frame["calls"]))

    def test_subscription_shortcut_stays_in_help_and_out_of_the_footer(self):
        from src.cat_herdr.subscription_usage import SubscriptionUsage

        chats = chat_rows(1, ())
        run = dict(key="run", name="demo", status="worker", section="runs")
        pages = dict(agents=chats, runs=[run], alerts=[], failures=[])
        for pane in PANES:
            for page, rows in (("agents", chats + [run]), ("runs", [run])):
                with self.subTest(module=pane.__name__, page=page):
                    frame = list_frame(pane, rows, 0, pages, (30, 220), page=page,
                                       subscription_usage=SubscriptionUsage())
                    self.assertNotIn("U:usage", " ".join(footer_rows(frame)))
                    help_rows = pane.help_rows(pane.PAGE_HELP[page], 100, True)
                    self.assertTrue(any(row and row[0][1] == "U" for row in help_rows))

    def test_live_subscription_summary_reserves_its_row_on_agents_and_runs(self):
        chats = chat_rows(22, ())
        runs = [dict(key=f"r{i}", name=f"run{i}", status="worker", section="runs") for i in range(22)]
        pages = dict(agents=chats, runs=runs, alerts=[], failures=[])
        from src.cat_herdr.subscription_usage import Provider, SubscriptionUsage, Window

        now = 2_000_000_000
        usage = SubscriptionUsage()
        usage.claude = Provider("", (Window(300, 37, now + 8040, now),))
        usage.codex = Provider("", (Window(10080, 90, None, now),))
        line = "Claude session 37% · 2h 14m left    Codex week 90%"
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (24, 100)
                mouse = Mock()
                keys = iter([curses.KEY_MOUSE, curses.KEY_MOUSE, ord("q")])
                frames = []
                palette = {curses.COLOR_BLUE: 1 << 8, curses.COLOR_RED: 2 << 8}
                with patch.object(curses, "curs_set"), patch.object(curses, "mousemask"), \
                     patch.object(curses, "getmouse", mouse), patch.object(time, "time", return_value=now), \
                     patch.object(pane, "terminal_palette", return_value=palette), \
                     patch.object(pane, "dashboard_snapshot", return_value=(pages, chat_records(chats), "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                     patch.object(pane, "SubscriptionUsage", return_value=usage), \
                     patch.object(usage, "poll"), patch.object(usage, "read_statusline"), \
                     patch.object(pane, "paint_window", return_value={}) as preview:

                    def read_key():
                        lines = painted(screen, 100)
                        rule = next(y for y, text in lines.items() if text == "─" * 100)
                        self.assertEqual(lines[0], line)
                        self.assertIn("? Help", lines[rule - 1])
                        styles = [(text, style) for y, _, text, style in
                                  (call.args for call in screen.addstr.call_args_list) if y == 0 and style]
                        self.assertEqual(styles, [("37%", 1 << 8), ("90%", 2 << 8)])
                        geometry = preview.call_args.args[2:4] if preview.called else None
                        if geometry:
                            top, tall = geometry
                            self.assertEqual(top + tall, 24)
                            self.assertTrue(all(lines.get(y) for y in range(rule + 1, top)))
                            self.assertFalse(any(lines.get(y) for y in range(top, 24)))
                        if "r:runs" in lines[1]:
                            mouse.return_value = (0, lines[1].index("r:runs"), len(frames), 0, curses.BUTTON1_CLICKED)
                        keys_rows = 2 if "↑↓ move" in lines.get(rule - 2, "") else 1
                        frames.append((lines[1].split()[0], rule - keys_rows, geometry))
                        screen.addstr.reset_mock()
                        preview.reset_mock()
                        return next(keys)

                    screen.getch.side_effect = read_key
                    pane.run(screen, pane.Settings(preview="open", subscription_usage=True))
                self.assertEqual(frames, [("AGENTS", 12, (17, 7)), ("AGENTS", 12, (17, 7)), ("RUNS", 20, None)])

    def test_subscription_off_keeps_the_numbered_list_frame_and_attributes(self):
        rows = chat_rows(1, ())
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        bold, dim = curses.A_BOLD, curses.A_DIM
        original = [
            (0, 0, "AGENTS 1", bold), (0, 10, "r:runs 0", dim), (0, 20, "a:alerts", dim), (0, 30, "o:n…", dim),
            (1, 0, "›", bold), (1, 2, "○", bold), (1, 15, "CL", dim),
            (1, 4, "c00 (1)", bold), (1, 26, "↵ jump", dim), (1, 19, "[n]ew", dim),
            (3, 0, "─" * 34, dim), (4, 0, "Claude", bold), (5, 0, "No recent activity", dim),
            (2, 0, "? Help  ↵ jump  → preview  n:pane", dim),
        ]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frame = list_frame(pane, rows, 0, pages, (8, 34), subscription_usage=None)
                self.assertEqual(frame["calls"], original)
                self.assertEqual(frame["hits"], {1: 0})
                self.assertIsNone(frame["preview"])

    def test_each_row_shows_in_grey_how_many_rows_it_is_from_the_selection(self):
        rows = chat_rows(4, ())
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frame = list_frame(pane, rows, 2, pages, (20, 100))
                lines = {i: frame["lines"][y] for y, i in frame["hits"].items()}
                for index, label in enumerate((" c00 (1) 2 ", " c01 (2) 1 ", " c02 (3) ", " c03 (4) 1 ")):
                    self.assertIn(label, lines[index])
                self.assertNotRegex(lines[2], r"\(3\) \d")
                hops = [(text, style) for _, _, text, style in frame["calls"] if text in ("2", "1")]
                self.assertEqual(hops, [("2", curses.A_DIM), ("1", curses.A_DIM), ("1", curses.A_DIM)])
                # The selected row keeps the same room, so the providers stay in one column.
                self.assertEqual(len({line.index("Claude") for line in lines.values()}), 1)

    def test_right_opens_the_preview_and_left_returns_the_list_to_its_hidden_height(self):
        rows = [dict(key=f"c{n}", name=f"c{n}", status="idle", tmux={"session": f"c{n}"}) for n in range(20)]
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        sessions = {str(n): dict(name=f"c{n}", attached="0", windows={f"%{n}": (f"%{n}", 0, 0, 80, 24)})
                    for n in range(20)}
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (24, 100)
                keys = iter([pane.curses.KEY_RIGHT, pane.curses.KEY_DOWN, pane.curses.KEY_LEFT, ord("q")])
                frames = []
                with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                     patch.object(pane.curses, "has_colors", return_value=False), \
                     patch.object(pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                     patch.object(pane, "tmux_sessions", return_value=(sessions, set())), \
                     patch.object(pane, "paint_window", return_value={}) as paint:

                    def read_key():
                        lines = painted(screen, 100)
                        rule = next(y for y, line in lines.items() if 0 < y < 23 and line == "─" * 100)
                        self.assertIn("? Help", lines[rule - 1])
                        frames.append((rule - 2, paint.call_args.args[2:4] if paint.called else None))
                        screen.addstr.reset_mock()
                        paint.reset_mock()
                        return next(keys)

                    screen.getch.side_effect = read_key
                    pane.run(screen)
                self.assertEqual([lines for lines, _ in frames], [19, 12, 12, 19])
                self.assertEqual([bool(preview) for _, preview in frames], [False, True, True, False])
                self.assertTrue(all(top + tall == 24 for top, tall in (preview for _, preview in frames[1:3])))

    def test_runs_page_and_main_list_size_the_same_rows_alike(self):
        live = dict(key="live", name="demo · 02", status="worker", section="runs")
        past = [dict(key=f"p{i}", name=f"demo · run-{i}", status="run_done", section="finished") for i in range(12)]
        records = {row["key"]: dict(repo="/demo", run_id=row["key"], state="done", done=1, total=1,
                                    started=None, finished=None, figures=(None, None)) for row in past}
        pages = dict(agents=[], runs=[live], finished=past, alerts=[], failures=[])
        rows = [live, *past]
        for pane in PANES:
            for page in ("runs", "agents"):
                with self.subTest(module=pane.__name__, page=page):
                    for selected in range(len(rows)):
                        frame = list_frame(pane, rows, selected, pages, (16, 60), page, records)
                        self.assertEqual(frame["listed"], 11)
                        self.assertTrue(any(line.endswith(" more") for line in frame["lines"].values()))
                    # Nothing listed here can be previewed, so the preview setting takes no lines.
                    frame = list_frame(pane, rows, 0, pages, (16, 60), page, records, preview_open=True)
                    self.assertEqual(frame["listed"], 11)
                    self.assertIsNone(frame["preview"])

    def test_agents_and_runs_help_explain_the_scroll_markers(self):
        for pane in PANES:
            for page in ("agents", "runs"):
                with self.subTest(module=pane.__name__, page=page):
                    text = " ".join(segment[1] for row in pane.help_rows(pane.PAGE_HELP[page], 80, True)
                                    for segment in row)
                    for phrase in ("↑ N more", "↓ N more", "rows out of view", "↑ N ↓ M more"):
                        self.assertIn(phrase, text)

    def test_agents_help_explains_observed_model_and_effort(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                text = " ".join(segment[1] for row in pane.help_rows(pane.PAGE_HELP["agents"], 80, True)
                                for segment in row)
                for phrase in ("observed model and effort", "min, L, M, H, xH (xhigh) or max", "model alone",
                               "blank field", "pane narrows"):
                    self.assertIn(phrase, text)


class PreviewComposerTests(unittest.TestCase):
    RULE = "\x1b[38;2;128;128;128m" + "─" * 60 + "\x1b[0m"

    def check(self, lines, expected):
        for module in (als_pane, packaged_pane):
            with self.subTest(module=module.__file__):
                self.assertEqual(module.without_composer(lines), expected)

    def test_claude_input_box_is_dropped_and_footer_kept(self):
        top = "─" * 50 + " cat-fixer-cl 20-12 ─"
        self.check(["⏺ Done.", "", top, "❯ ", "─" * 60, "  ➜ cat-herdr (dev)", "  ⏵⏵ bypass permissions on", ""],
                   ["⏺ Done.", "", "  ➜ cat-herdr (dev)", "  ⏵⏵ bypass permissions on", ""])

    def test_codex_input_box_is_dropped(self):
        prompt = "\x1b[1m\x1b[39m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m"
        self.check(["• Verified.", self.RULE, prompt, self.RULE, "  GPT high · Context 64% left"],
                   ["• Verified.", "  GPT high · Context 64% left"])

    def test_multi_line_draft_is_dropped(self):
        self.check(["text", "─" * 40, "❯ first line", "  second line", "─" * 40, "footer"],
                   ["text", "footer"])

    def test_screen_without_composer_is_unchanged(self):
        dialog = ["text", "─" * 40, " Bash command", "  ls", " Do you want to proceed?", " ❯ 1. Yes", "  2. No"]
        for lines in (["$ ls", "file"], dialog, ["text", "─" * 40, "❯ ", "─" * 40] + ["log"] * 12):
            self.check(lines, lines)

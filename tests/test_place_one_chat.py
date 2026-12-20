import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.cat_herdr import als_pane, saved


ROOT = Path(__file__).resolve().parents[1]
CHAT = "11111111-2222-4333-8444-555555555555"
OTHER = "22222222-2222-4333-8444-555555555555"


class PlaceOneChat(unittest.TestCase):
    def setUp(self):
        real = shutil.which("tmux")
        self.assertTrue(real, "tmux required")
        home = self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(home), XDG_CONFIG_HOME=str(home / "config"), XDG_STATE_HOME=str(home / "state"),
            CODEX_HOME=str(home / "codex"), PATH=f"{home}/bin:/usr/bin:/bin", SHELL="/bin/sh",
            TERM="xterm-256color", LC_ALL="en_US.UTF-8", PYTHONDONTWRITEBYTECODE="1"), clear=True))
        (home / "bin").mkdir()
        (home / "bin/python3").symlink_to(sys.executable)
        self.tool("tmux", f'exec {shlex.quote(real)} -S "$HOME/socket" -f /dev/null "$@"')
        self.tool("codex", 'echo "$@" >> "$HOME/resumed"; pwd > "$HOME/cwd"; exec /bin/sleep 60')
        self.tool("lab", 'echo "$@" > "$HOME/launched"; tmux new-session -d -s "$1"')
        self.tm("new-session", "-d", "-s", "anchor", "-c", str(home))
        self.addCleanup(subprocess.run, [real, "-S", str(home / "socket"), "kill-server"], capture_output=True)
        self.folder = home / "red #{session_name}"
        self.folder.mkdir()
        self.chat = dict(provider="codex", session_id=CHAT, tmux_session="old", launcher="lab",
                         folder=str(self.folder), name="same", launch=["--model", "small"])
        self.other = dict(self.chat, session_id=OTHER)
        self.path = saved.history_dir() / "sample.json"
        self.seed(self.chat, self.other)
        self.config = home / "config/cat-herdr/config.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text('[restore.launchers]\nlab = "~/bin/lab {name} {base} {session_id}"\n')

    def tool(self, name, script):
        path = self.home / "bin" / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o700)

    def tm(self, *args):
        return subprocess.check_output(["tmux", *args], text=True, timeout=5).strip()

    def seed(self, *chats):
        saved.write_save(self.path, dict(version=1, kind="manual", saved_at="2026-01-01T00:00:00Z", chats=chats))

    def preview(self, name="chosen"):
        return saved.placement_plan(self.chat, self.path, name, [], {})

    def assert_stopped(self, preview, rows=(), records=None):
        with self.assertRaises((ValueError, saved.LayoutError)), patch.object(saved, "open_chat") as opening:
            saved.place_chat(self.chat, self.path, preview, rows, records or {})
        opening.assert_not_called()

    def test_literal_destination_and_untrusted_save(self):
        self.assertEqual(self.preview("1_-" + "z" * 61).launcher[0], "lab")
        for name in ("", "-x", "_a", " x", "x ", "x.y", "a:b", "é", "a\n", "a*", "a;", "a" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.preview(name)
        for extra in (dict(launch=["--unknown"]), dict(launch=["--model", "a;"]),
                      dict(session_id="--help"), dict(folder="relative")):
            chat = dict(self.chat, **extra)
            self.seed(chat)
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                saved.placement_plan(chat, self.path, "chosen", [], {})

    def test_recheck_target_creation_removal_and_replacement(self):
        new = self.preview()
        self.tm("new-session", "-d", "-s", "chosen")
        self.assert_stopped(new)
        window = self.preview()
        self.tm("kill-session", "-t", "=chosen")
        self.assert_stopped(window)
        self.tm("new-session", "-d", "-s", "chosen")
        self.assert_stopped(window)
        with patch.object(saved, "run_tmux", return_value=None):
            self.assert_stopped(new)

    def test_recheck_rows_marks_folder_program_and_source(self):
        new = self.preview()
        self.assert_stopped(new, [dict(key="one", tmux=dict(source="codex"))],
                            {"one": dict(harness_session_id=CHAT)})
        self.tm("set-option", "-p", "-t", "=anchor:", saved.MARK, "codex:" + CHAT)
        self.assert_stopped(new)
        self.tm("set-option", "-pu", "-t", "=anchor:", saved.MARK)
        self.seed(self.other)
        self.assert_stopped(new)
        self.seed(self.chat)
        self.config.write_text('[restore.launchers]\nlab = "~/bin/lab {base}"\n')
        self.assert_stopped(new)
        new = self.preview()
        program = self.home / "bin/codex"
        program.chmod(0o600)
        self.assert_stopped(new)
        program.chmod(0o700)
        self.folder.rename(self.home / "old")
        self.assert_stopped(new)
        self.folder.mkdir()
        self.assert_stopped(new)

    def test_reordered_save_and_literal_launcher_base(self):
        preview = self.preview("new-lab")
        self.seed(self.other, self.chat)
        saved.place_chat(self.chat, self.path, preview, [], {})
        self.assertEqual((self.home / "launched").read_text().split(), ["new-lab", "new-lab", CHAT])
        self.assertEqual(self.tm("list-panes", "-t", "=new-lab:", "-F", "#{@cat-herdr-chat}"), "codex:" + CHAT)
        self.assertFalse((self.home / "resumed").exists())

    def test_existing_session_ignores_launcher_and_checks_survival(self):
        self.tool("codex", 'echo "$@" > "$HOME/resumed"; exit 1')
        preview = self.preview("anchor")
        self.assertIsNone(preview.launcher)
        with self.assertRaises(saved.LayoutError):
            saved.place_chat(self.chat, self.path, preview, [], {})
        self.assertEqual((self.home / "resumed").read_text().strip(), "resume --model small " + CHAT)
        self.assertFalse((self.home / "launched").exists())

    def test_failed_launcher_never_falls_back(self):
        self.tool("lab", "echo unavailable >&2; exit 1")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            saved.place_chat(self.chat, self.path, self.preview(), [], {})
        self.assertFalse((self.home / "resumed").exists())

    def transcript(self, ident):
        path = self.home / "codex/sessions/2026/01/01/rollout-test.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(type="session_meta", payload=dict(id=ident, cwd=str(self.folder), source="cli", launcher="lab"))
        path.write_text(json.dumps(meta) + "\n")

    def test_replaced_transcript_never_opens_a_neighbour(self):
        self.transcript(CHAT)
        [chat] = saved.archive_chats([], {})
        preview = saved.placement_plan(chat, None, "chosen", [], {})
        self.transcript(OTHER)
        with self.assertRaisesRegex(ValueError, "Transcript"):
            saved.place_chat(chat, None, preview, [], {})
        self.assertEqual(self.tm("list-sessions", "-F", "#{session_name}"), "anchor")

    def test_fresh_snapshot_at_y_and_no_parent_restore(self):
        screen = Mock()
        screen.getmaxyx.return_value = (20, 80)
        screen.getch.side_effect = map(ord, "DjjD\x03")
        screen.get_wch.side_effect = iter("chosen\ny")
        snapshot = Mock(side_effect=[([], {}), ([dict(key="one", tmux=dict(source="codex"))],
                                                {"one": dict(harness_session_id=CHAT)})])
        als_pane.saved_chats_page(screen, Mock(), snapshot, ([], {}), time.monotonic() + 600, set(), Mock())
        self.assertEqual(snapshot.call_count, 2)
        self.assertEqual(self.tm("list-sessions", "-F", "#{session_name}"), "anchor")
        self.assertFalse((self.home / "launched").exists())

    def wait_for(self, text):
        for _ in range(100):
            frame = self.tm("capture-pane", "-p", "-t", "=dash:")
            if text in frame:
                return frame
            time.sleep(.05)
        self.fail(f"Missing {text!r} in {frame!r}")

    def exercise_dashboard(self, launcher, keys):
        self.transcript(CHAT)
        self.tm("new-session", "-d", "-s", "dash", "-x", "110", "-y", "26", "-c", str(ROOT), str(ROOT / launcher), "-d")
        self.wait_for("AGENTS")
        self.tm("send-keys", "-t", "=dash:", "s", *keys, "D", "fresh-lab", "Enter")
        frame = self.wait_for("New session fresh-lab")
        self.assertIn("codex " + CHAT, frame)
        self.assertNotIn("via lab", frame)
        self.assertFalse((self.home / "resumed").exists())
        self.tm("send-keys", "-t", "=dash:", "y")
        self.wait_for("Opened 1 chat in fresh-lab")
        self.assertEqual((self.home / "resumed").read_text().splitlines(), ["resume " + CHAT])
        self.assertEqual((self.home / "cwd").read_text().strip(), str(self.folder))
        self.assertFalse((self.home / "launched").exists())

    def test_checkout_archive(self):
        self.exercise_dashboard("cat-herdr", ["A", "/", "red", "Enter"])

    def test_checkout_recent(self):
        self.exercise_dashboard("als", ["G", "Enter", "j", "j"])

import curses
import json
import os
import runpy
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import als_pane as checkout
from src.cat_herdr import als_pane, saved


ROOT = Path(__file__).resolve().parents[1]
ONE = json.dumps(dict(V=2, L=dict(t="p", I="%25", i=0, x=0, y=0, w=80, h=24)))


class SavedLayoutBrowser(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"),
            XDG_STATE_HOME=str(self.home / "state"), CODEX_HOME=str(self.home / "codex"),
            PATH=str(self.home / "bin"), TERM="xterm-256color"), clear=True))
        self.shell = dict(folder=str(self.home), command="editor")
        self.window = dict(session="desk", window="notes", layout=ONE, panes=[self.shell])
        self.data = dict(version=1, saved_at="2026-12-01T12:00:00Z", kind="manual", chats=[], windows=[self.window])
        self.path = saved.history_path(self.data["saved_at"])
        self.live = self.enterContext(patch.object(saved, "layout_tmux", return_value=""))
        self.build = self.enterContext(patch.object(saved, "build_layout"))
        self.enterContext(patch.object(saved, "pane_marks", return_value={}))

    def add_chat(self):
        chat = dict(provider="claude", name="draft", session_id="11111111-2222-4333-8444-555555555555",
                    folder=str(self.home), tmux_session="desk")
        self.data["chats"].append(chat)
        self.data["windows"].append(dict(self.window, window="work", panes=[
            dict(self.shell, command="claude", chat=saved.chat_mark(chat))]))
        return chat

    def play(self, keys, width=55, before_yes=None, launcher=None):
        saved.write_save(self.path, self.data)
        screen, frames, lines = Mock(), [], {}
        screen.getmaxyx.return_value = 24, width
        screen.erase.side_effect = lines.clear
        inputs = iter(keys + "\x03")

        def draw(y, x, text, *style):
            self.assertTrue(text.isprintable())
            room = width if launcher and not frames else width - 1
            self.assertLessEqual(x + sum(map(als_pane.cell_width, text)), room)
            line = lines.setdefault(y, list(" " * width))
            line[x:x + len(text)] = text

        def read():
            frames.append("\n".join("".join(lines[y]).rstrip() for y in sorted(lines)))
            key = next(inputs)
            if key == "y" and before_yes:
                before_yes()
            return ord(key)

        screen.addstr.side_effect = draw
        screen.getch.side_effect = read
        if launcher:
            with (patch.object(sys, "argv", [launcher, "-d"]), patch.object(sys, "stdin"),
                  patch.object(sys, "stdout"), patch.object(curses, "curs_set"), patch.object(curses, "mousemask"),
                  patch.object(curses, "has_colors", return_value=False),
                  patch.object(curses, "wrapper", side_effect=lambda run, settings: run(screen, settings)),
                  patch.object(checkout, "dashboard_settings", return_value=checkout.Settings(autometta=False)),
                  patch.object(checkout, "session_snapshot", return_value=([], {}, "")),
                  patch.object(checkout, "tmux_sessions", return_value=({}, set()))):
                runpy.run_path(str(ROOT / launcher))["main"]()
        else:
            als_pane.saved_chats_page(screen, Mock(), Mock(), ([], {}), time.monotonic() + 600, (), Mock())
        return frames

    def test_both_launchers_preview_cancel_and_restore_shell_session_without_programs(self):
        config = saved.config.config_path()
        config.parent.mkdir(parents=True)
        config.write_text('[restore.programs]\neditor = ["/bin/false"]\n')
        for launcher, width in (("cat-herdr", 55), ("als", 110)):
            with self.subTest(launcher=launcher):
                frames = self.play("sjR\x1bRy", width, launcher=launcher)
                self.assertIn("desk  0 chats", frames[1])
                self.assertIn("shell  notes  editor  ~", frames[1])
                self.assertRegex(frames[3], r"› desk +Restore layout\? y yes · Esc no")
                self.assertIn("Window notes (80x24)", frames[3])
                self.assertEqual(frames[3].splitlines()[-1], "Other panes open shells · b Del q cancel · Ctrl-C quit")
                self.assertIn("Restore cancelled", frames[4])
                self.assertIn("Restored 1 window in detached session desk", frames[-1])
                self.build.assert_called_once()
                self.assertEqual(self.build.call_args.args[1][0].panes, [saved.LayoutPane(str(self.home), None)])
                self.build.reset_mock()

    def test_nested_panes_are_reviewed_and_those_not_attached_are_counted(self):
        panes = [dict(self.shell, command="tmux", shows="work"), dict(self.shell, command="Python", dashboard=True),
                 dict(self.shell, command="tmux", shows="work; exit"), dict(self.shell, command="tmux", shows="gone")]
        self.data["windows"] = [dict(self.window, window=f"w{at}", panes=[pane]) for at, pane in enumerate(panes)]
        config = saved.config.config_path()
        config.parent.mkdir(parents=True)
        config.write_text('[restore.programs]\ntmux = ["/bin/false"]\nPython = ["/bin/false"]\n')
        self.build.return_value = [["%1"], ["%2"], ["%3"], ["%4"]]
        live = saved.LiveShows("/tmp/socket", frozenset({"work"}), {}, {"%1": "/dev/ttys001"},
                               frozenset({("/dev/ttys001", "work")}))
        for attached, message in ((live, "Restored 4 windows in detached session desk · 2 not attached"),
                                  (live._replace(clients=frozenset()),
                                   "Restored 4 windows in detached session desk · 3 not attached")):
            with self.subTest(message=message), patch.object(saved, "live_shows", return_value=attached), \
                    patch.object(saved, "CLIENT_WAIT", 0):
                frames = self.play("jRy", width=140)
                home = str(self.home)
                self.assertEqual([line.strip() for line in frames[2].splitlines() if home in line], [
                    f"attach work  {home}", f"dashboard  {home}", f"shell  {home} · unsafe session name",
                    f"shell  {home} · session gone missing"])
                self.assertEqual(frames[2].splitlines()[-1], "Other panes open shells · b Del q cancel · Ctrl-C quit")
                self.assertNotIn("exit", frames[2])
                self.assertIn(message, frames[-1])
                built = [window.panes[0] for window in self.build.call_args.args[1]]
                self.assertEqual(built, [
                    saved.LayoutPane(home, None, shows="work", socket="/tmp/socket"), saved.LayoutPane(home, None, dashboard=True),
                    saved.LayoutPane(home, None, shows="", reason="unsafe session name"),
                    saved.LayoutPane(home, None, shows="gone", reason="session gone missing")])
                self.build.reset_mock()

    def test_newer_save_in_same_second_cannot_redirect_confirmation(self):
        def new_save():
            other = dict(self.data, windows=[dict(self.window, window="other")])
            saved.write_save(saved.save_path(), other)
            saved.write_save(saved.history_path(other["saved_at"]), other)

        self.play("jRy", before_yes=new_save)
        self.assertEqual(saved.history_entries()[1][0], self.path)
        self.build.assert_called_once()
        name, windows = self.build.call_args.args
        self.assertEqual((name, windows[0].name), ("desk", "notes"))

    def test_missing_or_replaced_save_stops_confirmation(self):
        saved.write_save(saved.save_path(), self.data)
        for change in (self.path.unlink, lambda: saved.write_save(self.path, dict(self.data, windows=[]))):
            frames = self.play("jRy", before_yes=change)
            self.assertIn("missing or changed", " ".join(frames[-1].split()))
            self.build.assert_not_called()

    def test_live_conflict_after_preview(self):
        def conflict():
            self.live.return_value = "desk\t%20\t"

        frames = self.play("jRy", before_yes=conflict)
        self.assertIn("already exists", frames[-1])
        self.build.assert_not_called()

    def test_bad_geometry_is_rejected_before_confirmation(self):
        self.window["panes"].append(dict(self.shell))
        frames = self.play("jR")
        self.assertEqual(frames[0].count("shell  notes  editor"), 2)
        self.assertIn("pane count", frames[-1])
        self.assertNotIn("y yes", frames[-1])
        self.live.assert_not_called()
        self.build.assert_not_called()

    def test_build_failure_warns_about_partial_work_without_retry(self):
        self.build.side_effect = saved.LayoutError("split failed")
        frames = self.play("jRy")
        self.assertIn("check desk for partial work: split failed", " ".join(frames[-1].split()))
        self.build.assert_called_once()

    def test_configured_launcher_and_missing_layout_explain_refusal(self):
        self.add_chat()["launcher"] = "work"
        config = saved.config.config_path()
        config.parent.mkdir(parents=True)
        config.write_text('[restore.launchers]\nwork = "example {base}"\n')
        frames = self.play("jR")
        self.assertIn("single-chat restore", " ".join(frames[-1].split()))
        del self.data["windows"]
        self.assertIn("no saved windows", self.play("jR")[-1])
        self.live.assert_not_called()
        self.build.assert_not_called()

    def test_shell_rows_are_inert_printable_and_do_not_duplicate_chats(self):
        self.add_chat()
        self.shell["command"] = "vi\x1b\n" + "界" * 100
        frames = self.play("jjjr\nRHML")
        self.assertEqual(frames[0].count("draft"), 1)
        self.assertIn("desk  1 chat", frames[0])
        self.assertIn("shell  notes  vi  界", frames[0])
        self.assertIn("…  ~", frames[0])
        self.assertIn("Nothing to restore here", frames[4])
        self.assertNotIn("y yes", frames[5] + frames[6])
        self.assertRegex(frames[-3], r"› ▾ ")
        self.assertRegex(frames[-2], r"› +.*draft")
        self.assertRegex(frames[-1], r"› .*Recent transcripts")
        self.live.assert_not_called()
        self.build.assert_not_called()

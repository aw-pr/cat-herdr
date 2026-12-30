import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.cat_herdr import als_pane, saved


ONE = json.dumps(dict(V=2, L=dict(t="p", I="%25", i=0, x=0, y=0, w=80, h=24)))


class RestoreAllKey(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"),
            XDG_STATE_HOME=str(self.home / "state"), CODEX_HOME=str(self.home / "codex"),
            PATH=str(self.home / "bin"), TERM="xterm-256color"), clear=True))
        windows = [self.window(name) for name in ("desk", "notes", "viewer-web", "build")]
        self.data = dict(version=1, saved_at="2026-12-01T12:00:00Z", kind="manual", chats=[], windows=windows)
        self.path = saved.history_path(self.data["saved_at"])
        self.enterContext(patch.object(saved, "layout_tmux", return_value=""))
        self.enterContext(patch.object(saved, "pane_marks", return_value={}))
        self.restore = self.enterContext(patch.object(saved, "restore_all", return_value=[]))
        self.configure('[restore.sessions]\n"viewer-*" = "skip"\nbuild = ["/bin/sh"]\n')

    def window(self, session):
        return dict(session=session, window="main", layout=ONE, panes=[dict(folder=str(self.home), command="sh")])

    def configure(self, text):
        path = saved.config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def play(self, keys, width=110, height=24, before_yes=None):
        if not self.path.exists():
            saved.write_save(self.path, self.data)
        screen, frames, lines = Mock(), [], {}
        screen.getmaxyx.return_value = height, width
        screen.erase.side_effect = lines.clear
        inputs = iter(keys + "\x03")

        def draw(y, x, text, *style):
            self.assertTrue(text.isprintable())
            self.assertLessEqual(x + sum(map(als_pane.cell_width, text)), width - 1)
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
        als_pane.saved_chats_page(screen, Mock(), lambda: ([], {}), ([], {}), time.monotonic() + 600, (), Mock())
        return frames

    def dry_run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(saved.restore_command(["--all", "--from", "1", "-n"], Mock()), 0)
        return out.getvalue().splitlines()

    def test_every_hint_line_offers_a_all_once(self):
        for keys in (als_pane.SAVED_CHATS_KEYS, als_pane.SAVED_CHATS_ARCHIVE_KEYS,
                     als_pane.SAVED_CHATS_DESTINATION_KEYS, als_pane.SAVED_CHATS_WIDE_KEYS):
            with self.subTest(keys=keys):
                self.assertTrue(keys.startswith("r restore"))
                self.assertEqual(keys.count("a all"), 1)
        for width in (110, 90, 70, 58):
            with self.subTest(width=width):
                self.assertEqual(self.play("", width)[0].splitlines()[-1].count("a all"), 1)

    def test_review_matches_restore_all_dry_run_line_for_line(self):
        frames = self.play("a\x1b", width=150, height=40)
        expected = self.dry_run()
        self.assertIn("Session build · command /bin/sh", expected)
        self.assertIn("Session viewer-web · skipped by settings (viewer-*)", expected)
        review = frames[1].splitlines()
        self.assertRegex(review[0], r"^Restore all · \S.* \d\d:\d\d  manual  0 chats$")
        self.assertEqual(review[1], als_pane.RESTORE_ALL_PROMPT)
        self.assertEqual(review[2:2 + len(expected)], expected)
        self.assertEqual(review[2 + len(expected):], ["Nothing changes until y"])
        self.assertIn("Restore cancelled", frames[-1])
        self.restore.assert_not_called()

    def test_review_lists_nested_panes_in_the_order_of_the_dry_run(self):
        home = str(self.home)
        self.data["windows"][0]["panes"] = [dict(folder=home, command="tmux", shows="notes")]
        self.data["windows"][1]["panes"] = [dict(folder=home, command="tmux", shows="desk")]
        self.data["windows"].insert(0, dict(self.window("board"), panes=[dict(folder=home, command="Python", dashboard=True)]))
        frames = self.play("a\x1b", width=150, height=40)
        expected = self.dry_run()
        self.assertEqual([line for line in expected if line.startswith("Session")], [
            "Session notes", "Session desk", "Session viewer-web · skipped by settings (viewer-*)",
            "Session build · command /bin/sh", "Session board"])
        for line in (f"    attach notes  {home}", f"    shell  {home} · would show itself", f"    dashboard  {home}"):
            self.assertIn(line, expected)
        review = frames[1].splitlines()
        self.assertEqual(review[2:2 + len(expected)], expected)
        self.restore.assert_not_called()

    def test_review_opens_from_every_row_of_a_save(self):
        frames = self.play("aqjaqjaq", height=40)
        self.assertRegex(frames[3], r"\n› +▾ desk")
        self.assertRegex(frames[6], r"\n› +shell  main  sh")
        for review in (frames[1], frames[4], frames[7]):
            self.assertTrue(review.startswith("Restore all · "))
            self.assertIn("Session desk", review)

    def test_long_review_scrolls_with_the_layout_review_keys(self):
        steps = [saved.AllStep(f"s{number}", "skip", [f"Session s{number} · skipped by settings (s*)"])
                 for number in range(30)]
        with patch.object(saved, "review_all", return_value=steps):
            frames = self.play("ajjGkg \x04\x15", height=12)
        hints = [frame.splitlines()[-1] for frame in frames[1:]]
        self.assertEqual(hints, [f"Nothing changes until y · ↑↓ scroll {first}–{first + 8}/30"
                                 for first in (1, 2, 3, 22, 21, 1, 10, 14, 10)])
        self.assertEqual(frames[4].splitlines()[2], "Session s21 · skipped by settings (s*)")
        self.assertEqual(frames[4].splitlines()[-2], "Session s29 · skipped by settings (s*)")
        self.restore.assert_not_called()

    def test_day_and_transcripts_rows_ask_for_a_save(self):
        with patch.object(saved, "review_all") as review:
            frames = self.play("kaGa")
        self.assertRegex(frames[1], r"\n› ▾ \S")
        self.assertIn(als_pane.RESTORE_ALL_SELECT, frames[2])
        self.assertIn("› ▸ Recent transcripts", frames[3])
        self.assertIn(als_pane.RESTORE_ALL_SELECT, frames[4])
        review.assert_not_called()
        self.restore.assert_not_called()

    def test_yes_reports_the_summary_and_points_at_help_when_a_session_failed(self):
        outcomes = ([saved.AllResult("desk", saved.RESTORED, []), saved.AllResult("notes", saved.FAILED, []),
                     saved.AllResult("viewer-web", saved.SKIPPED, [])],
                    [saved.AllResult("desk", saved.RESTORED, []), saved.AllResult("notes", saved.RESTORED, [])],
                    [saved.AllResult("desk", saved.RESTORED, [], 2), saved.AllResult("notes", saved.RESTORED, [], 1)],
                    [saved.AllResult("desk", saved.RESTORED, [], 1), saved.AllResult("notes", saved.FAILED, [])])
        for results, message in zip(outcomes, ("Restored 1 session · 1 skipped · 1 failed · ? explains",
                                               "Restored 2 sessions", "Restored 2 sessions · 3 not attached",
                                               "Restored 1 session · 1 failed · 1 not attached · ? explains")):
            with self.subTest(message=message):
                self.restore.return_value = results
                frames = self.play("ay", height=40)
                self.assertEqual(frames[-1].splitlines()[-2], message)
                self.restore.assert_called_once_with(self.data, als_pane)
                self.restore.reset_mock()

    def test_missing_or_changed_save_stops_yes(self):
        for change in (self.path.unlink, lambda: saved.write_save(self.path, dict(self.data, windows=[]))):
            with self.subTest(change=change):
                frames = self.play("ay", before_yes=change)
                self.assertIn("Cannot restore: Selected save missing or changed. Reopen Saved chats.",
                              " ".join(frames[-1].split()))
                self.restore.assert_not_called()
                self.path.unlink(missing_ok=True)

    def test_changed_settings_stop_yes_until_reviewed_again(self):
        frames = self.play("ay", before_yes=lambda: self.configure('[restore.sessions]\nnotes = "skip"\n'))
        self.assertIn("Session desk", frames[1])
        self.assertIn(als_pane.RESTORE_ALL_CHANGED, frames[-1])
        self.restore.assert_not_called()

    def test_settings_error_replaces_the_review(self):
        self.configure(f'[restore.programs]\neditor = ["{self.home}/bin/absent"]\n')
        frames = self.play("ay")
        self.assertIn("Cannot restore: check configuration with cat-herdr config --check", " ".join(frames[1].split()))
        self.assertNotIn(als_pane.RESTORE_ALL_PROMPT, frames[1])
        self.restore.assert_not_called()

    def test_a_window_too_narrow_for_the_prompt_offers_only_cancel(self):
        frames = self.play("ay\x1b", width=20)
        self.assertEqual(frames[1], "Enlarge window · E…")
        self.assertEqual(frames[2], frames[1])
        self.assertIn("Restore cancelled", frames[3])
        self.restore.assert_not_called()

    def test_help_explains_a_and_that_only_it_starts_programs(self):
        text = " ".join(action for _, rows in als_pane.SAVED_CHATS_HELP for row in rows for action in row[1:2])
        keys = [row[0] for _, rows in als_pane.SAVED_CHATS_HELP for row in rows]
        self.assertIn("a", keys)
        self.assertIn("the programs listed under [restore.programs] start", text)
        self.assertIn("r and R never start them", text)

    def test_help_explains_nested_panes_and_why_one_is_left_as_a_shell(self):
        text = " ".join(action for _, rows in als_pane.SAVED_CHATS_HELP for row in rows for action in row[1:2])
        for words in ("gets a client attached to it again", "the pane that ran the dashboard runs it again",
                      "unsafe session name", "could not read tmux clients", "would show itself", "session NAME missing",
                      "1 not attached", "Editors and other programs still need [restore.programs]"):
            self.assertIn(words, text)


if __name__ == "__main__":
    unittest.main()

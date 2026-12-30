import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
    from . import test_saved
    from .test_saved import A, B
else:
    import _isolated_environment
    import test_saved
    from test_saved import A, B

import als_pane
from cat_herdr import als_pane as packaged_pane
from cat_herdr import saved

ROOT = Path(__file__).resolve().parents[1]
BUSY = "Another Cat Herdr is restoring"
HOLDING = f"""
import sys, time
sys.path.insert(0, {str(ROOT / "src")!r})
from cat_herdr import saved
with saved.restore_lock():
    print("held", flush=True)
    time.sleep(60)
"""


class OneRestoreCase(unittest.TestCase):
    chat = test_saved.RestoreTests.chat
    row = test_saved.RestoreTests.row
    tmux = test_saved.RestoreTests.tmux

    def setUp(self):
        test_saved.RestoreTests.setUp(self)
        self.lock = self.path.with_name("restore.lock")

    def save(self, *chats, server="elsewhere:9"):
        """A save of another tmux server, in the history too."""
        data = dict(version=1, saved_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), tmux_server=server,
                    chats=list(chats), not_saved=[])
        with saved.save_lock():
            saved.write_save(self.path, data)
            saved.write_history(data, "manual")
        return data

    def lock_is_free(self):
        try:
            with saved.restore_lock():
                return True
        except saved.LayoutError as error:
            self.assertEqual(str(error), BUSY)
            return False

    @contextlib.contextmanager
    def another_restores(self):
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def play(self, *keys, feed=lambda: ([], {})):
        """The frames of Saved chats while these keys are pressed; a key that is a function is called instead."""
        screen, lines, frames, keys = Mock(), {}, [], [*keys, "\x03"]
        screen.getmaxyx.return_value = (24, 120)
        screen.erase.side_effect = lines.clear

        def paint(y, x, text, *style):
            line = lines.setdefault(y, list(" " * 120))
            line[x:x + len(text)] = text

        def read():
            frames.append("\n".join("".join(lines[y]).rstrip() for y in sorted(lines)))
            key = keys.pop(0)
            if callable(key):
                key()
                return -1
            return ord(key)

        def read_text():
            return chr(read())

        screen.addstr.side_effect, screen.getch.side_effect, screen.get_wch.side_effect = paint, read, read_text
        packaged_pane.saved_chats_page(screen, Mock(), feed, feed(), time.monotonic() + 600, set(), Mock(),
                                       pane=self.pane)
        return frames


class LockTests(OneRestoreCase):
    def test_it_is_free_after_the_process_that_held_it_is_killed(self):
        holder = subprocess.Popen([sys.executable, "-B", "-c", HOLDING], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline(), "held\n")
            self.assertFalse(self.lock_is_free())
        finally:
            holder.kill()
            holder.communicate(timeout=10)
        self.assertTrue(self.lock.exists())
        self.assertTrue(self.lock_is_free())

    def test_it_is_free_after_an_exception(self):
        for failure in (RuntimeError, KeyboardInterrupt):
            with self.subTest(failure=failure.__name__):
                with self.assertRaises(failure), saved.restore_lock():
                    raise failure
                self.assertTrue(self.lock_is_free())

    def test_a_program_that_shares_the_descriptor_does_not_keep_it(self):
        with saved.restore_lock():
            inode = self.lock.stat().st_ino
            shared = next(os.dup(number) for number in range(3, 256) if self.inode(number) == inode)
        self.addCleanup(os.close, shared)
        self.assertTrue(self.lock_is_free())

    def inode(self, number):
        try:
            return os.fstat(number).st_ino
        except OSError:
            return None

    def test_a_lock_file_that_cannot_be_opened_opens_nothing_and_says_why(self):
        self.save(self.chat("codex", A, "desk", "a", "one"))
        self.lock.mkdir()
        tmux = self.tmux()
        said = io.StringIO()
        pane = Mock()
        pane.session_snapshot.return_value = ([], {}, "")
        with contextlib.redirect_stderr(said):
            self.assertEqual(saved.restore_command([], pane), 1)
        self.assertIn("could not open restore.lock", said.getvalue())
        self.assertEqual(tmux.changes(), [])


class PageTests(OneRestoreCase):
    panes = (als_pane, packaged_pane)

    def test_choosing_a_destination_gives_way_and_works_once_the_other_is_done(self):
        listed = "101\t$1\tanchor\t%1\t\n"
        for self.pane in self.panes:
            with self.subTest(pane=self.pane.__name__):
                self.save(self.chat("codex", A, "desk", "a", "one"))
                self.tmux()
                with patch.object(saved, "layout_tmux", return_value=listed), \
                        patch.object(saved, "check_started_pane"), \
                        patch.object(saved, "open_chat", return_value="%7") as opening:
                    with self.another_restores():
                        frames = self.play("j", "j", "D", *"fresh", "\n", "y")
                    self.assertIn("New session fresh", frames[-2])
                    self.assertIn(f"Cannot place chat · {BUSY}", frames[-1])
                    opening.assert_not_called()
                    frames = self.play("j", "j", "D", *"fresh", "\n", "y")
                    self.assertIn("Opened 1 chat in fresh", frames[-1])
                    opening.assert_called_once()

    def test_a_restore_works_in_the_dashboard_that_gave_way_before(self):
        for self.pane in self.panes:
            with self.subTest(pane=self.pane.__name__), contextlib.ExitStack() as stack:
                self.save(self.chat("codex", A, "desk", "a", "one"))
                tmux = self.tmux()
                stack.enter_context(self.another_restores())
                changed = []

                def other_is_done():
                    changed.extend(tmux.changes())
                    stack.close()

                frames = self.play("r", "\n", "y", other_is_done, "r", "\n", "y")
                self.assertIn(BUSY, frames[3])
                self.assertEqual(changed, [])
                self.assertIn("Opened 1 chat", frames[-1])
                self.assertEqual(tmux.changes(), ["new-session", "set-option"])

    def test_a_chat_found_running_is_shown_as_running(self):
        self.pane = packaged_pane
        self.save(self.chat("codex", A, "desk", "a", "one"))
        self.tmux()
        row, records = self.row("elsewhere", "codex", A)
        answers = [([], {}), ([row], records)]
        frames = self.play("r", "\n", "y", feed=lambda: answers.pop(0) if len(answers) > 1 else answers[0])
        self.assertIn("Opened 0 chats", frames[-1])
        self.assertRegex(frames[-1], r"running +codex +one")

    def test_a_review_that_the_other_restore_has_changed_says_another_restores(self):
        self.pane = Mock()
        self.pane.session_snapshot.return_value = ([], {}, "")
        self.save(self.chat("codex", A, "desk", "a", "one"))
        self.tmux()
        with patch.object(saved, "live_marks", side_effect=[(set(), {}), (set(), {}), ({"desk"}, {})]), self.another_restores():
            frames = self.play("a", "\n", "y")
        self.assertIn(f"Cannot restore: {BUSY}", frames[-1])


class SecondLookTests(OneRestoreCase):
    def restore(self, *running, renames=None):
        """Restore the save as planned with nothing running, when these (name, id) chats have been started since."""
        plan = saved.choose(saved.restore_plan([], {}))
        rows, records = [], {}
        for number, (name, ident) in enumerate(running, 1):
            row, record = self.row(name, "codex", ident, pane=f"%{number}")
            rows.append(row)
            records.update(record)
        return plan, saved.restore_chats(plan, renames, lambda: (rows, records))

    def server(self):
        return json.loads(self.path.read_text())["tmux_server"]

    def test_only_a_restore_that_found_every_chat_running_is_recorded(self):
        window = dict(session="desk", window="main", layout="", panes=[
            dict(folder=str(self.home), command="codex", chat=f"codex:{A}"),
            dict(folder=str(self.home), command="codex", chat=f"codex:{B}")])
        for running, recorded in (([("one", A)], []), ([("one", A), ("two", B)], ["elsewhere:9"])):
            with self.subTest(running=len(running)):
                data = self.save(self.chat("codex", A, "desk", "a", "one"), self.chat("codex", B, "desk", "b", "two"))
                saved.write_save(self.path, dict(data, windows=[window]))
                tmux = self.tmux()
                with patch.object(saved, "open_chat", return_value=""):
                    _, results = self.restore(*running)
                self.assertEqual([opened for _, _, opened in results], [False, False])
                self.assertEqual(self.server(), "elsewhere:9")
                self.assertEqual(list(saved.restored_times()), recorded)
                self.assertEqual(tmux.changes(), [])

    def test_a_chat_found_running_is_not_called_clashing(self):
        self.save(self.chat("codex", A, "desk", "a", "one"), self.chat("codex", B, "desk", "b", "two"))
        self.tmux(sessions={"desk"})
        plan, results = self.restore(("one", A))
        self.assertEqual([chat["name"] for chat in plan["clashed"]], ["two"])
        self.assertEqual([(state, opened) for _, state, opened in results], [("running", False), ("open", True)])

    def test_each_chat_costs_one_snapshot_and_one_read_of_the_marks(self):
        self.save(self.chat("codex", A, "desk", "a", "one"), self.chat("codex", B, "desk", "b", "two"))
        tmux = self.tmux()
        plan = saved.restore_plan([], {})
        tmux.calls.clear()
        snapshot = Mock(return_value=([], {}))
        saved.restore_chats(plan, snapshot=snapshot)
        self.assertEqual(snapshot.call_count, 2)
        marks = [call for call in tmux.calls if call[1] == "list-panes" and saved.MARK in call[-1]]
        self.assertEqual(len(marks), 2)


if __name__ == "__main__":
    unittest.main()

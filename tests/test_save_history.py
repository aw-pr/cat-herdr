import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cat_herdr import saved

NOW = 1_800_000_000


def stamp(seconds):
    return saved.time.strftime("%Y-%m-%dT%H:%M:%SZ", saved.time.gmtime(seconds))


def chat(session_id, tmux_session="work", provider="claude"):
    return dict(provider=provider, session_id=session_id, tmux_session=tmux_session, folder="/tmp", name="n")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.directory, True)
        patcher = patch.object(saved, "save_path", lambda: self.directory / "saved-chats.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        clock = patch.object(saved.time, "time", lambda: NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def data(self, chats, age=0):
        return dict(version=1, saved_at=stamp(NOW - age), tmux_server="", chats=chats, not_saved=[])

    def names(self):
        return sorted(path.name for path in (self.directory / "saves").iterdir())

    def test_entry_is_named_from_saved_at_with_modes_and_kind(self):
        saved.write_history(self.data([chat("a")]), "manual")
        [path] = (self.directory / "saves").iterdir()
        self.assertEqual(path.name, stamp(NOW).replace(":", "-") + ".json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.directory / "saves").stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(path.read_text())["kind"], "manual")

    def test_taken_names_get_a_number(self):
        for _ in range(3):
            saved.write_history(self.data([chat("a")]), "manual")
        base = stamp(NOW).replace(":", "-")
        self.assertEqual(self.names(), [f"{base}-2.json", f"{base}-3.json", f"{base}.json"])

    def test_automatic_save_is_kept_only_when_the_chats_change(self):
        saved.write_history(self.data([chat("a")], 10), "manual")
        saved.write_history(self.data([chat("a")]), "automatic")
        self.assertEqual(len(self.names()), 1)
        saved.write_history(self.data([chat("a", "other")]), "automatic")
        self.assertEqual(len(self.names()), 2)
        saved.write_history(self.data([chat("a", "other")]), "manual")
        self.assertEqual(len(self.names()), 3)

    def test_pruning_keeps_the_boundary_and_the_newest(self):
        saved.write_history(self.data([chat("a")], 604801), "manual")
        saved.write_history(self.data([chat("b")], 604800), "manual")
        self.assertEqual(len(self.names()), 1)
        saved.write_history(self.data([chat("c")], 0), "manual")
        self.assertEqual(len(self.names()), 2)
        with patch.object(saved.time, "time", lambda: NOW + 10 * 86400):
            saved.write_history(self.data([chat("d")], -10 * 86400), "manual")
        self.assertEqual(len(self.names()), 1)

    def test_files_that_are_not_saves_are_left_and_not_listed(self):
        saves = self.directory / "saves"
        saves.mkdir()
        (saves / "a.json").write_text("not json")
        (saves / "b.json").write_text(json.dumps(dict(version=2, chats=[])))
        (saves / "c.json").write_text(json.dumps(dict(version=1)))
        self.assertEqual(saved.history_entries(), [])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(saved.saves_command([]), 1)
        self.assertEqual(err.getvalue(), "No saves\n")
        saved.write_history(self.data([chat("a")], 604900), "manual")
        self.assertEqual(len(self.names()), 4)

    def test_saves_lists_newest_first_with_changes(self):
        saved.write_history(self.data([chat("a"), chat("b")], 200), "manual")
        saved.write_history(self.data([chat("b", "moved"), chat("c")], 100), "automatic")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(saved.saves_command([]), 0)
        first, second = out.getvalue().splitlines()
        self.assertTrue(first.startswith("1  ") and "automatic  2 chats  +1 −1" in first, first)
        self.assertTrue(second.startswith("2  ") and second.endswith("manual  2 chats"), second)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(saved.saves_command(["x"]), 2)
        self.assertEqual(err.getvalue(), "usage: cat-herdr saves\n")

    def test_restore_rejects_a_bad_number_and_bad_arguments(self):
        saved.write_history(self.data([chat("a")]), "manual")
        for bad in ("0", "2", "abc", "1.5", "-1"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(saved.restore_command(["--from", bad], None), 1)
            self.assertEqual(err.getvalue(), f"No save {bad} · cat-herdr saves lists them\n")
        for args in (["--bogus"], ["--from"], ["--from", "1", "--from", "1"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(saved.restore_command(args, None), 2)
            self.assertEqual(err.getvalue(), "usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]"
                                             " | --layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
                                             " | --all [--from N] [-n|--dry-run]\n")


if __name__ == "__main__":
    unittest.main()

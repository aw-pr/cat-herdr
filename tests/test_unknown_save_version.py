import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

import als_pane
from cat_herdr import als_pane as packaged_pane
from cat_herdr import saved

A, B = "a0000000-1111-4111-8111-aaaaaaaaaaaa", "b0000000-2222-4222-8222-bbbbbbbbbbbb"
LIVE = "/tmp/version socket:77"
NOTICE = "Unknown save file version · automatic saves off · S on Saved chats replaces it"
LAYOUT = '{"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":0,"I":"%1"}}'


def live(ident=A):
    """(rows, records) of one chat on the live server."""
    key = f"tmux:{LIVE}:%1:4242"
    row = dict(key=key, name="desk", status="idle",
               tmux=dict(key=key, pane="%1", session="desk", cwd="/srv", source="codex"))
    return [row], {key: dict(source="codex", harness_session_id=ident)}


def save_file(version=1):
    return dict(version=version, saved_at="2026-12-28T01:02:03Z", tmux_server=LIVE, not_saved=[], chats=[
        dict(provider="codex", session_id=B, tmux_session="desk", folder="/srv", name="desk")])


class UnknownVersionCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "CODEX_HOME": str(self.home / "codex")}))
        self.path = saved.save_path()
        windows = [dict(session="desk", window="main", layout=LAYOUT,
                        panes=[dict(id="%1", folder="/srv", command="codex")])]
        self.enterContext(patch.object(saved, "read_inventory", return_value=dict(server=LIVE, windows=windows)))
        self.enterContext(patch.object(saved, "launcher_marks", return_value={}))
        self.enterContext(patch.object(saved, "pane_marks", return_value={}))

    def put(self, version):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(save_file(version)), encoding="utf-8")
        return self.path.read_bytes()

    def ids(self):
        return [chat["session_id"] for chat in saved.load_save(self.path).get("chats", ())]

    def opened(self):
        auto = saved.DashboardAutosave()
        auto.remember(*live())
        return auto


class BackToVersionOneTests(UnknownVersionCase):
    def test_automatic_saves_resume(self):
        before = self.put(2)
        auto = self.opened()
        self.assertEqual(auto.refresh()[1], NOTICE)
        self.assertEqual(self.path.read_bytes(), before)
        self.put(1)
        auto.last_attempt = None
        auto.remember(*live())
        self.assertEqual(auto.refresh(), (0, ""))
        self.assertEqual(self.ids(), [A])
        auto.remember(*live(B))
        self.assertEqual(auto.save(), (True, ""))
        self.assertEqual(self.ids(), [B])

    def test_the_save_at_exit_keeps_a_file_it_has_not_read(self):
        self.put(2)
        auto = self.opened()
        self.assertEqual(auto.refresh()[1], NOTICE)
        before = self.put(1)
        self.assertEqual(auto.save(), (False, ""))
        self.assertEqual(self.path.read_bytes(), before)


class MessageTests(UnknownVersionCase):
    def screen(self, width, keys):
        """A screen that plays (key, what to do before it), and the lines of each frame it showed."""
        screen, frames, lines = Mock(), [], {}
        screen.getmaxyx.return_value = (24, width)
        screen.erase.side_effect = lines.clear

        def draw(y, x, text, *style):
            self.assertLessEqual(x + len(text), width)
            line = lines.setdefault(y, list(" " * width))
            line[x:x + len(text)] = text

        sequence = iter(keys)

        def read():
            frames.append(["".join(lines[y]).rstrip() for y in sorted(lines)])
            key, act = next(sequence)
            if act:
                act()
            return key

        screen.addstr.side_effect = draw
        screen.getch.side_effect = read
        return screen, frames

    def page(self, width, keys, auto):
        """The frames of Saved chats, which refreshes at every turn."""
        screen, frames = self.screen(width, keys)
        clock = Mock(side_effect=range(10_000, 1_000_000, 3))
        with patch.object(packaged_pane.time, "monotonic", clock):
            packaged_pane.saved_chats_page(screen, auto, live, live(), 0, {"desk"}, Mock())
        return [" ".join(line.strip() for line in frame) for frame in frames]

    def test_the_page_shows_all_of_it_in_a_narrow_pane_until_the_file_is_version_one_again(self):
        self.put(2)
        auto = self.opened()
        auto.last_attempt = 10_000
        first, still, back = self.page(40, [(-1, None), (-1, lambda: self.put(1)), (3, None)], auto)
        self.assertIn(NOTICE, first)
        self.assertIn(NOTICE, still)
        self.assertNotIn("Unknown save file version", back)

    def test_a_due_save_on_the_page_leaves_the_pages_own_message_first(self):
        before = self.put(2)
        auto = self.opened()
        auto.last_attempt = 10_000

        def make_due():
            auto.last_attempt = None

        first, told, back = self.page(100, [(ord("B"), make_due), (ord("j"), None), (3, None)], auto)
        self.assertIn(NOTICE, first)
        self.assertIsNotNone(auto.last_attempt)
        self.assertIn("No save from before a restart", told)
        self.assertNotIn(NOTICE, told)
        self.assertIn(NOTICE, back)
        self.assertEqual(self.path.read_bytes(), before)

    def test_both_dashboards_show_what_fits_in_a_narrow_pane(self):
        for pane in (als_pane, packaged_pane):
            with self.subTest(pane=pane.__name__):
                before = self.put(2)
                screen, frames = self.screen(40, [(ord("j"), None), (ord("q"), None)])
                with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                     patch.object(pane.curses, "has_colors", return_value=False), \
                     patch.object(pane, "session_snapshot", return_value=(*live(), "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                     patch.object(pane, "active_runs", return_value=[]), \
                     patch.object(pane, "current_alerts", return_value=[]):
                    pane.run(screen, pane.Settings(autometta=False))
                self.assertTrue(frames[0][-1].startswith("Unknown save file version"), frames[0][-1])
                self.assertNotIn("Unknown save file version", "\n".join(frames[1]))
                self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

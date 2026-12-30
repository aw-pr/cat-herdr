import curses
import json
import os
import re
import sys
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
    from .test_als_dashboard import chosen, painted
    from .test_saves_browser import A, B, C, D, PANES, SavesCase
else:
    import _isolated_environment
    from test_als_dashboard import chosen, painted
    from test_saves_browser import A, B, C, D, PANES, SavesCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.cat_herdr import als_pane as packaged_pane
from src.cat_herdr import saved

HOUR = 3600
STARTED = "2026-11-03T12:00:00Z"


def stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_day(text):
    return time.strftime("%Y-%m-%d", time.localtime(saved.iso_epoch(text)))


class HeldTimes:
    """A reader that gives the grid the times a test hands it, when the test hands them over."""

    def __init__(self, chats):
        self.waiting = []
        self.done = threading.Event()
        self.done.set()
        HeldTimes.last = self

    def collect(self):
        found, self.waiting = self.waiting, []
        return found

    def close(self):
        pass


class GridCase(SavesCase):
    """Saved chats played on its own, with transcripts under the private home."""

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")})
        env.start()
        self.addCleanup(env.stop)
        self.now = time.time()
        self.readers = []
        reader = packaged_pane.TranscriptTimes
        case = self

        class Watched(reader):
            def __init__(self, chats):
                super().__init__(chats)
                case.readers.append(self)

        self.watched = Watched

    def claude(self, ident, lines, folder="proj", mtime=None):
        path = self.home / ".claude" / "projects" / folder / f"{ident}.jsonl"
        return self.write(path, lines, mtime)

    def codex(self, ident, lines, mtime=None):
        path = self.home / ".codex" / "sessions" / "2026" / "11" / "09" / f"rollout-2026-11-09T09-00-00-{ident}.jsonl"
        return self.write(path, lines, mtime)

    @staticmethod
    def write(path, lines, mtime):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def said(self, used, role="user", **more):
        return dict(type=role, timestamp=stamp(used), message=dict(role=role, content="hello"), **more)

    def read_all(self):
        """Wait until the grid's reader has read every transcript; the next frame then shows them."""
        self.assertTrue(self.readers[-1].done.wait(10))

    def play(self, pane, keys, size=(24, 120), reader=None):
        """Lines of the page, one frame before each key, and the style of each line; Ctrl-C ends it."""
        self.screen = screen = Mock()
        screen.getmaxyx.return_value = size
        frames, self.styles, pending = [], [], iter(keys)

        def read_key():
            height, width = screen.getmaxyx()
            frames.append(painted(screen, max(width, size[1])))
            self.styles.append({call.args[0]: call.args[3] for call in reversed(screen.addstr.call_args_list)
                                if len(call.args) > 3})
            screen.addstr.reset_mock()
            key = next(pending, 3)
            return ord(key) if isinstance(key, str) else key

        screen.getch.side_effect = read_key
        with patch.object(packaged_pane, "TranscriptTimes", reader or self.watched):
            quits = pane.saved_chats_page(screen, Mock(refresh_when_due=Mock(return_value="")), lambda: ([], {}), ([], {}),
                                          time.monotonic() + 600, set(), Mock())
        self.assertIs(quits, True)
        return frames

    @staticmethod
    def row(frame, name):
        found = [(y, line) for y, line in frame.items() if y and f" {name} " in line + " "]
        assert len(found) == 1, (name, frame)
        return found[0]

    def line(self, frame, name):
        return self.row(frame, name)[1]

    @staticmethod
    def text(frame):
        return "\n".join(frame.values())


class FirstDatedLineTests(GridCase):
    def test_the_first_dated_line_of_a_claude_transcript_is_not_its_first_message(self):
        path = self.claude(A, [dict(type="summary", summary="undated"),
                               {"type": "file-history-snapshot", "snapshot": dict(timestamp="2020-01-01T00:00:00Z")},
                               dict(type="system", timestamp=STARTED, content="start"),
                               self.said(self.now - 2 * HOUR), self.said(self.now - HOUR, "assistant"),
                               dict(type="system", timestamp=stamp(self.now - 30), content="note")], mtime=self.now - 9 * HOUR)
        self.assertEqual(saved.first_dated_epoch(path), saved.iso_epoch(STARTED))
        self.assertEqual(saved.chat_times(self.chat(A, "web", "a", "one"), saved.TranscriptFinder()),
                         (saved.iso_epoch(stamp(self.now - HOUR)), saved.iso_epoch(STARTED)))

    def test_the_first_dated_line_of_a_codex_transcript_is_its_session_header(self):
        path = self.codex(D, [dict(type="session_meta", timestamp=STARTED, payload=dict(id=D, cwd="/x", source="cli")),
                              dict(type="event_msg", timestamp=stamp(self.now - HOUR), payload=dict(type="agent_message", message="hi")),
                              dict(type="event_msg", timestamp=stamp(self.now - 30), payload=dict(type="token_count"))])
        self.assertEqual(saved.first_dated_epoch(path), saved.iso_epoch(STARTED))
        self.assertEqual(saved.chat_times(self.chat(D.upper(), "cx", "c", "four", "codex"), saved.TranscriptFinder()),
                         (saved.iso_epoch(stamp(self.now - HOUR)), saved.iso_epoch(STARTED)))

    def test_a_transcript_with_no_dated_line_gives_no_times(self):
        path = self.claude(A, [dict(type="summary", summary="undated"), dict(type="user", message=dict(role="user", content="hi")),
                               dict(type="system", timestamp="not a time", content="x")], mtime=self.now - HOUR)
        (path.parent / "broken.jsonl").write_text("{not json\n")
        finder = saved.TranscriptFinder()
        self.assertIsNone(saved.first_dated_epoch(path))
        self.assertIsNone(saved.first_dated_epoch(path.parent / "broken.jsonl"))
        self.assertIsNone(saved.first_dated_epoch(path.parent / "missing.jsonl"))
        self.assertEqual(saved.chat_times(self.chat(A, "web", "a", "one"), finder), (None, None))
        self.assertEqual(saved.chat_times(self.chat(B, "web", "b", "two"), finder), (None, None))

    def test_a_dated_line_that_is_no_message_gives_a_created_date_and_no_last_use(self):
        self.claude(A, [dict(type="system", timestamp=STARTED, content="no message")])
        self.assertEqual(saved.chat_times(self.chat(A, "web", "a", "one"), saved.TranscriptFinder()),
                         (None, saved.iso_epoch(STARTED)))

    def test_a_session_id_that_is_no_id_is_never_searched_for(self):
        outside = self.write(self.home / ".claude" / "outside.jsonl", [dict(type="system", timestamp=STARTED)], None)
        finder = saved.TranscriptFinder()
        for ident in ("../outside", "*", "a0000000-1111-4111-8111-aaaaaaaaaaa*"):
            with self.subTest(ident=ident):
                self.assertIsNone(finder.path(self.chat(ident, "web", "a", "one")))
                self.assertIsNone(finder.path(self.chat(ident, "web", "a", "one", "codex")))
        self.assertEqual(finder.path(dict(self.chat(A, "web", "a", "one"), path=outside)), outside)

    def test_the_date_is_the_local_one(self):
        zone = patch.dict(os.environ, {"TZ": "ABC+11"})
        zone.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(zone.stop)
        self.assertEqual(saved.local_date(saved.iso_epoch("2026-11-03T05:00:00Z")), "2026-11-02")
        self.assertEqual(saved.local_date(float("inf")), "")


class GridWidthTests(unittest.TestCase):
    def test_folder_goes_first_then_created(self):
        seen = set()
        for room in range(20, 200):
            name, folder, created = packaged_pane.grid_widths(room, 9, 14)
            seen.add((bool(folder), created))
            self.assertFalse(folder and not created, room)
            self.assertGreaterEqual(name, 1)
            used = 6 + name + 2 + 9 + (12 if created else 0) + 2 + 8 + (folder + 2 if folder else 0) + 2 + 9
            self.assertLessEqual(used, max(room, 39), room)
        self.assertEqual(seen, {(True, True), (False, True), (False, False)})
        self.assertEqual(packaged_pane.grid_widths(159, 9, 14), (9, 14, True))
        self.assertEqual(packaged_pane.grid_widths(54, 4, 6)[1:], (0, False))

    def test_a_long_name_and_folder_share_what_is_left(self):
        name, folder, created = packaged_pane.grid_widths(100, 80, 60)
        self.assertEqual((name + folder, created), (48, True))
        self.assertGreaterEqual(min(name, folder), packaged_pane.GRID_TEXT_ROOM)


class GridPageTests(GridCase):
    def test_r_on_a_session_under_recent_transcripts_ticks_that_session_alone(self):
        for number, (ident, folder, title) in enumerate(((A, "a", "amber"), (C, "b", "cedar"), (B, "a", "birch"))):
            used = self.now - (number + 1) * HOUR
            self.claude(ident, [self.said(used, entrypoint="cli", cwd=str(self.home / folder)), dict(customTitle=title)],
                        mtime=self.now - number * 60)
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux()

                def keys():
                    yield from ("G", "l", "j", "r")
                    self.read_all()
                    yield from (-1, "\n", "y")

                frames = self.play(pane, keys())
                self.assertEqual(chosen(frames[3]), "›   ▾ a  2 chats  r restore")
                grid = frames[5]
                self.assertEqual(grid[0], "Restore · Recent transcripts")
                self.assertIn("2 chats ticked", grid.values())
                self.assertEqual([line.split()[:4] for line in list(grid.values())[2:5]],
                                 [["›", "[x]", "amber", "1h"], ["[", "]", "cedar", "2h"], ["[x]", "birch", "3h", "ago"]])
                self.assertEqual(frames[6][1], "Restore 2 chats? y yes · Esc back")
                self.assertNotIn("cedar", self.text(frames[6]))
                self.assertIn("Opened 2 chats", self.text(frames[7]))
                self.assertEqual(self.tmux.changes(), ["new-session", "set-option", "new-window", "set-option"])
                self.assertEqual([call[-1] for call in self.tmux.calls if call[1].startswith("new-")], [A, B])

    def test_dropped_and_no_codex_rows_are_dim_have_no_box_and_say_why(self):
        one = self.chat(A, "web", "a", "one")
        self.entry("newest", "manual", [one, self.chat(B, "web", "b", "two"), self.chat(D, "cx", "c", "four", "codex"),
                                        dict(one, tmux_session="copy", name="again"), self.chat(C, "api", "gone", "three")])
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux()
                frames = self.play(pane, ["r", "j", "j", " ", "j", " ", "j", " ", "g", " ", "\n"])
                grid = frames[1]
                self.assertTrue(grid[0].startswith(f"Restore · Today {self.clock('newest')}  manual  5 chats"))
                self.assertEqual(grid[1].split(), ["Name", "Last", "used", "Created", "Provider", "Folder", "State"])
                self.assertEqual([self.line(grid, name).split() for name in ("one", "two", "four", "again", "three")],
                                 [["›", "[x]", "one", "-", "-", "claude", "~/a", "open", "Space", "tick", "↵", "review"],
                                  ["[x]", "two", "-", "-", "claude", "~/b", "open"],
                                  ["four", "-", "-", "codex", "~/c", "no", "codex"],
                                  ["again", "-", "-", "claude", "~/a", "dropped"],
                                  ["three", "-", "-", "claude", "~/gone", "no", "folder"]])
                self.assertNotIn(str(self.home), self.text(grid))
                dim = {name: self.styles[1][self.row(grid, name)[0]] for name in ("one", "two", "four", "again", "three")}
                self.assertEqual(dim, dict(one=curses.A_BOLD, two=0, four=curses.A_DIM, again=curses.A_DIM, three=curses.A_DIM))
                for frame, name, why in ((frames[4], "four", "codex is not on the PATH"),
                                         (frames[6], "again", "the same chat is in a row above"),
                                         (frames[8], "three", "its folder is gone")):
                    self.assertIn(name, chosen(frame))
                    self.assertNotIn("[", chosen(frame))
                    self.assertEqual(frame[22], f"2 chats ticked · Cannot tick this row: {why}")
                    self.assertEqual(self.styles[frames.index(frame)][self.row(frame, name)[0]], curses.A_DIM)
                self.assertEqual(frames[10][22], "1 chat ticked")
                self.assertEqual((frames[11][1], [line.split()[2] for line in list(frames[11].values())[2:-1]]),
                                 ("Restore 1 chat? y yes · Esc back", ["two"]))
                self.assertEqual(self.tmux.changes(), [])

    def test_times_come_from_the_transcripts_and_a_row_without_one_comes_last(self):
        self.entry("newest", "manual", [self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two"),
                                        self.chat(C, "api", "c", "three"), self.chat(D, "cx", "c", "four", "codex")])
        self.claude(A, [dict(type="system", timestamp=STARTED, content="start"), self.said(self.now - 2 * HOUR - 60),
                        dict(type="system", timestamp=stamp(self.now - 30), content="note")], mtime=self.now - 30 * HOUR)
        self.claude(C, [dict(type="summary", summary="no dated line")], mtime=self.now - 60)
        self.codex(D, [dict(type="session_meta", timestamp="2026-11-09T12:00:00Z", payload=dict(id=D, cwd="/x", source="cli")),
                       dict(type="event_msg", timestamp=stamp(self.now - HOUR - 60), payload=dict(type="agent_message", message="hi"))])
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                def keys():
                    yield "r"
                    self.read_all()
                    yield -1

                grid = self.play(pane, keys())[2]
                self.assertEqual([line.split() for line in list(grid.values())[2:6]],
                                 [["›", "four", "1h", "ago", local_day("2026-11-09T12:00:00Z"), "codex", "~/c", "no", "codex",
                                   "Space", "tick", "↵", "review"],
                                  ["[x]", "one", "2h", "ago", local_day(STARTED), "claude", "~/a", "open"],
                                  ["[x]", "two", "-", "-", "claude", "~/b", "open"],
                                  ["[x]", "three", "-", "-", "claude", "~/c", "open"]])
                self.assertIn("3 chats ticked", grid.values())

    def test_the_transcripts_are_found_and_read_off_the_page_thread(self):
        self.entry("newest", "manual", [self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two")])
        threads = []

        def times(chat, finder):
            threads.append(threading.current_thread())
            return self.now - HOUR, None

        with patch.object(saved, "chat_times", side_effect=times), \
                patch.object(saved.TranscriptFinder, "path", side_effect=AssertionError("searched while drawing")):
            def keys():
                yield "r"
                self.read_all()
                yield -1

            grid = self.play(packaged_pane, keys())[2]
        self.assertEqual(len(threads), 2)
        self.assertNotIn(threading.current_thread(), threads)
        self.assertTrue(all(thread.daemon for thread in threads))
        self.assertIn("1h ago", self.line(grid, "one"))

    def test_a_cell_not_read_yet_shows_it_and_the_page_still_takes_keys(self):
        self.entry("newest", "manual", [self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two")])
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(chat, finder):
            if chat["name"] == "two":
                release.wait(20)
            return self.now - HOUR, saved.iso_epoch(STARTED)

        with patch.object(saved, "chat_times", side_effect=slow):
            def keys():
                yield from ("r", " ", "j", "q")
                self.assertTrue(self.readers[-1].closed.is_set())
                yield "r"
                release.set()
                self.read_all()
                yield -1

            frames = self.play(packaged_pane, keys())
        self.assertEqual(self.line(frames[1], "two").split()[2:4], ["…", "…"])
        self.assertIn("1h ago", self.line(frames[1], "one"))
        self.assertEqual((frames[2][22], chosen(frames[3]).split()[2]), ("1 chat ticked", "two"))
        self.assertEqual((frames[4][0], frames[4][22]), ("Saved chats", "Restore cancelled"))
        self.assertNotIn("…", self.text(frames[6]))

    def test_a_review_in_a_small_window_asks_for_a_larger_one_and_ignores_y(self):
        self.week()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux()

                def keys():
                    yield from ("r", "\n", "y", "y")
                    self.screen.getmaxyx.return_value = (24, 100)
                    yield curses.KEY_RESIZE
                    yield "\x1b"
                    self.screen.getmaxyx.return_value = (4, 30)
                    yield from (curses.KEY_RESIZE, "\n", "\x1b", "\x1b")

                frames = self.play(pane, keys(), size=(4, 30))
                self.assertEqual((frames[1][2], frames[1][3]), ("2 chats ticked", "Space tick · Enter review · …"))
                for frame in (frames[2], frames[3], frames[4], frames[8]):
                    self.assertEqual(frame, {0: "Enlarge window · Esc cancel"})
                self.assertEqual(self.tmux.changes(), [])
                self.assertEqual(frames[5][1], "Restore 2 chats? y yes · Esc back")
                self.assertIn("2 chats ticked", frames[6].values())
                self.assertEqual(frames[9][2], "2 chats ticked")
                self.assertEqual((frames[10][0], frames[10][2]), ("Saved chats", "Restore cancelled"))

    def test_a_resize_redraws_the_grid_with_its_ticks(self):
        self.week()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                def keys():
                    yield from ("r", "j", " ")
                    self.screen.clearok.reset_mock()
                    self.screen.getmaxyx.return_value = (12, 70)
                    yield curses.KEY_RESIZE
                    self.screen.clearok.assert_called_once_with(True)
                    self.screen.getmaxyx.return_value = (9, 55)
                    yield curses.KEY_RESIZE
                    self.screen.getmaxyx.return_value = (30, 160)
                    yield curses.KEY_RESIZE

                frames = self.play(pane, keys(), size=(24, 120))
                wide, mid, narrow, widest = frames[3:7]
                self.assertEqual([frame[1].split() for frame in (wide, mid, narrow, widest)],
                                 [["Name", "Last", "used", "Created", "Provider", "Folder", "State"],
                                  ["Name", "Last", "used", "Created", "Provider", "State"],
                                  ["Name", "Last", "used", "Provider", "State"],
                                  ["Name", "Last", "used", "Created", "Provider", "Folder", "State"]])
                for frame, height in ((wide, 24), (mid, 12), (narrow, 9), (widest, 30)):
                    self.assertEqual(frame[height - 2], "1 chat ticked")
                    self.assertEqual(max(frame), height - 1)
                    self.assertEqual(chosen(frame).split()[:4], ["›", "[", "]", "two"])
                    self.assertEqual(self.line(frame, "one").split()[:2], ["[x]", "one"])
                    self.assertIn("no folder", self.line(frame, "three"))
                self.assertIn("~/b", chosen(wide))
                self.assertNotIn("~/b", chosen(mid))

    def test_the_selection_stays_on_top_until_a_move_and_then_with_its_own_row(self):
        one = self.chat(A, "web", "a", "one")
        self.entry("newest", "manual", [self.chat(B, "web", "b", "two"), one, dict(one, tmux_session="copy", name="again")])
        newer, older = (self.now - 60, None), (self.now - 5 * HOUR, None)

        def names(frame):
            return [re.sub(r"^[› ] (\[.\]|   ) ", "", line).split()[0] for line in list(frame.values())[2:5]]

        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                def untouched():
                    yield "r"
                    HeldTimes.last.waiting = [(1, newer), (2, newer)]
                    yield -1
                    HeldTimes.last.waiting = [(0, older)]
                    yield -1

                frames = self.play(pane, untouched(), reader=HeldTimes)
                self.assertEqual([names(frame) for frame in frames[1:4]],
                                 [["two", "one", "again"], ["one", "again", "two"], ["one", "again", "two"]])
                self.assertEqual([chosen(frame).split()[2] for frame in frames[1:4]], ["two", "one", "one"])

                def moved():
                    yield from ("r", "G")
                    HeldTimes.last.waiting = [(1, newer), (2, newer), (0, older)]
                    yield -1
                    yield from ("k", " ")
                    HeldTimes.last.waiting = [(0, (self.now, None))]
                    yield -1

                frames = self.play(pane, moved(), reader=HeldTimes)
                self.assertEqual([names(frame) for frame in frames[1:4]],
                                 [["two", "one", "again"], ["two", "one", "again"], ["one", "again", "two"]])
                self.assertEqual([chosen(frame).split()[1] for frame in frames[2:4]], ["again", "again"])
                self.assertIn("dropped", chosen(frames[3]))
                self.assertEqual((chosen(frames[5]).split()[:4], frames[5][22]), (["›", "[", "]", "one"], "1 chat ticked"))
                self.assertEqual(names(frames[6]), ["two", "one", "again"])
                self.assertEqual(chosen(frames[6]).split()[:4], ["›", "[", "]", "one"])


if __name__ == "__main__":
    unittest.main()

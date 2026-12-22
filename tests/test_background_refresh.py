import curses
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import als_pane as packaged_pane

WAIT = 10
HEIGHT, WIDTH = 24, 100
NAMES = ("alpha", "beta", "gamma")


class Screen:
    """A window that keeps each painted frame and reads keys from a queue; getch can be held at a gate."""

    def __init__(self):
        self.keys = queue.Queue()
        self.frames = []
        self.cells = {}
        self.wait = None
        self.taken = 0
        self.parked = False
        self.gate = threading.Event()
        self.gate.set()
        self.changed = threading.Condition()

    def getmaxyx(self):
        return HEIGHT, WIDTH

    def timeout(self, milliseconds):
        self.wait = None if milliseconds < 0 else milliseconds / 1000

    def getch(self):
        if not self.gate.is_set():
            with self.changed:
                self.parked = True
                self.changed.notify_all()
            self.gate.wait(WAIT)
            self.parked = False
        try:
            key = self.keys.get(timeout=0.05 if self.wait is None else min(self.wait, 0.05))
        except queue.Empty:
            return -1
        with self.changed:
            self.taken += 1
            self.changed.notify_all()
        return key

    def erase(self):
        self.cells = {}

    def addstr(self, y, x, text, *attributes):
        line = self.cells.setdefault(y, list(" " * WIDTH))
        line[x:x + len(text)] = text

    def refresh(self):
        frame = ["".join(self.cells.get(y, [])).rstrip() for y in range(HEIGHT)]
        with self.changed:
            self.frames.append(frame)
            self.changed.notify_all()

    def __getattr__(self, name):
        return lambda *args, **kwargs: None

    def wait_until(self, condition):
        with self.changed:
            return self.changed.wait_for(condition, WAIT)

    def press(self, key):
        """Send a key and wait until the dashboard has read it; return how many frames were painted before."""
        with self.changed:
            before, taken = len(self.frames), self.taken
        self.keys.put(key)
        self.wait_until(lambda: self.taken > taken)
        return before

    def first(self, wanted, start=0):
        """The first frame from `start` that `wanted` accepts, waiting for one if need be."""
        found = []

        def seen():
            found[:] = [frame for frame in self.frames[start:] if wanted(frame)][:1]
            return bool(found)
        self.wait_until(seen)
        return found[0] if found else None


def shows(name, number):
    return lambda frame: any(f"{name}-{number}" in line for line in frame)


def selected(name):
    return lambda frame: any(line.startswith("›") and f"{name}-" in line for line in frame)


def generations(frames):
    found = []
    for frame in frames:
        for line in frame:
            if "alpha-" in line:
                found.append(int(line.split("alpha-")[1].split()[0]))
                break
    return found


class Clock:
    """time.monotonic that a test can move forward, so a timed refresh falls due at once."""

    def __init__(self):
        self.real = time.monotonic
        self.offset = 0.0

    def __call__(self):
        return self.real() + self.offset

    def advance(self, seconds=2.5):
        self.offset += seconds


class Feed:
    """dashboard_snapshot: read n returns rows named for n; an armed read waits to be released or raises."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reads = []
        self.arrived = threading.Condition(self.lock)
        self.armed = None

    def arm(self, fail=False):
        with self.lock:
            self.armed = dict(fail=fail)

    def __call__(self, known_managed, settings=None):
        with self.lock:
            number = len(self.reads) + 1
            held, self.armed = self.armed, None
            read = dict(number=number, thread=threading.current_thread(), release=threading.Event(),
                        returned=threading.Event())
            self.reads.append(read)
            self.arrived.notify_all()
        if held:
            read["release"].wait(WAIT * 3)
            if held["fail"]:
                read["returned"].set()
                raise RuntimeError("feed broke")
        rows = [dict(key=f"key-{name}", name=f"{name}-{number}", status="idle",
                     tmux=dict(session=name, socket="/nonexistent", pane=f"%{index}", key=f"%{index}"))
                for index, name in enumerate(NAMES, 1)]
        pages = dict(agents=rows, all_agents=rows, runs=[], finished=[], alerts=[], failures=[], orchestrators={})
        records = {row["key"]: dict(source="codex") for row in rows}
        read["returned"].set()
        return pages, records, ""

    def started(self, number):
        with self.lock:
            return self.arrived.wait_for(lambda: len(self.reads) >= number, WAIT)


class Dashboard:
    """run() for one module on its own thread, with its feeds replaced and the clock under the test's control."""

    def __init__(self, test, pane, background=True):
        self.pane = pane
        self.screen, self.feed, self.clock = Screen(), Feed(), Clock()
        self.sessions_threads, self.saves, self.error = [], [], []
        self.stack = ExitStack()
        test.addCleanup(self.close)
        stub = lambda obj, name, **kwargs: self.stack.enter_context(patch.object(obj, name, **kwargs))
        self.stack.enter_context(patch.dict(os.environ, {"TMUX_PANE": ""}))
        for method in ("curs_set", "mousemask", "def_prog_mode", "reset_prog_mode", "endwin"):
            stub(curses, method)
        stub(curses, "has_colors", return_value=False)
        stub(time, "monotonic", new=self.clock)
        if background:
            stub(pane, "background_refresh", new=lambda screen: True)
        stub(pane, "dashboard_snapshot", side_effect=self.feed)
        stub(pane, "tmux_sessions", side_effect=self.sessions)
        stub(pane, "paint_window", new=Mock(return_value={}))
        stub(pane, "show_help", side_effect=lambda *args, **kwargs: None)
        stub(pane.saved, "save_tmux", side_effect=self.save)
        stub(pane.subprocess, "run", side_effect=lambda argv, *a, **k: Mock(returncode=1, stdout="", stderr=""))
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        test.assertIsNotNone(self.screen.first(shows("alpha", 1)), "the first read was never painted")

    def sessions(self, *args, **kwargs):
        self.sessions_threads.append(threading.current_thread())
        return {}, set()

    def save(self, rows, records, *args, **kwargs):
        self.saves.append(sorted(row["name"] for row in rows))
        return self.pane.saved.Save(None, [], [], [], None)

    def run(self):
        try:
            self.pane.run(self.screen, self.pane.Settings(autometta=False))
        except BaseException as error:
            self.error.append(error)

    def timed_read(self, number, fail=False):
        """Make the next read fall due and hold it once it has started."""
        self.feed.arm(fail=fail)
        self.clock.advance()
        if not self.feed.started(number):
            raise AssertionError(f"read {number} never started")
        return self.feed.reads[number - 1]

    def quit(self):
        self.screen.press(ord("q"))
        self.thread.join(WAIT)

    def close(self):
        self.screen.gate.set()
        for read in self.feed.reads:
            read["release"].set()
        if self.thread.is_alive():
            self.screen.keys.put(ord("q"))
            self.thread.join(WAIT)
        self.stack.close()


MODULES = (als_pane, packaged_pane)


class BackgroundRefreshTests(unittest.TestCase):
    def test_background_refresh_answers_false_for_anything_but_a_curses_window(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                self.assertIs(pane.background_refresh(Mock()), False)
                self.assertIs(pane.background_refresh(Screen()), False)

    def test_a_key_is_handled_and_painted_while_a_timed_read_runs(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                read = board.timed_read(2)
                self.assertIsNot(read["thread"], board.thread)
                before = board.screen.press(ord("j"))
                self.assertIsNotNone(board.screen.first(selected("beta"), before))
                self.assertFalse(read["returned"].is_set())
                self.assertEqual(board.feed.reads[-1]["number"], 2)
                read["release"].set()
                board.quit()
                self.assertEqual(board.error, [])

    def test_failed_pane_scan_keeps_selected_chat_then_accepts_recovery_and_real_closure(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                before = board.screen.press(ord("j"))
                self.assertIsNotNone(board.screen.first(selected("beta"), before))
                original = board.feed

                def snapshot(*args):
                    pages, records, empty = original(*args)
                    number = len(original.reads)
                    if number in (2, 4):
                        pages["agents"] = pages["all_agents"] = []
                        return pages, {}, pane.PANE_SCAN_FAILED if number == 2 else ""
                    return pages, records, empty

                pane.dashboard_snapshot.side_effect = snapshot
                board.clock.advance()
                stale = board.screen.first(lambda frame: "stale" in frame[0], before)
                self.assertIsNotNone(stale)
                self.assertTrue(selected("beta")(stale))
                self.assertTrue(shows("alpha", 1)(stale))
                board.clock.advance()
                recovered = board.screen.first(shows("alpha", 3), before)
                self.assertIsNotNone(recovered)
                self.assertTrue(selected("beta")(recovered))
                self.assertNotIn("stale", recovered[0])
                board.clock.advance()
                closed = board.screen.first(lambda frame: frame[0].startswith("AGENTS 0"), before)
                self.assertIsNotNone(closed)
                self.assertNotIn("stale", closed[0])
                board.quit()

    def test_unreadable_process_or_pane_list_is_distinct_from_no_running_agents(self):
        import als_tmux
        from src.cat_herdr import als_tmux as packaged_tmux
        listing = "\t".join(("/sock", "1", "%1", "/dev/ttys1", "demo", "0", "0", "", "/project", "", "0"))
        for tmux in (als_tmux, packaged_tmux):
            with self.subTest(module=tmux.__name__):
                with patch.object(tmux, "output", side_effect=["", listing, "", listing, "10 10 10 ttys1 zsh 1 zsh"]):
                    self.assertIsNone(tmux.agent_panes(report_failure=True))
                    self.assertIsNone(tmux.agent_panes(report_failure=True))
                    self.assertEqual(tmux.agent_panes(report_failure=True), [])
                with patch.object(tmux, "output", return_value=""):
                    self.assertEqual(tmux.agent_panes(), [])

    def test_a_finished_timed_read_is_painted_without_a_key(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                read = board.timed_read(2)
                painted, taken = len(board.screen.frames), board.screen.taken
                released = time.perf_counter()
                read["release"].set()
                self.assertIsNotNone(board.screen.first(shows("alpha", 2), painted))
                self.assertLess(time.perf_counter() - released, 1.5)
                self.assertEqual(board.screen.taken, taken)
                self.assertIsNot(board.sessions_threads[-1], board.thread)
                board.quit()

    def test_a_key_read_as_a_timed_read_lands_is_painted_in_the_same_frame(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                screen = board.screen
                read = board.timed_read(2)
                screen.gate.clear()
                self.assertTrue(screen.wait_until(lambda: screen.parked))
                read["release"].set()
                read["thread"].join(WAIT)
                painted = len(screen.frames)
                screen.keys.put(ord("j"))
                screen.gate.set()
                frame = screen.first(lambda frame: True, painted)
                self.assertIsNotNone(frame)
                self.assertTrue(shows("alpha", 2)(frame) and selected("beta")(frame), frame)
                board.quit()

    def test_keys_that_change_only_the_view_never_read_on_the_key_thread(self):
        for pane in MODULES:
            for keys in ("c", "V", "-", "+", "1", "2", "cc"):
                with self.subTest(module=pane.__name__, keys=keys):
                    board = Dashboard(self, pane)
                    for key in keys:
                        before = board.screen.press(ord(key))
                        self.assertIsNotNone(board.screen.first(lambda frame: True, before))
                    board.quit()
                    self.assertEqual(board.error, [])
                    self.assertEqual([read["number"] for read in board.feed.reads if read["thread"] is board.thread], [1])

    def test_a_forced_read_overtakes_a_timed_one_whose_rows_are_never_painted(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                screen = board.screen
                timed = board.timed_read(2)
                before = screen.press(ord("?"))
                self.assertTrue(board.feed.started(3))
                forced = board.feed.reads[2]
                self.assertIs(forced["thread"], board.thread)
                landed = len(screen.frames)
                self.assertIsNotNone(screen.first(shows("alpha", 3), before))
                timed["release"].set()
                timed["thread"].join(WAIT)
                board.clock.advance()
                self.assertTrue(board.feed.started(4))
                self.assertIsNotNone(screen.first(shows("alpha", 4), landed))
                shown = generations(screen.frames)
                self.assertNotIn(2, shown)
                self.assertEqual(shown, sorted(shown))
                board.quit()
                self.assertEqual(board.error, [])

    def test_quit_during_a_timed_read_ends_at_once_and_the_read_leaves_nothing(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                read = board.timed_read(2)
                board.quit()
                self.assertFalse(board.thread.is_alive())
                self.assertFalse(read["returned"].is_set())
                self.assertEqual(board.error, [])
                self.assertEqual(board.saves[-1], sorted(f"{name}-1" for name in NAMES))
                self.assertTrue(read["thread"].daemon)
                saves, frames = len(board.saves), len(board.screen.frames)
                read["release"].set()
                read["thread"].join(WAIT)
                self.assertFalse(read["thread"].is_alive())
                self.assertEqual((len(board.saves), len(board.screen.frames)), (saves, frames))

    def test_a_timed_read_that_raises_ends_the_dashboard_with_its_error(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane)
                read = board.timed_read(2, fail=True)
                read["release"].set()
                board.thread.join(WAIT)
                self.assertFalse(board.thread.is_alive())
                self.assertEqual(len(board.error), 1)
                self.assertIsInstance(board.error[0], RuntimeError)
                self.assertEqual(str(board.error[0]), "feed broke")

    def test_without_background_refresh_a_timed_read_runs_on_the_key_thread(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                board = Dashboard(self, pane, background=False)
                screen = board.screen
                read = board.timed_read(2)
                self.assertIs(read["thread"], board.thread)
                taken = screen.taken
                screen.keys.put(ord("j"))
                time.sleep(0.3)
                self.assertEqual(screen.taken, taken)
                painted = len(screen.frames)
                read["release"].set()
                frame = screen.first(selected("beta"), painted)
                self.assertIsNotNone(frame)
                self.assertTrue(shows("alpha", 2)(frame))
                self.assertTrue(all(thread is board.thread for thread in board.sessions_threads))
                board.quit()


SESSION = "0a1b2c3d-0000-4000-8000-00000000abcd"
HARNESS = "harness-0001"
APPLIED, TIMED = "2026-12-19T18:00:00+00:00", "2026-12-19T18:01:00+00:00"


class DiscardedReadIsolationTests(unittest.TestCase):
    """A timed read that merges newer native activity and is then discarded leaves no trace in later reads."""

    def native(self, activity):
        return [dict(provider="claude", sid=HARNESS, label="working", socket="", pane="", pid=None, activity=activity)]

    def activity(self, records):
        return records[SESSION].get("last_activity")

    def check(self, pane):
        stack = ExitStack()
        self.addCleanup(stack.close)
        cctop = Path(stack.enter_context(tempfile.TemporaryDirectory())) / ".cctop"
        (cctop / "sessions").mkdir(parents=True)
        (cctop / "sessions" / f"{SESSION}.json").write_text(json.dumps(dict(
            cctop_session_id=SESSION, source="cc", harness_session_id=HARNESS, last_activity=APPLIED)))
        published = [dict(cctop_session_id=SESSION, name="alpha", status="working")]
        native = []
        stub = lambda name, **kwargs: stack.enter_context(patch.object(pane, name, **kwargs))
        stub("CCTOP", new=cctop)
        stub("cctop_sessions", new=lambda: (published, ""))
        stub("snapshots", new=lambda: list(native))
        stub("agent_panes", new=lambda *args, **kwargs: [])
        pane.session_record.cache_clear()
        self.addCleanup(pane.session_record.cache_clear)

        rows, records, _ = pane.session_snapshot()
        autosave = pane.saved.DashboardAutosave()
        autosave.remember(rows, records)
        self.assertEqual(self.activity(records), APPLIED)

        merged, gate, seen = threading.Event(), threading.Event(), []

        def held_read():
            snapshot = pane.session_snapshot()
            seen.append(snapshot)
            merged.set()
            gate.wait(WAIT)
            return snapshot

        native[:] = self.native(TIMED)
        timed = pane.TimedRead(held_read)

        def release():
            gate.set()
            timed.thread.join(WAIT)
        self.addCleanup(release)
        self.assertTrue(merged.wait(WAIT), "the timed read never merged")
        self.assertEqual(self.activity(seen[0][1]), TIMED)
        self.assertEqual(self.activity(records), APPLIED, "the applied read shows the timed read's activity")
        self.assertEqual(self.activity(autosave.snapshot[1]), APPLIED,
                         "the remembered snapshot shows the timed read's activity")

        timed.discard()
        native[:] = []
        self.assertFalse(timed.done.is_set())
        self.assertEqual(self.activity(pane.session_snapshot()[1]), APPLIED,
                         "a foreground read shows activity from a discarded read")
        release()
        self.assertEqual(self.activity(pane.session_snapshot()[1]), APPLIED,
                         "a later read shows activity from a discarded read")

    def test_a_discarded_timed_read_leaves_nothing_in_applied_or_later_reads(self):
        for pane in MODULES:
            with self.subTest(module=pane.__name__):
                self.check(pane)


if __name__ == "__main__":
    unittest.main()

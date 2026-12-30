import contextlib
import curses
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
    from .test_als_dashboard import chosen, footer_of, painted
    from .test_saved import Tmux
else:
    import _isolated_environment
    from test_als_dashboard import chosen, footer_of, painted
    from test_saved import Tmux

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import als_pane as packaged_pane
from src.cat_herdr import saved

A, B, C, D = "a0000000-1111-4111-8111-aaaaaaaaaaaa", "b0000000-2222-4222-8222-bbbbbbbbbbbb", \
    "c0000000-3333-4333-8333-cccccccccccc", "d0000000-4444-4444-8444-dddddddddddd"
PANES = (als_pane, packaged_pane)
SIZE = (30, 100)


class SavesCase(unittest.TestCase):
    """A private home with a week of saves: two today, one yesterday, and a fake tmux."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        for name in ("a", "b", "c", "bin"):
            (self.home / name).mkdir()
        for program in ("tmux", "claude"):
            (self.home / "bin" / program).write_text("#!/bin/sh\n")
            (self.home / "bin" / program).chmod(0o755)
        self.state = self.home / "state" / "cat-herdr"
        self.path = self.state / "saved-chats.json"
        env = patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
                                      "PATH": str(self.home / "bin")})
        env.start()
        self.addCleanup(env.stop)
        self.tmux = Tmux()
        for target, name, effect in ((subprocess, "run", self.tmux.run), (saved.time, "sleep", self.tmux.sleeps.append)):
            patcher = patch.object(target, name, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        now = datetime.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.moments = dict(newest=now, earlier=midnight + (now - midnight) / 2, yesterday=now - timedelta(days=1))

    def chat(self, ident, session, folder, name, provider="claude", launcher=None):
        chat = dict(provider=provider, session_id=ident, tmux_session=session, folder=str(self.home / folder), name=name)
        return dict(chat, launcher=launcher) if launcher else chat

    def clock(self, moment):
        return self.moments[moment].strftime("%H:%M")

    def entry(self, moment, kind, chats):
        moment = self.moments.get(moment, moment)
        saved_at = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        folder = self.state / "saves"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (saved_at.replace(":", "-") + ".json")).write_text(json.dumps(
            dict(version=1, saved_at=saved_at, tmux_server="elsewhere:9", chats=chats, not_saved=[], kind=kind)))

    def week(self):
        one, two = self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two")
        self.entry("newest", "manual", [one, two, self.chat(C, "api", "gone", "three"),
                                        self.chat(D, "cx", "c", "four", "codex")])
        self.entry("earlier", "automatic", [one])
        self.entry("yesterday", "manual", [one, two])

    def seed(self, chats, server="elsewhere:9"):
        self.state.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(dict(version=1, saved_at="2026-12-01T08:00:00Z", tmux_server=server,
                                             chats=chats, not_saved=[])))

    def files(self):
        return {str(path): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
                for path in sorted(self.state.rglob("*")) if path.is_file()} if self.state.is_dir() else {}

    def ran(self):
        return [call[1] for call in self.tmux.calls]

    def fresh_tmux(self, closes=()):
        for kept in (self.tmux.calls, self.tmux.sessions, self.tmux.marks, self.tmux.created):
            kept.clear()
        self.tmux.closes = set(closes)


class SessionActionTests(unittest.TestCase):
    def window(self, name, *folders):
        return dict(session=name, window="main", panes=[
            dict(folder=folder, command="untrusted", args=["from save"]) for folder in folders])

    def test_names_win_over_folders_and_only_settings_supply_arguments(self):
        command = ("/bin/tool", "two words", ";", "$HOME")
        settings = saved.config.Settings(sessions=(("pre*", "skip"), ("preview-*", command),
                                                   ("preview-work", "skip"), ("work", command)),
                                         skip_folders=("/scratch",))
        data = dict(windows=[self.window(name, "/scratch") for name in
                             ("preview-work", "preview-other", "pre", "work", "Work")])
        self.assertEqual(saved.session_actions(data, settings), {
            "preview-work": ("skip", "preview-work", ()),
            "preview-other": ("command", "preview-*", command),
            "pre": ("skip", "pre*", ()),
            "work": ("command", "work", command),
            "Work": ("skip", "/scratch", ()),
        })

    def test_every_pane_in_every_window_must_be_covered(self):
        settings = saved.config.Settings(skip_folders=("/a/tmp/", "/b"))
        data = dict(windows=[self.window("both", "/a/tmp/inner", "/b"),
                             self.window("mixed", "/b", "/other"), self.window("both", "/b/sub"),
                             self.window("split", "/b"), self.window("split", "/other"),
                             self.window("sibling", "/a/tmp2"), self.window("parent", "/a/tmp/../other"),
                             self.window("empty"), self.window("missing", "/b", None)])
        actions = saved.session_actions(data, settings)
        self.assertEqual(actions.pop("both"), ("skip", "/a/tmp/", ()))
        for name in ("mixed", "split", "sibling", "parent", "empty", "missing"):
            self.assertEqual(actions[name], ("restore", "", ()))

    def test_window_order_then_chat_only_sessions_and_chats_always_restore(self):
        chats = [dict(provider="claude", session_id=ident, name=name, tmux_session=name, folder="/tmp")
                 for ident, name in ((A, "logs"), (B, "work"), (C, "extra"), (D, "preview-chat"))]
        data = dict(windows=[self.window(name, "/tmp") for name in ("work", "plain", "preview-chat", "work")],
                    chats=chats)
        settings = saved.config.Settings(sessions=(("work", ("/bin/tool",)), ("preview-*", "skip"), ("logs", "skip")),
                                         skip_folders=("/tmp",))
        for rules in (settings, saved.config.Settings()):
            actions = saved.session_actions(data, rules)
            self.assertEqual(list(actions), ["work", "plain", "preview-chat", "logs", "extra"])
            self.assertEqual(actions.pop("plain").kind, "skip" if rules.skip_folders else "restore")
            self.assertEqual(set(actions.values()), {saved.SessionAction("restore", "", ())})
        self.assertEqual(list(saved.session_actions(dict(chats=chats), settings)),
                         ["logs", "work", "extra", "preview-chat"])


class SavedTreeTests(SavesCase):
    def rows(self, days):
        return [row for day in days for save in day["rows"] for session in save["rows"] for row in session["rows"]]

    def test_day_labels_follow_the_local_date(self):
        today = date(2026, 12, 8)
        labels = [saved.day_label(today - timedelta(days=age), today) for age in (-1, 0, 1, 2, 6, 7, 9)]
        self.assertEqual(labels, ["Today", "Today", "Yesterday", "2 days ago", "6 days ago", "2026-12-01", "2026-11-29"])

    def test_tree_lists_days_saves_sessions_and_chats_newest_first(self):
        self.week()
        days = saved.saves_tree([], {})
        self.assertEqual([(day["kind"], day["text"]) for day in days], [("day", "Today"), ("day", "Yesterday")])
        newest, earlier = days[0]["rows"]
        self.assertEqual(newest["text"], f"{self.clock('newest')}  manual  4 chats  +3 −0")
        self.assertEqual(earlier["text"], f"{self.clock('earlier')}  automatic  1 chat  +0 −1")
        self.assertEqual(days[1]["rows"][0]["text"], f"{self.clock('yesterday')}  manual  2 chats")
        self.assertEqual([(row["kind"], row["text"]) for row in newest["rows"]],
                         [("session", "web  2 chats"), ("session", "api  1 chat"), ("session", "cx  1 chat")])
        self.assertEqual([row["text"].split() for row in self.rows(days[:1])[:4]],
                         [["open", "claude", "one", "~/a"], ["open", "claude", "two", "~/b"],
                          ["no", "folder", "claude", "three", "~/gone"], ["no", "codex", "codex", "four", "~/c"]])
        self.assertEqual(self.ran(), ["list-panes"])

    def test_tree_marks_a_running_chat_from_the_snapshot_or_a_marked_pane(self):
        self.week()
        self.tmux.marks["%9"] = f"claude:{B}"
        row = dict(key="live", name="live", status="idle", tmux=dict(session="live", source="cc"))
        days = saved.saves_tree([row], {"live": dict(harness_session_id=A)})
        self.assertEqual([row["state"] for row in self.rows(days)],
                         ["running", "running", "no folder", "no codex", "running", "running", "running"])

    def test_launcher_label_uses_the_session_names_it_is_given(self):
        self.entry("newest", "manual", [self.chat(A, "web", "a", "one", launcher="clf"),
                                           self.chat(B, "docs-clf", "b", "two", launcher="clf"),
                                           self.chat(C, "ops-clf", "c", "three")])
        with patch.object(saved, "configured_launchers", return_value=(("clf", "launch {base}"),)):
            days = saved.saves_tree([], {}, {"docs-clf"})
        self.assertEqual([row["text"].split()[:3] for row in self.rows(days)],
                         [["open", "via", "clf"], ["open", "claude", "two"], ["open", "claude", "three"]])
        self.assertEqual(self.ran(), ["list-panes"])

    def test_restorable_counts_open_chats_once(self):
        one = self.chat(A, "web", "a", "one")
        self.entry("newest", "manual", [one, self.chat(B, "web", "gone", "two"), dict(one, tmux_session="copy", name="again")])
        [day] = saved.saves_tree([], {})
        [save] = day["rows"]
        web, copy = save["rows"]
        self.assertEqual([saved.restorable(row) for row in (day, save, web, copy, *web["rows"])], [0, 1, 1, 0, 1, 0])
        self.assertEqual(saved.nothing_to_open_message(copy), "Nothing to restore here")

    def test_restore_row_opens_only_its_chats_from_its_save(self):
        self.week()
        self.seed([self.chat(D, "kept", "c", "kept")])
        days = saved.saves_tree([], {})
        web, api, _ = days[0]["rows"][0]["rows"]
        self.tmux.calls.clear()
        results = saved.restore_row(web, [], {})
        self.assertEqual(self.tmux.changes(), ["new-session", "set-option", "new-window", "set-option"])
        self.assertEqual([call[call.index("-c") + 1:] for call in self.tmux.calls if call[1].startswith("new-")],
                         [[str(self.home / "a"), "claude", "--resume", A], [str(self.home / "b"), "claude", "--resume", B]])
        self.assertEqual(saved.restore_message(results), "Opened 2 chats")
        data = json.loads(self.path.read_text())
        self.assertEqual((data["tmux_server"], [chat["name"] for chat in data["chats"]]), ("elsewhere:9", ["kept"]))
        self.tmux.calls.clear()
        self.assertEqual(saved.restore_message(saved.restore_row(api, [], {})), "Opened 0 chats · 1 not opened · ? explains")
        self.assertEqual(self.tmux.changes(), [])

    def test_a_chat_saved_twice_opens_once(self):
        one = self.chat(A, "web", "a", "one")
        self.entry("newest", "manual", [one, dict(one, tmux_session="copy", name="again")])
        [save] = saved.saves_tree([], {})[0]["rows"]
        self.assertEqual(saved.restore_message(saved.restore_row(save, [], {})), "Opened 1 chat · 1 dropped")
        self.assertEqual(self.tmux.changes(), ["new-session", "set-option"])

    def test_a_restore_plans_again_and_skips_a_chat_that_has_started(self):
        self.week()
        web = saved.saves_tree([], {})[0]["rows"][0]["rows"][0]
        self.tmux.marks["%9"] = f"claude:{A}"
        self.assertEqual(saved.restore_message(saved.restore_row(web, [], {})), "Opened 1 chat")
        self.assertEqual([call[-1] for call in self.tmux.calls if call[1] == "new-session"], [B])

    def command(self, *args):
        pane = SimpleNamespace(session_snapshot=lambda *a: ([], {}, ""), dashboard_settings=lambda: SimpleNamespace(cctop=True))
        out, err = io.StringIO(), io.StringIO()
        self.fresh_tmux()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = saved.restore_command(list(args), pane)
        opened = [call[-1] for call in self.tmux.calls if call[1] in ("new-session", "new-window")]
        return code, out.getvalue(), err.getvalue(), opened

    def test_restore_by_name_or_tmux_session(self):
        self.week()
        self.seed([self.chat(A, "ws", "a", "web"), self.chat(C, "api", "c", "three"), self.chat(B, "ws", "b", "two")])
        self.assertEqual(self.command("web")[::3], (0, [A]))
        self.assertEqual(self.command("api")[::3], (0, [C]))
        self.assertEqual(self.command("ws")[::3], (0, [A, B]))
        self.assertEqual(self.command("two", "web", "two")[::3], (0, [A, B]))
        code, out, _, opened = self.command("-n", "three")
        self.assertEqual((code, opened, out.split()), (0, [], ["open", "claude", "three", str(self.home / "c")]))
        self.assertEqual(self.command("--from", "1", "four")[::3], (0, []))
        self.assertEqual(self.command("--from", "3", "web")[::3], (0, [A, B]))

    def test_restore_of_an_unknown_name_opens_nothing(self):
        self.assertEqual(self.command("web"), (1, "", "No saved chat named web\n", []))
        self.assertEqual(self.command(), (1, "", "No saved chats\n", []))
        self.seed([self.chat(A, "ws", "a", "web")])
        for names, lines in ((("nope",), "No saved chat named nope\n"),
                             (("web", "nope", "gone", "nope"), "No saved chat named nope\nNo saved chat named gone\n")):
            with self.subTest(names=names):
                self.assertEqual(self.command(*names), (1, "", lines, []))
        usage = ("usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]"
                 " | --layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
                 " | --all [--from N] [-n|--dry-run]\n")
        for args in (("--bogus",), ("web", "-x"), ("--from",)):
            with self.subTest(args=args):
                self.assertEqual(self.command(*args), (2, "", usage, []))

    def test_a_page_refresh_plans_the_saved_chats_only_for_a_save(self):
        self.seed([self.chat(A, "web", "a", "one")])
        autosave = saved.DashboardAutosave()
        autosave.remember([], {})
        with patch.object(saved.time, "monotonic", return_value=100.0) as clock:
            autosave.refresh()
            self.tmux.calls.clear()
            clock.return_value = 999.0
            self.assertEqual(autosave.refresh_when_due(), "")
            self.assertEqual(self.ran(), [])
            clock.return_value = 1000.0
            self.assertEqual(autosave.refresh_when_due(), "")
            self.assertEqual(self.ran(), ["list-panes"])


class SavedChatsPageTests(SavesCase):
    def play(self, pane, keys, rows=(), records=None, clock=None, size=SIZE):
        """Frames of the dashboard, one before each key; it ends on Ctrl-C when the keys run out."""
        screen = Mock()
        screen.getmaxyx.return_value = size
        frames, pending = [], iter(keys)

        def read_key():
            frames.append(painted(screen, size[1]))
            screen.addstr.reset_mock()
            key = next(pending, 3)
            if isinstance(key, signal.Signals):
                signal.getsignal(key)(key, None)
                return -1
            return key

        screen.getch.side_effect = read_key
        with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
             patch.object(pane.curses, "has_colors", return_value=False), \
             patch.object(pane, "session_snapshot", side_effect=lambda *a, **k: (list(rows), dict(records or {}), "")) as snapshot, \
             patch.object(pane, "tmux_sessions", return_value=({}, set())), \
             patch.object(pane, "active_runs", return_value=[]), \
             patch.object(pane, "finished_runs", return_value=[]), \
             patch.object(pane, "current_alerts", return_value=[]), \
             patch.object(pane, "orchestrators", return_value={}), \
             patch.object(pane.time, "monotonic", side_effect=clock, return_value=0):
            pane.run(screen, pane.Settings(autometta=False))
        self.snapshots = snapshot.call_count
        return frames

    @staticmethod
    def text(frame):
        return "\n".join(frame.values())

    def live(self, name="dev", ident="feed-id"):
        row = dict(key=name, name=name, status="idle", tmux=dict(session=name, source="codex", cwd="/project"))
        return [row], {name: dict(harness_session_id=ident)}

    def test_agents_names_the_s_key_and_ignores_capital_s_and_r(self):
        self.week()
        self.seed([self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two")])
        rows, records = self.live()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                before = self.files()
                # An automatic save would replace the seeded one, and its count with it.
                with patch.object(pane.saved.DashboardAutosave, "save", return_value=(False, "")):
                    first, after_s, after_r = self.play(pane, [ord("S"), ord("R")], rows, records)
                keys = footer_of(first)
                self.assertIn("s:restore 2", keys)
                self.assertLess(keys.index("s:restore 2"), keys.index("? Help"))
                self.assertEqual((after_s, after_r), (first, first))
                self.assertEqual(self.files(), before)
                self.assertEqual(self.tmux.changes(), [])
                self.assertIn("No agents in tmux · s restores 2 saved chats", self.text(self.play(pane, [])[0]))

    def test_page_opens_on_the_newest_save_and_idles_without_tmux(self):
        self.week()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux()
                clock = Mock(return_value=0)

                def keys():
                    yield ord("s")
                    # No row names the live tmux server, so the page asks once.
                    self.assertEqual(self.ran(), ["list-panes", "display-message"])
                    for moment in (3, 6, 9):
                        clock.return_value = moment
                        yield -1
                    self.assertEqual(self.ran(), ["list-panes", "display-message"])

                _, page, *idle = self.play(pane, keys(), clock=clock)
                self.assertEqual(self.snapshots, 4)
                self.assertEqual(page[0], "Saved chats")
                self.assertEqual(chosen(page), f"›   ▾ {self.clock('newest')}  manual  4 chats  +3 −0")
                lines = [line.strip() for line in page.values()]
                self.assertEqual(lines[1:11], [
                    "▾ Today", chosen(page).strip(), "▾ web  2 chats", "open       claude  one  ~/a",
                    "open       claude  two  ~/b", "▾ api  1 chat", "no folder  claude  three  ~/gone",
                    "▾ cx  1 chat", "no codex   codex   four  ~/c", f"▸ {self.clock('earlier')}  automatic  1 chat  +0 −1"])
                self.assertEqual(lines[11], "▸ Yesterday")
                self.assertNotIn(str(self.home), self.text(page))
                self.assertEqual(idle, [page] * 3)

    def test_tree_keys_open_close_and_move(self):
        self.week()
        down, up, left, right = curses.KEY_DOWN, curses.KEY_UP, curses.KEY_LEFT, curses.KEY_RIGHT
        ask = "Restore 1 chat? y yes · Esc no"
        steps = (
            (ord("k"), "› ▾ Today", None),
            (ord("h"), "› ▸ Today", "web  2 chats"),
            (ord("j"), "› ▸ Yesterday", None),
            (ord("l"), "› ▾ Yesterday", None),
            (ord("l"), f"›   ▸ {self.clock('yesterday')}  manual  2 chats", None),
            (10, f"›   ▾ {self.clock('yesterday')}  manual  2 chats", None),
            (10, f"›   ▾ {self.clock('yesterday')}  manual  2 chats", None),
            (right, "›     ▾ web  2 chats", None),
            (left, "›     ▸ web  2 chats", "~/a"),
            (left, f"›   ▾ {self.clock('yesterday')}  manual  2 chats", None),
            (right, "›     ▸ web  2 chats", None),
            (right, "›     ▾ web  2 chats", None),
            (down, "›       open       claude  one  ~/a", None),
            (10, "›       open       claude  one  ~/a".ljust(SIZE[1] - 1 - len(ask)) + ask, None),
            (27, "›       open       claude  one  ~/a", None),
            (down, "›       open       claude  two  ~/b", None),
            (down, "› ▸ Recent transcripts", None),
            (up, "›       open       claude  two  ~/b", None),
            (left, "›     ▾ web  2 chats", None),
            (up, f"›   ▾ {self.clock('yesterday')}  manual  2 chats", None),
            (left, f"›   ▸ {self.clock('yesterday')}  manual  2 chats", "web  2 chats"),
            (left, "› ▾ Yesterday", None),
            (ord("g"), "› ▸ Today", None),
            (ord("G"), "› ▸ Recent transcripts", None),
        )
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                frames = self.play(pane, [ord("s"), *(key for key, _, _ in steps)])
                for number, (frame, (key, line, hidden)) in enumerate(zip(frames[2:], steps)):
                    with self.subTest(step=number, key=key):
                        self.assertEqual(chosen(frame), line)
                        self.assertEqual(sum(line.startswith("›") for line in frame.values()), 1)
                        if hidden:
                            self.assertNotIn(hidden, self.text(frame))

    def test_r_asks_then_restores_the_selected_row(self):
        self.week()
        self.seed([self.chat(D, "kept", "c", "kept")])
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux()

                def keys():
                    yield ord("s")
                    yield ord("r")
                    yield 10
                    yield 27
                    yield 27
                    self.assertEqual(self.tmux.changes(), [])
                    self.tmux.calls.clear()
                    yield curses.KEY_DOWN
                    yield ord("r")
                    yield 10
                    yield ord("y")
                    self.assertEqual(self.tmux.changes(), ["new-session", "set-option", "new-window", "set-option"])
                    yield ord("r")
                    yield ord("k")
                    yield ord("k")
                    yield ord("r")

                frames = [self.text(frame) for frame in self.play(pane, keys())]
                ask = "Restore 2 chats? y yes · Esc back"
                self.assertEqual(["2 chats ticked" in frame for frame in frames[1:6]], [False, True, False, True, False])
                self.assertEqual([ask in frame for frame in frames[1:6]], [False, False, True, False, False])
                self.assertEqual([frame.splitlines()[0] for frame in (frames[1], frames[5])], ["Saved chats"] * 2)
                self.assertIn("2 chats ticked", frames[7])
                self.assertIn(ask, frames[8])
                self.assertIn("Opened 2 chats", frames[9])
                self.assertEqual(frames[9].count("running"), 2)
                for frame, said in ((frames[10], "All 2 chats are already running"), (frames[13], "Nothing to restore here")):
                    self.assertIn(said, frame)
                    self.assertNotIn("y yes", frame)
                self.assertTrue(frames[13].splitlines()[1].startswith("› ▾ Today"))
                self.assertEqual(json.loads(self.path.read_text())["tmux_server"], "elsewhere:9")

    def test_restore_reports_what_did_not_open(self):
        self.week()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux(closes={"%51"})
                frames = self.play(pane, [ord("s"), ord("r"), 10, ord("y")])
                self.assertIn("Opened 1 chat · 1 not opened · ? explains", self.text(frames[4]))
                self.assertEqual(frames[4][0], "Saved chats")

    def test_s_on_the_page_saves_and_shows_the_new_save(self):
        rows, records = self.live()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                for path in sorted(self.state.rglob("*.json")) if self.state.is_dir() else ():
                    path.unlink()
                empty, saved_one = self.play(pane, [ord("s"), ord("S")])[1:]
                self.assertEqual((empty[0], empty[2]), ("Saved chats", "No saves yet · S saves the chats in tmux"))
                self.assertIn("No chats to save", self.text(saved_one))
                self.assertEqual(self.files(), {})

                def keys():
                    yield ord("s")
                    before = datetime.now()
                    yield ord("S")
                    self.minutes = {before.strftime("%H:%M"), datetime.now().strftime("%H:%M")}
                    yield ord("S")

                _, page, first, second = self.play(pane, keys(), rows, records)
                self.assertIn("automatic  1 chat", chosen(page))
                self.assertIn("Saved 1 chat", first[SIZE[0] - 2])
                self.assertTrue(any(chosen(first).startswith(f"›   ▾ {minute}  manual  1 chat") for minute in self.minutes))
                self.assertEqual(sum("manual  1 chat" in line for line in second.values()), 2)
                kinds = sorted(json.loads(path.read_text())["kind"] for path in (self.state / "saves").iterdir())
                self.assertEqual(kinds, ["automatic", "manual", "manual"])
                self.assertEqual(json.loads(self.path.read_text())["chats"][0]["session_id"], "feed-id")

    def test_back_keys_return_to_agents_and_ctrl_c_quits(self):
        self.week()
        rows, records = self.live()
        for pane in PANES:
            with self.subTest(pane=pane.__name__), patch.object(saved, "write_save", wraps=saved.write_save) as write:
                keys = [ord("s"), 27, ord("s"), ord("b"), ord("s"), ord("q"), ord("s"), 3]
                frames = self.play(pane, keys, rows, records)
                self.assertEqual(len(frames), len(keys))
                self.assertEqual([frame[0].startswith("Saved chats") for frame in frames], [False, True] * 4)
                self.assertEqual(write.call_count, 2)

    def test_a_shutdown_signal_on_the_page_or_its_help_saves_once(self):
        rows, records = self.live()
        for pane in PANES:
            for keys in ([ord("s")], [ord("s"), ord("?")]):
                for number in (signal.SIGTERM, signal.SIGHUP):
                    with self.subTest(pane=pane.__name__, keys=keys, signal=number), \
                            patch.object(saved, "write_save", wraps=saved.write_save) as write:
                        frames = self.play(pane, [*keys, number, ord("q"), ord("q")], rows, records)
                        self.assertEqual(len(frames), len(keys) + 1)
                        self.assertEqual(write.call_count, 2)

    def test_a_long_tree_scrolls_with_the_selection(self):
        start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        for number in range(40):
            self.entry(start + timedelta(minutes=number), "manual", [self.chat(A, f"web{number}", "a", "one")])
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                keys = [ord("s"), ord("G"), curses.KEY_PPAGE, ord(" "), ord("g")]
                frames = self.play(pane, keys)[1:]
                for frame in frames:
                    self.assertEqual(sum(line.startswith("›") for line in frame.values()), 1)
                    self.assertEqual((frame[0], max(frame)), ("Saved chats", SIZE[0] - 1))
                self.assertEqual([chosen(frame).split()[2] for frame in frames[1:4]], ["Recent", "00:25", "00:25"])
                self.assertEqual((chosen(frames[0]).split()[2], chosen(frames[4])), ("00:39", "› ▾ Yesterday"))
                self.assertNotIn("Yesterday", self.text(frames[1]))

    def test_automatic_saves_go_on_while_the_page_and_its_help_are_open(self):
        rows, records = self.live()
        for pane in PANES:
            clock = Mock(return_value=0)
            with self.subTest(pane=pane.__name__), patch.object(saved, "write_save", wraps=saved.write_save) as write:
                def keys():
                    for when, key, writes in ((0, ord("s"), 1), (899, -1, 1), (902, -1, 2), (903, ord("?"), 2),
                                              (1801, -1, 2), (1803, -1, 3), (1803, 27, 3)):
                        clock.return_value = when
                        yield key
                        self.assertEqual(write.call_count, writes)

                frames = self.play(pane, keys(), rows, records, clock)
                self.assertEqual([frame[0].split("  ")[0] for frame in frames[4:]],
                                 ["Saved chats Help", "Saved chats Help", "Saved chats Help", "Saved chats"])
                self.assertEqual(self.snapshots, 5)

    def test_helps_explain_the_page_and_keep_hook_setup_on_s(self):
        self.week()
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                # Taller than usual, so the first screen of Help still ends with the states.
                frames = self.play(pane, [ord("?"), curses.KEY_NPAGE, ord("s"), 27, 27, ord("s"), ord("?"), ord("s"), 27, 27],
                                   size=(SIZE[0] + 3, SIZE[1]))
                agents = " ".join((self.text(frames[1]) + self.text(frames[2])).split())
                self.assertIn("s Open Saved chats", agents)
                self.assertNotIn("R List", agents)
                self.assertEqual(frames[3][0].split("  ")[0], "Hook Setup")
                self.assertTrue(frames[5][0].startswith("AGENTS"))
                page_help = " ".join(self.text(frames[7]).split())
                for words in ("r restore the selected chat, tmux session or save", "S save the chats in tmux now",
                              "Esc b q go back to Agents", "no folder the folder it ran in is gone", "no codex codex is not",
                              "running already open in tmux", "new window", "a review a restore of the whole save"):
                    self.assertIn(words, page_help)
                self.assertEqual(frames[8][0].split("  ")[0], "Hook Setup")
                self.assertEqual(frames[9][0].split("  ")[0], "Saved chats Help")
                self.assertEqual(frames[10][0], "Saved chats")


if __name__ == "__main__":
    unittest.main()

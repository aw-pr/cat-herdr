import contextlib
import fcntl
import io
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from cat_herdr import als_pane, saved

A, B = "a0000000-1111-4111-8111-aaaaaaaaaaaa", "b0000000-2222-4222-8222-bbbbbbbbbbbb"
SOCKET, SERVER = "/tmp/earlier socket", "77"
LIVE = f"{SOCKET}:{SERVER}"
ELSEWHERE, OLDER = "elsewhere:9", "older:3"
LAYOUT = '{"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":0,"I":"%3"}}'
USAGE = ("usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]"
         " | --layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
         " | --all [--from N] [-n|--dry-run]\n")
NOTICE = "Save from before the restart"


def chat(name, session, ident, folder="/tmp"):
    return dict(provider="codex", session_id=ident, tmux_session=session, folder=folder, name=name)


def shell(session, folder="/tmp"):
    return dict(session=session, window="main", layout=LAYOUT, panes=[dict(folder=folder, command="zsh")])


def chat_window(session, ident):
    return dict(session=session, window="main", layout=LAYOUT,
                panes=[dict(folder="/tmp", command="codex", chat=f"codex:{ident}")])


def live_chat(name, session, ident, pane="%1"):
    """A chat row of the live tmux server and its record, as the dashboard holds them."""
    key = f"tmux:{SOCKET}:{SERVER}:{pane}:4242"
    row = dict(key=key, name=name, tmux=dict(key=key, pane=pane, session=session, cwd="/tmp", source="codex"))
    return [row], {key: dict(source="codex", harness_session_id=ident)}


def inventory(*sessions, server=LIVE):
    return dict(server=server, windows=[
        dict(session=name, window="main", layout=LAYOUT, panes=[dict(id=f"%{number}", folder="/tmp", command="zsh")])
        for number, name in enumerate(sessions, 1)])


def stamp(age):
    return (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%SZ")


def identity(path):
    """What tells a rewritten file from an untouched one, even with equal bytes."""
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, path.read_bytes()


class EarlierSaveCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "CODEX_HOME": str(self.home / "codex")}))
        self.path = saved.save_path()

    def entry(self, chats, windows=None, age=timedelta(hours=1), server=ELSEWHERE):
        """A save in the history alone, with nothing pruned for it."""
        data = dict(version=1, saved_at=stamp(age), tmux_server=server, chats=chats, not_saved=[])
        if windows is not None:
            data["windows"] = windows
        with patch.object(saved.time, "time", return_value=0):
            saved.write_history(data, "manual")
        return data

    def earlier_save(self, chats, windows=None, **more):
        """A save of another tmux server, in the save file and the history."""
        data = self.entry(chats, windows, **more)
        saved.write_save(self.path, data)
        return data

    def no_programs(self):
        """Fail the test when anything is run."""
        self.enterContext(patch.object(saved.subprocess, "run", side_effect=AssertionError("a program was run")))
        self.enterContext(patch.object(saved, "output", side_effect=AssertionError("a program was run")))

    def automatic(self, rows, records, **plan):
        return saved.save_tmux(rows, records, automatic_plan=dict(launcher_marks={}, **plan))

    def stamps(self):
        return [data["saved_at"] for _, data in saved.history_entries()]

    def shown(self, server=LIVE):
        """The saved_at of every save the notice counts while this tmux server is the live one."""
        earlier = saved.EarlierSaves()
        earlier.server = server
        earlier.read()
        return [data["saved_at"] for _, data in earlier.saves]

    def record(self, data, server=LIVE):
        with patch.object(saved, "live_server", return_value=server):
            saved.record_restore(data)


class AutomaticSaveTest(EarlierSaveCase):
    def test_the_save_at_exit_runs_nothing_and_does_not_wait_for_the_earlier_save(self):
        before = self.earlier_save([chat("old", "desk", A)], [chat_window("desk", A), shell("view")])
        rows, records = live_chat("worker", "anchor", B)
        self.no_programs()
        done = self.automatic(rows, records, cached_only=True, inventory=None)
        self.assertEqual([entry["session_id"] for entry in done.chats], [B])
        self.assertEqual(saved.load_save(self.path)["tmux_server"], LIVE)
        self.assertIn(before["saved_at"], self.stamps())

    def test_a_save_of_the_same_server_or_without_a_time_is_not_put_in_the_history(self):
        rows, records = live_chat("worker", "anchor", B)
        self.no_programs()
        for server, saved_at in ((LIVE, "2026-12-01T00:00:00Z"), (ELSEWHERE, "yesterday"), (ELSEWHERE, None)):
            with self.subTest(server=server, saved_at=saved_at):
                for path, _ in saved.history_entries():
                    path.unlink()
                saved.write_private_json(self.path, dict(version=1, saved_at=saved_at, tmux_server=server,
                                                         chats=[chat("old", "desk", A)], not_saved=[]))
                self.assertEqual(len(self.automatic(rows, records, cached_only=True).chats), 1)
                self.assertEqual([data["tmux_server"] for _, data in saved.history_entries()], [LIVE])

    def test_an_equal_save_of_a_third_server_does_not_stand_in_for_the_replaced_one(self):
        rows, records = live_chat("worker", "anchor", B)
        self.no_programs()
        self.entry([chat("old", "desk", A)], server=OLDER, age=timedelta(days=2))
        data = dict(version=1, saved_at=stamp(timedelta(hours=1)), tmux_server=ELSEWHERE, chats=[chat("old", "desk", A)],
                    not_saved=[])
        saved.write_private_json(self.path, data)
        self.automatic(rows, records, cached_only=True)
        self.assertEqual([entry["tmux_server"] for _, entry in saved.history_entries()], [LIVE, ELSEWHERE, OLDER])

    def test_an_equal_save_of_its_own_server_does(self):
        rows, records = live_chat("worker", "anchor", B)
        self.no_programs()
        self.entry([chat("old", "desk", A)], age=timedelta(hours=2))
        saved.write_private_json(self.path, dict(version=1, saved_at=stamp(timedelta(hours=1)), tmux_server=ELSEWHERE,
                                                 chats=[chat("old", "desk", A)], not_saved=[]))
        self.automatic(rows, records, cached_only=True)
        self.assertEqual([entry["tmux_server"] for _, entry in saved.history_entries()], [LIVE, ELSEWHERE])


class RetentionTest(EarlierSaveCase):
    """A save older than the history lasts is still there once it is replaced."""

    OLD = timedelta(days=17)

    def old_save(self):
        return self.earlier_save([chat("old", "desk", A)], [chat_window("desk", A), shell("view")], age=self.OLD)

    def replacing(self, before, replace):
        with patch.object(saved, "launcher_marks", return_value={}), \
                patch.object(saved, "read_inventory", return_value=inventory("desk", "view")):
            replace()
        self.assertNotEqual(saved.load_save(self.path)["saved_at"], before["saved_at"])
        self.assertIn(before["saved_at"], self.stamps())

    def test_every_kind_of_save_keeps_the_earlier_save_it_replaces(self):
        rows, records = live_chat("old", "desk", A)

        def at_exit():
            auto = saved.DashboardAutosave()
            auto.remember(rows, records)
            auto.inventory = inventory("desk", "view")
            auto.save()

        def refresh():
            auto = saved.DashboardAutosave()
            auto.remember(rows, records)
            auto.refresh()

        kinds = dict(refresh=refresh, exit=at_exit, manual=lambda: saved.save_tmux(rows, records),
                     cached_only=lambda: self.automatic(rows, records, cached_only=True,
                                                        inventory=inventory("desk", "view")))
        for name, replace in kinds.items():
            with self.subTest(save=name):
                for path, _ in saved.history_entries():
                    path.unlink()
                self.replacing(self.old_save(), replace)

    def test_the_earlier_save_outlasts_later_saves_until_another_restart_leaves_a_newer_one(self):
        before = self.old_save()
        rows, records = live_chat("old", "desk", A)
        self.replacing(before, lambda: self.automatic(rows, records, read_windows=True))
        clock = time.time()
        for day, entries in ((1, 3), (9, 2)):
            more = live_chat("new", "desk", B, "%2")
            with patch.object(saved.time, "time", return_value=clock + day * 86400), \
                    patch.object(saved, "launcher_marks", return_value={}), \
                    patch.object(saved, "read_inventory", return_value=inventory("desk", "view")):
                saved.save_tmux(rows + more[0], {**records, **more[1]})
            self.assertIn(before["saved_at"], self.stamps())
            self.assertEqual(len(self.stamps()), entries)

        later = dict(saved.load_save(self.path), saved_at="2099-01-01T00:00:00Z", tmux_server="rebooted:1")
        with patch.object(saved.time, "time", return_value=clock + 9 * 86400):
            saved.write_history(later, "manual")
        self.assertNotIn(before["saved_at"], self.stamps())

    def test_a_save_that_names_no_tmux_server_keeps_the_earlier_save_too(self):
        before = self.old_save()
        saved.write_history(dict(before, saved_at=stamp(timedelta()), tmux_server="", chats=[chat("b", "desk", B)]),
                            "automatic")
        self.assertIn(before["saved_at"], self.stamps())

    def test_saves_of_one_tmux_server_are_pruned_by_age_alone(self):
        old = dict(version=1, saved_at="2026-01-01T00:00:00Z", tmux_server=LIVE, chats=[chat("a", "desk", A)], not_saved=[])
        saved.write_history(old, "manual")
        saved.write_history(dict(old, saved_at="2026-06-01T00:00:00Z", chats=[chat("b", "desk", B)]), "manual")
        self.assertEqual(self.stamps(), ["2026-06-01T00:00:00Z"])


class RecordTest(EarlierSaveCase):
    def test_a_restore_covers_the_saves_of_its_server_up_to_that_moment(self):
        first = self.entry([chat("a", "desk", A)], server=OLDER, age=timedelta(days=2))
        second = self.earlier_save([chat("b", "desk", B)])
        self.assertEqual(self.shown(), [second["saved_at"], first["saved_at"]])
        self.record(first)
        self.assertEqual(self.shown(), [second["saved_at"]])
        self.record(second)
        self.assertEqual(self.shown(), [])
        self.assertEqual(saved.restored_path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved.load_save(self.path), second)

    def test_a_reused_server_id_does_not_hide_the_later_saves_of_that_tmux(self):
        restored = self.entry([chat("a", "desk", A)], age=timedelta(days=3))
        with patch.object(saved, "utc_now", return_value=stamp(timedelta(days=2))):
            self.record(restored)
        self.assertEqual(self.shown(), [])
        self.entry([chat("c", "other", A)], server=OLDER, age=timedelta(days=1, hours=1))
        self.record(self.entry([chat("c", "other", B)], server=OLDER, age=timedelta(days=1)))
        reused = self.entry([chat("b", "desk", B)])
        self.assertEqual(self.shown(), [reused["saved_at"]])

    def test_a_save_of_the_live_server_is_neither_shown_nor_recorded(self):
        data = self.earlier_save([chat("a", "desk", A)], server=LIVE)
        self.assertEqual(self.shown(), [])
        self.record(data)
        self.assertFalse(saved.restored_path().exists())
        self.assertEqual(self.shown("rebooted:1"), [data["saved_at"]])

    def test_a_restore_is_not_recorded_while_tmux_does_not_name_the_live_server(self):
        data = self.earlier_save([chat("a", "desk", A)])
        self.record(data, server="")
        self.assertEqual(self.shown(), [data["saved_at"]])

    def test_a_damaged_record_shows_the_notice_and_the_next_restore_replaces_it(self):
        data = self.earlier_save([chat("a", "desk", A)])
        for text in ("{oops", "[]", '{"elsewhere:9": 7}', '{"elsewhere:9": "soon"}', "\xff", "[" * 100_000):
            with self.subTest(record=text[:20]):
                saved.restored_path().write_text(text, encoding="latin-1")
                self.assertEqual(self.shown(), [data["saved_at"]])
                self.record(data)
                self.assertEqual(self.shown(), [])

    def test_a_record_that_cannot_be_written_leaves_the_notice_and_the_restore_succeeds(self):
        data = self.earlier_save([chat("a", "desk", A)])
        saved.restored_path().mkdir()
        with patch.object(saved, "live_server", return_value=LIVE), patch.object(saved, "open_chat", return_value="%4"), \
                patch.object(saved, "pane_marks", return_value={}), patch.object(saved, "tmux_lines", return_value=["%4"]), \
                patch.object(saved.shutil, "which", return_value="/bin/codex"), patch.object(saved.time, "sleep"):
            results = saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual([opened for _, _, opened in results], [True])
        self.assertEqual(self.shown(), [data["saved_at"]])


class OutcomeTest(unittest.TestCase):
    def test_which_chat_restores_count(self):
        for states, counts in (
                ([("open", True)], True), ([("open", True), ("no folder", False)], True),
                ([("running", False), ("open", True)], True), ([("running", False), ("dropped", False)], True),
                ([("open", True), ("open", False)], False), ([("running", False), ("open", False)], False),
                ([("no folder", False), ("no codex", False)], False), ([("running", False), ("no claude", False)], False),
                ([("dropped", False)], False), ([], False)):
            with self.subTest(states=states):
                self.assertEqual(saved.chats_restored([({}, *state) for state in states]), counts)

    def test_which_whole_restores_count(self):
        for outcomes, counts in (
                ([saved.RESTORED, saved.SKIPPED], True), ([""], True), (["", saved.SKIPPED], True),
                ([saved.RESTORED, saved.FAILED], False), (["", saved.FAILED], False), ([saved.SKIPPED] * 2, False),
                ([], False)):
            with self.subTest(outcomes=outcomes):
                self.assertEqual(saved.sessions_restored([saved.AllResult("x", outcome, []) for outcome in outcomes]), counts)


class NoticeTest(EarlierSaveCase):
    def test_an_unchanged_history_is_not_read_again(self):
        self.no_programs()
        first = self.earlier_save([chat("a", "desk", A)])
        rows, _ = live_chat("worker", "anchor", B)
        earlier = saved.EarlierSaves()
        with patch.object(saved, "history_entries", wraps=saved.history_entries) as read:
            for _ in range(3):
                earlier.refresh(rows)
                self.assertIn(NOTICE, earlier.notice("key"))
            self.assertEqual(read.call_count, 1)
            second = self.entry([chat("b", "desk", B)], age=timedelta(minutes=5))
            read.reset_mock()
            earlier.refresh(rows)
            self.assertEqual([data["saved_at"] for _, data in earlier.saves], [second["saved_at"]])
            saved.write_save(saved.restored_path(), {ELSEWHERE: stamp(timedelta())})
            earlier.refresh(rows)
            earlier.refresh(rows)
            self.assertEqual((earlier.saves, read.call_count), ([], 2))
        self.assertNotEqual(first["saved_at"], second["saved_at"])

    def test_the_record_is_read_under_the_save_lock(self):
        self.no_programs()
        self.earlier_save([chat("a", "desk", A)])
        free = []

        def times():
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                free.append(True)
            except BlockingIOError:
                free.append(False)
            finally:
                os.close(directory)
            return {}

        with patch.object(saved, "restored_times", side_effect=times):
            self.assertEqual(len(self.shown()), 1)
        self.assertEqual(free, [False])

    def test_a_lock_that_cannot_be_taken_leaves_the_notice(self):
        data = self.earlier_save([chat("a", "desk", A)])
        self.record(data)
        with patch.object(saved, "save_lock", side_effect=OSError("no locks")):
            self.assertEqual(self.shown(), [data["saved_at"]])

    def test_the_notice_goes_when_its_save_leaves_the_history(self):
        self.earlier_save([chat("a", "desk", A)])
        rows, _ = live_chat("worker", "anchor", B)
        earlier = saved.EarlierSaves()
        earlier.refresh(rows)
        self.assertTrue(earlier.notice("key"))
        saved.history_entries()[0][0].unlink()
        earlier.refresh(rows)
        self.assertEqual(earlier.notice("key"), "")

    def test_rows_that_name_no_server_keep_the_last_one_and_show_nothing_before_it(self):
        self.no_programs()
        self.earlier_save([chat("a", "desk", A)])
        rows, _ = live_chat("worker", "anchor", B)
        thin = [dict(key="dev", name="dev", tmux=dict(session="dev"))]
        earlier = saved.EarlierSaves()
        earlier.refresh(thin)
        self.assertEqual((earlier.server, earlier.notice("key")), ("", ""))
        for listed in (rows, thin, []):
            earlier.refresh(listed)
            self.assertEqual(earlier.server, LIVE)
            self.assertIn(NOTICE, earlier.notice("key"))

    def test_tmux_is_asked_only_without_a_server_and_with_a_save_in_the_history(self):
        with patch.object(saved, "live_server", return_value=LIVE) as ask:
            earlier = saved.EarlierSaves()
            earlier.ask_server()
            ask.assert_not_called()
            self.earlier_save([chat("a", "desk", A)])
            earlier.ask_server()
            earlier.ask_server()
            ask.assert_called_once()
        self.assertIn(NOTICE, earlier.notice("key"))

    def test_the_key_is_readable_at_every_width(self):
        self.earlier_save([chat("a", "desk", A)], [shell("view")])
        self.entry([chat("b", "desk", B)], server=OLDER, age=timedelta(days=1))
        earlier = saved.EarlierSaves()
        earlier.refresh(live_chat("worker", "anchor", B)[0])
        when = saved.saved_time(earlier.saves[0][1]).strftime("%Y-%m-%d %H:%M")
        parts = [NOTICE, when, "1 chat", "1 window", "1 older", "B opens it"]
        for lost in ([], ["1 window"], ["1 window", "1 chat"], ["1 window", "1 chat", "1 older"],
                     ["1 window", "1 chat", "1 older", when]):
            line = " · ".join(part for part in parts if part not in lost)
            self.assertEqual(earlier.notice("B opens it", len(line)), line)
        for room in range(16, len(line)):
            short = earlier.notice("B opens it", room)
            self.assertEqual((len(short), short.endswith("… · B opens it")), (room, True))


class CommandTest(EarlierSaveCase):
    def setUp(self):
        super().setUp()
        self.pane = Mock()
        self.pane.session_snapshot.return_value = ([], {}, [])

    def run_restore(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = saved.restore_command(list(args), self.pane)
        return code, out.getvalue(), err.getvalue()

    def test_dismiss_answers_and_reads_and_changes_nothing(self):
        self.earlier_save([chat("old", "desk", A)], [shell("view")])
        written = identity(self.path)
        self.no_programs()
        with patch.object(saved, "load_save", side_effect=AssertionError("a save was read")):
            self.assertEqual(self.run_restore("--dismiss"),
                             (0, "Saves are no longer held, so there is nothing to dismiss\n", ""))
            for args in (["--dismiss", "extra"], ["-n", "--dismiss"], ["--dismiss", "--dismiss"], ["--from", "--dismiss"],
                         ["--layout", "view", "--dismiss"]):
                with self.subTest(args=args):
                    self.assertEqual(self.run_restore(*args), (2, "", USAGE))
        self.pane.session_snapshot.assert_not_called()
        self.assertEqual(identity(self.path), written)

    def test_a_restore_another_one_refuses_leaves_the_notice(self):
        data = self.earlier_save([chat("old", "desk", A)], [shell("view")])
        with patch.object(saved, "pane_marks", return_value={}), patch.object(saved, "live_server", return_value=LIVE), \
                saved.restore_lock():
            for args in ([], ["--all"], ["--layout", "view"]):
                with self.subTest(args=args):
                    code, _, err = self.run_restore(*args)
                    self.assertEqual((code, saved.RESTORE_BUSY in err), (1, True))
                    self.assertEqual(self.shown(), [data["saved_at"]])


    def test_a_layout_that_is_in_tmux_already_ends_the_notice(self):
        old, gone = chat("old", "desk", A), chat("old", "desk", A, "/nowhere/x")
        running, shells = {"%1": f"codex:{A}"}, [chat_window("desk", A), shell("desk")]
        for what, chats, windows, live, args, ends in (
                ("session there", [], [shell("desk")], ({"desk"}, {}), [], True),
                ("there, folder gone", [gone], [chat_window("desk", A)], ({"desk"}, {}), [], True),
                ("there, saved without windows", [old], None, ({"desk"}, {}), [], True),
                ("only chats, all running", [old], [chat_window("desk", A)], ({"else"}, running), [], True),
                ("chats running, shell missing", [old], shells, ({"else"}, running), [], False),
                ("folder gone", [gone], [chat_window("desk", A)], (set(), {}), [], False),
                ("not in the save", [], [shell("view")], ({"desk"}, {}), [], False),
                ("preview", [], [shell("desk")], ({"desk"}, {}), ["-n"], False)):
            with self.subTest(what):
                saved.restored_path().unlink(missing_ok=True)
                for path, _ in saved.history_entries():
                    path.unlink()
                self.earlier_save(chats, windows)
                listed = "\n".join([f"{name}\t%9\t" for name in live[0]] + [f"else\t{pane}\t{mark}" for pane, mark in live[1].items()])
                with patch.object(saved, "layout_tmux", return_value=listed), \
                        patch.object(saved, "live_server", return_value=LIVE):
                    code, _, err = self.run_restore("--layout", "desk", "--from", "1", *args)
                self.assertEqual((code, err.startswith("Cannot restore layout: ")), (1, True))
                self.assertEqual(self.shown() == [], ends)


class SavedChatsPageTest(EarlierSaveCase):
    """The page against a live tmux that names LIVE."""

    def play(self, keys, rows=(), records=None, width=110, height=24, server=LIVE):
        screen = Mock()
        screen.getmaxyx.return_value = (height, width)
        frames, lines = [], {}
        screen.erase.side_effect = lines.clear

        def draw(y, x, text, *style):
            line = lines.setdefault(y, list(" " * width))
            line[x:x + len(text)] = text

        sequence = iter([*keys, "\x03"])

        def read(*args):
            frames.append("\n".join("".join(lines[y]).rstrip() for y in sorted(lines)))
            key = next(sequence)
            return key if screen.get_wch.called and args == ("wide",) else ord(key)

        screen.addstr.side_effect = draw
        screen.getch.side_effect = read
        screen.get_wch.side_effect = lambda: read("wide")
        chats = list(rows), dict(records or {})
        with patch.object(saved, "live_server", return_value=server) as self.asked, \
                patch.object(saved, "pane_marks", return_value={}):
            als_pane.saved_chats_page(screen, Mock(), lambda: chats, chats, time.monotonic() + 600, {"anchor"}, Mock())
        return frames

    def test_the_line_gives_way_to_a_message_of_the_page_and_comes_back(self):
        self.earlier_save([chat("old", "desk", A)], [shell("view")])
        first, told, later = self.play("Dj")
        self.assertEqual((first.count(NOTICE), later.count(NOTICE)), (1, 1))
        self.assertIn("Select one chat to choose its destination", told)
        self.assertNotIn(NOTICE, told)

    def test_the_page_asks_tmux_only_when_no_row_names_the_server(self):
        self.earlier_save([chat("old", "desk", A)])
        self.assertIn(NOTICE, self.play("jj")[0])
        self.asked.assert_called_once()
        self.assertIn(NOTICE, self.play("jj", *live_chat("worker", "anchor", B))[0])
        self.asked.assert_not_called()
        self.assertNotIn(NOTICE, self.play("", server="")[0])

    def test_b_finds_a_save_that_entered_the_history_after_the_page_was_loaded(self):
        first = self.entry([chat("one", "desk", A)], age=timedelta(days=1))
        entered = []

        def keys():
            yield "j"
            entered.append(self.entry([chat("two", "desk", B), chat("three", "desk", A)], server=OLDER))
            yield "B"

        last = self.play(keys())[-1]
        chosen = next(line for line in last.splitlines() if line.startswith("›"))
        self.assertIn("2 chats", chosen)
        self.assertNotIn("No save from before a restart", last)
        self.assertEqual(self.shown(), [entered[0]["saved_at"], first["saved_at"]])

    def test_x_is_no_longer_a_key(self):
        data = self.earlier_save([chat("old", "desk", A)], [shell("view")])
        first, after = self.play("X")
        self.assertEqual(after, first)
        self.assertEqual(saved.load_save(self.path), data)

    def test_a_restore_of_the_whole_save_ends_the_line_unless_it_failed_or_was_refused(self):
        built = [saved.AllStep("view", "layout", ["Session view"], [])]
        for outcome, held, ends in ((saved.RESTORED, False, True), (saved.FAILED, False, False), (saved.RESTORED, True, False)):
            with self.subTest(outcome=outcome, held=held):
                saved.restored_path().unlink(missing_ok=True)
                for path, _ in saved.history_entries():
                    path.unlink()
                self.earlier_save([], [shell("view")])
                with patch.object(saved, "plan_all", return_value=built), patch.object(saved, "all_step", return_value=built[0]), \
                        patch.object(saved, "all_live", return_value=None), \
                        patch.object(saved, "run_all_step", return_value=saved.AllResult("view", outcome, ["x"])), \
                        saved.restore_lock() if held else contextlib.nullcontext():
                    review, told, later = self.play("Ba\nyk")[3:6]
                self.assertIn("Restore 1 session?", review)
                self.assertIn(saved.RESTORE_BUSY if held else "Restored", told)
                self.assertEqual(NOTICE not in later, ends)

    def test_a_layout_or_a_chat_that_is_there_already_ends_the_line(self):
        for keys in ("BlR", ["B", "l", "l", "l", "D", *"spot", "\n"]):
            for there in (True, False):
                with self.subTest(keys=keys, there=there):
                    saved.restored_path().unlink(missing_ok=True)
                    for path, _ in saved.history_entries():
                        path.unlink()
                    self.earlier_save([chat("old", "desk", A)], [chat_window("desk", A)])
                    refusal = (saved.AlreadyThere if there else saved.LayoutError)("refused")
                    with patch.object(saved, "session_layout", side_effect=refusal), \
                            patch.object(saved, "placement_plan", side_effect=refusal):
                        frames = self.play([*keys, "k"])
                    self.assertIn("refused", frames[-2])
                    self.assertEqual(NOTICE not in frames[-1], there)

    def test_a_chat_opened_in_a_chosen_destination_ends_the_line(self):
        for fails in (True, False):
            with self.subTest(fails=fails):
                data = self.earlier_save([chat("old", "desk", A)]) if fails else data
                placement = saved.Placement(("codex", A), "spot", "77", "", None, ("/tmp", 1, 1), ("/bin/codex", 1, 1, 1))
                started = patch.object(saved, "check_started_pane", side_effect=saved.LayoutError("gone") if fails else None)
                with patch.object(saved, "placement_plan", return_value=placement), started, \
                        patch.object(saved, "open_chat", return_value="%4"):
                    frames = self.play(["B", "j", "j", "D", *"spot", "\n", "y", "k"])
                self.assertIn("Cannot place chat" if fails else "Opened 1 chat in spot", frames[-2])
                self.assertEqual(NOTICE in frames[-1], fails)
                self.assertEqual(self.shown(), [data["saved_at"]] if fails else [])


class MainPageTest(EarlierSaveCase):
    """The last line of Agents, on both dashboards."""

    def frames(self, pane, **more):
        from als_pane import draw as checkout_draw
        draw = checkout_draw if pane == "checkout" else als_pane.draw
        size = more.pop("size", (24, 80))
        rows = [dict(key=f"k{n}", name=f"chat{n}", status="idle", line="1", tmux=dict(session="s", pane="%1"))
                for n in range(more.pop("count", 1))]
        screen, lines = Mock(), {}
        screen.getmaxyx.return_value = size

        def put(y, x, text, *style):
            line = lines.setdefault(y, list(" " * size[1]))
            line[x:x + len(text)] = text

        screen.addstr.side_effect = put
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        draw(screen, rows, 0, {}, more.pop("message", ""), "", {}, pages, "agents", notice=lambda room: NOTICE, **more)
        return {y: "".join(line).rstrip() for y, line in lines.items()}

    def test_the_notice_takes_the_last_line_and_moves_nothing_else(self):
        for pane in ("package", "checkout"):
            for size in ((24, 80), (24, 120), (12, 60), (30, 200)):
                for count in (1, 40):
                    with self.subTest(pane=pane, size=size, count=count):
                        shown = self.frames(pane, size=size, count=count)
                        self.assertEqual(shown[size[0] - 1], NOTICE)
                        with patch(f"{__name__}.NOTICE", ""):
                            plain = self.frames(pane, size=size, count=count)
                        above = {y: line for y, line in plain.items() if y < size[0] - 2}
                        self.assertEqual({y: shown.get(y) for y in above}, above)

    def test_a_message_or_a_question_comes_first(self):
        for pane in ("package", "checkout"):
            with self.subTest(pane=pane):
                self.assertEqual(self.frames(pane, message="Saved")[23], "Saved")
                self.assertNotIn(NOTICE, "\n".join(self.frames(pane, row_prompt="Open? y/n").values()))

    def test_the_hints_win_where_they_are_on_the_last_line(self):
        for pane in ("package", "checkout"):
            for height in (3, 4, 5, 6, 7):
                with self.subTest(pane=pane, height=height):
                    text = "\n".join(self.frames(pane, size=(height, 80)).values())
                    self.assertNotIn(NOTICE, text)
                    self.assertIn("Help", text)


if __name__ == "__main__":
    unittest.main()

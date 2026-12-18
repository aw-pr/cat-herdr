import contextlib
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
SOCKET, SERVER = "/tmp/guard socket", "77"
LIVE = f"{SOCKET}:{SERVER}"
ELSEWHERE = "elsewhere:9"
LAYOUT = '{"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":0,"I":"%3"}}'
USAGE = ("usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]"
         " | --layout NAME [--from N] [-n|--dry-run] [--programs] | --dismiss"
         " | --all [--from N] [-n|--dry-run]\n")


def chat(name, session, ident):
    return dict(provider="codex", session_id=ident, tmux_session=session, folder="/tmp", name=name)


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


def identity(path):
    """What tells a rewritten file from an untouched one, even with equal bytes."""
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, path.read_bytes()


class GuardCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "CODEX_HOME": str(self.home / "codex")}))
        self.path = saved.save_path()

    def configure(self, text):
        path = self.home / "config" / "cat-herdr" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def waiting_save(self, chats, windows=None, age=timedelta(hours=1)):
        """A save of another tmux server, in the save file and the history."""
        stamp = (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = dict(version=1, saved_at=stamp, tmux_server=ELSEWHERE, chats=chats, not_saved=[])
        if windows is not None:
            data["windows"] = windows
        saved.write_save(self.path, data)
        saved.write_history(data, "manual")
        return data

    def no_programs(self):
        """Fail the test when anything is run."""
        self.enterContext(patch.object(saved.subprocess, "run", side_effect=AssertionError("a program was run")))
        self.enterContext(patch.object(saved, "output", side_effect=AssertionError("a program was run")))

    def automatic(self, rows, records, **plan):
        return saved.save_tmux(rows, records, automatic_plan=dict(launcher_marks={}, **plan))


class AutomaticSaveTest(GuardCase):
    def test_a_refresh_reads_the_windows_once_and_keeps_the_save_while_a_session_is_missing(self):
        before = self.waiting_save([chat("old", "desk", A)], [chat_window("desk", A), shell("view")])
        rows, records = live_chat("old", "desk", A)
        auto = saved.DashboardAutosave()
        auto.remember(rows, records)
        with patch.object(saved, "launcher_marks", return_value={}), \
                patch.object(saved, "read_inventory", return_value=inventory("desk")) as read:
            self.no_programs()
            written = identity(self.path)
            self.assertEqual(auto.refresh(), (0, ""))
            self.assertEqual(read.call_count, 1)
        self.assertEqual(identity(self.path), written)
        self.assertEqual(saved.load_save(self.path), before)

    def test_the_save_at_exit_runs_nothing_and_keeps_the_save_until_its_sessions_are_back(self):
        before = self.waiting_save([chat("old", "desk", A)], [chat_window("desk", A), shell("view")])
        rows, records = live_chat("old", "desk", A)
        auto = saved.DashboardAutosave()
        auto.remember(rows, records)
        with patch.object(saved, "launcher_marks", return_value={}), \
                patch.object(saved, "read_inventory", return_value=inventory("desk")):
            auto.refresh()
        self.no_programs()
        written = identity(self.path)
        self.assertEqual(auto.save(), (False, ""))
        self.assertEqual(identity(self.path), written)

        auto.inventory = inventory("desk", "view")
        self.assertEqual(auto.save(), (True, ""))
        after = saved.load_save(self.path)
        self.assertEqual((after["tmux_server"], [entry["session_id"] for entry in after["chats"]]), (LIVE, [A]))
        self.assertEqual({window["session"] for window in after["windows"]}, {"desk", "view"})
        self.assertTrue(any(data["saved_at"] == before["saved_at"] and data["windows"] == before["windows"]
                            for _, data in saved.history_entries()))

    def test_the_save_at_exit_keeps_the_save_when_no_windows_were_read(self):
        self.waiting_save([chat("old", "desk", A)], [shell("view")])
        rows, records = live_chat("old", "desk", A)
        self.no_programs()
        for held in (None, inventory("desk", "view", server="another:1")):
            with self.subTest(inventory=held):
                written = identity(self.path)
                self.assertEqual(self.automatic(rows, records, cached_only=True, inventory=held).chats, [])
                self.assertEqual(identity(self.path), written)

    def test_cached_only_writes_once_the_inventory_it_carries_names_the_session(self):
        self.waiting_save([chat("old", "desk", A)], [shell("view")])
        rows, records = live_chat("old", "desk", A)
        self.no_programs()
        self.assertEqual(self.automatic(rows, records, cached_only=True, inventory=inventory("desk")).chats, [])
        done = self.automatic(rows, records, cached_only=True, inventory=inventory("view", "desk"))
        self.assertEqual([entry["session_id"] for entry in done.chats], [A])
        self.assertEqual(saved.load_save(self.path)["tmux_server"], LIVE)

    def test_a_save_without_windows_is_replaced_as_soon_as_its_chats_run(self):
        self.waiting_save([chat("old", "desk", A)])
        rows, records = live_chat("old", "elsewhere", A)
        self.no_programs()
        self.assertEqual(len(self.automatic(rows, records, cached_only=True, inventory=None).chats), 1)
        self.assertEqual(saved.load_save(self.path)["tmux_server"], LIVE)

    def test_a_waiting_chat_stops_the_save_before_any_window_is_read(self):
        self.waiting_save([chat("old", "desk", A)], [shell("view")])
        rows, records = live_chat("worker", "anchor", B)
        self.no_programs()
        with patch.object(saved, "read_inventory") as read:
            done = self.automatic(rows, records, read_windows=True, marks={})
        self.assertEqual((done.chats, read.call_count), ([], 0))

    def test_a_session_with_a_rebuild_command_holds_the_guard_and_a_skipped_one_does_not(self):
        self.configure('[restore.sessions]\n"preview-*" = "skip"\n"work" = ["/bin/sh", "rebuild work"]\n')
        data = self.waiting_save([chat("old", "desk", A)], [shell("work"), shell("preview-site")])
        self.assertEqual([saved.session_actions(data, saved.restore_settings())[name].kind
                          for name in ("work", "preview-site")], ["command", "skip"])
        self.assertEqual(saved.guard_sessions(data), ["work"])
        rows, records = live_chat("old", "desk", A)
        self.no_programs()
        held = self.automatic(rows, records, cached_only=True, inventory=inventory("desk", "preview-site"))
        self.assertEqual(held.chats, [])
        self.assertEqual(saved.load_save(self.path), data)
        self.assertEqual(len(self.automatic(rows, records, cached_only=True, inventory=inventory("desk", "work")).chats), 1)

    def test_skipped_folders_do_not_hold_the_guard(self):
        self.configure('[restore]\nskip_folders = ["/tmp/previews"]\n')
        data = self.waiting_save([], [shell("site", "/tmp/previews/site"), shell("work")])
        self.assertEqual(saved.guard_sessions(data), ["work"])

    def test_settings_that_cannot_be_loaded_make_every_session_hold_the_guard(self):
        data = self.waiting_save([chat("old", "desk", A)], [shell("work"), shell("preview-site")])
        self.configure('[restore.sessions]\n"preview-*" = "skip"\n')
        self.assertEqual(saved.guard_sessions(data), ["work"])
        for broken in ('[restore.sessions]\n"preview-*" = "skip"\n[oops', '[restore.sessions]\n"preview-*" = "never"\n'):
            with self.subTest(settings=broken):
                self.configure(broken)
                self.assertEqual(saved.guard_sessions(data), ["work", "preview-site"])
        rows, records = live_chat("old", "desk", A)
        self.no_programs()
        held = self.automatic(rows, records, cached_only=True, inventory=inventory("desk", "work"))
        self.assertEqual(held.chats, [])
        self.assertEqual(saved.load_save(self.path), data)

    def test_only_a_session_with_a_pane_that_is_not_a_chat_holds_the_guard(self):
        self.configure('[restore.sessions]\n"mixed" = "skip"\n')
        mixed = dict(chat_window("mixed", B), panes=[dict(folder="/tmp", command="codex", chat=f"codex:{B}"),
                                                     dict(folder="/tmp", command="zsh")])
        data = self.waiting_save([chat("old", "desk", A), chat("two", "mixed", B), chat("solo", "solo", A)],
                                 [chat_window("desk", A), mixed, shell("view"), shell("view")])
        self.assertEqual(saved.guard_sessions(data), ["mixed", "view"])


class EarlierSaveInHistoryTest(GuardCase):
    """A save that waited longer than the history lasts is still there once it is replaced."""

    OLD = timedelta(days=17)

    def held(self):
        return self.waiting_save([chat("old", "desk", A)], [chat_window("desk", A), shell("view")], age=self.OLD)

    def stamps(self):
        return [data["saved_at"] for _, data in saved.history_entries()]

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

        def dismissed():
            with patch.object(saved, "read_inventory", return_value=inventory("desk")):
                self.assertIsNotNone(saved.dismiss_restore(rows, records))
            self.automatic(rows, records)

        kinds = dict(refresh=refresh, exit=at_exit, manual=lambda: saved.save_tmux(rows, records), dismissed=dismissed,
                     cached_only=lambda: self.automatic(rows, records, cached_only=True,
                                                        inventory=inventory("desk", "view")))
        for name, replace in kinds.items():
            with self.subTest(save=name):
                for path, _ in saved.history_entries():
                    path.unlink()
                self.replacing(self.held(), replace)

    def test_the_earlier_save_outlasts_later_saves_until_another_restart_leaves_a_newer_one(self):
        before = self.held()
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
        before = self.held()
        saved.write_history(dict(before, saved_at="2026-12-10T00:00:00Z", tmux_server="", chats=[chat("b", "desk", B)]),
                            "automatic")
        self.assertIn(before["saved_at"], self.stamps())

    def test_saves_of_one_tmux_server_are_pruned_by_age_alone(self):
        old = dict(version=1, saved_at="2026-01-01T00:00:00Z", tmux_server=LIVE, chats=[chat("a", "desk", A)], not_saved=[])
        saved.write_history(old, "manual")
        saved.write_history(dict(old, saved_at="2026-06-01T00:00:00Z", chats=[chat("b", "desk", B)]), "manual")
        self.assertEqual(self.stamps(), ["2026-06-01T00:00:00Z"])


class ReleaseTest(GuardCase):
    def release(self, data, sessions, live=(), marks=None):
        with patch.object(saved, "live_server", return_value=LIVE), \
                patch.object(saved, "session_names", return_value=set(sessions)), \
                patch.object(saved, "pane_marks", return_value=marks or {}):
            saved.release_restore_guard(dict(current=data, live=set(live)))
        return saved.load_save(self.path)

    def test_a_chat_restore_releases_only_when_no_session_is_missing(self):
        data = self.waiting_save([chat("old", "desk", A)], [shell("view"), shell("notes")])
        running = dict(live={("codex", A)})
        self.assertEqual(self.release(data, {"desk", "view"}, **running), data)
        self.assertEqual(self.release(data, {"desk", "view", "notes"}, **running), dict(data, tmux_server=LIVE))

    def test_a_save_with_windows_is_kept_while_one_of_its_chats_is_not_running(self):
        data = self.waiting_save([chat("old", "desk", A), chat("two", "desk", B)], [shell("view")])
        self.assertEqual(self.release(data, {"view"}, live={("codex", A)}), data)
        self.assertEqual(self.release(data, {"view"}, live={("codex", A)}, marks={"%4": f"codex:{B}"}),
                         dict(data, tmux_server=LIVE))

    def test_the_plan_of_a_restore_carries_the_ids_of_the_running_chats(self):
        self.waiting_save([chat("old", "desk", A)], [shell("view")])
        rows, records = live_chat("old", "desk", A)
        self.assertEqual(saved.restore_plan(rows, records)["live"], {("codex", A)})

    def test_a_save_without_windows_is_released_as_before(self):
        data = self.waiting_save([chat("old", "desk", A)])
        self.assertEqual(self.release(data, set()), dict(data, tmux_server=LIVE))


class DismissTest(GuardCase):
    def setUp(self):
        super().setUp()
        self.pane = Mock()
        self.pane.session_snapshot.return_value = ([], {}, [])

    def run_restore(self, *args, live=("anchor",), marks=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(saved, "read_inventory", return_value=inventory(*live)), \
                patch.object(saved, "pane_marks", return_value=marks or {}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = saved.restore_command(list(args), self.pane)
        return code, out.getvalue(), err.getvalue()

    def test_dismiss_names_what_it_gave_up_and_rewrites_only_the_server(self):
        data = self.waiting_save([chat("old", "desk", A), chat("two", "desk", B)], [shell("view"), shell("notes")])
        self.no_programs()
        self.assertEqual(self.run_restore("--dismiss", live=("anchor", "notes"), marks={"%9": f"codex:{B}"}),
                         (0, "Dismissed · 1 chat not running · sessions not restored: view\n", ""))
        self.assertEqual(saved.load_save(self.path), dict(data, tmux_server=LIVE))
        self.assertEqual(self.run_restore("--dismiss"), (1, "", "No restore is waiting\n"))

    def test_dismiss_with_every_chat_running_names_the_sessions_alone(self):
        self.waiting_save([chat("old", "desk", A)], [shell("view"), shell("notes")])
        code, out, _ = self.run_restore("--dismiss", marks={"%9": f"codex:{A}"})
        self.assertEqual((code, out), (0, "Dismissed · sessions not restored: view, notes\n"))

    def test_nothing_waits_once_the_chats_run_and_the_sessions_are_back(self):
        data = self.waiting_save([chat("old", "desk", A)], [shell("view")])
        self.assertEqual(self.run_restore("--dismiss", live=("view",), marks={"%9": f"codex:{A}"}),
                         (1, "", "No restore is waiting\n"))
        self.assertEqual(saved.load_save(self.path), data)

    def test_dismiss_takes_no_other_argument(self):
        data = self.waiting_save([chat("old", "desk", A)], [shell("view")])
        written = identity(self.path)
        for args in (["--dismiss", "extra"], ["-n", "--dismiss"], ["--dismiss", "--dismiss"], ["--from", "--dismiss"],
                     ["--layout", "view", "--dismiss"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_restore(*args), (2, "", USAGE))
        self.pane.session_snapshot.assert_not_called()
        self.assertEqual(identity(self.path), written)
        self.assertEqual(saved.load_save(self.path), data)

    def test_rows_of_the_server_that_made_the_save_need_no_tmux(self):
        rows, records = live_chat("old", "desk", A)
        saved.write_save(self.path, dict(version=1, saved_at="2026-12-17T01:02:03Z", tmux_server=LIVE,
                                         chats=[chat("gone", "gone", B)], not_saved=[], windows=[shell("view")]))
        self.no_programs()
        with patch.object(saved, "read_inventory") as read:
            self.assertIsNone(saved.waiting_restore(rows, records))
        read.assert_not_called()

    def test_the_line_gives_the_chats_then_the_sessions_in_save_order(self):
        cases = ((2, ["view", "notes"], "Restore waiting · 2 chats not running · sessions not restored: view, notes · X dismisses"),
                 (1, [], "Restore waiting · 1 chat not running · X dismisses"),
                 (0, ["view"], "Restore waiting · sessions not restored: view · X dismisses"))
        for chats, sessions, line in cases:
            self.assertEqual(saved.waiting_line(saved.Waiting({}, LIVE, chats, sessions)), line)


class SavedChatsPageTest(GuardCase):
    def play(self, keys, live=("anchor",), width=110, height=24):
        screen = Mock()
        screen.getmaxyx.return_value = (height, width)
        frames, lines = [], {}
        screen.erase.side_effect = lines.clear

        def draw(y, x, text, *style):
            line = lines.setdefault(y, list(" " * width))
            line[x:x + len(text)] = text

        sequence = iter(keys + "\x03")

        def read(*args):
            frames.append("\n".join("".join(lines[y]).rstrip() for y in sorted(lines)))
            return ord(next(sequence))

        screen.addstr.side_effect = draw
        screen.getch.side_effect = read
        with patch.object(saved, "read_inventory", return_value=inventory(*live)), \
                patch.object(saved, "pane_marks", return_value={}):
            als_pane.saved_chats_page(screen, Mock(), lambda: ([], {}), ([], {}), time.monotonic() + 600, set(live), Mock())
        return frames

    def test_the_line_gives_way_to_a_message_of_the_page_and_comes_back(self):
        self.waiting_save([chat("old", "desk", A)], [shell("view")])
        waiting = "Restore waiting · 1 chat not running · sessions not restored: view · X dismisses"
        first, told, later = self.play("Dj")
        self.assertEqual(first.count(waiting), 1)
        self.assertIn("Select one chat to choose its destination", told)
        self.assertNotIn("Restore waiting", told)
        self.assertEqual(later.count(waiting), 1)

    def test_x_dismisses_at_once_and_says_so_when_nothing_waits(self):
        data = self.waiting_save([chat("old", "desk", A)], [shell("view")])
        first, dismissed, again, back = self.play("XXj")
        self.assertIn("Restore waiting", first)
        self.assertIn("Dismissed · automatic saves resume", dismissed)
        self.assertNotIn("Restore waiting", dismissed)
        self.assertEqual(saved.load_save(self.path), dict(data, tmux_server=LIVE))
        self.assertIn("No restore is waiting", again)
        self.assertNotIn("Restore waiting", back)

    def test_no_line_without_a_waiting_save(self):
        saved.write_save(self.path, dict(version=1, saved_at="2026-12-17T01:02:03Z", tmux_server=LIVE,
                                         chats=[chat("old", "desk", A)], not_saved=[], windows=[shell("view")]))
        self.assertNotIn("Restore waiting", self.play("")[0])


if __name__ == "__main__":
    unittest.main()

import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from cat_herdr import saved

A, B = "a0000000-1111-4111-8111-aaaaaaaaaaaa", "b0000000-2222-4222-8222-bbbbbbbbbbbb"
FENCE = "0123456789abcdef"
SOCKET, SERVER = "/tmp/fixture socket", "77"
SPLIT = ('{"V":2,"L":{"t":"h","w":100,"h":30,"x":0,"y":0,"c":[{"t":"p","w":50,"h":30,"x":0,"y":0,"a":true,"i":0,'
         '"I":"%1"},{"t":"p","w":49,"h":30,"x":51,"y":0,"i":1,"I":"%2"}]}}')
SINGLE = '{"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":0,"I":"%3"}}'


def terminal(pane):
    return "/dev/ttys" + pane.lstrip("%").zfill(3)


def record(fence=FENCE, session="work", index=0, window_id="@1", pane="%1", pane_index=0, count=1, pid=SERVER,
           session_id="$1", window="main", layout=SINGLE, command="zsh", folder="/srv/app", socket=SOCKET, end=None,
           tty=None, mark=""):
    words = [fence, session_id, index, window_id, pane, pane_index, count, pid, session, window, layout, command,
             folder, socket, terminal(pane) if tty is None else tty, fence if end is None else end, mark]
    return "\t".join(str(word) for word in words)


def split_window(**changes):
    """The two lines of one window split in two: a shell in a folder with a space beside a second pane."""
    shared = dict(session="work", window="build it", window_id="@1", count=2, layout=SPLIT)
    left = dict(shared, pane="%1", pane_index=0, folder="/srv/red fox", command="zsh")
    right = dict(shared, pane="%2", pane_index=1, folder="/srv/app", command="/usr/local/bin/codex")
    return [dict(left, **changes.get("left", {})), dict(right, **changes.get("right", {}))]


def notes_window(**changes):
    return dict(dict(session="notes", session_id="$2", window="", window_id="@2", pane="%3", folder="/srv/notes",
                     command="vim"), **changes)


def parse(panes):
    return saved.parse_inventory("".join(record(**pane) + "\n" for pane in panes), FENCE)


class ScriptedTmux:
    """Stands in for subprocess.run: answers the window inventory from scripted panes and records every argv.

    clients is [(terminal, session)], or the exception that list-clients raises."""

    def __init__(self, panes=(), code=0, launchers=(), marks=(), clients=()):
        self.clients = clients
        self.panes, self.code, self.launchers, self.calls, self.options = list(panes), code, dict(launchers), [], []
        self.marks = dict(marks)

    def run(self, argv, **options):
        self.calls.append(list(argv))
        template, out, code = argv[-1], "", 0
        if argv[:3] == ["tmux", "list-panes", "-a"] and "#{window_layout}" in template:
            self.options.append(options)
            fence = template.split("\t")[0]
            out, code = "".join(record(**dict(pane, fence=fence)) + "\n" for pane in self.panes), self.code
        elif argv[:2] == ["tmux", "list-clients"]:
            self.options.append(options)
            if isinstance(self.clients, Exception):
                raise self.clients
            fence = template.split("\t")[0]
            out = "".join("\t".join((fence, *client, fence)) + "\n" for client in self.clients)
        elif "@cat-herdr-launcher" in template:
            out = "".join(f"{pane} {mark}\n" for pane, mark in self.launchers.items())
        elif "@cat-herdr-chat" in template:
            out = "".join(f"{pane} {mark}\n" for pane, mark in self.marks.items())
        return subprocess.CompletedProcess(argv, code, out, "")

    def inventories(self):
        return [call for call in self.calls if "#{window_layout}" in call[-1]]


class InventoryTests(unittest.TestCase):
    def test_windows_come_in_session_then_window_order_with_panes_in_pane_order(self):
        left, right = split_window()
        later = notes_window(session="work", session_id="$1", index=10, window="later")
        second = notes_window(session="work", session_id="$1", index=2, window="second", window_id="@5", pane="%8")
        found = parse([later, right, notes_window(), second, left])
        self.assertEqual(found["server"], f"{SOCKET}:{SERVER}")
        self.assertEqual([(window["session"], window["window"]) for window in found["windows"]],
                         [("notes", ""), ("work", "build it"), ("work", "second"), ("work", "later")])
        build = found["windows"][1]
        self.assertEqual(build["layout"], SPLIT)
        self.assertEqual(build["panes"], [dict(id="%1", folder="/srv/red fox", command="zsh", tty="/dev/ttys001"),
                                          dict(id="%2", folder="/srv/app", command="codex", tty="/dev/ttys002")])

    def test_a_line_that_cannot_be_read_for_certain_drops_its_whole_window(self):
        kept = [dict(session="notes", window="", layout=SINGLE, panes=[
            dict(id="%3", folder="/srv/notes", command="vim", tty="/dev/ttys003")])]
        for name, changes in (
            ("a tab in a folder", dict(right=dict(folder="/srv/tab\tdir"))),
            ("a tab in a command", dict(left=dict(command="odd\tname"))),
            ("a line that ends early", dict(right=dict(end="short"))),
            ("a pane that is missing", dict(right=dict(session_id="$9", index=4))),
            ("panes that disagree on the window name", dict(right=dict(window="other"))),
            ("panes that disagree on the layout", dict(right=dict(layout=SINGLE))),
            ("one pane id twice", dict(right=dict(pane="%1"))),
            ("one pane index twice", dict(right=dict(pane_index=0))),
            ("a pane id tmux does not write", dict(right=dict(pane="7"))),
            ("text that is not UTF-8", dict(left=dict(folder="/srv/\udcff"))),
        ):
            with self.subTest(name):
                found = parse([*split_window(**changes), notes_window()])
                self.assertEqual(found["windows"], kept)

    def test_a_folder_with_a_newline_cannot_add_a_window_of_its_own(self):
        forged = record(fence="f" * 16, session="forged", session_id="$7", window_id="@7", pane="%70", folder="/forged")
        left, right = split_window(right=dict(folder="/srv/odd\n" + forged.rsplit("\t", 2)[0]))
        found = parse([left, right, notes_window()])
        self.assertEqual([window["session"] for window in found["windows"]], ["notes"])
        self.assertIsNone(parse([left, right]))

    def test_an_inventory_missing_what_a_window_needs_fails_whole(self):
        for name, panes in (
            ("no lines", []),
            ("a blank layout", [notes_window(layout=" ")]),
            ("no folder", [notes_window(folder="")]),
            ("a folder that is not absolute", [notes_window(folder="srv/notes")]),
            ("no command", [notes_window(command="")]),
            ("a command that is only a folder", [notes_window(command="/usr/bin/")]),
            ("no socket", [notes_window(socket="")]),
            ("two servers", [notes_window(), *split_window(left=dict(pid="78"), right=dict(pid="78"))]),
        ):
            with self.subTest(name):
                self.assertIsNone(parse(panes))
                if name not in ("no lines", "two servers"):
                    # A sound window beside it does not rescue the inventory.
                    self.assertIsNone(parse([*panes, *split_window()]))
        self.assertIsNone(saved.parse_inventory("%7 codex:" + A + "\n" + FENCE + "\t\t\t\t\n", FENCE))

    def test_reading_asks_tmux_for_panes_then_clients_and_a_failed_pane_list_is_no_inventory(self):
        tmux = ScriptedTmux([notes_window()])
        with patch.object(subprocess, "run", side_effect=tmux.run):
            self.assertEqual(len(saved.read_inventory()["windows"]), 1)
        self.assertEqual([call[:-1] for call in tmux.calls],
                         [["tmux", "list-panes", "-a", "-F"], ["tmux", "list-clients", "-F"]])
        for options in tmux.options:
            self.assertEqual(options["timeout"], saved.INVENTORY_TIMEOUT)
            self.assertNotIn("shell", options)
        failures = (OSError("no tmux"), subprocess.TimeoutExpired("tmux", 5), UnicodeDecodeError("utf-8", b"", 0, 1, "bad"))
        for failure in failures:
            with self.subTest(failure=failure), patch.object(subprocess, "run", side_effect=failure):
                self.assertIsNone(saved.read_inventory())
        for name, tmux in (("tmux fails", ScriptedTmux([notes_window()], code=1)),
                           ("no window can be saved", ScriptedTmux([notes_window(folder="")]))):
            with self.subTest(name), patch.object(subprocess, "run", side_effect=tmux.run):
                self.assertIsNone(saved.read_inventory())
                self.assertEqual([call[1] for call in tmux.calls], ["list-panes"])

    def test_the_tmux_client_is_made_utf8_only_when_it_would_not_be(self):
        for name, variables, forced in (
            ("C locale outside tmux", dict(LC_ALL="C"), True),
            ("no locale outside tmux", {}, True),
            ("LANG is overruled by LC_ALL", dict(LC_ALL="C", LANG="en_GB.UTF-8"), True),
            ("UTF-8 locale", dict(LANG="en_GB.UTF-8"), False),
            ("utf8 spelling", dict(LC_CTYPE="en_GB.utf8"), False),
            ("inside tmux", dict(LC_ALL="C", TMUX="/tmp/socket,1,0"), False),
        ):
            with self.subTest(name), patch.dict(os.environ, variables, clear=True):
                environment = saved.utf8_client_environment()
                self.assertEqual(environment.get("LC_ALL"), "C.UTF-8" if forced else variables.get("LC_ALL"))
                self.assertEqual({key: value for key, value in environment.items() if key != "LC_ALL"},
                                 {key: value for key, value in variables.items() if key != "LC_ALL"})


class LayoutShapeTests(unittest.TestCase):
    def test_ids_focus_and_checksum_are_not_part_of_a_layout(self):
        refocused = SPLIT.replace('"a":true,"i":0,"I":"%1"', '"l":0,"i":0,"I":"%41"').replace(
            '"i":1,"I":"%2"', '"a":true,"i":1,"I":"%42"')
        self.assertEqual(saved.layout_shape(SPLIT), saved.layout_shape(refocused))
        self.assertNotEqual(saved.layout_shape(SPLIT), saved.layout_shape(SPLIT.replace('"w":50', '"w":40')))
        self.assertNotEqual(saved.layout_shape(SPLIT), saved.layout_shape(SPLIT.replace('"t":"h"', '"t":"v"')))
        older = "b25d,100x30,0,0{50x30,0,0,0,49x30,51,0[49x15,51,0,1,49x14,51,16,7]}"
        renumbered = "0f3a,100x30,0,0{50x30,0,0,12,49x30,51,0[49x15,51,0,30,49x14,51,16,31]}"
        self.assertEqual(saved.layout_shape(older), saved.layout_shape(renumbered))
        self.assertEqual(saved.layout_shape("c1dd,80x24,0,0,2"), saved.layout_shape("9f01,80x24,0,0,15"))
        self.assertNotEqual(saved.layout_shape(older), saved.layout_shape(older.replace("49x15", "49x16")))
        self.assertNotEqual(saved.layout_shape(older), saved.layout_shape(older.replace("[", "{").replace("]", "}")))
        self.assertEqual(saved.layout_shape("something else"), "something else")


class Stepping(datetime):
    """datetime for saved.py: each save is stamped a second after the one before, so the history has one order."""

    moment = 0

    @classmethod
    def now(cls, tz=None):
        cls.moment += 1
        return datetime.fromtimestamp(cls.moment, tz)


class SaveWindowsTests(unittest.TestCase):
    def setUp(self):
        Stepping.moment = int(time.time())
        clock = patch.object(saved, "datetime", Stepping)
        clock.start()
        self.addCleanup(clock.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.path = self.home / "state" / "cat-herdr" / "saved-chats.json"
        env = patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")})
        env.start()
        self.addCleanup(env.stop)

    def tmux(self, panes=(), **options):
        tmux = ScriptedTmux(panes, **options)
        patcher = patch.object(subprocess, "run", side_effect=tmux.run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return tmux

    def row(self, name, ident, pane="%2", provider="codex", server=SERVER):
        key = f"tmux:{SOCKET}:{server}:{pane}:4000"
        tmux = dict(key=key, pane=pane, session=name, source=provider, cwd="/srv/app")
        return dict(key=key, name=name, status="idle", tmux=tmux), {key: dict(source=provider, harness_session_id=ident)}

    def snapshot(self, *args, **options):
        row, records = self.row(*args, **options)
        return [row], records

    def file(self):
        return json.loads(self.path.read_text())

    def seed(self, chats, server="elsewhere:9"):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = dict(version=1, saved_at="2026-12-01T08:00:00Z", tmux_server=server, chats=chats, not_saved=[])
        self.path.write_text(json.dumps(data))
        return self.path.read_bytes()

    def unchanged(self, before):
        return (self.path.read_bytes(), saved.history_entries()) == (before, [])

    def command(self, rows=(), records=None):
        pane = SimpleNamespace(session_snapshot=lambda cctop: (list(rows), records or {}, ""),
                               dashboard_settings=lambda: SimpleNamespace(cctop=True))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = saved.command([], pane)
        return code, out.getvalue(), err.getvalue()

    def unnamed_chat(self, pid=4000):
        """A Codex chat whose feed gives no session id: only its chat mark or its open session file can name it."""
        row, records = self.row("worker", A)
        key = row["key"].rsplit(":", 1)[0] + f":{pid}"
        row["key"] = row["tmux"]["key"] = key
        row["tmux"]["pid"] = pid
        return [row], {key: dict(source="codex")}

    def open_rollout(self, ident, pid=4000):
        """Answer lsof with the session file of this id held open by the pid, or with nothing; return the calls made."""
        sessions = self.home / ".codex" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        calls, answer = [], ""
        if ident:
            rollout = sessions / f"rollout-2026-12-11T10-00-00-{ident}.jsonl"
            rollout.write_text(json.dumps(dict(payload=dict(cwd="/srv/app"))) + "\n")
            answer = f"p{pid}\nn{rollout}\n"
        for patcher in (patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}),
                        patch.object(saved, "output", side_effect=lambda *argv: calls.append(list(argv)) or answer)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls

    def assert_exit_asks_nothing(self, autosave, tmux, lsof):
        asked = len(tmux.calls), len(lsof)
        self.assertEqual(autosave.save(), (True, ""))
        self.assertEqual((len(tmux.calls), len(lsof)), asked)

    def test_a_manual_save_joins_each_chat_to_its_pane_and_leaves_the_chat_as_it_was(self):
        row, records = self.row("worker", A)
        self.tmux(launchers={"%2": "clf"})
        _, plain, _ = saved.save_chats([row], records)
        self.assertNotIn("windows", self.file())
        self.tmux([*split_window(), notes_window()], launchers={"%2": "clf"})
        _, chats, _ = saved.save_chats([row], records)
        data = self.file()
        self.assertEqual(chats, plain)
        self.assertEqual(data["chats"][0]["launcher"], "clf")
        self.assertEqual(list(data), ["version", "saved_at", "tmux_server", "chats", "not_saved", "windows"])
        self.assertEqual(data["windows"], [
            dict(session="notes", window="", layout=SINGLE, panes=[dict(folder="/srv/notes", command="vim")]),
            dict(session="work", window="build it", layout=SPLIT, panes=[
                dict(folder="/srv/red fox", command="zsh"),
                dict(folder="/srv/app", command="codex", chat=f"codex:{A}")])])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        newest_path, newest = saved.history_entries()[0]
        self.assertEqual((newest["windows"], newest["kind"]), (data["windows"], "manual"))
        self.assertEqual(newest_path.stat().st_mode & 0o777, 0o600)

    def test_an_inventory_of_another_server_is_left_out_and_maps_no_chat(self):
        row, records = self.row("worker", A, server="78")
        self.tmux([*split_window(), notes_window()])
        _, chats, _ = saved.save_chats([row], records)
        self.assertEqual([chat["session_id"] for chat in chats], [A])
        self.assertNotIn("windows", self.file())
        autosave = saved.DashboardAutosave()
        autosave.remember(*self.snapshot("worker", A))
        autosave.refresh()
        self.assertEqual(self.file()["windows"][1]["panes"][1]["chat"], f"codex:{A}")
        # The server was replaced and its pane ids start again: %2 is now another chat's pane.
        moved, recycled = self.row("worker", A, pane="%9", server="78"), self.row("other", B, pane="%2", server="78")
        autosave.remember([moved[0], recycled[0]], {**moved[1], **recycled[1]})
        # The windows of the new server were never read, so the save at exit holds chats only.
        self.assertEqual(autosave.save(), (True, ""))
        self.assertEqual(sorted(chat["session_id"] for chat in self.file()["chats"]), [A, B])
        self.assertNotIn("windows", self.file())

    def test_a_chat_without_a_known_server_is_saved_beside_the_windows_and_joined_to_none(self):
        row, records = self.row("worker", A)
        del row["tmux"]["key"]
        self.tmux([*split_window()])
        saved.save_chats([row], {row["key"]: records[row["key"]]})
        data = self.file()
        self.assertEqual((len(data["chats"]), data["tmux_server"]), (1, ""))
        self.assertFalse(any("chat" in pane for window in data["windows"] for pane in window["panes"]))

    def test_a_manual_save_of_shells_only_succeeds_with_no_chats(self):
        self.seed([dict(provider="claude", session_id=B, tmux_session="old", folder="/srv", name="old")])
        self.tmux([*split_window(), notes_window()])
        code, out, err = self.command()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"Saved 0 chats and 2 windows to {self.path}\n")
        data = self.file()
        self.assertEqual((data["chats"], data["tmux_server"], len(data["windows"])), ([], f"{SOCKET}:{SERVER}", 2))
        self.assertEqual([entry["kind"] for _, entry in saved.history_entries()], ["manual"])

    def test_a_manual_save_of_agents_it_cannot_save_still_saves_the_windows(self):
        self.tmux([*split_window(), notes_window()])
        row, records = self.row("notes", A, provider="pi")
        code, out, err = self.command([row], records)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), ["not saved pi notes \u00b7 provider not covered",
                                            f"Saved 0 chats and 2 windows to {self.path}"])
        data = self.file()
        self.assertEqual((data["chats"], len(data["not_saved"]), len(data["windows"])), ([], 1, 2))

    def test_a_due_automatic_save_reads_the_windows_for_a_chat_whose_id_is_found_while_saving(self):
        tmux = self.tmux([*split_window(), notes_window()])
        rows, records = self.unnamed_chat()
        lsof = self.open_rollout(A)
        autosave = saved.DashboardAutosave()
        autosave.remember(rows, records)
        self.assertEqual(autosave.refresh()[1], "")
        self.assertEqual(self.file()["windows"][1]["panes"][1]["chat"], f"codex:{A}")
        self.assertEqual((len(tmux.inventories()), len(lsof)), (1, 1))
        self.assert_exit_asks_nothing(autosave, tmux, lsof)
        self.assertEqual(([chat["session_id"] for chat in self.file()["chats"]], len(self.file()["windows"])), ([A], 2))

    def test_a_save_at_exit_keeps_a_chat_whose_id_a_manual_save_found(self):
        tmux = self.tmux([*split_window(), notes_window()])
        rows, records = self.unnamed_chat()
        lsof = self.open_rollout(A)
        autosave = saved.DashboardAutosave()
        autosave.remember(rows, records)
        self.assertEqual(autosave.manual_save(rows, records), "Saved 1 chat \u00b7 2 windows")
        self.assert_exit_asks_nothing(autosave, tmux, lsof)
        self.assertEqual(self.file()["windows"][1]["panes"][1]["chat"], f"codex:{A}")

    def test_a_save_at_exit_reads_no_chat_mark_and_keeps_a_chat_found_by_one(self):
        self.seed([], server=f"{SOCKET}:{SERVER}")
        tmux = self.tmux([*split_window(), notes_window()], marks={"%2": f"codex:{A}"})
        rows, records = self.unnamed_chat()
        lsof = self.open_rollout(None)
        autosave = saved.DashboardAutosave()
        autosave.remember(rows, records)
        self.assertEqual(autosave.refresh()[1], "")
        self.assertEqual([chat["session_id"] for chat in self.file()["chats"]], [A])
        tmux.marks = {}
        self.assert_exit_asks_nothing(autosave, tmux, lsof)
        self.assertEqual([chat["session_id"] for chat in self.file()["chats"]], [A])

    def test_a_remembered_chat_id_is_not_given_to_another_process_in_the_same_pane(self):
        tmux = self.tmux([*split_window(), notes_window()])
        rows, records = self.unnamed_chat()
        lsof = self.open_rollout(A)
        autosave = saved.DashboardAutosave()
        autosave.remember(rows, records)
        self.assertEqual(autosave.refresh()[1], "")
        before = self.path.read_bytes()
        recycled, recycled_records = self.unnamed_chat(pid=4001)
        autosave.remember(recycled, recycled_records)
        calls = len(tmux.calls)
        self.assertEqual(autosave.save(), (False, ""))
        self.assertEqual((len(tmux.calls), len(lsof)), (calls, 1))
        # The chat saved from this tmux session may be the one whose id is not known, so the save stays.
        self.assertEqual(self.path.read_bytes(), before)
        # Only a key that names the server, the pane and its process holds an id; the row's own key is not used.
        self.assertEqual(list(autosave.found_ids), [rows[0]["tmux"]["key"]])
        recycled[0]["key"] = rows[0]["key"]
        self.assertEqual(autosave.save(), (False, ""))
        thin, thin_records = self.unnamed_chat()
        thin[0]["key"] = thin[0]["tmux"]["key"] = "feed-session"
        autosave.remember(thin, {"feed-session": dict(source="codex")})
        autosave.found_ids["feed-session"] = ("codex", B, "/srv/app")
        self.assertEqual(autosave.save(), (False, ""))
        self.assertEqual((self.path.read_bytes(), len(tmux.calls), len(lsof)), (before, calls, 1))

    def test_a_save_at_exit_leaves_out_an_unknown_chat_that_no_saved_chat_could_be(self):
        tmux = self.tmux([*split_window(), notes_window()])
        known, records = self.row("known", B, pane="%1")
        unknown, unknown_records = self.unnamed_chat()
        lsof = self.open_rollout(A)
        autosave = saved.DashboardAutosave()
        autosave.remember([known], records)
        self.assertEqual(autosave.refresh()[1], "")
        autosave.remember([known, *unknown], {**records, **unknown_records})
        self.assert_exit_asks_nothing(autosave, tmux, lsof)
        data = self.file()
        self.assertEqual([chat["session_id"] for chat in data["chats"]], [B])
        self.assertEqual([chat["reason"] for chat in data["not_saved"]], ["no session id"])

    def test_a_manual_save_without_an_inventory_keeps_the_chat_only_behaviour(self):
        before = self.seed([dict(provider="claude", session_id=B, tmux_session="old", folder="/srv", name="old")])
        for name, tmux in (("tmux fails", dict(code=1)), ("no window is whole", dict(panes=[notes_window(folder="")]))):
            with self.subTest(name):
                self.tmux(**tmux)
                code, out, err = self.command()
                self.assertEqual((code, out, err), (1, "", "No chats to save\n"))
                self.assertTrue(self.unchanged(before))
        self.tmux(code=1)
        row, records = self.row("worker", A)
        code, out, _ = self.command([row], records)
        self.assertEqual((code, out.splitlines()[-1]), (0, f"Saved 1 chat to {self.path}"))
        self.assertEqual(list(self.file()), ["version", "saved_at", "tmux_server", "chats", "not_saved"])

    def test_an_automatic_save_without_a_chat_writes_nothing(self):
        before = self.seed([dict(provider="claude", session_id=B, tmux_session="old", folder="/srv", name="old")])
        tmux = self.tmux([*split_window(), notes_window()])
        row, records = self.row("worker", A)
        records[row["key"]].pop("harness_session_id")
        autosave = saved.DashboardAutosave()
        for rows, kept in (([], {}), ([row], records)):
            autosave.last_attempt = None
            autosave.remember(rows, kept)
            self.assertEqual(autosave.refresh()[1], "")
            self.assertTrue(self.unchanged(before))
        # With no chat id on a known server the dashboard does not ask tmux for its windows.
        self.assertEqual(tmux.inventories(), [])
        inventory = saved.read_inventory()
        self.assertEqual(len(inventory["windows"]), 2)
        self.assertEqual(saved.save_chats([], {}, automatic_plan=dict(inventory=inventory))[1], [])
        self.assertTrue(self.unchanged(before))

    def test_an_automatic_save_replaces_the_save_of_another_server_and_keeps_it_in_the_history(self):
        before = self.seed([dict(provider="claude", session_id=B, tmux_session="old", folder=str(self.home), name="old")])
        self.tmux([*split_window(), notes_window()])
        autosave = saved.DashboardAutosave()
        autosave.remember(*self.snapshot("worker", A))
        self.assertEqual(autosave.refresh()[1], "")
        self.assertEqual([chat["session_id"] for chat in self.file()["chats"]], [A])
        self.assertEqual([entry for _, entry in saved.history_entries()][1], dict(json.loads(before), kind="automatic"))

    def test_automatic_history_keeps_one_entry_until_what_lasts_changes(self):
        tmux = self.tmux([*split_window(), notes_window()])
        row, records = self.row("worker", A)
        autosave = saved.DashboardAutosave()

        def save(panes, rows=(row,), kept=records):
            tmux.panes = list(panes)
            autosave.last_attempt = None
            autosave.remember(list(rows), kept)
            self.assertEqual(autosave.refresh()[1], "")
            return len(saved.history_entries())

        self.assertEqual(save([*split_window(), notes_window()]), 1)
        refocused = SPLIT.replace('"a":true,"i":0', '"l":0,"i":0').replace('"i":1,"I"', '"a":true,"i":1,"I"')
        same = split_window(left=dict(layout=refocused, window_id="@9"), right=dict(layout=refocused, window_id="@9"))
        self.assertEqual(save([*same, notes_window(session_id="$8", window_id="@8", index=3)]), 1)
        self.assertEqual(self.file()["windows"][1]["layout"], refocused)
        count = 1
        moved, moved_records = self.row("worker", A, pane="%1")
        for name, panes, rows, kept in (
            ("a window renamed", [*split_window(), notes_window(window="renamed")], [row], records),
            ("a folder", [*split_window(left=dict(folder="/srv/elsewhere")), notes_window(window="renamed")], [row], records),
            ("a command", [*split_window(left=dict(command="vim")), notes_window(window="renamed")], [row], records),
            ("a resize", [*split_window(left=dict(layout=SPLIT.replace('"w":50', '"w":40')),
                                        right=dict(layout=SPLIT.replace('"w":50', '"w":40'))),
                          notes_window(window="renamed")], [row], records),
            ("a window closed", split_window(), [row], records),
            ("a chat in another pane", split_window(), [moved], moved_records),
        ):
            with self.subTest(name):
                count += 1
                self.assertEqual(save(panes, rows, kept), count)
                self.assertEqual(save(panes, rows, kept), count)
        self.assertEqual({entry["kind"] for _, entry in saved.history_entries()}, {"automatic"})

    def test_saves_made_in_one_second_keep_their_order_in_the_history(self):
        tmux = self.tmux([*split_window(), notes_window()])
        rows, records = self.snapshot("worker", A)
        autosave = saved.DashboardAutosave()
        autosave.remember(rows, records)
        with patch.object(Stepping, "now", classmethod(lambda cls, tz=None: datetime.fromtimestamp(1800000000, tz))):
            self.assertEqual(autosave.refresh()[1], "")
            tmux.panes = [*split_window(), notes_window(window="renamed")]
            self.assertEqual(autosave.manual_save(rows, records), "Saved 1 chat \u00b7 2 windows")
            for name, save in (("at exit", autosave.save), ("when due", lambda: autosave.save(read_windows=True))):
                with self.subTest(name):
                    self.assertEqual(save(), (True, ""))
                    self.assertEqual([entry["kind"] for _, entry in saved.history_entries()], ["manual", "automatic"])
            for _ in range(9):
                saved.write_history(self.file(), "manual")
            tmux.panes = [*split_window(), notes_window()]
            self.assertEqual(autosave.save(read_windows=True), (True, ""))
            self.assertEqual(autosave.save(read_windows=True), (True, ""))
            stem = "2027-01-15T08-00-00Z"
            names = [path.name for path, _ in saved.history_entries()]
            self.assertEqual(names, [f"{stem}-{number}.json" for number in range(12, 1, -1)] + [f"{stem}.json"])
            self.assertEqual(saved.history_entries()[0][1]["kind"], "automatic")
            # A name freed below the newest is not taken again, so a later save never sorts as an earlier one.
            (saved.history_dir() / f"{stem}-5.json").unlink()
            saved.write_history(self.file(), "manual")
            self.assertEqual(saved.history_entries()[0][0].name, f"{stem}-13.json")
            self.assertEqual(saved.saved_time(saved.history_entries()[0][1]).timestamp(), 1800000000)

    def test_a_save_at_exit_reuses_the_windows_read_at_the_last_due_refresh(self):
        tmux = self.tmux([*split_window(), notes_window()])
        autosave = saved.DashboardAutosave()
        autosave.remember(*self.snapshot("worker", A))
        autosave.refresh()
        self.assertEqual(len(tmux.inventories()), 1)
        autosave.refresh()
        autosave.refresh_when_due()
        self.assertEqual(len(tmux.inventories()), 1)
        first, second = self.row("worker", A), self.row("second", B, pane="%3")
        autosave.remember([first[0], second[0]], {**first[1], **second[1]})
        asked = len(tmux.calls)
        tmux.panes = []
        self.assertEqual(autosave.save(), (True, ""))
        self.assertEqual(len(tmux.calls), asked)
        chats = [pane.get("chat") for window in self.file()["windows"] for pane in window["panes"]]
        self.assertEqual(chats, [f"codex:{B}", None, f"codex:{A}"])

    def test_the_saved_chats_page_reports_the_windows_and_keeps_them_for_the_exit(self):
        tmux = self.tmux([*split_window(), notes_window()])
        autosave = saved.DashboardAutosave()
        self.assertEqual(autosave.manual_save(*self.snapshot("worker", A)), "Saved 1 chat · 2 windows")
        self.assertEqual(autosave.manual_save([], {}), "Saved 0 chats · 2 windows")
        tmux.panes = [notes_window()]
        self.assertEqual(autosave.manual_save([], {}), "Saved 0 chats · 1 window")
        autosave.remember(*self.snapshot("worker", A))
        asked = len(tmux.calls)
        self.assertEqual(autosave.save(), (True, ""))
        self.assertEqual((len(tmux.calls), len(self.file()["windows"])), (asked, 1))
        tmux.code = 1
        self.assertEqual(autosave.manual_save([], {}), "No chats to save")
        self.assertEqual(autosave.manual_save(*self.snapshot("worker", A)), "Saved 1 chat")


def load_root_launcher(name):
    loader = importlib.machinery.SourceFileLoader("root_launcher_" + name.replace("-", "_"), str(ROOT / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class LauncherParityTests(unittest.TestCase):
    """cat-herdr save through the package entry and both checkout launchers, on a tmux server of the test's own."""

    def setUp(self):
        self.real = shutil.which("tmux")
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.socket = self.home / "socket"
        (self.home / "bin").mkdir()
        wrapper = self.home / "bin" / "tmux"
        wrapper.write_text(f'#!/bin/sh\nexec "{self.real}" -f /dev/null -S "{self.socket}" "$@"\n')
        wrapper.chmod(0o700)
        self.folders = {name: self.home / name for name in ("red fox é", "plain", "tab\tdir")}
        for folder in self.folders.values():
            folder.mkdir()
        env = patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"), "XDG_CONFIG_HOME": str(self.home / "config"),
            "PATH": f"{self.home / 'bin'}:/usr/bin:/bin", "SHELL": "/bin/sh", "LC_ALL": "C"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(lambda: subprocess.run([self.real, "-S", str(self.socket), "kill-server"], capture_output=True))
        self.path = self.home / "state" / "cat-herdr" / "saved-chats.json"
        entries = (("cat_herdr.cli", "cat_herdr.cli", "cat_herdr.als_pane"), ("root cat-herdr", "cat-herdr", "als_pane"),
                   ("root als", "als", "als_pane"))
        self.entries = [(name, importlib.import_module(entry) if "." in entry else load_root_launcher(entry),
                         importlib.import_module(pane)) for name, entry, pane in entries]

    def tm(self, *words):
        return subprocess.run(["tmux", *words], capture_output=True, text=True, check=True, timeout=10).stdout.strip()

    def start(self):
        self.tm("new-session", "-d", "-s", "work", "-n", "build it", "-x", "100", "-y", "30", "-c", str(self.folders["red fox é"]))
        chat = self.tm("split-window", "-h", "-d", "-P", "-F", "#{pane_id}", "-t", "=work:", "-c", str(self.folders["plain"]))
        self.tm("new-session", "-d", "-s", "odd", "-c", str(self.folders["tab\tdir"]))
        time.sleep(.4)
        key = "tmux:" + self.tm("display-message", "-p", "-t", chat, "#{socket_path}:#{pid}:#{pane_id}:#{pane_pid}")
        row = dict(key=key, name="worker", status="idle", tmux=dict(key=key, pane=chat, session="work", source="codex",
                                                                    cwd=str(self.folders["plain"])))
        return row, {key: dict(source="codex", harness_session_id=A)}, chat

    def save(self, entry, pane, rows, records):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["cat-herdr", "save"]), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                patch.object(pane, "session_snapshot", side_effect=lambda *a, **k: (list(rows), dict(records), "")):
            try:
                code = entry.main()
            except SystemExit as stop:
                code = stop.code
        return code or 0, out.getvalue(), err.getvalue()

    def test_every_entry_point_saves_the_same_windows_and_drops_the_one_it_cannot_read(self):
        row, records, chat = self.start()
        layout = self.tm("display-message", "-p", "-t", chat, "#{window_layout}")
        shell = self.tm("display-message", "-p", "-t", chat, "#{pane_current_command}")
        want = [dict(session="work", window="build it", layout=layout, panes=[
            dict(folder=str(self.folders["red fox é"]), command=shell),
            dict(folder=str(self.folders["plain"]), command=shell, chat=f"codex:{A}")])]
        self.assertTrue(shell and "/" not in shell)
        for name, entry, pane in self.entries:
            with self.subTest(name):
                self.path.unlink(missing_ok=True)
                code, out, err = self.save(entry, pane, [row], records)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(out.splitlines()[-1], f"Saved 1 chat and 1 window to {self.path}")
                data = json.loads(self.path.read_text())
                self.assertEqual(data["windows"], want)
                self.assertEqual(data["tmux_server"], row["key"].split(":", 1)[1].rsplit(":", 2)[0])
                self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
                code, out, err = self.save(entry, pane, [], {})
                self.assertEqual((code, err, out), (0, "", f"Saved 0 chats and 1 window to {self.path}\n"))
                data = json.loads(self.path.read_text())
                self.assertEqual(data["chats"], [])
                self.assertEqual([[pane.get("chat") for pane in window["panes"]] for window in data["windows"]], [[None, None]])

    def test_every_entry_point_fails_as_before_when_no_server_answers(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(dict(version=1, saved_at="2026-12-01T08:00:00Z", tmux_server="elsewhere:9", chats=[
            dict(provider="claude", session_id=B, tmux_session="old", folder=str(self.home), name="old")], not_saved=[])))
        before = self.path.read_bytes()
        for name, entry, pane in self.entries:
            with self.subTest(name):
                code, out, err = self.save(entry, pane, [], {})
                self.assertEqual((code, out), (1, ""))
                self.assertIn("No chats to save", err)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse((self.path.parent / "saves").exists())
        self.assertFalse(self.socket.exists())


if __name__ == "__main__":
    unittest.main()

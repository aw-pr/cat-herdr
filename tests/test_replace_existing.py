import contextlib
import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.cat_herdr import als_pane, saved

ONE = json.dumps(dict(V=2, L=dict(t="p", I="%25", i=0, x=0, y=0, w=80, h=24)))
OUTSIDE = "/dev/ttys900"
WIDE = "\u4ed5\u4e8b"
DOT = " \u00b7 "


class FakeTmux:
    """tmux and ps in memory, behind saved.layout_tmux, saved.run_tmux, saved.output and saved.build_layout.

    `before` holds, for a verb, what happens just before its next calls, one entry a call: that is how a
    test lets something change in the middle of a replace. `broken` holds verbs that fail, or verb#2 for
    the second call only. `table` is the process table, None when ps cannot be read.
    """

    def __init__(self):
        self.sessions, self.clients, self.table, self.log = [], [], [], []
        self.before, self.broken, self.next = {}, set(), 50

    def session(self, name, *numbers, window="main"):
        ident, self.next = f"${self.next}", self.next + 1
        panes = [dict(id=f"%{number}", tty=f"/dev/ttysf{number}", pid=1000 + number, options={}) for number in numbers]
        self.sessions.append(dict(id=ident, name=name, windows=[dict(id=f"@{numbers[0]}", index=0, name=window, panes=panes)]))
        for number in numbers if self.table is not None else ():
            self.table.append((1000 + number, 1000 + number, 1000 + number, f"ttysf{number}", "zsh", 1))
        return ident

    def run(self, number, command):
        """Start a program from the shell of a pane, in front of it."""
        self.table = [row for row in self.table if row[3] != f"ttysf{number}"]
        self.table += [(1000 + number, 1000 + number, 4000 + number, f"ttysf{number}", "zsh", 1),
                       (4000 + number, 4000 + number, 4000 + number, f"ttysf{number}", command, 1000 + number)]

    def attach(self, terminal, session, pid=0):
        self.clients.append(dict(tty=terminal, pid=pid, session=session))

    def names(self):
        return {session["name"]: session["id"] for session in self.sessions}

    def shown(self):
        return {client["tty"]: client["session"] for client in self.clients}

    def verbs(self, *wanted):
        return [(words[0], words[words.index("-t") + 1] if "-t" in words else "") for words in self.log
                if words[0] in wanted]

    def find(self, target):
        target = target.removeprefix("=")
        found = [session for session in self.sessions if target in (session["id"], session["name"])]
        if not found:
            raise saved.LayoutError(f"can't find session: {target}")
        return found[0]

    def lines(self, verb, flags):
        owner = {session["id"]: session for session in self.sessions}
        if verb == "list-sessions":
            return [dict(session_id=session["id"], session_name=session["name"]) for session in self.sessions]
        if verb == "list-panes":
            return [dict(pane["options"], socket_path="/tmp/fake-socket", pid="4242", session_id=session["id"],
                         session_name=session["name"], window_id=window["id"], window_index=window["index"],
                         window_name=window["name"], pane_id=pane["id"], pane_tty=pane["tty"], pane_pid=pane["pid"],
                         pane_dead=0)
                    for session in self.sessions for window in session["windows"] for pane in window["panes"]]
        only = self.find(flags["-t"])["id"] if "-t" in flags else None
        return [dict(client_tty=client["tty"], client_name=client["tty"], client_pid=client["pid"],
                     session_id=client["session"], client_session=owner[client["session"]]["name"])
                for client in self.clients if client["session"] in owner and only in (None, client["session"])]

    def tmux(self, *words, allow_absent=False):
        verb = words[0]
        self.log.append(words)
        waiting = self.before.get(verb)
        if waiting:
            event = waiting.pop(0)
            if event:
                event()
        count = sum(logged[0] == verb for logged in self.log)
        if verb in self.broken or f"{verb}#{count}" in self.broken:
            raise saved.LayoutError(f"tmux {verb} failed: tmux could not do that")
        flags = {word: words[at + 1] for at, word in enumerate(words[:-1]) if word in ("-t", "-c", "-F")}
        if verb == "display-message":
            return words[-1].replace("#{socket_path}", "/tmp/fake-socket").replace("#{pid}", "4242")
        if verb.startswith("list-"):
            return "\n".join(re.sub(r"#\{([^{}]*)\}", lambda hit: str(line.get(hit[1], "")), flags["-F"])
                             for line in self.lines(verb, flags))
        session = self.find(flags["-t"])
        if verb == "rename-session":
            if any(other["name"] == words[-1] for other in self.sessions):
                raise saved.LayoutError(f"tmux {verb} failed: duplicate session: {words[-1]}")
            session["name"] = words[-1]
        elif verb == "switch-client":
            client = next(client for client in self.clients if client["tty"] == flags["-c"])
            client["session"] = session["id"]
        elif verb == "kill-session":
            self.sessions.remove(session)
            self.clients = [client for client in self.clients if client["session"] != session["id"]]
        return ""

    def run_tmux(self, *words, **options):
        try:
            return SimpleNamespace(returncode=0, stdout=self.tmux(*words) + "\n", stderr="")
        except saved.LayoutError as error:
            return SimpleNamespace(returncode=1, stdout="", stderr=str(error))

    def ps(self, *words, **options):
        if words[:2] != ("ps", "-axo") or self.table is None:
            return ""
        return "".join(f"{pid:>5} {group:>5} {front:>5} {tty:<8} {command:<{len(saved.PS_COLUMNS)}} {parent:>5} {command} x\n"
                       for pid, group, front, tty, command, parent in self.table)

    def build(self, name, windows, created=None):
        """Stands in for build_layout: the session, a shell in each pane, and a client where a pane attaches."""
        self.log.append(("build", name))
        if any(session["name"] == name for session in self.sessions):
            raise saved.LayoutError(f"tmux new-session failed: duplicate session: {name}")
        first, built = self.next, []
        ident = self.session(name, *range(first, first + sum(len(window.panes) for window in windows)))
        self.next = first + 20
        if created is not None:
            created.append(ident)
        made = self.sessions[-1]
        every = made["windows"][0]["panes"]
        made["windows"] = []
        for index, window in enumerate(windows):
            panes, every = every[:len(window.panes)], every[len(window.panes):]
            made["windows"].append(dict(id="@" + panes[0]["id"][1:], index=index, name=window.name, panes=panes))
            built.append([pane["id"] for pane in panes])
            for pane, live in zip(window.panes, panes):
                if pane.attaches:
                    self.attach(live["tty"], self.find(pane.shows)["id"])
        for event in self.before.pop("build", ()):
            event()
        if "build" in self.broken:
            raise saved.LayoutError("tmux split-window failed: tmux could not do that")
        return built


class Fixture(unittest.TestCase):
    """desk is in tmux with an idle shell, and a terminal outside tmux shows it. The save holds desk and late."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"), XDG_STATE_HOME=str(self.home / "state"),
            CODEX_HOME=str(self.home / "codex"), PATH=str(self.home / "bin"), SHELL="/bin/sh", TERM="xterm-256color"),
            clear=True))
        self.tmux = FakeTmux()
        for name, fake in (("layout_tmux", self.tmux.tmux), ("run_tmux", self.tmux.run_tmux), ("output", self.tmux.ps),
                           ("build_layout", self.tmux.build)):
            self.enterContext(patch.object(saved, name, fake))
        self.enterContext(patch.object(saved, "pane_marks", return_value={}))
        self.old = self.tmux.session("desk", 2, window="old")
        self.tmux.attach(OUTSIDE, self.old)
        self.data = dict(version=1, saved_at="2026-12-01T12:00:00Z", kind="manual", tmux_server="elsewhere:9",
                         chats=[], not_saved=[], windows=[self.window("desk"), self.window("late")])
        self.pane = Mock()
        self.pane.session_snapshot.return_value = ([], {}, [])

    def window(self, session, *panes, name="main"):
        return dict(session=session, window=name, layout=ONE,
                    panes=[dict(dict(folder=str(self.home), command="zsh"), **pane) for pane in panes or ({},)])

    def command(self, *args, typed=None):
        """(exit code, what it printed) of cat-herdr restore; `typed` is what a terminal would answer."""
        saved.write_save(saved.save_path(), self.data)
        self.out = io.StringIO()
        asking = [patch.object(saved, "on_terminal", return_value=typed is not None),
                  patch.object(saved.sys, "stdin", io.StringIO(typed or ""))]
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out), asking[0], asking[1]:
            code = saved.restore_command(list(args), self.pane)
        return code, self.out.getvalue()

    def assert_untouched(self):
        self.assertEqual(self.tmux.names(), {"desk": self.old})
        self.assertEqual(self.tmux.shown(), {OUTSIDE: self.old})
        self.assertEqual([window["name"] for window in self.tmux.sessions[0]["windows"]], ["old"])

    def assert_replaced(self):
        names = self.tmux.names()
        self.assertNotIn(self.old, names.values())
        self.assertNotIn(names["desk"], (None, self.old))
        self.assertFalse([name for name in names if name.startswith("desk-")], names)
        self.assertEqual(set(self.tmux.shown().values()), {names["desk"]})


class ReplaceTests(Fixture):
    def test_a_replace_builds_first_then_moves_every_client_and_closes_the_old_session_by_its_id(self):
        self.tmux.attach("/dev/ttys901", self.old)
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual((code, out), (0, "Restored 1 window in session desk, replacing the old one\n"))
        self.assert_replaced()
        steps = [verb for verb, _ in self.tmux.verbs("build", "rename-session", "switch-client", "kill-session")]
        self.assertEqual(steps, ["build", "rename-session", "rename-session", "switch-client", "switch-client", "kill-session"])
        self.assertEqual(self.tmux.verbs("kill-session"), [("kill-session", self.old)])

    def test_nothing_is_replaced_without_the_flag_or_an_answer(self):
        code, out = self.command("--layout", "desk")
        self.assertEqual(code, 1)
        self.assertIn("session desk already exists", out)
        self.assertIn("--if-exists replace or --if-exists rename", out)
        self.assert_untouched()
        code, out = self.command("--layout", "desk", "--if-exists", "leave")
        self.assertEqual(code, 1)
        self.assertNotIn("--if-exists", out)
        self.assert_untouched()
        self.assertEqual(self.command("--all")[0], 0)
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.assertEqual(self.tmux.verbs("rename-session", "switch-client", "kill-session"), [])

    def test_a_program_that_starts_while_the_new_session_is_built_stops_the_replace(self):
        self.tmux.before["build"] = [lambda: self.tmux.run(2, "vim")]
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        self.assertIn("session desk is now running vim", out)
        self.assertIn("session desk is as it was", out)
        self.assert_untouched()
        self.assertEqual(self.tmux.verbs("rename-session", "switch-client"), [])
        made = self.tmux.verbs("kill-session")
        self.assertEqual(len(made), 1)
        self.assertNotEqual(made[0][1], self.old)

    def test_an_old_session_closed_and_made_again_under_the_same_name_is_not_taken_for_it(self):
        def remake():
            self.tmux.sessions[:] = [session for session in self.tmux.sessions if session["id"] != self.old]
            self.tmux.clients.clear()
            self.again = self.tmux.session("desk", 3, window="theirs")

        self.tmux.before["build"] = [remake]
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        self.assertIn("session desk is no longer the one that was there", out)
        self.assertEqual(self.tmux.names(), {"desk": self.again})
        self.assertEqual(self.tmux.verbs("rename-session", "switch-client"), [])
        self.assertNotIn(("kill-session", self.again), self.tmux.verbs("kill-session"))

    def test_a_client_that_attaches_during_the_move_is_moved_before_the_old_session_is_closed(self):
        self.tmux.before["switch-client"] = [lambda: self.tmux.attach("/dev/ttys901", self.old)]
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 0, out)
        self.assert_replaced()
        self.assertEqual(set(self.tmux.shown()), {OUTSIDE, "/dev/ttys901"})
        self.assertEqual([verb for verb, _ in self.tmux.verbs("switch-client", "kill-session")],
                         ["switch-client", "switch-client", "kill-session"])

    def test_an_old_session_that_cannot_be_closed_stays_under_its_spare_name_and_exits_1(self):
        self.tmux.broken.add("kill-session")
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        names = self.tmux.names()
        aside = next(name for name, ident in names.items() if ident == self.old)
        self.assertRegex(aside, r"^desk-old-[0-9a-f]{6}$")
        self.assertEqual(out.splitlines()[0], "Restored 1 window in session desk, replacing the old one")
        self.assertIn(f"Session desk{DOT}old session not closed, it is now {aside}", out.splitlines()[1])
        self.assertEqual(self.tmux.shown(), {OUTSIDE: names["desk"]})

    def test_an_old_session_that_is_busy_at_the_last_look_is_kept(self):
        self.tmux.before["rename-session"] = [None, lambda: self.tmux.run(2, "vim")]
        code, out = self.command("--all", "--if-exists", "replace")
        self.assertEqual(code, 1)
        names = self.tmux.names()
        aside = next(name for name, ident in names.items() if ident == self.old)
        self.assertIn(f"Session desk{DOT}restored 1 window, replacing the old one{DOT}old session kept as {aside}"
                      f"{DOT}running vim", out.splitlines())
        self.assertEqual(out.splitlines()[-1], "Restored 2 sessions")
        self.assertEqual(self.tmux.verbs("kill-session"), [])
        self.assertEqual(self.tmux.shown(), {OUTSIDE: names["desk"]})

    def test_a_move_that_fails_is_undone_and_an_undoing_that_fails_keeps_both_sessions(self):
        self.tmux.attach("/dev/ttys901", self.old)
        self.tmux.broken.add("switch-client#2")
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        self.assertIn("session desk is as it was", out)
        self.assertEqual(self.tmux.names(), {"desk": self.old})
        self.assertEqual(set(self.tmux.shown().values()), {self.old})
        self.tmux.log.clear()
        self.tmux.broken = {"switch-client#2", "switch-client#3"}
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        names = self.tmux.names()
        aside = next(name for name, ident in names.items() if ident == self.old)
        self.assertIn(f"both sessions are kept: the old one as {aside}, the new one as desk", out)
        self.assertEqual(len(names), 2)
        self.assertEqual(self.tmux.verbs("kill-session"), [])
        self.assertEqual(len(self.tmux.shown()), 2)

    def test_an_interrupted_replace_is_undone_before_the_interrupt_goes_on(self):
        def interrupt():
            raise KeyboardInterrupt

        self.tmux.before["switch-client"] = [interrupt]
        with self.assertRaises(KeyboardInterrupt):
            self.command("--layout", "desk", "--if-exists", "replace")
        self.assert_untouched()

    def test_a_build_that_fails_leaves_nothing_new(self):
        self.tmux.broken.add("build")
        for args in (("--layout", "desk"), ("--all",)):
            with self.subTest(args=args):
                code, out = self.command(*args, "--if-exists", "replace")
                self.assertEqual(code, 1)
                self.assertIn("session desk is as it was", out)
                self.assertEqual(self.tmux.names(), {"desk": self.old})
                self.assertEqual(self.tmux.shown(), {OUTSIDE: self.old})

    def test_a_link_made_while_the_new_session_is_built_stops_a_replace_that_would_show_itself(self):
        self.tmux.session("notes", 5)
        self.data["windows"][0] = self.window("desk", dict(command="tmux", shows="notes"))
        self.tmux.before["build"] = [lambda: self.tmux.attach("/dev/ttysf5", self.old)]
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        self.assertIn("session desk would show itself", out)
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.assertEqual(self.tmux.verbs("rename-session", "switch-client"), [])

    def test_the_session_the_restore_runs_in_is_closed_last_after_the_summary(self):
        said = []
        self.tmux.before["kill-session"] = [lambda: said.append(self.out.getvalue())]
        with patch.dict(os.environ, dict(TMUX="/tmp/fake-socket,4242,0", TMUX_PANE="%2")):
            code, out = self.command("--all", "--if-exists", "replace")
        self.assertEqual(code, 0, out)
        self.assert_replaced()
        self.assertIn("late", self.tmux.names())
        self.assertEqual(said[0].splitlines()[-1], "Restored 2 sessions")
        self.assertEqual(self.tmux.log[-1][0], "kill-session")
        said.clear()
        self.tmux.before["kill-session"] = [lambda: said.append(self.out.getvalue())]
        self.again = self.tmux.names()["desk"]
        pane = self.tmux.find("desk")["windows"][0]["panes"][0]["id"]
        with patch.dict(os.environ, dict(TMUX="/tmp/fake-socket,4242,0", TMUX_PANE=pane)):
            code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 0, out)
        self.assertEqual(said[0].splitlines()[-1], "Restored 1 window in session desk, replacing the old one")
        self.assertEqual(self.tmux.log[-1], ("kill-session", "-t", self.again))

    def test_a_rename_takes_the_first_free_name_and_leaves_the_old_session(self):
        self.tmux.session("desk-2", 7)
        code, out = self.command("--layout", "desk", "--if-exists", "rename")
        self.assertEqual((code, out), (0, "Restored 1 window in detached session desk-3\n"))
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.assertEqual(self.tmux.shown(), {OUTSIDE: self.old})
        self.tmux.run(2, "vim")
        code, out = self.command("--all", "--if-exists", "rename")
        self.assertEqual(code, 0, out)
        self.assertIn(f"Session desk{DOT}exists{DOT}running vim", out.splitlines())
        self.assertEqual(self.command("--layout", "desk", "--if-exists", "rename")[0], 0)
        self.assertIn("desk-4", self.tmux.names())
        self.assertEqual(self.tmux.verbs("rename-session", "switch-client", "kill-session"), [])

    def test_a_dry_run_says_what_would_happen_and_changes_nothing(self):
        for flag, heading in (("replace", f"Session desk{DOT}replaces the one in tmux"),
                              ("rename", f"Session desk{DOT}restored as desk-2")):
            with self.subTest(flag=flag):
                code, out = self.command("--layout", "desk", "--if-exists", flag, "-n")
                self.assertEqual((code, out.splitlines()[0]), (0, heading))
                code, out = self.command("--all", "--if-exists", flag, "-n")
                self.assertEqual((code, out.splitlines()[:2]), (0, [heading, "  Window main (80x24)"]))
        code, out = self.command("--all", "-n")
        self.assertEqual(out.splitlines()[0], f"Session desk{DOT}exists{DOT}can be replaced or restored as desk-2")
        self.assertEqual(self.command("--all", "--if-exists", "leave", "-n")[1], out)
        self.assert_untouched()
        self.assertEqual(self.tmux.verbs("build"), [])


class BusyTests(Fixture):
    def test_a_process_table_that_cannot_be_read_makes_every_session_busy(self):
        self.tmux.table = None
        self.assertEqual(saved.existing_session("desk").busy, "something unknown")
        code, out = self.command("--layout", "desk", "--if-exists", "replace")
        self.assertEqual(code, 1)
        self.assertIn("session desk is running something unknown, so it is not replaced", out)
        code, out = self.command("--all", "--if-exists", "replace")
        self.assertEqual(code, 0, out)
        self.assertIn(f"Session desk{DOT}exists{DOT}running something unknown", out.splitlines())
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.assertEqual(self.tmux.shown(), {OUTSIDE: self.old})
        self.assertEqual(self.tmux.verbs("rename-session", "switch-client", "kill-session"), [])

    def test_a_pane_without_a_row_in_the_table_cannot_be_judged(self):
        self.tmux.table = [row for row in self.tmux.table if row[3] != "ttysf2"]
        self.assertEqual(saved.existing_session("desk").busy, "something unknown")
        self.tmux.table.append((1002, 1002, 7777, "ttysf2", "zsh", 1))
        self.assertEqual(saved.existing_session("desk").busy, "something unknown")

    def judge(self, *rows, mark="", clients=()):
        """What front_program makes of pane 2, whose first process is 1002, with these rows of ps."""
        self.tmux.table = [(pid, group, front, f"ttysf{number}", command, parent)
                           for pid, group, front, number, command, parent in rows]
        return saved.front_program("/dev/ttysf2", 1002, mark, list(clients), saved.read_processes())

    def test_what_is_in_front_of_a_pane_and_what_does_not_count(self):
        own = os.getpid()
        shell = (1002, 1002, 4002, 2, "/bin/zsh", 1)
        for name in ("sh", "-bash", "/bin/zsh", "fish", "-dash", "ksh", "tcsh", "/bin/csh"):
            self.assertEqual(self.judge((1002, 1002, 1002, 2, name, 1)), "", name)
        cases = {
            "an editor a shell started": ((shell, (4002, 4002, 4002, 2, "/usr/bin/vim", 1002)), {}, "vim"),
            "a script a shell runs": ((shell, (4002, 4002, 4002, 2, "bash", 1002)), {}, "bash"),
            "a chat": ((shell, (4002, 4002, 4002, 2, "/opt/claude/versions/2.1.0", 1002)), {}, "claude"),
            "an editor as the first process": (((1002, 1002, 1002, 2, "nvim", 1),), {}, "nvim"),
            "a shell that is not the first process": (((1002, 1002, 1002, 2, "nvim", 1), (4002, 1002, 1002, 2, "zsh", 1002)), {}, "nvim"),
            "a nested client and what waits for it": (((1002, 1002, 1002, 2, "python3", 1), (2002, 1002, 1002, 2, "tmux", 1002)),
                                                      dict(clients=[2002]), ""),
            "a tmux that is no client of this server": (((1002, 1002, 1002, 2, "python3", 1), (2002, 1002, 1002, 2, "tmux", 1002)),
                                                        {}, "python3"),
            "a client on another terminal": ((shell, (4002, 4002, 4002, 2, "tmux", 1002)), dict(clients=[9002]), "tmux"),
            "the dashboard and what it reads with": ((shell, (4002, 4002, 4002, 2, "python3", 1002), (5002, 4002, 4002, 2, "git", 4002),
                                                      (5003, 4002, 4002, 2, "lsof", 4002)), dict(mark="4002"), ""),
            "an editor the dashboard opened": ((shell, (4002, 4002, 4002, 2, "python3", 1002), (5002, 4002, 4002, 2, "vim", 4002)),
                                               dict(mark="4002"), "vim"),
            "a mark whose dashboard is on another terminal": ((shell, (4002, 4002, 4002, 9, "python3", 1), (5002, 5002, 4002, 2, "git", 4002),
                                                               (6002, 4002, 4002, 2, "top", 1002)), dict(mark="4002"), "top"),
            "a mark that names no process": ((shell, (4002, 4002, 4002, 2, "top", 1002)), dict(mark="77"), "top"),
            "a mark that is no number": ((shell, (4002, 4002, 4002, 2, "top", 1002)), dict(mark="4002; x"), "top"),
            "this restore, what started it and what it reads with": (
                (shell, (4002, 4002, 4002, 2, "sh", 1002), (own, 4002, 4002, 2, "python3", 4002), (5002, 4002, 4002, 2, "ps", own)), {}, ""),
            "a program beside this restore": ((shell, (own, own, own, 2, "python3", 1002), (5002, own, own, 2, "vim", own)), {}, "vim"),
            "a program in the background": (((1002, 1002, 1002, 2, "zsh", 1), (4002, 4002, 1002, 2, "sleep", 1002)), {}, ""),
        }
        for case, (rows, more, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.judge(*rows, **more), expected)

    def test_a_session_is_back_when_names_order_pane_counts_and_kinds_agree(self):
        self.tmux.sessions.clear()
        self.tmux.session("notes", 5)
        ident = self.tmux.session("work", 6, 7, 8, 9, window="main")
        live = self.tmux.find(ident)["windows"][0]["panes"]
        live[0]["options"][saved.MARK] = "claude:11111111-2222-4333-8444-555555555555"
        live[1]["options"][saved.DASHBOARD_MARK] = str(os.getpid())
        self.tmux.attach("/dev/ttysf8", self.tmux.find("notes")["id"])
        found = saved.existing_session("work")
        self.assertEqual(found.windows, (("main", ("chat", "dashboard", ("shows", "notes"), "")),))
        panes = [dict(chat="claude:other", dashboard=True), dict(dashboard=True, shows="notes"), dict(shows="notes"), {}]
        same = [self.window("work", *panes)]
        self.assertTrue(saved.is_back(found, same))
        self.assertFalse(saved.is_back(found, [self.window("work", *panes, name="other")]))
        self.assertFalse(saved.is_back(found, [self.window("work", *panes[:3])]))
        self.assertFalse(saved.is_back(found, [self.window("work", panes[0], panes[1], dict(shows="desk"), {})]))
        self.assertFalse(saved.is_back(found, [self.window("work", panes[0], dict(dashboard="yes"), panes[2], {})]))
        self.assertFalse(saved.is_back(found, same + [self.window("work", {}, name="more")]))
        self.assertFalse(saved.is_back(found, same[::-1] + [self.window("work", {}, name="more")][::-1]))

    def test_a_session_that_is_back_is_not_offered_and_a_dead_dashboard_mark_is_no_dashboard(self):
        self.tmux.find(self.old)["windows"][0]["name"] = "main"
        code, out = self.command("--all", "--if-exists", "replace")
        self.assertEqual((code, out.splitlines()[0]), (0, f"Session desk{DOT}exists"))
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.tmux.find(self.old)["windows"][0]["panes"][0]["options"][saved.DASHBOARD_MARK] = "0"
        self.assertEqual(saved.existing_session("desk").windows, (("main", ("",)),))


class OptionTests(Fixture):
    def test_the_flag_goes_with_layout_or_all_and_takes_one_of_three_words(self):
        self.assertEqual(saved.restore_options(["--layout", "desk", "--if-exists", "replace"]),
                         saved.LayoutRequest(False, None, "desk", False, "replace"))
        self.assertEqual(saved.restore_options(["--if-exists", "rename", "-n", "--all", "--from", "2"]),
                         saved.AllRequest(True, "2", "rename"))
        self.assertEqual(saved.restore_options(["--all"]), saved.AllRequest(False, None))
        for args in (["--layout", "desk", "--if-exists", "maybe"], ["--if-exists", "replace"], ["--layout", "desk", "--if-exists"],
                     ["--from-disk", "--if-exists", "replace"], ["desk", "--if-exists", "leave"],
                     ["--all", "--if-exists", "leave", "--if-exists", "leave"], ["--all", "--if-exists"]):
            with self.subTest(args=args):
                self.assertIsNone(saved.restore_options(args))
                code, out = self.command(*args)
                self.assertEqual(code, 2)
                self.assertTrue(out.endswith(" [--programs] [--if-exists replace|rename|leave] | --all [--from N] [-n|--dry-run]\n"))
        self.assert_untouched()

    def test_one_answer_on_the_terminal_decides(self):
        for typed, code, left in (("l\n", 1, True), ("", 1, True), ("what\n", 1, True), (" \n", 1, True), ("n\n", 0, True),
                                  ("N\n", 1, True), ("\n", 0, False)):
            with self.subTest(typed=typed):
                self.assertEqual(self.tmux.names().get("desk"), self.old)
                free = next(name for name in ("desk-2", "desk-3", "desk-4") if name not in self.tmux.names())
                asked = f"Session desk exists. Enter replaces it{DOT}n restores it as {free}{DOT}l leaves it: "
                before = self.tmux.names(), self.tmux.shown()
                done, out = self.command("--layout", "desk", typed=typed)
                self.assertEqual(done, code, out)
                self.assertEqual(out.count(asked), 1)
                self.assertNotIn("--if-exists", out)
                self.assertEqual(self.tmux.names()["desk"] == self.old, left)
                if code:
                    self.assertEqual((self.tmux.names(), self.tmux.shown()), before)
        self.assertNotIn(self.old, self.tmux.names().values())
        self.assertEqual(self.tmux.shown(), {OUTSIDE: self.tmux.names()["desk"]})
        self.assertEqual(sorted(self.tmux.names()), ["desk", "desk-2"])

    def test_an_upper_case_n_leaves_the_existing_session_when_all_are_restored(self):
        code, out = self.command("--all", typed="N\n")
        self.assertEqual(code, 0, out)
        self.assertIn("Restored 1 session", out)
        self.assertEqual(self.tmux.names(), {"desk": self.old, "late": self.tmux.names().get("late")})
        self.assertEqual(self.tmux.shown(), {OUTSIDE: self.old})

    def test_a_busy_session_is_asked_about_without_the_offer_to_replace_it(self):
        self.tmux.run(2, "vim")
        code, out = self.command("--layout", "desk", typed="\n")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith(f"Session desk is running vim. n restores it as desk-2{DOT}Enter leaves it: "))
        self.assertNotIn("replaces", out)
        self.assert_untouched()
        self.assertEqual(self.command("--layout", "desk", typed="n\n")[0], 0)
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.assertIn("desk-2", self.tmux.names())

    def test_no_question_with_the_flag_for_a_dry_run_or_when_nothing_is_in_the_way(self):
        for args in (("--layout", "desk", "--if-exists", "leave"), ("--layout", "desk", "-n"), ("--all", "-n"),
                     ("--layout", "late"), ("--all", "--if-exists", "leave")):
            with self.subTest(args=args):
                self.assertNotIn("Enter", self.command(*args, typed="\n")[1])
        self.assertEqual(self.tmux.names()["desk"], self.old)

    def test_all_asks_once_about_the_offered_sessions_and_about_no_other(self):
        spare = self.tmux.session("spare", 7, window="old")
        self.tmux.session("busy", 9, window="old")
        self.tmux.run(9, "top")
        self.data["windows"] += [self.window("spare"), self.window("busy")]
        asked = f"Sessions desk, spare exist. Enter replaces them{DOT}n restores them under new names{DOT}l leaves them: "
        code, out = self.command("--all", typed="n\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(asked), 1)
        self.assertEqual(out[len(asked):].splitlines(), [
            f"Session desk{DOT}restored 1 window as desk-2", "Session late" + DOT + "restored 1 window",
            f"Session spare{DOT}restored 1 window as spare-2", f"Session busy{DOT}exists{DOT}running top", "Restored 3 sessions"])
        self.assertEqual((self.tmux.names()["desk"], self.tmux.names()["spare"]), (self.old, spare))

    def test_an_answer_covers_only_the_sessions_it_was_asked_about(self):
        spare = self.tmux.session("spare", 7, window="old")
        self.tmux.run(7, "top")
        self.data["windows"].append(self.window("spare"))
        # spare stops being busy once the question has been put.
        idle = [row for row in self.tmux.table if row[3] != "ttysf7"] + [(1007, 1007, 1007, "ttysf7", "zsh", 1)]
        self.tmux.before["build"] = [lambda: setattr(self.tmux, "table", idle)]
        code, out = self.command("--all", typed="\n")
        self.assertEqual(code, 0, out)
        self.assertIn("Session desk exists. Enter replaces it", out)
        self.assertEqual(self.tmux.names()["spare"], spare)
        self.assertIn(f"Session spare{DOT}exists{DOT}can be replaced or restored as spare-2", out.splitlines())
        self.assertNotEqual(self.tmux.names()["desk"], self.old)


class PageTests(Fixture):
    def play(self, keys, width=110, height=24, before=None):
        """The frames of Saved chats for these keys; `before` is {key: what happens just before it is read}."""
        path = saved.history_path(self.data["saved_at"])
        if not path.exists():
            saved.write_save(path, self.data)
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
            if before and key in before:
                before.pop(key)()
            return ord(key)

        screen.addstr.side_effect = draw
        screen.getch.side_effect = read
        als_pane.saved_chats_page(screen, Mock(), lambda: ([], {}), ([], {}), time_far(), set(), Mock(), pane=self.pane)
        return frames

    def test_r_asks_about_a_session_that_exists_and_enter_or_n_answers(self):
        prompt = f"desk exists{DOT}Enter replace{DOT}n new name{DOT}Esc cancel"
        for key in ("\x1b", "y"):
            frames = self.play("jR" + key)
            self.assertIn(prompt, frames[2])
            self.assertNotIn("Restore layout?", frames[2])
            self.assert_untouched()
        self.assertIn("Restore cancelled", self.play("jR\x1b")[-1])
        self.assertIn(prompt, self.play("jRy")[-1])
        frames = self.play("jRn")
        self.assertIn("Restored 1 window in detached session desk-2", frames[-1])
        self.assertEqual(self.tmux.names()["desk"], self.old)
        frames = self.play("jR\n")
        self.assertIn("Restored 1 window in session desk, replacing the old one", frames[-1])
        self.assertNotIn(self.old, self.tmux.names().values())

    def test_r_does_not_offer_replace_for_a_busy_session(self):
        self.tmux.run(2, "vim")
        frames = self.play("jR\n\x1b")
        self.assertIn(f"desk is running vim{DOT}n new name{DOT}Esc cancel", frames[2])
        self.assertIn(f"desk is running vim{DOT}n new name{DOT}Esc cancel", frames[3])
        self.assert_untouched()
        self.assertEqual(self.tmux.verbs("build"), [])

    def test_r_on_a_session_that_is_not_in_tmux_is_as_before(self):
        frames = self.play("jjjR\x1b")
        self.assertIn("Restore layout? y yes", frames[4])
        self.assertIn("late", frames[4])

    def test_a_prompt_too_narrow_to_show_offers_only_cancel(self):
        for keys, width in (("jR", 40), ("a\ny", 55)):
            with self.subTest(keys=keys):
                frames = self.play(keys + "\nn\x1b", width=width)
                for frame in frames[len(keys):len(keys) + 3]:
                    self.assertEqual(frame, f"Enlarge window{DOT}Esc cancel")
                self.assertIn("Restore cancelled", frames[-1])
                self.assert_untouched()
                self.assertEqual(self.tmux.verbs("build"), [])

    def name_the_session_in_wide_characters(self):
        saved.check_session_name(WIDE)
        self.tmux.find(self.old)["name"] = self.data["windows"][0]["session"] = WIDE

    def test_a_prompt_of_wide_characters_must_fit_the_window_in_cells(self):
        self.name_the_session_in_wide_characters()
        for opening, prompt, width, confirm in (("jR", als_pane.existing_prompt(WIDE), 52, "\ny"),
                                                ("a\ny", als_pane.offered_prompt([WIDE]), 62, "\nnly")):
            with self.subTest(opening=opening):
                self.assertGreater(als_pane.cells(prompt), width - 1)
                self.assertLess(len(prompt), width)
                frames = self.play(opening + confirm + "\x1b", width=width)
                for frame in frames[len(opening):len(opening) + len(confirm) + 1]:
                    self.assertEqual(frame, f"Enlarge window{DOT}Esc cancel")
                self.assertIn("Restore cancelled", frames[-1])
                self.assertEqual(self.tmux.verbs("build", "rename-session", "switch-client", "kill-session"), [])
                self.assertEqual(self.tmux.names(), {WIDE: self.old})
                self.assertEqual(self.tmux.shown(), {OUTSIDE: self.old})

    def test_a_prompt_of_wide_characters_that_fits_exactly_is_answered(self):
        self.name_the_session_in_wide_characters()
        prompts = {"jR": als_pane.existing_prompt(WIDE), "a\ny": als_pane.offered_prompt([WIDE])}
        for opening, key, width in (("jR", "\n", 54), ("jR", "n", 54), ("a\ny", "\n", 64), ("a\ny", "n", 64), ("a\ny", "l", 64)):
            with self.subTest(opening=opening, key=key):
                self.assertEqual(als_pane.cells(prompts[opening]), width - 1)
                self.tmux.find(WIDE)["windows"][0]["name"] = "old"
                self.tmux.sessions = [session for session in self.tmux.sessions if session["name"] != "late"]
                built = len(self.tmux.verbs("build"))
                frames = self.play(opening + key, width=width)
                self.assertIn(prompts[opening], frames[len(opening)])
                self.assertGreater(len(self.tmux.verbs("build")), built)

    def test_a_asks_the_one_question_after_yes(self):
        prompt = f"desk exists{DOT}Enter replace{DOT}n new name{DOT}l leave{DOT}Esc cancel"
        frames = self.play("a\n\nyy\x1b")
        for frame in frames[2:4]:
            self.assertIn(f"Restore 2 sessions? y yes{DOT}Esc back", frame)
            self.assertNotIn("Enter replace", frame)
        for frame in frames[4:6]:
            self.assertIn(prompt, frame)
            self.assertNotIn("y yes", frame)
            self.assertIn(f"Session desk{DOT}exists{DOT}can be replaced or restored as desk-2", frame)
            self.assertIn("Nothing changes until Enter, n or l", frame)
        self.assert_untouched()
        self.assertEqual(self.tmux.verbs("build"), [])
        self.assertIn("Restore cancelled", frames[-1])
        frames = self.play("a\nyl")
        self.assertIn("Restored 1 session", frames[-1])
        self.assertEqual(self.tmux.names(), {"desk": self.old, "late": self.tmux.names()["late"]})
        frames = self.play("a\nyn")
        self.assertIn("Restored 1 session", frames[-1])
        self.assertEqual(self.tmux.names()["desk"], self.old)
        self.assertIn("desk-2", self.tmux.names())
        frames = self.play("a\ny\n")
        self.assertIn("Restored 1 session", frames[-1])
        self.assertNotIn(self.old, self.tmux.names().values())
        self.assertEqual(self.tmux.verbs("kill-session"), [("kill-session", self.old)])

    def test_a_counts_several_offered_sessions_and_asks_nothing_about_busy_ones(self):
        self.tmux.session("spare", 7, window="old")
        self.data["windows"].append(self.window("spare"))
        self.assertIn(f"2 sessions exist{DOT}Enter replace{DOT}n new name{DOT}l leave{DOT}Esc cancel", self.play("a\ny")[3])
        self.tmux.run(2, "vim")
        self.tmux.run(7, "top")
        grid, review = self.play("a\n")[1:]
        self.assertEqual(sum("[" in line for line in grid.splitlines()), 1)
        self.assertIn("Restore 1 session? y yes", review)
        self.assertIn("Nothing changes until y", review)
        self.assertNotIn("Session desk", review)

    def test_a_review_whose_offered_sessions_change_before_the_answer_restores_nothing(self):
        idle = list(self.tmux.table)
        changes = (lambda: self.tmux.run(2, "vim"), lambda: self.tmux.session("spare", 7, window="old"))
        self.data["windows"].append(self.window("spare"))
        for key, change in zip("ln", changes):
            with self.subTest(key=key):
                self.tmux.table = list(idle)
                frames = self.play("a\ny" + key, before={key: change})
                self.assertIn("Changed since the review", frames[-1])
                self.assertTrue(frames[-1].startswith("Saved chats"))
                self.assertEqual(self.tmux.verbs("build", "rename-session", "kill-session"), [])
                self.assertEqual(self.tmux.names()["desk"], self.old)

    def test_help_says_what_a_replace_does_and_what_is_never_replaced(self):
        text = " ".join(note for _, rows in als_pane.SAVED_CHATS_HELP for row in rows for note in row[:2])
        for words in ("Enter replaces it", "moved over", "under a new name", "A busy session is never replaced",
                      "replacing a session ends it", "l leaves them", "y does nothing"):
            self.assertIn(words, text)


def time_far():
    return time.monotonic() + 600


if __name__ == "__main__":
    unittest.main()

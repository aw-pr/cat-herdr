import importlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
    from .test_save_windows import A, FENCE, SERVER, SOCKET, ScriptedTmux, notes_window, parse, split_window, terminal
else:
    import _isolated_environment
    from test_save_windows import A, FENCE, SERVER, SOCKET, ScriptedTmux, notes_window, parse, split_window, terminal

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from cat_herdr import saved

LEFT, RIGHT, NOTES = terminal("%1"), terminal("%2"), terminal("%3")


def extras(windows):
    """{session: [the fields each pane has beyond folder and command]}"""
    return {window["session"]: [{key: value for key, value in pane.items() if key not in ("folder", "command")}
                                for pane in window["panes"]] for window in windows}


class NestedPaneCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
                                                  "XDG_CONFIG_HOME": str(self.home / "config")}))

    def file(self):
        return json.loads(saved.save_path().read_text())

    def sleeper(self):
        """A process that stands in for a running dashboard."""
        process = subprocess.Popen(["/bin/sleep", "120"])

        def end():
            process.kill()
            process.wait()

        self.addCleanup(end)
        return process, end


class ScriptedSaveTests(NestedPaneCase):
    def tmux(self, panes=None, **options):
        tmux = ScriptedTmux([*split_window(), notes_window()] if panes is None else panes, **options)
        self.enterContext(patch.object(subprocess, "run", side_effect=tmux.run))
        return tmux

    def chat(self, pane="%2"):
        key = f"tmux:{SOCKET}:{SERVER}:{pane}:4000"
        row = dict(key=key, name="worker", tmux=dict(key=key, pane=pane, session="work", source="codex", cwd="/srv/app"))
        return [row], {key: dict(source="codex", harness_session_id=A)}

    def saved_extras(self):
        saved.save_chats([], {})
        return extras(self.file()["windows"])

    def test_a_pane_keeps_the_session_its_client_shows_with_spaces_and_text_beyond_ascii(self):
        self.tmux(clients=[(LEFT, "red  fox é"), (NOTES, "work"), ("/dev/ttys900", "work")])
        self.assertEqual(self.saved_extras(), dict(work=[dict(shows="red  fox é"), {}], notes=[dict(shows="work")]))

    def test_a_client_line_that_cannot_be_read_for_certain_gives_its_pane_nothing(self):
        def line(*words, fence=FENCE, end=FENCE):
            return "\t".join((fence, *words, end)) + "\n"

        good = line(NOTES, "work")
        for name, text in (
            ("no lines", ""), ("blank lines", "\n\n"), ("the fence alone", FENCE + "\n"),
            ("another fence", line(LEFT, "notes", fence="f" * 16, end="f" * 16)),
            ("no closing fence", FENCE + "\t" + LEFT + "\tnotes\n"),
            ("a tab in the session name", line(LEFT, "no\ttes")),
            ("a line break in the session name", line(LEFT, "no\ntes")),
            ("no session", line(LEFT, "")), ("no terminal", line("", "notes")),
            ("text that is not UTF-8", line(LEFT, "\udcff")),
            ("one terminal twice", line(LEFT, "notes") * 2),
            ("a second claim that cannot be read", line(LEFT, "notes") + line(LEFT, "no\ttes")),
        ):
            with self.subTest(name):
                self.assertEqual(saved.parse_clients(text + good, FENCE), {NOTES: "work"})

    def test_a_client_list_that_times_out_or_fails_costs_only_the_sessions_shown(self):
        tmux = self.tmux([*split_window(left=dict(mark=os.getpid())), notes_window()])
        for failure in (subprocess.TimeoutExpired("tmux", 5), OSError("no tmux")):
            with self.subTest(failure=failure):
                tmux.clients = failure
                self.assertEqual(self.saved_extras(), dict(work=[dict(dashboard=True), {}], notes=[{}]))
        autosave = saved.DashboardAutosave()
        autosave.remember(*self.chat())
        self.assertEqual(autosave.refresh(), (0, ""))
        self.assertEqual(extras(self.file()["windows"]),
                         dict(work=[dict(dashboard=True), dict(chat=f"codex:{A}")], notes=[{}]))

    def test_a_chat_comes_before_the_dashboard_and_the_dashboard_before_a_client(self):
        mark = dict(mark=os.getpid())
        self.tmux([*split_window(left=mark, right=mark), notes_window()], clients=[(LEFT, "notes"), (RIGHT, "notes")])
        saved.save_chats(*self.chat())
        self.assertEqual(extras(self.file()["windows"])["work"], [dict(dashboard=True), dict(chat=f"codex:{A}")])

    def test_a_dashboard_killed_between_two_saves_is_not_in_the_second(self):
        dashboard, end = self.sleeper()
        tmux = self.tmux([*split_window(left=dict(mark=dashboard.pid)), notes_window()], clients=[(LEFT, "notes")])
        autosave = saved.DashboardAutosave()

        def refresh():
            autosave.last_attempt = None
            autosave.remember(*self.chat())
            self.assertEqual(autosave.refresh(), (0, ""))
            return extras(self.file()["windows"])["work"][0], len(saved.history_entries())

        self.assertEqual(refresh(), (dict(dashboard=True), 1))
        self.assertEqual(refresh(), (dict(dashboard=True), 1))
        end()
        self.assertEqual(refresh(), (dict(shows="notes"), 2))
        tmux.clients = []
        self.assertEqual(refresh(), ({}, 3))

    def test_a_mark_counts_only_as_a_process_that_exists_and_never_costs_the_window(self):
        for mark in ("", "0", "000", "-1", "+1", "1.0", "x", " ", "٣", "9" * 19, "9" * 5000, "7\t8", "\udcff", f"{os.getpid()}\t"):
            with self.subTest(mark=mark[:20]):
                window, = parse([notes_window(mark=mark)])["windows"]
                self.assertNotIn("dashboard", window["panes"][0])
        for name, failure, counted in (("another user's process", PermissionError(), True), ("none", ProcessLookupError(), False)):
            with self.subTest(name), patch.object(os, "kill", side_effect=failure) as kill:
                self.assertIs(saved.live_dashboard("77"), counted)
                kill.assert_called_once_with(77, 0)


class DashboardMarkTests(NestedPaneCase):
    OWN = str(os.getpid())
    READ = ["tmux", "display-message", "-p", "-t", "%3", "#{@cat-herdr-dashboard}"]
    SET = ["tmux", "set-option", "-p", "-t", "%3", "@cat-herdr-dashboard", OWN]
    REMOVE = ["tmux", "set-option", "-p", "-u", "-t", "%3", "@cat-herdr-dashboard"]

    def show(self, module, answer, **variables):
        """Open and close a module's dashboard; answer(argv) is what tmux does. Returns the tmux calls and the openings."""
        calls, opened = [], []

        def run(argv, **options):
            calls.append(argv)
            self.assertEqual(options["timeout"], saved.INVENTORY_TIMEOUT)
            result = answer(argv)
            if isinstance(result, Exception):
                raise result
            return subprocess.CompletedProcess(argv, *result, "")

        with patch.dict(os.environ, variables), patch.object(subprocess, "run", side_effect=run), \
                patch("curses.wrapper", side_effect=lambda *args: opened.append(len(calls))):
            module.show_pane()
        return calls, opened

    def test_a_mark_that_cannot_be_set_read_or_removed_never_stops_either_dashboard(self):
        inside = dict(TMUX="/tmp/fixture,77,0", TMUX_PANE="%3")
        failures = ((1, ""), OSError("no tmux"), subprocess.TimeoutExpired("tmux", 5),
                    UnicodeDecodeError("utf-8", b"", 0, 1, "bad"))
        for name in ("cat_herdr.als_pane", "als_pane"):
            module = importlib.import_module(name)
            for failure in failures:
                with self.subTest(name, removal=failure):
                    calls, opened = self.show(module, lambda argv: failure if "-u" in argv else (0, self.OWN + "\n"), **inside)
                    self.assertEqual((calls, opened), ([self.SET, self.READ, self.REMOVE], [1]))
                with self.subTest(name, everything=failure):
                    calls, opened = self.show(module, lambda argv: failure, **inside)
                    self.assertEqual((calls, opened), ([self.SET, self.READ], [1]))
            for variables in ({}, dict(TMUX="/tmp/fixture,77,0"), dict(TMUX_PANE="%3"), dict(TMUX="", TMUX_PANE="%3")):
                with self.subTest(name, variables=variables):
                    self.assertEqual(self.show(module, lambda argv: (0, ""), **variables), ([], [0]))


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealTmuxTests(NestedPaneCase):
    """Two tmux servers of the test's own, each on a private socket that every command names."""

    def setUp(self):
        super().setUp()
        self.real = shutil.which("tmux")
        self.sockets = {name: self.home / name for name in ("socket", "elsewhere")}
        for socket in self.sockets.values():
            self.addCleanup(subprocess.run, [self.real, "-S", str(socket), "kill-server"], capture_output=True)
        (self.home / "bin").mkdir()
        wrapper = self.home / "bin" / "tmux"
        wrapper.write_text(f'#!/bin/sh\nexec "{self.real}" -f /dev/null -S "{self.sockets["socket"]}" "$@"\n')
        wrapper.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {"PATH": f"{self.home / 'bin'}:/usr/bin:/bin", "SHELL": "/bin/sh",
                                                  "TERM": "xterm-256color", "LC_ALL": "C.UTF-8"}))

    def tm(self, *words, server="socket"):
        done = subprocess.run([self.real, "-f", "/dev/null", "-S", str(self.sockets[server]), *words],
                              capture_output=True, text=True, check=True, timeout=10)
        return done.stdout.strip()

    def attach(self, server, session):
        """A pane of desk that shows a session of a server, under a shell that stays in the foreground."""
        client = shlex.join(["env", "-u", "TMUX", "-u", "TMUX_PANE", self.real, "-S", str(self.sockets[server]),
                             "attach-session", "-t", f"={session}"])
        return self.tm("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=desk:", client)

    def clients(self, server, count):
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if len(self.tm("list-clients", "-F", "#{client_tty}", server=server).splitlines()) == count:
                return
            time.sleep(.05)
        self.fail(f"the clients of {server} did not attach")

    def test_only_a_client_of_this_server_gives_its_pane_a_session(self):
        self.tm("new-session", "-d", "-s", "desk", "-x", "100", "-y", "60")
        self.tm("new-session", "-d", "-s", "red fox")
        self.tm("new-session", "-d", "-s", "notes", server="elsewhere")
        first = self.tm("display-message", "-p", "-t", "=desk:", "#{pane_id}")
        # Each split of the first pane lands right below it, so the pane order is first, elsewhere, socket.
        self.attach("socket", "red fox")
        self.attach("elsewhere", "notes")
        self.clients("socket", 1)
        self.clients("elsewhere", 1)
        saved.save_chats([], {})
        self.assertEqual(extras(self.file()["windows"]), {"desk": [{}, {}, dict(shows="red fox")], "red fox": [{}]})

        dashboard, end = self.sleeper()
        with patch.dict(os.environ, TMUX=f"{self.sockets['socket']},1,0", TMUX_PANE=first), \
                patch.object(os, "getpid", return_value=dashboard.pid), saved.dashboard_mark():
            saved.save_chats([], {})
            self.assertEqual(extras(self.file()["windows"])["desk"][0], dict(dashboard=True))
        self.assertEqual(self.tm("show-options", "-p", "-t", first), "")
        self.tm("set-option", "-p", "-t", first, saved.DASHBOARD_MARK, str(dashboard.pid))
        end()
        saved.save_chats([], {})
        self.assertEqual(extras(self.file()["windows"])["desk"], [{}, {}, dict(shows="red fox")])


if __name__ == "__main__":
    unittest.main()

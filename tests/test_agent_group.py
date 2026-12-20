import curses
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

from src.cat_herdr import als_pane as pane


class AgentGroupTests(unittest.TestCase):
    def setUp(self):
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (24, 100)
        self.rows = [dict(key=str(i), name=f"worker-{i}",
                          tmux=dict(socket="/tmp/example", pane=f"%{i}", session=f"s{i}", source="codex"))
                     for i in range(7)]

    def play(self, keys, current=None):
        self.screen.getch.side_effect = keys
        snapshot = Mock(return_value=({"agents": self.rows if current is None else current}, {}, ""))
        with patch.object(pane, "tile_agent_sessions", return_value="opened") as launch:
            message = pane.open_agent_group(self.screen, self.rows + [dict(tmux=None)], snapshot)
        return message, launch, snapshot

    def test_all_live_and_subset_across_pages(self):
        self.screen.getmaxyx.return_value = (6, 36)
        message, launch, _ = self.play([10])
        self.assertEqual(message, "opened")
        launch.assert_called_once_with(self.screen, [r["tmux"] for r in self.rows])
        _, launch, _ = self.play([ord("a"), 10, 32, curses.KEY_NPAGE, 32, ord("G"), 32, 10])
        launch.assert_called_once_with(self.screen, [self.rows[i]["tmux"] for i in (0, 3, 6)])

    def test_picker_shows_destination_and_outer_prefix_for_overflow(self):
        with patch.dict(os.environ, TMUX_PANE="%9"), patch.object(pane, "output", return_value="C-M-a view"):
            self.play([27])
        lines = [call.args[2] for call in self.screen.addstr.call_args_list]
        self.assertIn("7 tiles · 2 windows · view", lines[0])
        self.assertIn("Ctrl+Alt+A (Hyper+A if mapped) then n next · p previous · w choose", lines)
        self.assertIn("Ctrl+B", pane.agent_window_hint("C-b", True, 36))
        self.assertNotIn("Hyper", pane.agent_window_hint("C-b", True, 100))
        self.assertIn("w", pane.agent_window_hint("C-a", False, 20))

    def test_cancel_or_changed_selection_never_launches(self):
        _, launch, snapshot = self.play([27])
        launch.assert_not_called()
        snapshot.assert_not_called()
        message, launch, _ = self.play([10], self.rows[1:])
        self.assertIn("changed", message)
        launch.assert_not_called()

    def test_same_session_has_one_client(self):
        self.rows[1]["tmux"]["session"] = "s0"
        _, launch, _ = self.play([10])
        self.assertEqual(len(launch.call_args.args[1]), 6)

    def live_server(self):
        home = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        socket = home + "/socket"
        self.enterContext(patch.dict(os.environ, dict(HOME=home, TERM="xterm-256color",
                                                     SHELL="/bin/sh", PATH=os.environ["PATH"]), clear=True))
        tmux = ["tmux", "-f", "/dev/null", "-S", socket]

        def tm(*args):
            return subprocess.check_output(tmux + list(args), text=True, timeout=5).strip()

        tm("new-session", "-d", "-s", "ch-agents", "/bin/sleep", "60")
        self.addCleanup(subprocess.run, tmux + ["kill-server"], capture_output=True)
        for row in self.rows:
            source = row["tmux"]
            source["socket"] = socket
            source["pane"] = tm("new-session", "-dP", "-F", "#{pane_id}", "-s", source["session"],
                                "/bin/sleep", "60")
        return tm, socket

    def test_overflow_stays_in_view_and_failure_preserves_existing_windows(self):
        tm, socket = self.live_server()
        caller = tm("new-session", "-dP", "-F", "#{pane_id}", "-s", "view", "/bin/sleep", "60")
        tm("set-option", "-t", "view", "prefix", "C-M-a")
        tm("new-window", "-d", "-t", "view:3", "-n", "keep", "/bin/sleep", "60")
        panes = [r["tmux"] for r in self.rows]
        self.enterContext(patch.dict(os.environ, TMUX=socket + ",1,0", TMUX_PANE=caller))
        self.enterContext(patch.object(pane, "caller_client", return_value="/dev/test"))

        def windows():
            return tm("list-windows", "-t", "view", "-F",
                      "#{window_index} #{window_name} #{window_panes}").splitlines()

        before = windows()
        self.assertIn("Already in view", pane.tile_agent_sessions(self.screen, [dict(panes[0], session="view")]))
        launch = subprocess.run

        def fail_split(argv, **kwargs):
            if "split-window" in argv:
                raise subprocess.CalledProcessError(1, argv)
            return launch(argv, **kwargs)

        with patch.object(subprocess, "run", side_effect=fail_split):
            self.assertIn("Could not open", pane.tile_agent_sessions(self.screen, panes))
        self.assertEqual(windows(), before)
        self.assertEqual(pane.tile_agent_sessions(self.screen, panes), "")
        self.assertEqual(windows(), before + ["4 Agents 1/2 6", "5 Agents 2/2 1"])
        self.assertEqual(tm("display-message", "-pt", "view", "#{prefix} #{window_name}"), "C-M-a Agents 1/2")
        tm("next-window", "-t", "view")
        self.assertEqual(tm("display-message", "-pt", "view", "#{window_name}"), "Agents 2/2")
        self.assertNotIn("ch-agents-2", tm("list-sessions", "-F", "#{session_name}").splitlines())

    def test_live_clients_overflow_and_name_collision(self):
        tm, _ = self.live_server()
        with patch.object(pane, "attach_here", return_value="") as attach:
            self.assertEqual(pane.tile_agent_sessions(self.screen, [r["tmux"] for r in self.rows]), "")
        host = attach.call_args.args[1]
        self.assertEqual(tm("display-message", "-pt", host, "#{session_name}"), "ch-agents-2")
        self.assertEqual(tm("list-windows", "-t", host, "-F", "#{window_panes}").splitlines(), ["6", "1"])
        limit = time.monotonic() + 4
        while time.monotonic() < limit:
            clients = tm("list-clients", "-F", "#{session_name}").splitlines()
            if len(clients) == 7:
                break
            time.sleep(0.05)
        self.assertCountEqual(clients, [r["tmux"]["session"] for r in self.rows])
        tm("kill-session", "-t", host)
        originals = tm("list-sessions", "-F", "#{session_name}").splitlines()
        self.assertEqual(len(originals), 8)
        with patch.object(pane, "attach_here", return_value="Could not attach"):
            self.assertEqual(pane.tile_agent_sessions(self.screen, [self.rows[0]["tmux"]]), "Could not attach")
        self.assertEqual(tm("list-sessions", "-F", "#{session_name}").splitlines(), originals)

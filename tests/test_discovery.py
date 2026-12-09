import io
import runpy
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

from als_tmux import agent_panes


ROOT = Path(__file__).resolve().parents[1]


class DiscoveryTests(unittest.TestCase):
    def test_foreground_group_leader_and_full_tty_identify_the_exact_pane(self):
        for first, second in [("ttys004", "ttys005"), ("pts/4", "pts/5")]:
            with self.subTest(tty=first):
                panes = "\n".join(
                    "\t".join(("/socket", "19", pane, "/dev/" + tty, "ordinary",
                               "2", index, tag, "/work", "shared title", dead))
                    for pane, tty, index, tag, dead in [
                        ("%9", first, "0", "", "0"), ("%10", second, "1", "ordinary", "0"),
                        ("%11", "4", "2", "", "0"), ("%12", first, "3", "", "1"),
                    ]
                )
                processes = "\n".join([
                    f"21 20 20 {first} codex", f"20 20 20 {first} codex",
                    f"22 22 20 {first} claude", f"24 24 24 /dev/{second} /opt/claude/versions/1.0",
                    "40 40 41 4 codex",
                ])
                with patch("als_tmux.output", side_effect=[panes, processes]):
                    found = [(p["key"], p["address"], p["name"], p["source"]) for p in agent_panes()]
                self.assertEqual(found, [
                    ("tmux:/socket:19:%9:20", "ordinary:2.0", "ordinary:2.0", "codex"),
                    ("tmux:/socket:19:%10:24", "ordinary:2.1", "ordinary", "cc"),
                ])

    def test_both_commands_query_the_exact_session_without_discovery(self):
        for command in ("cat-herdr", "als"):
            with self.subTest(command=command):
                args = [command, "--session-state", "work", "codex"]
                with patch("sys.argv", args), patch("als_tmux.output", return_value="› prompt") as output:
                    with redirect_stdout(io.StringIO()) as stdout:
                        runpy.run_path(str(ROOT / command), run_name="__main__")
                output.assert_called_once_with("tmux", "capture-pane", "-p", "-t", "=work:")
                self.assertEqual(stdout.getvalue(), "idle\n")

    def test_both_commands_say_when_tmux_is_missing(self):
        for command in ("cat-herdr", "als"):
            with self.subTest(command=command):
                with patch("sys.argv", [command]), patch("als_tmux.output", return_value=""), \
                        patch("shutil.which", return_value=None), \
                        redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                    runpy.run_path(str(ROOT / command), run_name="__main__")
                self.assertIn("no agents running", stdout.getvalue())
                self.assertIn("tmux not found", stderr.getvalue())

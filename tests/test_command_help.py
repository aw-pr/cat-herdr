import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


class CommandHelpTests(unittest.TestCase):
    def test_help_neither_calls_tmux_nor_writes_user_files(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            tmux = home / "tmux"
            tmux.write_text("#!/bin/sh\n: > called-tmux\nexit 1\n")
            tmux.chmod(0o755)
            launcher = home / "cat-herdr"
            launcher.symlink_to(ROOT / "cat-herdr")
            env = dict(HOME=directory, XDG_STATE_HOME=str(home / "state"),
                       XDG_CONFIG_HOME=str(home / "config"), PATH=directory,
                       PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
            for entry in ([str(ROOT / "cat-herdr")], ["-m", "cat_herdr"]):
                for command in ("save", "saves", "restore", "hook-event", "hook-adapter",
                                "statusline", "config", "install-shortcut"):
                    for flag in ("-h", "--help"):
                        with self.subTest(entry=entry, command=command, flag=flag):
                            result = subprocess.run(
                                [sys.executable, "-B", *entry, command, flag],
                                env=env, cwd=home, capture_output=True, text=True,
                                input='{"hook_event_name":"SessionStart"}', timeout=10,
                            )
                            self.assertEqual((result.returncode, result.stderr), (0, ""))
                            self.assertIn(f"cat-herdr {command}", result.stdout)
                            self.assertEqual(set(home.iterdir()), {tmux, launcher})

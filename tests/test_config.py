import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import als_pane, config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(scratch)
        self.xdg = self.home / "xdg"
        self.path = self.xdg / "cat-herdr" / "config.toml"
        self.env = {"HOME": scratch, "XDG_CONFIG_HOME": str(self.xdg),
                    "PATH": os.defpath, "PYTHONPATH": str(ROOT / "src")}
        self.enterContext(patch.dict(os.environ, self.env))

    def write_config(self, contents):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(contents, encoding="utf-8")

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", "cat_herdr", "config", *args],
            cwd=self.home, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_help_is_read_only_and_missing_config_uses_defaults(self):
        help_result = self.cli("--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("config.toml", help_result.stdout)
        result = self.cli("--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("using defaults", result.stdout)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(config.dashboard_settings(), config.Settings())

    def test_configured_home_must_be_absolute(self):
        self.assertEqual(config.config_path(), self.path)
        for value in ("", "relativeconfig"):
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": value}):
                self.assertEqual(config.config_path(), self.home / ".config/cat-herdr/config.toml")

    def test_check_rejects_invalid_settings_and_does_not_rewrite(self):
        for contents, field in [
            ('[display]\npreview = "open"\n', None),
            ('[display]\npreview = "other"\n', "display.preview"),
            ('[display]\npreview = true\n', "display.preview"),
            ('[integrations]\ncctop = "false"\n', "integrations.cctop"),
            ("[integrations]\nautometta = 1\n", "integrations.autometta"),
            ("[integrations]\nextra = true\n", "integrations.extra"),
            ("display = false\n", "display"),
            ("[unexpected]\n", "unexpected"),
            ("[display\n", "line 1"),
        ]:
            with self.subTest(contents=contents):
                self.write_config(contents)
                result = self.cli("--check")
                if field is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(str(self.path), result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(str(self.path), result.stderr)
                    self.assertIn(field, result.stderr)
                self.assertEqual(self.path.read_bytes(), contents.encode())

    def test_dashboard_reads_preview_setting_and_keys_override_it(self):
        pane = dict(key="agent", name="agent", source="codex", session="agent", address="agent:0.0")
        session = dict(name="agent", attached="0", windows={"%1": ("%1", 0, 0, 80, 24)})
        self.enterContext(patch.object(als_pane, "agent_panes", return_value=[pane]))
        self.enterContext(patch.object(als_pane, "fallback_state", return_value="idle"))
        self.enterContext(patch.object(als_pane, "tmux_sessions", return_value=({"agent": session}, set())))
        self.enterContext(patch.object(als_pane, "CCTOP", self.home / ".cctop"))
        self.enterContext(patch.dict(os.environ, {"AUTOMETTA_HOME": str(self.home / "absent")}))
        wrapper = self.enterContext(patch.object(als_pane.curses, "wrapper"))
        self.enterContext(patch.object(als_pane.curses, "curs_set"))
        self.enterContext(patch.object(als_pane.curses, "mousemask"))
        self.enterContext(patch.object(als_pane.curses, "has_colors", return_value=False))
        paint = self.enterContext(patch.object(als_pane, "paint_window", return_value={}))

        for preview, expected in [(None, [False, False, True]), ("open", [True, False, True])]:
            with self.subTest(preview=preview):
                if preview:
                    self.write_config(f'[display]\npreview = "{preview}"\n')
                screen = Mock()
                screen.getmaxyx.return_value = (20, 80)
                wrapper.side_effect = lambda run, *args: run(screen, *args)
                keys = iter(map(ord, "hlq"))
                frames = []

                def read_key():
                    frames.append(paint.called)
                    paint.reset_mock()
                    return next(keys)

                screen.getch.side_effect = read_key
                als_pane.show_pane()
                self.assertEqual(frames, expected)
                shown = " ".join(call.args[2] for call in screen.addstr.call_args_list)
                self.assertNotIn("cctop", shown)
                self.assertNotIn("Autometta", shown)
                self.assertNotIn("r:runs", shown)
                if preview is None:
                    self.assertEqual(list(self.home.iterdir()), [])

    def test_integration_opt_out_skips_probes_and_preserves_tmux_discovery(self):
        published = [dict(cctop_session_id="hook", name="hook", status="idle")]
        pane = dict(key="tmux", name="tmux", source="codex", address="tmux:0.0")
        cctop = self.enterContext(patch.object(als_pane, "cctop_sessions", return_value=(published, "")))
        self.enterContext(patch.object(als_pane, "details_for", return_value={}))
        self.enterContext(patch.object(als_pane, "agent_panes", return_value=[pane]))
        self.enterContext(patch.object(als_pane, "fallback_state", return_value="idle"))
        runs = self.enterContext(patch.object(als_pane, "active_runs", return_value=[]))
        alerts = self.enterContext(patch.object(als_pane, "current_alerts", return_value=[]))

        for cctop_enabled, autometta_enabled in [(True, True), (False, True), (True, False)]:
            with self.subTest(cctop=cctop_enabled, autometta=autometta_enabled):
                self.write_config(
                    f"[integrations]\ncctop = {str(cctop_enabled).lower()}\n"
                    f"autometta = {str(autometta_enabled).lower()}\n"
                )
                cctop.reset_mock()
                runs.reset_mock()
                alerts.reset_mock()
                pages, _, _ = als_pane.dashboard_snapshot(set(), config.dashboard_settings())
                self.assertEqual([row["key"] for row in pages["agents"]],
                                 ["hook", "tmux"] if cctop_enabled else ["tmux"])
                self.assertEqual(cctop.called, cctop_enabled)
                self.assertEqual(runs.called, autometta_enabled)
                self.assertEqual(alerts.called, autometta_enabled)

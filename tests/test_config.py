import curses
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import als_pane, config, saved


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
            ('[tmux]\njump = "popup"\n', None),
            ('[tmux]\njump = "switch"\n', None),
            ('[tmux]\njump = "float"\n', "tmux.jump"),
            ('[tmux]\njump = ""\n', "tmux.jump"),
            ("[tmux]\njump = 3\n", "tmux.jump"),
            ("[tmux]\njump = true\n", "tmux.jump"),
            ('[tmux]\nsize = "90%"\n', "tmux.size"),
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

    def test_the_tmux_jump_defaults_to_popup_and_respects_explicit_modes(self):
        self.assertEqual(config.Settings().tmux_jump, "popup")
        for contents, jump in (('[display]\npreview = "open"\n', "popup"), ('[tmux]\njump = "popup"\n', "popup"),
                               ('[tmux]\njump = "split"\n', "split"), ('[tmux]\njump = "switch"\n', "switch")):
            with self.subTest(contents=contents):
                self.write_config(contents)
                self.assertEqual(config.load_settings(self.path).tmux_jump, jump)
                with patch.object(curses, "wrapper") as wrapper:
                    als_pane.show_pane()
                self.assertEqual(wrapper.call_args.args[1].tmux_jump, jump)
        self.write_config('[tmux]\njump = "float"\n')
        with self.assertRaisesRegex(SystemExit, "tmux.jump"), patch.object(curses, "wrapper") as wrapper:
            als_pane.show_pane()
        wrapper.assert_not_called()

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

    def test_toggle_inserts_a_missing_key_and_preserves_formatting(self):
        self.path.parent.mkdir(parents=True)
        before = (b"\t[ integrations ] # keep\r\n\t cctop\t= true\t# keep\r\n"
                  b"\r\n[display]\r\npreview = 'open' # final comment")
        self.path.write_bytes(before)
        self.path.chmod(0o640)
        result = config.toggle_integration("subscription_usage")
        expected = before.replace(b"# keep\r\n\r\n", b"# keep\r\nsubscription_usage = true\r\n\r\n")
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(result, config.Settings(preview="open", subscription_usage=True))

    def test_competing_config_writers_keep_both_changes(self):
        self.write_config("[integrations]\n# keep this comment\n")
        self.path.chmod(0o640)
        command = ("import sys; from cat_herdr.config import toggle_integration; "
                   "sys.stdin.read(); toggle_integration(sys.argv[1])")
        with subprocess.Popen([sys.executable, "-B", "-c", command, "cctop"],
                              env=self.env, stdin=subprocess.PIPE) as first, \
             subprocess.Popen([sys.executable, "-B", "-c", command, "autometta"],
                              env=self.env, stdin=subprocess.PIPE) as second:
            first.stdin.close()
            second.stdin.close()
            self.assertEqual(first.wait(timeout=10), 0)
            self.assertEqual(second.wait(timeout=10), 0)
        self.assertEqual(config.load_settings(self.path), config.Settings(cctop=False, autometta=False))
        self.assertIn(b"# keep this comment\n", self.path.read_bytes())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)

    def test_failed_rename_keeps_the_saved_state_and_cleans_up(self):
        self.write_config("[integrations]\nsubscription_usage = false\n")
        self.path.chmod(0o640)
        before = self.path.read_bytes()
        screen = Mock()
        screen.getmaxyx.return_value = (24, 80)
        screen.getch.side_effect = [ord(" "), 27]
        with patch.object(config.os, "replace", side_effect=OSError("private failure detail")) as rename:
            als_pane.show_settings(screen, config.Settings())
        rename.assert_called_once()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        shown = [call.args[2] for call in screen.addstr.call_args_list]
        self.assertEqual([line.split()[-1] for line in shown if "Subscription usage" in line], ["off", "off"])
        self.assertTrue(any("Could not read or write" in line for line in shown))
        self.assertFalse(any("private failure detail" in line or "Restart" in line for line in shown))

    def test_return_toggles_the_selected_integration_like_space(self):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 80)
        screen.getch.side_effect = [10, curses.KEY_DOWN, curses.KEY_ENTER, curses.KEY_DOWN, 13, 27]
        als_pane.show_settings(screen, config.Settings())
        self.assertEqual(config.load_settings(self.path),
                         config.Settings(subscription_usage=True, cctop=False, autometta=False))
        shown = [call.args[2] for call in screen.addstr.call_args_list]
        self.assertTrue(any("Space or Return toggle" in line for line in shown))

    def test_dashboard_applies_saved_integrations_only_on_restart(self):
        pages = dict(agents=[], all_agents=[], runs=[], finished=[], alerts=[], failures=[])
        self.enterContext(patch.object(curses, "curs_set"))
        self.enterContext(patch.object(curses, "mousemask"))
        self.enterContext(patch.object(curses, "has_colors", return_value=False))
        snapshot = self.enterContext(patch.object(als_pane, "dashboard_snapshot", return_value=(pages, {}, "")))
        self.enterContext(patch.object(als_pane, "tmux_sessions", return_value=({}, set())))
        self.enterContext(patch.object(als_pane, "hook_setup_lines", return_value=()))
        reader = self.enterContext(patch.object(als_pane, "SubscriptionUsage"))
        reader.return_value.summary.return_value = ""
        screen = Mock()
        screen.getmaxyx.return_value = (24, 80)
        keys = iter([ord("?"), ord(","), ord(" "), curses.KEY_DOWN, ord(" "),
                     curses.KEY_DOWN, ord(" "), 27, 27, ord("q")])

        def read_key():
            key = next(keys)
            if key == ord(" ") and not self.path.exists():
                self.write_config('[display]\npreview = "open" # newer external edit\n')
            return key

        screen.getch.side_effect = read_key
        als_pane.run(screen, config.dashboard_settings())
        reader.assert_not_called()
        self.assertTrue(all(call.args[1] == config.Settings() for call in snapshot.call_args_list))
        self.assertIn(b'preview = "open" # newer external edit\n', self.path.read_bytes())
        saved = config.Settings(preview="open", cctop=False, autometta=False, subscription_usage=True)
        self.assertEqual(config.dashboard_settings(), saved)
        screen.getch.side_effect = None
        screen.getch.return_value = ord("q")
        als_pane.run(screen, config.dashboard_settings())
        reader.assert_called_once_with()
        self.assertEqual(snapshot.call_args.args[1], saved)


class LauncherConfigTests(unittest.TestCase):
    setUp = ConfigTests.setUp
    write_config = ConfigTests.write_config
    cli = ConfigTests.cli

    def check(self, text):
        self.write_config(text)
        return self.cli("--check")

    def test_the_launchers_table_is_read_beside_other_settings(self):
        self.write_config('[display]\npreview = "open"\n\n[restore.launchers]\nclf = "~/bin/t {base}"\nZ_9 = "x"\n')
        settings = config.load_settings(self.path)
        self.assertEqual(settings.launchers, (("clf", "~/bin/t {base}"), ("Z_9", "x")))
        self.assertEqual(settings.preview, "open")
        self.assertEqual(config.Settings().launchers, ())
        self.assertEqual(self.check('[restore.launchers]\naaaaaaaaaaaaaaaa = "x"\n').returncode, 0)

    def test_bad_launchers_name_their_key(self):
        for line, name in (('"bad key!" = "x"', "bad key!"), ('clf = ""', "clf"), ('abcdefghijklmnopq = "x"', "abcdefghijklmnopq"),
                           ("clf = 3", "clf"), ("clf = true", "clf"), ('clf = "a \'b"', "clf"),
                           ('clf = "   "', "clf"), ('clf = "tool {nope}"', "clf")):
            with self.subTest(line):
                done = self.check("[restore.launchers]\n" + line + "\n")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(name, done.stdout + done.stderr)

    def test_no_other_restore_key_is_accepted(self):
        done = self.check('[restore]\nother = "x"\n')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("other", done.stdout + done.stderr)
        self.assertNotEqual(self.check('[restore]\nlaunchers = "x"\n').returncode, 0)


class ProgramConfigTests(unittest.TestCase):
    setUp = ConfigTests.setUp
    write_config = ConfigTests.write_config
    cli = ConfigTests.cli
    check = LauncherConfigTests.check

    def test_the_programs_table_is_read_word_for_word_beside_other_settings(self):
        longest = "n" * 64
        self.write_config('[restore.launchers]\nwork = "tool {name}"\n\n[restore.programs]\n'
                          'vim = ["/absent/vim"]\n"python3.12" = ["/bin/sh", "a b", "", "$HOME; ~", "{name}"]\n'
                          f'-zsh = ["/bin/sh"]\n"g++" = ["/bin/sh"]\n{longest} = ["/bin/sh"]\n')
        settings = config.load_settings(self.path)
        self.assertEqual(settings.programs, (
            ("vim", ("/absent/vim",)), ("python3.12", ("/bin/sh", "a b", "", "$HOME; ~", "{name}")),
            ("-zsh", ("/bin/sh",)), ("g++", ("/bin/sh",)), (longest, ("/bin/sh",))))
        self.assertEqual(settings.launchers, (("work", "tool {name}"),))
        self.assertEqual(config.Settings().programs, ())
        self.assertEqual(config.dashboard_settings(), settings)

    def test_bad_programs_name_their_key(self):
        too_long = "n" * 65
        for line, name in (('sleep = "/bin/sleep 1"', "sleep"), ("sleep = []", "sleep"), ('sleep = ["relative", "a"]', "sleep"),
                           ('sleep = ["/bin/sh", 3]', "sleep"), ('sleep = ["/bin/sh", true]', "sleep"),
                           ('sleep = ["/bin/sh", ["-c"]]', "sleep"), ('sleep = ["/bin/sh", "a\\u0000b"]', "sleep"),
                           ('sleep = ["/bin/sh\\u0000", "a"]', "sleep"), ('sleep = ["~/bin/tool"]', "sleep"),
                           ('sleep = ["sh"]', "sleep"), ('sleep = [""]', "sleep"), ("sleep = 3", "sleep"),
                           ('sleep = {argv = ["/bin/sh"]}', "sleep"), ('".hidden" = ["/bin/sh"]', ".hidden"),
                           ('"" = ["/bin/sh"]', "restore.programs."), ('"bad name" = ["/bin/sh"]', "bad name"),
                           ('"a/b" = ["/bin/sh"]', "a/b"), ('"sleep;" = ["/bin/sh"]', "sleep;"),
                           (too_long + ' = ["/bin/sh"]', too_long), ('"caf\\u00e9" = ["/bin/sh"]', "restore.programs.")):
            with self.subTest(line):
                done = self.check("[restore.programs]\n" + line + "\n")
                self.assertEqual(done.returncode, 1)
                self.assertIn(name, done.stderr)
                with self.assertRaises(config.ConfigError):
                    config.load_settings(self.path)

    def test_an_unquoted_dotted_name_is_refused_with_the_remedy(self):
        done = self.check('[restore.programs]\npython3.12 = ["/bin/sh"]\n')
        self.assertEqual(done.returncode, 1)
        self.assertIn("restore.programs.python3", done.stderr)
        self.assertIn("quotes", done.stderr)
        self.assertEqual(self.check('[restore]\nprograms = ["/bin/sh"]\n').returncode, 1)

    def test_check_needs_each_executable_and_runs_none(self):
        tool = self.home / "tool"
        tool.write_text('#!/bin/sh\ntouch "$HOME/ran"\n')
        tool.chmod(0o700)
        plain = self.home / "plain"
        plain.write_text("#!/bin/sh\n")
        plain.chmod(0o600)
        launchers = [[sys.executable, "-B", "-m", "cat_herdr"], [sys.executable, "-B", str(ROOT / "cat-herdr")],
                     [sys.executable, "-B", str(ROOT / "als")]]

        def check(launcher):
            return subprocess.run([*launcher, "config", "--check"], cwd=self.home, env=self.env, capture_output=True,
                                  text=True, timeout=10)

        for launcher in launchers:
            self.write_config(f'[restore.programs]\nfine = ["{tool}", "x; y"]\n')
            done = check(launcher)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("configuration is valid", done.stdout)
            for missing in (self.home / "gone", plain, self.home):
                with self.subTest(launcher=launcher[-1], missing=missing):
                    self.write_config(f'[restore.programs]\nfine = ["{tool}"]\nlost = ["{missing}", "x"]\n')
                    done = check(launcher)
                    self.assertEqual(done.returncode, 1)
                    self.assertIn(f"{self.path}: restore.programs.lost: {missing} is not an executable file", done.stderr)
                    self.assertEqual(config.load_settings(self.path).programs[1], ("lost", (str(missing), "x")))
        self.assertFalse((self.home / "ran").exists())

    def test_a_settings_toggle_keeps_the_programs_table(self):
        self.write_config('[restore.programs]\nvim = ["/absent/vim", "a b"]\n')
        result = config.toggle_integration("cctop")
        self.assertEqual(result, config.Settings(cctop=False, programs=(("vim", ("/absent/vim", "a b")),)))
        self.assertIn(b'vim = ["/absent/vim", "a b"]\n', self.path.read_bytes())


class SessionConfigTests(unittest.TestCase):
    setUp = ConfigTests.setUp
    write_config = ConfigTests.write_config
    cli = ConfigTests.cli

    def test_rules_keep_file_order_and_literal_words(self):
        longest = "n" * 64
        self.write_config('[restore]\nskip_folders = ["/a b/", "/$HOME/{work}"]\n'
                          '[restore.sessions]\n"preview-*" = "skip"\n'
                          '"_café 2" = ["/a b/tool", "", "one ; literal", "$HOME", "~", "{name}"]\n'
                          f'{longest} = "skip"\n"{longest}*" = ["/bin/sh"]\n')
        settings = config.load_settings(self.path)
        self.assertEqual(settings.skip_folders, ("/a b/", "/$HOME/{work}"))
        self.assertEqual(settings.sessions, (("preview-*", "skip"),
                                             ("_café 2", ("/a b/tool", "", "one ; literal", "$HOME", "~", "{name}")),
                                             (longest, "skip"), (longest + "*", ("/bin/sh",))))
        self.assertEqual(config.Settings().sessions, ())
        self.assertEqual(config.Settings().skip_folders, ())
        self.write_config("[restore]\nskip_folders = []\n[restore.sessions]\n")
        self.assertEqual(config.checked_settings(self.path), config.Settings())

    def test_invalid_session_keys_and_duplicate_keys(self):
        for key in ("", "*", "a**", "a*b", "a ", "a *", " a", "-a", "a.b", "a?", "a/b", "$HOME",
                    "{name}", "~", "a;", "n" * 65, "n" * 65 + "*"):
            with self.subTest(key=key):
                self.write_config(f'[restore.sessions]\n"{key}" = "skip"\n')
                with self.assertRaises(config.ConfigError) as failure:
                    config.load_settings(self.path)
                self.assertIn("restore.sessions", str(failure.exception))
                self.assertIn(key, str(failure.exception))
        self.write_config('[restore.sessions]\nwork = "skip"\nwork = ["/bin/sh"]\n')
        with self.assertRaises(config.ConfigError):
            config.load_settings(self.path)

    def test_invalid_commands_and_folders_name_the_setting(self):
        for value in ('"drop"', '"/bin/sh"', '[]', '["sh"]', '["~/tool"]', '[""]', '["/bin/sh", 3]',
                      '["/bin/sh", true]', '["/bin/sh", "a\\u0000"]', '["/a\\u0000"]', '3', 'false', '{}'):
            with self.subTest(value=value):
                self.write_config(f'[restore.sessions]\n"work-*" = {value}\n')
                with self.assertRaisesRegex(config.ConfigError, r"restore\.sessions\.work-\*"):
                    config.load_settings(self.path)
        for value in ('"/tmp"', '[3]', '["/tmp", "relative"]', '["~/tmp"]', '["/a\\u0000b"]'):
            with self.subTest(value=value):
                self.write_config(f"[restore]\nskip_folders = {value}\n")
                with self.assertRaisesRegex(config.ConfigError, r"restore\.skip_folders"):
                    config.load_settings(self.path)
        self.write_config('[restore]\nsessions = "skip"\n')
        with self.assertRaisesRegex(config.ConfigError, r"restore\.sessions"):
            config.load_settings(self.path)

    def test_only_config_check_requires_an_executable_rebuild_command(self):
        tool = self.home / "rebuild"
        self.write_config(f'[restore.sessions]\nlogs = "skip"\nwork = ["{tool}", "a b"]\n')
        for mode in (None, 0o600, 0o700):
            with self.subTest(mode=mode):
                if mode is not None:
                    tool.write_text('#!/bin/sh\ntouch "$HOME/ran"\n')
                    tool.chmod(mode)
                settings = config.load_settings(self.path)
                self.assertEqual(settings.sessions[1], ("work", (str(tool), "a b")))
                for programs in (False, True):
                    self.assertEqual(saved.layout_settings(programs), settings)
                result = self.cli("--check")
                if mode == 0o700:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("configuration is valid", result.stdout)
                else:
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(f"{self.path}: restore.sessions.work: {tool} is not an executable file", result.stderr)
                self.assertFalse((self.home / "ran").exists())

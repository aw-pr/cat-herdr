import os
import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import cli  # noqa: E402


class PyprojectTests(unittest.TestCase):
    def setUp(self):
        self.pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())

    def test_cat_herdr_is_the_installed_executable(self):
        self.assertEqual(self.pyproject["project"]["scripts"]["cat-herdr"], "cat_herdr.cli:run")

    def test_man_page_is_installed_under_the_prefixs_man1(self):
        shared = self.pyproject["tool"]["setuptools"]["data-files"]["share/man/man1"]
        self.assertEqual(shared, ["src/cat_herdr/cat-herdr.1"])

    def test_browser_helper_and_man_page_ship_as_package_data(self):
        patterns = self.pyproject["tool"]["setuptools"]["package-data"]["cat_herdr"]
        self.assertIn("*.js", patterns)
        self.assertIn("cat-herdr.1", patterns)

    def test_claude_statusline_ships_as_an_executable_package_resource(self):
        package = ROOT / "src" / "cat_herdr"
        patterns = self.pyproject["tool"]["setuptools"]["package-data"]["cat_herdr"]
        script = package / "claude-statusline.sh"
        self.assertTrue(any(script in package.glob(pattern) for pattern in patterns))
        self.assertTrue(os.access(script, os.X_OK))

    def test_user_and_contributor_guides_ship_and_are_linked(self):
        data = self.pyproject["tool"]["setuptools"]["data-files"]
        guides = ("docs/ai-configuration.md", "CONTRIBUTING.md")
        self.assertEqual(data["share/doc/cat-herdr/docs"], [guides[0]])
        self.assertEqual(data["share/doc/cat-herdr"], [guides[1]])
        for guide in guides:
            self.assertTrue((ROOT / guide).is_file())
            for index in ("README.md", "src/cat_herdr/cat-herdr.1", "als.1"):
                self.assertIn(guide, (ROOT / index).read_text())


class FormulaTests(unittest.TestCase):
    def test_formula_declares_tmux_and_a_pending_release(self):
        formula = (ROOT / "Formula" / "cat-herdr.rb").read_text()
        self.assertIn('depends_on "tmux"', formula)
        self.assertIn("class CatHerdr < Formula", formula)
        self.assertIn("virtualenv_install_with_resources", formula)


class InstallShortcutTests(unittest.TestCase):
    def setUp(self):
        self.bin_dir = Path(self.enterContext_tmp_dir())
        self.canonical = self.bin_dir / "cat-herdr"
        self.canonical.write_text("#!/bin/sh\n")
        self.canonical.chmod(0o755)
        self.shortcut = self.bin_dir / "ch"
        launcher = patch.object(cli, "canonical_launcher", return_value=self.canonical)
        path = patch.dict(os.environ, {"PATH": str(self.bin_dir)})
        for patcher in (launcher, path):
            patcher.start()
            self.addCleanup(patcher.stop)

    def enterContext_tmp_dir(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def capture_stderr(self, func, *args):
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            func(*args)
        return buf.getvalue()

    def test_a_free_name_links_silently(self):
        err = self.capture_stderr(cli.install_shortcut, "")
        self.assertEqual(err, "")
        self.assertTrue(self.shortcut.is_symlink())
        self.assertEqual(self.shortcut.resolve(), self.canonical.resolve())

    def test_repeating_the_link_stays_silent(self):
        cli.install_shortcut("")
        err = self.capture_stderr(cli.install_shortcut, str(self.shortcut))
        self.assertEqual(err, "")
        self.assertEqual(self.shortcut.resolve(), self.canonical.resolve())

    def test_a_shell_only_collision_warns_once_and_creates_nothing(self):
        err = self.capture_stderr(cli.install_shortcut, "ch")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("ch", err)
        self.assertIn("cat-herdr", err)
        self.assertFalse(self.shortcut.exists())

    def test_an_executable_on_path_is_preserved_without_a_shell_hint(self):
        foreign = self.bin_dir / "other" / "ch"
        foreign.parent.mkdir()
        foreign.write_text("#!/bin/sh\n")
        foreign.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(foreign.parent)}):
            err = self.capture_stderr(cli.install_shortcut, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn(str(foreign), err)
        self.assertNotIn(str(self.shortcut), err)
        self.assertFalse(self.shortcut.exists())
        self.assertEqual(foreign.read_text(), "#!/bin/sh\n")

    def test_a_shell_collision_is_named_as_the_shell_reported_it(self):
        for reported, named in (("alias ch=cd", "alias ch=cd"), ("ch", "defined in your shell")):
            with self.subTest(reported=reported):
                err = self.capture_stderr(cli.install_shortcut, reported)
                self.assertIn(named, err)
                self.assertNotIn(str(self.shortcut), err)

    def test_a_dangling_shortcut_is_preserved_and_warned_about(self):
        self.shortcut.symlink_to("missing-executable")
        err = self.capture_stderr(cli.install_shortcut, "")
        self.assertIn("ch", err)
        self.assertEqual(self.shortcut.readlink(), Path("missing-executable"))


class MissingTmuxTests(unittest.TestCase):
    def table(self, args, tmux):
        import io
        import tempfile
        from contextlib import redirect_stderr, redirect_stdout
        out, err = io.StringIO(), io.StringIO()
        # A scratch temp dir keeps -b from writing the status bar's real cache file.
        with tempfile.TemporaryDirectory() as scratch, \
                patch.object(sys, "argv", ["cat-herdr", *args]), \
                patch.object(cli.shutil, "which", return_value=tmux), \
                patch.object(cli, "tmux_rows", return_value=(["name", "state"], [])), \
                patch.object(cli.tempfile, "gettempdir", return_value=scratch), \
                redirect_stdout(out), redirect_stderr(err):
            cli.main()
        return out.getvalue(), err.getvalue()

    def test_the_table_says_when_tmux_is_missing(self):
        out, err = self.table([], None)
        self.assertIn("no agents running", out)
        self.assertIn("tmux not found", err)

    def test_the_table_stays_quiet_with_tmux_installed(self):
        self.assertEqual(self.table([], "/usr/bin/tmux")[1], "")

    def test_the_status_bar_count_stays_silent_without_tmux(self):
        self.assertEqual(self.table(["-b"], None), ("", ""))


class InvalidOptionTests(unittest.TestCase):
    def test_unrecognised_flags_mention_usage_or_help(self):
        with patch.object(sys, "argv", ["cat-herdr", "--cat-herdr-invalid-test-option"]):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        message = str(caught.exception)
        self.assertTrue("usage" in message.lower() or "--help" in message)


if __name__ == "__main__":
    unittest.main()

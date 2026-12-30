import contextlib
import io
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

if __package__:
    from . import test_restore_layout as layout
else:
    import test_restore_layout as layout

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import saved

SHELLS = ("sh", "bash", "dash", "zsh")


class ProgramRestoreTests(unittest.TestCase):
    setUp = layout.LayoutTests.setUp
    tool = layout.LayoutTests.tool
    close_server = layout.LayoutTests.close_server
    tm = layout.LayoutTests.tm
    restore = layout.LayoutTests.restore

    def probe(self, name, folder=None):
        """An executable that appends its folder and each argument, NUL-ended, to <its path>.out and keeps running."""
        path = (folder or self.home / "bin") / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('#!/bin/sh\nprintf \'%s\\0\' "$PWD" "$@" >> "$0.out"\nexec /bin/sleep 60\n')
        path.chmod(0o700)
        return path

    def seen(self, probe):
        """[folder, argument...] of every start of a probe, in one list."""
        out = Path(str(probe) + ".out")
        for _ in range(60):
            if out.exists() and out.stat().st_size:
                return out.read_bytes().decode("utf-8").split("\0")[:-1]
            time.sleep(.05)
        return []

    def configure(self, recipes):
        path = saved.config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"{json.dumps(name)} = {json.dumps(argv)}" for name, argv in recipes.items()]
        path.write_text("\n".join(["[restore.programs]", *lines, ""]), encoding="utf-8")

    def saved_pane(self, command, **more):
        return dict(self.shell, command=command, **more)

    def one_window(self, command):
        return dict(version=1, chats=[], windows=[dict(self.window, panes=[self.saved_pane(command)])])

    def test_the_switch_needs_a_layout(self):
        for args in (["--programs"], ["--programs", "-n"], ["--programs", "work"], ["--from-disk", "--programs"],
                     ["--programs", "--from", "1"], ["--layout", "--programs"]):
            self.assertIsNone(saved.restore_options(args), args)
        with contextlib.redirect_stderr(io.StringIO()) as refused:
            self.assertEqual(saved.restore_command(["--programs"], self.pane), 2)
        self.assertTrue(refused.getvalue().endswith(" | --layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
                                                    " | --all [--from N] [-n|--dry-run]\n"))
        self.assertEqual(saved.restore_options(["--layout", "work", "--programs"]),
                         saved.LayoutRequest(False, None, "work", True))
        self.assertEqual(saved.restore_options(["--programs", "-n", "--layout", "work", "--from", "2"]),
                         saved.LayoutRequest(True, "2", "work", True))
        self.assertEqual(saved.restore_options(["--layout", "work"]), saved.LayoutRequest(False, None, "work", False))

    def test_only_an_exact_name_on_a_pane_without_a_chat_matches(self):
        recipes = {"sleep": ("/bin/sleep", "60"), "codex": ("/bin/sleep", "61")}

        def planned(pane, table=recipes):
            data = dict(self.data, windows=[dict(self.window, panes=[pane])])
            if "chat" not in pane:
                data["chats"] = []
            return saved.layout_windows("work", data, table)[0].panes[0]

        self.assertEqual(planned(self.saved_pane("sleep")).program, recipes["sleep"])
        for near in ("Sleep", "sleep ", " sleep", "slee", "sleepx", "sleep.", "/bin/sleep", "sleep;", "sleep 60",
                     "sleep\n", "sleep\0", "sleep; touch /tmp/x", "$(sleep)", "other"):
            with self.subTest(near=near):
                self.assertEqual(planned(self.saved_pane(near)).program, ())
        hostile = self.saved_pane("sleep", args=["touch", "/tmp/x"], argv=["/bin/sh"], program=["/bin/sh", "-c", "x"])
        self.assertEqual(planned(hostile).program, recipes["sleep"])
        resumed = planned(dict(self.mapped, command="codex"))
        self.assertEqual((resumed.chat, resumed.program), (self.chat, ()))
        for table in (None, {}):
            self.assertEqual(planned(self.saved_pane("sleep"), table).program, ())

    def test_preview_names_the_executable_and_starts_nothing(self):
        probe = self.probe("first")
        self.configure({"first": [str(probe), "kept out of the preview"], "codex": [str(probe)]})
        data = dict(self.data, windows=[dict(self.window, panes=[self.saved_pane("first")]),
                                        dict(self.window, window="notes", panes=[dict(self.mapped, command="codex")])])
        code, plain = self.restore(data, "-n")
        self.assertEqual(code, 0, plain)
        self.assertIn(f"    shell  {self.folder}\n", plain)
        self.assertNotIn(str(probe), plain)
        code, preview = self.restore(data, "--programs", "--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertIn(f"    run {probe}  {self.folder}\n", preview)
        self.assertIn(f"    resume codex review  {self.home}\n", preview)
        self.assertNotIn("kept out of the preview", preview)
        self.assertFalse((self.home / "socket").exists())
        self.assertEqual(self.seen(probe), [])

    def test_a_table_without_the_switch_and_the_switch_without_a_table_give_shells(self):
        probe = self.probe("first")
        self.configure({"first": [str(probe)]})
        current = lambda: self.tm("display-message", "-p", "-t", "=work:one", "#{pane_current_command}")
        code, message = self.restore(self.one_window("first"))
        self.assertEqual(code, 0, message)
        self.assertIn(current(), SHELLS)
        self.tm("kill-session", "-t", "=work")
        saved.config.config_path().unlink()
        code, message = self.restore(self.one_window("first"), "--programs")
        self.assertEqual(code, 0, message)
        self.assertIn(current(), SHELLS)
        self.assertFalse(Path(str(probe) + ".out").exists())

    def test_every_tmux_verb_starts_the_recipe_word_for_word_without_a_shell(self):
        trip = self.home / "tripped"
        awkward = ["one ; literal", f"$(touch {trip})", f"`touch {trip}`", "#{session_name}", f"#(touch {trip})", "",
                   "tail;", "back" + chr(92) + ";", "-x", ";", "two\nlines", "'single'", '"double"', "~", "*",
                   "caf" + chr(233), "a  b"]
        alone = self.probe("pro be;", self.home / "odd dir;")
        first, split = self.probe("first"), self.probe("split")
        self.configure({"alone": [str(alone)], "first": [str(first), *awkward], "split.v2": [str(split), "end;"]})
        data = dict(version=1, chats=[], windows=[
            dict(self.window, panes=[self.saved_pane("alone")]),
            dict(self.window, window="two", layout=layout.NESTED,
                 panes=[self.saved_pane("first"), self.saved_pane("split.v2", folder=str(self.home)), self.saved_pane("firstx")])])
        code, message = self.restore(data, "--programs")
        self.assertEqual(code, 0, message)
        self.assertEqual(self.seen(alone), [str(self.folder)])
        self.assertEqual(self.seen(first), [str(self.folder), *awkward])
        self.assertEqual(self.seen(split), [str(self.home), "end;"])
        self.assertFalse(trip.exists())
        commands = self.tm("list-panes", "-s", "-t", "=work", "-F", "#{window_name} #{pane_current_command}")
        self.assertEqual(commands.splitlines()[:3], ["one sleep", "two sleep", "two sleep"])
        self.assertIn(commands.splitlines()[3].removeprefix("two "), SHELLS)

    def test_invalid_settings_or_a_missing_executable_open_nothing(self):
        probe = self.probe("first")
        path = saved.config.config_path()
        data = self.one_window("first")
        self.configure({"first": [str(probe)]})
        path.write_text(path.read_text() + 'unused = "/bin/sh -c anything"\n')
        for args in ([], ["-n"], ["--programs"], ["--programs", "-n"]):
            code, message = self.restore(data, *args)
            self.assertEqual(code, 1, args)
            self.assertIn("config --check", message)
            self.assertIn("restore.programs.unused", message)
        gone = self.home / "bin" / "gone"
        locked = self.home / "bin" / "locked"
        locked.write_text("#!/bin/sh\n")
        for missing in (gone, locked, self.home):
            for name in ("first", "unused"):
                self.configure({"first": [str(probe)], name: [str(missing), "x"]})
                for args in (["--programs"], ["--programs", "-n"]):
                    with self.subTest(missing=missing, name=name, args=args):
                        code, message = self.restore(data, *args)
                        self.assertEqual(code, 1)
                        self.assertIn(f"restore.programs.{name}: {missing} is not an executable file", message)
                        self.assertIn("config --check", message)
        code, message = self.restore(data, "-n")
        self.assertEqual(code, 0, message)
        self.assertIn("shell", message)
        self.assertFalse((self.home / "socket").exists())
        self.assertFalse(Path(str(probe) + ".out").exists())

    def test_a_program_that_exits_at_once_stops_the_restore(self):
        self.tool("quits", "exit 0")
        self.configure({"quits": [str(self.home / "bin" / "quits")]})
        data = dict(version=1, chats=[], windows=[self.window, dict(self.window, window="two", panes=[self.saved_pane("quits")]),
                                                  dict(self.window, window="later")])
        code, message = self.restore(data, "--programs")
        self.assertEqual(code, 1)
        self.assertIn("partial", message)
        self.assertIn(f"program {self.home / 'bin' / 'quits'} exited during restore", message)
        self.assertEqual(self.tm("list-windows", "-t", "=work", "-F", "#{window_name}"), "one")

    def test_checkout_launchers_start_programs_only_on_request(self):
        probe = self.probe("first")
        self.configure({"first": [str(probe), "kept; arg"]})
        saved.write_save(saved.save_path(), self.one_window("first"))
        for launcher in ("cat-herdr", "als"):
            command = [sys.executable, "-B", str(ROOT / launcher)]
            run = lambda *words: subprocess.run([*command, *words], capture_output=True, text=True, timeout=15)
            self.assertIn("restore --layout NAME [--from N] [-n|--dry-run] [--programs]", run("--help").stdout)
            self.assertIn("[restore.programs]", run("--help").stdout)
            refused = run("restore", "--programs")
            self.assertEqual(refused.returncode, 2)
            self.assertTrue(refused.stderr.rstrip().endswith("--layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
                                                             " | --all [--from N] [-n|--dry-run]"))
            self.assertEqual(run("config", "--check").returncode, 0)
            preview = run("restore", "--layout", "work", "--programs", "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertIn(f"run {probe}  {self.folder}", preview.stdout)
            self.assertFalse(Path(str(probe) + ".out").exists())
            done = run("restore", "--layout", "work")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(self.tm("display-message", "-p", "-t", "=work:one", "#{pane_current_command}"), SHELLS)
            self.assertFalse(Path(str(probe) + ".out").exists())
            self.tm("kill-session", "-t", "=work")
            done = run("restore", "--layout", "work", "--programs")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.seen(probe), [str(self.folder), "kept; arg"])
            self.assertEqual(self.tm("display-message", "-p", "-t", "=work:one", "#{pane_current_command}"), "sleep")
            probe.rename(probe.with_name("moved"))
            missing = run("restore", "--layout", "work", "--programs", "-n")
            self.assertEqual(missing.returncode, 1)
            self.assertIn("is not an executable file", missing.stderr)
            self.assertNotEqual(run("config", "--check").returncode, 0)
            probe.with_name("moved").rename(probe)
            Path(str(probe) + ".out").unlink()
            self.tm("kill-server")


if __name__ == "__main__":
    unittest.main()

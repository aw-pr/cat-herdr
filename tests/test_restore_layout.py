import contextlib
import io
import json
import os
import shlex
import shutil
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

from cat_herdr import saved

IDENT = "11111111-2222-4333-8444-555555555555"
SINGLE = "b25d,80x24,0,0,0"
NESTED = "78ba,80x24,0,0{40x24,0,0,0,39x24,41,0[39x18,41,0,1,39x5,41,19,2]}"


class LayoutTests(unittest.TestCase):
    def setUp(self):
        real = shutil.which("tmux")
        self.assertTrue(real, "layout tests need tmux")
        home = self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(home), XDG_CONFIG_HOME=str(home / "config"), XDG_STATE_HOME=str(home / "state"),
            CODEX_HOME=str(home / "codex"), PATH=f"{home}/bin:/usr/bin:/bin", SHELL="/bin/sh",
            TERM="xterm-256color", LC_ALL="C"), clear=True))
        (home / "bin").mkdir()
        self.tool("tmux", f'exec {shlex.quote(real)} -f /dev/null -S "$HOME/socket" "$@"')
        self.addCleanup(self.close_server)
        self.tool("codex", 'printf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        self.folder = home / "project #{session_name}"
        self.folder.mkdir()
        self.shell = dict(folder=str(self.folder), command="touch $HOME/tripped", id="%0")
        self.chat = dict(provider="codex", session_id=IDENT, tmux_session="work", folder=str(home),
                         name="review", launch=["-m", "sample", "-c", 'model_reasoning_effort="high"'])
        self.mapped = dict(self.shell, folder=str(home / "absent"), chat=saved.chat_mark(self.chat))
        self.window = dict(session="work", window="one", layout=SINGLE, panes=[self.shell])
        self.data = dict(version=1, chats=[self.chat], windows=[
            self.window, dict(self.window, window="notes", panes=[self.mapped])])
        self.pane = Mock()
        self.pane.session_snapshot.return_value = ([], {}, [])

    def tool(self, name, body):
        path = self.home / "bin" / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)

    def close_server(self):
        if (self.home / "socket").is_socket():
            subprocess.run(["tmux", "kill-server"], capture_output=True, timeout=5)

    def tm(self, *args):
        return subprocess.check_output(["tmux", *args], text=True, timeout=5).rstrip("\n")

    def restore(self, data, *args):
        saved.write_save(saved.save_path(), data)
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            code = saved.restore_command(["--layout", "work", *args], self.pane)
        return code, output.getvalue()

    def test_checkout_launchers_preview_and_rebuild_with_fresh_ids(self):
        self.tm("new-session", "-d", "-s", "workbench", "-c", str(self.home))
        self.tm("set-option", "-p", "-t", "%0", saved.MARK, "keep")
        self.tm("set-option", "-g", "default-command", "exec /bin/sleep 60")
        for launcher in ("cat-herdr", "als"):
            name = f"work-{launcher}"
            other = dict(self.window, session="workbench", layout="not selected")
            nested = dict(self.window, session=name, window="build log", layout=NESTED,
                          panes=[self.shell, self.mapped, dict(self.shell, folder=str(self.home))])
            data = dict(self.data, chats=[dict(self.chat, tmux_session=name)],
                        windows=[other, nested, dict(self.window, session=name)])
            saved.write_save(saved.save_path(), data)
            command = [sys.executable, "-B", str(ROOT / launcher)]
            self.assertIn("restore --layout NAME", subprocess.check_output([*command, "--help"], text=True))
            restore = [*command, "restore", "--layout", name]
            preview = subprocess.check_output([*restore, "--dry-run"], text=True, timeout=10)
            self.assertIn("resume codex review", preview)
            self.assertIn(f"shell  {self.folder}", preview)
            self.assertNotIn("workbench", preview)
            self.assertNotIn(name, self.tm("list-sessions", "-F", "#{session_name}").splitlines())
            self.assertFalse((self.home / "argv").exists())
            done = subprocess.run(restore, capture_output=True, text=True, timeout=12)
            self.assertEqual(done.returncode, 0, done.stderr)
            panes = self.tm("list-panes", "-t", f"={name}:build log", "-F",
                            "#{pane_width}x#{pane_height}|#{pane_current_path}|#{@cat-herdr-chat}")
            self.assertEqual(panes.splitlines(), [f"40x24|{self.folder}|", f"39x18|{self.home}|codex:{IDENT}",
                                                   f"39x5|{self.home}|"])
            self.assertIn(self.tm("display-message", "-p", "-t", f"={name}:one", "#{pane_current_command}"),
                          ("sh", "bash", "dash", "zsh"))
            self.assertEqual(self.tm("display-message", "-p", "-t", "%0", "#{@cat-herdr-chat}"), "keep")
            self.assertEqual((self.home / "argv").read_text().splitlines(), ["resume", *self.chat["launch"], IDENT])
            self.assertFalse((self.home / "tripped").exists())
            self.tm("kill-session", "-t", "=" + name)
            (self.home / "argv").unlink()

    def test_native_multiway_splits_and_different_window_sizes_without_a_server(self):
        cells = [dict(t="p", w=w, h=31, x=x, y=0, i=i, I=f"%{i}") for i, (w, x) in
                 enumerate([(25, 0), (48, 26), (36, 75)], 1)]
        layout = json.dumps(dict(V=2, L=dict(t="h", w=111, h=31, x=0, y=0, c=cells)))
        second = dict(self.window, window="two", layout=layout, panes=[self.shell] * 3)
        data = dict(version=1, windows=[self.window, second], chats=[])
        self.assertEqual(self.restore(data, "-n")[0], 0)
        self.assertFalse((self.home / "socket").exists())
        code, message = self.restore(data)
        self.assertEqual(code, 0, message)
        self.assertEqual(self.tm("list-panes", "-s", "-t", "=work", "-F", "#{window_name} #{pane_width}x#{pane_height}"),
                         "one 80x24\ntwo 25x31\ntwo 48x31\ntwo 36x31")

    def test_reject_mixed_options_and_unsafe_session_targets(self):
        for args in ([], ["work", "chat"], ["work", "--from-disk"], ["work", "--pick", "1"],
                     ["work", "--layout", "other"], ["-n"]):
            self.assertIsNone(saved.restore_options(["--layout", *args]))
        for name in ("$0", "%1", "bad:name", "a.b", "a;", "#(anything)", "bad\nname"):
            with self.assertRaisesRegex(saved.LayoutError, "unsafe"):
                saved.layout_windows(name, self.data)

    def test_validate_later_windows_and_references_before_creation(self):
        for bad in (dict(layout="0000,80x24,0,0,0"), dict(layout=SINGLE + "; run-shell bad"),
                    dict(window="#(anything)"), dict(panes=[]), dict(panes=[None]),
                    dict(panes=[dict(self.shell, folder="relative")]), dict(panes=[dict(self.mapped, chat="other")]),
                    dict(panes=[self.shell]), dict(layout=NESTED, panes=[self.mapped, self.mapped, self.shell])):
            with self.subTest(bad=bad):
                data = dict(self.data, windows=[self.window, dict(self.data["windows"][1], **bad)])
                self.assertEqual(self.restore(data)[0], 1)
        for changes in (dict(session_id="--help"), dict(launch=["--search"]), dict(launch=["-m", "arg;"]),
                        dict(launch=["-c", "other=value"]), dict(provider="other"), dict(tmux_session="elsewhere")):
            chat = dict(self.chat, **changes)
            with self.subTest(changes=changes):
                self.mapped["chat"] = saved.chat_mark(chat)
                self.assertEqual(self.restore(dict(self.data, chats=[chat]))[0], 1)
        self.assertFalse((self.home / "socket").exists())

    def test_bad_geometry_and_pane_order(self):
        left = dict(t="p", w=40, h=24, x=0, y=0, I="%1", i=0)
        right = dict(left, w=39, x=41, I="%2", i=1)
        for bad in (dict(w=40), dict(h=0), dict(x=40), dict(i=0), dict(I="%1"), dict(w=True), dict(t="x")):
            layout = dict(V=2, L=dict(t="h", w=80, h=24, x=0, y=0, c=[left, dict(right, **bad)]))
            with self.subTest(bad=bad), self.assertRaises(saved.LayoutError):
                saved.layout_geometry(json.dumps(layout), 2)

    def test_bad_settings_missing_provider_and_launcher_fail_closed(self):
        path = saved.config.config_path()
        path.parent.mkdir(parents=True)
        path.write_text("[bad")
        self.assertIn("config --check", self.restore(self.data)[1])
        path.write_text('[restore.launchers]\nwork = "example {session_id}"\n')
        self.chat["launcher"] = "work"
        self.assertIn("single-chat restore", self.restore(self.data)[1])
        self.chat["launcher"] = "unconfigured"
        (self.home / "bin/codex").unlink()
        self.assertIn("no codex", self.restore(self.data)[1])
        self.assertFalse((self.home / "socket").exists())

    def test_snapshot_rechecked_before_create(self):
        row = dict(key="row", tmux=dict(source="codex", args=["codex", "resume", IDENT]))
        self.pane.session_snapshot.side_effect = [([], {}, []), ([row], {}, [])]
        code, message = self.restore(self.data)
        self.assertEqual(code, 1)
        self.assertIn("running", message)
        self.assertFalse((self.home / "socket").exists())

    def test_immediate_provider_exit_stops_before_later_window(self):
        self.tool("codex", "exit 1")
        self.data["windows"].append(dict(self.window, window="later"))
        code, message = self.restore(self.data)
        self.assertEqual(code, 1)
        self.assertIn("partial", message)
        self.assertEqual(self.tm("list-windows", "-t", "=work", "-F", "#{window_name}"), "one")

    def test_lost_tmux_read_or_failed_mark_stops_without_cleaning_up(self):
        run = saved.run_tmux
        self.data["windows"].append(dict(self.window, window="later"))
        for fail in ("list-panes", "set-option"):
            def refuse(*args, **kwargs):
                if args[0] == fail:
                    return subprocess.CompletedProcess(args, 1, "", "permission denied")
                return run(*args, **kwargs)

            with patch.object(saved, "run_tmux", side_effect=refuse):
                code, message = self.restore(self.data)
            self.assertEqual(code, 1)
            self.assertIn("permission denied", message)
            if fail == "list-panes":
                self.assertFalse((self.home / "socket").exists())
            else:
                self.assertIn("partial", message)
                self.assertEqual(self.tm("list-windows", "-t", "=work", "-F", "#{window_name}"), "one\nnotes")


if __name__ == "__main__":
    unittest.main()

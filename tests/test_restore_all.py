import contextlib
import io
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import test_restore_layout as layout
    from . import test_restore_programs as programs
else:
    import test_restore_layout as layout
    import test_restore_programs as programs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import saved

A, B, C = (f"{letter}0000000-1111-4111-8111-{letter * 12}" for letter in "abc")
ELSEWHERE = "elsewhere:9"
USAGE_END = " [--programs] [--if-exists replace|rename|leave] | --all [--from N] [-n|--dry-run]"


class RestoreAllOptions(unittest.TestCase):
    def test_all_takes_only_a_save_number_and_a_review(self):
        self.assertEqual(saved.restore_options(["--all"]), saved.AllRequest(False, None))
        self.assertEqual(saved.restore_options(["-n", "--all", "--from", "2"]), saved.AllRequest(True, "2"))
        self.assertEqual(saved.restore_options(["--all", "--dry-run"]), saved.AllRequest(True, None))
        for args in (["work"], ["--layout", "work"], ["--programs"], ["--layout", "work", "--programs"], ["--from-disk"],
                     ["--from-disk", "--pick", "1"], ["--pick", "1"], ["--all"], ["extra", "--dismiss"], ["--bogus"]):
            with self.subTest(args=args):
                self.assertIsNone(saved.restore_options(["--all", *args]))
                refused = io.StringIO()
                with contextlib.redirect_stderr(refused):
                    self.assertEqual(saved.restore_command(["--all", *args], None), 2)
                self.assertTrue(refused.getvalue().endswith(USAGE_END + "\n"))

    def test_the_summary_counts_restored_skipped_and_failed_sessions(self):
        def results(*outcomes):
            return [saved.AllResult("name", outcome, []) for outcome in outcomes]

        self.assertEqual(saved.all_summary([]), "Restored 0 sessions")
        self.assertEqual(saved.all_summary(results("restored", "")), "Restored 1 session")
        self.assertEqual(saved.all_summary(results("restored", "restored", "skipped", "")), "Restored 2 sessions \u00b7 1 skipped")
        self.assertEqual(saved.all_summary(results("failed", "skipped", "skipped", "failed")),
                         "Restored 0 sessions \u00b7 2 skipped \u00b7 2 failed")
        self.assertEqual(saved.all_summary(results("restored", "failed")), "Restored 1 session \u00b7 1 failed")


class RestoreAllTests(unittest.TestCase):
    setUp = layout.LayoutTests.setUp
    tool = layout.LayoutTests.tool
    close_server = layout.LayoutTests.close_server
    tm = layout.LayoutTests.tm
    probe = programs.ProgramRestoreTests.probe
    seen = programs.ProgramRestoreTests.seen

    def configure(self, text):
        path = saved.config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def save(self, chats=(), windows=()):
        """A save of another tmux server that nothing was restored from yet."""
        data = dict(version=1, saved_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), tmux_server=ELSEWHERE,
                    chats=list(chats), not_saved=[])
        if windows:
            data["windows"] = list(windows)
        saved.write_save(saved.save_path(), data)
        saved.restored_path().unlink(missing_ok=True)
        return data

    def saved_chat(self, name, session, ident, **more):
        return dict(provider="codex", session_id=ident, tmux_session=session, folder=str(self.home), name=name, **more)

    def chat_pane(self, ident, folder=None):
        return dict(folder=str(folder or self.folder), command="codex", chat=f"codex:{ident}")

    def saved_window(self, session, title, *panes):
        return dict(session=session, window=title, layout=layout.SINGLE if len(panes) == 1 else layout.NESTED,
                    panes=list(panes))

    def run_all(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            code = saved.restore_command(["--all", *args], self.pane)
        return code, output.getvalue()

    def sessions(self):
        done = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=5)
        return set(done.stdout.splitlines()) if done.returncode == 0 else set()

    def resumed(self):
        """The session ids the fixture provider was started with, one for each start."""
        path = self.home / "argv"
        return [word for word in path.read_text().splitlines() if word in (A, B, C)] if path.exists() else []

    def panes(self, target, *fields):
        template = "|".join("#{" + field + "}" for field in fields)
        return self.tm("list-panes", "-s", "-t", target, "-F", template).splitlines()

    def unrestored(self):
        """Whether no restore from the save is on record; the save itself never changes."""
        self.assertEqual(saved.load_save(saved.save_path())["tmux_server"], ELSEWHERE)
        return ELSEWHERE not in saved.restored_times()

    def test_a_launcher_session_opens_its_chats_and_rebuilds_no_window(self):
        self.tool("launch", 'tmux new-session -d -s "$1" /bin/sleep 60 || exit 1\nprintf "%s\\n" "$@" >> "$HOME/launched"')
        self.configure(f'[restore.launchers]\nwork = "{self.home}/bin/launch {{name}} {{session_id}}"\n')
        self.save([self.saved_chat("first", "desk", A, launcher="work"), self.saved_chat("second", "desk", B)],
                  [self.saved_window("desk", "one", self.shell, self.chat_pane(A), self.shell),
                   self.saved_window("desk", "two", self.chat_pane(B))])
        code, review = self.run_all("-n")
        self.assertEqual(code, 0, review)
        self.assertEqual(review.splitlines(), [
            "Session desk \u00b7 layout not rebuilt (launcher)",
            f"  open via work codex first {self.home}",
            f"  open      codex second {self.home}"])
        self.assertEqual(self.sessions(), set())
        self.assertFalse((self.home / "launched").exists())
        code, out = self.run_all()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines(), [
            "Session desk \u00b7 layout not rebuilt (launcher)",
            f"  opened     codex first {self.home}",
            f"  opened     codex second {self.home}",
            "Restored 1 session"])
        self.assertEqual((self.home / "launched").read_text().splitlines(), ["desk", A])
        self.assertEqual(self.resumed(), [B])
        found = self.panes("=desk", "window_name", "pane_current_command", saved.MARK)
        self.assertEqual(len(found), 2, found)
        self.assertEqual(sorted(line.rsplit("|", 1)[1] for line in found), [f"codex:{A}", f"codex:{B}"])
        self.assertFalse(any(line.startswith(("one|", "two|")) for line in found), found)
        self.assertFalse(self.unrestored())
        self.assertFalse((self.home / "tripped").exists())

    def hold_a_shell_in_front(self, target):
        """Stand in for ps, which some hosts refuse: the one pane's own shell is in front of its terminal."""
        (found,) = self.panes(target, "pane_pid", "pane_tty")
        pid, terminal = found.split("|")
        row = f"{pid} {pid} {pid} {terminal.removeprefix('/dev/')} {'sh':<{len(saved.PS_COLUMNS)}} 1 sh\n"
        real = saved.output

        def output(*words, **options):
            return row if words[:2] == ("ps", "-axo") else real(*words, **options)

        self.enterContext(patch.object(saved, "output", output))

    def test_an_existing_session_with_a_stopped_chat_is_left_alone_and_counts_as_restored(self):
        self.tm("new-session", "-d", "-s", "desk", "-n", "theirs", "-c", str(self.home))
        before = self.panes("=desk", "session_id", "window_name", "pane_id")
        self.hold_a_shell_in_front("=desk")
        # With saved windows the session is one a replace or a rename could take, and its line says so.
        cases = (([self.saved_chat("first", "desk", A)], [self.saved_window("desk", "one", self.shell, self.chat_pane(A), self.shell)],
                  "1 chat not running \u00b7 can be replaced or restored as desk-2"),
                 ([self.saved_chat("first", "desk", A), self.saved_chat("second", "desk", B)], [], "2 chats not running"))
        for chats, windows, stopped in cases:
            with self.subTest(stopped=stopped):
                self.save(chats, windows)
                line = f"Session desk \u00b7 exists \u00b7 {stopped}"
                self.assertEqual(self.run_all("-n"), (0, line + "\n"))
                self.assertEqual(self.run_all(), (0, line + "\nRestored 0 sessions\n"))
                self.assertEqual(self.panes("=desk", "session_id", "window_name", "pane_id"), before)
                self.assertEqual(self.resumed(), [])
                self.assertFalse(self.unrestored())
        self.tm("set-option", "-p", "-t", "=desk:theirs", saved.MARK, f"codex:{A}")
        self.save([self.saved_chat("first", "desk", A)])
        self.assertEqual(self.run_all(), (0, "Session desk \u00b7 exists\nRestored 0 sessions\n"))
        self.assertFalse(self.unrestored())

    def test_a_build_that_fails_part_way_is_removed_and_the_others_go_ahead(self):
        self.tool("quits", "exit 0")
        quits = self.home / "bin" / "quits"
        self.configure(f'[restore.programs]\nquits = ["{quits}"]\n')
        data = self.save([], [self.saved_window("work", "one", self.shell),
                              self.saved_window("work", "two", dict(self.shell, command="quits")),
                              self.saved_window("work", "later", self.shell),
                              self.saved_window("fine", "one", self.shell)])
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            f"Session work \u00b7 failed \u00b7 program {quits} exited during restore",
            "Session fine \u00b7 restored 1 window",
            "Restored 1 session \u00b7 1 failed"])
        self.assertEqual(self.sessions(), {"fine"})
        self.assertTrue(self.unrestored())
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.assertEqual(saved.restore_layout("work", data, False, self.pane, True), 1)
        self.assertIn("check work for partial work", output.getvalue())
        self.assertEqual(self.tm("list-windows", "-t", "=work", "-F", "#{window_name}"), "one")

    def test_a_pane_of_a_dropped_or_repeated_chat_opens_a_shell_and_each_chat_resumes_once(self):
        chats = [self.saved_chat("first", "desk", A), self.saved_chat("twin", "work", A),
                 self.saved_chat("pair", "pair", B), self.saved_chat("copy", "pair", B),
                 self.saved_chat("lone", "loose", C), self.saved_chat("echo", "loose", C)]
        data = self.save(chats, [
            self.saved_window("desk", "one", self.chat_pane(A)),
            self.saved_window("work", "one", self.shell, self.chat_pane(A, self.home), self.shell),
            self.saved_window("pair", "one", self.chat_pane(B), self.chat_pane(B, self.home), self.shell)])
        code, review = self.run_all("-n")
        self.assertEqual(code, 0, review)
        self.assertEqual(review.splitlines(), [
            "Session desk", "  Window one (80x24)", f"    resume codex first  {self.home}",
            "Session work", "  Window one (80x24)", f"    shell  {self.folder}", f"    shell  {self.home}",
            f"    shell  {self.folder}", f"  dropped   codex twin {self.home} \u00b7 same chat as first",
            "Session pair", "  Window one (80x24)", f"    resume codex pair  {self.home}", f"    shell  {self.home}",
            f"    shell  {self.folder}", f"  dropped   codex copy {self.home} \u00b7 same chat as pair",
            "Session loose", f"  open      codex lone {self.home}",
            f"  dropped   codex echo {self.home} \u00b7 same chat as lone"])
        self.assertEqual(self.sessions(), set())
        code, out = self.run_all()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines(), [
            "Session desk \u00b7 restored 1 window",
            "Session work \u00b7 restored 1 window", f"  dropped    codex twin {self.home} \u00b7 same chat as first",
            "Session pair \u00b7 restored 1 window", f"  dropped    codex copy {self.home} \u00b7 same chat as pair",
            "Session loose", f"  opened     codex lone {self.home}",
            f"  dropped    codex echo {self.home} \u00b7 same chat as lone",
            "Restored 4 sessions"])
        self.assertEqual(sorted(self.resumed()), [A, B, C])
        self.assertEqual(self.panes("=work", "pane_current_path", saved.MARK),
                         [f"{self.folder}|", f"{self.home}|", f"{self.folder}|"])
        self.assertEqual(self.panes("=pair", "pane_current_path", saved.MARK),
                         [f"{self.home}|codex:{B}", f"{self.home}|", f"{self.folder}|"])
        for current in self.panes("=work", "pane_current_command"):
            self.assertIn(current, programs.SHELLS)
        self.assertFalse(self.unrestored())
        self.assertFalse((self.home / "tripped").exists())
        self.tm("kill-session", "-t", "=pair")
        once = dict(data, chats=[chat for chat in chats if chat["name"] != "copy"])
        for refused, reason in ((data, "duplicate saved chat"), (once, "unknown or repeated chat reference")):
            output = io.StringIO()
            with contextlib.redirect_stderr(output):
                self.assertEqual(saved.restore_layout("pair", refused, False, self.pane), 1)
            self.assertIn(reason, output.getvalue())
        self.assertNotIn("pair", self.sessions())

    def test_a_pane_of_a_chat_running_elsewhere_opens_a_shell(self):
        self.tm("new-session", "-d", "-s", "moved", "-c", str(self.home))
        self.tm("set-option", "-p", "-t", "=moved:", saved.MARK, f"codex:{A}")
        self.save([self.saved_chat("first", "work", A)],
                  [self.saved_window("work", "one", self.shell, self.chat_pane(A, self.home), self.shell)])
        code, out = self.run_all()
        self.assertEqual((code, out), (0, "Session work \u00b7 restored 1 window\nRestored 1 session\n"))
        self.assertEqual(self.resumed(), [])
        self.assertEqual(self.panes("=work", "pane_current_path", saved.MARK),
                         [f"{self.folder}|", f"{self.home}|", f"{self.folder}|"])
        self.assertFalse(self.unrestored())

    def test_a_chat_that_does_not_open_removes_the_session_this_call_made_and_a_later_run_retries(self):
        self.tool("codex", f'case "$*" in *{B}*) [ -e "$HOME/mended" ] || exit 1;; esac\n'
                           'printf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        absent = dict(self.saved_chat("third", "loose", C), provider="claude")
        self.save([self.saved_chat("first", "loose", A), self.saved_chat("second", "loose", B), absent,
                   dict(absent, name="alone", tmux_session="solo", session_id=B)])
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session loose \u00b7 failed \u00b7 1 chat not opened",
            f"  closed     codex first {self.home}",
            f"  not opened codex second {self.home}",
            f"  no claude  claude third {self.home}",
            "Session solo \u00b7 failed \u00b7 1 chat cannot open",
            f"  no claude  claude alone {self.home}",
            "Restored 0 sessions \u00b7 2 failed"])
        self.assertEqual(self.sessions(), set())
        self.assertTrue(self.unrestored())
        (self.home / "mended").write_text("")
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines()[:3], [
            "Session loose", f"  opened     codex first {self.home}", f"  opened     codex second {self.home}"])
        self.assertEqual(self.resumed(), [A, A, B])
        self.assertEqual(sorted(self.panes("=loose", saved.MARK)), [f"codex:{A}", f"codex:{B}"])

    def test_a_later_chat_that_makes_the_session_after_an_earlier_one_failed_is_removed_too(self):
        self.tool("codex", f'case "$*" in *{A}*) exit 1;; esac\nprintf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        self.save([self.saved_chat("first", "loose", A), self.saved_chat("second", "loose", B)])
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session loose \u00b7 failed \u00b7 1 chat not opened",
            f"  not opened codex first {self.home}",
            f"  closed     codex second {self.home}",
            "Restored 0 sessions \u00b7 1 failed"])
        self.assertEqual(self.sessions(), set())
        self.assertTrue(self.unrestored())

    def test_a_later_chat_makes_the_session_again_when_the_first_chat_took_it_down(self):
        self.tool("codex", f'case "$*" in *{A}*) exit 1;; esac\nprintf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        self.save([self.saved_chat("first", "loose", A), self.saved_chat("second", "loose", B)])
        opened, calls = saved.open_chat, []

        def open_after_the_first_session_closed(chat, *args, **kwargs):
            pane_id = opened(chat, *args, **kwargs)
            calls.append(chat)
            deadline = time.monotonic() + 5
            while len(calls) == 1 and saved.session_alive("=loose") and time.monotonic() < deadline:
                time.sleep(0.05)
            return pane_id

        with patch.object(saved, "open_chat", open_after_the_first_session_closed):
            code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session loose \u00b7 failed \u00b7 1 chat not opened",
            f"  not opened codex first {self.home}",
            f"  closed     codex second {self.home}",
            "Restored 0 sessions \u00b7 1 failed"])
        self.assertEqual(self.sessions(), set())

    def test_a_launcher_session_with_a_chat_that_does_not_open_is_removed(self):
        self.tool("codex", f'case "$*" in *{B}*) exit 1;; esac\nprintf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        self.tool("launch", 'tmux new-session -d -s "$1" /bin/sleep 60 || exit 1')
        self.configure(f'[restore.launchers]\nwork = "{self.home}/bin/launch {{name}} {{session_id}}"\n')
        self.save([self.saved_chat("first", "desk", A, launcher="work"), self.saved_chat("second", "desk", B)])
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session desk \u00b7 failed \u00b7 1 chat not opened",
            f"  closed     codex first {self.home}",
            f"  not opened codex second {self.home}",
            "Restored 0 sessions \u00b7 1 failed"])
        self.assertEqual(self.sessions(), set())
        self.assertTrue(self.unrestored())

    def test_a_session_a_failed_launcher_left_is_removed_and_a_later_run_retries(self):
        self.tool("codex", 'printf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        self.tool("launch", 'tmux new-session -d -s "$1" /bin/sleep 60 || exit 1\n[ -e "$HOME/mended" ] || exit 3')
        self.configure(f'[restore.launchers]\nwork = "{self.home}/bin/launch {{name}} {{session_id}}"\n')
        self.save([self.saved_chat("first", "desk", A, launcher="work"), self.saved_chat("second", "desk", B)])
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session desk \u00b7 failed \u00b7 2 chats not opened",
            f"  not opened codex first {self.home} \u00b7 launcher exited 3",
            f"  not opened codex second {self.home}",
            "Restored 0 sessions \u00b7 1 failed"])
        self.assertEqual(self.sessions(), set())
        self.assertEqual(self.resumed(), [])
        self.assertTrue(self.unrestored())
        (self.home / "mended").write_text("")
        code, out = self.run_all()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines()[-1], "Restored 1 session")
        self.assertEqual(self.resumed(), [B])
        self.assertEqual(self.sessions(), {"desk"})
        self.assertFalse(self.unrestored())

    def test_a_session_a_launcher_left_before_it_timed_out_is_removed(self):
        self.tool("launch", 'tmux new-session -d -s "$1" /bin/sleep 60 || exit 1\nexec /bin/sleep 30')
        self.configure(f'[restore.launchers]\nwork = "{self.home}/bin/launch {{name}} {{session_id}}"\n')
        self.save([self.saved_chat("first", "desk", A, launcher="work")])
        with patch.object(saved, "LAUNCHER_TIMEOUT", 2):
            code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session desk \u00b7 failed \u00b7 1 chat not opened",
            f"  not opened codex first {self.home} \u00b7 launcher timed out",
            "Restored 0 sessions \u00b7 1 failed"])
        self.assertEqual(self.sessions(), set())
        self.assertTrue(self.unrestored())

    def test_a_launcher_session_whose_chat_pane_ends_is_removed_though_another_window_lives(self):
        self.tool("launch", 'tmux new-session -d -s "$1" /bin/sleep 0.5 || exit 1\n'
                            'tmux new-window -d -t "=$1:" /bin/sleep 60')
        self.configure(f'[restore.launchers]\nwork = "{self.home}/bin/launch {{name}} {{session_id}}"\n')
        self.save([self.saved_chat("first", "desk", A, launcher="work")])
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            "Session desk \u00b7 failed \u00b7 1 chat not opened",
            f"  not opened codex first {self.home}",
            "Restored 0 sessions \u00b7 1 failed"])
        self.assertEqual(self.sessions(), set())
        self.assertTrue(self.unrestored())

    def test_a_session_of_anothers_making_survives_chats_that_do_not_open(self):
        self.tool("codex", 'printf "%s\\n" "$@" >> "$HOME/argv"\nexec /bin/sleep 60')
        self.tool("launch", 'tmux new-session -d -s "$1" /bin/sleep 60 || exit 1')
        self.configure(f'[restore.launchers]\nwork = "{self.home}/bin/launch {{name}} {{session_id}}"\n')
        chats = [self.saved_chat("first", "loose", A), self.saved_chat("second", "loose", B),
                 self.saved_chat("third", "desk", C, launcher="work")]

        def taken(by):
            """Run a restore in which someone else makes each session just before `by` is first called for it."""
            self.save(chats)
            real, seen = getattr(saved, by), set()

            def late(*args, **more):
                found = args[0]
                name = (found[0] if isinstance(found, list) else found)["tmux_session"]
                if name not in seen:
                    seen.add(name)
                    self.tm("new-session", "-d", "-s", name, "-c", str(self.home), "/bin/sleep", "60")
                return real(*args, **more)

            with patch.object(saved, by, late):
                return self.run_all()

        for by, note in (("open_session_chats", ""), ("open_chat", " \u00b7 check loose for partial work")):
            with self.subTest(by=by):
                code, out = taken(by)
                self.assertEqual(code, 1, out)
                self.assertEqual(out.splitlines()[0], "Session loose \u00b7 failed \u00b7 2 chats not opened" + note)
                self.assertEqual(out.splitlines()[-1], "Restored 0 sessions \u00b7 2 failed")
                self.assertEqual(self.sessions(), {"loose", "desk"})
                self.assertEqual(self.panes("=loose", "pane_current_command"), ["sleep"])
                self.assertEqual(self.panes("=desk", "pane_current_command"), ["sleep"])
                self.assertEqual(self.resumed(), [])
                self.assertTrue(self.unrestored())
                self.tm("kill-server")

    def test_a_command_session_runs_its_settings_words_in_the_first_folder_or_at_home(self):
        probe = self.probe("rebuild")
        self.tool("builds", 'tmux new-window -d -t "=keeps:" -n built /bin/sleep 60')
        self.tool("quits", "exit 0")
        bin = self.home / "bin"
        self.configure(f'[restore.sessions]\nlogs = ["{probe}", "one ; literal", "#{{session_name}}"]\n'
                       f'keeps = ["{bin}/builds"]\n"gone-*" = ["{bin}/quits"]\n')
        gone = dict(self.shell, folder=str(self.home / "absent"), command="rm -rf $HOME")
        self.save([], [self.saved_window("logs", "main", gone, self.shell, self.shell),
                       self.saved_window("logs", "more", self.shell),
                       self.saved_window("keeps", "main", self.shell),
                       self.saved_window("gone-1", "main", self.shell)])
        words = f"{probe} one ; literal #{{session_name}}"
        code, review = self.run_all("-n")
        self.assertEqual((code, review.splitlines()), (0, [
            f"Session logs \u00b7 command {words}", f"Session keeps \u00b7 command {bin}/builds",
            f"Session gone-1 \u00b7 command {bin}/quits"]))
        self.assertEqual(self.sessions(), set())
        code, out = self.run_all()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines(), [
            f"Session logs \u00b7 command {words}", f"Session keeps \u00b7 command {bin}/builds",
            f"Session gone-1 \u00b7 failed \u00b7 command {bin}/quits exited during restore",
            "Restored 2 sessions \u00b7 1 failed"])
        self.assertEqual(self.seen(probe), [str(self.home), "one ; literal", "#{session_name}"])
        self.assertEqual(self.sessions(), {"logs", "keeps"})
        self.assertEqual(len(self.panes("=logs", "pane_id")), 1)
        self.assertEqual(self.panes("=keeps", "window_name"), ["built"])
        self.assertTrue(self.unrestored())
        self.assertFalse((self.home / "tripped").exists())
        self.tm("kill-server")
        Path(str(probe) + ".out").unlink()
        self.save([], [self.saved_window("logs", "main", self.shell)])
        self.assertEqual(self.run_all()[0], 0)
        self.assertEqual(self.seen(probe), [str(self.folder), "one ; literal", "#{session_name}"])

    def test_a_session_that_appears_after_the_review_is_left_alone(self):
        self.probe("rebuild")
        saves = dict(layout=([], [self.saved_window("work", "one", self.shell, self.shell, self.shell)]),
                     chats=([self.saved_chat("first", "work", A)], []),
                     command=([], [self.saved_window("work", "one", self.shell)]))
        for kind, (chats, windows) in saves.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.sessions(), set())
                self.configure(f'[restore.sessions]\nwork = ["{self.home}/bin/rebuild"]\n' if kind == "command" else "")
                self.save(chats, windows)
                code, review = self.run_all("-n")
                self.assertEqual(code, 0, review)
                self.assertNotIn("exists", review)
                self.tm("new-session", "-d", "-s", "work", "-n", "theirs", "-c", str(self.home))
                before = self.panes("=work", "session_id", "window_name", "pane_id")
                code, out = self.run_all()
                self.assertEqual(code, 0, out)
                self.assertEqual(out.splitlines()[0].split(" \u00b7 ")[:2], ["Session work", "exists"])
                self.assertEqual(out.splitlines()[-1], "Restored 0 sessions")
                self.assertEqual(self.panes("=work", "session_id", "window_name", "pane_id"), before)
                # The name is taken after this call planned the session: tmux refuses it, and what is there stays.
                with patch.object(saved, "live_marks", return_value=(set(), {})):
                    code, out = self.run_all()
                self.assertEqual(code, 1, out)
                self.assertIn("Session work \u00b7 failed \u00b7 ", out.splitlines()[0])
                self.assertEqual(out.splitlines()[-1], "Restored 0 sessions \u00b7 1 failed")
                self.assertEqual(self.panes("=work", "session_id", "window_name", "pane_id"), before)
                self.assertEqual(self.resumed(), [])
                self.tm("kill-server")
        self.assertFalse(Path(str(self.home / "bin" / "rebuild") + ".out").exists())

    def test_unfit_settings_stop_before_anything_is_built_and_an_empty_save_restores_nothing(self):
        self.assertEqual(self.run_all(), (0, "No saved sessions\nRestored 0 sessions\n"))
        self.assertEqual(self.run_all("-n"), (0, "No saved sessions\n"))
        self.save([self.saved_chat("first", "work", A)], [self.saved_window("fine", "one", self.shell)])
        for text, named in (("[bad", "config.toml"),
                            (f'[restore.sessions]\nother = ["{self.home}/bin/absent"]\n', "restore.sessions.other"),
                            (f'[restore.programs]\nother = ["{self.home}/bin/absent"]\n', "restore.programs.other")):
            self.configure(text)
            for args in ([], ["-n"]):
                with self.subTest(text=text, args=args):
                    code, out = self.run_all(*args)
                    self.assertEqual(code, 1, out)
                    self.assertIn("Cannot restore: check configuration with cat-herdr config --check", out)
                    self.assertIn(named, out)
        self.assertEqual(self.sessions(), set())
        self.assertEqual(self.resumed(), [])
        self.configure("")
        self.save([], [self.saved_window("broken", "one", dict(self.shell, folder=str(self.home / "absent")))])
        self.assertEqual(self.run_all("-n"), (
            0, f"Session broken \u00b7 cannot be rebuilt \u00b7 folder unavailable: {self.home / 'absent'}\n"))

    def test_checkout_launchers_review_and_restore_a_whole_save(self):
        probe = self.probe("editor")
        self.configure(f'[restore.programs]\neditor = ["{probe}", "-S"]\n\n[restore.sessions]\n"preview-*" = "skip"\n')
        self.save([self.saved_chat("first", "work", A), self.saved_chat("lone", "loose", B)],
                  [self.saved_window("work", "one", dict(self.shell, command="editor"), self.chat_pane(A), self.shell),
                   self.saved_window("preview-web", "one", self.shell)])
        review = ["Session work", "  Window one (80x24)", f"    run {probe}  {self.folder}",
                  f"    resume codex first  {self.home}", f"    shell  {self.folder}",
                  "Session preview-web \u00b7 skipped by settings (preview-*)",
                  "Session loose", f"  open      codex lone {self.home}"]
        for launcher in ("cat-herdr", "als"):
            with self.subTest(launcher=launcher):
                command = [sys.executable, "-B", str(ROOT / launcher)]
                run = lambda *words: subprocess.run([*command, *words], capture_output=True, text=True, timeout=30)
                listed = run("--help").stdout
                self.assertIn("  cat-herdr restore --all [--from N] [-n|--dry-run]\n", listed)
                self.assertIn("  restore --all [--from N] [-n|--dry-run]\n", listed)
                refused = run("restore", "--all", "work")
                self.assertEqual(refused.returncode, 2)
                self.assertTrue(refused.stderr.rstrip().endswith(USAGE_END))
                shown = run("restore", "--all", "-n")
                self.assertEqual((shown.returncode, shown.stdout.splitlines()), (0, review), shown.stderr)
                self.assertEqual(self.sessions(), set())
                self.assertEqual(self.seen(probe)[:0] + self.resumed(), [])
                done = run("restore", "--all")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.splitlines(), [
                    "Session work \u00b7 restored 1 window", "Session preview-web \u00b7 skipped by settings (preview-*)",
                    "Session loose", f"  opened     codex lone {self.home}", "Restored 2 sessions \u00b7 1 skipped"])
                self.assertEqual(self.sessions(), {"work", "loose"})
                self.assertEqual(self.seen(probe), [str(self.folder), "-S"])
                self.assertEqual(sorted(self.resumed()), [A, B])
                self.assertFalse(self.unrestored())
                again = run("restore", "--all")
                self.assertEqual((again.returncode, again.stdout.splitlines()[-1]), (0, "Restored 0 sessions \u00b7 1 skipped"))
                self.assertEqual(sorted(self.resumed()), [A, B])
                self.tm("kill-server")
                Path(str(probe) + ".out").unlink()
                (self.home / "argv").unlink()
                saved.write_save(saved.save_path(), dict(saved.load_save(saved.save_path()), tmux_server=ELSEWHERE))


if __name__ == "__main__":
    unittest.main()

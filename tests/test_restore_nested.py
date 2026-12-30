import contextlib
import io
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
    from . import test_restore_layout as layout
else:
    import test_restore_layout as layout

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import als_tmux, saved
from src.cat_herdr import saved as checkout_saved

SHELLS = ("sh", "bash", "dash", "zsh")
NEEDS_TERMINAL = "needs an interactive terminal"


def shows(name, **more):
    return dict(command="tmux", shows=name, **more)


class PaneRunnerTests(unittest.TestCase):
    def test_the_runner_reads_its_words_as_arguments_and_never_as_script(self):
        with tempfile.TemporaryDirectory() as folder:
            hostile = ["a b; touch tripped", "$(touch tripped)", "`touch tripped`", "'", '"', "x;"]
            argv = als_tmux.then_login_shell(["/bin/echo", *hostile], "/bin/echo")
            self.assertEqual(argv[:5], ["/bin/sh", "-c", als_tmux.RUN_THEN_SHELL, "sh", "/bin/echo"])
            ran = subprocess.run(argv, capture_output=True, text=True, cwd=folder, timeout=10)
            self.assertEqual(ran.stdout, " ".join(hostile) + "\n-l\n")
            self.assertEqual(os.listdir(folder), [])

    def test_the_login_shell_follows_a_program_that_fails_or_is_missing(self):
        for program in (["/bin/sh", "-c", "exit 7"], ["/nonexistent/program"], ["/bin/sh", "-c", "kill -TERM $$"]):
            with self.subTest(program=program):
                ran = subprocess.run(als_tmux.then_login_shell(program, "/bin/echo"), capture_output=True, text=True, timeout=10)
                self.assertEqual((ran.returncode, ran.stdout), (0, "-l\n"))

    def test_a_nested_client_gets_the_socket_the_name_and_the_shell_as_separate_words(self):
        socket, name, shell = "/tmp/it's a socket", "=side notes", "/bin/my shell"
        argv = als_tmux.pane_attach(["tmux", "-S", socket], name, shell)
        self.assertEqual(argv, ["/bin/sh", "-c", als_tmux.RUN_THEN_SHELL, "sh", shell, "env", "-u", "TMUX", "-u",
                                "TMUX_PANE", "tmux", "-S", socket, "attach-session", "-t", name])
        for word in (socket, name, shell, "tmux", "attach"):
            self.assertNotIn(word, als_tmux.RUN_THEN_SHELL)
        with patch.dict(os.environ, {"SHELL": "/bin/zsh"}):
            self.assertEqual(als_tmux.pane_attach(["tmux"], "%7")[4], "/bin/zsh")
        with patch.dict(os.environ, {"SHELL": ""}):
            self.assertEqual(als_tmux.pane_attach(["tmux"], "%7")[4], "/bin/sh")


class DashboardCommandTests(unittest.TestCase):
    def test_each_entry_point_starts_its_own_dashboard(self):
        self.assertEqual(saved.dashboard_command(),
                         [sys.executable, "-I", "-c", saved.DASHBOARD_START, str(ROOT / "src"), "--dash"])
        self.assertEqual(checkout_saved.dashboard_command(), [sys.executable, "-E", str(ROOT / "cat-herdr"), "--dash"])

    def test_a_file_in_the_pane_folder_is_never_imported(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / "pane"
            folder.mkdir()
            for name in ("cat_herdr", "als_pane", "als_tmux", "json", "os", "runpy", "site", "sitecustomize", "usercustomize"):
                (folder / f"{name}.py").write_text(f"open({str(Path(home) / 'loaded')!r}, 'a').write({name!r})\n")
            # A pane inherits no PYTHONPATH, and one that named its own folder must not count either.
            env = dict(HOME=home, PATH="/usr/bin:/bin", PYTHONPATH=".")
            for module in (saved, checkout_saved):
                with self.subTest(module=module.__name__):
                    python, *words = module.dashboard_command()
                    ran = subprocess.run([python, "-B", *words], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                         capture_output=True, text=True, timeout=30)
                    self.assertEqual(ran.returncode, 1, ran.stderr)
                    self.assertIn(NEEDS_TERMINAL, ran.stderr)
                    self.assertFalse((Path(home) / "loaded").exists())


class NestedCase(unittest.TestCase):
    tool = layout.LayoutTests.tool
    close_server = layout.LayoutTests.close_server
    tm = layout.LayoutTests.tm

    def setUp(self):
        self.real = shutil.which("tmux")
        layout.LayoutTests.setUp(self)
        self.here = str(self.folder)

    def saved_window(self, session, *panes, title="one"):
        code = {1: layout.SINGLE, 3: layout.NESTED}[len(panes)]
        return dict(session=session, window=title, layout=code,
                    panes=[dict(dict(folder=self.here, command="sh"), **pane) for pane in panes])

    def save(self, *windows, chats=()):
        data = dict(version=1, saved_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), tmux_server="elsewhere:9",
                    chats=list(chats), not_saved=[], windows=list(windows))
        saved.write_save(saved.save_path(), data)
        return data

    def configure(self, text):
        path = saved.config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_restore(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            code = saved.restore_command(list(args), self.pane)
        return code, output.getvalue().splitlines()

    def live(self, name):
        self.tm("new-session", "-d", "-s", name, "-c", str(self.home), "/bin/sleep", "60")

    def clients(self):
        """{(session, pane index): the session that the tmux client in that pane shows}."""
        panes = [line.split("|") for line in
                 self.tm("list-panes", "-a", "-F", "#{pane_tty}|#{session_name}|#{pane_index}").splitlines()]
        found = dict(line.split("|", 1) for line in
                     self.tm("list-clients", "-F", "#{client_tty}|#{client_session}").splitlines())
        return {(session, int(index)): found[terminal] for terminal, session, index in panes if terminal in found}

    def until(self, ready, seconds=8):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if ready():
                return True
            time.sleep(.05)
        return ready()

    def titles(self, lines):
        return [line.split(" \u00b7 ")[0] for line in lines if line.startswith("Session ")]


class NestedPlanTests(NestedCase):
    """What a pane that showed a session or ran the dashboard becomes, decided without building anything."""

    def test_the_fields_are_read_in_the_order_of_the_table(self):
        ident = "11111111-2222-4333-8444-555555555555"
        chat = dict(provider="codex", session_id=ident, tmux_session="desk", folder=str(self.home), name="draft")
        panes = [dict(command="codex", chat=f"codex:{ident}", dashboard=True, shows="work"),
                 dict(command="editor", dashboard=True, shows="work"), dict(command="editor", shows="work"),
                 dict(command="editor", dashboard="true"), dict(command="editor", dashboard=1), dict(command="editor")]
        data = dict(chats=[chat], windows=[self.saved_window("desk", pane, title=f"w{at}") for at, pane in enumerate(panes)])
        recipes = dict(editor=("/bin/echo",))
        found = [window.panes[0] for window in saved.layout_windows("desk", data, recipes)]
        self.assertEqual(found, [
            saved.LayoutPane(str(self.home), chat), saved.LayoutPane(self.here, None, dashboard=True),
            saved.LayoutPane(self.here, None, shows="work"), *[saved.LayoutPane(self.here, None, ("/bin/echo",))] * 3])
        self.assertEqual([pane.attaches for pane in found], [False, False, True, False, False, False])

    def test_an_unsafe_name_is_a_shell_and_is_never_printed(self):
        unsafe = ["x; touch tripped", "", " work", "work ", "-t", "a:b", "a.b", "$1", "=work", "#{pane_id}", "a\nb", "a\tb",
                  None, 7, True, ["work"], dict(name="work")]
        data = dict(chats=[], windows=[self.saved_window("desk", dict(command="tmux", shows=name), title=f"w{at}")
                                       for at, name in enumerate(unsafe)])
        with patch.object(saved, "live_shows") as read:
            windows = saved.settle_shows(dict(desk=saved.layout_windows("desk", data, dict(tmux=("/bin/echo",)))))["desk"]
        read.assert_not_called()
        self.assertEqual([window.panes[0] for window in windows],
                         [saved.LayoutPane(self.here, None, shows="", reason="unsafe session name")] * len(unsafe))
        self.assertEqual(set(saved.unattached_lines(windows)), {f"  shell  {self.here} \u00b7 unsafe session name"})
        self.assertEqual([line for line in saved.layout_preview(windows) if "Window" not in line],
                         [f"    shell  {self.here} \u00b7 unsafe session name"] * len(unsafe))
        for name in ("work", "side notes", "a-b", "_x", "9", "caf\u00e9"):
            self.assertTrue(saved.safe_session_name(name), name)

    def settle(self, links, sessions=("work", "notes"), **more):
        windows = saved.layout_windows("desk", dict(chats=[], windows=[self.saved_window("desk", shows("notes"))]))
        live = saved.LiveShows("/tmp/socket", frozenset(sessions), links, {}, frozenset())
        with patch.object(saved, "live_shows", return_value=live):
            return saved.settle_shows(dict(desk=windows), **more)["desk"][0].panes[0]

    def test_a_loop_closed_by_a_live_client_is_refused(self):
        # tmux says that notes shows work and work shows desk, as it can once desk appears after its name was found free.
        self.assertEqual(self.settle(dict(notes={"work"}, work={"desk"})).reason, "would show itself")
        self.assertEqual(self.settle(dict(notes={"desk"})).reason, "would show itself")
        # A client that this restore started a moment ago counts although tmux does not list it yet.
        self.assertEqual(self.settle(dict(notes={"work"}), made=dict(work=("desk",))).reason, "would show itself")
        open_chain = self.settle(dict(notes={"work"}, work={"other"}))
        self.assertEqual((open_chain.attaches, open_chain.socket), (True, "/tmp/socket"))
        self.assertEqual(self.settle({}, sessions=("work",)).reason, "session notes missing")
        self.assertTrue(self.settle({}, sessions=("work",), coming={"notes"}).attaches)

    def test_clients_that_cannot_be_read_attach_nothing_and_come_before_a_missing_session(self):
        for failure in (saved.LayoutError("tmux list-clients failed"), saved.LayoutError("cannot read tmux list-panes")):
            windows = saved.layout_windows("desk", dict(chats=[], windows=[
                self.saved_window("desk", shows("notes"), shows("desk"), shows("gone"), title="main")]))
            with patch.object(saved, "live_shows", side_effect=failure):
                panes = saved.settle_shows(dict(desk=windows))["desk"][0].panes
            self.assertEqual([pane.reason for pane in panes], ["could not read tmux clients"] * 3)

    def test_a_listing_that_cannot_be_read_for_certain_is_an_error(self):
        def tmux(panes, clients):
            def answer(*words, **options):
                fence = words[-1].split("\t")[0]
                return "\n".join(line.replace("F", fence) for line in (panes if words[0] == "list-panes" else clients))
            return answer

        good = ["F\t/tmp/s\t%1\t/dev/ttys001\twork\tF", "F\t/tmp/s\t%2\t/dev/ttys002\tnotes\tF"]
        with patch.object(saved, "layout_tmux", side_effect=tmux(good, ["F\t/dev/ttys001\tnotes\tF", "F\t/dev/pts/9\twork\tF"])):
            live = saved.live_shows()
        self.assertEqual(live, saved.LiveShows("/tmp/s", frozenset({"work", "notes"}), dict(work={"notes"}),
                                               {"%1": "/dev/ttys001", "%2": "/dev/ttys002"},
                                               frozenset({("/dev/ttys001", "notes"), ("/dev/pts/9", "work")})))
        for panes, clients in ((good, ["F\t/dev/ttys001\tnotes"]), (good, ["/dev/ttys001\tnotes\tF"]),
                               (good, ["F\t/dev/ttys001\tno\ttes\tF"]), ([good[0], "F\t/tmp/other\t%2\t/dev/ttys002\tnotes\tF"], []),
                               (["F\trelative\t%1\t/dev/ttys001\twork\tF"], []), (["F\t/tmp/s;\t%1\t/dev/ttys001\twork\tF"], [])):
            with self.subTest(panes=panes, clients=clients), \
                    patch.object(saved, "layout_tmux", side_effect=tmux(panes, clients)):
                self.assertRaises(saved.LayoutError, saved.live_shows)
        with patch.object(saved, "layout_tmux", return_value="") as asked:
            self.assertEqual(saved.live_shows(), saved.LiveShows("", frozenset(), {}, {}, frozenset()))
        self.assertEqual([call.args[0] for call in asked.call_args_list], ["list-panes"])

    def review(self, *windows):
        self.save(*windows)
        code, lines = self.run_restore("--all", "-n")
        self.assertEqual(code, 0, lines)
        return lines

    def test_a_save_without_the_fields_keeps_its_order_and_reads_no_clients(self):
        names = ["zeta", "desk", "alpha", "notes"]
        with patch.object(saved, "live_shows") as read:
            lines = self.review(*(self.saved_window(name, {}) for name in names))
        self.assertEqual(self.titles(lines), [f"Session {name}" for name in names])
        self.assertEqual(lines[1:3], ["  Window one (80x24)", f"    shell  {self.here}"])
        read.assert_not_called()

    def test_two_sessions_with_dashboards_come_last_in_save_order(self):
        dashboard = dict(command="Python", dashboard=True)
        lines = self.review(self.saved_window("first", dashboard), self.saved_window("desk", {}), self.saved_window("second", {}, dashboard, {}),
                            self.saved_window("notes", {}), self.saved_window("marked", dict(command="Python", dashboard="yes")))
        self.assertEqual(self.titles(lines), [f"Session {name}" for name in ("desk", "notes", "marked", "first", "second")])
        self.assertEqual(lines.count(f"    dashboard  {self.here}"), 2)

    def test_a_dashboard_session_shown_by_a_third_through_a_second_is_built_first(self):
        dashboard = dict(command="Python", dashboard=True)
        for order in (("board", "second", "third", "plain"), ("third", "plain", "second", "board")):
            with self.subTest(order=order):
                panes = dict(board=[dashboard], second=[shows("board")], third=[shows("second")], plain=[{}])
                lines = self.review(*(self.saved_window(name, *panes[name]) for name in order))
                self.assertEqual(self.titles(lines), ["Session board", "Session second", "Session third", "Session plain"])
                self.assertIn(f"    attach board  {self.here}", lines)
                self.assertIn(f"    attach second  {self.here}", lines)

    def test_the_review_of_a_loop_of_three_refuses_the_link_saved_last(self):
        lines = self.review(self.saved_window("desk", shows("work")), self.saved_window("work", shows("notes")),
                            self.saved_window("notes", shows("desk")))
        self.assertEqual(lines, [
            "Session notes", "  Window one (80x24)", f"    shell  {self.here} \u00b7 would show itself",
            "Session work", "  Window one (80x24)", f"    attach notes  {self.here}",
            "Session desk", "  Window one (80x24)", f"    attach work  {self.here}"])

    def test_the_summaries_count_the_panes_not_attached(self):
        results = [saved.AllResult("desk", saved.RESTORED, [], 2), saved.AllResult("notes", saved.FAILED, []),
                   saved.AllResult("work", saved.RESTORED, [], 1, ("desk",)), saved.AllResult("spare", saved.SKIPPED, [])]
        self.assertEqual(saved.all_summary(results), "Restored 2 sessions \u00b7 1 skipped \u00b7 1 failed \u00b7 3 not attached")
        self.assertEqual(saved.all_summary(results[1:2]), "Restored 0 sessions \u00b7 1 failed")
        windows = saved.layout_windows("desk", dict(chats=[], windows=[self.saved_window("desk", {}), self.saved_window("desk", {}, title="two")]))
        self.assertEqual(saved.layout_summary("desk", windows), "Restored 2 windows in detached session desk")
        refused = [windows[0]._replace(panes=[saved.LayoutPane(self.here, None, shows="work", reason="would show itself")])]
        self.assertEqual(saved.layout_summary("desk", refused), "Restored 1 window in detached session desk \u00b7 1 not attached")


class NestedBuildTests(NestedCase):
    """Rebuilt sessions on a tmux server of the test's own, reached through the wrapper that names its socket."""

    def test_a_loop_of_three_sessions_attaches_all_but_the_link_that_closes_it(self):
        self.save(self.saved_window("desk", shows("work")), self.saved_window("work", shows("notes")), self.saved_window("notes", shows("desk")))
        code, lines = self.run_restore("--all")
        self.assertEqual(code, 0, lines)
        self.assertEqual(lines, [
            "Session notes \u00b7 restored 1 window", f"  shell  {self.here} \u00b7 would show itself",
            "Session work \u00b7 restored 1 window", "Session desk \u00b7 restored 1 window",
            "Restored 3 sessions \u00b7 1 not attached"])
        self.assertEqual(self.clients(), {("desk", 0): "work", ("work", 0): "notes"})

    def test_a_target_that_failed_or_was_skipped_is_missing_and_one_a_command_made_is_attached(self):
        self.tool("flaky", "exit 1")
        self.configure(f'[restore.programs]\nflaky = ["{self.home}/bin/flaky"]\n'
                       '[restore.sessions]\nviewer = "skip"\nbuilt = ["/bin/sleep", "60"]\n')
        self.save(self.saved_window("desk", shows("broken"), shows("viewer"), shows("built")),
                  self.saved_window("broken", dict(command="flaky")), self.saved_window("viewer", {}), self.saved_window("built", {}))
        code, review = self.run_restore("--all", "-n")
        self.assertEqual(code, 0, review)
        self.assertEqual(self.titles(review), ["Session broken", "Session built", "Session desk", "Session viewer"])
        self.assertEqual(review[review.index("Session desk") + 2:][:3], [
            f"    attach broken  {self.here}", f"    shell  {self.here} \u00b7 session viewer missing",
            f"    attach built  {self.here}"])
        code, lines = self.run_restore("--all")
        self.assertEqual(code, 1, lines)
        self.assertTrue(lines[0].startswith("Session broken \u00b7 failed \u00b7 "), lines)
        self.assertEqual(lines[1:], [
            "Session built \u00b7 command /bin/sleep 60", "Session desk \u00b7 restored 1 window",
            f"  shell  {self.here} \u00b7 session broken missing", f"  shell  {self.here} \u00b7 session viewer missing",
            "Session viewer \u00b7 skipped by settings (viewer)",
            "Restored 2 sessions \u00b7 1 skipped \u00b7 1 failed \u00b7 2 not attached"])
        self.assertEqual(self.clients(), {("desk", 2): "built"})
        self.assertEqual(set(self.tm("list-sessions", "-F", "#{session_name}").splitlines()), {"built", "desk"})

    def test_a_slow_client_is_reported_and_still_attaches(self):
        self.tool("tmux", f'case " $* " in *" attach-session "*) /bin/sleep 2 ;; esac\n'
                          f'exec {shlex.quote(self.real)} -f /dev/null -S "$HOME/socket" "$@"')
        self.live("work")
        self.save(self.saved_window("desk", shows("work")))
        with patch.object(saved, "CLIENT_WAIT", .5):
            code, lines = self.run_restore("--layout", "desk")
        self.assertEqual(code, 0, lines)
        self.assertEqual(lines, [f"  shell  {self.here} \u00b7 could not attach work",
                                 "Restored 1 window in detached session desk \u00b7 1 not attached"])
        self.assertTrue(self.until(lambda: self.clients() == {("desk", 0): "work"}), self.clients())

    def test_a_folder_with_a_hash_holds_the_client_the_dashboard_and_the_shells_they_leave(self):
        self.assertIn("#", self.here)
        self.tool("board", 'printf "%s\\n" "$PWD" "$@" > "$HOME/board.out"')
        self.live("work")
        self.save(self.saved_window("desk", shows("work"), dict(command="Python", dashboard=True), {}))
        command = [str(self.home / "bin/board"), "--dash"]
        with patch.object(saved, "dashboard_command", return_value=command):
            code, review = self.run_restore("--layout", "desk", "-n")
            self.assertEqual(review[2:], [f"    attach work  {self.here}", f"    dashboard  {self.here}", f"    shell  {self.here}"])
            code, lines = self.run_restore("--layout", "desk")
        self.assertEqual((code, lines), (0, ["Restored 1 window in detached session desk"]))
        self.assertEqual(self.clients(), {("desk", 0): "work"})
        self.assertTrue(self.until((self.home / "board.out").exists))
        self.assertEqual((self.home / "board.out").read_text().splitlines(), [self.here, "--dash"])

        def panes():
            return self.tm("list-panes", "-t", "=desk:", "-F", "#{pane_current_command}|#{pane_current_path}").splitlines()

        # The dashboard has ended, so its pane is a login shell; the client's pane is one once it is detached.
        self.assertTrue(self.until(lambda: panes()[1].split("|")[0] in SHELLS), panes())
        self.tm("detach-client", "-s", "=work")
        self.assertTrue(self.until(lambda: all(line.split("|")[0] in SHELLS for line in panes())), panes())
        self.assertEqual([line.split("|")[1] for line in panes()], [self.here] * 3)
        self.assertEqual(self.clients(), {})

    def test_a_login_shell_that_cannot_be_run_gives_way_to_sh(self):
        self.tool("noshell", "exit 1")
        broken = self.home / "bin/noshell"
        broken.chmod(0o600)
        self.live("work")
        self.save(self.saved_window("desk", shows("work"), dict(command="Python", dashboard=True), {}))
        for unfit in (str(broken), str(self.home / "absent"), "relative/sh", "/bin/sh;", ""):
            with self.subTest(shell=unfit), patch.dict(os.environ, {"SHELL": unfit}):
                self.assertEqual(saved.login_shell(), "/bin/sh")
        with patch.dict(os.environ, {"SHELL": str(broken)}), \
                patch.object(saved, "dashboard_command", return_value=["/usr/bin/true"]), \
                patch.object(saved, "layout_tmux", wraps=saved.layout_tmux) as asked:
            code, lines = self.run_restore("--layout", "desk")
        self.assertEqual((code, lines), (0, ["Restored 1 window in detached session desk"]))
        started = [call.args[call.args.index(self.here.replace("#", "##")) + 1:] for call in asked.call_args_list
                   if call.args[0] in ("new-session", "split-window")]
        socket = str(self.home / "socket")
        self.assertEqual(started, [
            ("/bin/sh", "-c", als_tmux.RUN_THEN_SHELL, "sh", "/bin/sh", "env", "-u", "TMUX", "-u", "TMUX_PANE",
             "tmux", "-S", socket, "attach-session", "-t", "=work"),
            ("/bin/sh", "-c", als_tmux.RUN_THEN_SHELL, "sh", "/bin/sh", "/usr/bin/true"),
            ("/bin/sh", "-l")])
        self.tm("detach-client", "-s", "=work")
        self.assertTrue(self.until(lambda: self.clients() == {}))
        time.sleep(.3)
        self.assertEqual(len(self.tm("list-panes", "-t", "=desk:", "-F", "#{pane_id}").splitlines()), 3)


if __name__ == "__main__":
    unittest.main()

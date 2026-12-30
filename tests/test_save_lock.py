import contextlib
import fcntl
import json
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
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from cat_herdr import saved

A, B = "a0000000-1111-4111-8111-aaaaaaaaaaaa", "b0000000-2222-4222-8222-bbbbbbbbbbbb"
LIVE = "/tmp/lock socket:77"
LAYOUT = '{"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":0,"I":"%1"}}'
ROUNDS = 25
SAVING = f"""
import sys
sys.path[:0] = [{str(ROOT / "src")!r}]
from cat_herdr import saved
saved.read_inventory = lambda: None
saved.launcher_marks = saved.pane_marks = lambda: {{}}
name = sys.argv[1]
print("ready", flush=True)
sys.stdin.readline()
for number in range({ROUNDS}):
    ident = f"{{name * 8}}-0000-4000-8000-{{number:012d}}"
    row = dict(key=ident, name=name, tmux=dict(session=name, cwd="/srv", source="codex"))
    saved.save_tmux([row], {{ident: dict(source="codex", harness_session_id=ident)}})
"""


def live(*chats):
    """(rows, records) of (session, pane id, session id) chats on the live server."""
    rows, records = [], {}
    for session, pane, ident in chats:
        key = f"tmux:{LIVE}:{pane}:4242"
        rows.append(dict(key=key, name=session, tmux=dict(key=key, pane=pane, session=session, cwd="/srv", source="codex")))
        records[key] = dict(source="codex", harness_session_id=ident)
    return rows, records


def inventory(*sessions):
    return dict(server=LIVE, windows=[
        dict(session=name, window="main", layout=LAYOUT, panes=[dict(id=f"%{number}", folder="/srv", command="zsh")])
        for number, name in enumerate(sessions, 1)])


class SaveLockCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "CODEX_HOME": str(self.home / "codex")}))
        self.path = saved.save_path()

    def lock_is_free(self):
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(directory)

    def sessions(self):
        return [window["session"] for window in saved.load_save(self.path).get("windows", ())]

    def ids(self):
        return [chat["session_id"] for chat in saved.load_save(self.path)["chats"]]


class FailedWindowReadTests(SaveLockCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(saved, "launcher_marks", return_value={}))
        self.enterContext(patch.object(saved, "pane_marks", return_value={}))
        self.read = self.enterContext(patch.object(saved, "read_inventory", return_value=inventory("one")))

    def dashboard(self, *chats):
        auto = saved.DashboardAutosave()
        auto.remember(*live(*chats))
        self.assertEqual(auto.refresh()[1], "")
        return auto

    def due(self, auto, *chats):
        auto.last_attempt = None
        auto.remember(*live(*chats))
        self.assertEqual(auto.refresh()[1], "")

    def test_a_dashboard_alone_still_saves_its_chats(self):
        auto = self.dashboard(("one", "%1", A))
        self.assertEqual(self.sessions(), ["one"])
        self.read.return_value = None
        self.due(auto, ("one", "%1", A), ("two", "%2", B))
        self.assertEqual((self.ids(), self.sessions()), ([A, B], []))
        auto.remember(*live(("two", "%2", B)))
        self.assertEqual(auto.save(), (True, ""))
        self.assertEqual(self.ids(), [B])

    def test_a_read_that_failed_does_not_count_as_having_read_another_dashboards_windows(self):
        auto = self.dashboard(("one", "%1", A))
        self.read.return_value = inventory("one", "two")
        self.dashboard(("one", "%1", A))
        before = self.path.read_bytes()
        self.read.return_value = None
        self.due(auto, ("one", "%1", A))
        self.assertEqual(self.path.read_bytes(), before)
        auto.remember(*live(("one", "%1", A)))
        self.assertEqual(auto.save(), (False, ""))
        self.assertEqual(self.path.read_bytes(), before)

        self.read.return_value = inventory("one", "two", "three")
        self.due(auto, ("one", "%1", A))
        self.assertEqual(self.sessions(), ["one", "two", "three"])

    def test_a_manual_save_writes_although_its_read_failed(self):
        auto = self.dashboard(("one", "%1", A))
        self.dashboard(("one", "%1", A), ("two", "%2", B))
        self.read.return_value = None
        self.assertEqual(auto.manual_save(*live(("one", "%1", A))), "Saved 1 chat")
        self.assertEqual(self.ids(), [A])

    def test_a_write_that_failed_leaves_the_next_save_at_exit_working(self):
        auto = self.dashboard(("one", "%1", A))
        self.read.return_value = inventory("one", "two")
        for failing in ("write_save", "write_history"):
            with self.subTest(failing), patch.object(saved, failing, side_effect=OSError("disk full")):
                self.due_with_error(auto)
            self.assertTrue(self.lock_is_free())
            auto.remember(*live(("one", "%1", A), ("two", "%2", B)))
            self.assertEqual(auto.save(), (True, ""))
            self.assertEqual((self.ids(), self.sessions()), ([A, B], ["one", "two"]))

    def due_with_error(self, auto):
        auto.error_shown = False
        auto.last_attempt = None
        auto.remember(*live(("one", "%1", A)))
        self.assertEqual(auto.refresh()[1], "Could not save chats: disk full")


class ProgramsRunWithTheLockFreeTests(SaveLockCase):
    def test_a_chat_restore_through_a_launcher(self):
        config = self.home / "config" / "cat-herdr" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[restore.launchers]\nexample = "example-launcher {base}"\n', encoding="utf-8")
        chat = dict(provider="codex", session_id=A, tmux_session="desk", folder=str(self.home), name="desk",
                    launcher="example")
        data = dict(version=1, saved_at="2026-12-29T08:00:00Z", tmux_server="elsewhere:9", chats=[chat], not_saved=[])
        with saved.save_lock():
            saved.write_save(self.path, data)
        free = {}

        def run(argv, **options):
            free.setdefault(argv[0], []).append(self.lock_is_free())
            out = f"{LIVE}\n" if argv[1] == "display-message" else "%7\n" if argv[1] == "list-panes" else ""
            return subprocess.CompletedProcess(argv, 0, out, "")

        with patch.object(subprocess, "run", side_effect=run), patch.object(saved.time, "sleep"), \
                patch.object(saved.shutil, "which", side_effect=lambda program: f"/usr/bin/{program}"):
            results = saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual([opened for _, _, opened in results], [True])
        self.assertEqual(free["example-launcher"], [True])
        self.assertEqual(set(free["tmux"]), {True})
        self.assertEqual(saved.load_save(self.path), data)
        self.assertEqual(list(saved.restored_times()), ["elsewhere:9"])

    def test_a_restore_is_recorded_under_the_lock_and_asks_tmux_before_it(self):
        data = dict(version=1, saved_at="2026-12-29T08:00:00Z", tmux_server="elsewhere:9", chats=[], not_saved=[])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        free = []

        def server():
            free.append(self.lock_is_free())
            return LIVE

        write = saved.write_save

        def held(path, record):
            free.append(self.lock_is_free())
            write(path, record)

        with patch.object(saved, "live_server", side_effect=server), patch.object(saved, "write_save", side_effect=held):
            saved.record_restore(data)
        self.assertEqual(free, [True, False])
        self.assertEqual(list(saved.restored_times()), ["elsewhere:9"])

    def test_the_replaced_save_enters_the_history_first_and_under_the_same_lock(self):
        data = dict(version=1, saved_at="2026-12-29T08:00:00Z", tmux_server="elsewhere:9", not_saved=[],
                    chats=[dict(provider="codex", session_id=B, tmux_session="old", folder="/tmp", name="old")])
        with saved.save_lock():
            saved.write_save(self.path, data)
        auto = saved.DashboardAutosave()
        auto.remember(*live(("one", "%1", A)))
        steps, write = [], saved.write_private_json

        def held(path, contents):
            steps.append((path.parent == saved.history_dir(), contents["chats"][0]["session_id"], self.lock_is_free()))
            write(path, contents)

        with patch.object(saved, "write_private_json", side_effect=held):
            self.assertEqual(auto.save(), (True, ""))
        self.assertEqual(steps, [(True, B, False), (False, A, False), (True, A, False)])


class TwoProcessesTests(SaveLockCase):
    def test_no_history_entry_is_lost_while_two_processes_save(self):
        with contextlib.ExitStack() as stack:
            saving = [stack.enter_context(subprocess.Popen(
                [sys.executable, "-B", "-c", SAVING, name], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)) for name in "ab"]
            for process in saving:
                self.assertEqual(process.stdout.readline(), "ready\n")
            for process in saving:
                process.stdin.write("\n")
                process.stdin.flush()
            for process in saving:
                _, errors = process.communicate(timeout=60)
                self.assertEqual((process.returncode, errors), (0, ""))
        entries = saved.history_entries()
        written = sorted(data["chats"][0]["session_id"] for _, data in entries)
        self.assertEqual(written, sorted(f"{name * 8}-0000-4000-8000-{number:012d}"
                                         for name in "ab" for number in range(ROUNDS)))
        self.assertEqual(len(list(saved.history_dir().iterdir())), 2 * ROUNDS)
        newest = {key: value for key, value in entries[0][1].items() if key != "kind"}
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), newest)


if __name__ == "__main__":
    unittest.main()

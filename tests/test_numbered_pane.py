import curses
import importlib
import json
import os
import shlex
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

HEIGHT, WIDTH = 30, 140
DASHBOARDS = ("als_pane", "cat_herdr.als_pane")
OWN, IDLE, NESTED, CHAT = "%9", "%13", "%12", "%7"

# Answers the two lists from world.json and logs every other command. It reaches no server.
FAKE_TMUX = r'''
import json, os, re, sys
home = os.environ["FAKE_HOME"]
world = json.load(open(home + "/world.json"))
args = sys.argv[1:]
named_socket = args[:1] == ["-S"]
if named_socket:
    if args[1] != home + "/socket":
        sys.exit("another server")
    args = args[2:]
if args[0] in ("list-panes", "list-clients"):
    if named_socket:  # The dashboard's own saves name no socket.
        with open(home + "/reads.log", "a") as log:
            log.write(args[0] + "\n")
    for row in world[args[0]]:
        print(re.sub(r"#\{(\w+)\}", lambda hit: row[hit[1]], args[args.index("-F") + 1]))
elif args[0] in ("switch-client", "send-keys", "split-window", "select-pane"):
    with open(home + "/changes.log", "a") as log:
        log.write(json.dumps(args) + "\n")
else:
    sys.exit("unexpected command: " + args[0])
'''
FAKE_PS = r'''
import json, os, sys
sys.stdout.write(json.load(open(os.environ["FAKE_HOME"] + "/world.json"))["ps"])
'''


def pane(ident, left, session="$1", window="@1", top=0, **fields):
    number = ident[1:]
    return dict(dict(pane_dead="0", pane_in_mode="0", pane_synchronized="0", pane_input_off="0"), pane_id=ident,
                pane_top=str(top), pane_left=str(left * 81), pane_tty=f"/dev/ttys{number}", pane_pid="10" + number, session_id=session,
                window_id=window, **fields)


def ps_line(pid, front, comm, args, group=None):
    return f"{pid} {group or pid} {front} ttys0 {comm} 1 {args}\n"


class NumberedPaneTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        (self.home / "bin").mkdir()
        for tool, source in (("tmux", FAKE_TMUX), ("ps", FAKE_PS)):
            script = self.home / f"{tool}.py"
            script.write_text(source, encoding="utf-8")
            launcher = self.home / "bin" / tool
            launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S {shlex.quote(str(script))} "$@"\n')
            launcher.chmod(0o755)
        self.socket = str(self.home / "socket")
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(self.home), "FAKE_HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "PATH": f"{self.home / 'bin'}{os.pathsep}{os.defpath}",
            "TMUX_PANE": OWN, "TMUX": f"{self.socket},1,0"}))
        self.world = {
            "list-panes": [pane(OWN, 0), pane(NESTED, 2), pane(IDLE, 3), pane("%5", 0, "$3", "@4"), pane(CHAT, 0, "$2", "@2")],
            "list-clients": [dict(client_tty="/dev/ttys12", session_id="$3")],
            "ps": ps_line(1013, 1013, "-zsh", "-zsh"),
        }
        self.chat = dict(key="alpha", name="alpha", status="idle",
                         tmux=dict(session="work", socket=self.socket, pane=CHAT, tty="/dev/ttys7", pid=1))

    def log(self, name):
        path = self.home / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def changes(self):
        return [json.loads(line) for line in self.log("changes.log")]

    def save_world(self):
        (self.home / "world.json").write_text(json.dumps(self.world), encoding="utf-8")

    def open(self, number, name="alpha"):
        from cat_herdr import als_pane
        self.save_world()
        return als_pane.open_in_numbered_pane(self.chat, number, name)

    def play(self, module, keys, start, *, runs=()):
        """Press keys once the row that shows `start` is selected; returns the frame after each key."""
        dashboard = importlib.import_module(module)
        self.save_world()
        for name in ("changes.log", "reads.log"):
            (self.home / name).write_text("", encoding="utf-8")
        state = self.stack.enter_context(TemporaryDirectory(dir=self.home))
        screen, cells, frames = Mock(), {}, []
        screen.getmaxyx.return_value = (HEIGHT, WIDTH)
        screen.erase.side_effect = cells.clear

        def paint(y, x, text, *style):
            cells.update({(y, column): char for column, char in enumerate(text, x)})

        def frame():
            return ["".join(cells.get((y, x), " ") for x in range(WIDTH)).rstrip() for y in range(HEIGHT)]

        def drive():
            shown = yield
            if start == "RUNS":
                shown = yield ord("r")
            elif start == "HEADING":
                shown = yield ord("t")
                shown = yield ord("g")
            frames.append(shown)
            for key in keys:
                frames.append((yield ord(key)))
            while True:
                yield ord("q")

        screen.addstr.side_effect = paint
        script = drive()
        next(script)
        screen.getch.side_effect = lambda: script.send(frame())
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=state))
            for method in ("curs_set", "mousemask"):
                stack.enter_context(patch.object(curses, method))
            stack.enter_context(patch.object(curses, "has_colors", return_value=False))
            record = dict(source="codex", project_path=str(self.home))
            for name, value in dict(session_snapshot=lambda *a, **k: ([dict(self.chat)], {"alpha": dict(record)}, ""),
                                    tmux_sessions=lambda *a, **k: ({}, set()), paint_window=lambda *a, **k: {},
                                    active_runs=lambda: [dict(run) for run in runs],
                                    current_alerts=lambda *a, **k: []).items():
                stack.enter_context(patch.object(dashboard, name, side_effect=value))
            dashboard.run(screen)
        self.assertEqual(len(frames), len(keys) + 1, "the dashboard closed early")
        return frames

    def test_control_characters_in_a_name_are_blanked_and_never_typed(self):
        self.assertEqual(self.open(3, "al\x1b[2Jpha\n;x"), "Opened al [2Jpha ;x in pane 3")
        typed, focus = self.changes()
        self.assertEqual(focus, ["select-pane", "-t", IDLE])
        send = ["send-keys", "-t", IDLE]
        attach = f"env -u TMUX -u TMUX_PANE tmux -S {shlex.quote(self.socket)} attach-session -t {CHAT}"
        self.assertEqual(typed, [*send, "C-c", ";", *send, "-l", attach, ";", *send, "Enter"])

    def test_panes_count_from_one_in_reading_order(self):
        # tmux made these down each column: the dashboard, the shell under it, then the nested client top right.
        self.world["list-panes"][:3] = [pane(OWN, 0), pane(IDLE, 0, top=25), pane(NESTED, 1)]
        self.assertEqual(self.open(1), "Pane 1 is Cat Herdr's own")
        self.assertEqual(self.open(2), "Opened alpha in pane 2")
        self.assertEqual(self.changes()[-2:], [["switch-client", "-c", "/dev/ttys12", "-t", CHAT], ["select-pane", "-t", NESTED]])
        self.assertEqual(self.open(3), "Opened alpha in pane 3")
        self.assertEqual((self.changes()[-2][:3], self.changes()[-1]), (["send-keys", "-t", IDLE], ["select-pane", "-t", IDLE]))
        self.assertEqual(self.open(4), "No pane 4 in this window")

    def test_zero_is_typed_as_a_count_only_for_the_n_right_after_it(self):
        for module in DASHBOARDS:
            frames = self.play(module, "0n", "alpha")
            self.assertEqual(frames[1][-1].split()[0], "0")
            self.assertIn("No pane 0 in this window", "\n".join(frames[2]))
            self.assertEqual(self.changes(), [])
        for module in DASHBOARDS:
            before, zero, moved = self.play(module, "0j", "alpha")
            self.assertEqual(zero[-1].split()[0], "0")
            self.assertEqual(moved, self.play(module, "j", "alpha")[1])
            self.assertEqual(self.log("reads.log"), [])
        for module in DASHBOARDS:
            self.assertIn("Opened alpha in pane 3", "\n".join(self.play(module, "03n", "alpha")[-1]))

    def test_a_number_before_n_on_a_repo_heading_changes_nothing(self):
        for module in DASHBOARDS:
            for keys in ("3n", "0n"):
                frames = self.play(module, keys, "HEADING")
                self.assertTrue(any(line.startswith("› ▾") for line in frames[0]), frames[0])
                self.assertEqual(frames[-1], self.play(module, "n", "HEADING")[-1])
                self.assertEqual((self.changes(), self.log("reads.log")), ([], []))

    def test_a_number_before_n_on_a_runs_row_keeps_the_message(self):
        run = dict(key="run-1", repo=str(self.home / "notes"), run_id="run-1", stage="", role="waiting", card_ids=["01-a"])
        for module in DASHBOARDS:
            for keys in ("3n", "0n"):
                frames = self.play(module, keys, "RUNS", runs=[run])
                self.assertTrue(frames[0][0].startswith("RUNS"), frames[0])
                self.assertIn("Select an agent to split", "\n".join(frames[-1]))
                self.assertEqual(frames[-1], self.play(module, "n", "RUNS", runs=[run])[-1])
                self.assertEqual((self.changes(), self.log("reads.log")), ([], []))

    def test_malformed_process_rows_are_passed_over(self):
        junk = "\nnot a row\n12\nx y z ttys0 -zsh 1 -zsh\n1013\n"
        self.world["ps"] = junk + self.world["ps"] + junk
        self.assertEqual(self.open(3), "Opened alpha in pane 3")
        self.assertEqual(len(self.changes()), 2)

    def test_a_process_list_that_does_not_describe_an_idle_shell_refuses(self):
        for listing in ("", "junk\n1013 1013\n", ps_line(1014, 1014, "-zsh", "-zsh"),
                        ps_line(1013, 2013, "-zsh", "-zsh"),                      # the process in front is not listed
                        ps_line(1013, 1013, "-zsh", ""),                          # no arguments told
                        ps_line(1013, 1013, "zsh", "(zsh)"),                      # arguments ps could not read
                        ps_line(1013, 1013, "-zsh", "-zsh", group=1000),
                        ps_line(1013, 1013, "/bin/bash", "/bin/bash -l deploy.sh")):
            with self.subTest(listing=listing):
                self.world["ps"] = listing
                self.assertEqual(self.open(3), "Pane 3 is not at an idle prompt; nothing changed")
        self.assertEqual(self.changes(), [])

    def test_a_chat_in_a_window_linked_into_the_dashboards_session_is_already_here(self):
        # tmux lists a linked window once for each session, and may name either one for the pane.
        for linked in (0, len(self.world["list-panes"])):
            with self.subTest(position=linked):
                panes = list(self.world["list-panes"])
                self.world["list-panes"].insert(linked, pane(CHAT, 0, "$1", "@2"))
                for number in (2, 3):
                    self.assertEqual(self.open(number), "Already in this session; Enter jumps")
                self.world["list-panes"] = panes
        self.assertEqual(self.changes(), [])

    def test_a_nested_client_is_switched_and_mirrors_are_named(self):
        self.assertEqual(self.open(2), "Opened alpha in pane 2")
        self.assertEqual(self.changes(), [["switch-client", "-c", "/dev/ttys12", "-t", CHAT], ["select-pane", "-t", NESTED]])
        self.world["list-clients"] = [dict(client_tty="/dev/ttys12", session_id="$2")]
        self.assertEqual(self.open(3), "Opened alpha in pane 3; pane 2 shows that session too")


if __name__ == "__main__":
    unittest.main()

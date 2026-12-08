import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cat_herdr import als_pane, saved

A, B, C, D = "a0000000-1111-4111-8111-aaaaaaaaaaaa", "b0000000-2222-4222-8222-bbbbbbbbbbbb", \
    "c0000000-3333-4333-8333-cccccccccccc", "d0000000-4444-4444-8444-dddddddddddd"
MARK = "@cat-herdr-chat"


class Tmux:
    """A scripted tmux: sessions by name, panes by id, and every call recorded."""

    def __init__(self, sessions=(), marks=(), closes=(), refuse=()):
        self.sessions, self.marks, self.closes, self.refuse = set(sessions), dict(marks), set(closes), set(refuse)
        self.calls, self.created, self.sleeps = [], [], []

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        words = argv[1:]
        out, code = "", 0
        if words[0] == "list-sessions":
            out = "".join(f"{name}\n" for name in self.sessions)
        elif words[0] == "list-panes" and words[-1] == "#{pane_id}":
            out = "".join(f"{pane}\n" for pane in self.created if pane not in self.closes)
        elif words[0] == "list-panes":
            out = "".join(f"{pane} {mark}\n" for pane, mark in self.marks.items())
        elif words[0] == "display-message":
            out = " sock:1 \n"
        elif words[0] in ("new-session", "new-window"):
            if words[0] == "new-window" and words[words.index("-t") + 1].strip("=:") not in self.sessions:
                return subprocess.CompletedProcess(argv, 1, "", "no session")
            pane = f"%{50 + len(self.created)}"
            self.created.append(pane)
            self.sessions.add(words[words.index("-s") + 1] if words[0] == "new-session" else
                              words[words.index("-t") + 1].strip("=:"))
            out = pane + "\n"
        elif words[0] == "set-option":
            if words[3] in self.refuse:
                return subprocess.CompletedProcess(argv, 1, "", "no")
            self.marks[words[3]] = words[5]
        return subprocess.CompletedProcess(argv, code, out, "")

    def changes(self):
        return [call[1] for call in self.calls if call[1] in ("new-session", "new-window", "set-option")]


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        for name in ("a", "b", "c"):
            (self.home / name).mkdir()
        (self.home / "bin").mkdir()
        for program in ("tmux", "claude", "codex"):
            (self.home / "bin" / program).write_text("#!/bin/sh\n")
            (self.home / "bin" / program).chmod(0o755)
        self.path = self.home / "state" / "cat-herdr" / "saved-chats.json"
        env = patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
                                      "PATH": str(self.home / "bin")})
        env.start()
        self.addCleanup(env.stop)

    def chat(self, provider, ident, session, folder, name):
        return dict(provider=provider, session_id=ident, tmux_session=session, folder=str(self.home / folder), name=name)

    def seed(self, chats, version=1):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(dict(version=version, saved_at="2026-12-01T08:00:00Z", chats=chats, not_saved=[])))

    def tmux(self, **options):
        tmux = Tmux(**options)
        patcher = patch.object(subprocess, "run", side_effect=tmux.run)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = patch.object(saved.time, "sleep", side_effect=tmux.sleeps.append)
        sleeper.start()
        self.addCleanup(sleeper.stop)
        return tmux

    def row(self, name, provider, ident, pane="%1", session=None):
        key = f"tmux:sock:1:{pane}:{4000 + len(name)}"
        pane_info = dict(key=key, pane=pane, session=session or name, pid=4000 + len(name), source=provider, cwd=str(self.home))
        return dict(key=key, name=name, status="idle", tmux=pane_info), {key: dict(source=provider, harness_session_id=ident)}

    def states(self, rows=(), records=None):
        plan = saved.restore_plan(list(rows), records or {})
        return [state for _, state in plan["entries"]]

    def test_plan_states_in_order(self):
        self.seed([self.chat("claude", A, "w", "a", "one"), self.chat("claude", B, "w", "gone", "two"),
                   self.chat("codex", C, "w", "b", "three"), self.chat("claude", D, "w", "c", "four")])
        row, records = self.row("live", "cc", A)
        self.tmux(marks={"%9": f"claude:{D}"})
        self.assertEqual(self.states([row], records), ["running", "no folder", "open", "running"])
        os.remove(self.home / "bin" / "codex")
        os.remove(self.home / "bin" / "claude")
        self.assertEqual(self.states(), ["no claude", "no folder", "no codex", "running"])

    def test_running_by_id_beats_missing_folder(self):
        self.seed([self.chat("claude", A, "w", "gone", "one")])
        row, records = self.row("live", "cc", A)
        self.assertEqual(self.states([row], records), ["running"])

    def test_unreadable_or_other_versions_hold_no_chats(self):
        self.assertEqual(saved.read_save()[1], [])
        self.path.parent.mkdir(parents=True)
        self.path.write_text("not json")
        self.assertEqual(saved.read_save()[1], [])
        self.seed([self.chat("claude", A, "w", "a", "one")], version=2)
        self.assertEqual(saved.read_save()[1], [])
        self.path.write_text(json.dumps(dict(version=1)))
        self.assertEqual(saved.read_save()[1], [])

    def test_malformed_entries_are_skipped(self):
        good = self.chat("claude", A, "w", "a", "one")
        broken = dict(good)
        del broken["folder"]
        self.seed([broken, dict(good, provider="opencode"), "text", good])
        self.assertEqual(saved.read_save()[1], [good])

    def test_no_program_runs_without_chats_or_when_all_are_matched(self):
        tmux = self.tmux()
        self.assertEqual(saved.restore_plan([], {})["entries"], [])
        self.seed([self.chat("claude", A, "w", "a", "one")])
        row, records = self.row("live", "cc", A)
        saved.restore_plan([row], records)
        self.assertEqual(tmux.calls, [])
        saved.restore_plan([], {})
        self.assertEqual(len(tmux.calls), 1)
        self.assertEqual(tmux.calls[0][1:3], ["list-panes", "-a"])

    def test_opening_uses_new_session_then_new_window_and_marks_panes(self):
        self.seed([self.chat("claude", A, "web", "a", "one"), self.chat("codex", B, "web", "b", "two"),
                   self.chat("claude", C, "api", "c", "three")])
        tmux = self.tmux(sessions={"api"})
        results = saved.restore_chats(saved.restore_plan([], {}))
        opened = [call for call in tmux.calls if call[1] in ("new-session", "new-window", "set-option")]
        a, b, c = self.home / "a", self.home / "b", self.home / "c"
        self.assertEqual(opened, [
            ["tmux", "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "web", "-c", str(a), "claude", "--resume", A],
            ["tmux", "set-option", "-p", "-t", "%50", MARK, f"claude:{A}"],
            ["tmux", "new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=web:", "-c", str(b), "codex", "resume", B],
            ["tmux", "set-option", "-p", "-t", "%51", MARK, f"codex:{B}"],
            ["tmux", "new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=api:", "-c", str(c), "claude", "--resume", C],
            ["tmux", "set-option", "-p", "-t", "%52", MARK, f"claude:{C}"],
        ])
        self.assertEqual([opened for _, _, opened in results], [True, True, True])

    def test_nothing_but_the_allowed_tmux_commands_run(self):
        self.seed([self.chat("claude", A, "web", "a", "one")])
        tmux = self.tmux()
        saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual({call[1] for call in tmux.calls},
                         {"list-panes", "list-sessions", "new-session", "set-option", "display-message"})
        self.assertEqual([call for call in tmux.calls if call[1] == "display-message"],
                         [["tmux", "display-message", "-p", "#{socket_path}:#{pid}"]])
        self.assertEqual(json.loads(self.path.read_text())["chats"], saved.read_save()[1])

    def test_check_waits_one_second_and_counts_closed_panes(self):
        self.seed([self.chat("claude", A, "web", "a", "one"), self.chat("claude", B, "web", "b", "two")])
        tmux = self.tmux(closes={"%51"})
        results = saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual(tmux.sleeps, [1])
        self.assertEqual([opened for _, _, opened in results], [True, False])
        self.assertEqual(saved.restore_message(results), "Opened 1 chat · 1 not opened · R lists why")

    def test_a_failed_open_is_not_opened_and_skips_the_wait(self):
        self.seed([self.chat("claude", A, "web", "a", "one")])
        tmux = self.tmux()
        with patch.object(subprocess, "run", side_effect=OSError):
            results = saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual([opened for _, _, opened in results], [False])
        self.assertEqual(tmux.sleeps, [])

    def test_a_refused_mark_still_counts_as_opened(self):
        self.seed([self.chat("claude", A, "web", "a", "one")])
        self.tmux(refuse={"%50"})
        results = saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual(saved.restore_message(results), "Opened 1 chat")

    def test_message_counts_what_is_neither_opened_nor_running(self):
        self.seed([self.chat("claude", A, "w", "a", "one"), self.chat("claude", B, "w", "gone", "two"),
                   self.chat("claude", C, "w", "b", "three")])
        self.tmux(marks={"%9": f"claude:{C}"})
        self.assertEqual(saved.restore_message(saved.restore_chats(saved.restore_plan([], {}))),
                         "Opened 1 chat · 1 not opened · R lists why")

    def test_a_second_restore_finds_the_first_ones_marks(self):
        self.seed([self.chat("claude", A, "web", "a", "one")])
        self.tmux()
        saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual(self.states(), ["running"])

    def test_notices(self):
        self.assertEqual(saved.restore_notice(saved.restore_plan([], {})), "No saved chats · S saves the chats in tmux")
        self.seed([self.chat("claude", A, "w", "a", "one")])
        self.tmux(marks={"%1": f"claude:{A}"})
        self.assertEqual(saved.restore_notice(saved.restore_plan([], {})), "The saved chat is running")
        self.seed([self.chat("claude", A, "w", "a", "one"), self.chat("claude", B, "w", "b", "two")])
        self.tmux(marks={"%1": f"claude:{A}", "%2": f"claude:{B}"})
        self.assertEqual(saved.restore_notice(saved.restore_plan([], {})), "All 2 saved chats are running")
        self.tmux()
        self.assertEqual(saved.restore_notice(saved.restore_plan([], {})), "")

    def test_empty_list_hint(self):
        self.assertEqual(als_pane.no_agents_hint(1), "No agents in tmux · R restores 1 saved chat")
        self.assertEqual(als_pane.no_agents_hint(4), "No agents in tmux · R restores 4 saved chats")
        self.assertIn("start claude or codex", als_pane.no_agents_hint(0))

    def test_a_mark_is_the_last_source_of_a_chat_id(self):
        self.seed([self.chat("codex", A, "w", "a", "one")])
        row, records = self.row("kilo", "codex", None, pane="%7")
        records[row["key"]].pop("harness_session_id")
        self.tmux(marks={"%7": f"codex:{A}"})
        _, chats, missed = saved.save_chats([row], records)
        self.assertEqual([(chat["provider"], chat["session_id"]) for chat in chats], [("codex", A)])
        self.assertEqual(missed, [])

    def test_a_mark_for_another_provider_or_without_a_save_file_is_ignored(self):
        row, records = self.row("kilo", "codex", None, pane="%7")
        records[row["key"]].pop("harness_session_id")
        tmux = self.tmux(marks={"%7": f"claude:{A}"})
        self.assertEqual(saved.save_chats([row], records)[1], [])
        self.assertEqual([call for call in tmux.calls if call[0] != "lsof"], [])
        self.seed([self.chat("codex", A, "w", "a", "one")])
        self.assertEqual(saved.save_chats([row], records)[1], [])

    def test_home_path_and_age(self):
        self.assertEqual(saved.home_path(str(self.home / "a")), "~/a")
        self.assertEqual(saved.home_path(str(self.home) + "x/a"), str(self.home) + "x/a")
        self.assertEqual(saved.saved_ago("junk"), "")
        now = datetime(2026, 12, 1, 10, 0, 30, tzinfo=timezone.utc)
        self.assertEqual(saved.saved_ago("2026-12-01T08:00:00Z", now), "Saved 2h ago")
        self.assertEqual(saved.saved_ago("2026-12-01T09:55:00Z", now), "Saved 5m ago")
        self.assertEqual(saved.saved_ago("2026-11-28T10:00:00Z", now), "Saved 3d ago")
        self.assertEqual(saved.saved_ago("2026-12-01T10:00:00Z", now), "Saved just now")

    def command(self, *args):
        pane = SimpleNamespace(session_snapshot=lambda *a: ([], {}, ""),
                               dashboard_settings=lambda: SimpleNamespace(cctop=True))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = saved.restore_command(list(args), pane)
        return code, out.getvalue(), err.getvalue()

    def test_command_exit_codes_and_lines(self):
        self.assertEqual(self.command("extra")[0], 2)
        code, _, err = self.command()
        self.assertEqual((code, err), (1, "No saved chats\n"))
        self.seed([self.chat("claude", A, "web", "a", "one"), self.chat("claude", B, "web", "gone", "two")])
        before = self.path.read_text()
        tmux = self.tmux()
        code, out, _ = self.command("-n")
        self.assertEqual(code, 0)
        self.assertEqual(tmux.changes(), [])
        self.assertEqual(self.path.read_text(), before)
        self.assertTrue(out.splitlines()[0].startswith("open ") and out.splitlines()[1].startswith("no folder"))
        code, out, _ = self.command()
        lines = out.splitlines()
        self.assertEqual(code, 0)
        self.assertTrue(lines[0].startswith("opened") and lines[1].startswith("no folder"))
        self.assertEqual(lines[-2:], ["Opened 1 chat", "tmux attach -t web"])
        self.assertEqual(json.loads(self.path.read_text()), dict(json.loads(before), tmux_server="sock:1"))


class LaunchFlagTests(unittest.TestCase):
    def test_claude_allowlist(self):
        args = ["claude", "--model", "fable", "--dangerously-skip-permissions", "--effort=low", "--permission-mode", "plan",
                "--add-dir", "/x", "--remote-control", "word", "--name", "n", "--max-turns", "3", "--continue",
                "--fork-session", "-m", "x", "--resume", A]
        self.assertEqual(saved.launch_flags("claude", args), ["--model", "fable", "--dangerously-skip-permissions", "--effort=low",
                         "--permission-mode", "plan", "--add-dir", "/x", "--remote-control"])

    def test_codex_allowlist(self):
        args = ["codex", "resume", "--dangerously-bypass-approvals-and-sandbox", A, "-m", "gpt-6", "-c",
                'model_reasoning_effort="high"', "-c", "other=1", "--sandbox=read-only", "-a", "never", "-p", "work",
                "-i", "img.png", "--search", "--effort", "high", "--add-dir", "/x"]
        self.assertEqual(saved.launch_flags("codex", args), ["--dangerously-bypass-approvals-and-sandbox", "-m", "gpt-6", "-c",
                         'model_reasoning_effort="high"', "--sandbox=read-only", "-a", "never", "-p", "work"])

    def test_value_flag_without_value_is_dropped(self):
        self.assertEqual(saved.launch_flags("claude", ["claude", "--model", "--effort"]), [])
        self.assertEqual(saved.launch_flags("claude", ["claude", "--model"]), [])

    def test_open_command_with_and_without_launch(self):
        claude = dict(provider="claude", session_id=A)
        codex = dict(provider="codex", session_id=A)
        self.assertEqual(saved.open_command(claude), ["claude", "--resume", A])
        self.assertEqual(saved.open_command(codex), ["codex", "resume", A])
        for bad in ([], "x", {"a": 1}, ["-m", 3]):
            self.assertEqual(saved.open_command(dict(claude, launch=bad)), ["claude", "--resume", A])
        self.assertEqual(saved.open_command(dict(claude, launch=["--model", "opus"])), ["claude", "--model", "opus", "--resume", A])
        self.assertEqual(saved.open_command(dict(codex, launch=["-m", "g"])), ["codex", "resume", "-m", "g", A])

    def test_summary_shows_model_and_effort_only(self):
        chat = dict(provider="codex", launch=["-m", "g", "-s", "read-only", "-c", "model_reasoning_effort=high"])
        self.assertEqual(saved.launch_summary(chat), "g high")
        self.assertEqual(saved.launch_summary(dict(provider="claude", launch=["--dangerously-skip-permissions"])), "")


if __name__ == "__main__":
    unittest.main()

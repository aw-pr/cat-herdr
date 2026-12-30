import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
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

    def __init__(self, sessions=(), marks=(), closes=(), refuse=(), launchers=()):
        self.sessions, self.marks, self.closes, self.refuse = set(sessions), dict(marks), set(closes), set(refuse)
        self.launchers = dict(launchers)
        self.calls, self.created, self.sleeps = [], [], []

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        words = argv[1:]
        out, code = "", 0
        if words[0] == "list-sessions":
            out = "".join(f"{name}\n" for name in self.sessions)
        elif words[0] == "list-panes" and words[-1] == "#{pane_id}":
            out = "".join(f"{pane}\n" for pane in self.created if pane not in self.closes)
        elif words[0] == "list-panes" and "@cat-herdr-launcher" in words[-1]:
            out = "".join(f"{pane} {mark}\n" for pane, mark in self.launchers.items())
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

    def seed(self, chats, version=1, **more):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(dict(version=version, saved_at="2026-12-01T08:00:00Z", chats=chats, not_saved=[], **more)))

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
        self.seed([self.chat("claude", A, "web", "a", "one")], tmux_server="elsewhere:9")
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
        self.assertEqual(saved.restore_message(results), "Opened 1 chat · 1 not opened · ? explains")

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
                         "Opened 1 chat · 1 not opened · ? explains")

    def test_a_second_restore_finds_the_first_ones_marks(self):
        self.seed([self.chat("claude", A, "web", "a", "one")])
        self.tmux()
        saved.restore_chats(saved.restore_plan([], {}))
        self.assertEqual(self.states(), ["running"])

    def test_empty_list_hint(self):
        self.assertEqual(als_pane.no_agents_hint(1), "No agents in tmux · s restores 1 saved chat")
        self.assertEqual(als_pane.no_agents_hint(4), "No agents in tmux · s restores 4 saved chats")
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
        asked = [call for call in tmux.calls if call[0] != "lsof" and "#{window_layout}" not in call[-1]]
        self.assertEqual(asked, [])
        self.seed([self.chat("codex", A, "w", "a", "one")])
        self.assertEqual(saved.save_chats([row], records)[1], [])

    def test_a_saved_chat_records_the_launcher_mark_of_its_pane(self):
        panes = [("%1", "clf"), ("%2", "Z_9"), ("%3", ""), ("%4", "bad key!"), ("%5", "a" * 17), ("%6", "a" * 16)]
        found = [self.row(f"n{index}", "cc", f"{index}0000000-1111-4111-8111-aaaaaaaaaaaa", pane=pane)
                 for index, (pane, _) in enumerate(panes, 1)]
        rows, records = [row for row, _ in found], {}
        for _, more in found:
            records.update(more)
        for row in rows:
            row["tmux"]["cwd"] = str(self.home / "a")
        tmux = self.tmux(launchers=dict(panes))
        _, chats, _ = saved.save_chats(rows, records)
        self.assertEqual([chat.get("launcher") for chat in chats], ["clf", "Z_9", None, None, None, "a" * 16])
        asked = [call for call in tmux.calls if call[:3] == ["tmux", "list-panes", "-a"] and "@cat-herdr-launcher" in call[-1]]
        self.assertEqual(asked, [["tmux", "list-panes", "-a", "-F", "#{pane_id} #{@cat-herdr-launcher}"]])
        self.assertEqual(json.loads(self.path.read_text())["version"], 1)

    def test_a_saved_chat_records_the_thinking_level_it_last_reported(self):
        quiet, records = self.row("quiet", "cc", A, pane="%1")
        busy, more = self.row("busy", "cc", B, pane="%2")
        records.update(more)
        for row in (quiet, busy):
            row["tmux"]["cwd"] = str(self.home / "a")
        self.tmux()
        levels = {A: "", B: "xhigh"}
        with patch.object(saved, "chat_effort", side_effect=lambda provider, sid: levels[sid]):
            _, chats, _ = saved.save_chats([quiet, busy], records)
        self.assertEqual({chat["session_id"]: chat.get("effort") for chat in chats}, {A: None, B: "xhigh"})

    def test_an_automatic_save_uses_the_launcher_marks_read_at_refresh_and_asks_tmux_for_nothing(self):
        row, records = self.row("kilo", "cc", A, pane="%1")
        tmux = self.tmux(launchers={"%1": "clf"})
        autosave = saved.DashboardAutosave()
        autosave.remember([row], records)
        autosave.refresh()
        asked = len(tmux.calls)
        self.assertEqual(autosave.save(), (True, ""))
        self.assertEqual(json.loads(self.path.read_text())["chats"][0]["launcher"], "clf")
        self.assertEqual(len(tmux.calls), asked)

    def test_home_path(self):
        self.assertEqual(saved.home_path(str(self.home / "a")), "~/a")
        self.assertEqual(saved.home_path(str(self.home) + "x/a"), str(self.home) + "x/a")

    def command(self, *args):
        pane = SimpleNamespace(session_snapshot=lambda *a: ([], {}, ""),
                               dashboard_settings=lambda: SimpleNamespace(cctop=True))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = saved.restore_command(list(args), pane)
        return code, out.getvalue(), err.getvalue()

    def test_command_exit_codes_and_lines(self):
        code, _, err = self.command("--extra")
        self.assertEqual((code, err), (2, "usage: cat-herdr restore [-n] [--from N] [name...] | --from-disk [--pick N,...]"
                                          " | --layout NAME [--from N] [-n|--dry-run] [--programs] [--if-exists replace|rename|leave]"
                                          " | --all [--from N] [-n|--dry-run]\n"))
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
        self.assertEqual(json.loads(self.path.read_text()), json.loads(before))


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


class LauncherTmux(Tmux):
    def __init__(self, launcher=None, **options):
        super().__init__(**options)
        self.launcher, self.launched = launcher, []

    def run(self, argv, **kwargs):
        if argv[0] == "tmux":
            return super().run(argv, **kwargs)
        self.launched.append((argv, kwargs))
        return self.launcher(argv, self)


def creates(session, *panes):
    def launch(argv, tmux):
        tmux.sessions.add(session)
        tmux.created.extend(panes)
        return subprocess.CompletedProcess(argv, 0, "", "")
    return launch


class LauncherTests(unittest.TestCase):
    TABLE = '[restore.launchers]\nclf = "~/bin/tclf {base} --resume {session_id} --no-attach"\n'
    seed = RestoreTests.seed

    def chat(self, provider, ident, session, folder, name, launcher="clf"):
        chat = RestoreTests.chat(self, provider, ident, session, folder, name)
        return dict(chat, launcher=launcher) if launcher else chat

    def setUp(self):
        RestoreTests.setUp(self)
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "config")})
        env.start()
        self.addCleanup(env.stop)

    def configure(self, text):
        path = Path(os.environ["XDG_CONFIG_HOME"]) / "cat-herdr" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def tmux(self, launcher=None, **options):
        tmux = LauncherTmux(launcher, **options)
        for target in (patch.object(subprocess, "run", side_effect=tmux.run),
                       patch.object(saved.time, "sleep", side_effect=tmux.sleeps.append)):
            target.start()
            self.addCleanup(target.stop)
        return tmux

    def restore(self):
        plan = saved.restore_plan([], {})
        return saved.restore_chats(plan), plan

    def test_a_marked_chat_runs_the_command_without_a_shell_and_marks_the_first_pane(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one")])
        tmux = self.tmux(creates("jev-clf", "%70", "%71"))
        results, _ = self.restore()
        (argv, kwargs), = tmux.launched
        self.assertEqual(argv, [str(self.home / "bin" / "tclf"), "jev", "--resume", A, "--no-attach"])
        self.assertEqual((kwargs["cwd"], kwargs["timeout"], kwargs.get("shell")), (str(self.home / "a"), 20, None))
        self.assertEqual(tmux.marks, {"%70": f"claude:{A}"})
        self.assertEqual(tmux.sleeps, [1])
        self.assertNotIn("new-session", tmux.changes())
        self.assertEqual([opened for _, _, opened in results], [True])

    def test_chats_without_a_configured_mark_open_the_built_in_way_whatever_their_name(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one", launcher=None),
                   self.chat("claude", B, "jev-clf", "b", "two", launcher="zz"),
                   self.chat("claude", C, "other-clf", "c", "three", launcher=7)])
        tmux = self.tmux(creates("x"))
        self.restore()
        self.assertEqual(tmux.launched, [])
        self.assertEqual(tmux.changes().count("new-session") + tmux.changes().count("new-window"), 3)

    def test_a_marked_chat_needs_no_ending_on_its_name(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "web", "a", "one"), self.chat("claude", B, "-clf", "b", "two")])
        tmux = self.tmux(creates("web", "%70"))
        self.restore()
        self.assertEqual([argv[1] for argv, _ in tmux.launched], ["web", "-clf"])

    def test_the_first_chat_of_a_session_uses_the_launcher_and_the_rest_a_window(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one"), self.chat("claude", B, "jev-clf", "b", "two")])
        tmux = self.tmux(creates("jev-clf", "%70"))
        self.restore()
        self.assertEqual(len(tmux.launched), 1)
        self.assertEqual(tmux.changes(), ["set-option", "new-window", "set-option"])

    def test_an_existing_session_never_uses_the_launcher(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one")])
        tmux = self.tmux(creates("jev-clf", "%70"), sessions={"jev-clf"})
        self.restore()
        self.assertEqual(tmux.launched, [])
        self.assertEqual(tmux.changes(), ["new-window", "set-option"])

    def test_placeholders_and_quoted_words(self):
        self.configure('[restore.launchers]\nclf = "tool {name} {folder} {provider} {session_id} {base} --label \'two words\'"\n')
        self.seed([self.chat("codex", B, "cx-clf", "b", "two")])
        tmux = self.tmux(creates("cx-clf", "%70"))
        self.restore()
        self.assertEqual(tmux.launched[0][0],
                         ["tool", "cx-clf", str(self.home / "b"), "codex", B, "cx", "--label", "two words"])

    def test_effort_is_the_saved_level_else_the_launch_flag_else_empty(self):
        self.configure('[restore.launchers]\nclf = "tool {base} --effort={effort}"\n')
        self.seed([dict(self.chat("claude", A, "a-clf", "a", "one"), effort="high",
                        launch=["--model", "opus", "--effort", "medium"]),
                   dict(self.chat("codex", B, "b-clf", "b", "two"), effort="loud",
                        launch=["-c", 'model_reasoning_effort="xhigh"']),
                   self.chat("claude", C, "c-clf", "c", "three")])
        panes = iter(("%70", "%71", "%72"))

        def launch(argv, tmux):
            return creates(argv[1] + "-clf", next(panes))(argv, tmux)

        tmux = self.tmux(launch)
        self.restore()
        self.assertEqual(sorted(argv for argv, _ in tmux.launched),
                         [["tool", "a", "--effort=high"], ["tool", "b", "--effort=xhigh"], ["tool", "c", "--effort="]])

    def test_failures_do_not_open_and_the_chat_is_not_opened_by_cat_herdr(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one")])
        failures = {
            "exit": (lambda argv, tmux: subprocess.CompletedProcess(argv, 3, "", "warming up\nno such model: zz\n"),
                     "no such model: zz"),
            "silent exit": (lambda argv, tmux: subprocess.CompletedProcess(argv, 3, "", ""), "launcher exited 3"),
            "no session": (lambda argv, tmux: subprocess.CompletedProcess(argv, 0, "", ""), "launcher left no tmux session"),
        }
        for label, (launch, reason) in failures.items():
            with self.subTest(label):
                tmux = self.tmux(launch)
                results, plan = self.restore()
                self.assertEqual([opened for _, _, opened in results], [False])
                self.assertEqual(plan["reasons"][id(results[0][0])], reason)
                self.assertEqual(tmux.changes(), [])
        for error in (subprocess.TimeoutExpired(["x"], 20), FileNotFoundError(2, "No such file")):
            with self.subTest(type(error).__name__):
                def launch(argv, tmux, error=error):
                    raise error
                tmux = self.tmux(launch)
                results, _ = self.restore()
                self.assertEqual([opened for _, _, opened in results], [False])
                self.assertEqual(tmux.changes(), [])

    def test_a_pane_that_closes_within_the_second_is_not_opened(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one")])
        self.tmux(creates("jev-clf", "%70"), closes={"%70"})
        results, _ = self.restore()
        self.assertEqual([opened for _, _, opened in results], [False])

    def test_a_bad_command_at_restore_is_not_opened_with_that_reason(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one")])
        tmux = self.tmux(creates("jev-clf", "%70"))
        with patch.object(saved, "configured_launchers", return_value=(("clf", "tool {bogus}"),)):
            results, plan = self.restore()
        self.assertEqual(plan["reasons"][id(results[0][0])], "bad launcher command")
        self.assertEqual((tmux.launched, tmux.changes()), ([], []))

    def test_vias_name_only_marked_chats_that_would_use_a_launcher(self):
        self.configure(self.TABLE)
        self.seed([self.chat("claude", A, "jev-clf", "a", "one"), self.chat("claude", B, "jev-clf", "b", "two"),
                   self.chat("claude", C, "web", "c", "three", launcher=None),
                   self.chat("claude", D, "jev-clf", "c", "four", launcher=None)])
        tmux = self.tmux(creates("x"))
        plan = saved.restore_plan([], {})
        vias = saved.launcher_vias(plan)
        self.assertEqual([vias.get(id(chat)) for chat, _ in plan["entries"]], ["clf", None, None, None])
        self.assertEqual((tmux.launched, tmux.changes()), ([], []))
        self.assertIn("via clf", saved.entry_line(plan["entries"][0][0], "open", "clf"))

    def test_no_table_changes_nothing(self):
        self.seed([self.chat("claude", A, "jev-clf", "a", "one")])
        tmux = self.tmux(creates("x"))
        self.assertEqual(saved.launcher_vias(saved.restore_plan([], {})), {})
        self.restore()
        self.assertEqual((tmux.launched, tmux.changes()), ([], ["new-session", "set-option"]))

    def test_the_launcher_is_the_configured_key_the_chat_was_saved_with(self):
        launchers = (("cl", "short"), ("clf", "long"))
        self.assertEqual(saved.chat_launcher({"tmux_session": "jev-clf", "launcher": "cl"}, launchers), ("cl", "short"))
        self.assertEqual(saved.chat_launcher({"tmux_session": "jev-cl", "launcher": "clf"}, launchers), ("clf", "long"))
        for chat in ({"tmux_session": "jev-clf"}, {"tmux_session": "jev-clf", "launcher": "zz"},
                     {"tmux_session": "jev-clf", "launcher": ["clf"]}):
            self.assertIsNone(saved.chat_launcher(chat, launchers))

    def test_base_drops_only_a_trailing_key_with_something_before_it(self):
        self.assertEqual([saved.launcher_base(name, "clf") for name in ("jev-clf", "web", "-clf", "clf", "jev-clf-x")],
                         ["jev", "web", "-clf", "clf", "jev-clf-x"])

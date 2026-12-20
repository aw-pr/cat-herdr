import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cat_herdr import als_tmux, saved

NODE_CLAUDE = "/x/lib/node_modules/@anthropic-ai/claude-code/cli.js"
ONE, TWO, THREE = ("77000000-0000-4000-8000-00000000000%d" % n for n in (1, 2, 3))


def ps_table(rows):
    return "\n".join(f"{pid} {pgid} {tpgid} {tty} {comm} {ppid} {args}"
                     for pid, ppid, pgid, tpgid, tty, comm, args in rows)


def panes_for(ttys):
    return "\n".join("\t".join(("/sock", "1", f"%{n}", f"/dev/{tty}", f"s{n}", "0", str(n), "", "/work", "", "0"))
                     for n, tty in enumerate(ttys, 1))


class DiscoveryTests(unittest.TestCase):
    def found(self, rows, ttys=("ttys1",)):
        with patch.object(als_tmux, "output", side_effect=[panes_for(ttys), ps_table(rows)]) as output:
            panes = als_tmux.agent_panes()
        self.assertEqual([call.args[0] for call in output.call_args_list], ["tmux", "ps"])
        return {pane["pane"]: pane for pane in panes}

    def test_node_hosted_agents_are_found_with_args_and_descendants(self):
        found = self.found([
            (10, 1, 10, 10, "ttys1", "node", f"node {NODE_CLAUDE} --model fable"),
            (11, 10, 11, 0, "??", "sh", "sh -c work"),
            (12, 11, 12, 0, "??", "sh", "sh"),
        ])
        pane = found["%1"]
        self.assertEqual((pane["source"], pane["pid"]), ("cc", 10))
        self.assertEqual(pane["args"], ["node", NODE_CLAUDE, "--model", "fable"])
        self.assertEqual(pane["descendants"], (11, 12))

    def test_command_line_rules(self):
        for args, source in (
            ("node /usr/local/bin/codex resume x", "codex"),
            ("/opt/tools/claude --resume", "cc"),
            ("node /y/@openai/codex/bin/codex.js", "codex"),
            ("python3 -m claude", None),
            ("vim notes-about-claude.txt", None),
            ("sleep 1", None),
        ):
            with self.subTest(args=args):
                found = self.found([(10, 1, 10, 10, "ttys1", "runner", args)])
                self.assertEqual(found["%1"]["source"] if found else None, source)

    def test_descendants_are_breadth_first_and_four_levels_deep(self):
        rows = [(10, 1, 10, 10, "ttys1", "claude", "claude")]
        rows += [(pid, parent, pid, 0, "??", "sh", "sh") for pid, parent in
                 ((12, 10), (11, 10), (13, 11), (14, 12), (15, 13), (16, 15), (17, 16))]
        self.assertEqual(self.found(rows)["%1"]["descendants"], (11, 12, 13, 14, 15, 16))

    def test_ps_names_comm_with_a_wide_heading_so_bsd_ps_keeps_the_path(self):
        with patch.object(als_tmux, "output", side_effect=[panes_for(["ttys1"]), ""]) as output:
            als_tmux.agent_panes()
        columns = output.call_args_list[1].args[-1].split(",")
        comm = next(column for column in columns if column.startswith("comm="))
        self.assertGreaterEqual(len(comm), 200)
        self.assertEqual(columns[-1], "args=")

    def test_rows_without_parent_or_args_still_work(self):
        with patch.object(als_tmux, "output", side_effect=[panes_for(["ttys1"]), "10 10 10 ttys1 /opt/claude/versions/1"]):
            pane = als_tmux.agent_panes()[0]
        self.assertEqual((pane["source"], pane["args"], pane["descendants"]), ("cc", [], ()))


class IdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        (self.home / "pane").mkdir()
        (self.home / "registry").mkdir()
        env = patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_HOME", None)
        self.lsof = []

    def pane_row(self, name, source, **pane):
        key = f"tmux:/sock:1:%{len(name)}:{pane.get('pid')}"
        info = dict(key=key, pane=f"%{len(name)}", session=name, source=source, cwd=str(self.home / "pane"), **pane)
        return dict(key=key, name=name, status="idle", tmux=info)

    def save(self, rows, records=None, lsof=None):
        def run(argv, *args, **kwargs):
            if argv[0] == "lsof":
                self.lsof.append(list(argv))
                if isinstance(lsof, Exception):
                    raise lsof
                return subprocess.CompletedProcess(argv, 0, lsof or "", "")
            return subprocess.CompletedProcess(argv, 1, "", "")
        with patch.object(subprocess, "run", side_effect=run):
            _, chats, missed = saved.save_chats(rows, records or {})
        return {chat["name"]: (chat["session_id"], chat["folder"]) for chat in chats}, \
               {chat["name"]: chat["reason"] for chat in missed}

    def registry(self, pid, **data):
        folder = self.home / ".claude" / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{pid}.json").write_text(json.dumps(data))

    def rollout(self, session_id, cwd=None, base=None):
        folder = (base or self.home / ".codex") / "sessions" / "2026"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-08T10-00-00-{session_id}.jsonl"
        payload = dict(id=session_id, **({"cwd": cwd} if cwd else {}))
        path.write_text(json.dumps(dict(payload=payload)) + "\n" + json.dumps(dict(payload=dict(cwd="/later"))) + "\n")
        return str(path)

    def test_claude_registry_of_a_descendant_beats_the_feed_and_gives_the_folder(self):
        self.registry(21, cwd="/wrong")
        self.registry(22, sessionId=ONE, cwd=str(self.home / "registry"))
        row = self.pane_row("web", "cc", pid=20, descendants=(21, 22))
        chats, missed = self.save([row], {row["key"]: dict(source="cc", harness_session_id=TWO)})
        self.assertEqual(chats, {"web": (ONE, str(self.home / "registry"))})
        self.assertEqual(missed, {})
        self.assertEqual(self.lsof, [])

    def test_codex_resume_word_gives_the_id_after_the_feed_and_falls_through_when_rejected(self):
        feed = self.pane_row("feed", "codex", pid=30, args=["codex", "resume", ONE], descendants=())
        word = self.pane_row("word", "codex", pid=31, args=["node", "codex", "resume", TWO], descendants=())
        bad = self.pane_row("bad", "codex", pid=32, args=["codex", "resume", "/tmp/x"], descendants=())
        chats, missed = self.save([feed, word, bad], {feed["key"]: dict(source="codex", harness_session_id=THREE)},
                                  lsof="")
        self.assertEqual({name: value[0] for name, value in chats.items()}, {"feed": THREE, "word": TWO})
        self.assertEqual(missed, {"bad": "no session id"})
        self.assertEqual(len(self.lsof), 1)
        self.assertEqual(self.lsof[0], ["lsof", "-Fn", "-p", "32"])

    def test_codex_resume_skips_options_and_their_values_before_the_id(self):
        flagged = self.pane_row("flagged", "codex", pid=33, descendants=(),
                                args=["codex", "resume", "--yolo", "-m", "some-model", ONE, "-c", "x=1"])
        only_options = self.pane_row("options", "codex", pid=34, descendants=(),
                                     args=["codex", "resume", "--yolo", "-m", "some-model"])
        chats, missed = self.save([flagged, only_options], {}, lsof="")
        self.assertEqual({name: value[0] for name, value in chats.items()}, {"flagged": ONE})
        self.assertEqual(missed, {"options": "no session id"})

    def test_open_session_file_gives_the_id_and_its_first_line_the_folder(self):
        path = self.rollout(ONE, cwd=str(self.home / "registry"))
        row = self.pane_row("open", "codex", pid=40, descendants=(41,))
        with_project = self.pane_row("proj", "codex", pid=50, descendants=())
        output = f"p41\nn/dev/null\nn{path}\np50\nn{self.rollout(TWO, cwd='/other')}\n"
        chats, missed = self.save([row, with_project], {with_project["key"]: dict(source="codex", project_path=str(self.home))},
                                  lsof=output)
        self.assertEqual(chats, {"open": (ONE, str(self.home / "registry")), "proj": (TWO, str(self.home))})
        self.assertEqual(self.lsof, [["lsof", "-Fn", "-p", "40,41,50"]])

    def test_codex_home_selects_the_session_directory(self):
        other = self.home / "elsewhere"
        os.environ["CODEX_HOME"] = str(other)
        inside, outside = self.rollout(ONE, base=other), self.rollout(TWO)
        row = self.pane_row("open", "codex", pid=40, descendants=())
        chats, _ = self.save([row], lsof=f"p40\nn{outside}\nn{inside}\n")
        self.assertEqual(chats["open"][0], ONE)

    def test_two_ids_for_one_chat_and_lsof_failures_leave_it_unsaved(self):
        row = self.pane_row("open", "codex", pid=40, descendants=(41,))
        both = f"p40\nn{self.rollout(ONE)}\np41\nn{self.rollout(TWO)}\n"
        for output in (both, "", FileNotFoundError("lsof"), subprocess.TimeoutExpired("lsof", 2)):
            with self.subTest(output=str(output)[:20]):
                self.lsof.clear()
                chats, missed = self.save([row], lsof=output)
                self.assertEqual((chats, missed), ({}, {"open": "no session id"}))
                self.assertEqual(len(self.lsof), 1)

    def test_no_lsof_when_every_codex_chat_has_an_id_or_has_no_pid(self):
        known = self.pane_row("known", "codex", pid=60, args=["codex", "resume", ONE])
        claude = self.pane_row("claude", "cc", pid=61)
        thin = self.pane_row("thin", "codex", pid=None)
        zero = self.pane_row("zero", "codex", pid=0, descendants=None, args=None)
        self.save([known, claude])
        self.assertEqual(self.lsof, [])
        self.save([thin, zero])
        self.assertEqual(self.lsof, [])


if __name__ == "__main__":
    unittest.main()

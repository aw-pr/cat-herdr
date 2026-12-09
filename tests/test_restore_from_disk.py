import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cat_herdr import saved

A = "a0000000-1111-4111-8111-aaaaaaaaaaaa"
B = "b0000000-2222-4222-8222-bbbbbbbbbbbb"
C = "c0000000-3333-4333-8333-cccccccccccc"
HOUR = 3600


def write(path, lines, age):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines),
                    encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))


class TranscriptCandidates(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.folder = self.home / "my.proj"
        self.folder.mkdir()
        patcher = patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.home / "codex")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def claude(self, ident, *, entrypoint="cli", age=60, folder=None, titles=(), project="p", head=None):
        lines = head if head is not None else [{"entrypoint": entrypoint}, {"cwd": str(folder or self.folder)}]
        write(self.home / ".claude" / "projects" / project / f"{ident}.jsonl",
              [*lines, *({"customTitle": title} for title in titles)], age)

    def codex(self, ident, *, source="cli", age=60, folder=None, payload_id=None, home=None):
        meta = {"payload": {"id": payload_id or ident, "cwd": str(folder or self.folder), "source": source}}
        write((home or self.home / "codex") / "sessions" / "2026" / "12" / "08" / f"rollout-x-{ident}.jsonl",
              [meta], age)

    def found(self):
        return [(chat["provider"], chat["session_id"], chat["name"], chat["tmux_session"])
                for chat in saved.transcript_candidates()]

    def test_claude_rows(self):
        self.claude(A, titles=("old", "new"))
        self.claude(B, entrypoint="sdk-cli")
        self.claude(C, project="p/deeper")
        plan = saved.transcript_plan([], {})
        self.assertEqual([(chat["session_id"], chat["name"]) for chat, _ in plan["entries"]], [(A, "new")])

    def test_claude_without_title_is_named_for_the_folder_and_bad_lines_are_skipped(self):
        self.claude(A, head=["{not json", {"entrypoint": "cli"}, {"cwd": str(self.folder)}, {"cwd": "/elsewhere"}])
        self.assertEqual(self.found(), [("claude", A, "my.proj", "my-proj")])

    def test_entrypoint_must_be_in_the_first_50_lines(self):
        self.claude(A, head=[{"n": number} for number in range(50)] + [{"entrypoint": "cli"}])
        self.assertEqual(self.found(), [])

    def test_codex_rows(self):
        self.codex(A)
        self.codex(B, source="exec")
        self.codex(C, payload_id="not an id")
        self.assertEqual(self.found(), [("codex", A, "my.proj", "my-proj")])

    def test_codex_reads_codex_home_or_dot_codex(self):
        self.codex(A, home=self.home / ".codex")
        self.assertEqual(self.found(), [])
        del os.environ["CODEX_HOME"]
        self.assertEqual(self.found(), [("codex", A, "my.proj", "my-proj")])

    def test_window_folder_and_identifier(self):
        self.claude(A, age=604800 - HOUR)
        self.claude(B, age=604800 + HOUR)
        self.claude(C, folder=self.home / "gone")
        self.claude("bad id")
        self.assertEqual(self.found(), [("claude", A, "my.proj", "my-proj")])

    def test_newest_first_and_at_most_30(self):
        for number in range(35):
            self.claude(f"{number:08x}-1111-4111-8111-{number:012x}", age=60 + number)
        plan = saved.transcript_plan([], {})
        self.assertEqual([chat["session_id"] for chat, _ in plan["entries"]],
                         [f"{number:08x}-1111-4111-8111-{number:012x}" for number in range(30)])

    def test_running_chats_are_left_out(self):
        self.claude(A)
        self.claude(B)
        row = dict(key="k", name="n", tmux=dict(source="cc", pane="%1", pid=1, descendants=()))
        plan = saved.transcript_plan([row], {"k": dict(source="cc", harness_session_id=A)})
        self.assertEqual([chat["session_id"] for chat, _ in plan["entries"]], [B])

    def test_listing_changes_nothing(self):
        self.claude(A)
        path = self.home / ".claude" / "projects" / "p" / f"{A}.jsonl"
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        saved.transcript_candidates()
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_age_text(self):
        self.assertEqual([saved.age_text(seconds) for seconds in (5, 120, 3 * HOUR + 60, 6 * 86400 + 50000)],
                         ["5s ago", "2m ago", "3h ago", "6d ago"])

    def test_options(self):
        self.assertEqual(saved.restore_options(["--from-disk", "--pick", "1,3"]), (False, None, [], True, [1, 3]))
        for bad in (["--pick", "1"], ["--from-disk", "x"], ["--from-disk", "--from", "1"],
                    ["--from-disk", "--pick", "1,,2"], ["--from-disk", "--pick", "a"], ["--from-disk", "--pick"]):
            self.assertIsNone(saved.restore_options(bad), bad)


if __name__ == "__main__":
    unittest.main()

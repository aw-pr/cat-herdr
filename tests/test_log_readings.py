import json
import os
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.cat_herdr import als_pane as pane, usage

SID = "11111111-2222-4333-8444-555555555555"


def claude_line(rng, n):
    kind = rng.choice(("assistant", "assistant", "assistant", "user", "noise"))
    if kind == "noise":
        return b"not json\n"
    message = dict(id=f"m{rng.randint(max(0, n - 3), n)}", model=rng.choice(("claude-opus-5-6", "claude-sonnet-5-6", "?")),
                   usage=dict(input_tokens=rng.randint(0, 9), output_tokens=rng.randint(0, 9),
                              cache_read_input_tokens=rng.randint(0, 99)), text="é" * rng.randint(0, 40))
    return json.dumps(dict(type=kind, sessionId=SID, effort=rng.choice(("high", "low")), message=message),
                      ensure_ascii=False).encode() + b"\n"


def codex_line(rng, n):
    if rng.random() < 0.3:
        payload = dict(model="gpt-6.2-sol", effort=rng.choice(("high", "low")))
        return json.dumps(dict(type="turn_context", payload=payload)).encode() + b"\n"
    if rng.random() < 0.4:
        return json.dumps(dict(type="response_item", payload=dict(text="x" * 9000))).encode() + b"\n"
    total = dict(total_tokens=n * 10, input_tokens=n * 8, cached_input_tokens=n, output_tokens=n * 2)
    info = dict(total_token_usage=total, last_token_usage=dict(total_tokens=n), model_context_window=1000)
    return json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=info))).encode() + b"\n"


class LogReaderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / f"{SID}.jsonl"

    def whole(self, source):
        return usage.LogReader(source, self.path).read(self.path.stat())

    def test_a_growing_log_reads_the_same_as_the_whole_log(self):
        for source, line in (("cc", claude_line), ("codex", codex_line)):
            for seed in range(12):
                with self.subTest(source=source, seed=seed):
                    rng = random.Random(seed)
                    self.path.write_bytes(b"")
                    reader = usage.LogReader(source, self.path)
                    data = b"".join(line(rng, n) for n in range(60))
                    at = 0
                    while at < len(data):
                        step = rng.randint(1, 6000)
                        with self.path.open("ab") as stream:
                            stream.write(data[at:at + step])
                        at += step
                        self.assertEqual(reader.read(self.path.stat()), self.whole(source))

    def test_an_appended_log_is_not_read_from_the_start(self):
        rng = random.Random(1)
        self.path.write_bytes(b"".join(claude_line(rng, n) for n in range(200)))
        reader = usage.LogReader("cc", self.path)
        reader.read(self.path.stat())
        with self.path.open("ab") as stream:
            stream.write(claude_line(rng, 201))
        with patch.object(usage, "read_record", wraps=usage.read_record) as read:
            reader.read(self.path.stat())
        self.assertEqual(read.call_count, 1)

    def test_a_shortened_rewritten_or_replaced_log_starts_again(self):
        rng = random.Random(2)
        lines = [claude_line(rng, n) for n in range(40)]
        other = [claude_line(rng, n) for n in range(80)]
        for name in ("shortened", "rewritten", "replaced"):
            with self.subTest(change=name):
                self.path.write_bytes(b"".join(lines))
                reader = usage.LogReader("cc", self.path)
                reader.read(self.path.stat())
                if name == "shortened":
                    self.path.write_bytes(b"".join(lines[:10]))
                elif name == "rewritten":
                    self.path.write_bytes(b"".join(other))
                else:
                    new = self.path.with_suffix(".new")
                    new.write_bytes(b"".join(other))
                    os.replace(new, self.path)
                self.assertEqual(reader.read(self.path.stat()), self.whole("cc"))


    def test_a_same_size_rewrite_and_a_failed_read_start_again(self):
        rng = random.Random(3)
        turn = json.dumps(dict(type="turn_context", payload=dict(model="gpt-6.1-sol", effort="high"))).encode() + b"\n"
        self.path.write_bytes(turn + b"".join(codex_line(rng, n) for n in range(5)))
        reader = usage.LogReader("codex", self.path)
        reader.read(self.path.stat())
        with self.path.open("ab") as stream:
            stream.write(turn.replace(b"6.1", b"6.2"))
        with patch.object(usage.CodexTotals, "read", side_effect=OSError), self.assertRaises(OSError):
            reader.read(self.path.stat())
        self.assertEqual(reader.read(self.path.stat())[1], ("gpt-6.2-sol", "high"))
        self.path.write_bytes(self.path.read_bytes().replace(b"gpt-6.2", b"gpt-6.3"))
        os.utime(self.path, ns=(1, 1))
        self.assertEqual(reader.read(self.path.stat())[1], ("gpt-6.3-sol", "high"))


class HeldReadingsTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(usage.held.stop)
        self.addCleanup(usage.log_path.cache_clear)
        usage.log_path.cache_clear()

    def test_a_held_reading_changes_only_when_refreshed(self):
        value = [1]
        self.assertEqual(usage.held.get("k", lambda: value[0]), 1)
        usage.held.start()
        self.assertEqual(usage.held.get("k", lambda: value[0]), 1)
        value[0] = 2
        self.assertEqual(usage.held.get("k", lambda: value[0]), 1)
        usage.held.refresh()
        self.assertEqual(usage.held.get("k", lambda: value[0]), 2)
        usage.held.stop()
        value[0] = 3
        self.assertEqual(usage.held.get("k", lambda: value[0]), 3)

    def test_a_reading_nobody_asks_for_is_let_go(self):
        calls = []
        usage.held.start()
        usage.held.get("k", calls.append, 1)
        for _ in range(usage.HeldReadings.UNUSED + 5):
            usage.held.refresh()
        self.assertEqual(len(calls), usage.HeldReadings.UNUSED + 1)
        self.assertEqual(usage.held.values, {})

    def test_a_missing_log_is_not_searched_for_on_every_ask_while_the_dashboard_runs(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(usage.time, "monotonic", side_effect=lambda: now[0]):
            now = [100.0]
            root = Path(temp)
            usage.held.start()

            def found():
                try:
                    return usage.log_path(root, "*/x.jsonl")
                except StopIteration:
                    return None

            self.assertIsNone(found())
            (root / "a").mkdir()
            (root / "a" / "x.jsonl").touch()
            self.assertIsNone(found())
            now[0] += usage.LogPaths.MISS_FIRST
            self.assertEqual(found(), root / "a" / "x.jsonl")


class LastTurnTest(unittest.TestCase):
    def test_a_prompt_far_above_the_end_is_found_without_reading_the_whole_log(self):
        def said(role, text):
            return json.dumps(dict(type=role, message=dict(content=text))).encode() + b"\n"

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "log.jsonl"
            filler = said("noise", "x" * 1000)
            path.write_bytes(said("user", "old") + filler * 4000 + said("user", "newest") + filler * 100
                             + said("assistant", "answer") + filler * 50)
            with patch.object(pane, "transcript_records", wraps=pane.transcript_records) as read, \
                 patch.object(usage, "read_record", wraps=usage.read_record) as lines:
                turn = pane.read_last_turn("cc", path, 1, path.stat().st_size)
            self.assertEqual(turn, ("newest", "answer"))
            self.assertLess(lines.call_count, 1000)


if __name__ == "__main__":
    unittest.main()

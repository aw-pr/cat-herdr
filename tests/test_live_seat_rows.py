import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment  # noqa: F401
else:
    import _isolated_environment  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import als_pane as packaged_pane

PANES = (als_pane, packaged_pane)
CLAUDE_THREAD = "1a1a1a1a-1111-4111-8111-111111111111"
CODEX_THREAD = "2b2b2b2b-2222-4222-8222-222222222222"


def dispatch(repo, stage, role, pid, chats=(), source="cc"):
    key = ("dispatch", repo, stage, role, pid)
    row = dict(key=key, name=f"orchard · {stage[:2]}", status=role, repo=repo, section="runs", waiting=False)
    record = dict(key=key, repo=repo, run_id="run-o", stage=stage, role=role, source=source, chats=list(chats))
    return row, record


def queue(repo, stages):
    path = Path(repo) / "state/state.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stages": [dict(id=stage, run_id="run-o", status=status)
                                           for stage, status in stages]}))


def chat(key, status="working"):
    return dict(key=key, name=f"{key} chat for 01-alpha in orchard", status=status, section="agents")


def jsonl(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")


def claude_steps(text, tool, argument):
    return [dict(type="user", message=dict(role="user", content="Brief")),
            dict(type="assistant", message=dict(role="assistant", content=[
                dict(type="text", text=text), dict(type="tool_use", id="t", name=tool, input=argument)]))]


class CountingStream(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.consumed = 0

    def read(self, *args):
        data = super().read(*args)
        self.consumed += len(data)
        return data

    def readline(self, *args):
        line = super().readline(*args)
        self.consumed += len(line)
        return line

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                return
            yield line


class FakeTranscript:
    def __init__(self, data):
        self.data = data
        self.stream = None

    def open(self, mode):
        self.stream = CountingStream(self.data)
        return self.stream


class SeatRowTests(unittest.TestCase):
    def tree(self, pane, repo, runs, records, chats, stages):
        queue(repo, stages)
        pages = dict(agents=[], all_agents=chats, runs=[row for row, _ in runs], finished=[])
        records = dict(records)
        records.update({record["key"]: record for _, record in runs})
        run_row = runs[0][0] if runs else dict(key="waiting", name="orchard · run-o", status="waiting",
                                                section="runs", waiting=True)
        records.setdefault(run_row["key"], dict(repo=repo, run_id="run-o"))
        return pane.card_tree(pages, records, run_row), records

    def test_matched_worker_fixer_and_referee_get_seat_rows_and_unmatched_dispatches_do_not(self):
        with tempfile.TemporaryDirectory() as repo:
            runs = [dispatch(repo, "01-alpha", "worker", 100, ["alpha"]),
                    dispatch(repo, "02-beta", "fixer", 101, ["beta"], "codex"),
                    dispatch(repo, "02-beta", "referee", 103, ["gamma"]),
                    dispatch(repo, "03-gamma", "verifier", 102, [])]
            chats = [chat("alpha"), chat("beta", "waiting_input"), chat("gamma")]
            records = {"alpha": dict(source="cc", harness_session_id=CLAUDE_THREAD),
                       "beta": dict(source="codex", harness_session_id=CODEX_THREAD),
                       "gamma": dict(source="cc")}
            stages = [("01-alpha", "in_progress"), ("02-beta", "verifier_failed"),
                      ("03-gamma", "in_progress"), ("04-delta", "pending")]
            for pane in PANES:
                with self.subTest(module=pane.__name__):
                    rows, seen = self.tree(pane, repo, runs, records, chats, stages)
                    self.assertEqual([(row["section"], row.get("id") or row["role"]) for row in rows], [
                        ("cards", "01-alpha"), ("seats", "worker"),
                        ("cards", "02-beta"), ("seats", "fixer"), ("seats", "referee"),
                        ("cards", "03-gamma"), ("cards", "04-delta")])
                    worker, fixer, referee = (row for row in rows if row["section"] == "seats")
                    self.assertEqual((worker["name"], fixer["name"], referee["name"]), ("worker", "fix", "referee"))
                    self.assertEqual(fixer["status"], "waiting_input")
                    self.assertIs(seen[fixer["key"]], seen["beta"])
                    self.assertEqual(pane.seat_card_key(fixer["key"]), rows[2]["key"])
                    self.assertEqual(pane.row_run(seen, fixer, "seats"), (repo, "run-o"))
                    self.assertEqual(pane.seat_card_key(rows[2]["key"]), None)

    def test_a_seat_row_goes_when_its_dispatch_exits_or_its_chat_is_gone(self):
        with tempfile.TemporaryDirectory() as repo:
            stages = [("01-alpha", "in_progress"), ("02-beta", "verifier_failed")]
            records = {"alpha": dict(source="cc"), "beta": dict(source="codex")}
            fixer = dispatch(repo, "02-beta", "fixer", 101, ["beta"], "codex")
            for pane in PANES:
                with self.subTest(module=pane.__name__):
                    live, _ = self.tree(pane, repo, [dispatch(repo, "01-alpha", "worker", 100, ["alpha"]), fixer],
                                        records, [chat("alpha"), chat("beta")], stages)
                    self.assertEqual([row["section"] for row in live], ["cards", "seats", "cards", "seats"])
                    exited, _ = self.tree(pane, repo, [fixer], records, [chat("alpha"), chat("beta")], stages)
                    self.assertEqual([row.get("id") or row["role"] for row in exited], ["01-alpha", "02-beta", "fixer"])
                    vanished, _ = self.tree(pane, repo, [fixer], records, [chat("alpha")], stages)
                    self.assertEqual([row["section"] for row in vanished], ["cards", "cards"])
                    idle, _ = self.tree(pane, repo, [], records, [], stages)
                    self.assertEqual([row["section"] for row in idle], ["cards", "cards"])

    def test_the_snapshot_records_each_dispatch_s_matched_chats(self):
        with tempfile.TemporaryDirectory() as repo:
            runs = [dict(key=("dispatch", repo, "01-alpha", "worker", 100), repo=repo, run_id="run-o",
                         stage="01-alpha", role="worker", source="cc", pids={100}, thread=CLAUDE_THREAD),
                    dict(key=("dispatch", repo, "03-gamma", "verifier", 102), repo=repo, run_id="run-o",
                         stage="03-gamma", role="verifier", source="cc", pids={102}, thread=None),
                    dict(key=("waiting", repo, "run-b"), repo=repo, run_id="run-b", stage="", role="waiting",
                         source="", pids=set(), thread=None)]
            chats = [chat("alpha"), chat("other")]
            records = {"alpha": dict(source="cc", harness_session_id=CLAUDE_THREAD), "other": dict(source="cc")}
            for pane in PANES:
                with self.subTest(module=pane.__name__), ExitStack() as stack:
                    for name, value in (("active_runs", runs), ("finished_runs", []), ("current_alerts", []),
                                        ("orchestrators", {}), ("run_figures", (None, None)), ("stage_models", [])):
                        stack.enter_context(patch.object(pane, name, return_value=value))
                    stack.enter_context(patch.object(pane, "session_snapshot",
                                                     side_effect=lambda *_: ([dict(c) for c in chats],
                                                                             {k: dict(v) for k, v in records.items()}, "")))
                    pages, seen, _ = pane.dashboard_snapshot(set())
                    self.assertEqual([seen[run["key"]]["chats"] for run in runs], [["alpha"], [], []])
                    self.assertEqual([row["key"] for row in pages["agents"]], ["other"])
                    self.assertEqual([row["key"] for row in pages["all_agents"]], ["alpha", "other"])

    def test_a_seat_row_is_indented_past_the_stage_and_never_names_its_card_or_repo(self):
        row = dict(key=("seat", "card", "run"), section="seats", card="02-beta", role="fixer", name="fix",
                   status="working", target=("/r/orchard", "run-o", "orchard · 02"))
        record = dict(source="codex", last_activity="2026-12-16T09:00:00Z")
        now = datetime(2026, 12, 16, 9, 5, tzinfo=timezone.utc)
        layout = [("stage", 4, 10), ("status", 16, 8)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                painted = []
                pane.paint_seat_row(lambda y, x, text, style=0: painted.append((x, text)), 5, 2, row, record,
                                    now, 60, layout, {}, 0, "↵ activity")
                self.assertEqual([text for _, text in painted], ["└ fix", "Codex", "5m", "working", "↵ activity"])
                self.assertGreater(painted[0][0], 2 + 4)
                narrow = []
                pane.paint_seat_row(lambda y, x, text, style=0: narrow.append(text), 5, 2, row, record,
                                    now, 21, layout, {}, 0)
                self.assertEqual(narrow, ["└ fix", "Codex"])
                self.assertFalse(any("02-beta" in text or "orchard" in text for _, text in painted))

    def test_the_seat_detail_shows_role_model_and_latest_reply(self):
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"HOME": home}):
            jsonl(Path(home) / ".claude/projects/orchard" / f"{CLAUDE_THREAD}.jsonl",
                  claude_steps("Zephyr ledger updated", "Edit", dict(file_path="src/zephyr.py")))
            row = dict(key=("seat", "c", "r"), section="seats", card="01-alpha", role="worker", name="worker",
                       status="working")
            record = dict(source="cc", harness_session_id=CLAUDE_THREAD)
            for pane in PANES:
                with self.subTest(module=pane.__name__):
                    lines = [line for line, *_ in pane.selection_details(row, record, "seats", 60, 10, False, {})]
                    self.assertEqual(lines[0], "Worker · 01-alpha")
                    self.assertTrue(lines[1].startswith("Claude"))
                    self.assertIn("  Zephyr ledger updated", lines)
                    with patch.object(packaged_pane, "session_model", return_value="Opus 5.5 H"):
                        lines = [line for line, *_ in pane.selection_details(row, record, "seats", 60, 10, False, {})]
                    self.assertTrue(lines[1].startswith("Claude · Opus 5.5 H"))
                    quiet = pane.selection_details(row, dict(source="cc"), "seats", 60, 10, False, {})
                    self.assertIn("No reply yet", quiet[-1][0])

    def test_the_seat_detail_reads_a_long_one_prompt_transcript_from_its_tail(self):
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"HOME": home}):
            steps = [dict(type="user", message=dict(role="user", content="Brief"))]
            for n in range(400):
                steps.append(dict(type="assistant", message=dict(role="assistant", content=[
                    dict(type="text", text=f"step {n} " + "y" * 800)])))
                steps.append(dict(type="user", message=dict(role="user", content=[
                    dict(type="tool_result", tool_use_id="t", content="ok")])))
            steps.append(dict(type="assistant", message=dict(role="assistant", content="Final word")))
            path = Path(home) / ".claude/projects/orchard" / f"{CLAUDE_THREAD}.jsonl"
            jsonl(path, steps)
            self.assertGreater(path.stat().st_size, packaged_pane.ACTIVITY_TAIL)
            row = dict(key=("seat", "c", "r"), section="seats", card="01-alpha", role="worker", name="worker",
                       status="working")
            record = dict(source="cc", harness_session_id=CLAUDE_THREAD)
            reader = packaged_pane.read_last_turn
            calls = []

            def tail_only_reader(*args, **kwargs):
                calls.append(kwargs.get("tail_only"))
                return reader(*args, **kwargs)

            with patch.object(packaged_pane, "read_last_turn", tail_only_reader):
                for pane in PANES:
                    with self.subTest(module=pane.__name__):
                        lines = [line for line, *_ in pane.selection_details(row, record, "seats", 60, 10, False, {})]
                        self.assertEqual(lines[-1], "  Final word")
                        short = [line for line, *_ in pane.selection_details(row, record, "seats", 60, 3, False, {})]
                        self.assertEqual(short, ["Worker · 01-alpha", "Claude", "  Final word"])
                        tiny = [line for line, *_ in pane.selection_details(row, record, "seats", 60, 2, False, {})]
                        self.assertEqual(tiny, ["Worker · 01-alpha", "  Final word"])
            self.assertTrue(calls)
            self.assertEqual(set(calls), {True})

    def test_the_last_turn_reader_stops_at_its_tail_for_a_seat(self):
        brief = json.dumps(dict(type="user", message=dict(role="user", content="Brief"))) + "\n"
        filler = json.dumps(dict(type="assistant", message=dict(role="assistant", content="z" * 1000))) + "\n"
        late = json.dumps(dict(type="assistant", message=dict(role="assistant", content="late reply"))) + "\n"
        data = (brief + filler * 300 + late).encode()
        transcript = FakeTranscript(data)
        self.assertEqual(packaged_pane.read_last_reply("cc", transcript, 3, len(data)), "late reply")
        self.assertLessEqual(transcript.stream.consumed, 65536)
        whole = FakeTranscript(data)
        self.assertEqual(packaged_pane.read_last_turn("cc", whole, 3, len(data)), ("Brief", "late reply"))
        self.assertEqual(whole.stream.consumed, len(data) + 65536)

    def test_both_modules_offer_help_for_the_activity_page(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                self.assertIs(pane.PAGE_HELP["seat"], packaged_pane.SEAT_ACTIVITY_HELP)


class SeatActivityTests(unittest.TestCase):
    def test_claude_activity_lists_replies_and_one_line_per_tool_call(self):
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"HOME": home}):
            jsonl(Path(home) / ".claude/projects/orchard" / f"{CLAUDE_THREAD}.jsonl", [
                *claude_steps("Zephyr ledger updated", "Edit", dict(file_path="src/zephyr.py", old_string="x")),
                dict(type="user", message=dict(role="user", content=[dict(type="tool_result", content="ok")])),
                dict(type="assistant", message=dict(role="assistant", content=[
                    dict(type="tool_use", name="Bash", input=dict(command="pytest -q\n  tests", description="Run"))])),
                dict(type="assistant", message=dict(role="assistant", content="Done.")),
            ])
            items = packaged_pane.recent_activity(("cc", CLAUDE_THREAD))
            self.assertEqual(items, (("text", "Zephyr ledger updated"), ("tool", "Edit", "src/zephyr.py"),
                                     ("tool", "Bash", "pytest -q tests"), ("text", "Done.")))
            lines = [line for line, _ in packaged_pane.seat_activity_lines(items, 40, {}, "cc")]
            self.assertEqual(lines, ["Zephyr ledger updated", "• Edit  src/zephyr.py", "• Bash  pytest -q tests",
                                     "", "Done."])

    def test_codex_activity_lists_replies_and_tool_calls(self):
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"CODEX_HOME": home}):
            jsonl(Path(home) / "sessions/2026/12/02" / f"rollout-2026-12-02T08-00-00-{CODEX_THREAD}.jsonl", [
                dict(type="response_item", payload=dict(type="message", role="user", content=[
                    dict(type="input_text", text="Repair 02-beta")])),
                dict(type="response_item", payload=dict(type="message", role="assistant", content=[
                    dict(type="output_text", text="Quokka fix applied")])),
                dict(type="response_item", payload=dict(type="function_call", name="shell",
                                                        arguments=json.dumps(dict(command=["bash", "-lc", "pytest -q"])))),
                dict(type="response_item", payload=dict(type="function_call", name="exec_command",
                                                        arguments=json.dumps(dict(cmd="git status")))),
                dict(type="response_item", payload=dict(type="custom_tool_call", name="apply_patch",
                                                        input="*** Begin Patch\n*** Update File: src/quokka.py\n@@\n")),
                dict(type="event_msg", payload=dict(type="agent_message", message="ignored")),
            ])
            items = packaged_pane.recent_activity(("codex", CODEX_THREAD))
            self.assertEqual(items, (("text", "Quokka fix applied"), ("tool", "shell", "pytest -q"),
                                     ("tool", "exec_command", "git status"), ("tool", "apply_patch", "src/quokka.py")))
            self.assertEqual(packaged_pane.recent_activity(("codex", "3c3c3c3c-3333-4333-8333-333333333333")), ())

    def test_a_large_transcript_is_read_from_its_tail_only(self):
        early = json.dumps(dict(type="assistant", message=dict(role="assistant", content="early reply"))) + "\n"
        filler = json.dumps(dict(type="progress", data="x" * 1000)) + "\n"
        late = json.dumps(dict(type="assistant", message=dict(role="assistant", content="late reply"))) + "\n"
        data = (early + filler * 600 + late).encode()
        self.assertGreater(len(data), 2 * packaged_pane.ACTIVITY_TAIL)
        transcript = FakeTranscript(data)
        items = packaged_pane.read_recent_activity("cc", transcript, 1, len(data))
        self.assertEqual(items, (("text", "late reply"),))
        self.assertLessEqual(transcript.stream.consumed, packaged_pane.ACTIVITY_TAIL)

    def test_activity_keeps_only_the_latest_steps(self):
        steps = [dict(type="assistant", message=dict(role="assistant", content=f"step {n}"))
                 for n in range(packaged_pane.ACTIVITY_ITEMS + 50)]
        data = "".join(json.dumps(step) + "\n" for step in steps).encode()
        items = packaged_pane.read_recent_activity("cc", FakeTranscript(data), 2, len(data))
        self.assertEqual(len(items), packaged_pane.ACTIVITY_ITEMS)
        self.assertEqual(items[-1], ("text", f"step {packaged_pane.ACTIVITY_ITEMS + 49}"))

    def test_the_activity_page_shows_the_newest_steps_and_marks_an_ended_seat(self):
        class Screen:
            def __init__(self):
                self.text = {}

            def getmaxyx(self):
                return 6, 50

            def erase(self):
                self.text.clear()

            def addstr(self, y, x, text, style=0):
                self.text[y] = text

            def refresh(self):
                pass

        items = tuple(("text", f"reply {n}") for n in range(10))
        view = dict(key="seat", title="Worker · 01-alpha · Claude", source="cc", identity=("cc", CLAUDE_THREAD))
        screen = Screen()
        with patch.object(packaged_pane, "recent_activity", return_value=items):
            offset, at_end = packaged_pane.draw_seat_activity(screen, view, True, 10 ** 9, {}, "")
            self.assertTrue(at_end)
            self.assertEqual(screen.text[0], "Worker · 01-alpha · Claude")
            self.assertEqual(screen.text[4], "reply 9")
            _, at_end = packaged_pane.draw_seat_activity(screen, view, False, offset - 1, {}, "")
            self.assertFalse(at_end)
            self.assertEqual(screen.text[0], "Worker · 01-alpha · Claude · ended")


if __name__ == "__main__":
    unittest.main()

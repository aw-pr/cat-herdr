import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment  # noqa: F401
    from .test_agents_feed import Screen, feed
else:
    import _isolated_environment  # noqa: F401
    from test_agents_feed import Screen, feed

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import activity, native as native_hooks, saved, als_pane as packaged_pane
from src.cat_herdr.usage import Usage, log_path, session_model, session_usage

CLAUDE_ONE = "1a1a1a1a-1111-4111-8111-111111111111"
CLAUDE_TWO = "1b1b1b1b-1111-4111-8111-111111111111"
CODEX_ONE = "2a2a2a2a-2222-4222-8222-222222222222"
CODEX_TWO = "2b2b2b2b-2222-4222-8222-222222222222"
CODEX_THREE = "2c2c2c2c-2222-4222-8222-222222222222"


def line(second, fraction="", **data):
    return json.dumps(dict(timestamp=f"2026-12-20T10:{second // 60:02d}:{second % 60:02d}{fraction}Z", **data)) + "\n"


def claude_text(second, text, fraction="", **message):
    return line(second, fraction, type="assistant", message=dict(content=[dict(type="text", text=text)], **message))


def codex_text(second, text, fraction=""):
    return line(second, fraction, type="response_item", payload=dict(
        type="message", role="assistant", content=[dict(type="output_text", text=text)]))


def codex_turn(second, **payload):
    return line(second, type="turn_context", payload=payload)


def codex_tokens(second, total):
    return line(second, type="event_msg", payload=dict(type="token_count", info=dict(
        total_token_usage=dict(total_tokens=total))))


def row(key, **tmux):
    return dict(key=key, name=key, **(dict(tmux=tmux) if tmux else {}))


def shown(events):
    return [(event["key"], event["kind"], event["text"]) for event in events]


class ChatActivityCase(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex")))
        # No test may ask a real tmux server for its pane marks.
        self.marks = self.stack.enter_context(patch.object(saved, "pane_marks", return_value={}))
        activity._cache.clear()
        activity._prompts.clear()
        log_path.cache_clear()
        self.addCleanup(activity._cache.clear)
        self.addCleanup(log_path.cache_clear)

    def claude(self, sid, text):
        path = self.home / ".claude/projects/demo" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def codex(self, sid, text):
        path = self.home / ".codex/sessions/2026/12/20" / f"rollout-2026-12-20T10-00-00-{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class CodexPaneCase(ChatActivityCase):
    def snapshot(self, pane, panes, native=(), published=(), details=None):
        with patch.object(pane, "agent_panes", return_value=panes), \
             patch.object(pane, "cctop_sessions", return_value=(published, "")), \
             patch.object(pane, "details_for", return_value=details or {}), \
             patch.object(pane, "snapshots", return_value=native), \
             patch.object(pane, "fallback_state", return_value="idle"):
            pages, records, _ = pane.dashboard_snapshot(set(), pane.Settings(autometta=False))
        return pane.agent_list(pages["agents"], True), records

    def pane(self, key, sid):
        return dict(key=key, name=key, address=key, source="codex", pane="%" + key,
                    pid=123, socket="server", tty="tty", args=["codex", "resume", sid])


class CodexPaneActivity(CodexPaneCase):
    def test_server_hook_without_coordinates_supplies_age_on_the_exact_resumed_pane(self):
        native = dict(provider="codex", sid=CODEX_ONE, label="working", pane="", socket="", pid=0,
                      activity="2026-12-20T10:00:23Z")
        for pane in (als_pane, packaged_pane):
            target = self.pane("1", CODEX_ONE)
            rows, records = self.snapshot(pane, [target], [native])
            self.assertEqual([(r["key"], r["status"]) for r in rows], [("1", "working")])
            self.assertIs(rows[0]["tmux"], target)
            self.assertEqual(records["1"]["last_activity"], native["activity"])

    def test_shared_server_record_keeps_newer_time_and_the_real_jump_target(self):
        published = [dict(cctop_session_id="published", name="different", status="working")]
        native = dict(provider="codex", sid=CODEX_ONE, label="working", pane="", socket="", pid=0,
                      activity="2026-12-20T10:00:01Z")
        for pane in (als_pane, packaged_pane):
            record = dict(source="codex", harness_session_id=CODEX_ONE, last_activity="2026-12-20T10:01:23Z",
                          pid=999, terminal=dict(multiplexer=dict(name="tmux", socket="server", pane_id="%0")))
            target = self.pane("1", CODEX_ONE)
            rows, records = self.snapshot(pane, [target], [native], published, {"published": record})
            self.assertEqual([r["key"] for r in rows], ["1"])
            self.assertIs(rows[0]["tmux"], target)
            self.assertEqual(records["1"]["last_activity"], "2026-12-20T10:01:23Z")
            self.assertNotIn("published", records)

    def test_unresolved_duplicate_and_ended_threads_do_not_steal_a_hook(self):
        for label in ("idle", "ended"):
            native = dict(provider="codex", sid=CODEX_ONE, label=label, pane="", socket="", pid=0,
                          activity="2026-12-20T10:00:23Z")
            panes = [self.pane("1", CODEX_ONE)]
            if label == "idle":
                panes.append(self.pane("2", CODEX_ONE))
            rows, records = self.snapshot(packaged_pane, panes, [native])
            self.assertEqual(sum(bool(r["tmux"]) for r in rows), len(panes))
            for target in panes:
                self.assertNotIn("harness_session_id", records[target["key"]])
                self.assertNotIn("last_activity", records[target["key"]])

    def test_transcript_fallback_interleaves_providers_and_keeps_status_priority(self):
        self.codex(CODEX_ONE, codex_text(9, "Latest") + codex_text(20, "Partial").rstrip())
        self.codex(CODEX_TWO, codex_text(1, "Earlier"))
        for pane in (als_pane, packaged_pane):
            panes = [self.pane("1", CODEX_TWO), self.pane("2", CODEX_ONE)]
            rows, records = self.snapshot(pane, panes)
            self.assertEqual([r["key"] for r in rows], ["2", "1"])
            self.assertEqual(records["2"]["last_activity"], "2026-12-20T10:00:09+00:00")
            rows.extend(dict(key=k, name=k, status=status, tmux={"session": k}) for k, status in
                        (("unknown", "idle"), ("claude", "idle"), ("busy", "working"), ("waiting", "waiting_input")))
            records["claude"] = dict(source="cc", last_activity="2026-12-20T10:00:05Z")
            ordered = pane.agent_list(pane.prepare_agents(rows, records), False)
            self.assertEqual([r["key"] for r in ordered], ["busy", "waiting", "2", "claude", "1", "unknown"])


class RestoredCodexPane(CodexPaneCase):
    """A Codex pane reopened on a thread whose native record still says ended."""

    PANES = (als_pane, packaged_pane)
    TRANSCRIPT = codex_turn(1, model="gpt-6.3-astra", effort="high") + codex_tokens(2, 12345) + codex_text(3, "Done")
    AGE = "2026-12-20T10:00:03+00:00"

    def setUp(self):
        super().setUp()
        self.marks.return_value = {"%1": f"codex:{CODEX_ONE}"}

    def ended(self, sid=CODEX_ONE, label="ended"):
        return dict(provider="codex", sid=sid, label=label, pane="", socket="", pid=0, activity="2026-12-20T10:09:00Z")

    def readings(self, records, key="1"):
        record = records[key]
        return session_model(record), session_usage(record).total, record.get("last_activity")

    def assert_no_fallback(self, panes=None, natives=None):
        panes = [self.pane("1", CODEX_ONE)] if panes is None else panes
        for pane in self.PANES:
            rows, records = self.snapshot(pane, panes, [self.ended()] if natives is None else natives)
            self.assertEqual(sorted(r["key"] for r in rows if r["tmux"]), sorted(p["key"] for p in panes))
            for target in panes:
                self.assertEqual(self.readings(records, target["key"]), ("", None, None))
                self.assertNotIn("restored_session_id", records[target["key"]])

    def test_a_restored_pane_shows_its_transcript_without_reviving_the_session(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        for pane in self.PANES:
            target = self.pane("1", CODEX_ONE)
            rows, records = self.snapshot(pane, [target], [self.ended()])
            self.assertEqual([(r["key"], r["name"], r["status"]) for r in rows], [("1", "1", "idle")])
            self.assertIs(rows[0]["tmux"], target)
            self.assertEqual(self.readings(records), ("GPT-6.3 Astra H", 12345, self.AGE))
            self.assertEqual(list(records), ["1"])
            self.assertNotIn("harness_session_id", records["1"])
            self.assertIsNone(native_hooks.published_identity(records["1"]))
            self.assertIsNone(packaged_pane.reopen_identity(records["1"]))

    def test_effort_follows_the_latest_valid_turn(self):
        first = codex_turn(1, model="gpt-6.3-astra", effort="high")
        for later, expected in (
            (codex_turn(2, model="gpt-6.1-sol", effort="low"), "GPT-6.1 Sol L"),
            (codex_turn(2, model="gpt-6.3-astra", effort="turbo"), "GPT-6.3 Astra"),
            (codex_turn(2, model="gpt-6.3-astra"), "GPT-6.3 Astra"),
            (codex_turn(2, model=7, effort="low"), "GPT-6.3 Astra H"),
            (codex_turn(2, effort="low"), "GPT-6.3 Astra H"),
            (codex_turn(2, model="gpt-6.1-sol", effort="low").rstrip(), "GPT-6.3 Astra H"),
        ):
            with self.subTest(later=later):
                self.codex(CODEX_ONE, first + later)
                for pane in self.PANES:
                    _, records = self.snapshot(pane, [self.pane("1", CODEX_ONE)], [self.ended()])
                    self.assertEqual(self.readings(records), (expected, None, None))

    def test_a_malformed_turn_after_a_long_log_keeps_the_last_valid_one(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT + codex_text(4, "x" * 70000) + codex_turn(5, model="")
                   + codex_tokens(6, 20000))
        for pane in self.PANES:
            _, records = self.snapshot(pane, [self.pane("1", CODEX_ONE)], [self.ended()])
            self.assertEqual(self.readings(records)[:2], ("GPT-6.3 Astra H", 20000))

    def test_missing_and_partial_logs_show_only_known_values(self):
        target = self.pane("1", CODEX_ONE)
        # A model named on the command line is not an observation of the chat.
        target["args"] = ["codex", "resume", "--model", "gpt-6.1-sol", CODEX_ONE]
        for text, expected in (
            (None, ("", None, None)),
            ("", ("", None, None)),
            ("not json\n[1]\n", ("", None, None)),
            (codex_tokens(2, 12345), ("", 12345, None)),
            (codex_text(3, "Done"), ("", None, self.AGE)),
            (codex_text(3, "Done") + codex_text(9, "Unfinished").rstrip(), ("", None, self.AGE)),
        ):
            with self.subTest(text=text):
                if text is not None:
                    self.codex(CODEX_ONE, text)
                for pane in self.PANES:
                    rows, records = self.snapshot(pane, [target], [self.ended()])
                    self.assertEqual(self.readings(records), expected)
                    self.assertEqual([(r["key"], r["status"]) for r in rows], [("1", "idle")])

    def test_missing_mismatched_and_malformed_evidence_gets_no_fallback(self):
        for sid in (CODEX_ONE, CODEX_TWO):
            self.codex(sid, self.TRANSCRIPT)
        good = {"%1": f"codex:{CODEX_ONE}"}
        resumed = ["codex", "resume", CODEX_ONE]
        for marks, args in (
            ({}, resumed), ({"%2": f"codex:{CODEX_ONE}"}, resumed), ({"%1": f"codex:{CODEX_TWO}"}, resumed),
            ({"%1": f"claude:{CODEX_ONE}"}, resumed), ({"%1": CODEX_ONE}, resumed), ({"%1": "codex:"}, resumed),
            ({"%1": "codex:*"}, resumed), ({"%1": f"codex:{CODEX_ONE}:x"}, resumed),
            (good, ["codex"]), (good, None), (good, ["codex", "resume"]), (good, ["codex", "resume", "--last"]),
            (good, ["codex", "resume", CODEX_ONE[:-1]]), (good, ["codex", "resume", "*"]),
            (good, ["codex", "fork", CODEX_ONE]), (good, ["codex", "resume", CODEX_TWO]),
        ):
            with self.subTest(marks=marks, args=args):
                self.marks.return_value = marks
                self.assert_no_fallback([dict(self.pane("1", CODEX_ONE), args=args)],
                                        [self.ended(), self.ended(CODEX_TWO)])

    def test_a_thread_named_by_two_live_panes_gets_no_fallback(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        mark = f"codex:{CODEX_ONE}"
        first, second = self.pane("1", CODEX_ONE), self.pane("2", CODEX_ONE)
        for marks, other in (
            ({"%1": mark, "%2": mark}, second),
            ({"%1": mark}, second),
            ({"%1": mark, "%2": mark}, dict(second, args=["codex"])),
            ({"%1": mark, "%2": mark}, dict(second, args=["codex", "resume", CODEX_TWO])),
        ):
            with self.subTest(marks=marks, args=other["args"]):
                self.marks.return_value = marks
                self.assert_no_fallback([first, other])

    def test_detached_duplicate_and_other_providers_native_records_get_no_fallback(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        for natives in ([self.ended(label="detached")], [self.ended(), self.ended(label="detached")],
                        [self.ended(), self.ended()]):
            with self.subTest(natives=natives):
                self.assert_no_fallback(natives=natives)
        # With no Codex record at all the existing binding applies, not the restored one.
        for pane in self.PANES:
            _, records = self.snapshot(pane, [self.pane("1", CODEX_ONE)], [dict(self.ended(), provider="pi")])
            self.assertEqual(records["1"].get("harness_session_id"), CODEX_ONE)
            self.assertNotIn("restored_session_id", records["1"])

    def test_publisher_records_keep_their_exclusions(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        self.codex(CODEX_TWO, codex_turn(1, model="gpt-6.1-sol", effort="low"))
        published = [dict(cctop_session_id="published", name="feed", status="idle")]
        record = dict(source="codex", harness_session_id=CODEX_ONE)
        for pane in self.PANES:
            rows, records = self.snapshot(pane, [self.pane("1", CODEX_ONE)], [self.ended()], published,
                                          {"published": dict(record, ended_at="2026-12-20T10:08:00Z")})
            self.assertEqual([r["key"] for r in rows], ["1"])
            self.assertEqual(self.readings(records), ("", None, None))
            self.assertNotIn("restored_session_id", records["1"])
        here = dict(pid=123, terminal=dict(multiplexer=dict(name="tmux", socket="/server", pane_id="%1")))
        target = dict(self.pane("1", CODEX_ONE), socket="/server")
        for claimed, model in ((dict(record, **here, harness_session_id=CODEX_TWO), "GPT-6.1 Sol L"),
                               (dict(source="codex", **here), "")):
            with self.subTest(claimed=claimed):
                for pane in self.PANES:
                    rows, records = self.snapshot(pane, [target], [self.ended()], published, {"published": claimed})
                    self.assertEqual([r["key"] for r in rows], ["1"])
                    self.assertNotIn("restored_session_id", records["1"])
                    self.assertEqual(session_model(records["1"]), model)

    def test_a_thread_published_on_another_pane_or_twice_gets_no_fallback(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        record = dict(source="codex", harness_session_id=CODEX_ONE)
        elsewhere = dict(pid=123, terminal=dict(multiplexer=dict(name="tmux", socket="/server", pane_id="%2")))
        panes = [dict(self.pane(key, CODEX_ONE), socket="/server", title="", cwd="") for key in ("1", "2")]
        panes[1]["args"] = ["codex"]
        for targets, claims in ((panes, [dict(record, **elsewhere)]), (panes[:1], [record, record])):
            with self.subTest(claims=claims):
                names = [f"published-{number}" for number in range(len(claims))]
                published = [dict(cctop_session_id=name, name=name, status="idle") for name in names]
                for pane in self.PANES:
                    details = {name: dict(claim) for name, claim in zip(names, claims)}
                    rows, records = self.snapshot(pane, targets, [self.ended()], published, details)
                    self.assertEqual([r["key"] for r in rows], ["1"])
                    self.assertEqual(self.readings(records), ("", None, None))
                    self.assertNotIn("restored_session_id", records["1"])

    def test_a_loose_publisher_record_of_the_same_thread_leaves_one_row_on_the_pane(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        published = [dict(cctop_session_id="published", name="feed", status="working")]
        details = {"published": dict(source="codex", harness_session_id=CODEX_ONE,
                                     last_activity="2026-12-20T10:08:00Z")}
        for pane in self.PANES:
            target = dict(self.pane("1", CODEX_ONE), title="", cwd="")
            rows, records = self.snapshot(pane, [target], [self.ended()], published, details)
            self.assertEqual([(r["key"], r["status"]) for r in rows], [("1", "idle")])
            self.assertIs(rows[0]["tmux"], target)
            self.assertEqual(self.readings(records), ("GPT-6.3 Astra H", 12345, self.AGE))

    def test_a_real_resume_takes_over_from_the_fallback_and_the_store_is_only_read(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.home / "state")):
            def hook(name, **extra):
                native_hooks.ingest("codex", dict(session_id=CODEX_ONE, hook_event_name=name, **extra))

            for pane in self.PANES:
                hook("SessionStart", source="resume")
                hook("SessionEnd")
                before = native_hooks.db_path().read_bytes()
                target = self.pane("1", CODEX_ONE)
                rows, records = self.snapshot(pane, [target], native_hooks.snapshots())
                self.assertEqual(records["1"]["restored_session_id"], CODEX_ONE)
                self.assertEqual(self.readings(records), ("GPT-6.3 Astra H", 12345, self.AGE))
                self.assertEqual(native_hooks.db_path().read_bytes(), before)
                self.assertEqual([item["label"] for item in native_hooks.snapshots()], ["ended"])

                hook("SessionStart", source="resume")
                hook("UserPromptSubmit")
                live = native_hooks.snapshots()
                rows, records = self.snapshot(pane, [target], live)
                self.assertEqual([(r["key"], r["status"]) for r in rows], [("1", "working")])
                self.assertIs(rows[0]["tmux"], target)
                self.assertEqual(records["1"]["harness_session_id"], CODEX_ONE)
                self.assertNotIn("restored_session_id", records["1"])
                self.assertEqual(self.readings(records), ("GPT-6.3 Astra H", 12345, live[0]["activity"]))

    def test_a_published_identity_outranks_a_restored_one(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        record = dict(source="codex", harness_session_id=CODEX_TWO, restored_session_id=CODEX_ONE)
        self.assertEqual((session_model(record), session_usage(record)), ("", Usage()))
        for source, sid in (("cc", CODEX_ONE), ("codex", "*"), ("codex", 7)):
            record = dict(source=source, restored_session_id=sid)
            self.assertEqual((session_model(record), session_usage(record)), ("", Usage()))

    def test_age_and_usage_follow_later_transcript_records(self):
        path = self.codex(CODEX_ONE, self.TRANSCRIPT)
        for pane in self.PANES:
            path.write_text(self.TRANSCRIPT)
            for text, expected in (("", (12345, self.AGE)),
                                   (codex_tokens(30, 45678) + codex_text(31, "More"),
                                    (45678, "2026-12-20T10:00:31+00:00"))):
                with path.open("a") as stream:
                    stream.write(text)
                _, records = self.snapshot(pane, [self.pane("1", CODEX_ONE)], [self.ended()])
                self.assertEqual(self.readings(records)[1:], expected)

    def test_marks_are_read_only_for_an_ended_thread_on_a_command_line(self):
        for natives, reads in (([], 0), ([self.ended(CODEX_TWO)], 0), ([self.ended(label="working")], 0),
                               ([self.ended()], 1)):
            with self.subTest(natives=natives):
                self.marks.reset_mock()
                self.snapshot(packaged_pane, [self.pane("1", CODEX_ONE)], natives)
                self.assertEqual(self.marks.call_count, reads)

    def test_the_row_reads_the_same_with_chat_lines_on_and_off(self):
        self.codex(CODEX_ONE, self.TRANSCRIPT)
        for pane in self.PANES:
            rows, records = self.snapshot(pane, [self.pane("1", CODEX_ONE), dict(self.pane("2", ""), args=["codex"])],
                                          [self.ended()])
            rows[0]["name"] = "restored"
            events = pane.read_activity(rows, records)
            self.assertEqual(shown(events), [("1", "text", "Done")])
            pages = dict(agents=rows, runs=[], alerts=[], failures=[])
            drawn = {}
            for chat_lines in (False, True):
                activity_feed = feed(pane, events)
                if chat_lines:
                    activity_feed.toggle_chat()
                screen = Screen(30, 140)
                with patch.object(pane, "paint_window", return_value={}):
                    hits, _, _ = pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents", {},
                                           autometta_available=False, activity=activity_feed)
                self.assertEqual(sorted(set(hits.values())), [0, 1])
                drawn[chat_lines] = screen.line(screen.row_of("restored"))
            self.assertIn("GPT-6.3 Astra H", drawn[False])
            self.assertIn("12k", drawn[False])
            self.assertTrue(drawn[False].startswith("›"))
            self.assertEqual(drawn[True], drawn[False])


class TailBoundaryTest(ChatActivityCase):
    def padded(self, second, text, length):
        """A dated Claude record exactly `length` bytes long, newline included."""
        message = dict(content=[dict(type="text", text=text)])
        bare = line(second, type="assistant", message=message, pad="")
        return line(second, type="assistant", message=message, pad="x" * (length - len(bare)))

    def test_tool_traffic_does_not_evict_messages_or_mix_cached_views(self):
        tools = "".join(line(n, type="response_item", payload=dict(type="function_call", name="exec_command"))
                        for n in range(3, 210))
        self.codex(CODEX_ONE, codex_text(1, "Ready") + tools)
        records = {"a": dict(source="codex", harness_session_id=CODEX_ONE)}
        for _ in range(2):
            self.assertEqual(activity.collect([row("a")], records)[-1]["kind"], "tool")
            self.assertEqual(shown(activity.collect([row("a")], records, text_only=True)),
                             [("a", "text", "Ready")])

    def test_feed_keeps_replies_across_large_tool_results_for_both_providers(self):
        for source, sid, write, text in (("cc", CLAUDE_ONE, self.claude, claude_text),
                                         ("codex", CODEX_ONE, self.codex, codex_text)):
            with self.subTest(source=source):
                records = {"chat": dict(source=source, harness_session_id=sid)}
                noise = line(4, type="user", output="x" * (activity.TAIL_BYTES * 7))
                path = write(sid, text(1, "first") + text(2, "second") + noise + text(3, "third") + noise)
                self.assertEqual(activity.collect([row("chat")], records), [])

                def messages():
                    return [e["text"] for e in activity.collect([row("chat")], records, text_only=True)]
                self.assertEqual(messages(), ["first", "second", "third"])
                with patch.object(Path, "open", side_effect=AssertionError("uncached read")):
                    self.assertEqual(messages(), ["first", "second", "third"])
                with path.open("a") as stream:
                    stream.write(text(5, "last") + text(6, "partial").rstrip())
                self.assertEqual(messages()[-3:], ["second", "third", "last"])
                path.write_text(text(7, "replacement"))
                self.assertEqual(messages(), ["replacement"])

    def test_feed_looks_past_a_partial_write_but_stops_at_the_lookback_limit(self):
        padding = line(1, type="user", output="a" * (activity.TAIL_BYTES + 50))
        fragment = codex_text(3, "x" * (activity.TAIL_BYTES + 1)).rstrip()
        self.codex(CODEX_ONE, codex_text(0, "outside") + padding + codex_text(2, "inside") + fragment)
        records = {"chat": dict(source="codex", harness_session_id=CODEX_ONE)}
        with patch.object(activity, "FEED_LOOKBACK", activity.TAIL_BYTES * 2):
            events = activity.collect([row("chat")], records, text_only=True)
        self.assertEqual(shown(events), [("chat", "text", "inside")])

    def test_a_far_prompt_is_remembered_as_the_transcript_grows(self):
        def prompt(second, text):
            return line(second, type="user", message=dict(content=text), origin=dict(kind="human"))

        records = {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)}

        def messages():
            return [(e["kind"], e["text"]) for e in activity.collect([row("a")], records, text_only=True)]

        noise = line(2, type="user", output="x" * (activity.TAIL_BYTES + 100))
        with patch.object(activity, "FEED_LOOKBACK", activity.TAIL_BYTES * 3):
            path = self.claude(CLAUDE_ONE, prompt(1, "Far away") + noise)
            self.assertEqual(messages(), [("prompt", "Far away")])
            for n in range(4):
                with path.open("a") as stream:
                    stream.write(noise + claude_text(3 + n, f"reply {n}"))
                self.assertEqual((messages()[0], messages()[-1]), (("prompt", "Far away"), ("text", f"reply {n}")))
            late = prompt(20, "Written in two parts")
            with path.open("a") as stream:
                stream.write(late[:30])
            self.assertEqual(messages()[0], ("prompt", "Far away"))
            with path.open("a") as stream:
                stream.write(late[30:] + noise + noise)
            self.assertIn(("prompt", "Written in two parts"), messages())
            path.write_text(noise)
            self.assertEqual(messages(), [])

    def test_quiet_chat_is_not_displaced_by_another_chats_history(self):
        self.claude(CLAUDE_ONE, "".join(claude_text(n, f"quiet {n}") for n in range(4)))
        self.codex(CODEX_ONE, "".join(codex_text(n, f"busy {n}") for n in range(4, 220)))
        records = {"a": dict(source="cc", harness_session_id=CLAUDE_ONE),
                   "b": dict(source="codex", harness_session_id=CODEX_ONE)}
        events = activity.collect([row("a"), row("b")], records, text_only=True)
        self.assertEqual(len(events), activity.STEP_LIMIT)
        self.assertEqual([e["text"] for e in events if e["key"] == "a"], ["quiet 1", "quiet 2", "quiet 3"])
        self.assertEqual(events[-1]["text"], "busy 219")

    def test_a_record_cut_by_the_tail_is_left_out(self):
        last = claude_text(3, "last")
        middle = self.padded(2, "cut", activity.TAIL_BYTES - len(last) + 100)
        self.claude(CLAUDE_ONE, claude_text(1, "early") + middle + last)
        events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual(shown(events), [("a", "text", "last")])

    def test_a_whole_record_starting_the_tail_is_kept(self):
        last = claude_text(3, "last")
        middle = self.padded(2, "whole", activity.TAIL_BYTES - 1 - len(last))
        self.claude(CLAUDE_ONE, claude_text(1, "early") + middle + last)
        events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual(shown(events), [("a", "text", "whole"), ("a", "text", "last")])


class OrderTest(ChatActivityCase):
    def test_ties_keep_chat_order_and_row_order(self):
        self.claude(CLAUDE_ONE, line(5, type="assistant", message=dict(content=[
            dict(type="text", text="first"), dict(type="tool_use", name="Bash")])) + claude_text(5, "second"))
        self.codex(CODEX_ONE, codex_text(5, "other") + codex_text(4, "earlier"))
        records = {"a": dict(source="codex", harness_session_id=CODEX_ONE),
                   "b": dict(source="cc", harness_session_id=CLAUDE_ONE)}
        events = activity.collect([row("a"), row("b")], records)
        self.assertEqual(shown(events), [("a", "text", "earlier"), ("a", "text", "other"), ("b", "text", "first"),
                                         ("b", "tool", "Bash"), ("b", "text", "second")])
        self.assertEqual(shown(activity.collect([row("b"), row("a")], records))[1:4],
                         [("b", "text", "first"), ("b", "tool", "Bash"), ("b", "text", "second")])

    def test_fractions_of_a_second_order_chats(self):
        self.claude(CLAUDE_ONE, claude_text(5, "later", ".900"))
        self.codex(CODEX_ONE, codex_text(5, "sooner", ".100"))
        events = activity.collect([row("a"), row("b")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE),
                                                         "b": dict(source="codex", harness_session_id=CODEX_ONE)})
        self.assertEqual(shown(events), [("b", "text", "sooner"), ("a", "text", "later")])
        self.assertAlmostEqual(events[0]["at"] % 60, 5.1, places=3)

    def test_a_chat_shown_twice_counts_once(self):
        self.claude(CLAUDE_ONE, claude_text(1, "once"))
        record = dict(source="cc", harness_session_id=CLAUDE_ONE)
        events = activity.collect([row("a"), row("b")], {"a": record, "b": record})
        self.assertEqual(shown(events), [("a", "text", "once")])


class IdentifierTest(ChatActivityCase):
    def test_an_invalid_published_id_never_globs(self):
        self.claude(CLAUDE_ONE, claude_text(1, "hidden"))
        self.codex(CODEX_ONE, codex_text(1, "hidden"))
        for sid in ("*", "?" * 36, "../demo/" + CLAUDE_ONE, "", None, 7):
            for source in ("cc", "codex"):
                with self.subTest(sid=sid, source=source):
                    self.assertEqual(activity.collect([row("a")], {"a": dict(source=source, harness_session_id=sid)}), [])
        self.assertIsNone(activity.transcript_path(("cc", "*")))

    def test_an_invalid_registry_or_mark_id_is_refused(self):
        self.claude(CLAUDE_ONE, claude_text(1, "hidden"))
        self.codex(CODEX_ONE, codex_text(1, "hidden"))
        registry = self.home / ".claude/sessions/4242.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps(dict(sessionId="*")))
        self.marks.return_value = {"%1": "claude:*", "%2": "codex:*"}
        rows = [row("a", pane="%1", pid=4242), row("b", pane="%2")]
        events = activity.collect(rows, {"a": dict(source="cc"), "b": dict(source="codex")})
        self.assertEqual(events, [])

    def test_folder_and_title_are_never_used(self):
        self.claude(CLAUDE_ONE, claude_text(1, "hidden"))
        rows = [dict(key="a", name=CLAUDE_ONE, title=CLAUDE_ONE, folder=str(self.home / ".claude/projects/demo"),
                     tmux=dict(pane="%1", session=CLAUDE_ONE, path=str(self.home)))]
        self.assertEqual(activity.collect(rows, {"a": dict(source="cc", project_path=str(self.home))}), [])


class FallbackTest(ChatActivityCase):
    def test_tmux_rows_resolve_from_saved_chat_sources_with_one_lookup_each(self):
        self.claude(CLAUDE_ONE, claude_text(1, "registry"))
        self.claude(CLAUDE_TWO, claude_text(2, "claude mark"))
        self.codex(CODEX_ONE, codex_text(3, "resume"))
        self.codex(CODEX_TWO, codex_text(4, "codex mark"))
        self.codex(CODEX_THREE, codex_text(5, "open file"))
        registry = self.home / ".claude/sessions/4242.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps(dict(sessionId=CLAUDE_ONE)))
        self.marks.return_value = {"%2": f"claude:{CLAUDE_TWO}", "%4": f"codex:{CODEX_TWO}",
                                   "%6": f"claude:{CODEX_TWO}"}
        sessions = saved.codex_sessions_dir() / "2026/12/20"
        held = {500: [str(sessions / f"rollout-x-{CODEX_THREE}.jsonl")],
                600: [str(sessions / f"rollout-x-{CODEX_ONE}.jsonl"), str(sessions / f"rollout-x-{CODEX_TWO}.jsonl")]}
        rows = [row("registry", pane="%1", pid=4242), row("claude mark", pane="%2"),
                row("resume", pane="%3", args=["codex", "resume", CODEX_ONE]), row("codex mark", pane="%4"),
                row("open file", pane="%5", pid=500), row("ambiguous", pane="%7", pid=600),
                row("wrong provider", pane="%6"), row("no tmux")]
        records = {key: dict(source="cc" if key in ("registry", "claude mark", "wrong provider") else "codex")
                   for key in (r["key"] for r in rows)}
        with patch.object(saved, "open_session_files", return_value=held) as files:
            events = activity.collect(rows, records)
        self.assertEqual(shown(events), [("registry", "text", "registry"), ("claude mark", "text", "claude mark"),
                                         ("resume", "text", "resume"), ("codex mark", "text", "codex mark"),
                                         ("open file", "text", "open file")])
        self.assertEqual(self.marks.call_count, 1)
        files.assert_called_once_with([500, 600])

    def test_published_rows_need_no_lookup(self):
        self.codex(CODEX_ONE, codex_text(1, "published"))
        with patch.object(saved, "open_session_files") as files:
            events = activity.collect([row("a", pane="%1", pid=500)],
                                      {"a": dict(source="codex", harness_session_id=CODEX_ONE)})
        self.assertEqual(shown(events), [("a", "text", "published")])
        self.marks.assert_not_called()
        files.assert_not_called()


class StatusTest(ChatActivityCase):
    def test_claude_end_turn_and_errors(self):
        self.claude(CLAUDE_ONE, "".join((
            claude_text(1, "working", stop_reason="tool_use", id="m1"),
            claude_text(2, "idle, not done", stop_reason=None, id="m2"),
            claude_text(3, "finished", stop_reason="end_turn", id="m3"),
            line(3, type="assistant", message=dict(content=[dict(type="tool_use", name="Read")],
                                                   stop_reason="end_turn", id="m3")),
            line(4, type="assistant", isApiErrorMessage=True,
                 message=dict(content=[dict(type="text", text="API Error: PRIVATE")], stop_reason="end_turn")),
            line(5, type="assistant", error="rate_limit",
                 message=dict(content=[dict(type="text", text="PRIVATE limit")])),
            claude_text(6, "again", stop_reason="end_turn", id="m4"),
        )))
        events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual(shown(events), [
            ("a", "text", "working"), ("a", "text", "idle, not done"), ("a", "text", "finished"),
            ("a", "tool", "Read"), ("a", "done", "Done"), ("a", "error", "Error"), ("a", "error", "Error"),
            ("a", "text", "again"), ("a", "done", "Done")])
        self.assertNotIn("PRIVATE", str(events))

    def test_codex_statuses_carry_only_labels(self):
        self.codex(CODEX_ONE, "".join((
            line(1, type="event_msg", payload=dict(type="task_started")),
            line(2, type="event_msg", payload=dict(type="task_complete", last_agent_message="PRIVATE")),
            line(3, type="event_msg", payload=dict(type="error", message="PRIVATE")),
            line(4, type="event_msg", payload=dict(type="turn_aborted", reason="PRIVATE")),
        )))
        events = activity.collect([row("a")], {"a": dict(source="codex", harness_session_id=CODEX_ONE)})
        self.assertEqual(shown(events), [("a", "done", "Done"), ("a", "error", "Error")])


class ContentTest(ChatActivityCase):
    def test_feed_reads_human_prompts_but_not_tools_context_or_model_input(self):
        self.claude(CLAUDE_ONE, "".join((
            line(1, type="user", message=dict(content="Start")),
            line(2, type="user", isMeta=True, message=dict(content="Injected")),
            line(3, type="user", message=dict(content=[dict(type="tool_result", content="Output")])),
            line(4, type="attachment", attachment=dict(type="queued_command", commandMode="prompt",
                                                       origin=dict(kind="human"), prompt="Next\nstep")),
            line(5, type="attachment", attachment=dict(type="queued_command", commandMode="prompt",
                                                       origin=dict(kind="agent"), prompt="Ignored")),
        )))
        self.codex(CODEX_ONE, "".join((
            line(6, type="event_msg", payload=dict(type="user_message", message="Earlier")),
            line(7, type="response_item", payload=dict(type="message", role="user", content="Instructions")),
            line(8, type="event_msg", payload=dict(type="item_completed", item=dict(
                type="UserMessage", content=[dict(type="text", text="Build\x1b[0m")]))),
        )))
        records = {"a": dict(source="cc", harness_session_id=CLAUDE_ONE),
                   "b": dict(source="codex", harness_session_id=CODEX_ONE)}
        self.assertEqual(shown(activity.collect([row("a"), row("b")], records, text_only=True)),
                         [("a", "prompt", "Start"), ("a", "prompt", "Next step"),
                          ("b", "prompt", "Earlier"), ("b", "prompt", "Build")])

    def test_prompt_keeps_previous_replies_across_a_large_tool_result(self):
        padding = line(3, type="response_item", payload=dict(type="function_call_output", output="x" * activity.TAIL_BYTES))
        prompt = line(4, type="event_msg", payload=dict(type="user_message", message="Next"))
        for tail in (padding + prompt, prompt + padding):
            path = self.codex(CODEX_ONE, codex_text(1, "A") + codex_text(2, "B") + tail)
            events = activity.file_steps("codex", path, text_only=True)
            self.assertEqual([text for _, _, text in events], ["A", "B", "Next"])

    def test_prompt_survives_a_large_tool_result_and_busy_chat(self):
        prompt = line(1, type="event_msg", payload=dict(type="user_message", message="Keep me"))
        padding = line(2, type="response_item", payload=dict(type="function_call_output", output="x"*activity.TAIL_BYTES))
        records = {"a": dict(source="codex", harness_session_id=CODEX_ONE)}
        for noise in ("", padding):
            self.codex(CODEX_ONE, prompt + noise + "".join(codex_text(i, str(i)) for i in range(3, 211)))
            events = activity.collect([row("a")], records, text_only=True)
            self.assertEqual(len(events), activity.STEP_LIMIT)
            self.assertEqual(events[0]["text"], "Keep me")
            self.assertEqual(events[-1]["text"], "210")

    def test_repeated_messages_stay_and_mirrors_do_not(self):
        self.codex(CODEX_ONE, "".join((
            line(1, type="response_item", payload=dict(type="message", role="user",
                                                       content=[dict(type="input_text", text="PRIVATE prompt")])),
            line(1, type="response_item", payload=dict(type="reasoning", summary=[dict(text="PRIVATE")])),
            codex_text(2, "Checking"),
            line(2, type="event_msg", payload=dict(type="agent_message", message="Checking")),
            line(3, type="response_item", payload=dict(type="function_call", name="shell", arguments="PRIVATE")),
            line(4, type="response_item", payload=dict(type="function_call_output", output="PRIVATE")),
            line(5, type="response_item", payload=dict(type="custom_tool_call", name="apply_patch", input="PRIVATE")),
            line(6, type="response_item", payload=dict(type="local_shell_call", action=dict(command=["PRIVATE"]))),
            codex_text(7, "Checking"),
        )))
        self.claude(CLAUDE_ONE, "".join((
            line(1, type="user", message=dict(content="PRIVATE prompt")),
            line(2, type="user", message=dict(content=[dict(type="tool_result", content="PRIVATE")])),
            line(8, type="assistant", message=dict(content=[dict(type="thinking", thinking="PRIVATE"),
                                                            dict(type="text", text="Same")])),
            claude_text(9, "Same"),
        )))
        events = activity.collect([row("a"), row("b")], {"a": dict(source="codex", harness_session_id=CODEX_ONE),
                                                         "b": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual(shown(events), [
            ("a", "text", "Checking"), ("a", "tool", "shell"), ("a", "tool", "apply_patch"), ("a", "tool", "shell"),
            ("a", "text", "Checking"), ("b", "text", "Same"), ("b", "text", "Same")])
        self.assertNotIn("PRIVATE", str(events))

    def test_terminal_controls_are_stripped(self):
        self.claude(CLAUDE_ONE, "".join((
            claude_text(1, "\x1b[31mred\x1b[0m\r\n\tline\x07 \x1b]0;PRIVATE title\x07end \x9b2Jclear\u200bx"),
            line(2, type="assistant", message=dict(content=[dict(type="tool_use", name="Bash\x1b[2K\n")])),
            line(3, type="assistant", message=dict(content=[dict(type="tool_use", name="\x1b[0m \n")])),
        )))
        events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual(shown(events), [("a", "text", "red line end clear x"), ("a", "tool", "Bash")])
        for event in events:
            self.assertTrue(event["text"].isprintable())

    def test_malformed_undated_and_partial_records_are_ignored(self):
        self.claude(CLAUDE_ONE, "".join((
            "not json\n", "[1, 2]\n",
            json.dumps(dict(type="assistant", message=dict(content=[dict(type="text", text="undated")]))) + "\n",
            line(1, type="assistant", message=dict(content=[dict(type="text", text="dated")])).replace(
                "2026-12-20T10:00:01Z", "yesterday"),
            claude_text(2, "kept"),
            claude_text(3, "partial").rstrip("\n"),
        )))
        events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual(shown(events), [("a", "text", "kept")])
        self.assertEqual(events[0]["at"], 1797760802)


class SkippedChatTest(ChatActivityCase):
    def test_unsupported_missing_and_unreadable_chats_are_skipped_alone(self):
        self.codex(CODEX_ONE, codex_text(1, "readable"))
        (self.home / ".claude/projects/demo" / f"{CLAUDE_ONE}.jsonl").mkdir(parents=True)
        rows = [row("pi"), row("unreadable"), row("missing"), row("readable"), row("unknown")]
        records = {"pi": dict(source="pi", harness_session_id=CODEX_ONE),
                   "unreadable": dict(source="cc", harness_session_id=CLAUDE_ONE),
                   "missing": dict(source="codex", harness_session_id=CODEX_TWO),
                   "readable": dict(source="codex", harness_session_id=CODEX_ONE)}
        self.assertEqual(shown(activity.collect(rows, records)), [("readable", "text", "readable")])


class CacheTest(ChatActivityCase):
    def test_a_missing_chat_keeps_other_paths_cached(self):
        self.codex(CODEX_ONE, codex_text(1, "present"))
        rows = [row("present"), row("missing")]
        records = {"present": dict(source="codex", harness_session_id=CODEX_ONE),
                   "missing": dict(source="cc", harness_session_id=CLAUDE_ONE)}
        self.assertEqual(shown(activity.collect(rows, records)), [("present", "text", "present")])
        before = log_path.cache_info()
        self.assertEqual(shown(activity.collect(rows, records)), [("present", "text", "present")])
        after = log_path.cache_info()
        self.assertEqual((after.hits - before.hits, after.currsize), (1, before.currsize))

    def test_a_moved_transcript_is_found_again(self):
        path = self.codex(CODEX_ONE, codex_text(1, "here"))
        self.assertEqual(self.collect(), [("a", "text", "here")])
        moved = path.parent.parent / "21" / path.name
        moved.parent.mkdir()
        path.rename(moved)
        self.assertEqual(self.collect(), [])
        self.assertEqual(self.collect(), [("a", "text", "here")])


    def collect(self):
        return shown(activity.collect([row("a")], {"a": dict(source="codex", harness_session_id=CODEX_ONE)}))

    def test_unchanged_files_are_not_read_again(self):
        self.codex(CODEX_ONE, codex_text(1, "one"))
        with patch.object(activity, "read_tail", wraps=activity.read_tail) as reads:
            for _ in range(3):
                self.assertEqual(self.collect(), [("a", "text", "one")])
        self.assertEqual(reads.call_count, 1)

    def test_a_dozen_chats_stay_cached(self):
        rows, records = [], {}
        for number in range(12):
            sid = f"{number:08x}-2222-4222-8222-222222222222"
            self.codex(sid, codex_text(number, f"chat {number}"))
            rows.append(row(sid))
            records[sid] = dict(source="codex", harness_session_id=sid)
        with patch.object(activity, "read_tail", wraps=activity.read_tail) as reads:
            first = activity.collect(rows, records)
            self.assertEqual(activity.collect(rows, records), first)
        self.assertEqual(len(first), 12)
        self.assertEqual(reads.call_count, 12)

    def test_append_replacement_and_truncation_are_read_again(self):
        path = self.codex(CODEX_ONE, codex_text(1, "one"))
        self.assertEqual(self.collect(), [("a", "text", "one")])
        with path.open("a") as stream:
            stream.write(codex_text(2, "two"))
        self.assertEqual(self.collect(), [("a", "text", "one"), ("a", "text", "two")])
        stat = path.stat()
        replacement = path.with_name("replacement")
        replacement.write_text(codex_text(1, "ONE") + codex_text(2, "TWO"))
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(replacement, path)
        self.assertEqual(path.stat().st_size, stat.st_size)
        self.assertEqual(self.collect(), [("a", "text", "ONE"), ("a", "text", "TWO")])
        with path.open("r+") as stream:
            stream.truncate(len(codex_text(1, "ONE")))
        self.assertEqual(self.collect(), [("a", "text", "ONE")])

    def test_the_cache_is_bounded(self):
        for number in range(activity.CACHED_FILES + 5):
            sid = f"{number:08x}-2222-4222-8222-222222222222"
            self.codex(sid, codex_text(1, "x"))
            activity.collect([row("a")], {"a": dict(source="codex", harness_session_id=sid)})
        self.assertEqual(len(activity._cache), activity.CACHED_FILES)


class BoundsTest(ChatActivityCase):
    def test_steps_and_text_are_bounded(self):
        self.claude(CLAUDE_ONE, "".join(claude_text(second, f"claude {second}") for second in range(150)))
        self.codex(CODEX_ONE, "".join(codex_text(second, f"codex {second} " + "word " * 300)
                                      for second in range(150)))
        events = activity.collect([row("a"), row("b")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE),
                                                         "b": dict(source="codex", harness_session_id=CODEX_ONE)})
        self.assertEqual(len(events), activity.STEP_LIMIT)
        self.assertEqual(events[0]["at"], events[1]["at"])
        self.assertEqual((events[0]["text"], events[-1]["text"].split()[:2]), ("claude 50", ["codex", "149"]))
        self.assertTrue(all(len(event["text"]) <= activity.TEXT_LIMIT for event in events))
        self.assertEqual(max(len(event["text"]) for event in events), activity.TEXT_LIMIT)

    def test_one_transcript_keeps_its_newest_steps(self):
        self.claude(CLAUDE_ONE, "".join(claude_text(second, f"step {second}") for second in range(300)))
        events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertEqual([event["text"] for event in events], [f"step {second}" for second in range(100, 300)])

    def assert_newest_by_time_kept(self, provider, sid, write, text_of):
        seconds = [201, *range(200)]
        path = write(sid, "".join(text_of(second, f"step {second}") for second in seconds))
        self.assertLess(path.stat().st_size, activity.TAIL_BYTES)
        records = {"a": dict(source=provider, harness_session_id=sid)}
        expected = [f"step {second}" for second in [*range(1, 200), 201]]
        for _ in range(2):
            self.assertEqual([event["text"] for event in activity.collect([row("a")], records)], expected)

    def test_claude_keeps_its_newest_steps_by_time_not_file_order(self):
        self.assert_newest_by_time_kept("cc", CLAUDE_ONE, self.claude, claude_text)

    def test_codex_keeps_its_newest_steps_by_time_not_file_order(self):
        self.assert_newest_by_time_kept("codex", CODEX_ONE, self.codex, codex_text)

    def test_reads_stay_within_the_tail(self):
        path = self.claude(CLAUDE_ONE, claude_text(0, "old") + "".join(
            claude_text(second, "x" * 1000) for second in range(1, 400)))
        sizes = []
        real = activity.read_tail

        def measured(path, size):
            data, cut = real(path, size)
            sizes.append(len(data))
            return data, cut

        with patch.object(activity, "read_tail", side_effect=measured):
            events = activity.collect([row("a")], {"a": dict(source="cc", harness_session_id=CLAUDE_ONE)})
        self.assertGreater(path.stat().st_size, activity.TAIL_BYTES)
        self.assertEqual(sizes, [activity.TAIL_BYTES])
        self.assertNotIn("old", [event["text"] for event in events])


if __name__ == "__main__":
    unittest.main()

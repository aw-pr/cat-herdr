"""Replay native producer callbacks into the normal dashboard in an empty home.

Set CAT_HERDR_TEST_BIN to an installed cat-herdr and run this file with that
environment's Python to exercise the wheel outside the source checkout.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

ROOT = Path(__file__).resolve().parents[1]
TRACE = json.loads((Path(__file__).with_name("fixtures") / "native-interactive.json").read_text())
ENTRY = Path(os.environ.get("CAT_HERDR_TEST_BIN", ROOT / "cat-herdr"))
if "CAT_HERDR_TEST_BIN" in os.environ:
    from cat_herdr import als_pane as dashboard
    DASHBOARDS = [dashboard]
else:
    import als_pane as checkout
    from src.cat_herdr import als_pane as dashboard
    DASHBOARDS = [checkout, dashboard]


class ProducerReplay(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        self.home = Path(contexts.enter_context(tempfile.TemporaryDirectory()))
        self.env = {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
                    "PATH": str(ENTRY.parent) + os.pathsep + os.environ["PATH"]}
        contexts.enter_context(patch.dict(os.environ, self.env, clear=True))
        self.panes = []
        for reader in DASHBOARDS:
            for name in ("cctop_sessions", "details_for"):
                contexts.enter_context(patch.object(reader, name, side_effect=AssertionError("cctop read")))
            contexts.enter_context(patch.object(reader, "agent_panes", return_value=self.panes))
            contexts.enter_context(patch.object(reader, "fallback_state", return_value="idle"))

    def run_command(self, args, payload=None):
        result = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                                text=True, capture_output=True, env=self.env, cwd=self.home, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def asset(self, provider):
        return self.run_command([ENTRY, "hook-adapter", provider])

    def hook(self, provider, hooks, kind, sid, **fields):
        event = dict(session_id=sid, cwd=str(self.home), hook_event_name=kind,
                     transcript_path="/never/read/this", **fields)
        for group in hooks[kind]:
            if group.get("matcher", fields.get("tool_name")) == fields.get("tool_name"):
                for command in group["hooks"]:
                    self.assertEqual(self.run_command(["sh", "-c", command["command"]], event), "")

    def check_rows(self, expected):
        for reader in DASHBOARDS:
            pages, records, _ = reader.dashboard_snapshot(set(), reader.Settings(cctop=False, autometta=False))
            rows = pages["agents"]
            self.assertEqual(len(rows), len(expected))
            self.assertEqual({r["name"]: reader.STATES[r["status"]][0] for r in rows}, expected)
            screen = Mock()
            screen.getmaxyx.return_value = (24, 100)
            hits, _, _ = reader.draw(screen, rows, 0, records, "", "", {}, pages, "agents")
            self.assertEqual(len(hits), len(rows))
            for y, index in hits.items():
                values = [call.args[2] for call in screen.addstr.call_args_list if call.args[0] == y]
                self.assertIn(expected[rows[index]["name"]], values)
            for row in rows:
                if records[row["key"]].get("harness_session_id"):
                    self.assertIsNotNone(reader.activity_time(records[row["key"]]["last_activity"]))

    def test_claude_command_hooks(self):
        # Anthropic claude-agent-sdk-python v0.1.48 hook input types.
        hooks = json.loads(self.asset("claude"))["hooks"]
        def emit(event, sid="chat-a", **fields):
            self.hook("claude", hooks, event, sid, **fields)
        a, b = "chat-a", "chat-b"
        question = dict(tool_name="AskUserQuestion", tool_use_id="toolu_1",
                        tool_input={"questions": [{"header": "Pick", "question": "private-fixture?",
                                                   "multiSelect": False, "options": [
                                                       {"label": "A", "description": "First"},
                                                       {"label": "B", "description": "Second"}]}]})
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda sid: emit("SessionStart", sid, source="startup"), (a, b)))
        emit("UserPromptSubmit", prompt="private-fixture")
        self.check_rows({a: "working", b: "idle"})
        emit("PreToolUse", **question)
        emit("PreToolUse", **question)
        emit("PermissionRequest", tool_name="AskUserQuestion", tool_input=question["tool_input"])
        self.check_rows({a: "reply", b: "idle"})
        emit("PostToolUse", tool_name="AskUserQuestion", tool_use_id="wrong", tool_response={})
        emit("PostToolUse", b, **question, tool_response={})
        self.check_rows({a: "reply", b: "idle"})
        emit("PreToolUse", b, **question)
        self.check_rows({a: "reply", b: "reply"})
        emit("PostToolUseFailure", b, **question, error="cancelled")
        self.check_rows({a: "reply", b: "working"})
        emit("Stop", b)
        emit("PostToolUse", **question, tool_response={"answers": {"private-fixture?": "A"}})
        emit("PreToolUse", **question)
        self.check_rows({a: "working", b: "idle"})
        emit("PermissionRequest", tool_name="Bash", tool_input={"command": "private-fixture"})
        self.check_rows({a: "approve", b: "idle"})
        emit("Stop", stop_hook_active=False, last_assistant_message="private-fixture?")
        self.check_rows({a: "idle", b: "idle"})
        emit("SessionEnd", reason="other")
        emit("PostToolUseFailure", **question, error="cancelled")
        self.check_rows({b: "idle"})
        emit("SessionStart", source="startup")
        self.check_rows({b: "idle"})
        emit("SessionStart", source="resume")
        self.check_rows({a: "idle", b: "idle"})
        state = self.home / "state/cat-herdr/native.sqlite3"
        self.assertNotIn(b"private-fixture", state.read_bytes())
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)

    def test_codex_lifecycle_and_protocol_boundary(self):
        hooks = json.loads(self.asset("codex"))["hooks"]
        self.assertNotIn("PermissionRequest", hooks)
        self.assertNotIn("requestUserInput", hooks)
        self.assertEqual([e["hook_event_name"] for e in TRACE["codex"]["events"]],
                         ["SessionStart", "UserPromptSubmit", "Interrupt", "SessionEnd"])
        for event, label in zip(TRACE["codex"]["events"], ["idle", "working", "idle", None]):
            sid = event["session_id"]
            self.hook("codex", hooks, event["hook_event_name"], sid,
                      **{k: event[k] for k in ("reason", "source") if k in event})
            self.check_rows({sid: label} if label else {})
        self.hook("codex", hooks, "SessionStart", sid, source="resume")
        self.hook("codex", hooks, "UserPromptSubmit", sid)
        self.hook("codex", hooks, "Stop", sid, last_assistant_message="Finished?")
        self.check_rows({sid: "idle"})
        self.hook("codex", hooks, "SessionEnd", sid)
        protocol = {"id": 1, "method": "item/tool/requestUserInput", "params": {"threadId": sid}}
        self.assertEqual(self.run_command([ENTRY, "hook-event", "codex"], protocol), "unknown\n")
        self.hook("codex", hooks, "Stop", sid)
        self.check_rows({})

    @unittest.skipUnless(shutil.which("node"), "OpenCode plugin replay requires Node")
    def test_opencode_plugin(self):
        # OpenCode v1.18.30 SDK Event{Question,Permission,Session}*.
        plugin = self.home / "cat-herdr.mjs"
        plugin.write_text(self.asset("opencode"))
        driver = """import { CatHerdr } from './cat-herdr.mjs';
            import { readFileSync } from 'node:fs';
            const hooks = await CatHerdr({});
            for (const event of JSON.parse(readFileSync(0, 'utf8'))) {
              if (event === 'dispose') await hooks.dispose();
              else await hooks.event({event});
            }"""
        def event(kind, sid, **properties):
            return dict(type=kind, id="evt_fixture", properties=dict(sessionID=sid, **properties))
        def send(*events):
            self.assertEqual(self.run_command(["node", "--input-type=module", "-e", driver], events), "")
        a, b = "ses_first", "ses_second"
        issue = event("question.asked", a, id="que_1", questions=[
            {"header": "Select", "question": "private-fixture?", "options": [
                {"label": "A", "description": "First"}, {"label": "B", "description": "Second"}]}])
        send(event("session.idle", a), event("session.idle", b))
        self.check_rows({a: "idle", b: "idle"})
        send(issue, issue, event("session.status", a, status={"type": "busy"}))
        self.check_rows({a: "reply", b: "idle"})
        send(event("question.rejected", b, requestID="que_1"),
             event("question.replied", a, requestID="que_wrong", answers=[["A"]]))
        self.check_rows({a: "reply", b: "idle"})
        send(event("permission.asked", a, id="per_1", permission="bash",
                   patterns=["private-fixture"], metadata={}, always=[]))
        self.check_rows({a: "approve", b: "idle"})
        send(event("permission.replied", a, requestID="per_1", reply="reject"))
        self.check_rows({a: "reply", b: "idle"})
        send(event("question.replied", a, requestID="que_1", answers=[["A"]]), issue)
        self.check_rows({a: "working", b: "idle"})
        send(event("session.idle", a), event("question.rejected", a, requestID="que_1"))
        self.check_rows({a: "idle", b: "idle"})
        send(event("session.deleted", a, info={"id": a}), issue)
        self.check_rows({b: "idle"})
        send(event("session.idle", b), "dispose")
        self.check_rows({})
        self.assertNotIn(b"private-fixture", (self.home / "state/cat-herdr/native.sqlite3").read_bytes())

    @unittest.skipUnless(shutil.which("node"), "Pi extension replay requires Node")
    def test_pi_interactive_extension(self):
        version = self.run_command(["node", "-p", "process.versions.node"]).strip()
        if tuple(map(int, version.split(".")[:2])) < (23, 6):
            self.skipTest("Pi TypeScript replay needs Node 23.6+")
        plugin = self.home / "cat-herdr.mts"
        plugin.write_text(self.asset("pi"))
        driver = """import install from './cat-herdr.mts';
            import { readFileSync } from 'node:fs';
            const {type, hasUI, session, reason} = JSON.parse(readFileSync(0, 'utf8'));
            const callbacks = new Map();
            install({on: (name, fn) => callbacks.set(name, fn)});
            const ctx = {hasUI, sessionManager: {getSessionId: () => session}};
            if (callbacks.has(type)) await callbacks.get(type)({type, reason}, ctx);"""
        def send(kind, ui, sid, reason=None):
            self.assertEqual(self.run_command(["node", "--disable-warning=ExperimentalWarning",
                              "--input-type=module", "-e", driver], dict(type=kind, hasUI=ui, session=sid, reason=reason)), "")
        events = TRACE["pi"]["events"]
        self.assertEqual([e.get("type", e.get("probe")) for e in events],
                         ["session_start", "select open", "select closed", "confirm open",
                          "confirm closed", "agent_start",
                          "agent_end", "session_shutdown"])
        sid = events[0]["session"]
        send("session_start", False, sid)
        self.check_rows({})
        for event, label in zip(events, ["idle"] * 5 + ["working", "idle", None]):
            if "type" in event:
                send(event["type"], event["hasUI"], event["session"], event.get("reason"))
            self.check_rows({sid: label} if label else {})
        send("agent_end", True, sid)
        self.check_rows({})

    def test_published_identity_and_archive(self):
        self.run_command([ENTRY, "hook-event", "codex"],
                         dict(session_id="thread-a", hook_event_name="Stop"))
        published = [dict(cctop_session_id=sid, name=sid, status="working") for sid in ("one", "two")]
        future = "2099-01-01T00:00:00+00:00"
        for reader in DASHBOARDS:
            details = {sid: dict(source="codex", pid=99, project_path=str(self.home),
                                 harness_session_id=thread, last_activity=future)
                       for sid, thread in (("one", "thread-a"), ("two", "thread-b"))}
            with patch.object(reader, "cctop_sessions", return_value=(published, "")), \
                 patch.object(reader, "details_for", side_effect=lambda _: dict(details)):
                rows, records, _ = reader.session_snapshot()
                self.assertEqual([(r["name"], r["status"]) for r in rows],
                                 [("one", "idle"), ("two", "working")])
                self.assertEqual(records["one"]["last_activity"], future)
                details["one"]["ended_at"] = "2026-11-29T12:00:00Z"
                self.assertEqual([r["name"] for r in reader.session_snapshot()[0]], ["two"])

    def test_legacy_database_links_child_on_hooks_without_status_changes(self):
        path = self.home / "state/cat-herdr/native.sqlite3"
        path.parent.mkdir(parents=True, mode=0o700)
        path.touch(mode=0o600)
        stamp = "2026-01-01T10:00:00+00:00"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE sessions (
                provider TEXT, sid TEXT, label TEXT, activity TEXT, socket TEXT, pane TEXT,
                pid INTEGER, observer TEXT, PRIMARY KEY (provider, sid))""")
            db.execute("""INSERT INTO sessions VALUES ('claude', 'child', 'working', ?, '', '', 0, '')""",
                       (stamp,))
        self.check_rows({"child": "working"})
        for sid in ("first", "second"):
            self.run_command([ENTRY, "hook-event", "codex"], dict(session_id=sid, hook_event_name="SessionStart"))

        def check_parent(expected):
            for reader in DASHBOARDS:
                rows, records, _ = reader.session_snapshot(cctop=False)
                by_id = {records[row["key"]]["harness_session_id"]: row for row in rows}
                child = by_id["child"]
                self.assertEqual(child["parent_key"], by_id[expected]["key"])
                self.assertEqual(child["status"], "working")
                self.assertEqual(records[child["key"]]["last_activity"], stamp)

        def hook(kind, **fields):
            return self.run_command([ENTRY, "hook-event", "claude"],
                                    dict(session_id="child", hook_event_name=kind, **fields)).strip()

        self.env["CODEX_THREAD_ID"] = "first"
        self.assertEqual(hook("SessionStart"), "working")
        check_parent("first")
        self.env["CODEX_THREAD_ID"] = "second"
        self.assertEqual(hook("PostToolUse", tool_use_id="unknown-request"), "working")
        check_parent("second")
        self.env["CODEX_THREAD_ID"] = "first"
        self.assertEqual(hook("PreToolUse", tool_name="Read"), "unknown")
        check_parent("first")
        self.env["CODEX_THREAD_ID"] = "second"
        hook("Stop", agent_id="in-process")
        check_parent("first")
        for thread in (None, "invalid thread", "child"):
            if thread is None:
                del self.env["CODEX_THREAD_ID"]
            else:
                self.env["CODEX_THREAD_ID"] = thread
            hook("SessionStart")
            check_parent("first")
        self.assertEqual(hook("Stop"), "idle")
        self.check_rows({"child": "idle", "first": "idle", "second": "idle"})

    def claude_hook(self, sid, pid, kind="SessionStart", thread=None):
        env = dict(self.env, CAT_HERDR_HOOK_PID=str(pid))
        if thread:
            env["CODEX_THREAD_ID"] = thread
        event = dict(session_id=sid, hook_event_name=kind, cwd=str(self.home))
        started = time.monotonic()
        result = subprocess.run([ENTRY, "hook-event", "claude"], input=json.dumps(event), text=True,
                                capture_output=True, env=env, cwd=self.home, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip(), time.monotonic() - started

    def parents(self):
        """Each chat's parent session ID, as both dashboards link them."""
        found = []
        for reader in DASHBOARDS:
            rows, records, _ = reader.session_snapshot(cctop=False)
            ids = {row["key"]: records[row["key"]]["harness_session_id"] for row in rows}
            found.append({ids[row["key"]]: ids.get(row.get("parent_key")) for row in rows})
        self.assertTrue(all(links == found[0] for links in found))
        return found[0]

    def process_family(self):
        """Start the Codex thread and a Claude host at this test's PID; return a live child PID."""
        self.run_command([ENTRY, "hook-event", "codex"], dict(session_id="thread", hook_event_name="SessionStart"))
        self.claude_hook("host", os.getpid())
        child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child.pid

    def fake_ps(self, body):
        directory = self.home / "fake-bin"
        directory.mkdir(exist_ok=True)
        ps = directory / "ps"
        ps.write_text("#!/bin/sh\n" + body + "\n")
        ps.chmod(0o755)
        real_path = self.env["PATH"]
        self.env["PATH"] = str(directory) + os.pathsep + real_path
        return lambda: self.env.update(PATH=real_path)

    def test_unreadable_process_table_still_ingests_and_falls_back_to_thread(self):
        pid = self.process_family()
        restore = self.fake_ps("exit 1")
        self.assertEqual(self.claude_hook("empty-table", pid, thread="thread")[0], "idle")
        restore()
        native = import_module(DASHBOARDS[-1].__package__ + ".native")
        with patch.dict(os.environ, CAT_HERDR_HOOK_PID=str(pid), CODEX_THREAD_ID="thread"), \
             patch.object(native, "parent_pids", side_effect=OSError("process table unavailable")):
            self.assertEqual(native.ingest("claude", dict(session_id="raising-scan", hook_event_name="SessionStart")),
                             "idle")
        self.claude_hook("readable", pid, thread="thread")
        links = self.parents()
        self.assertEqual((links["empty-table"], links["raising-scan"]), ("thread", "thread"))
        self.assertEqual(links["readable"], "host")

    def test_slow_process_table_leaves_hook_inside_provider_timeout(self):
        pid = self.process_family()
        self.fake_ps("exec sleep 5")
        label, elapsed = self.claude_hook("slow-table", pid, thread="thread")
        self.assertEqual(label, "idle")
        self.assertLess(elapsed, 3)
        self.assertEqual(self.parents()["slow-table"], "thread")

    def test_two_live_sessions_on_nearest_ancestor_fall_back_to_thread(self):
        pid = self.process_family()
        self.claude_hook("earlier", pid, thread="thread")
        self.claude_hook("twin", os.getpid())
        self.claude_hook("elder", os.getppid())
        self.claude_hook("child", pid, thread="thread")
        self.claude_hook("earlier", pid, kind="UserPromptSubmit", thread="thread")
        links = self.parents()
        self.assertEqual(links["child"], "thread")
        self.assertEqual(links["earlier"], "host")
        self.claude_hook("twin", os.getpid(), kind="SessionEnd")
        self.claude_hook("child", pid, kind="UserPromptSubmit", thread="thread")
        self.assertEqual(self.parents()["child"], "host")

    def test_unique_pane_and_ambiguous_process(self):
        self.env.update(TMUX="/tmp/fixture,1,0", TMUX_PANE="%2")
        pane = dict(key="pane", source="cc", socket="/tmp/fixture", pane="%2", pid=99,
                    address="fixture:0.0", name="stage ten name", cwd=str(self.home))
        self.panes.append(pane)
        self.env["CAT_HERDR_HOOK_PID"] = "99"
        def ingest(sid):
            event = dict(session_id=sid, hook_event_name="PreToolUse", tool_name="AskUserQuestion",
                         tool_use_id="toolu_" + sid)
            self.run_command([ENTRY, "hook-event", "claude"], event)
        ingest("a")
        self.check_rows({"stage ten name": "reply"})
        pane["pid"] = 100
        self.check_rows({"stage ten name": "idle", "a": "reply"})
        pane["pid"] = 99
        ingest("b")
        self.check_rows({"stage ten name": "idle", "a": "reply", "b": "reply"})


if __name__ == "__main__":
    unittest.main()

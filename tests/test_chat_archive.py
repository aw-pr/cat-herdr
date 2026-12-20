import curses
import json
import os
import runpy
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

import als_pane as checkout
from src.cat_herdr import als_pane, saved


ROOT = Path(__file__).resolve().parents[1]
YEAR = 365 * 86400
HTML_PROMPT = "<html><body>Review archive-html-needle</body></html>"


def ident(number):
    return f"{number:08x}-2222-4333-8444-555555555555"


def message(role, text, stamp=None, **more):
    line = dict(type=role, message=dict(role=role, content=text), **more)
    return dict(line, timestamp=stamp) if stamp else line


class ChatArchiveCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"),
            XDG_STATE_HOME=str(self.home / "state"), PATH=str(self.home / "bin"), TERM="xterm-256color"), clear=True))
        self.enterContext(patch.object(saved, "pane_marks", return_value={}))
        self.tmux = self.enterContext(patch.object(saved, "run_tmux", return_value=None))
        self.started = self.enterContext(patch.object(saved.subprocess, "run"))
        self.folder = self.home / "red fox"
        self.folder.mkdir()

    def claude(self, number, lines, *, age=2 * YEAR, project="old", folder=None, entrypoint="cli"):
        path = self.home / ".claude" / "projects" / project / f"{ident(number)}.jsonl"
        head = dict(entrypoint=entrypoint, cwd=str(folder or self.folder))
        return self.write(path, [head, *lines], age)

    def codex(self, number, lines, *, age=2 * YEAR, source="cli", day="2024/01/02"):
        path = self.home / ".codex" / "sessions" / day / f"rollout-{number}.jsonl"
        meta = dict(type="session_meta", timestamp="2031-01-01T00:00:00Z",
                    payload=dict(source=source, id=ident(number), cwd=str(self.home), timestamp="2031-01-01T00:00:00Z"))
        return self.write(path, [meta, *lines], age)

    def write(self, path, lines, age):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines),
                        encoding="utf-8")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def chats(self, rows=(), records=None):
        return saved.archive_chats(list(rows), records or {})

    def only(self):
        chats = self.chats()
        self.assertEqual(len(chats), 1)
        return chats[0]


class ArchiveChats(ChatArchiveCase):
    def test_reaches_past_seven_days_and_thirty_chats_without_changing_the_recent_list(self):
        for number in range(40):
            self.claude(number, [message("user", f"prompt {number}", f"2024-03-{number % 28 + 1:02d}T10:00:00Z")],
                        age=YEAR + number)
        self.codex(99, [dict(type="event_msg", timestamp="2023-05-06T07:08:09Z",
                             payload=dict(type="user_message", message="Copper sky"))], age=3 * YEAR)
        self.assertEqual(saved.transcript_candidates(), [])
        self.assertEqual(saved.transcript_plan([], {})["entries"], [])
        chats = self.chats()
        self.assertEqual(len(chats), 41)
        self.assertEqual([chat["stamp"] for chat in chats], sorted((chat["stamp"] for chat in chats), reverse=True))
        self.assertEqual((chats[-1]["provider"], chats[-1]["session_id"], chats[-1]["prompt"]),
                         ("codex", ident(99), "Copper sky"))
        self.assertTrue(all(saved.valid_saved_chat(chat) for chat in chats))

    def test_last_message_time_ignores_file_and_metadata_times(self):
        self.claude(1, [message("user", "first", "2024-01-02T03:04:05Z"),
                        message("assistant", "reply", "2024-01-03T04:05:06.789+01:00"),
                        dict(type="file-history-snapshot", timestamp="2030-01-01T00:00:00Z"),
                        dict(type="custom-title", customTitle="Northern light", timestamp="2030-01-01T00:00:00Z")],
                    age=5 * YEAR)
        chat = self.only()
        self.assertTrue(chat["dated"])
        self.assertEqual(saved.archive_time(chat), "2024-01-03 03:05 UTC")
        self.assertEqual((chat["title"], chat["name"], chat["prompt"]), ("Northern light", "Northern light", "first"))

    def test_codex_takes_the_typed_prompt_and_the_last_message_time(self):
        context = dict(type="response_item", timestamp="2024-02-01T00:00:00Z", payload=dict(
            type="message", role="user", content=[dict(type="input_text", text="# Project instructions")]))
        self.codex(2, [context,
                       dict(type="event_msg", timestamp="2024-02-01T00:00:01Z",
                            payload=dict(type="user_message", message="Copper sky")),
                       dict(type="event_msg", timestamp="2024-02-02T10:11:12Z",
                            payload=dict(type="agent_message", message="done")),
                       dict(type="event_msg", timestamp="2031-01-01T00:00:00Z", payload=dict(type="token_count"))])
        chat = self.only()
        self.assertEqual((chat["prompt"], chat["title"], saved.archive_time(chat)),
                         ("Copper sky", "", "2024-02-02 10:11 UTC"))

    def test_chat_without_title_prompt_or_message_time_keeps_its_folder_and_says_mtime(self):
        path = self.claude(3, [dict(type="summary", timestamp="2030-01-01T00:00:00Z"),
                               message("user", "<command-name>/clear</command-name>"),
                               message("user", "hidden", isMeta=True),
                               message("assistant", "undated", "not a time")])
        chat = self.only()
        self.assertEqual((chat["title"], chat["prompt"], chat["name"], chat["folder"]),
                         ("", "", "red fox", str(self.folder)))
        self.assertFalse(chat["dated"])
        self.assertEqual(chat["stamp"], path.stat().st_mtime)
        self.assertRegex(saved.archive_time(chat), r"^\d{4}-\d\d-\d\d \d\d:\d\d UTC mtime$")

    def test_damaged_lines_and_a_vanished_transcript_do_not_stop_the_read(self):
        path = self.claude(4, ["{not json", "[1, 2]", '"user"', "\x00\x01 user customTitle timestamp",
                               message("user", "survivor", "2024-06-07T08:09:10Z"),
                               '{"customTitle": 7, "timestamp": 5}', "{\"type\":\"user\",\"timestamp\":\"2024"])
        with path.open("ab") as stream:
            stream.write(b"\xff\xfe user timestamp\n" + b"x" * 200000)
        chat = self.only()
        self.assertEqual((chat["prompt"], chat["title"], saved.archive_time(chat)),
                         ("survivor", "", "2024-06-07 08:09 UTC"))
        gone = self.home / "gone.jsonl"
        self.assertEqual(saved.title_and_prompt("claude", gone), ("", ""))
        self.assertIsNone(saved.last_message_epoch("claude", gone))
        with patch.object(saved, "open", side_effect=PermissionError("denied"), create=True):
            self.assertEqual(self.chats(), [])

    def test_follows_the_recent_rules_for_who_is_listed(self):
        self.claude(5, [message("user", "kept", "2024-01-01T00:00:00Z")])
        self.claude(5, [message("user", "older copy", "2023-01-01T00:00:00Z")], project="copy", age=3 * YEAR)
        self.claude(6, [message("user", "sdk")], entrypoint="sdk-cli")
        self.claude(7, [message("user", "no folder")], folder=self.home / "nowhere")
        self.claude(8, [message("user", "running")])
        self.codex(9, [], source="exec")
        (self.home / ".claude" / "projects" / "old" / "not-an-id.jsonl").write_text('{"entrypoint":"cli"}\n')
        key = "tmux:/tmp/socket:1:%1:42"
        rows = [dict(key=key, name="live", tmux=dict(key=key, pane="%1", source="cc", session="live"))]
        chats = self.chats(rows, {key: dict(source="cc", harness_session_id=ident(8))})
        self.assertEqual([(chat["session_id"], chat["prompt"]) for chat in chats], [(ident(5), "kept")])

    def test_time_reading(self):
        for text, expected in (("2025-01-03T04:05:06Z", 1735877106), ("2025-01-03T04:05:06.123456Z", 1735877106),
                               ("2025-01-03T04:05:06-0230", 1735886106), ("2025-01-03 04:05", 1735877100)):
            self.assertEqual(saved.iso_epoch(text), expected, text)
        for text in ("", "yesterday", "2025-13-03T04:05:06Z", "2025-01-03T25:05:06Z", "0001-01-01T00:00:00Z",
                     1735877106, None, "2025-01-03T04:05:06Z trailing"):
            self.assertIsNone(saved.iso_epoch(text), text)

    def test_long_last_line_is_read_from_the_end(self):
        path = self.claude(10, [message("user", "start", "2024-01-01T00:00:00Z"),
                                message("assistant", "y" * (3 * saved.ARCHIVE_TAIL_BLOCK), "2024-05-05T05:05:05Z"),
                                dict(type="system", note="z" * saved.ARCHIVE_TAIL_BLOCK)])
        self.assertEqual(saved.last_message_epoch("claude", path), saved.iso_epoch("2024-05-05T05:05:05Z"))

    def test_filter_is_literal_in_either_case_over_name_title_folder_and_first_prompt(self):
        self.claude(11, [message("user", "violet proof (a.c)", "2024-01-01T00:00:00Z"),
                         dict(customTitle="Northern light")])
        chat = self.only()
        for query in ("", "VIOLET", "northern", "red fox", "~/RED", "(a.c)", str(self.folder)):
            self.assertTrue(saved.archive_matches(chat, query), query)
        for query in ("a.*c", "abc", "claude", ident(11), "violet  proof"):
            self.assertFalse(saved.archive_matches(chat, query), query)

    def test_filter_finds_text_past_what_a_row_shows_of_a_title_or_prompt(self):
        prompt = "Please review the following source:\n" + "normal source text\n" * 120 + "Needle-after-2000"
        self.claude(13, [message("user", prompt, "2024-01-01T00:00:00Z"),
                         dict(customTitle="Source review " + "t" * saved.ARCHIVE_TITLE_CHARS + " Late-title")])
        self.codex(14, [dict(type="event_msg", timestamp="2024-01-01T00:00:00Z",
                             payload=dict(type="user_message", message=prompt))])
        self.codex(15, [dict(type="response_item", timestamp="2024-01-01T00:00:00Z", payload=dict(
            type="message", role="user", content=[dict(type="input_text", text=prompt)]))])
        chats = self.chats()
        self.assertEqual(len(chats), 3)
        for chat in chats:
            self.assertLessEqual(len(chat["prompt"]), saved.ARCHIVE_PROMPT_CHARS)
            self.assertLessEqual(len(chat["title"]), saved.ARCHIVE_TITLE_CHARS)
            self.assertNotIn("Needle", chat["prompt"])
            self.assertTrue(saved.archive_matches(chat, "needle-AFTER-2000"), chat["session_id"])
            self.assertTrue(saved.archive_matches(chat, "text needle"), chat["session_id"])
            self.assertFalse(saved.archive_matches(chat, "needle-after-2001"), chat["session_id"])
        self.assertEqual([chat["session_id"] for chat in chats if saved.archive_matches(chat, "late-TITLE")],
                         [ident(13)])

    def item(self, *texts, stamp="2024-01-01T00:00:00Z"):
        return dict(type="response_item", timestamp=stamp, payload=dict(
            type="message", role="user", content=[dict(type="input_text", text=text) for text in texts]))

    def typed(self, text, stamp="2024-01-01T00:00:01Z"):
        return dict(type="event_msg", timestamp=stamp, payload=dict(type="user_message", message=text))

    def test_first_prompt_that_opens_with_markup_or_a_less_than_sign_is_kept(self):
        for number, text in enumerate((HTML_PROMPT, "<!DOCTYPE html>\n<p>doctype-needle</p>",
                                       "<!-- note --> comment-needle", "<div class='x'>div-needle</div>",
                                       "< 5 is the bound-needle", "<3 heart-needle", "<", "<commander>near-needle",
                                       "<command-names>plural-needle", "<Environment_Context>case-needle",
                                       "<image href='x'/> explain this svg-needle",
                                       "<pasted_content id='1'>pasted-needle</pasted_content>")):
            with self.subTest(text=text):
                shown = saved.plain_line(text)
                later = message("user", "a later plain turn", "2024-01-02T00:00:00Z")
                self.claude(20, [message("user", text, "2024-01-01T00:00:00Z"), later], project=f"p{number}")
                self.claude(21, [message("user", [dict(type="text", text=text)], "2024-01-01T00:00:00Z"), later,
                                 dict(customTitle="Northern light")], project=f"p{number}")
                self.codex(22, [self.typed(text), self.typed("a later plain turn")], day=f"2024/02/{number + 1:02d}")
                self.codex(23, [self.item(text), self.item("a later plain turn")], day=f"2024/02/{number + 1:02d}")
                self.codex(24, [self.item("<environment_context>\n<cwd>/x</cwd>\n</environment_context>"),
                                self.item(text), self.typed(text), self.typed("a later plain turn")],
                           day=f"2024/02/{number + 1:02d}")
                chats = self.chats()
                self.assertEqual([chat["prompt"] for chat in chats], [shown] * 5)
                self.assertEqual(sorted(chat["name"] for chat in chats if chat["title"]), ["Northern light"])
                for chat in chats:
                    self.assertTrue(saved.archive_matches(chat, shown.upper()), chat["session_id"])
                for path in (self.home / ".claude" / "projects" / f"p{number}").iterdir():
                    path.unlink()
                for path in (self.home / ".codex" / "sessions" / "2024" / "02" / f"{number + 1:02d}").iterdir():
                    path.unlink()

    def test_text_a_provider_adds_is_not_the_first_prompt(self):
        added = ("<command-name>/clear</command-name>", "<command-message>review</command-message>",
                 "<command-args>x</command-args>", "<local-command-stdout>done</local-command-stdout>",
                 "<local-command-stderr>bad</local-command-stderr>",
                 "<local-command-caveat>Caveat</local-command-caveat>",
                 "<bash-input>ls</bash-input>", "<bash-stdout>a</bash-stdout>", "<bash-stderr>b</bash-stderr>",
                 "<task-notification>\n<task-id>1</task-id>", "<system-reminder>\nnote</system-reminder>",
                 "<user-prompt-submit-hook>ok</user-prompt-submit-hook>", "  <command-name>/x</command-name>")
        self.claude(30, [*(message("user", text) for text in added),
                         message("user", [dict(type="text", text=text) for text in added]),
                         message("user", "a summary of earlier turns", isCompactSummary=True),
                         message("user", "a side chain", isSidechain=True),
                         message("user", [dict(type="text", text="<system-reminder>note</system-reminder>"),
                                          dict(type="text", text="<b>typed-after-context</b>")]),
                         message("user", "later")])
        wrappers = ("<environment_context>\n<cwd>/x</cwd>", "<user_instructions>\nrules", "<turn_aborted>\nstopped",
                    "<skill>\n<name>x</name>", "<subagent_notification>\n{}", "<user_action>\n<context>x",
                    "<user_shell_command>\n<command>ls", "<send_user_message_question_reply>\nyes")
        self.codex(31, [*(self.item(text) for text in wrappers),
                        self.item("<image>", "</image>", "<image name=[Image #1]>", "</image>",
                                  "<p>typed-with-image</p>"),
                        self.item("later")])
        self.codex(32, [*(self.item(text) for text in wrappers), self.item("<image>", "</image>")])
        self.codex(33, [self.item("<environment_context>\n<cwd>/x</cwd>"), self.item("# Project instructions"),
                        self.typed("<environment_context> is what I typed"), self.typed("later")])
        prompts = {chat["session_id"]: chat["prompt"] for chat in self.chats()}
        self.assertEqual(prompts, {ident(30): "<b>typed-after-context</b>", ident(31): "<p>typed-with-image</p>",
                                   ident(32): "", ident(33): "<environment_context> is what I typed"})

    def test_markup_prompt_is_shown_without_its_terminal_controls(self):
        self.claude(34, [message("user", "<pre>\x1b[31mred\x07\u202e</pre>\r\n<b>bold</b>", "2024-01-01T00:00:00Z")])
        self.assertEqual(self.only()["prompt"], "<pre> [31mred </pre> <b>bold</b>")

    def test_terminal_controls_are_taken_out_of_titles_and_prompts(self):
        self.claude(12, [message("user", "red\x1b[31m\talert\r\nline\u202e two\x07", "2024-01-01T00:00:00Z"),
                         dict(customTitle="bell\x07 \x1b]0;owned\x07title")])
        chat = self.only()
        self.assertEqual(chat["prompt"], "red [31m alert line two")
        self.assertEqual(chat["title"], "bell ]0;owned title")


class ArchivePage(ChatArchiveCase):
    def play(self, keys, width=110, height=24, launcher=None, chats=([], {})):
        screen, frames, lines = Mock(), [], {}
        self.now = 0
        screen.getmaxyx.return_value = height, width
        screen.erase.side_effect = lines.clear
        inputs = iter([*keys, "\x03"])

        def draw(y, x, text, *style):
            self.assertTrue(text.isprintable(), repr(text))
            room = width if launcher and not frames else width - 1
            self.assertLessEqual(x + sum(map(als_pane.cell_width, text)), room)
            line = lines.setdefault(y, list(" " * width))
            line[x:x + len(text)] = text

        def read():
            key = next(inputs)
            if key != -1 or not frames:
                frames.append("\n".join("".join(lines[y]).rstrip() for y in sorted(lines)))
            self.now += 3
            return key if isinstance(key, int) else ord(key)

        def read_wide():
            key = read()
            if key == -1:
                raise curses.error("no input")
            return chr(key) if key < 256 else key

        screen.addstr.side_effect = draw
        screen.getch.side_effect = read
        screen.get_wch.side_effect = read_wide
        if launcher:
            with (patch.object(sys, "argv", [launcher, "-d"]), patch.object(sys, "stdin"),
                  patch.object(sys, "stdout"), patch.object(curses, "curs_set"), patch.object(curses, "mousemask"),
                  patch.object(curses, "has_colors", return_value=False),
                  patch.object(curses, "wrapper", side_effect=lambda run, settings: run(screen, settings)),
                  patch.object(checkout, "dashboard_settings", return_value=checkout.Settings(autometta=False)),
                  patch.object(checkout, "session_snapshot", return_value=([], {}, "")),
                  patch.object(checkout, "tmux_sessions", return_value=({}, set()))):
                runpy.run_path(str(ROOT / launcher))["main"]()
        else:
            self.idle, self.now = Mock(return_value=chats), 1000
            with patch.object(time, "monotonic", side_effect=lambda: self.now):
                als_pane.saved_chats_page(screen, Mock(), self.idle, chats, 0, (), Mock())
        return frames

    def fixture(self):
        old = self.claude(1, [message("user", "violet proof", "2025-01-02T04:05:06Z"),
                              dict(customTitle="Northern light"),
                              message("assistant", "done", "2025-01-03T04:05:06Z")], age=6 * YEAR)
        other = self.codex(2, [dict(type="event_msg", timestamp="2025-01-02T01:02:03Z",
                                    payload=dict(type="user_message", message="Copper sky"))], age=6 * YEAR)
        return old, other

    def state(self, *paths):
        return [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]

    def test_both_launchers_list_filter_and_open_nothing(self):
        paths = self.fixture()
        for number in range(35):
            self.claude(100 + number, [], age=number, folder=self.home)
        before = self.state(*paths)
        for launcher, width in (("cat-herdr", 110), ("als", 80)):
            with self.subTest(launcher=launcher):
                frames = self.play("sA", width, height=60, launcher=launcher)
                self.assertNotIn("Northern light", frames[1])
                self.assertIn("A archive", frames[1])
                self.assertIn("Saved chats · Archive · 37 chats", frames[-1])
                self.assertRegex(frames[-1], r"2025-01-03 04:05 UTC +claude +Northern light +~/red fox")
                self.assertRegex(frames[-1], r"2025-01-02 01:02 UTC +codex +Copper sky +~\n")
                self.assertEqual(len(frames[-1].split(" UTC mtime  claude  ~\n")), 36)
                for query in ("VIOLET", "northern", "red fox"):
                    frame = self.play("sA/" + query + "\n\nr", width, launcher=launcher)[-1]
                    self.assertIn(f"Archive · 1 of 37 chats · /{query}", frame)
                    self.assertIn("› 2025-01-03 04:05 UTC  claude  Northern light  ~/red fox", frame)
                    self.assertIn(f"claude {ident(1)}  ~/red fox", frame)
                    self.assertIn("First prompt: violet proof", frame)
                    self.assertIn(als_pane.ARCHIVE_BROWSE_ONLY, frame)
                    self.assertNotIn("Copper sky", frame)
                    self.assertNotIn("mtime", frame)
        self.assertEqual(self.state(*paths), before)
        self.tmux.assert_not_called()
        self.started.assert_not_called()

    def test_both_launchers_filter_past_what_a_row_shows(self):
        prompt = "source text " * 400 + "needle-after-2000"
        self.claude(1, [message("user", prompt, "2025-01-03T04:05:06Z"),
                        dict(customTitle="Source review " + "t" * saved.ARCHIVE_TITLE_CHARS + " late-title")])
        self.codex(2, [dict(type="event_msg", timestamp="2025-01-02T01:02:03Z",
                            payload=dict(type="user_message", message=prompt))])
        self.codex(3, [dict(type="event_msg", timestamp="2025-01-01T01:02:03Z",
                            payload=dict(type="user_message", message="Copper sky"))])
        for launcher in ("cat-herdr", "als"):
            with self.subTest(launcher=launcher):
                frame = self.play("sA/NEEDLE-after-2000\n", launcher=launcher)[-1]
                self.assertIn("Archive · 2 of 3 chats · /NEEDLE-after-2000", frame)
                self.assertRegex(frame, r"2025-01-03 04:05 UTC +claude +Source review")
                self.assertRegex(frame, r"2025-01-02 01:02 UTC +codex +source text")
                self.assertNotIn("Copper sky", frame)
                frame = self.play("sA/late-title\n", launcher=launcher)[-1]
                self.assertIn("Archive · 1 of 3 chats · /late-title", frame)
                self.assertIn(f"claude {ident(1)}", frame)
        self.tmux.assert_not_called()
        self.started.assert_not_called()

    def test_both_launchers_show_and_find_a_first_prompt_that_opens_with_markup(self):
        paths = (self.claude(1, [message("user", HTML_PROMPT, "2025-01-04T04:05:06Z"),
                                 message("user", "a later plain turn", "2025-01-04T05:05:06Z")]),
                 self.claude(2, [message("user", HTML_PROMPT, "2025-01-03T04:05:06Z"),
                                 dict(customTitle="Northern light")]),
                 self.codex(3, [dict(type="event_msg", timestamp="2025-01-02T01:02:03Z",
                                     payload=dict(type="user_message", message=HTML_PROMPT))]),
                 self.codex(4, [dict(type="response_item", timestamp="2025-01-01T01:02:03Z", payload=dict(
                     type="message", role="user", content=[dict(type="input_text", text=HTML_PROMPT)]))]),
                 self.codex(5, [dict(type="event_msg", timestamp="2024-12-01T01:02:03Z",
                                     payload=dict(type="user_message", message="Copper sky"))]))
        before = self.state(*paths)
        for launcher in ("cat-herdr", "als"):
            with self.subTest(launcher=launcher):
                frame = self.play("sA/ARCHIVE-html-needle\n", launcher=launcher)[-1]
                self.assertIn("Archive · 4 of 5 chats · /ARCHIVE-html-needle", frame)
                self.assertRegex(frame, r"2025-01-04 05:05 UTC +claude +<html><body>Review archive-html-needle")
                self.assertRegex(frame, r"2025-01-03 04:05 UTC +claude +Northern light")
                self.assertRegex(frame, r"2025-01-02 01:02 UTC +codex +<html><body>Review archive-html-needle")
                self.assertRegex(frame, r"2025-01-01 01:02 UTC +codex +<html><body>Review archive-html-needle")
                self.assertIn("First prompt: " + HTML_PROMPT, frame)
                self.assertNotIn("Copper sky", frame)
                frame = self.play("sA/northern\n", launcher=launcher)[-1]
                self.assertIn("First prompt: " + HTML_PROMPT, frame)
        self.assertEqual(self.state(*paths), before)
        self.tmux.assert_not_called()
        self.started.assert_not_called()

    def test_transcripts_are_read_once_on_A_and_never_by_the_refresh(self):
        self.fixture()
        with patch.object(saved, "archive_chats", wraps=saved.archive_chats) as read, \
                patch.object(saved, "transcript_candidates", wraps=saved.transcript_candidates) as listed:
            self.play([-1, "j", -1])
            self.assertGreaterEqual(self.idle.call_count, 2)
            read.assert_not_called()
            listed.assert_not_called()
            frames = self.play(["A", -1, "/", "r", -1, " ", "s", "\n", -1, "j", -1])
            self.assertEqual(read.call_count, 1)
            self.assertEqual(listed.call_count, 1)
            self.assertGreaterEqual(self.idle.call_count, 4)
            self.assertIn("1 of 2 chats · /r s", frames[-1])
            self.play("AqA")
            self.assertEqual(read.call_count, 3)

    def test_filter_prompt_takes_every_key_as_text_and_esc_backs_out(self):
        self.fixture()
        frames = self.play(["A", "/", *"qbr HML?/A", 127, curses.KEY_BACKSPACE, "\x1b"])
        self.assertIn("/qbr HML?█", frames[-2])
        self.assertIn("Enter filter · Esc cancel", frames[-2])
        self.assertIn("Archive · 2 chats", frames[-1])
        self.assertNotIn("█", frames[-1])
        frames = self.play(["A", "/", *"copper", "\n", "/", *"zzz", "\x1b", "/", 21, *"|^", "\n", "\x1b", "\x1b"])
        self.assertIn("1 of 2 chats · /copper", frames[-4])
        self.assertIn("/copper█", frames[10])
        self.assertIn("0 of 2 chats · /|^", frames[-3])
        self.assertIn("No chat matches /|^ · Esc clears the filter", frames[-3])
        self.assertIn("Archive · 2 chats", frames[-2])
        self.assertEqual(frames[-1].splitlines()[0], "Saved chats")

    def test_selection_follows_the_chat_by_provider_and_id(self):
        self.fixture()
        for number in range(30):
            self.claude(100 + number, [message("user", f"filler {number}", "2026-01-01T00:00:00Z")], age=number)

        def chosen(frame):
            return next(line[2:] for line in frame.splitlines() if line.startswith("›"))

        frames = self.play(["A", "G", "/", *"SKY", "\n", "\x1b", "H", "M", "L", "g", "k", " ", "j"], height=20)
        self.assertIn("Copper sky", chosen(frames[2]))
        self.assertIn("Copper sky", chosen(frames[7]))
        self.assertIn("Copper sky", chosen(frames[8]))
        self.assertIn(f"codex {ident(2)}", frames[8])
        rows = [line[2:] for line in frames[9].splitlines() if " UTC " in line]
        self.assertEqual([rows.index(chosen(frame)) for frame in frames[9:12]], [0, len(rows) // 2, len(rows) - 1])
        self.assertEqual(frames[12].splitlines()[1][2:], chosen(frames[12]))
        self.assertEqual(chosen(frames[13]), chosen(frames[12]))
        self.assertNotEqual(chosen(frames[14]), chosen(frames[12]))
        self.assertNotEqual(chosen(frames[15]), chosen(frames[14]))

    def test_empty_archive_narrow_and_short_screens(self):
        self.assertIn(als_pane.ARCHIVE_EMPTY, self.play("A/x\nj r")[-1])
        self.claude(1, [message("user", "\x1b[2Jwide \u4e2d\u6587 prompt " * 40, "2025-01-02T04:05:06Z"),
                        dict(customTitle="title \x1b[31m" + "long " * 30)],
                    folder=self.home)
        for width, height in ((110, 24), (40, 9), (20, 5), (8, 3), (2, 2), (1, 1)):
            with self.subTest(width=width, height=height):
                self.play("A/wide\nj?", width, height)
        self.assertIn("2025-01-02 04:05 UTC  claude  title [31mlong", self.play("A", 60)[-1])


if __name__ == "__main__":
    unittest.main()

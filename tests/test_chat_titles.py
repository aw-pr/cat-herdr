import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _isolated_environment  # noqa: F401
else:
    import _isolated_environment  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.cat_herdr import als_pane as pane
from src.cat_herdr.usage import log_path

SID = "1a1a1a1a-1111-4111-8111-111111111111"


def record(**data):
    return json.dumps(data) + "\n"


def prompt(text):
    return record(type="user", message=dict(content=text))


def titled(text):
    return record(type="custom-title", customTitle=text)


class ChatTitleTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.path = Path(home.name) / ".claude/projects/demo" / f"{SID}.jsonl"
        self.path.parent.mkdir(parents=True)
        for cache in (pane._titles, pane._chat_titles):
            cache.clear()
        log_path.cache_clear()
        self.addCleanup(log_path.cache_clear)

    def shown(self, source="cc", **fields):
        rows = [dict(dict(key="k", name=SID, status="idle", tmux=None), **fields)]
        records = dict(k=dict(source=source, harness_session_id=SID))
        pane.read_titles(rows, records)
        row, = pane.title_chats(pane.agent_list(rows, True), records)
        self.assertEqual(row["name"], fields.get("name", SID), "lookups still find the chat by its own name")
        return pane.list_name(row)

    def append(self, text):
        with self.path.open("a") as stream:
            stream.write(text)

    def test_the_title_comes_first_then_the_prompt_then_a_short_id(self):
        self.assertEqual(self.shown(), SID[:8])
        self.path.write_text(record(type="mode"))
        self.assertEqual(self.shown(), SID[:8])
        self.append(prompt("Check the\x1b port numbers"))
        self.assertEqual(self.shown(), "Check the port numbers")
        self.append(titled("Port check"))
        self.assertEqual(self.shown(), "Port check")
        self.append(titled("Ports, again"))
        self.assertEqual(self.shown(), "Ports, again")

    def test_a_found_name_stands_while_the_log_grows_and_goes_when_it_is_replaced(self):
        self.path.write_text(prompt("First words") + record(type="user", output="x" * 400000))
        self.assertEqual(self.shown(), "First words")
        self.append(record(type="mode"))
        with patch.object(pane.saved, "title_and_prompt", side_effect=AssertionError("read whole again")):
            self.assertEqual(self.shown(), "First words")
        self.path.write_text(prompt("Other"))
        self.assertEqual(self.shown(), "Other")

    def test_a_long_prompt_is_cut_and_a_named_or_attached_chat_keeps_its_name(self):
        self.path.write_text(prompt("word " * 60))
        self.assertLessEqual(pane.cells(self.shown()), pane.CHAT_TITLE_CHARS)
        self.assertEqual(self.shown(name="Reviewer"), "Reviewer")
        self.assertEqual(self.shown(tmux=dict(session="s")), SID)
        self.assertEqual(self.shown(source="opencode"), SID[:8])

    def test_a_comment_opening_a_prompt_is_skipped(self):
        self.path.write_text(prompt("<!-- Template,\nfilled in later -->\n\nVerify card 12"))
        self.assertEqual(self.shown(), "Verify card 12")

    def test_showing_titles_reads_no_file(self):
        self.path.write_text(titled("Port check"))
        rows = [dict(key="k", name=SID, status="idle", tmux=None)]
        with patch.object(Path, "open", side_effect=AssertionError("read")), \
                patch.object(pane, "read_transcript", side_effect=AssertionError("read")):
            row, = pane.title_chats(rows, dict(k=dict(source="cc", harness_session_id=SID)))
        self.assertEqual(row["title"], SID[:8])


if __name__ == "__main__":
    unittest.main()

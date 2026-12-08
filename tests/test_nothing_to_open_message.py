import unittest

from cat_herdr import saved


def row(*states):
    entries = [(dict(name=f"c{i}"), state) for i, state in enumerate(states)]
    return dict(plan=dict(entries=entries), chats=[chat for chat, _ in entries])


class NothingToOpenMessageTests(unittest.TestCase):
    def setUp(self):
        self.identity = saved.chat_identity
        saved.chat_identity = lambda chat: chat["name"]

    def tearDown(self):
        saved.chat_identity = self.identity

    def test_all_running_says_so_with_the_count(self):
        self.assertEqual(saved.nothing_to_open_message(row("running")), "1 chat is already running")
        self.assertEqual(saved.nothing_to_open_message(row("running", "running")), "All 2 chats are already running")

    def test_anything_else_is_the_fallback(self):
        for states in (("no folder",), ("no codex", "no folder"), ("running", "no folder")):
            self.assertEqual(saved.nothing_to_open_message(row(*states)), "Nothing to restore here")
        self.assertEqual(saved.nothing_to_open_message(dict(kind="day", rows=[])), "Nothing to restore here")


if __name__ == "__main__":
    unittest.main()

import curses
import json
import unittest
from unittest.mock import patch

if __package__:
    from . import test_saves_browser as browser
    from .test_als_dashboard import chosen
else:
    import test_saves_browser as browser
    from test_als_dashboard import chosen

from src.cat_herdr import saved

A, B, PANES = browser.A, browser.B, browser.PANES


class DroppedChatTests(browser.SavesCase):
    """A save that holds one chat more than once: the first is kept, every later one is dropped."""

    command = browser.SavedTreeTests.command

    def repeats(self):
        one, two = self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two")
        again, same = self.chat(A, "copy", "a", "again"), dict(one)
        return one, two, again, same

    def plan(self, chats):
        self.entry("newest", "manual", chats)
        return saved.restore_plan([], {}, saved.history_entries()[0][1])

    @staticmethod
    def ids(pairs):
        return [tuple(id(chat) for chat in pair) for pair in pairs]

    def test_choose_decides_over_the_whole_save_whatever_is_selected(self):
        one, two, again, same = self.repeats()
        plan = self.plan([one, again, two, same])
        one, again, two, same = (chat for chat, _ in plan["entries"])
        chosen = saved.choose(plan)
        self.assertEqual([id(chat) for chat, _ in chosen["entries"]], [id(one), id(two)])
        self.assertEqual(self.ids(chosen["dropped"]), [(id(again), id(one)), (id(same), id(one))])
        self.assertEqual([(id(chat), state) for chat, state in chosen["listed"]],
                         [(id(one), "open"), (id(again), "dropped"), (id(two), "open"), (id(same), "dropped")])
        only = saved.choose(plan, [same])
        self.assertEqual((only["entries"], self.ids(only["dropped"])), ([], [(id(same), id(one))]))
        both = saved.choose(plan, [again, two])
        self.assertEqual([id(chat) for chat, _ in both["entries"]], [id(two)])
        self.assertEqual(self.ids(both["dropped"]), [(id(again), id(one))])

    def test_restore_message_counts_dropped_chats_last(self):
        one, two, again, _ = self.repeats()
        self.assertEqual(saved.restore_message([(one, "open", True), (again, "dropped", False)]),
                         "Opened 1 chat · 1 dropped")
        self.assertEqual(saved.restore_message([(one, "open", False), (again, "dropped", False), (two, "dropped", False)]),
                         "Opened 0 chats · 1 not opened · ? explains · 2 dropped")
        self.assertEqual(saved.restore_message([(one, "open", True), (two, "running", False)]), "Opened 1 chat")

    def test_tree_shows_every_saved_chat_and_says_which_were_dropped(self):
        self.entry("newest", "manual", list(self.repeats()))
        [save] = saved.saves_tree([], {})[0]["rows"]
        web, copy = save["rows"]
        self.assertEqual([web["text"], copy["text"]], ["web  3 chats", "copy  1 chat"])
        rows = [*web["rows"], *copy["rows"]]
        self.assertEqual([row["state"] for row in rows], ["open", "open", "dropped", "dropped"])
        self.assertEqual([row["text"].split() for row in rows],
                         [["open", "claude", "one", "~/a"], ["open", "claude", "two", "~/b"],
                          ["dropped", "claude", "one", "~/a", "·", "same", "chat", "as", "one"],
                          ["dropped", "claude", "again", "~/a", "·", "same", "chat", "as", "one"]])
        self.assertEqual([saved.restorable(row) for row in (save, web, copy, *rows)], [2, 2, 0, 1, 1, 0, 0])
        self.assertEqual([saved.nothing_to_open_message(row) for row in (copy, rows[2])],
                         ["Nothing to restore here"] * 2)

    def test_a_dropped_chat_has_no_launcher_label(self):
        first = self.chat(A, "web-work", "a", "one", launcher="work")
        self.entry("newest", "manual", [first, dict(first, tmux_session="docs-work", name="again")])
        with patch.object(saved, "configured_launchers", return_value=(("work", "launch {base}"),)):
            [save] = saved.saves_tree([], {}, set())[0]["rows"]
        self.assertEqual([row["text"].split()[:3] for session in save["rows"] for row in session["rows"]],
                         [["open", "via", "work"], ["dropped", "claude", "again"]])

    def test_a_save_with_no_repeat_never_says_dropped(self):
        self.week()
        self.seed([self.chat(A, "web", "a", "one"), self.chat(B, "api", "b", "two")])
        days = saved.saves_tree([], {})
        texts = [row["text"] for day in days for save in day["rows"] for session in save["rows"]
                 for row in (session, *session["rows"])]
        self.assertFalse([text for text in texts if "dropped" in text or "same chat" in text])
        for args in (("-n",), (), ("--from", "1", "-n")):
            with self.subTest(args=args):
                code, out, err, _ = self.command(*args)
                self.assertNotIn("dropped", out + err)

    def test_recent_transcripts_keep_one_chat_per_id_and_never_say_dropped(self):
        for project in ("p", "q"):
            path = self.home / ".claude" / "projects" / project / f"{A}.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"entrypoint": "cli"}) + "\n" + json.dumps({"cwd": str(self.home / "a")}) + "\n")
        transcripts = saved.saves_tree([], {}, set(), True)[-1]
        rows = [row for session in transcripts["rows"] for row in session["rows"]]
        self.assertEqual([(row["state"], "dropped" in row["text"]) for row in rows], [("open", False)])
        for args in (("--from-disk",), ("--from-disk", "--pick", "1")):
            with self.subTest(args=args):
                code, out, err, _ = self.command(*args)
                self.assertEqual(code, 0)
                self.assertNotIn("dropped", out + err)

    def test_restore_lists_dropped_chats_in_save_order(self):
        one, two, again, _ = self.repeats()
        self.seed([one, again, two])
        folder = str(self.home / "a")
        code, out, err, opened = self.command("-n")
        self.assertEqual((code, err, opened), (0, "", []))
        self.assertEqual(out.splitlines(), [f"open      claude one {folder}",
                                            f"dropped   claude again {folder} · same chat as one",
                                            f"open      claude two {self.home / 'b'}"])
        code, out, err, opened = self.command()
        self.assertEqual((code, opened), (0, [A, B]))
        self.assertEqual(out.splitlines()[:4], [f"opened     claude one {folder}",
                                                f"dropped    claude again {folder} · same chat as one",
                                                f"opened     claude two {self.home / 'b'}",
                                                "Opened 2 chats"])

    def test_naming_only_a_dropped_chat_opens_nothing_and_exits_0(self):
        one, two, again, _ = self.repeats()
        self.entry("earlier", "manual", [one, again, two])
        self.seed([two])
        line = f"claude again {self.home / 'a'} · same chat as one"
        for args, out in ((("--from", "1", "-n", "again"), f"dropped   {line}\n"),
                          (("--from", "1", "again"), f"dropped    {line}\nOpened 0 chats\n"),
                          (("--from", "1", "copy"), f"dropped    {line}\nOpened 0 chats\n")):
            with self.subTest(args=args):
                self.assertEqual(self.command(*args), (0, out, "", []))
        self.assertEqual(self.command("-n", "again")[0], 1)


class DroppedChatPageTests(browser.SavesCase):
    play, text = browser.SavedChatsPageTests.play, staticmethod(browser.SavedChatsPageTests.text)

    def test_r_on_a_dropped_row_alone_restores_nothing(self):
        one = self.chat(A, "web", "a", "one")
        self.entry("newest", "manual", [one, dict(one, tmux_session="copy", name="again")])
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                self.fresh_tmux()
                keys = [ord("s"), *[curses.KEY_DOWN] * 4, ord("r")]
                frames = self.play(pane, keys)
                self.assertEqual(chosen(frames[-2]).split()[1:4], ["dropped", "claude", "again"])
                last = self.text(frames[-1])
                self.assertIn("Nothing to restore here", last)
                self.assertNotIn("y yes", last)
                self.assertEqual(self.tmux.changes(), [])
                self.assertEqual(sum("same chat as one" in line for line in last.splitlines()), 1)


if __name__ == "__main__":
    unittest.main()

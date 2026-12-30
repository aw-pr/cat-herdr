"""The rows of the restore grid for saved sessions without chats, and the grid that a opens on Saved chats."""

import re
import unittest
from unittest.mock import Mock, patch

import als_pane as checkout_pane
from src.cat_herdr import als_pane, saved

if __package__:
    from .test_replace_existing import DOT, OUTSIDE, Fixture, time_far
else:
    from test_replace_existing import DOT, OUTSIDE, Fixture, time_far

PANES = (als_pane, checkout_pane)
QUESTION = f"exists{DOT}Enter replace{DOT}n new name{DOT}l leave{DOT}Esc cancel"
CHANGED = "Changed since the review"


def ident(number):
    return f"{number:08d}-2222-4333-8444-555555555555"


class GridCase(Fixture):
    """The save holds desk and late, both without chats; desk is in tmux with an idle shell."""

    def setUp(self):
        super().setUp()
        bin_folder = self.home / "bin"
        bin_folder.mkdir()
        for name in ("claude", "tool"):
            (bin_folder / name).write_text("#!/bin/sh\n")
            (bin_folder / name).chmod(0o755)
        self.path = saved.history_path(self.data["saved_at"])
        self.marks = {}
        self.enterContext(patch.object(saved, "pane_marks", side_effect=lambda: dict(self.marks)))
        self.enterContext(patch.object(saved, "open_chat", self.open_chat))
        self.enterContext(patch.object(saved, "tmux_lines", lambda *words: self.tmux.tmux(*words).splitlines()))
        self.enterContext(patch.object(saved.time, "sleep"))
        self.opened = []

    def open_chat(self, chat, sessions, launchers=(), reasons=None, **options):
        name = chat["tmux_session"]
        self.opened.append((name, chat["name"]))
        self.tmux.log.append(("chat", chat["name"]))
        if name not in self.tmux.names():
            self.tmux.next += 1
            self.tmux.session(name, self.tmux.next)
        sessions.add(name)
        return self.tmux.find(name)["windows"][0]["panes"][0]["id"]

    def chat(self, name, number, session=None, folder=None):
        return dict(provider="claude", session_id=ident(number), tmux_session=session or name, name=name,
                    folder=str(folder or self.home))

    def chat_window(self, session, number, folder=None):
        return self.window(session, dict(command="claude", chat="claude:" + ident(number), folder=str(folder or self.home)),
                           name=f"w{number}")

    def elsewhere(self, number):
        """This chat runs in a pane of another tmux session."""
        self.tmux.next += 1
        self.tmux.session(f"other{number}", self.tmux.next)
        self.tmux.sessions[-1]["windows"][0]["panes"][0]["options"][saved.MARK] = "claude:" + ident(number)
        self.marks[f"%{self.tmux.next}"] = "claude:" + ident(number)

    def configure(self, text):
        path = saved.config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def play(self, *keys, module=als_pane, width=160, height=30):
        """The frame each key was pressed on, then the last; a function is called and gives its key."""
        saved.write_save(self.path, self.data)
        screen, frames, lines, waiting = Mock(), [], {}, [*keys, "\x03"]
        screen.getmaxyx.return_value = height, width
        screen.erase.side_effect = lines.clear

        def draw(y, x, text, *style):
            self.assertTrue(text.isprintable())
            self.assertLessEqual(x + als_pane.cells(text), width - 1)
            line = lines.setdefault(y, list(" " * width))
            line[x:x + len(text)] = text

        def read():
            frames.append("\n".join("".join(lines[y]).rstrip() for y in sorted(lines)))
            key = waiting.pop(0)
            return ord(key() if callable(key) else key)

        screen.addstr.side_effect, screen.getch.side_effect = draw, read
        module.saved_chats_page(screen, Mock(), lambda: ([], {}), ([], {}), time_far(), set(), Mock(), pane=self.pane)
        self.assertEqual(waiting, [])
        return frames

    def row(self, frame, name):
        found = [line for line in frame.splitlines()[1:] if re.match(rf"[› ] (\[.\]|   ) {re.escape(name)}(?![\w-])", line)]
        self.assertEqual(len(found), 1, frame)
        return found[0]

    def names(self, frame):
        """The rows of a grid from the top, each with its tick box."""
        return [(match[2], match[1].strip()) for match in
                re.finditer(r"^[› ] (\[.\]|   ) (\S+)", frame.partition("State\n")[2], re.M)]

    def before(self, change, key):
        def pressed():
            change()
            return key
        return pressed


class RowTests(GridCase):
    def test_a_save_that_is_wholly_back_keeps_the_message_of_today(self):
        self.data["windows"] = [self.window("desk", name="old")]
        self.data["chats"] = [self.chat(name, number, "work") for number, name in enumerate(("one", "two", "three"), 1)]
        for number in (1, 2, 3):
            self.elsewhere(number)
        for module in PANES:
            for keys in ("r", "jr", "jjjjjr"):
                with self.subTest(module=module.__name__, keys=keys):
                    frame = self.play(*keys, module=module)[-1]
                    self.assertTrue(frame.startswith("Saved chats"))
                    self.assertIn("All 3 chats are already running" if keys != "jjjjjr" else "Nothing to restore here", frame)
        self.data["windows"].append(self.window("late"))
        self.assertIn(f"0 chats{DOT}0 sessions ticked", self.play("r")[-1])

    def test_every_state_of_a_session_row(self):
        self.configure('[restore.sessions]\ntemp = "skip"\nbuild = ["/bin/sh"]\nheld = "skip"\n')
        for name, number in (("busy", 5), ("back", 6), ("held", 7)):
            self.tmux.session(name, number, window="main" if name == "back" else "old")
        self.tmux.run(5, "vim")
        self.data["windows"] = [self.window(name) for name in ("late", "build", "desk", "busy", "back", "held", "temp")]
        self.data["windows"].append(self.window("gone", dict(folder=str(self.home / "gone"))))
        states = dict(late=("open", True, ""), build=("open", True, ""), desk=("exists", True, ""),
                      busy=("exists", False, "running vim"), back=("exists", False, "already in tmux"),
                      held=("exists", False, "already in tmux"), temp=("skipped", False, "skipped by settings"),
                      gone=("cannot rebuild", False, "folder unavailable"))
        for module in PANES:
            for key in "ra":
                keys = [key] + [" ", "j"] * len(states)
                frames = self.play(*keys, module=module)
                grid = frames[1]
                self.assertEqual([name for name, _ in self.names(grid)], list(states))
                for at, (name, (state, able, why)) in enumerate(states.items()):
                    with self.subTest(module=module.__name__, key=key, name=name):
                        row = self.row(grid, name)
                        suffix = "  Space tick  ↵ review" if at == 0 else ""
                        self.assertRegex(row, rf"{name} +- +- +session +\S+ +{state}{suffix}$")
                        self.assertEqual("[" in row, able)
                        self.assertEqual("[x]" in row, able and key == "a")
                        said = next(line for line in frames[3 + 2 * at - 1].splitlines() if " ticked" in line)
                        self.assertIn(why, said)
                        self.assertEqual("Cannot tick this row" in said, not able)
        self.assertEqual(self.tmux.verbs("build", "kill-session"), [])

    def test_unusable_settings_hold_back_every_session_and_no_chat(self):
        self.configure('[restore.programs]\nvim = ["/no/such/program"]\n[restore.sessions]\ndesk = "skip"\n')
        self.data["chats"] = [self.chat("one", 1)]
        frames = self.play("r", "s", "j", " ", "\n", "y")
        for name in ("desk", "late"):
            self.assertRegex(self.row(frames[1], name), r"settings error$")
        self.assertIn("Cannot tick this row: check configuration with cat-herdr config --check", frames[4])
        self.assertIn("Restore 1 chat?", frames[5])
        self.assertIn("Opened 1 chat", frames[-1])
        frame = self.play("a")[-1]
        self.assertTrue(frame.startswith("Saved chats"))
        self.assertIn("Cannot restore: check configuration with cat-herdr config --check", frame)

    def test_the_state_stays_on_a_narrow_window(self):
        self.data["windows"].append(self.window("gone", dict(folder=str(self.home / "gone"))))
        grid = self.play("r", width=55)[1]
        self.assertRegex(self.row(grid, "gone"), r"session +cannot rebuild$")
        self.assertNotIn("Created", grid)
        self.assertNotIn("Folder", grid)


class EverythingTests(GridCase):
    def setUp(self):
        super().setUp()
        self.data["chats"] = [self.chat("one", 1, "work"), self.chat("two", 2, "work")]
        self.data["windows"] = [self.window("late"), self.chat_window("work", 1), self.chat_window("work", 2)]

    def test_a_session_with_chats_has_a_row_only_from_a_and_only_when_no_chat_can_be_ticked(self):
        for running, from_a in (((), ["one", "two", "late"]), ((1,), ["one", "two", "late"]),
                                ((2,), ["one", "two", "late", "work"])):
            for number in running:
                self.elsewhere(number)
            with self.subTest(running=running):
                self.assertEqual([name for name, _ in self.names(self.play("a")[1])], from_a)
                self.assertEqual([name for name, _ in self.names(self.play("r")[1])], ["one", "two", "late"])
        frames = self.play("a", "\n", "y")
        self.assertIn("Restore 2 sessions?", frames[2])
        self.assertIn("Restored 2 sessions", frames[-1])
        self.assertEqual(self.opened, [])
        self.assertIn("work", self.tmux.names())

    def test_a_brings_it_back_whole_while_every_chat_that_can_be_ticked_is(self):
        frames = self.play("a", "\n", " ", "\x1b", " ", "\n")
        self.assertIn("Restore 2 sessions?", frames[2])
        self.assertIn("resume claude one", frames[2])
        self.assertIn(f"Restore 1 chat{DOT}1 session?", frames[-1])
        self.assertNotIn("Session work", frames[-1])

    def test_a_chat_that_starts_elsewhere_before_the_review_leaves_its_session_whole(self):
        frames = self.play("a", self.before(lambda: (self.elsewhere(1), self.elsewhere(2)), "\n"), "\x1b")
        self.assertIn("Restore 2 sessions?", frames[2])
        self.assertIn("Session work", frames[2])
        self.assertIn(("work", "[x]"), self.names(frames[3]))

    def test_a_session_with_one_dead_folder_opens_the_chats_that_can_be(self):
        gone = self.home / "gone"
        self.data["chats"][1]["folder"] = str(gone)
        self.data["windows"][2]["panes"][0]["folder"] = str(gone)
        for module in PANES:
            with self.subTest(module=module.__name__):
                self.opened.clear()
                self.tmux.sessions = [session for session in self.tmux.sessions if session["name"] == "desk"]
                frames = self.play("a", "\n", "y", module=module)
                self.assertEqual(self.names(frames[1]), [("one", "[x]"), ("two", ""), ("late", "[x]")])
                self.assertIn(f"Restore 1 chat{DOT}1 session? y yes{DOT}Esc back", frames[2])
                self.assertNotIn("Session work", frames[2])
                self.assertEqual(self.opened, [("work", "one")])
                self.assertIn(f"Opened 1 chat{DOT}Restored 1 session", frames[-1])

    def test_settings_that_break_before_the_review_stop_a_and_lose_no_tick(self):
        frames = self.play("a", self.before(lambda: self.configure("[restore\n"), "\n"))
        self.assertIn(f"2 chats{DOT}1 session ticked{DOT}Cannot restore: check configuration", frames[-1])


class QuestionTests(GridCase):
    def answers(self, start, others):
        """What each key of the one question does to desk, whose saved copy is ticked with `others`."""
        for module in PANES:
            for key, now in (("\n", "desk"), ("n", "desk-2"), ("l", None), ("\x1b", None)):
                with self.subTest(module=module.__name__, key=key):
                    self.tmux.sessions, self.tmux.clients, self.tmux.log = [], [], []
                    self.opened.clear()
                    self.old = self.tmux.session("desk", 2, window="old")
                    self.tmux.attach(OUTSIDE, self.old)
                    frames = self.play(*start, key, module=module)
                    self.assertIn(f"desk {QUESTION}", frames[len(start)])
                    self.assertEqual(sum(QUESTION in frame for frame in frames), 1)
                    self.assertFalse([frame for frame in frames if "w new window" in frame])
                    names = self.tmux.names()
                    restored = set(others) if key != "\x1b" else set()
                    self.assertEqual(set(names), {"desk", *restored, *({now} if now else ())})
                    self.assertEqual(self.old in names.values(), key != "\n")
                    self.assertIn("Restore cancelled" if key == "\x1b" else
                                  f"Restored {saved.session_count(len(restored) + bool(now))}", frames[-1])
                    self.assertNotIn("left alone", frames[-1])

    def test_a_ticked_session_that_exists_is_asked_about_once(self):
        self.answers(["r", "s", "\n", "y"], ["late"])

    def test_the_same_from_a_for_a_session_with_a_chat_and_no_name_question(self):
        self.data["chats"] = [self.chat("one", 1, "desk")]
        self.data["windows"][0] = self.chat_window("desk", 1)
        self.answers(["a", "\n", "y"], ["late"])

    def test_two_that_exist_are_asked_about_together(self):
        self.tmux.session("late", 9, window="old")
        for key, names in (("\x1b", {"desk", "late"}), ("l", {"desk", "late"}), ("n", {"desk", "late", "desk-2", "late-2"})):
            frames = self.play("r", "s", "\n", "y", key)
            self.assertIn(f"2 sessions exist{DOT}Enter replace{DOT}n new name{DOT}l leave{DOT}Esc cancel", frames[4])
            self.assertEqual(set(self.tmux.names()), names)
        before = self.tmux.names()
        self.assertIn("Restored 2 sessions", self.play("r", "s", "\n", "y", "\n")[-1])
        after = self.tmux.names()
        self.assertEqual(set(after), set(before))
        self.assertFalse({after["desk"], after["late"]} & {before["desk"], before["late"]})

    def test_the_name_question_comes_first_and_nothing_opens_before_the_last_answer(self):
        self.data["chats"] = [self.chat("one", 1, "web")]
        self.tmux.session("web", 9, window="old")
        seen = []
        frames = self.play("r", "s", "\n", "y", "n", self.before(lambda: seen.append((list(self.opened), self.tmux.verbs("build"))), "n"))
        self.assertIn("Session web exists", frames[4])
        self.assertIn(f"desk {QUESTION}", frames[5])
        self.assertEqual(seen, [([], [])])
        self.assertEqual(self.opened, [("web-2", "one")])
        self.assertEqual([words[0] for words in self.tmux.log if words[0] in ("chat", "build")], ["chat", "build", "build"])
        self.assertIn(f"Opened 1 chat{DOT}Restored 2 sessions", frames[-1])

    def test_a_new_name_for_a_chat_is_not_the_name_of_a_ticked_session(self):
        self.data["chats"] = [self.chat("one", 1, "web")]
        self.data["windows"] = [self.window("web-2")]
        self.tmux.session("web", 9, window="old")
        frames = self.play("r", "s", "\n", "y", "n")
        self.assertIn("n restore as web-3", frames[4])
        self.assertIn(f"Opened 1 chat{DOT}Restored 1 session", frames[-1])
        self.assertNotIn("left alone", frames[-1])

    def test_settings_or_a_save_that_change_while_the_name_question_stands_open_nothing(self):
        self.data["chats"] = [self.chat("one", 1, "web")]
        self.data["windows"] = [self.window("late")]
        self.tmux.session("web", 9, window="old")
        changes = ((lambda: self.configure('[restore.sessions]\nlate = ["/bin/sh"]\n'), ""),
                   (lambda: self.path.unlink(), "Selected save missing or changed"))
        for module in PANES:
            for change, why in changes:
                with self.subTest(module=module.__name__, why=why):
                    self.configure("")
                    frame = self.play("r", "s", "\n", "y", self.before(change, "w"), module=module)[-1]
                    self.assertTrue(frame.startswith("Saved chats"))
                    self.assertIn(CHANGED, frame)
                    self.assertIn(why, frame)
                    self.assertEqual((self.opened, self.tmux.verbs("build")), ([], []))


class RestoreTests(GridCase):
    def setUp(self):
        super().setUp()
        self.data["windows"] = [self.window("first"), self.window("late")]

    def test_a_session_that_fails_does_not_stop_the_next(self):
        build = self.tmux.build

        def once(name, windows, created=None):
            if name == "first":
                raise saved.LayoutError("tmux new-session failed")
            return build(name, windows, created)

        with patch.object(saved, "build_layout", once):
            frames = self.play("r", "s", "\n", "y")
        self.assertIn(f"Restored 1 session{DOT}1 failed{DOT}? explains", frames[-1])
        self.assertEqual(set(self.tmux.names()), {"desk", "late"})

    def test_a_session_that_appears_before_y_goes_back_to_the_grid(self):
        frames = self.play("r", "s", "\n", self.before(lambda: self.tmux.session("late", 9), "y"), "\n")
        self.assertIn(f"0 chats{DOT}2 sessions ticked{DOT}{CHANGED}{DOT}Enter reviews again", frames[4])
        self.assertEqual(self.tmux.verbs("build"), [])
        self.assertIn("Restore 1 session?", frames[5])

    def test_a_session_that_appears_before_its_turn_is_left_alone_and_named(self):
        self.data["chats"] = [self.chat("one", 1)]
        self.tmux.before["build"] = [lambda: self.tmux.session("late", 9, window="old")]
        frames = self.play("r", "s", "\n", "y")
        self.assertIn(f"Opened 1 chat{DOT}Restored 1 session{DOT}late exists, left alone", frames[-1])
        self.assertEqual(self.tmux.names()["late"], next(s["id"] for s in self.tmux.sessions if s["windows"][0]["id"] == "@9"))
        self.assertFalse([frame for frame in frames if QUESTION in frame])

    def test_a_save_that_changed_before_y_opens_nothing(self):
        self.data["chats"] = [self.chat("one", 1)]
        changed = dict(self.data, windows=[])
        for keys in (("r", "\n"), ("r", "s", "\n"), ("a", "\n")):
            for change in (lambda: self.path.unlink(), lambda: saved.write_save(self.path, changed)):
                with self.subTest(keys=keys):
                    frame = self.play(*keys, self.before(change, "y"))[-1]
                    self.assertIn("Cannot restore: Selected save missing or changed. Reopen Saved chats.", frame)
                    self.assertEqual((self.opened, self.tmux.verbs("build")), ([], []))

    def test_the_chats_open_first_so_that_a_pane_attaches_to_their_session(self):
        self.data["chats"] = [self.chat("one", 1)]
        self.data["windows"] = [self.window("late", dict(command="tmux", shows="one"))]
        self.assertIn("attach one", self.play("r", "s", "\n")[-1])
        self.assertIn(f"{DOT}session one missing", self.play("r", "s", "a", "\n")[-1])
        with patch.object(saved, "CLIENT_WAIT", 0):
            self.assertIn(f"Opened 1 chat{DOT}Restored 1 session", self.play("r", "s", "\n", "y")[-1])

    def test_a_restore_counts_as_one_only_when_neither_kind_failed(self):
        self.data["chats"] = [self.chat("one", 1)]
        for broken in (False, True):
            with self.subTest(broken=broken), patch.object(saved, "record_restore") as record:
                self.tmux.sessions = [session for session in self.tmux.sessions if session["name"] == "desk"]
                self.tmux.broken = {"build"} if broken else set()
                self.play("r", "s", "\n", "y")
                self.assertEqual(record.call_count, 0 if broken else 1)

    def test_settings_that_break_after_the_chats_opened_still_tell_of_the_chats(self):
        self.data["chats"] = [self.chat("one", 1)]
        with patch.object(saved, "restore_sessions", side_effect=saved.SettingsError("bad settings")):
            frame = self.play("r", "s", "\n", "y")[-1]
        self.assertIn(f"Opened 1 chat{DOT}Restored 0 sessions{DOT}2 failed{DOT}? explains{DOT}bad settings", frame)


if __name__ == "__main__":
    unittest.main()

import curses
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

if __package__:
    from . import _isolated_environment
    from . import test_saves_browser
    from .test_als_dashboard import chosen, painted
    from .test_saves_browser import A, B, C, PANES, SavesCase
else:
    import _isolated_environment
    import test_saves_browser
    from test_als_dashboard import chosen, painted
    from test_saves_browser import A, B, C, PANES, SavesCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.cat_herdr import als_pane as pane

LONG = "x" * 80
RESTORE = "Restore 1 chat? y yes · Esc no"
REVIEW = "Restore 3 chats? y yes · Esc back"
TO_CHAT = [curses.KEY_DOWN, curses.KEY_DOWN]
WEB = "Session web exists · w new window · n restore as web-2 · Esc cancel"
KEYS = "r restore"


class PaintRowPromptTests(unittest.TestCase):
    def draw(self, text, prompt, room, **styles):
        screen = Mock()
        result = pane.paint_row_prompt(screen, 5, text, prompt, room, **styles)
        return result, screen.addstr.call_args_list, painted(screen, room + 10)

    def test_the_text_is_cut_to_the_cells_the_prompt_leaves(self):
        result, _, frame = self.draw(LONG, "P" * 20, 40)
        self.assertIs(result, True)
        self.assertEqual(frame, {5: "x" * 18 + "… " + "P" * 20})

    def test_eight_cells_of_text_are_enough(self):
        result, _, frame = self.draw(LONG, "P" * 31, 40)
        self.assertIs(result, True)
        self.assertEqual(frame, {5: "x" * 7 + "… " + "P" * 31})

    def test_seven_cells_of_text_draw_nothing(self):
        for prompt, room in (("P" * 32, 40), ("P" * 25, 20), ("P" * 40, 40)):
            with self.subTest(prompt=len(prompt), room=room):
                result, calls, _ = self.draw(LONG, prompt, room)
                self.assertIs(result, False)
                self.assertEqual(calls, [])

    def test_the_threshold_counts_free_cells_not_the_length_of_the_text(self):
        for text in ("", "abc"):
            with self.subTest(text=text):
                self.assertIs(self.draw(text, "P" * 31, 40)[0], True)
                self.assertIs(self.draw(text, "P" * 32, 40)[0], False)

    def test_a_short_text_is_kept_whole_with_the_prompt_at_the_right_edge(self):
        result, _, frame = self.draw("abc", "P" * 10, 40)
        self.assertIs(result, True)
        self.assertEqual(frame, {5: "abc" + " " * 27 + "P" * 10})

    def test_a_space_always_separates_the_text_from_the_prompt(self):
        for cells in range(8, 30):
            with self.subTest(cells=cells):
                _, (text, prompt), _ = self.draw("y" * cells, "P" * 20, 40)
                self.assertEqual(text.args[1], 0)
                self.assertLess(len(text.args[2]), prompt.args[1])
                self.assertEqual(prompt.args[1] + len(prompt.args[2]), 40)

    def test_wide_characters_count_two_cells(self):
        _, (text, prompt), _ = self.draw("界" * 40, "保存しますか y", 40)
        self.assertEqual(prompt.args[:3], (5, 26, "保存しますか y"))
        self.assertEqual(text.args[2], "界" * 12 + "…")
        self.assertEqual(sum(map(pane.cell_width, text.args[2])), 25)

    def test_a_prompt_is_made_printable_before_it_is_measured(self):
        _, (_, prompt), _ = self.draw("abc", "Session a\tb exists", 40)
        self.assertEqual(prompt.args[:3], (5, 22, "Session a b exists"))

    def test_the_text_and_the_prompt_keep_their_own_styles(self):
        _, (text, prompt), _ = self.draw("abc", "Sure?", 40)
        self.assertEqual((text.args[3], prompt.args[3]), (0, curses.A_BOLD))
        _, (text, prompt), _ = self.draw("abc", "Sure?", 40, style=curses.A_DIM, prompt_style=curses.A_REVERSE)
        self.assertEqual((text.args[3], prompt.args[3]), (curses.A_DIM, curses.A_REVERSE))


class SavedChatsRowPromptTests(SavesCase):
    """The restore question of one chat and the name-clash question are asked beside the selected row when it has room."""

    play = test_saves_browser.SavedChatsPageTests.play

    def setUp(self):
        super().setUp()
        self.entry("newest", "manual", [self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two"),
                                        self.chat(C, "fresh", "c", "three")])
        self.row = f"›   ▾ {self.clock('newest')}  manual  3 chats"
        self.chat_row = "›       open       claude  one  ~/a"

    def frames(self, shown, keys, width, height=30, taken=()):
        self.fresh_tmux()
        self.tmux.sessions.update(taken)
        return self.play(shown, [ord("s"), *keys], size=(height, width))[1:]

    def assert_beside_row(self, frame, prompt, width, height=30, row=None):
        row = row or self.row
        line = chosen(frame)
        self.assertEqual(len(line), width - 1)
        self.assertTrue(line.endswith(" " + prompt), line)
        space = width - 1 - len(prompt) - 1
        text = row if len(row) <= space else row[:space - 1] + "…"
        self.assertEqual(line[:-len(prompt)].rstrip(), text)
        self.assertEqual(sum(prompt in line for line in frame.values()), 1)
        self.assertNotIn(height - 2, frame)
        self.assertTrue(frame[height - 1].startswith(KEYS))

    def assert_on_status_line(self, frame, prompt, height=30, row=None):
        self.assertEqual(chosen(frame), row or self.row)
        self.assertEqual(frame[height - 2], prompt)
        self.assertEqual(sum(prompt[:16] in line for line in frame.values()), 1)
        self.assertTrue(frame[height - 1].startswith(KEYS))

    def test_a_wide_page_asks_beside_the_selected_row(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                page, _, on_chat, asked, after = self.frames(shown, [*TO_CHAT, ord("r"), 27], 100)
                self.assertEqual(chosen(page), self.row)
                self.assertEqual(chosen(on_chat), self.chat_row)
                self.assert_beside_row(asked, RESTORE, 100, row=self.chat_row)
                self.assertEqual(after, on_chat)
                self.assertEqual(self.tmux.changes(), [])

    def test_a_name_clash_is_asked_beside_the_row_and_the_result_stays_below(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                _, grid, review, clash, opened = self.frames(shown, [ord("r"), 10, ord("y"), ord("n")], 100, taken={"web"})
                self.assertIn("3 chats ticked", grid.values())
                self.assertEqual(review[1], REVIEW)
                self.assert_beside_row(clash, WEB, 100)
                self.assertEqual(opened[28], "Opened 3 chats")
                self.assertNotIn("Opened", chosen(opened))

    def test_cancelling_a_name_clash_gives_the_row_back_and_says_so_below(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                page, _, _, clash, after = self.frames(shown, [ord("r"), 10, ord("y"), 27], 100, taken={"web"})
                self.assert_beside_row(clash, WEB, 100)
                self.assertEqual(chosen(after), chosen(page))
                self.assertEqual(after[28], "Restore cancelled")
                self.assertEqual(self.tmux.changes(), [])

    def test_the_row_keeps_eight_cells_or_the_prompt_goes_below(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                *_, asked = self.frames(shown, [*TO_CHAT, ord("r")], 40)
                self.assert_beside_row(asked, RESTORE, 40, row=self.chat_row)
                self.assertEqual(chosen(asked)[:9], self.chat_row[:7] + "… ")
                *_, asked = self.frames(shown, [*TO_CHAT, ord("r")], 39)
                self.assert_on_status_line(asked, RESTORE, row=self.chat_row)

    def test_each_prompt_of_a_restore_is_placed_on_its_own(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                for width in (77, 76):
                    *_, asked = self.frames(shown, [*TO_CHAT, ord("r")], width)
                    self.assert_beside_row(asked, RESTORE, width, row=self.chat_row)
                *_, clash = self.frames(shown, [ord("r"), 10, ord("y")], 77, taken={"web"})
                self.assert_beside_row(clash, WEB, 77)
                *_, clash = self.frames(shown, [ord("r"), 10, ord("y")], 76, taken={"web"})
                self.assert_on_status_line(clash, WEB)

    def test_a_narrow_page_cuts_the_prompt_on_the_status_line(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                *_, asked = self.frames(shown, [*TO_CHAT, ord("r")], 30)
                self.assert_on_status_line(asked, RESTORE[:28] + "…", row=self.chat_row[:28] + "…")

    def test_a_page_too_short_to_show_the_row_still_asks(self):
        for shown in PANES:
            with self.subTest(pane=shown.__name__):
                *_, asked = self.frames(shown, [*TO_CHAT, ord("r")], 100, height=4)
                self.assertEqual(asked[2], RESTORE)
                self.assertEqual(sum(RESTORE in line for line in asked.values()), 1)


if __name__ == "__main__":
    unittest.main()

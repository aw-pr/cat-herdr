import curses
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, call

if __package__:
    from . import _isolated_environment
    from . import test_saves_browser
    from .test_als_dashboard import chosen, list_frame
else:
    import _isolated_environment
    import test_saves_browser
    from test_als_dashboard import chosen, list_frame

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.cat_herdr import als_pane as pane


class RowHintTests(unittest.TestCase):
    def test_only_a_prefix_of_whole_hints_fits(self):
        actions = ("↵ open card", "v vim", "← fold run")
        for width in range(119, 146):
            with self.subTest(width=width):
                put = Mock()
                pane.paint_row_hints(put, 2, width, "a" * 110, *actions)
                expected = [call(2, x, text, curses.A_DIM)
                            for x, text in zip((112, 125, 132), actions) if x + len(text) < width]
                self.assertEqual(put.call_args_list, expected)

    def test_wide_names_and_the_window_threshold(self):
        put = Mock()
        for width in (80, 100, 119):
            pane.paint_row_hints(put, 1, width, "山", "r restore")
        pane.paint_row_hints(put, 1, 120, "山" * 55, "r restore")
        put.assert_not_called()
        pane.paint_row_hints(put, 1, 120, "山" * 54, "r restore")
        put.assert_called_once_with(1, 110, "r restore", curses.A_DIM)

    def test_a_question_leaves_no_hints_even_when_it_needs_the_status_line(self):
        put = Mock()
        pane.paint_row_hints(put, 2, 140, "chat", "r restore", "D destination", prompt="?" * 150)
        put.assert_not_called()


    def test_seat_heading_and_finished_run_actions_follow_the_last_field(self):
        seat = dict(key=("seat", "c", "r"), section="seats", card="02-task", role="fixer", name="fix",
                    status="working", target=("/r/sample", "run-1", "sample"))
        heading = dict(key="repo", section="repo_group", name="sample", folder="sample", folded=False, run_count=1)
        run = dict(key="done", section="finished", name="2 cards", status="run_done")
        now = datetime.now(timezone.utc)
        records = {seat["key"]: dict(source="codex"),
                   "done": dict(repo="/r/sample", run_id="run-1", done=2, total=2, figures=(1000, 50),
                                started=now - timedelta(minutes=20), finished=now)}
        pages = dict(agents=[], runs=[], finished=[run], alerts=[], failures=[], runs_tree=True)
        for module in test_saves_browser.PANES:
            for width in (120, 140, 300):
                for index, expected in enumerate(("↵ fold  ← fold  → first run", "1k  ↵ cards",
                                                  "working  ↵ activity  ← fold run")):
                    with self.subTest(module=module.__name__, width=width, index=index):
                        frame = list_frame(module, [heading, run, seat], index, pages, (22, width), "runs", records)
                        line = chosen(frame["lines"])
                        self.assertTrue(line.endswith(expected), line)
                        self.assertNotIn(" " * 80, line)


class NarrowFooterTests(unittest.TestCase):
    def test_reviews_keep_the_choices_and_scroll_keys(self):
        for options, keys in (({}, ["y"]), ({"keys": "Enter, n or l"}, ["Enter", "n", "l"])):
            for total in (3, 40):
                review = dict(title="Restore", prompt="Ready?", lines=["chat"] * total, **options)
                for width in range(24, 90):
                    with self.subTest(options=options, total=total, width=width):
                        screen = Mock()
                        pane.paint_review_page(screen, review, 0, 10, width - 1)
                        footer = screen.addstr.call_args.args[2]
                        for key in keys + (["↑↓"] if total > 10 else []):
                            self.assertIn(key, footer.replace(",", "").split())
                        self.assertNotIn("…", footer)

    def test_short_key_lines_fit_without_losing_navigation(self):
        usage = Mock(refreshing=False)
        usage.detail.return_value = ["line"] * 40
        rows = [dict(name="one", tmux=dict(source="claude", socket="s", session="one"))]
        for width, draw, args, presses, keys in (
            (46, pane.show_settings, (pane.Settings(), dict(agents="tree", runs="tree")), [27], "Esc ↑↓ Space Enter"),
            (30, pane.show_subscription_usage, (usage,), [27], "Esc q ↑↓"),
            (23, pane.choose_agents, (rows,), [27], "Enter Esc b q"),
            (26, pane.choose_agents, (rows,), [ord("a"), 27], "Esc b q"),
        ):
            with self.subTest(width=width):
                screen = Mock()
                screen.getmaxyx.return_value = (20, width)
                screen.getch.side_effect = presses
                draw(screen, *args)
                footer = screen.addstr.call_args.args[2]
                for key in keys.split():
                    self.assertIn(key, footer)
                self.assertNotIn("…", footer)

        screen = Mock()
        screen.getmaxyx.return_value = (1, 14)
        screen.getch.return_value = 27
        pane.choose_agents(screen, rows)
        self.assertIn("Esc b q", screen.addstr.call_args.args[2])

    def test_hook_setup_keeps_scroll_arrows_in_both_dashboards(self):
        for module in test_saves_browser.PANES:
            screen = Mock()
            screen.getmaxyx.return_value = (8, 20)
            screen.getch.side_effect = [ord("s"), 27, 27]
            module.show_help(screen, "agents")
            footer = [call.args[2] for call in screen.addstr.call_args_list if call.args[0] == 7][1]
            self.assertIn("↑↓", footer)
            self.assertLessEqual(pane.cells(footer), 19)


class QuestionTests(test_saves_browser.SavesCase):
    play = test_saves_browser.SavedChatsPageTests.play

    def test_the_restore_question_replaces_the_actions_until_escape(self):
        self.entry("newest", "manual", [self.chat(test_saves_browser.A, "work", "a", "one")])
        for module in test_saves_browser.PANES:
            with self.subTest(module=module.__name__):
                self.fresh_tmux()
                keys = [ord("s"), curses.KEY_DOWN, curses.KEY_DOWN, ord("r"), 27]
                before, asked, after = self.play(module, keys, size=(30, 140))[-3:]
                actions = "  r restore  D destination"
                self.assertTrue(chosen(before).endswith(actions))
                self.assertEqual(chosen(asked).split("Restore 1 chat? y yes · Esc no")[0].rstrip(),
                                 chosen(before)[:-len(actions)])
                self.assertTrue(chosen(asked).endswith("Restore 1 chat? y yes · Esc no"))
                self.assertEqual(chosen(after), chosen(before))

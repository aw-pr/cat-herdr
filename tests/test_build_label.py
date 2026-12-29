import curses
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
    from .test_als_dashboard import painted
else:
    import _isolated_environment
    from test_als_dashboard import painted

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import als_pane as packaged_pane
from src.cat_herdr import build

PANES = (als_pane, packaged_pane)
LABEL = "7.8.9 (93c17b3)"
RUNS_PAGES = dict(agents=[], runs=[], alerts=[], failures=[], finished=[])


def screen_of(width, height=40):
    screen = Mock()
    screen.getmaxyx.return_value = (height, width)
    return screen


def runs_heading(pane, width, label):
    screen = screen_of(width)
    pane.draw(screen, [], 0, {}, "", "No Autometta runs", {}, RUNS_PAGES, "runs", build=label)
    return next(line for line in painted(screen, width).values() if line.startswith("RUNS "))


class BuildLabelCase(unittest.TestCase):
    def setUp(self):
        build.build_label.cache_clear()
        self.addCleanup(build.build_label.cache_clear)


class HeadingTests(BuildLabelCase):
    def test_the_runs_heading_ends_with_the_label_in_dim_text(self):
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                heading = runs_heading(pane, 120, LABEL)
                self.assertEqual(len(heading), 119)
                self.assertTrue(heading.endswith("  " + LABEL), heading)
                self.assertTrue(heading.startswith(runs_heading(pane, 120, "") + "  "), heading)
                screen = screen_of(120)
                pane.draw(screen, [], 0, {}, "", "", {}, RUNS_PAGES, "runs", build=LABEL)
                drawn = next(call for call in screen.addstr.call_args_list if call.args[2] == LABEL)
                self.assertEqual(drawn.args[3], curses.A_DIM)

    def test_the_label_appears_only_from_the_width_that_leaves_two_blank_columns(self):
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                before = runs_heading(pane, 120, "")
                first = len(before) + 2 + len(LABEL) + 1
                self.assertEqual(runs_heading(pane, first, LABEL), before + "  " + LABEL)
                self.assertEqual(runs_heading(pane, first - 1, LABEL), runs_heading(pane, first - 1, ""))


class DashboardReadTests(BuildLabelCase):
    def test_the_label_is_read_once_for_a_dashboard(self):
        for pane in PANES:
            with self.subTest(pane=pane.__name__):
                build.build_label.cache_clear()
                screen = screen_of(120, 200)
                keys = iter([curses.KEY_RESIZE, ord("?"), 27, curses.KEY_RESIZE, 3])
                screen.getch.side_effect = lambda: next(keys)
                # A checkout that moves on answers differently each time it is read.
                reader = Mock(side_effect=[LABEL, "7.8.9 (fffffff)", "7.8.9 (eeeeeee)"])
                with patch.object(build, "label_for", reader), \
                     patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                     patch.object(pane, "terminal_palette", return_value={}), \
                     patch.object(pane, "dashboard_snapshot", return_value=(dict(RUNS_PAGES), {}, "")), \
                     patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                     patch.object(pane, "read_quota", return_value=()):
                    pane.run_dashboard(screen, pane.Settings(autometta=False),
                                       Mock(refresh=Mock(return_value=(0, ""))))
                self.assertEqual(reader.call_count, 1)
                texts = [call.args[2] for call in screen.addstr.call_args_list]
                self.assertGreater(texts.count(LABEL), 1)
                self.assertIn("Cat Herdr " + LABEL, texts)


class HelpTests(BuildLabelCase):
    def test_help_ends_with_the_label_on_every_other_page(self):
        for pane in PANES:
            for page in ("runs", "sessions", "saves", "seat"):
                with self.subTest(pane=pane.__name__, page=page):
                    screen = screen_of(100, 200)
                    screen.getch.return_value = 27
                    with patch.object(build, "label_for", return_value=LABEL):
                        pane.show_help(screen, page)
                    frame = painted(screen, 100)
                    text = [line.strip() for y, line in frame.items() if y < 199 and line.strip()]
                    self.assertEqual(text[-1], "Cat Herdr " + LABEL)
                    self.assertIn("Guide: ", text[-2])


class LabelSourceTests(unittest.TestCase):
    def test_this_checkout_reports_its_own_version(self):
        self.assertRegex(build.label_for(build.__file__), r"^\d+\.\d+\.\d+( \([0-9a-f]{7}\))?$")


if __name__ == "__main__":
    unittest.main()

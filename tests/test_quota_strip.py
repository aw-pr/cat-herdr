import curses
import itertools
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import als_pane as packaged_pane
from src.cat_herdr import quota

NOW = 1_800_000_000.0
HOUR, DAY = 3600, 86400
BLUE, RED, GREEN, ORANGE = 1, 2, 4, 8
PALETTE = {curses.COLOR_BLUE: BLUE, curses.COLOR_RED: RED, curses.COLOR_GREEN: GREEN, "orange": ORANGE}
FILL, DIM, BOLD = curses.A_REVERSE, curses.A_DIM, curses.A_BOLD


def iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reading(*windows, observed=NOW - 60):
    return dict(observed_at=iso(observed), windows=[
        dict(key=key, label=label, resets_at=iso(NOW + left), utilization=used) for key, label, left, used in windows])


class QuotaStrip(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"AI_QUOTA_DIR": str(self.folder)}))

    def write(self, name, data):
        (self.folder / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def header(self, width=None, palette=PALETTE):
        vendors = quota.read_quota(NOW)
        if width is None:
            with patch.object(quota, "MAX_BAR_CELLS", 12):
                return quota.quota_header(vendors, 160, palette, NOW)
        return quota.quota_header(vendors, width, palette, NOW)

    def text(self, width=None):
        spans = self.header(width)
        return None if spans is None else "".join(text for text, _ in spans)

    def test_no_files_shows_nothing(self):
        self.assertEqual(quota.read_quota(NOW), ())
        self.assertIsNone(self.header())

    def test_weekly_window_behind_the_week_fills_the_gap_in_muted_green(self):
        self.write("claude.json", reading(("weekly", "Weekly", DAY + 6 * HOUR, 34)))
        self.assertEqual(self.header(), [
            ("Claude", 0), (" wk", 0), ("▕", 0),
            (" 34%", BLUE | FILL), (" 1d 6h", GREEN | FILL | DIM), ("  ", 0), ("▏", 0)])
        pace = 1 << 26
        self.assertIn((" 1d 6h", pace | FILL), self.header(palette=dict(PALETTE, pace=pace)))

    def test_a_gap_smaller_than_a_cell_still_shows_one_cell(self):
        self.write("codex.json", reading(("primary", "Weekly", 2 * DAY + 2 * HOUR, 65)))
        self.assertEqual(self.header()[3:6], [(" 65% 2d", BLUE | FILL), (" ", GREEN | FILL | DIM), ("2h  ", 0)])
        self.write("codex.json", reading(("primary", "Weekly", 2 * DAY + 8 * HOUR, 70)))
        self.assertEqual(self.header()[3:6], [(" 70% 2d", ORANGE | FILL), (" ", RED | FILL | BOLD), ("8h  ", 0)])
        self.write("codex.json", reading(("primary", "Weekly", 2 * DAY + 8 * HOUR, 67.5)))
        self.assertEqual(self.header()[3:5], [(" 68% 2d ", BLUE | FILL), ("8h  ", 0)])

    def test_a_small_use_early_in_the_week_keeps_its_one_used_cell(self):
        self.write("codex.json", reading(("primary", "Weekly", 6 * DAY + 8 * HOUR, 6)))
        self.assertEqual(self.header()[3:6], [(" ", BLUE | FILL), (" ", GREEN | FILL | DIM), ("6% 6d 8h  ", 0)])

    def test_weekly_window_ahead_of_the_week_fills_the_gap_in_red(self):
        self.write("codex.json", reading(("primary", "Weekly", 6 * DAY, 50)))
        self.assertEqual(self.header(), [
            ("Codex", 0), (" wk", 0), ("▕", 0),
            (" 5", BLUE | FILL), ("0% 6", RED | FILL | BOLD), ("d 0h  ", 0), ("▏", 0)])

    def test_five_hour_window_has_no_pace_and_every_window_gets_a_bar(self):
        self.write("claude.json", reading(("5-hour", "5-hour", 2 * HOUR + 30 * 60, 75),
                                          ("weekly", "Weekly", DAY + 6 * HOUR, 34),
                                          ("weekly-fable", "Weekly (Fable)", DAY + 6 * HOUR, 39)))
        spans = self.header()
        self.assertEqual(spans[:6], [("Claude", 0), (" 5h", 0), ("▕", 0),
                                     (" 75% 2h 3", ORANGE | FILL), ("0m ", 0), ("▏", 0)])
        self.assertEqual(self.text(), "Claude 5h▕ 75% 2h 30m ▏ wk▕ 34% 1d 6h  ▏ Fable▕    39%     ▏")

    def test_colour_thresholds_and_time_left_under_an_hour(self):
        self.write("codex.json", reading(("primary", "5-hour", 45 * 60, 90), ("secondary", "Window", 3 * HOUR, 69.6),
                                         ("other", "Spare", 3 * HOUR, 69.4)))
        spans = self.header()
        self.assertIn(("  90% 45m  ", RED | FILL), spans)
        self.assertEqual(self.text(), "Codex 5h▕  90% 45m   ▏ Window▕ 70% 3h 0m  ▏ Spare▕ 69% 3h 0m  ▏")
        self.assertIn((" 69% 3h ", BLUE | FILL), spans)
        self.assertIn((" 70% 3h ", ORANGE | FILL), spans)

    def test_use_over_the_limit_fills_the_whole_bar(self):
        self.write("claude.json", reading(("5-hour", "5-hour", HOUR, 105)))
        self.assertIn((" 105% 1h 0m ", RED | FILL), self.header())

    def test_stale_reading_is_dimmed_and_marked(self):
        self.write("claude.json", reading(("weekly", "Weekly", DAY + 6 * HOUR, 34), observed=NOW - 16 * 60))
        self.write("codex.json", reading(("primary", "Weekly", 6 * DAY, 50), observed=NOW - 14 * 60))
        spans = self.header()
        split = spans.index(("  ", 0))
        self.assertTrue(all(style & DIM for _, style in spans[:split]))
        self.assertEqual(spans[split - 1], (" (stale)", DIM))
        self.assertEqual(spans[split + 1], ("Codex", 0))
        self.assertNotIn("(stale)", "".join(text for text, _ in spans[split:]))

    def test_unreadable_or_malformed_file_hides_only_that_vendor(self):
        good = reading(("primary", "Weekly", 6 * DAY, 50))
        self.write("codex.json", good)
        for bad in ("", "{", "[]", '{"windows": []}', json.dumps(dict(observed_at=iso(NOW), windows="x")),
                    json.dumps(dict(observed_at="yesterday", windows=good["windows"])),
                    json.dumps(dict(observed_at=iso(NOW), windows=[dict(label="Weekly", resets_at=iso(NOW + DAY))])),
                    json.dumps(dict(observed_at=iso(NOW), windows=[dict(label="Weekly", resets_at=5, utilization=1)])),
                    json.dumps(dict(observed_at=iso(NOW), windows=[dict(label="\x1b[31m", resets_at=iso(NOW + DAY),
                                                                        utilization=1)])),
                    json.dumps(dict(observed_at=iso(NOW), windows=[dict(label="Weekly", resets_at=iso(NOW + DAY),
                                                                        utilization="34")]))):
            with self.subTest(bad=bad[:40]):
                self.write("claude.json", bad)
                self.assertEqual(self.text(), "Codex wk▕ 50% 6d 0h  ▏")
        (self.folder / "claude.json").unlink()
        (self.folder / "claude.json").mkdir()
        self.assertEqual(self.text(), "Codex wk▕ 50% 6d 0h  ▏")

    def test_a_window_past_its_reset_is_left_out(self):
        self.write("claude.json", reading(("5-hour", "5-hour", -60, 80), ("weekly", "Weekly", DAY + 6 * HOUR, 34)))
        self.write("codex.json", reading(("primary", "Weekly", -1, 50)))
        self.assertEqual(self.text(), "Claude wk▕ 34% 1d 6h  ▏")

    def test_narrow_windows_drop_tags_then_all_but_the_fullest_bar(self):
        self.write("claude.json", reading(("weekly", "Weekly", DAY + 6 * HOUR, 34),
                                          ("weekly-fable", "Weekly (Fable)", DAY + 6 * HOUR, 39)))
        self.write("codex.json", reading(("primary", "Weekly", 2 * DAY + 6 * HOUR, 62)))
        self.assertEqual(self.text(80), "Claude wk▕   34% 1d 6h    ▏ Fable▕      39%       ▏  Codex wk▕   62% 2d 6h    ▏")
        self.assertEqual(self.text(60), "Claude ▕ 34% 1d 6h  ▏ ▕ 39% 1d 6h  ▏  Codex ▕ 62% 2d 6h  ▏")
        self.assertEqual(self.text(45), "Claude ▕  39% 1d 6h  ▏  Codex ▕  62% 2d 6h  ▏")
        self.assertEqual(self.text(30), "Codex ▕      62% 2d 6h       ▏")
        self.assertIsNone(self.text(19))

    def test_only_a_visible_matching_weekly_reset_suppresses_fable_countdown(self):
        self.write("claude.json", reading(("weekly", "Weekly", 6 * DAY, 6),
                                          ("weekly-fable", "Weekly (Fable)", 5 * DAY, 10)))
        self.assertIn("10% 5d 0h", self.text(80))
        self.write("claude.json", reading(("weekly-fable", "Weekly (Fable)", 5 * DAY, 10)))
        self.assertIn("10% 5d 0h", self.text(80))

    def test_fractional_weekly_bars_in_both_terminal_palettes(self):
        left = 6 * DAY + 16 * HOUR + 20 * 60
        self.write("claude.json", reading(("weekly", "Weekly", left, 6),
                                          ("weekly-fable", "Weekly (Fable)", left, 10)))
        self.write("codex.json", reading(("primary", "Weekly", 5 * DAY + 14 * HOUR + 20 * 60, 10)))
        for pane in (als_pane, packaged_pane):
            pairs = {}
            with patch.object(curses, "has_colors", return_value=True), patch.object(curses, "use_default_colors"), \
                 patch.object(curses, "COLORS", 256, create=True), patch.object(curses, "COLOR_PAIRS", 256, create=True), \
                 patch.object(curses, "init_pair", side_effect=lambda n, fg, bg: pairs.update({n: (fg, bg)})), \
                 patch.object(curses, "color_pair", side_effect=lambda n: n):
                palette = pane.terminal_palette()
            spans = self.header(80, palette)
            blocks = [(part, pairs[style]) for part, style in spans if style in pairs and part in "▏▎▍▌▋▊▉"]
            self.assertEqual(blocks, [("▊", (25, 88)), ("▊", (25, 88)), ("▋", (88, 235)),
                                      ("▋", (25, 65))])
            self.assertIn((" ", palette[231, 65]), spans)
            self.assertIn(("10% 5d 14h   ", palette[231, 235]), spans)
            wide = self.header(159, palette)
            self.assertEqual(sum(len(t) for t, _ in wide), 139)
            labels = "".join(t for t, _ in wide)
            self.assertEqual(labels.count("6d 16h"), 1)
            self.assertIn("10% 5d 14h", labels)
            self.assertTrue(any(pairs.get(style) == (231, 235) and "6% 6d 16h" in t for t, style in wide))
            for width in range(1, 165):
                spans = self.header(width, palette) or []
                self.assertLessEqual(sum(len(t) for t, _ in spans), width)

    def test_stale_quota_dims_labels_without_blending_fractional_pace_colours(self):
        palette = {(231, 235): 1, (231, 25): 2, (25, 88): 3, (231, 88): 4, (88, 235): 5}
        window = quota.QuotaWindow("Fable", 28, NOW + 5 * DAY + 6 * HOUR + 40 * 60, True)
        spans = quota.bar_spans(window, palette, NOW, dim=DIM, cells=36, countdown=False)
        self.assertIn(("▉", palette[25, 88]), spans)
        self.assertIn(("▏", palette[88, 235]), spans)
        self.assertTrue(next(style for part, style in spans if "28%" in part) & DIM)

    def test_digit_at_pace_boundary_survives_with_a_visible_gap(self):
        palette = {(231, bg): bg for bg in (25, 65, 235)}
        spans = quota.coloured_bar(" 25% 2d 2h  ", .25, .28, 25, palette)
        self.assertEqual(spans, [(" 2", 25), ("5", 65), ("% 2d 2h  ", 235)])

    def test_colour_pair_shortage_uses_basic_bars(self):
        with patch.object(curses, "COLORS", 256, create=True), patch.object(curses, "COLOR_PAIRS", 16, create=True):
            self.assertEqual(quota.quota_palette(12), {})

    def test_folder_follows_the_state_home_unless_overridden(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": "/somewhere/state"}):
            self.assertEqual(quota.quota_dir(), self.folder)
            del os.environ["AI_QUOTA_DIR"]
            self.assertEqual(quota.quota_dir(), Path("/somewhere/state/ai-quota"))
            del os.environ["XDG_STATE_HOME"]
            self.assertEqual(quota.quota_dir(), Path.home() / ".local" / "state" / "ai-quota")

    def test_reading_never_writes(self):
        self.write("claude.json", reading(("weekly", "Weekly", DAY, 10)))
        before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.folder.iterdir()}
        self.header()
        self.assertEqual({path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.folder.iterdir()},
                         before)


class QuotaStripOnTheDashboard(unittest.TestCase):
    def top_row(self, pane, files, settings=None):
        with tempfile.TemporaryDirectory() as folder:
            for name, data in files.items():
                (Path(folder) / name).write_text(json.dumps(data))
            screen = Mock()
            screen.getmaxyx.return_value = (18, 100)
            screen.getch.side_effect = [ord("q")]
            pages = dict(agents=[], runs=[], alerts=[], failures=[])
            with patch.dict(os.environ, {"AI_QUOTA_DIR": folder}), \
                 patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
                 patch.object(pane.curses, "has_colors", return_value=False), \
                 patch.object(pane, "dashboard_snapshot", return_value=(pages, {}, "")), \
                 patch.object(pane, "tmux_sessions", return_value=({}, set())), \
                 patch.object(pane.time, "monotonic", side_effect=itertools.count(step=3)):
                pane.run(screen, settings or pane.Settings(autometta=False))
            return "".join(call.args[2] for call in screen.addstr.call_args_list if call.args[0] == 0)

    def test_both_modules_paint_the_strip_on_the_top_row_only_when_a_file_is_there(self):
        import time
        files = {"codex.json": reading(("primary", "Weekly", 6 * DAY, 50), observed=time.time())}
        files["codex.json"]["windows"][0]["resets_at"] = iso(time.time() + 6 * DAY + 60)
        for pane in (als_pane, packaged_pane):
            with self.subTest(pane=pane.__name__):
                self.assertEqual(self.top_row(pane, files), "Codex wk▕" + "50% 6d 0h".center(36) + "▏")
                self.assertNotIn("▕", self.top_row(pane, {}))
                self.assertTrue(self.top_row(pane, {}).startswith("AGENTS"))


if __name__ == "__main__":
    unittest.main()

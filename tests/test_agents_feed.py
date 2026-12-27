import curses
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment  # noqa: F401
    from .test_background_refresh import Dashboard, shows
else:
    import _isolated_environment  # noqa: F401
    from test_background_refresh import Dashboard, shows

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import als_pane
from src.cat_herdr import als_pane as packaged_pane

PANES = (als_pane, packaged_pane)
PALETTE = {curses.COLOR_GREEN: 1 << 20, curses.COLOR_RED: 1 << 21, "orange": 1 << 22}
NOON = time.mktime((2026, 12, 20, 12, 0, 0, 0, 0, -1))


def step(key, text, second=0, kind="text"):
    return dict(key=key, at=NOON + second, kind=kind, text=text)


def chat(key, status="working", attached=None, **extra):
    row = dict(key=key, name=key, status=status, tmux=dict(session=key, pane="%" + key), **extra)
    if attached is not None:
        row["preview"] = dict(attached=attached, windows={})
    return row


class Screen:
    """A window that keeps every cell and the style each was painted with."""

    def __init__(self, height=34, width=80):
        self.height, self.width = height, width
        self.cells = {}

    def getmaxyx(self):
        return self.height, self.width

    def erase(self):
        self.cells = {}

    def addstr(self, y, x, text, style=0):
        for offset, char in enumerate(text):
            self.cells[y, x + offset] = (char, style)

    def line(self, y):
        return "".join(self.cells.get((y, x), (" ", 0))[0] for x in range(self.width)).rstrip()

    def lines(self):
        return [self.line(y) for y in range(self.height)]

    def text(self):
        return "\n".join(self.lines())

    def style_at(self, needle):
        for y in range(self.height):
            x = self.line(y).find(needle)
            if x >= 0:
                return self.cells[y, x][1]
        raise AssertionError(f"{needle!r} not painted")

    def row_of(self, needle):
        return next(y for y in range(self.height) if needle in self.line(y))

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def paint(pane, rows, activity, *, height=34, width=80, selected=0, palette=None, listed=None, **options):
    screen = Screen(height, width)
    pages = dict(agents=rows if listed is None else listed, runs=[], alerts=[], failures=[], **options.pop("pages", {}))
    with patch.object(pane, "paint_window", return_value={}), patch.object(pane, "card_viewer", return_value=None):
        hits, _, _ = pane.draw(screen, rows, selected, {}, "", "", palette or {}, pages, "agents", {},
                               autometta_available=False, activity=activity, **options)
    return screen, hits


def feed(pane, events, mode="feed"):
    activity = pane.ActivityFeed()
    activity.take(events)
    activity.mode = mode
    return activity


class FeedStateTests(unittest.TestCase):
    def test_a_pause_holds_its_steps_while_snapshots_append_and_resume_returns_to_the_tail(self):
        activity = packaged_pane.ActivityFeed()
        activity.take([step("a", "one")])
        activity.toggle_pause()
        activity.take([step("a", "one"), step("a", "two", 1)])
        activity.take(None)
        shown, back = activity.window({"a"}, 5)
        self.assertEqual(([event["text"] for event in shown["a"]], back), (["one"], 0))
        self.assertTrue(activity.paused)
        activity.toggle_pause()
        self.assertEqual([event["text"] for event in activity.window({"a"}, 5)[0]["a"]], ["one", "two"])
        self.assertFalse(activity.paused)

    def test_scrolling_back_pauses_and_both_directions_clamp(self):
        activity = packaged_pane.ActivityFeed()
        activity.take([step("a", f"s{n}", n) for n in range(6)])
        activity.window({"a"}, 4)
        activity.scroll(-1)
        self.assertFalse(activity.paused, "newer at the tail does nothing")
        activity.scroll(1)
        self.assertTrue(activity.paused)
        self.assertEqual([event["text"] for event in activity.window({"a"}, 4)[0]["a"]], ["s2", "s3", "s4"])
        for _ in range(10):
            activity.scroll(1)
        shown, back = activity.window({"a"}, 4)
        self.assertEqual(([event["text"] for event in shown["a"]], back), (["s0", "s1", "s2"], 3))
        for _ in range(10):
            activity.scroll(-1)
        shown, back = activity.window({"a"}, 4)
        self.assertEqual(([event["text"] for event in shown["a"]], back), (["s3", "s4", "s5"], 0))
        self.assertTrue(activity.paused, "only P resumes")

    def test_a_hidden_chat_leaves_a_paused_feed_at_once_and_the_scroll_stays_in_range(self):
        activity = packaged_pane.ActivityFeed()
        activity.take([step("a" if n % 2 else "b", f"s{n}", n) for n in range(8)])
        activity.window({"a", "b"}, 2)
        for _ in range(5):
            activity.scroll(1)
        self.assertEqual(activity.window({"a", "b"}, 2)[1], 5)
        shown, back = activity.window({"a"}, 3)
        self.assertEqual(([event["text"] for event in shown["a"]], back), (["s1", "s3"], 2))
        self.assertEqual(activity.window({"a"}, 3), activity.window({"a"}, 3), "stable for the same chats")

    def test_v_cycles_selected_feed_inline_off_and_the_tree_shows_the_feed_for_inline(self):
        activity = packaged_pane.ActivityFeed()
        self.assertEqual((activity.mode, activity.view(True), activity.wanted), ("selected", "selected", True))
        self.assertEqual([activity.cycle() and activity.mode for _ in range(4)], ["feed", "inline", "off", "selected"])
        activity.mode = "inline"
        self.assertEqual((activity.view(True), activity.view(False), activity.mode), ("feed", "inline", "inline"))
        activity.mode = "off"
        self.assertEqual(activity.view(True), "off")

    def test_inline_gives_each_chat_one_step_before_a_second_and_keeps_the_oldest_first(self):
        events = [step(key, f"{key}{n}", n) for n in range(4) for key in "abc"]
        self.assertEqual({key: [e["text"] for e in shown]
                          for key, shown in packaged_pane.inline_steps(events, ["a", "b", "c"], 4).items()},
                         dict(a=["a2", "a3"], b=["b3"], c=["c3"]))
        self.assertEqual(packaged_pane.inline_steps(events, ["a", "b"], 0), {})
        self.assertEqual(packaged_pane.inline_steps(events, ["a", "z"], 9).keys(), {"a"})


class FeedLineTests(unittest.TestCase):
    def cells(self, parts):
        return max(x + packaged_pane.cells(text) for x, text, _ in parts)

    def test_lines_fit_their_cells_with_wide_characters_and_drop_the_time_when_narrow(self):
        event = step("a", "日本語のメッセージ " * 8, kind="text")
        for room in range(1, 120):
            parts = packaged_pane.feed_line(event, "チャット名前長い", 16, room)
            with self.subTest(room=room):
                self.assertLessEqual(self.cells(parts), room)
                self.assertEqual(any(part == "time" for _, _, part in parts), room >= 32)
                self.assertTrue(any(part == "summary" and len(text) for _, text, part in parts))

    def test_the_label_gives_way_before_the_message(self):
        clock = packaged_pane.activity_clock(NOON)
        self.assertEqual(clock, "12:00:00")
        parts = packaged_pane.feed_line(step("a", "Ready"), "alpha", 5, 80)
        self.assertEqual(parts, [(0, "alpha", "label"), (7, clock, "time"), (16, "Ready", "summary")])
        narrow = packaged_pane.feed_line(step("a", "a long reply that keeps going"), "a-very-long-chat", 16, 20)
        label = next(text for _, text, part in narrow if part == "label")
        summary = next(text for _, text, part in narrow if part == "summary")
        self.assertLess(packaged_pane.cells(label), packaged_pane.cells(summary))


class FeedPaintTests(unittest.TestCase):
    def test_each_chat_has_one_name_latest_text_time_and_three_messages(self):
        rows = [chat("alpha"), chat("beta", status="idle")]
        events = [step("alpha", "Old"), step("alpha", "First", 1), step("beta", "Other", 2),
                  step("alpha", "Second", 3), step("alpha", "Third", 4),
                  step("alpha", "exec_command", 5, "tool"), step("beta", "Done", 6, "done")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                activity = feed(pane, events)
                screen, _ = paint(pane, rows, activity)
                heading = screen.row_of("Activity")
                self.assertLess(screen.row_of("No recent activity"), heading)
                self.assertTrue(screen.line(heading).startswith("─ Activity ─"))
                lines = [line for line in screen.lines()[heading + 1:] if line]
                self.assertEqual(lines, ["› alpha  12:00:04 ● working  ↵ jump  n:new pane",
                                         "├─ First", "├─ Second", "└─ Third", "  beta  12:00:02 Other"])
                self.assertTrue(activity.shown and activity.ready)

    def test_latest_prompt_pins_two_replies_and_starts_a_fresh_turn(self):
        events = [step("a", "Previous"), step("a", "Build it", 1, "prompt"),
                  step("a", "First", 2), step("a", "Second", 3), step("a", "Third", 4)]
        for pane in PANES:
            activity = feed(pane, events)
            screen, _ = paint(pane, [chat("a")], activity)
            lines = screen.lines()
            start = screen.row_of("Build it")
            self.assertEqual(lines[start:start + 3], ["├─ Build it", "├─ Second", "└─ Third"])
            self.assertEqual([e["text"] for e in activity.window(["a"], 3)[0]["a"]], ["Build it", "Third"])
            activity.toggle_pause()
            activity.take(events + [step("a", "Now what?", 5, "prompt")])
            self.assertEqual(activity.window(["a"], 4)[0]["a"][-1]["text"], "Third")
            activity.toggle_pause()
            screen, _ = paint(pane, [chat("a")], activity)
            self.assertIn("12:00:05 ● working", screen.text())
            self.assertIn("└─ Now what?", screen.text())
            self.assertIn("├─ Third", screen.text())
            activity.scroll(1)
            self.assertEqual(activity.window(["a"], 4)[0]["a"][-1]["text"], "Third")

    def test_new_prompt_rises_then_stays_above_the_latest_two_replies(self):
        before = [step("a", "Old", 0, "prompt"), step("a", "A", 1), step("a", "B", 2)]
        updates = [step("a", "New", 3, "prompt"), step("a", "C", 4), step("a", "D", 5), step("a", "E", 6)]
        for pane in PANES:
            activity = feed(pane, before)
            for n, expected in enumerate((["A", "B", "New"], ["B", "New", "C"],
                                          ["New", "C", "D"], ["New", "D", "E"]), 1):
                activity.take(before + updates[:n])
                screen, _ = paint(pane, [chat("a")], activity)
                start = screen.row_of("─ Activity") + 2
                self.assertEqual([line[3:] for line in screen.lines()[start:start + 3]], expected)
            activity.take(before + updates[:1] + [step("a", "Correction", 4, "prompt")])
            self.assertEqual([e["text"] for e in activity.window(["a"], 4)[0]["a"]], ["A", "B", "Correction"])

    def test_prompt_label_and_body_share_colour_without_tinting_replies(self):
        for pane in PANES:
            for replies in ([], [step("a", "Answer", 1)]):
                activity = feed(pane, [step("a", "Question", kind="prompt"), *replies])
                for palette, expected in (({curses.COLOR_CYAN: 123}, 123), ({}, curses.A_BOLD)):
                    screen, _ = paint(pane, [chat("a")], activity, palette=palette)
                    self.assertEqual(screen.style_at("Question"), expected)
                    if replies:
                        self.assertEqual(screen.style_at("Answer"), 0)

    def test_live_status_tracks_agents_between_messages_and_hides_on_pause(self):
        rows = [chat("alpha")]
        activity = feed(packaged_pane, [step("alpha", "Reply")])

        def line(width=80, stale=False):
            screen, _ = paint(packaged_pane, rows, activity, width=width, pages=dict(stale_panes=stale))
            return screen.line(screen.row_of("Reply"))

        self.assertIn("12:00:00 ● working Reply", line())
        self.assertIn("12:00:00 ● Reply", line(40))
        self.assertIn("12:00:00 Reply", line(stale=True))
        activity.toggle_pause()
        self.assertIn("12:00:00 Reply", line())
        activity.toggle_pause()
        rows[0]["status"] = "compacting"
        self.assertIn("12:00:00 ≈ compact Reply", line())
        rows[0]["status"] = "idle"
        self.assertIn("12:00:00 Reply", line())

    def test_cramped_feed_keeps_latest_text_without_orphan_headings(self):
        chats = [chat("quiet"), chat("busy")]
        events = [step("quiet", "Earlier")] + [step("busy", f"Note{n}", n) for n in range(1, 12)]
        activity = feed(packaged_pane, events)
        for budget in range(1, 8):
            groups, _ = activity.window(["quiet", "busy"], budget, "busy")
            used = sum(len(messages) + (len(messages) > 1) for messages in groups.values())
            self.assertLessEqual(used, budget)
            self.assertEqual(groups["busy"][-1]["text"], "Note11")
            self.assertLessEqual(len(groups["busy"]), 3)
        for width in (12, 32, 40, 80):
            put = Mock()
            packaged_pane.paint_feed(put, 5, 11, width, activity, chats, {})
            for call in put.call_args_list:
                y, x, part = call.args[:3]
                self.assertTrue(5 <= y < 11)
                self.assertLessEqual(x + packaged_pane.cells(part), width)

    def test_live_selection_reveals_an_older_chat_and_pause_keeps_the_window(self):
        events = [step(key, f"{key}{n}", n) for key in ("old", "recent", "new") for n in range(3)]
        activity = feed(packaged_pane, events)
        members = ["old", "recent", "new"]
        shown, _ = activity.window(members, 8, "old")
        self.assertEqual(list(shown), ["old", "recent"])
        self.assertEqual([e["text"] for e in shown["old"]], ["old0", "old1", "old2"])
        activity.toggle_pause()
        self.assertEqual(activity.window(members, 8, "new")[0], shown)
        activity.toggle_pause()
        self.assertEqual(list(activity.window(members, 8, "new")[0]), ["recent", "new"])
        self.assertEqual(list(activity.window(members, 8, "recent")[0]), ["recent", "new"])

    def test_messages_do_not_reorder_agents_and_pause_freezes_the_order(self):
        activity = feed(packaged_pane, [step("b", "B"), step("a", "A", 1), step("c", "C", 2)])
        order = ["a", "b", "c"]
        self.assertEqual(list(activity.window(order, 12)[0]), order)
        activity.take(activity.events + [step("a", "Latest", 3)])
        self.assertEqual(list(activity.window(order, 12)[0]), order)
        activity.toggle_pause()
        self.assertEqual(list(activity.window(order[::-1], 12)[0]), order)
        activity.toggle_pause()
        self.assertEqual(list(activity.window(order[::-1], 12)[0]), order[::-1])

    def test_tree_order_and_folded_groups_control_the_feed(self):
        chats = [dict(chat(k), section="agents") for k in ("a", "b", "c")]
        heading = dict(key="repo", name="repo", section="repo_group", folded=False, chat_count=2, folder="/repo")
        rows = [heading, chats[1], chats[0], dict(heading, key="other", folded=True, chat_count=1)]
        events = [step(k, "Message-" + k) for k in "abc"]
        for pane in PANES:
            screen, _ = paint(pane, rows, feed(pane, events), selected=1, listed=chats,
                              pages=dict(agent_rows=rows, repo_toggle=True))
            self.assertLess(screen.row_of("Message-b"), screen.row_of("Message-a"))
            self.assertNotIn("Message-c", screen.text())

    def test_single_line_focus_uses_identity_and_only_offers_available_actions(self):
        rows = [dict(chat(key), name="same") for key in ("first", "second")]
        rows[1]["preview"] = dict(attached="1", windows={"%1": ("%1", 0, 0, 80, 24)})
        events = [step("first", "Earlier"), step("second", "Selected", 1)]
        for pane in PANES:
            for split, expected in ((False, "↵ jump  n:new pane"), (True, "↵ split  n popup")):
                screen, _ = paint(pane, rows, feed(pane, events), selected=1, pages=dict(split_agents=split))
                y = screen.row_of("Selected")
                self.assertIn(f"› same  12:00:01 ● working Selected  {expected}  → chat detail", screen.line(y))
                self.assertTrue(screen.cells[y, 2][1] & curses.A_REVERSE)
                self.assertEqual(screen.line(screen.row_of("Earlier")), "  same  12:00:00 ● working Earlier")
            loose = dict(key="second", name="loose", status="idle")
            screen, _ = paint(pane, [loose], feed(pane, events))
            self.assertEqual(screen.line(screen.row_of("Selected")), "› loose  12:00:01 Selected")

    def test_selection_never_moves_or_clips_activity_messages(self):
        rows = [chat("alpha"), chat("beta"), chat("gamma")]
        events = [step("alpha", "First " + "x" * 170), step("alpha", "Second", 1),
                  step("beta", "Short", 2), step("gamma", "Long " + "y" * 170, 3)]
        for pane in PANES:
            for width in (34, 80, 159):
                frames = []
                for selected in range(len(rows)):
                    screen, _ = paint(pane, rows, feed(pane, events), width=width, selected=selected)
                    top = screen.row_of("─ Activity")
                    lines = screen.lines()[top + 1:]
                    self.assertEqual([line.split()[1] for line in lines if line.startswith("› ")],
                                     [rows[selected]["name"]])
                    self.assertTrue(lines[1].startswith("├─ First"))
                    self.assertTrue(lines[2].startswith("└─ Second"))
                    self.assertIn("Long ", lines[5])
                    frames.append((lines[1], lines[2], lines[4].index("Short"), lines[5][1:]))
                self.assertEqual(len(set(frames)), 1)

    def test_no_steps_shows_a_placeholder_without_a_timestamp(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for events in ([], [step("gone", "Hidden")], [step("alpha", "exec", kind="tool")]):
                    activity = feed(pane, events)
                    screen, _ = paint(pane, [chat("alpha")], activity)
                    self.assertIn("Waiting for first message…", screen.text())
                    self.assertNotIn("12:00:", screen.text())
                    self.assertTrue(activity.shown)
                    self.assertTrue(activity.ready)

    def test_lone_reply_takes_one_row_until_a_prompt_arrives(self):
        rows = [chat("alpha", status="idle"), chat("beta")]
        events = [step("alpha", "No response requested."), step("beta", "Next chat", 1)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                activity = feed(pane, events)
                screen, _ = paint(pane, rows, activity)
                first = screen.row_of("─ Activity") + 1
                self.assertIn("No response requested.", screen.line(first))
                self.assertEqual(screen.row_of("Next chat"), first + 1)
                self.assertEqual(list(activity.window(["alpha", "beta"], 2, "beta")[0]), ["alpha", "beta"])
                activity.take(events + [step("alpha", "Continue", 2, "prompt")])
                screen, _ = paint(pane, rows, activity)
                self.assertIn("Continue", screen.line(first + 3))
                self.assertEqual(screen.row_of("Next chat"), first + 4)

    def test_empty_chat_expands_once_then_keeps_following_chat_fixed(self):
        rows = [chat("alpha", status="idle"), chat("beta")]
        updates = [step("alpha", "Question", kind="prompt"), step("alpha", "First", 1),
                   step("alpha", "Second", 2), step("alpha", "Third", 3), step("alpha", "Again", 4, "prompt")]
        for pane in PANES:
            activity = feed(pane, [])
            positions = set()
            for count in range(len(updates) + 1):
                activity.take(updates[:count] + [step("beta", "Next chat", 5)])
                screen, _ = paint(pane, rows, activity, selected=count % 2)
                first = screen.row_of("─ Activity") + 1
                if not count:
                    self.assertIn("Waiting for first prompt…", screen.line(first + 1))
                    self.assertEqual(screen.row_of("Next chat"), first + 2)
                    self.assertEqual(list(activity.window(["alpha", "beta"], 6, "beta")[0]), ["alpha", "beta"])
                    continue
                positions.add(screen.row_of("Next chat"))
                self.assertEqual(screen.row_of("Next chat"), first + 4)
                expected = [
                    ["", "", "└─ Question"],
                    ["", "├─ Question", "└─ First"],
                    ["├─ Question", "├─ First", "└─ Second"],
                    ["├─ Question", "├─ Second", "└─ Third"],
                    ["├─ Second", "├─ Third", "└─ Again"],
                ]
                self.assertEqual(screen.lines()[first + 1:first + 4], expected[count - 1])
            self.assertEqual(len(positions), 1)

    def test_chats_scrolled_out_of_the_list_still_feed_and_hidden_ones_do_not(self):
        rows = [chat(f"c{n:02}", status="idle") for n in range(30)]
        rows[0]["preview"] = dict(attached="1", windows={"%0": ("%0", 0, 0, 80, 24)})
        listed = rows[:29]
        events = [step("c28", "Offscreen"), step("c29", "Hidden", 1)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                activity = feed(pane, events)
                screen, hits = paint(pane, listed, activity, selected=5, preview_open=True, listed=listed)
                text = screen.text()
                self.assertNotIn(28, hits.values(), "the chat is out of view")
                self.assertIn("Waiting for first prompt", text)
                self.assertIn("Offscreen", [event["text"] for event in activity.listed({r["key"] for r in listed})])
                screen, _ = paint(pane, listed, activity, selected=28, listed=listed, height=44)
                self.assertIn("Offscreen", screen.text())
                self.assertNotIn("Hidden", screen.text())
                self.assertNotIn("Hidden", text)

    def test_labels_keep_row_colours_and_automatic_events_are_hidden(self):
        rows = [chat("green", attached="1"), chat("orange", attached="0"), chat("plain")]
        events = [step("orange", "Hello"), step("plain", "Hi"), step("green", "Reply"),
                  step("orange", "Bash", 1, "tool"), step("plain", "Done", 2, "done"), step("green", "Error", 3, "error")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                screen, _ = paint(pane, rows, feed(pane, events), palette=PALETTE)
                feed_top = screen.row_of("Activity")

                def style(needle):
                    y = next(y for y in range(feed_top, screen.height) if needle in screen.line(y))
                    return screen.cells[y, screen.line(y).index(needle)][1]
                self.assertEqual(style("green "), PALETTE[curses.COLOR_GREEN] | curses.A_BOLD | curses.A_REVERSE)
                self.assertEqual(style("orange "), PALETTE["orange"])
                self.assertEqual(style("plain "), 0)
                self.assertEqual(style("Reply"), 0)
                for marker in ("Bash", "Done", "Error"):
                    self.assertNotIn(marker, screen.text())
                self.assertEqual(style("12:00:00"), curses.A_DIM)

    def test_an_open_preview_and_a_halt_detail_take_precedence(self):
        rows = [chat("alpha")]
        rows[0]["preview"] = dict(attached="1", windows={"%0": ("%0", 0, 0, 80, 24)})
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for mode in ("feed", "inline"):
                    activity = feed(pane, [step("alpha", "Hidden")], mode)
                    screen, _ = paint(pane, rows, activity, preview_open=True)
                    self.assertNotIn("Hidden", screen.text())
                    self.assertFalse(activity.ready or activity.shown)

    def test_a_short_pane_drops_the_feed_before_rows_or_keys(self):
        rows = [chat(f"c{n}") for n in range(6)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for height in range(8, 16):
                    plain, plain_hits = paint(pane, rows, feed(pane, [], "off"), height=height)
                    screen, hits = paint(pane, rows, feed(pane, [step("c0", "Note")]), height=height)
                    self.assertEqual(hits, plain_hits)
                    footer = plain.line(plain.row_of("? Help"))
                    self.assertIn("c:chat", footer)
                    self.assertEqual(screen.line(screen.row_of("? Help")), footer)
                for height in range(1, 8):
                    for width in (1, 5, 20, 80):
                        for mode in ("feed", "inline"):
                            screen, _ = paint(pane, rows[:1], feed(pane, [step("c0", "Note")], mode),
                                              height=height, width=width)
                            self.assertNotIn("Note", screen.text(), (height, width, mode))

    def test_usage_and_model_changes_keep_the_feed_at_the_same_height(self):
        from src.cat_herdr.usage import Usage
        rows = [chat("one"), chat("two"), chat("three")]
        events = [step(row["key"], "Update") for row in rows]
        records = {key: dict(source=source, branch="dev", last_activity="2026-12-20T00:00:00Z")
                   for key, source in (("one", "cc"), ("two", "codex"), ("three", "cc"))}
        cases = [(Usage(1328379, None, 52246), "Opus 5.5 M"),
                 (Usage(63253871, 57, 565514), "GPT-6.3 Astra M"), (Usage(), "")]
        for pane in PANES:
            for width in (40, 80, 159):
                positions = []
                for i, (usage, model) in enumerate(cases):
                    screen = Screen(30, width)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    with patch.object(pane, "session_usage", return_value=usage), \
                         patch.object(packaged_pane, "session_model", return_value=model):
                        pane.draw(screen, rows, i, records, "", "", {}, pages, "agents", activity=feed(pane, events))
                    divider = screen.lines().index("─" * width)
                    positions.append(screen.row_of("─ Activity"))
                    self.assertEqual(positions[-1], divider + 3)
                    line = screen.line(divider + 1)
                    self.assertTrue(line.startswith("Codex" if i == 1 else "Claude"))
                    if width == 159 and model:
                        for part in (model, usage.detail(), f"{usage.uncached:,} uncached tok", "dev"):
                            self.assertIn(part, line)
                self.assertEqual(len(set(positions)), 1)

    def test_a_saved_child_with_a_long_turn_does_not_move_the_feed(self):
        rows = [chat("parent"), dict(key="child", name="long" * 30, status="idle", depth=1)]
        events = [step("parent", "First"), step("child", "Last")]
        records = {"parent": dict(source="cc"), "child": dict(source="cc", harness_session_id="child")}
        pages = dict(agents=rows, runs=[], alerts=[], failures=[])
        for pane in PANES:
            positions = []
            for selected in (0, 1, 0):
                screen = Screen(30, 80)
                with patch.object(pane, "last_turn", return_value=("Question " * 80, "Answer " * 80)):
                    pane.draw(screen, rows, selected, records, "", "", {}, pages, "agents",
                              activity=feed(pane, events))
                positions.append(screen.row_of("─ Activity"))
                if selected == 1:
                    self.assertIn("You: Question", screen.text())
                    self.assertIn("Claude: Answer", screen.text())
            self.assertEqual(len(set(positions)), 1)

    def test_the_selected_chat_keeps_its_detail_above_a_long_feed(self):
        rows = [chat("alpha")]
        events = [step("alpha", f"Step {n}", n) for n in range(60)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                screen, _ = paint(pane, rows, feed(pane, events), height=20)
                lines = screen.lines()
                self.assertIn("No recent activity", screen.text())
                self.assertIn("└─ Step 59", lines)
                self.assertNotIn("Step 0 ", screen.text())

    def test_the_tree_shows_the_feed_in_place_of_inline_steps(self):
        rows = [dict(key="repo", name="repo", section="repo_group", folded=False, chat_count=1, folder="/repo"),
                dict(chat("alpha"), depth=0, section="agents")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                activity = feed(pane, [step("alpha", "TreeNote")], "inline")
                screen, _ = paint(pane, rows, activity, selected=1, listed=rows[1:],
                                  pages=dict(agent_rows=rows, repo_toggle=True))
                self.assertIn("Activity", screen.text())
                self.assertLess(screen.row_of("No recent activity"), screen.row_of("TreeNote"))
                self.assertEqual(activity.mode, "inline")


class InlinePaintTests(unittest.TestCase):
    def test_inline_steps_sit_under_working_chats_and_are_never_selection_targets(self):
        rows = [chat("alpha"), chat("idle", status="idle"), chat("beta")]
        events = [step("alpha", "A0"), step("alpha", "A1"), step("alpha", "A2", 1), step("alpha", "A3", 2),
                  step("idle", "I1", 3), step("beta", "B1", 4), step("alpha", "exec_command", 5, "tool")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                off, off_hits = paint(pane, rows, feed(pane, events, "off"))
                screen, hits = paint(pane, rows, feed(pane, events, "inline"))
                lines = screen.lines()
                alpha = screen.row_of(" alpha")
                self.assertEqual([line.strip() for line in lines[alpha + 1:alpha + 3]], ["├ A1", "├ A2"])
                self.assertEqual(lines[alpha + 3].split(), ["└", "A3", "12:00:02"])
                self.assertIn(" idle", lines[alpha + 4])
                self.assertIn(" beta", lines[alpha + 5])
                self.assertIn("B1", lines[alpha + 6])
                for hidden in ("A0", "I1", "exec_command"):
                    self.assertNotIn(hidden, screen.text())
                self.assertNotIn("Activity", screen.text().replace("V:activity", ""))
                self.assertEqual(sorted(hits.values()), sorted(off_hits.values()))
                self.assertEqual({hits[y] for y in (alpha, alpha + 4, alpha + 5)}, {0, 1, 2})
                for y in (alpha + 1, alpha + 2, alpha + 3, alpha + 6):
                    self.assertNotIn(y, hits)
                self.assertEqual(lines[alpha + 2].index("├ "), 2)
                self.assertNotIn("A2", off.text())

    def test_a_tight_list_shrinks_inline_steps_evenly_then_drops_them(self):
        rows = [chat(f"c{n}") for n in range(4)]
        events = [step(f"c{n}", f"N{n}-{k}", k) for k in range(2) for n in range(4)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                counts = []
                for height in (40, 16, 13, 11):
                    plain, plain_hits = paint(pane, rows, None, height=height)
                    screen, hits = paint(pane, rows, feed(pane, events, "inline"), height=height)
                    shown = sum(f"N{n}-" in line for line in screen.lines() for n in range(4))
                    counts.append(shown)
                    self.assertEqual(sorted(hits.values()), sorted(plain_hits.values()))
                    self.assertIn("? Help", screen.text())
                self.assertEqual(counts[0], 8)
                self.assertEqual(counts, sorted(counts, reverse=True))
                self.assertEqual(counts[-1], 0)


    def test_inline_steps_give_way_before_a_selected_card_or_run_loses_detail(self):
        chats = [chat(f"c{n}") for n in range(8)]
        events = [step(f"c{n}", f"N{n}-{k}", k) for k in range(2) for n in range(8)]
        run = dict(key="run", name="demo · 02", status="worker", section="runs")
        card = dict(key=("card", "a"), id="02-demo", state="completed", total=4242424, percent=None, attempts=1,
                    worker="Claude Opus 5.5", verifier="GPT-6.1 Sol", objective="Keep this objective in view.",
                    section="cards", target=("/r", "run-x", "demo · 02"), name="02-demo")
        records = {"run": dict(repo="/nonexistent", run_id="run-x", stage="02-demo",
                               description="A run description that wraps onto a second line at forty cells.",
                               models=[("worker", "Claude Opus 5.5", None, False),
                                       ("verifier", "GPT-6.1 Sol", None, False)])}
        rows = [*chats, run, card]
        pages = dict(agents=chats, runs=[run], alerts=[], failures=[], tree=[card])
        for pane in PANES:
            for selected, needles in ((len(rows) - 1, ["objective in view"]), (len(rows) - 2, ["second line"])):
                with self.subTest(module=pane.__name__, selected=rows[selected]["key"]):
                    frames = {}
                    for mode in ("off", "inline"):
                        screen = Screen(30, 40)
                        with patch.object(pane, "paint_window", return_value={}):
                            hits, _, _ = pane.draw(screen, rows, selected, records, "", "", {}, pages, "agents", {},
                                                   autometta_available=False, activity=feed(pane, events, mode))
                        lines = [line for line in screen.lines() if line]
                        rule = max(y for y, line in enumerate(lines) if line == "─" * 40)
                        frames[mode] = lines[rule + 1:]
                        steps = sum(f"N{n}-" in screen.text() for n in range(8))
                    for needle in needles:
                        self.assertTrue(any(needle in line for line in frames["inline"]), frames["inline"])
                    self.assertEqual(frames["inline"], frames["off"])
                    self.assertGreater(steps, 0)

    def test_activity_keeps_a_selected_chats_token_figures_and_last_turn(self):
        from src.cat_herdr.usage import Usage
        chats = [chat(f"c{n}") for n in range(8)]
        events = [step(f"c{n}", f"N{n}-{k}", k) for k in range(2) for n in range(8)]
        turn = ("The selected prompt", "The selected reply")
        long_name = "a-chat-with-a-name-long-enough-to-wrap-over-two-lines-at-forty"
        selections = (
            (dict(key="sv", name="saved-one", status="working"), turn, list(turn)),
            (chat("lv"), ("", ""), ["Reading the selected file"]),
            (chat(long_name), ("", ""), ["Reading the selected file"]),
            (dict(key="ns", name=long_name, status="working"), ("", ""), ["Reading the selected file"]),
        )
        for pane in PANES:
            for chosen, last, needles in selections:
                rows = [*chats, chosen]
                pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                records = {chosen["key"]: dict(source="codex", last_tool_detail="Reading the selected file")}
                for height, mode in ((h, m) for h in (24, 30) for m in ("off", "inline", "feed")):
                    with self.subTest(module=pane.__name__, selected=chosen["key"], height=height, mode=mode):
                        screen = Screen(height, 40)
                        identity = None if chosen.get("tmux") else ("codex", "x")
                        with patch.object(pane, "paint_window", return_value={}), \
                                patch.object(pane, "reopen_identity", return_value=identity), \
                                patch.object(pane, "last_turn", return_value=last), \
                                patch.object(pane, "session_usage", return_value=Usage(123456, 70, 60000)), \
                                patch.object(packaged_pane, "session_model", return_value="gpt-test-model"):
                            pane.draw(screen, rows, len(rows) - 1, records, "", "", {}, pages, "agents", {},
                                      autometta_available=False, activity=feed(pane, events, mode))
                        for needle in ["Codex gpt-test-model 123k 70% 60k fresh", *needles]:
                            self.assertIn(needle, screen.text())
                        if mode == "inline":
                            self.assertTrue(any(f"N{n}-" in screen.text() for n in range(8)))
                        elif mode == "feed":
                            self.assertIn("Waiting for first" if chosen.get("tmux") else "No recent messages", screen.text())


class FooterTests(unittest.TestCase):
    def test_v_joins_a_footer_line_with_room_and_never_adds_one(self):
        rows = [chat("alpha")]
        for pane in PANES:
            for width, height in ((160, 34), (140, 34), (80, 34), (40, 34), (140, 10)):
                with self.subTest(module=pane.__name__, width=width, height=height):
                    activity = feed(pane, [], "off")
                    with patch.object(pane, "with_activity_hint", side_effect=lambda lines, room: lines):
                        plain, _ = paint(pane, rows, activity, width=width, height=height)
                    screen, _ = paint(pane, rows, activity, width=width, height=height)
                    changed = [y for y in range(height) if screen.line(y) != plain.line(y)]
                    self.assertLessEqual(len(changed), 1)
                    for y in changed:
                        self.assertEqual(screen.line(y), plain.line(y) + "  V:activity")
                    if width >= 140:
                        self.assertTrue(changed)
                    self.assertNotIn("V:activity", plain.text())
        self.assertEqual(packaged_pane.with_activity_hint(["x" * 10, "y" * 70], 80), ["x" * 10 + "  V:activity",
                                                                                         "y" * 70])
        self.assertEqual(packaged_pane.with_activity_hint(["y" * 70], 80), ["y" * 70])


def painted(screen):
    lines = {}
    for call in screen.addstr.call_args_list:
        y, x, text = call.args[:3]
        line = lines.setdefault(y, [" "] * 100)
        line[x:x + len(text)] = text
    screen.addstr.reset_mock()
    return ["".join(lines.get(y, "")).rstrip() for y in range(30)]


TICK = object()


class DashboardKeyTests(unittest.TestCase):
    def run_keys(self, pane, keys, rows, reads):
        """Run the dashboard over `keys`; TICK lets the refresh interval pass, as a timeout would."""
        screen = Mock()
        screen.getmaxyx.return_value = (30, 100)
        frames = []
        pressed = iter([ord("V"), *keys])
        clock = [time.monotonic()]

        def read_key():
            frames.append(painted(screen))
            key = next(pressed)
            if key == TICK:
                clock[0] += 3
                return -1
            return key

        screen.getch.side_effect = read_key
        reader = Mock(side_effect=reads)
        with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
             patch.object(pane, "terminal_palette", return_value={}), \
             patch.object(pane, "dashboard_snapshot", return_value=(dict(agents=rows, runs=[], alerts=[],
                                                                             failures=[], finished=[]), {}, "")), \
             patch.object(pane, "tmux_sessions", return_value=({}, set())), \
             patch.object(pane, "read_quota", return_value=()), \
             patch.object(pane, "read_activity", reader), \
             patch.object(pane.time, "monotonic", side_effect=lambda: clock[0]):
            pane.run_dashboard(screen, pane.Settings(autometta=False), Mock(refresh=Mock(return_value=(0, ""))))
        self.assertNotIn("─ Activity", " ".join(frames[0]))
        return frames[1:], reader

    def test_first_down_keeps_activity_until_right_explicitly_opens_the_selected_chat(self):
        for pane in PANES:
            for down, right in ((curses.KEY_DOWN, curses.KEY_RIGHT), (ord("j"), ord("l"))):
                rows = [chat("alpha"), chat("beta")]
                for i, row in enumerate(rows):
                    row["preview"] = dict(attached="1", windows={str(i): (f"%{i}", 0, 0, 80, 24)})
                events = [step("alpha", "FirstNote"), step("beta", "NextNote", 1)]
                with self.subTest(module=pane.__name__, down=down), \
                     patch.object(pane, "paint_window", return_value={}) as preview:
                    frames, _ = self.run_keys(pane, [down, right, curses.KEY_LEFT, ord("q")], rows, [events])
                    self.assertIn("beta", frames[1][2])
                    self.assertTrue(frames[1][2].startswith("›"))
                    self.assertIn("NextNote", " ".join(frames[1]))
                    self.assertNotIn("NextNote", " ".join(frames[2]))
                    self.assertIn("NextNote", " ".join(frames[3]))
                    preview.assert_called_once()
                    self.assertEqual(next(iter(preview.call_args.args[0]))[0], "%1")

    def test_moving_selection_highlights_the_same_chat_enter_and_n_open(self):
        events = [step("beta", "BetaNote"), step("alpha", "AlphaNote", 1)]
        for pane in PANES:
            rows = [chat("alpha"), chat("beta")]
            with patch.object(pane, "focus_session", return_value="") as jump, \
                 patch.object(pane, "split_session", return_value="") as split:
                frames, _ = self.run_keys(pane, [ord("j"), 10, ord("n"), ord("q")], rows, [events] * 6)
                for frame, name in zip(frames, ("alpha", "beta", "beta", "beta")):
                    heading = next(i for i, line in enumerate(frame) if "─ Activity" in line)
                    marked = [line for line in frame[heading + 1:] if line.startswith("› ")]
                    self.assertEqual(len(marked), 1)
                    self.assertTrue(marked[0].startswith("› " + name + "  "))
                self.assertEqual(jump.call_args.args[0]["key"], "beta")
                self.assertEqual(split.call_args.args[0]["key"], "beta")

    def test_feed_keys_never_move_the_selection_and_a_paused_feed_ignores_new_steps(self):
        rows = [chat("alpha"), chat("beta")]
        first = [step("alpha", f"Old{n}", n) for n in range(30)]
        later = first + [step("beta", "Fresh", 40)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [ord("j"), ord("P"), TICK, ord("["), ord("["), ord("]"), ord("P"), ord("q")]
                frames, reader = self.run_keys(pane, keys, rows, [first, later])
                selected = [next(line for line in frame if line.startswith("›")) for frame in frames[1:]]
                self.assertTrue(all("beta" in line for line in selected), selected)
                self.assertEqual(reader.call_count, 2, "a read per snapshot, none per key")
                paused, appended, back_one, back_two, newer, resumed = (" ".join(frame) for frame in frames[2:])
                self.assertIn("Old29", paused)
                self.assertIn("paused", paused)
                self.assertEqual(appended, paused, "a paused feed stays put as steps arrive")
                self.assertIn("1 newer", back_one)
                self.assertNotIn("Old29", back_one)
                self.assertIn("2 newer", back_two)
                self.assertIn("1 newer", newer)
                self.assertIn("Fresh", resumed)
                self.assertNotIn("paused", resumed)

    def test_the_feed_reads_listed_chats_only_and_u_changes_them_at_once(self):
        rows = [chat("alpha"), dict(key="loose", name="loose", status="working")]
        events = [step("alpha", "Kept"), step("loose", "Loose", 1)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frames, reader = self.run_keys(pane, [ord("u"), ord("u"), ord("q")], rows, [events] * 4)
                self.assertEqual([row["key"] for row in reader.call_args_list[0].args[0]], ["alpha"])
                hidden, shown, hidden_again = (" ".join(frame) for frame in frames)
                self.assertIn("Kept", hidden)
                self.assertNotIn("Loose", hidden)
                self.assertIn("Loose", shown)
                self.assertNotIn("Loose", hidden_again)

    def test_returning_from_off_reads_again(self):
        rows = [chat("alpha")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frames, reader = self.run_keys(pane, [ord("V"), ord("V"), ord("V"), ord("q")], rows,
                                               [[step("alpha", "Before")], [step("alpha", "After")]])
                self.assertEqual(reader.call_count, 2)
                self.assertIn("Before", " ".join(frames[0]))
                self.assertIn("After", " ".join(frames[-1]))


class TimedReadTests(unittest.TestCase):
    def test_the_default_view_paints_the_list_before_any_transcript_is_read(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                threads = []

                def reader(rows, records):
                    threads.append(threading.current_thread())
                    return [step(rows[0]["key"], "Note-1")]

                with patch.object(pane, "read_activity", side_effect=reader):
                    board = Dashboard(self, pane)
                    self.assertIsNotNone(board.screen.first(shows("alpha", 1)))
                    self.assertEqual(threads, [])
                    read = board.timed_read(2)
                    read["release"].set()
                    self.assertIsNotNone(board.screen.first(shows("Note", 1)))
                    self.assertEqual(threads, [read["thread"]])
                    board.quit()
                    self.assertEqual(board.error, [])

    def test_steps_arrive_with_background_reads_and_an_overtaken_read_never_paints(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                threads = []

                def reader(rows, records):
                    threads.append(threading.current_thread())
                    number = rows[0]["name"].split("-")[1]
                    return [step(row["key"], f"Note-{number}", int(number)) for row in rows[:1]]

                with patch.object(pane, "read_activity", side_effect=reader):
                    with patch.object(pane, "ActivityFeed", return_value=feed(pane, [])):
                        board = Dashboard(self, pane)
                    screen = board.screen
                    self.assertIsNotNone(screen.first(shows("Note", 1)))
                    read = board.timed_read(2)
                    painted_before = len(screen.frames)
                    read["release"].set()
                    frame = screen.first(shows("Note", 2), painted_before)
                    self.assertIsNotNone(frame)
                    self.assertIs(threads[-1], read["thread"])
                    reads = len(threads)
                    screen.press(ord("j"))
                    self.assertEqual(len(threads), reads, "moving the selection reads nothing")
                    timed = board.timed_read(3)
                    before = screen.press(ord("?"))
                    self.assertTrue(board.feed.started(4))
                    self.assertIsNotNone(screen.first(shows("Note", 4), before))
                    timed["release"].set()
                    timed["thread"].join(10)
                    board.clock.advance()
                    self.assertTrue(board.feed.started(5))
                    self.assertIsNotNone(screen.first(shows("Note", 5)))
                    self.assertFalse(any(shows("Note", 3)(frame) for frame in screen.frames))
                    board.quit()
                    self.assertEqual(board.error, [])


if __name__ == "__main__":
    unittest.main()

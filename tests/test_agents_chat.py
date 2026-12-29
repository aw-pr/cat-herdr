import curses
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment  # noqa: F401
    from .test_agents_feed import NOON, PANES, TICK, Screen, chat, feed, paint, step
else:
    import _isolated_environment  # noqa: F401
    from test_agents_feed import NOON, PANES, TICK, Screen, chat, feed, paint, step

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.cat_herdr import als_pane as packaged_pane
from src.cat_herdr.usage import Usage

BRANCHES = ("├ ", "└ ")


def turn(key, second=0, replies=("Old", "Middle", "Latest")):
    """A prompt and its replies, named after the chat in capitals so no message matches a row name."""
    tag = key.upper()
    return [step(key, f"Ask{tag}", second, "prompt"),
            *(step(key, f"{word}{tag}", second + n) for n, word in enumerate(replies, 1))]


def chatting(pane, events, mode="feed"):
    activity = feed(pane, events, mode)
    activity.toggle_chat()
    return activity


def block(lines, needle):
    """The message lines directly under the first row showing `needle`."""
    y = next(y for y, line in enumerate(lines) if needle in line) + 1
    found = []
    while y < len(lines) and lines[y].lstrip().startswith(BRANCHES):
        found.append(lines[y])
        y += 1
    return found


def words(lines):
    return [line.split()[1] for line in lines]


def message_lines(lines):
    return [line for line in lines if line.lstrip().startswith(BRANCHES)]


class ChatLayoutTests(unittest.TestCase):
    """The pure projection: which agents get lines, and how many, for the rows to spare."""

    def project(self, budget, selected=0, events=None):
        rows = [chat("a"), chat("b", status="idle"), chat("c", status="idle"), chat("empty", status="idle"),
                dict(key="run", name="run", status="worker", section="runs")]
        if events is None:
            events = [event for key in "abc" for event in turn(key)]
        activity = chatting(packaged_pane, events)
        shown = packaged_pane.chat_activity(activity, rows, [0, 1, 2, 3, "Autometta", 4], lambda i: i < 4,
                                            selected, budget)
        return {rows[i]["key"]: [event["text"] for event in messages] for i, messages in shown.items()}

    def test_the_richest_layout_that_fits_wins_and_never_exceeds_the_spare_rows(self):
        full = dict(a=["AskA", "LatestA"], b=["AskB", "LatestB"],
                    c=["AskC", "LatestC"])
        latest = dict(a=full["a"], b=["LatestB"], c=["LatestC"])
        for budget in range(-2, 14):
            shown = self.project(budget)
            self.assertLessEqual(sum(map(len, shown.values())), max(0, budget))
            expected = (full if budget >= 6 else dict(latest, b=full["b"]) if budget == 5 else latest if budget == 4 else dict(a=full["a"]) if budget >= 2
                        else dict(a=["LatestA"]) if budget == 1
                        else {})
            self.assertEqual(shown, expected, budget)

    def test_empty_and_non_agent_selections_get_no_focus_expansion(self):
        for selected in (3, 4):
            self.assertEqual(self.project(3, selected), dict(a=["LatestA"], b=["LatestB"], c=["LatestC"]))
            self.assertEqual(self.project(2, selected), {})
        self.assertNotIn("empty", self.project(40))
        self.assertNotIn("run", self.project(40))

    def test_missing_prompts_show_the_two_newest_replies(self):
        replies = [step("a", f"R{n}", n) for n in range(5)]
        self.assertEqual(self.project(9, events=replies), dict(a=["R3", "R4"]))
        self.assertEqual(self.project(2, events=replies), dict(a=["R3", "R4"]))
        self.assertEqual(self.project(1, events=replies[:1]), dict(a=["R0"]))
        late_prompt = replies[:2] + [step("a", "Again", 9, "prompt")]
        self.assertEqual(self.project(9, events=late_prompt), dict(a=["R1", "Again"]))
        self.assertEqual(self.project(1, events=late_prompt), dict(a=["Again"]))

    def test_the_chat_view_covers_the_chosen_view_and_v_leaves_it_one_step_on(self):
        activity = packaged_pane.ActivityFeed()
        for mode, after in (("selected", "feed"), ("feed", "inline"), ("inline", "off"), ("off", "selected")):
            activity.mode = mode
            self.assertEqual(activity.toggle_chat(), packaged_pane.CHAT_MESSAGE)
            self.assertEqual((activity.view(False), activity.view(True), activity.mode), ("chat", "chat", mode))
            self.assertTrue(activity.wanted)
            self.assertEqual(activity.toggle_chat(), packaged_pane.ACTIVITY_MESSAGES[mode])
            self.assertEqual((activity.chat, activity.mode), (False, mode))
            activity.toggle_chat()
            self.assertEqual(activity.cycle(), packaged_pane.ACTIVITY_MESSAGES[after])
            self.assertEqual((activity.chat, activity.mode), (False, after))
        activity.mode = "off"
        self.assertFalse(activity.wanted)


class ChatRoomTests(unittest.TestCase):
    """The sections below the chats give up rows so that prompts fit."""

    def draw(self, pane, height, selected=0, done=20, width=80):
        rows = [chat(f"c{n}") for n in range(6)]
        events = [event for n in range(6) for event in turn(f"c{n}")]
        runs = [dict(key=f"run{n}", name=f"run{n}", status="done", section="finished") for n in range(done)]
        records = {run["key"]: dict(done=1, total=1, repo="/r", run_id=run["key"]) for run in runs}
        screen = Screen(height, width)
        pages = dict(agents=rows, runs=runs, alerts=[], failures=[])
        with patch.object(pane, "paint_window", return_value={}):
            hits, _, _ = pane.draw(screen, rows + runs, selected, records, "", "", {}, pages, "agents", {},
                                   autometta_available=False, activity=chatting(pane, events))
        lines = screen.lines()
        return [len(block(lines, f" c{n}")) for n in range(6)], sum(i in hits.values() for i in range(6, 6 + done)), hits, lines

    def test_runs_give_way_to_prompts_but_keep_a_third_of_their_rows(self):
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                for height in range(20, 60):
                    counts, runs, hits, _ = self.draw(pane, height)
                    self.assertEqual(sum(i < 6 for i in hits.values()), 6, "no chat gives way")
                    self.assertGreaterEqual(runs, 6)
                counts, runs, _, _ = self.draw(pane, 38)
                self.assertEqual(counts, [2] * 6)
                self.assertTrue(7 <= runs < 20, runs)
                counts, runs, _, _ = self.draw(pane, 60)
                self.assertEqual((counts, runs), ([2] * 6, 20))

    def test_runs_shrink_below_the_number_of_chats(self):
        groups = [(None, 17), ("Autometta", 22), ("Failures", 0)]
        full = packaged_pane.visible_rows(groups, 0, 40)
        for selected in (0, 16, 30, 38):
            layout, given = packaged_pane.yield_rows(groups, selected, 40, 13)
            self.assertEqual((len(layout), given), (len(full) - 13, 13))
            self.assertEqual([i for i in layout if isinstance(i, int) and i < 17], list(range(17)))
            self.assertIn(selected, layout)
        self.assertEqual(packaged_pane.yield_rows(groups, 0, 40, 99)[1], 22 - 8)
        self.assertEqual(packaged_pane.yield_rows(groups, 0, 40, -3), (full, 0))
        self.assertEqual(packaged_pane.yield_rows([(None, 0), (None, 0), (None, 0)], 0, 5, 3), ([], 0))

    def test_prompts_fill_from_the_top_when_some_do_not_fit(self):
        for pane in PANES:
            seen = [self.draw(pane, height)[0] for height in range(20, 40)]
            partial = [counts for counts in seen if set(counts) == {1, 2}]
            self.assertTrue(partial)
            for counts in partial:
                self.assertEqual(counts, sorted(counts, reverse=True))

    def test_moving_between_chats_never_moves_the_list(self):
        for pane in PANES:
            for height in (30, 34, 38):
                frames = [self.draw(pane, height, selected)[1] for selected in range(6)]
                self.assertEqual(len(set(frames)), 1, frames)


class ChildColourTests(unittest.TestCase):
    def test_a_child_without_a_pane_takes_its_parents_colour(self):
        palette = {curses.COLOR_GREEN: 111, "orange": 222}
        for attached, colour in (("1", 111), ("0", 222)):
            parent = dict(chat("parent"), preview=dict(attached=attached, windows={}))
            child = dict(chat("child"), parent_key="parent")
            grandchild = dict(chat("grandchild"), parent_key="child")
            own = dict(chat("own"), parent_key="parent", preview=dict(attached="1", windows={}))
            deaf = dict(chat("deaf"), parent_key="parent", listening=False)
            rows = packaged_pane.agent_list([parent, child, grandchild, own, deaf, chat("alone")], True)
            inks = {row["key"]: packaged_pane.row_ink(row, palette) for row in rows}
            self.assertEqual(inks, dict(parent=colour, child=colour, grandchild=colour, own=111,
                                        deaf=curses.A_DIM, alone=0))
            for pane in PANES:
                screen, _ = paint(pane, rows, feed(pane, [], "off"), selected=5, palette=palette)
                self.assertEqual(screen.style_at("↳ child"), colour)


class ChatPaintTests(unittest.TestCase):
    def test_c_replaces_the_feed_and_inline_lines_for_working_and_idle_agents(self):
        rows = [chat("alpha"), chat("beta", status="idle"), chat("quiet", status="idle")]
        events = [*turn("alpha"), *turn("beta", 10), step("alpha", "exec_command", 30, "tool")]
        for pane in PANES:
            for mode in ("feed", "inline", "off"):
                with self.subTest(module=pane.__name__, mode=mode):
                    off, off_hits = paint(pane, rows, feed(pane, events, "off"))
                    screen, hits = paint(pane, rows, chatting(pane, events, mode))
                    lines = screen.lines()
                    text = screen.text()
                    self.assertEqual(words(block(lines, " alpha")), ["AskALPHA", "LatestALPHA"])
                    self.assertEqual(words(block(lines, " beta")), ["AskBETA", "LatestBETA"])
                    self.assertEqual(block(lines, " quiet"), [])
                    self.assertEqual(len(message_lines(lines)), 4)
                    for absent in ("─ Activity", "Waiting for first", "No recent messages", "exec_command", "OldALPHA"):
                        self.assertNotIn(absent, text)
                    for name in (" alpha", " beta", " quiet"):
                        self.assertEqual(sum(name in line for line in lines), 1, "one name row each")
                    self.assertEqual(sorted(hits.values()), sorted(off_hits.values()))
                    self.assertEqual(len(hits), 3, "messages are never targets")
                    self.assertEqual(lines[screen.row_of("AskALPHA")].index("├ "), 2)
                    self.assertIn("c:chat off", lines[0])
                    self.assertIn("c:chat on", off.line(0))
                    self.assertNotIn("c:chat off", off.text())

    def test_a_time_sits_beside_the_newest_line_and_long_messages_clip_to_one_line(self):
        rows = [chat("alpha")]
        events = [step("alpha", "Question " + "q" * 200, 0, "prompt"), step("alpha", "Short", 1),
                  step("alpha", "Reply " + "r" * 200, 2)]
        clock = packaged_pane.activity_clock(NOON + 2)
        for pane in PANES:
            for width in (30, 44, 80, 159):
                with self.subTest(module=pane.__name__, width=width):
                    screen, _ = paint(pane, rows, chatting(pane, events), width=width)
                    found = block(screen.lines(), " alpha")
                    self.assertEqual(len(found), 2)
                    self.assertTrue(found[0].rstrip().endswith("…") and found[1].count("…") == 1)
                    self.assertTrue(all(packaged_pane.cells(line) < width for line in found))
                    timed = [clock in line for line in found]
                    self.assertEqual(timed, [False, width >= 44])
                    if width >= 44:
                        self.assertTrue(found[1].endswith(clock))
                        self.assertEqual(screen.style_at(clock), curses.A_DIM)
                    self.assertEqual(screen.text().count("12:00:0"), int(width >= 44))

    def test_a_new_prompt_follows_the_last_reply_then_stays_above_the_newest(self):
        before = [step("a", "Old", 0, "prompt"), step("a", "A", 1), step("a", "B", 2)]
        updates = [step("a", "New", 3, "prompt"), step("a", "C", 4), step("a", "D", 5), step("a", "E", 6)]
        expected = (["B", "New"], ["New", "C"], ["New", "D"], ["New", "E"])
        for pane in PANES:
            activity = chatting(pane, before)
            for n, lines in enumerate(expected, 1):
                activity.take(before + updates[:n])
                screen, _ = paint(pane, [chat("a")], activity)
                found = [line.lstrip()[2:].split("  ")[0] for line in message_lines(screen.lines())]
                self.assertEqual(found, lines)

    def test_the_prompt_is_cyan_and_replies_are_plain(self):
        for pane in PANES:
            activity = chatting(pane, [step("a", "Question", kind="prompt"), step("a", "Answer", 1)])
            for palette, expected in (({curses.COLOR_CYAN: 123}, 123), ({}, curses.A_BOLD)):
                screen, _ = paint(pane, [chat("a")], activity, palette=palette)
                self.assertEqual(screen.style_at("Question"), expected)
                self.assertEqual(screen.style_at("Answer"), 0)
                self.assertEqual(screen.style_at("└ "), curses.A_DIM)

    def test_branches_align_with_status_dots_and_skip_hidden_and_folded_agents(self):
        parent, child = chat("parent"), dict(chat("child", status="idle"), depth=1)
        folded, hidden = chat("folded"), chat("hidden")
        events = [event for key in ("parent", "child", "folded", "hidden") for event in turn(key)]
        heading = dict(key="repo", name="repo", section="repo_group", folded=False, chat_count=2, folder="/repo")
        closed = dict(heading, key="other", name="other", folded=True, chat_count=1)
        tree = [heading, dict(parent, section="agents"), dict(child, section="agents"), closed]
        for pane in PANES:
            for label, rows, options in (("flat", [parent, child], {}),
                                         ("tree", tree, dict(listed=[parent, child, folded],
                                                             pages=dict(agent_rows=tree, repo_toggle=True)))):
                for width in (44, 80):
                    with self.subTest(module=pane.__name__, view=label, width=width):
                        screen, hits = paint(pane, rows, chatting(pane, events), selected=len(rows) - 2,
                                             width=width, **options)
                        lines = screen.lines()
                        own, nested = block(lines, " parent"), block(lines, "↳ child")
                        self.assertEqual(words(own), ["AskPARENT", "LatestPARENT"])
                        self.assertEqual(words(nested), ["AskCHILD", "LatestCHILD"])
                        name = lines[screen.row_of("↳ child")]
                        self.assertEqual(name.index("↳"), lines[screen.row_of(" parent")].index("parent"))
                        column = 2 if label == "flat" else 4
                        self.assertTrue(all(line.index(line.split()[0]) == column for line in own + nested))
                        self.assertEqual([line for line in own + nested if "12:00:" in line], [own[-1], nested[-1]])
                        for absent in ("FOLDED", "HIDDEN"):
                            self.assertNotIn(absent, screen.text())
                        self.assertEqual(len(hits), len(rows))

    def test_messages_start_under_the_name_even_for_grandchildren(self):
        rows = [chat("parent"), dict(chat("child"), depth=1), dict(chat("grandchild"), depth=2)]
        records = {"parent": {"source": "codex"}, "child": {"source": "cc"}, "grandchild": {"source": "codex"}}
        events = [event for row in rows for event in turn(row["key"])]
        for pane in PANES:
            for width in (44, 80, 159):
                with self.subTest(module=pane.__name__, width=width):
                    screen = Screen(34, width)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents",
                              autometta_available=False, activity=chatting(pane, events))
                    lines = screen.lines()
                    for name, provider in (("parent", "Codex"), ("↳ child", "Claude"), ("↳ grandchild", "Codex")):
                        header = lines[screen.row_of(name)]
                        self.assertEqual(header.index(name), lines[1].index("parent"))
                        messages = block(lines, name)
                        self.assertEqual(len(messages), 2)
                        for line in messages:
                            self.assertEqual(line.index(line.split()[0]), header.index("●"))
                            self.assertEqual(line.index(line.split()[1]), header.index("●") + 2)
                        self.assertGreater(header.index(provider), header.index(name))

    def test_the_provider_shares_a_column_and_goes_before_a_name_or_model(self):
        long = "x" * 36
        rows = [chat("one"), chat("longer-name"), chat(long)]
        records = {"one": {"source": "cc"}, "longer-name": {"source": "codex"}, long: {"source": "cc"}}
        for pane in PANES:
            for width in (159, 100, 80, 60, 48, 34, 28):
                with self.subTest(module=pane.__name__, width=width):
                    screen = Screen(34, width)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    pane.draw(screen, rows, 1, records, "", "", {}, pages, "agents", autometta_available=False)
                    lines = screen.lines()
                    one, longer = lines[screen.row_of("one")], lines[screen.row_of("longer-")]
                    self.assertEqual((one.index("one"), longer.index("longer-")), (4, 4))
                    if width >= 48:
                        self.assertEqual(one.index("Claude"), longer.index("Codex"))
                    if width >= 60:
                        self.assertTrue(any(long in line for line in lines), lines)
                    if width == 28:
                        self.assertNotIn("CL", one)

    def test_one_long_name_gives_up_only_its_own_provider(self):
        long = "x" * 52
        rows = [chat("cat-herdr"), chat("principle-reviewer 28-11 fix"), chat(long)]
        records = dict(zip((row["key"] for row in rows), ({"source": "cc"}, {"source": "cc"}, {"source": "codex"})))
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                screen = Screen(34, 88)
                pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents", autometta_available=False)
                lines = screen.lines()
                self.assertIn("Claude", lines[screen.row_of("principle-reviewer")])
                self.assertIn("Claude", lines[screen.row_of("cat-herdr")])

    def test_every_provider_fits_beside_the_longest_name_when_there_is_room(self):
        rows = [chat("review the new layout"), chat("queue"), chat("mcp-hub")]
        records = {"review the new layout": {"source": "opencode"}, "queue": {"source": "opencode"},
                   "mcp-hub": {"source": "cc"}}
        for pane in PANES:
            for width in (60, 120, 200):
                with self.subTest(module=pane.__name__, width=width):
                    screen = Screen(34, width)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    pane.draw(screen, rows, 1, records, "", "", {}, pages, "agents", autometta_available=False)
                    lines = screen.lines()
                    columns = {lines[screen.row_of(name)].find(provider) for name, provider in
                               (("review", "OpenCode"), ("queue", "OpenCode"), ("mcp-hub", "Claude"))}
                    self.assertEqual(len(columns), 1)
                    self.assertGreater(columns.pop(), 0)

    def test_a_blank_line_follows_each_group_only_when_every_message_still_fits(self):
        rows = [chat("one"), chat("two")]
        records = {key: {"source": "cc"} for key in ("one", "two")}
        events = [event for row in rows for event in turn(row["key"])]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                gaps = {}
                for height in range(12, 31):
                    screen = Screen(height, 80)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    hits, _, _ = pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents",
                                           autometta_available=False, activity=chatting(pane, events))
                    first, second = sorted(hits)
                    shown = len(block(screen.lines(), "one"))
                    gaps[height] = second - first - 1 - shown
                    if gaps[height]:
                        self.assertEqual((gaps[height], shown), (1, 2))
                        self.assertFalse(screen.lines()[second - 1].strip())
                self.assertEqual(gaps[30], 1)
                self.assertIn(0, gaps.values())

    def test_inline_clipping_and_detail_deduplication_agree_at_the_last_cell(self):
        for pane in PANES:
            for length in (29, 30):
                with self.subTest(module=pane.__name__, length=length):
                    events = [step("alpha", "x" * length)]
                    screen, _ = paint(pane, [chat("alpha")], chatting(pane, events), width=44)
                    line, = block(screen.lines(), " alpha")
                    self.assertTrue(line.startswith("  └ x"))
                    self.assertEqual("…" in line, length > 29)
                    seen = packaged_pane.messages_in_full(events, 2, 44)
                    self.assertEqual(seen, {("text", "x" * length)} if length == 29 else set())

    def test_tiny_and_narrow_panes_keep_every_row_and_key_and_drop_the_lines(self):
        rows = [chat(f"c{n}") for n in range(6)]
        events = [event for n in range(6) for event in turn(f"c{n}")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                shown = []
                for height in range(1, 40):
                    plain, plain_hits = paint(pane, rows, feed(pane, events, "off"), height=height)
                    screen, hits = paint(pane, rows, chatting(pane, events), height=height)
                    self.assertEqual(sorted(hits.values()), sorted(plain_hits.values()), height)
                    footer = [line for line in plain.lines() if "? Help" in line]
                    for line in footer:
                        self.assertIn(line.split("  c:")[0], screen.text(), height)
                        self.assertIn("c:chat off", screen.text(), height)
                    count = len(message_lines(screen.lines()))
                    shown.append(count)
                    if height < 8:
                        self.assertEqual(count, 0, height)
                self.assertEqual(shown, sorted(shown), "more rows never show fewer messages")
                self.assertEqual(shown[-1], 12)
                self.assertTrue({0, 1, 2, 7, 12} <= set(shown), shown)
                for width in (1, 5, 12, 20):
                    for height in (6, 20, 40):
                        screen, hits = paint(pane, rows, chatting(pane, events), height=height, width=width)
                        _, plain_hits = paint(pane, rows, feed(pane, events, "off"), height=height, width=width)
                        self.assertEqual(sorted(hits.values()), sorted(plain_hits.values()))
                        for y in range(height):
                            self.assertLessEqual(packaged_pane.cells(screen.line(y)), width)

    def test_a_selected_run_or_card_keeps_its_whole_detail(self):
        chats = [chat(f"c{n}") for n in range(8)]
        events = [event for n in range(8) for event in turn(f"c{n}")]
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
            for selected, needle, spare in ((len(rows) - 1, "objective in view", 4), (len(rows) - 2, "second line", 1)):
                with self.subTest(module=pane.__name__, selected=rows[selected]["key"]):
                    frames, hits = {}, {}
                    for mode in ("off", "chat"):
                        screen = Screen(34, 40)
                        activity = feed(pane, events, "off") if mode == "off" else chatting(pane, events)
                        with patch.object(pane, "paint_window", return_value={}):
                            hits[mode], _, _ = pane.draw(screen, rows, selected, records, "", "", {}, pages,
                                                         "agents", {}, autometta_available=False, activity=activity)
                        lines = screen.lines()
                        rule = max(y for y, line in enumerate(lines) if line == "─" * 40)
                        frames[mode] = [line for line in lines[rule + 1:] if line]
                    self.assertTrue(any(needle in line for line in frames["chat"]), frames["chat"])
                    self.assertEqual(frames["chat"], frames["off"])
                    self.assertEqual(sorted(hits["chat"].values()), sorted(hits["off"].values()))
                    self.assertEqual([len(block(lines, f" c{n}")) for n in range(8)],
                                     [1 + (n < spare) for n in range(8)])
                    self.assertIn("Autometta", screen.text())
                    self.assertIn("02-demo", screen.text())

    def test_the_detail_keeps_its_figures_and_drops_a_saved_turn_shown_whole_above(self):
        saved = dict(key="sv", name="saved-one", status="idle")
        rows = [chat("alpha"), saved]
        records = {"sv": dict(source="codex")}
        short = ("Fix the flaky test", "Fixed and pushed")
        long_reply = ("Fix the flaky test", "Fixed " + "and explained at length " * 12)
        for pane in PANES:
            for turn_text, selected, repeated in ((short, 1, False), (long_reply, 1, True), (short, 0, None)):
                with self.subTest(module=pane.__name__, reply=turn_text[1][:12], selected=selected):
                    events = [step("sv", turn_text[0], 0, "prompt"), step("sv", turn_text[1], 1)]
                    screen = Screen(30, 80)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    with patch.object(pane, "paint_window", return_value={}), \
                            patch.object(pane, "reopen_identity", return_value=("codex", "x")), \
                            patch.object(pane, "last_turn", return_value=turn_text), \
                            patch.object(pane, "session_usage", return_value=Usage(123456, 70, 60000)), \
                            patch.object(packaged_pane, "session_model", return_value="gpt-test-model"):
                        pane.draw(screen, rows, selected, records, "", "", {}, pages, "agents", {},
                                  autometta_available=False, activity=chatting(pane, events))
                    lines = screen.lines()
                    rule = lines.index("─" * 80)
                    detail = "\n".join(lines[rule + 1:])
                    self.assertEqual(words(block(lines, " saved-one"))[0], "Fix")
                    if selected == 1:
                        self.assertIn("Codex · gpt-test-model · 123,456 tok · 70% left", detail)
                        self.assertEqual("You" in detail, repeated)
                        self.assertEqual("and explained" in detail, repeated)
                        self.assertNotIn("No recent activity", detail)
                    self.assertEqual(sum("Fix the flaky test" in line for line in lines), 2 if repeated else 1)

    def test_a_live_chats_detail_does_not_repeat_a_prompt_shown_whole_above(self):
        rows = [chat("alpha"), chat("beta")]
        records = dict(alpha=dict(source="cc", last_prompt="Fix the flaky test"),
                       beta=dict(source="cc", last_prompt="Fix the flaky test"))
        long_prompt = "Fix the flaky test " + "and say why " * 20
        for pane in PANES:
            for prompt, last, repeated in (("Fix the flaky test", "Fix the flaky test", False),
                                           (long_prompt, long_prompt, True),
                                           ("Another question", "Fix the flaky test", True)):
                with self.subTest(module=pane.__name__, prompt=prompt[:20], last=last[:20]):
                    screen = Screen(30, 80)
                    pages = dict(agents=rows, runs=[], alerts=[], failures=[])
                    records["alpha"]["last_prompt"] = last
                    events = [step("alpha", prompt, 0, "prompt"), step("alpha", "Done", 1)]
                    with patch.object(pane, "paint_window", return_value={}):
                        pane.draw(screen, rows, 0, records, "", "", {}, pages, "agents", {},
                                  autometta_available=False, activity=chatting(pane, events))
                    lines = screen.lines()
                    detail = [line for line in lines[lines.index("─" * 80) + 1:] if line]
                    self.assertEqual(detail[0], "Claude")
                    self.assertEqual(any("Fix the flaky test" in line for line in detail), repeated)
                    self.assertNotIn("No recent activity", detail)
                    self.assertEqual(len(block(lines, " alpha")), 2)

    def test_preview_preserves_chat_lines_and_the_paused_feed_state(self):
        rows = [chat("alpha"), chat("beta")]
        rows[0]["preview"] = dict(attached="1", windows={"%0": ("%0", 0, 0, 80, 24)})
        first = [step("alpha", f"Old{n}", n) for n in range(9)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                activity = feed(pane, first)
                paint(pane, rows, activity)
                activity.scroll(1)
                activity.scroll(1)
                kept = (activity.mode, list(activity.held), activity.back, activity.start, list(activity.order))
                activity.toggle_chat()
                activity.take(first + [step("alpha", "Fresh", 20)])
                screen, _ = paint(pane, rows, activity, preview_open=True)
                self.assertEqual(words(block(screen.lines(), " alpha")), ["Old8", "Fresh"])
                self.assertFalse(activity.ready or activity.shown)
                screen, _ = paint(pane, rows, activity)
                self.assertEqual(words(block(screen.lines(), " alpha")), ["Old8", "Fresh"])
                self.assertFalse(activity.ready or activity.shown, "P and the brackets have nothing to act on")
                self.assertEqual((activity.mode, activity.held, activity.back, activity.start, activity.order), kept)
                activity.toggle_chat()
                screen, _ = paint(pane, rows, activity)
                self.assertIn("paused · 2 newer", screen.text())
                self.assertNotIn("Fresh", screen.text())


def painted(screen, size):
    height, width = size
    cells = [[" "] * width for _ in range(height)]
    for call in screen.addstr.call_args_list:
        y, x, text = call.args[:3]
        cells[y][x:x + len(text)] = text
    screen.addstr.reset_mock()
    return ["".join(line).rstrip() for line in cells]


def chosen(frame):
    return next(line for line in frame if line.startswith("›"))


def chosen_name(frame, names):
    return next(name for name in names if f" {name} " in chosen(frame))


def feed_part(frame, lines=6):
    top = next(y for y, line in enumerate(frame) if "─ Activity" in line)
    return frame[top:top + lines]


class SelectedChatTests(unittest.TestCase):
    """The view each launch starts with: messages under the selected chat only."""

    def test_only_the_selected_chat_has_lines_and_they_follow_the_selection(self):
        rows = [chat("alpha"), chat("beta", status="idle"), chat("empty")]
        events = turn("alpha") + turn("beta", 5)
        for pane in PANES:
            for selected, name, expected in ((0, " alpha", ["AskALPHA", "LatestALPHA"]),
                                             (1, " beta", ["AskBETA", "LatestBETA"]), (2, " empty", [])):
                with self.subTest(module=pane.__name__, selected=selected):
                    screen, hits = paint(pane, rows, feed(pane, events, "selected"), selected=selected)
                    lines = screen.lines()
                    self.assertEqual(words(message_lines(lines)), expected)
                    self.assertEqual(words(block(lines, name)), expected)
                    self.assertEqual(sorted(hits.values()), [0, 1, 2], "messages are not targets")
                    self.assertIn("c:chat on", screen.text())

    def test_a_selected_run_shows_no_lines_and_runs_keep_their_place_between_chats(self):
        rows = [chat(f"c{n}") for n in range(4)]
        events = [event for n in range(4) for event in turn(f"c{n}")]
        runs = [dict(key=f"run{n}", name=f"run{n}", status="done", section="finished") for n in range(20)]
        records = {run["key"]: dict(done=1, total=1, repo="/r", run_id=run["key"]) for run in runs}
        pages = dict(agents=rows, runs=runs, alerts=[], failures=[])
        for pane in PANES:
            for height in range(18, 50):
                with self.subTest(module=pane.__name__, height=height):
                    places = []
                    for selected in (0, 1, 3, 4):
                        screen = Screen(height, 80)
                        with patch.object(pane, "paint_window", return_value={}):
                            hits, _, _ = pane.draw(screen, rows + runs, selected, records, "", "", {}, pages, "agents",
                                                   {}, autometta_available=False,
                                                   activity=feed(pane, events, "selected"))
                        shown = len(message_lines(screen.lines()))
                        self.assertIn(shown, (0,) if selected == 4 else (2,) if height > 20 else (0, 1, 2))
                        self.assertEqual(sum(i < 4 for i in hits.values()), 4, "no chat gives way")
                        places.append({y: i for y, i in hits.items() if i >= 4})
                    self.assertEqual(places[0], places[1])
                    self.assertEqual(places[0], places[2])

    def test_tiny_and_narrow_panes_drop_the_lines_and_keep_every_row(self):
        rows = [chat("alpha"), chat("beta")]
        for pane in PANES:
            for height, width in ((5, 80), (7, 80), (34, 8)):
                with self.subTest(module=pane.__name__, height=height, width=width):
                    screen, hits = paint(pane, rows, feed(pane, turn("alpha"), "selected"), height=height, width=width)
                    self.assertEqual(message_lines(screen.lines()), [])
                    self.assertEqual(sorted(hits.values()), [0, 1])


class ChatKeyTests(unittest.TestCase):
    def run_keys(self, pane, keys, rows, reads, *, size=(34, 100), runs=(), records=None, cards=()):
        """Run the dashboard over `keys`. TICK passes the refresh interval, a (height, width) pair
        resizes the pane in place and a string clicks the first line showing it."""
        screen, mouse = Mock(), Mock()
        size = list(size)
        screen.getmaxyx.side_effect = lambda: tuple(size)
        frames = []
        pressed = iter(keys)
        clock = [time.monotonic()]

        def read_key():
            frames.append(painted(screen, size))
            key = next(pressed)
            if key == TICK:
                clock[0] += 3
                return -1
            if isinstance(key, tuple):
                size[:] = key
                return curses.KEY_RESIZE
            if isinstance(key, str):
                y = next(y for y, line in enumerate(frames[-1]) if key in line)
                mouse.return_value = (0, 6, y, 0, curses.BUTTON1_CLICKED)
                return curses.KEY_MOUSE
            return key

        def paint_preview(panes, caller, top, height, width, previous):
            target = next(iter(panes))[0]
            screen.addstr(top, 0, f"Live preview {target}")
            screen.addstr(top + height - 1, 0, "Preview bottom")
            return {}

        screen.getch.side_effect = read_key
        reader = Mock(side_effect=reads)
        pages = dict(agents=rows, runs=list(runs), alerts=[], failures=[], finished=[])
        with patch.object(pane.curses, "curs_set"), patch.object(pane.curses, "mousemask"), \
             patch.object(pane.curses, "getmouse", new=mouse), \
             patch.object(pane, "terminal_palette", return_value={}), \
             patch.object(pane, "dashboard_snapshot", return_value=(pages, dict(records or {}), "")), \
             patch.object(pane, "tmux_sessions", return_value=({}, set())), \
             patch.object(pane, "read_quota", return_value=()), \
             patch.object(pane, "run_card_rows", return_value=(list(cards), None)), \
             patch.object(pane, "paint_window", side_effect=paint_preview), \
             patch.object(pane, "read_activity", reader), \
             patch.object(pane.time, "monotonic", side_effect=lambda: clock[0]):
            pane.run_dashboard(screen, pane.Settings(autometta=False), Mock(refresh=Mock(return_value=(0, ""))))
        return frames, reader

    def test_c_in_preview_toggles_messages_above_the_live_selected_pane(self):
        rows = [chat("alpha"), chat("beta", status="idle")]
        for i, row in enumerate(rows):
            row["preview"] = dict(attached="1", windows={str(i): (f"%{i}", 0, 0, 80, 24)})
        for pane in PANES:
            for order in ("lc", "cl"):
                with self.subTest(module=pane.__name__, order=order):
                    keys = list(map(ord, order + "jcchcq"))
                    events = turn("alpha") + turn("beta", 5)
                    frames, reader = self.run_keys(pane, keys, rows, [events, events])
                    plain, first, both, moved, hidden, again, closed, final = frames
                    self.assertEqual(reader.call_count, 1)
                    self.assertTrue(all("─ Activity" not in " ".join(frame) for frame in frames))
                    self.assertEqual(len(message_lines(first)), 4 if order == "cl" else 2)
                    self.assertEqual("Live preview %0" in first, order == "lc")
                    self.assertEqual(words(message_lines(hidden)), ["AskBETA", "LatestBETA"])
                    self.assertEqual(words(message_lines(plain)), ["AskALPHA", "LatestALPHA"])
                    self.assertEqual(words(message_lines(final)), ["AskBETA", "LatestBETA"])
                    self.assertIn("Live preview %1", hidden)
                    if order == "lc":
                        self.assertEqual(first.index("Live preview %0"), hidden.index("Live preview %1"))
                        self.assertEqual(first.index("Preview bottom"), hidden.index("Preview bottom"))
                    for frame, target in ((both, "%0"), (moved, "%1"), (again, "%1")):
                        self.assertEqual(len(message_lines(frame)), 4)
                        self.assertEqual(words(block(frame, " beta")), ["AskBETA", "LatestBETA"])
                        top = frame.index("Live preview " + target)
                        self.assertTrue(all(not line for line in frame[top + 1:frame.index("Preview bottom")]))
                        self.assertGreater(top, max(i for i, line in enumerate(frame) if "LatestBETA" in line))
                    self.assertIn("beta", chosen(moved))
                    self.assertNotIn("Live preview", " ".join(closed))
                    self.assertEqual(len(message_lines(closed)), 4)
                    self.assertIn("beta", chosen(final))

    def test_moving_in_preview_shows_the_selected_turn_without_moving_the_preview(self):
        rows = [chat("alpha"), chat("beta"), chat("gamma")]
        for i, row in enumerate(rows):
            row["preview"] = dict(attached="1", windows={str(i): (f"%{i}", 0, 0, 80, 24)})
        events = turn("alpha") + [step("beta", "OnlyBETA", 5)]
        for pane in PANES:
            for size in ((20, 80), (34, 100), (60, 160)):
                with self.subTest(module=pane.__name__, size=size):
                    frames, _ = self.run_keys(pane, list(map(ord, "ljjq")), rows, [events], size=size)
                    tops = [next(y for y, line in enumerate(frame) if "Live preview" in line) for frame in frames[1:]]
                    self.assertEqual(len(set(tops)), 1)
                    for frame in frames[1:]:
                        self.assertGreaterEqual(frame.index("Preview bottom") - tops[0] + 1, 6)
                    if size[0] > 20:
                        self.assertEqual([words(message_lines(frame)) for frame in frames[1:]],
                                         [["AskALPHA", "LatestALPHA"], ["OnlyBETA"], []])

    def test_selected_turn_has_a_blank_line_under_it_when_there_is_room(self):
        rows = [chat("alpha"), chat("beta")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frames, _ = self.run_keys(pane, [ord("q")], rows, [turn("alpha") + turn("beta", 5)])
                frame = frames[0]
                reply = next(y for y, line in enumerate(frame) if "LatestALPHA" in line)
                self.assertEqual(frame[reply + 1].strip(), "")
                self.assertIn("beta", frame[reply + 2])

    def test_preview_survives_when_chat_lines_shrink_and_return(self):
        rows = [chat("alpha"), chat("beta")]
        rows[0]["preview"] = dict(attached="1", windows={"0": ("%0", 0, 0, 80, 24)})
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [curses.KEY_RIGHT, ord("c"), (14, 80), (117, 159), ord("q")]
                frames, _ = self.run_keys(pane, keys, rows, [turn("alpha") + turn("beta", 5)])
                small, large = frames[-2:]
                for frame in (small, large):
                    self.assertIn("Live preview %0", frame)
                    self.assertGreaterEqual(frame.index("Preview bottom") - frame.index("Live preview %0") + 1, 6)
                    self.assertIn("alpha", chosen(frame))
                self.assertEqual(message_lines(small), [])
                self.assertEqual(len(message_lines(large)), 4)

    def test_entering_from_off_reads_one_fresh_snapshot_and_moving_reads_nothing(self):
        rows = [chat("alpha"), chat("beta")]
        reads = [turn("alpha"), [*turn("alpha"), *turn("beta", 10)], [*turn("alpha"), *turn("beta", 10)]]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [ord("V"), ord("V"), ord("V"), TICK, ord("c"), ord("j"), ord("k"), ord("j"), ord("c"), ord("q")]
                frames, reader = self.run_keys(pane, keys, rows, reads)
                off, entered, down, up, down_again, left = frames[4:]
                self.assertEqual(reader.call_count, 2, "one read on entry from off and none per move")
                self.assertEqual(message_lines(off), [])
                self.assertNotIn("─ Activity", " ".join(off))
                self.assertEqual(words(block(entered, " beta")), ["AskBETA", "LatestBETA"])
                self.assertIn("t:tree  c:chat off", entered[0])
                self.assertEqual([chosen_name(frame, ("alpha", "beta")) for frame in (entered, down, up, down_again)],
                                 ["alpha", "beta", "alpha", "beta"])
                self.assertEqual(message_lines(left), [])
                self.assertIn("t:tree  c:chat on", left[0])
                self.assertNotIn("c:chat off", " ".join(left))
                self.assertIn("beta", chosen(left))

    def test_a_refresh_brings_new_messages_into_the_chat_view(self):
        rows = [chat("alpha")]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                frames, reader = self.run_keys(pane, [ord("c"), TICK, ord("q")], rows,
                                               [turn("alpha"), [*turn("alpha"), step("alpha", "NewestALPHA", 9)]])
                self.assertEqual(words(block(frames[1], " alpha")), ["AskALPHA", "LatestALPHA"])
                self.assertEqual(words(block(frames[2], " alpha")), ["AskALPHA", "NewestALPHA"])
                self.assertEqual(reader.call_count, 2)

    def test_v_in_the_chat_view_returns_to_the_saved_view_then_steps_once(self):
        rows = [chat("alpha"), chat("beta", status="idle")]
        events = [step("alpha", "ReplyALPHA"), step("beta", "ReplyBETA", 1)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [ord("V"), ord("c"), ord("V"), ord("V"), ord("V"), ord("V"), ord("V"), ord("q")]
                frames, _ = self.run_keys(pane, keys, rows, [events] * 4)
                plain, feed_view, chat_view, inline, off, default, back, again = frames
                self.assertNotIn("─ Activity", " ".join(plain))
                self.assertIn("─ Activity", " ".join(feed_view))
                self.assertEqual(len(message_lines(chat_view)), 2)
                self.assertIn("Activity: messages under working chats", inline[-1])
                self.assertEqual([line.split()[1] for line in message_lines(inline)], ["ReplyALPHA"])
                self.assertIn("Activity: off", off[-1])
                self.assertEqual(message_lines(off), [])
                self.assertIn("Activity: messages under the selected chat", default[-1])
                self.assertEqual(words(message_lines(default)), ["ReplyALPHA"])
                self.assertIn("─ Activity", " ".join(back))
                self.assertIn("Activity: messages under working chats", again[-1])

    def test_p_and_the_brackets_act_on_the_feed_only_and_a_second_c_restores_its_pause_and_scroll(self):
        rows = [chat("alpha"), chat("beta")]
        first = [step("alpha", f"Old{n}", n) for n in range(30)]
        later = first + [step("beta", "FreshBETA", 40)]
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [ord("V"), ord("P"), ord("["), ord("["), ord("c"), ord("P"), ord("["), ord("]"), TICK, ord("c"),
                        ord("]"), ord("q")]
                frames, _ = self.run_keys(pane, keys, rows, [first, later, later])
                scrolled, entered, pause, older, newer, ticked, restored, stepped = frames[4:]
                self.assertIn("paused · 2 newer", " ".join(scrolled))
                for frame in (entered, pause, older, newer):
                    self.assertEqual(frame[:20], entered[:20])
                    self.assertEqual(words(block(frame, " alpha")), ["Old28", "Old29"])
                    self.assertNotIn("─ Activity", " ".join(frame))
                self.assertEqual(words(block(ticked, " beta")), ["FreshBETA"])
                self.assertEqual(feed_part(restored), feed_part(scrolled), "the feed returns as it was left")
                self.assertEqual(restored[:3], scrolled[:3])
                self.assertNotIn("FreshBETA", " ".join(restored))
                self.assertIn("paused · 1 newer", " ".join(stepped))

    def test_clicks_enter_and_n_act_on_agent_rows_and_messages_are_not_targets(self):
        rows = [chat("alpha"), chat("beta"), chat("gamma")]
        events = [event for key in ("alpha", "beta", "gamma") for event in turn(key)]
        for pane in PANES:
            with self.subTest(module=pane.__name__), \
                 patch.object(pane, "focus_session", return_value="") as jump, \
                 patch.object(pane, "split_session", return_value="") as split:
                keys = [ord("c"), " gamma", "AskBETA", " beta", 10, ord("n"), ord("g"), TICK, ord("G"), ord("k"),
                        ord("q")]
                frames, _ = self.run_keys(pane, keys, rows, [events] * 12)
                plain = frames[0]
                self.assertEqual([chosen_name(frame, ("alpha", "beta", "gamma")) for frame in frames],
                                 ["alpha", "alpha", "gamma", "gamma", "beta", "beta", "beta", "alpha", "alpha", "gamma",
                                  "beta"])
                self.assertEqual(jump.call_args.args[0]["key"], "beta")
                self.assertEqual(split.call_args.args[0]["key"], "beta")
                self.assertNotIn("[1]", plain[0])
                for frame in frames[1:]:
                    self.assertEqual([len(block(frame, f" {name}")) for name in ("alpha", "beta", "gamma")], [2, 2, 2])
                    self.assertEqual(sum(line.startswith("›") for line in frame), 1)

    def test_rows_are_numbered_and_a_count_moves_only_with_a_jump_key(self):
        rows = [chat("alpha"), chat("beta"), chat("gamma")]
        live = dict(key="live", name="project · 02", status="worker", section="runs", waiting=False)
        records = dict(live=dict(repo="/project", run_id="run-x", stage="02-b", card_ids=("01-a", "02-b")))
        names = ("alpha", "beta", "gamma", "project")
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [ord(key) for key in "2G3gg4G1ggq"]
                frames, _ = self.run_keys(pane, keys, rows, [[]] * 12, runs=[live], records=records)
                for label in (" alpha (1)", " beta (2)", " gamma (3)", " project · 2 cards (4)"):
                    self.assertTrue(any(label in line for line in frames[0]), label)
                self.assertFalse(any("[1]" in line or "[2]" in line for line in frames[0]))
                # A digit alone selects nothing, the run included; 2G, 3gg, 4G and 1gg each land on that row.
                self.assertEqual([chosen_name(frame, names) for frame in frames],
                                 ["alpha", "alpha", "beta", "beta", "gamma", "gamma", "gamma", "project", "project",
                                  "alpha", "alpha"])

    def test_a_resize_in_place_refits_the_layout_and_keeps_autometta_rows_and_the_selection(self):
        rows = [chat(f"c{n}") for n in range(6)] + [chat("quiet", status="idle")]
        events = [event for n in range(6) for event in turn(f"c{n}")]
        live = dict(key="live", name="project · 02", status="worker", section="runs", waiting=False)
        records = dict(live=dict(repo="/project", run_id="run-x", stage="02-b", card_ids=("01-a", "02-b")))
        cards = [dict(id=card, state=state, total=None, percent=None, attempts=0, path=f"cards/{card}.md",
                      objective=f"Objective of {card}.") for card, state in (("01-a", "completed"), ("02-b", "pending"))]
        sizes = ((60, 100), (30, 100), (25, 100), (22, 100), (21, 100), (20, 100), (17, 70), (38, 70))
        expected = ([2] * 6, [2, 2, 2, 2, 1, 1], [0, 0, 2, 0, 0, 0], [0, 0, 2, 0, 0, 0], [0, 0, 1, 0, 0, 0],
                    [0] * 6, [0] * 6, [2] * 6)
        for pane in PANES:
            with self.subTest(module=pane.__name__):
                keys = [ord("j"), ord("j"), ord("c"), ord("x"), *sizes[1:], ord("q")]
                frames, reader = self.run_keys(pane, keys, rows, [events] * 3, size=sizes[0], runs=[live],
                                               records=records, cards=cards)
                plain = frames[2]
                for frame, counts, size in zip(frames[4:], expected, sizes):
                    with self.subTest(size=size):
                        self.assertEqual([len(block(frame, f" c{n}")) for n in range(6)], counts)
                        self.assertIn(" c2", chosen(frame))
                        self.assertEqual(len(frame), size[0])
                        for needle in ("─ Autometta", "project · 2 cards (8)", "01-a", "02-b"):
                            self.assertTrue(any(needle in line for line in frame), needle)
                        for n in range(6):
                            self.assertTrue(any(f" c{n}" in line for line in frame))
                        if counts[2] == 2:
                            self.assertEqual(words(block(frame, " c2")), ["AskC2", "LatestC2"])
                        if counts[2] == 1:
                            self.assertEqual(words(block(frame, " c2")), ["LatestC2"])
                self.assertEqual(reader.call_count, 1, "a resize reads nothing")
                for frame in (frames[4], frames[-1]):
                    self.assertIn("t:tree  c:chat off", frame[0])
                self.assertFalse(any("c:chat off" in line for line in plain))


if __name__ == "__main__":
    unittest.main()

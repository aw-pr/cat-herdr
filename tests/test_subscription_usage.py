import curses
import json
import os
import stat
import sys
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

import als_pane as checkout_pane
from src.cat_herdr import als_pane, native, subscription_usage as quota
from src.cat_herdr.config import Settings
from src.cat_herdr.usage import session_usage

FAKE_CODEX = """
import json
import os
import sys
import time
from pathlib import Path

root = Path(__file__).parent
mode = (root / "mode").read_text()
(root / "pid").write_text(str(os.getpid()))
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    with (root / "calls").open("a") as calls:
        print(method, file=calls)
    if method == "initialize":
        if mode == "stalled":
            time.sleep(30)
        result = {"userAgent": "fixture"}
    elif method == "initialized":
        continue
    elif method == "account/read":
        assert request["params"] == {"refreshToken": False}
        email = "first" if mode == "notification" else mode
        result = {"account": {"type": "chatgpt", "email": email + "@fixture.invalid", "planType": "plus"}}
    elif method == "account/rateLimits/read":
        if mode == "changed":
            time.sleep(30)
        if mode == "notification":
            print(json.dumps({"method": "account/updated", "params": {"authMode": "apikey"}}), flush=True)
        base = {"limitId": "codex", "primary": {"usedPercent": 23, "windowDurationMins": 10080}}
        other = {"limitId": "other", "limitName": "Fast model",
                 "primary": {"usedPercent": 61, "windowDurationMins": 300}}
        result = {"rateLimits": base, "rateLimitsByLimitId": {"codex": base, "other": other}}
    else:
        raise AssertionError("unexpected request")
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
"""


def header(collector, width=100, now=None):
    return "".join(text for text, _ in als_pane.subscription_header(collector, width, {}, now=now))


class HeaderTests(unittest.TestCase):
    def test_ordinary_windows_win_and_only_percentages_and_stale_age_are_styled(self):
        now = 2_000_000_000
        collector = quota.SubscriptionUsage()
        collector.codex = quota.Provider("", (
            quota.Window(300, 95, now + 7200, now, "Fast model"),
            quota.Window(300, 69.6, now + 3600, now, "codex"),
            quota.Window(10080, 70, now + 36000, now - 360, "codex"),
        ))
        palette = {curses.COLOR_BLUE: 1 << 8, "orange": 2 << 8, curses.COLOR_RED: 3 << 8}
        spans = als_pane.subscription_header(collector, 140, palette, now=now)
        self.assertEqual([(text, style) for text, style in spans if style],
                         [("69.6%", 1 << 8), ("70%", 2 << 8), ("6m ago", curses.A_DIM)])
        self.assertIn("Codex session 69.6% · 1h 0m left · week 70% · 10h 0m left · 6m ago", header(collector, now=now))
        self.assertIn("59m left", header(collector, now=now + 1))

    def test_narrow_header_keeps_age_and_prefers_claude_ties_including_zero(self):
        now = 2_000_000_000
        collector = quota.SubscriptionUsage()
        claude = quota.Provider("", (quota.Window(300, 0, now + 8040, now - 360),))
        codex = quota.Provider("", (quota.Window(10080, 0, None, now),))
        collector.claude, collector.codex = claude, codex
        self.assertEqual(header(collector, 25, now), "Claude 0% 2h 14m 6m ago")
        collector.claude = quota.Provider("awaiting Claude reading (CLI missing)")
        self.assertEqual(header(collector, 25, now), "Codex wk 0%")
        self.assertEqual(header(collector, 5, now), "U det")

    def test_fits_by_terminal_cells_with_a_wide_status(self):
        now = 2_000_000_000
        collector = quota.SubscriptionUsage()
        collector.claude = quota.Provider("Claude 確認")
        collector.codex = quota.Provider("", (quota.Window(300, 8, None, now),))
        self.assertEqual(header(collector, 23, now), "Claude 確認    Codex 8%")
        self.assertEqual(header(collector, 22, now), "Codex 8%")


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(TemporaryDirectory()))
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.config = self.home / "config/cat-herdr/config.toml"
        self.config.parent.mkdir(parents=True)
        stack.enter_context(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": str(self.bin), "CODEX_HOME": str(self.home / "codex"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "XDG_STATE_HOME": str(self.home / "state"),
        }, clear=True))

    def opt_in(self, enabled=True):
        self.config.write_text(f"[integrations]\nsubscription_usage = {str(enabled).lower()}\n")

    def feed(self, event):
        stdout, stderr = StringIO(), StringIO()
        with patch("sys.stdin", StringIO(json.dumps(event))), redirect_stdout(stdout), redirect_stderr(stderr):
            native.statusline_claude()
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

    def fake_codex(self, mode):
        path = self.bin / "codex"
        path.write_text(f"#!{sys.executable}\n" + FAKE_CODEX)
        path.chmod(0o700)
        (self.bin / "mode").write_text(mode)

    def wait_until(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("fixture did not reach its expected state")
            time.sleep(0.01)

    def calls(self):
        path = self.bin / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def assert_reaped(self):
        pid = int((self.bin / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def dashboard(self, pane, screen, runs=()):
        pages = dict(agents=[], all_agents=[], runs=list(runs), failures=[], alerts=[])
        records = {row["key"]: {} for row in runs}
        autosave = Mock()
        autosave.refresh.return_value = 0, ""
        screen.erase.side_effect = screen.addstr.reset_mock
        with ExitStack() as stack:
            for obj, name, value in (
                (curses, "curs_set", None), (curses, "mousemask", None), (curses, "has_colors", False),
                (pane, "dashboard_snapshot", (pages, records, "")), (pane, "tmux_sessions", ({}, False)),
                (pane.saved, "DashboardAutosave", autosave),
            ):
                stack.enter_context(patch.object(obj, name, return_value=value))
            pane.run(screen, Settings(subscription_usage=True))

    def frame(self, screen):
        height, width = screen.getmaxyx.return_value
        rows = [[" "] * width for _ in range(height)]
        for call in screen.addstr.call_args_list:
            y, x, label = call.args[:3]
            self.assertTrue(0 <= y < height)
            self.assertTrue(0 <= x and x + len(label) <= width)
            rows[y][x:x + len(label)] = label
        screen.addstr.reset_mock()
        return ["".join(row).rstrip() for row in rows]

    def test_disabled_receiver_preserves_chat_context_and_does_not_store_quota(self):
        sid = "fixture-session-id"
        self.opt_in(False)
        self.feed({"session_id": sid, "context_window": {"remaining_percentage": 54},
                   "rate_limits": {"five_hour": {"used_percentage": 88}}})
        self.opt_in()
        collector = quota.SubscriptionUsage()
        collector.poll()
        collector.read_statusline()
        self.assertIn("awaiting Claude reading", "\n".join(collector.detail()))
        self.assertNotIn("88%", header(collector))
        self.assertFalse(quota.claude_path().exists())
        self.assertEqual(session_usage({"source": "cc", "harness_session_id": sid}).remaining, 54)

    def test_stale_claude_feed_refreshes_from_weekly_only_subscription(self):
        self.opt_in()
        old = quota.time.time() - 600
        with patch.object(quota.time, "time", return_value=old):
            self.feed({"rate_limits": {"five_hour": {"used_percentage": 95},
                                      "seven_day": {"used_percentage": 51}}})
        result = ("You are currently using your subscription to power your Claude Code usage\n"
                  "Current week (all models): 3% used · day 5 of 7 · resets Dec 21 at 12am (Europe/London)\n"
                  "Current week (Fable): 7% used")
        path = self.bin / "claude"
        path.write_text(f"#!{sys.executable}\nimport sys, os\n"
                        "assert sys.argv[1:3] == ['-p', '/usage'] and 'ANTHROPIC_API_KEY' not in os.environ\n"
                        "assert os.environ.get('USER') == 'fixture-user'\n"
                        f"print({json.dumps({'result': result})!r})\n")
        path.chmod(0o700)
        collector = quota.SubscriptionUsage()
        self.addCleanup(collector.close)
        with patch.dict(os.environ, USER="fixture-user", ANTHROPIC_API_KEY="fixture"):
            collector.poll()
            self.wait_until(lambda: not collector.refreshing)
        self.assertEqual([(w.minutes, w.percent) for w in quota.read_claude()], [(10080, 3)])
        self.assertEqual(quota.claude_usage(result, 1797611027)["seven_day"]["resets_at"], 1797811200)
        next_year = result.replace("Dec 21 at", "Jan 4, 2027 at")
        self.assertNotEqual(next_year, result)
        self.assertEqual(quota.claude_usage(next_year, 1798463280)["seven_day"]["resets_at"], 1799020800)
        self.assertEqual(quota.claude_usage("Current week (all models): 51% used", old), {})
        self.assertEqual(quota.claude_usage(result.replace("3%", "101%"), old), {})

    def test_claude_fresh_stale_zero_missing_reset_and_private_schema(self):
        self.opt_in()
        now = int(time.time())
        payload = {"session_id": "fixture-session-id", "email": "private@fixture.invalid",
                   "title": "private title", "rate_limits": {
                       "five_hour": {"used_percentage": 0, "account": "private account"},
                       "seven_day": {"used_percentage": 61, "resets_at": now + 3600},
                   }}
        with patch.object(quota.time, "time", return_value=now):
            self.feed(payload)
        path = quota.claude_path()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text()), {"five_hour": [0, None, now],
                                                       "seven_day": [61, now + 3600, now]})
        self.assertFalse(native.db_path().exists())
        collector = quota.SubscriptionUsage()
        collector.poll()
        collector.read_statusline()
        self.assertIn("Claude session 0% · week 61% · 1h 0m left", header(collector, now=now))
        self.assertEqual(header(collector, now=now).count("left"), 1)
        fresh = "\n".join(collector.detail(now))
        self.assertIn("Reset: unknown", fresh)
        self.assertNotIn("stale", fresh)
        self.assertIn("Claude session 0% · week 61% · 54m left · 5m ago", header(collector, now=now + 301))
        self.assertIn("Claude session 0%", header(collector, now=now + 3600))
        self.assertNotIn("61%", header(collector, now=now + 3600))
        stale = "\n".join(collector.detail(now + 301))
        self.assertIn("0% used · stale", stale)
        self.assertIn("61% used · stale", stale)
        self.assertIn("7d · expired", "\n".join(collector.detail(now + 3600)))
        with patch.object(quota.time, "time", return_value=now + 302):
            self.feed({"rate_limits": {"five_hour": {"used_percentage": 11}}})
        collector.read_statusline()
        self.assertIn("Claude session 11%", header(collector, now=now + 302))
        self.assertNotIn("61%", "\n".join(collector.detail(now + 302)))

    def test_claude_withholds_malformed_and_non_subscription_windows(self):
        self.opt_in()
        self.feed({"rate_limits": {"spend_limit": {"used_percentage": 4},
                                   "five_hour": {"used_percentage": True},
                                   "seven_day": {"used_percentage": 102}}})
        self.assertFalse(quota.claude_path().exists())
        self.feed({"rate_limits": {"five_hour": {"used_percentage": float("nan")},
                                   "seven_day": {"used_percentage": 20, "resets_at": "invalid"}}})
        self.assertFalse(quota.claude_path().exists())
        self.feed({"rate_limits": {"five_hour": [], "seven_day": {"used_percentage": 20}}})
        windows = quota.read_claude()
        self.assertEqual([(item.duration(), item.percent) for item in windows], [("7d", 20)])

    def test_runs_selection_footer_scroll_and_short_screen(self):
        runs = [dict(key=name, name=name, status="working", section="runs") for name in ("first", "second")]
        for pane in (checkout_pane, als_pane):
            with self.subTest(pane=pane.__name__):
                screen = Mock()
                screen.getmaxyx.return_value = (5, 34)

                def replay():
                    yield ord("r")
                    yield ord("j")
                    selected = self.frame(screen)
                    self.assertTrue(selected[1].startswith("RUNS"), selected)
                    self.assertTrue(any(line.startswith("›") and "second" in line for line in selected))
                    self.assertEqual(selected[0], "U details")
                    self.assertIn("? Help", selected[-1])
                    yield ord("U")
                    detail = self.frame(screen)
                    self.assertIn("Subscription usage", detail[0])
                    self.assertIn("scroll", detail[-1])
                    yield curses.KEY_END
                    self.assertIn("Codex", "\n".join(self.frame(screen)))
                    yield 27
                    self.assertEqual(self.frame(screen), selected)
                    screen.getmaxyx.return_value = (4, 34)
                    yield -1
                    short = self.frame(screen)
                    self.assertTrue(short[0].startswith("RUNS"), short)
                    self.assertNotIn("U details", "\n".join(short))
                    self.assertIn("? Help", short[-1])
                    yield ord("U")
                    self.assertIn("Subscription usage", self.frame(screen)[0])
                    yield 27
                    screen.getmaxyx.return_value = (40, 120)
                    yield ord("?")
                    help_frame = self.frame(screen)
                    self.assertIn("Runs Help", help_frame[0])
                    self.assertRegex("\n".join(help_frame),
                                     r"(?m)^ +U +open subscription usage details when enabled in Settings$")
                    yield 27
                    yield ord("q")

                keys = replay()
                screen.getch.side_effect = keys
                self.dashboard(pane, screen, runs)
                with self.assertRaises(StopIteration):
                    next(keys)

    def test_two_codex_buckets_and_confirmed_account_change(self):
        self.fake_codex("first")
        collector = quota.SubscriptionUsage()
        self.addCleanup(collector.close)
        collector.poll()
        self.wait_until(lambda: not collector.refreshing)
        observed = "\n".join(collector.detail())
        self.assertEqual(observed.count("23%"), 1)
        self.assertIn("codex · 7d · 23% used", observed)
        self.assertIn("Fast model · 5h · 61% used", observed)
        self.assertIn("Codex session 61% · week 23%", header(collector))
        self.assertNotIn("@fixture.invalid", observed)
        (self.bin / "mode").write_text("changed")
        collector.poll()
        self.assertEqual(self.calls().count("initialize"), 1)
        collector._refresh_at = time.monotonic()
        collector.poll()
        self.wait_until(lambda: self.calls().count("account/rateLimits/read") == 2)
        self.assertEqual(collector.codex.status, "checking rate limits")
        self.assertNotIn("23%", "\n".join(collector.detail()))
        self.assertNotIn("61%", header(collector))
        collector.close()
        self.assert_reaped()

    def test_stalled_process_times_out_and_refresh_is_throttled(self):
        self.fake_codex("stalled")
        collector = quota.SubscriptionUsage()
        self.addCleanup(collector.close)
        self.assertEqual(quota.PROBE_TIMEOUT, 10)
        with patch.object(quota, "PROBE_TIMEOUT", 0.5):
            start = time.monotonic()
            collector.poll()
            self.wait_until(lambda: "initialize" in self.calls())
            collector.poll()
            self.wait_until(lambda: not collector.refreshing)
            self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(collector.codex.status, "unavailable")
        collector.poll()
        self.assertEqual(self.calls(), ["initialize"])
        self.assert_reaped()

    def test_codex_discards_cached_windows_on_account_update_during_probe(self):
        self.fake_codex("first")
        collector = quota.SubscriptionUsage()
        self.addCleanup(collector.close)
        collector.poll()
        self.wait_until(lambda: not collector.refreshing)
        self.assertTrue(collector.codex.windows)
        (self.bin / "mode").write_text("notification")
        collector._refresh_at = time.monotonic()
        collector.poll()
        self.wait_until(lambda: not collector.refreshing)
        self.assertFalse(collector.codex.windows)
        self.assertEqual(collector.codex.status, "unavailable")

    def test_child_environment_filters_relative_paths_and_connector_overrides(self):
        project = self.home / "project"
        project.mkdir()
        untrusted = project / "codex"
        untrusted.write_text("fixture")
        untrusted.chmod(0o700)
        self.fake_codex("first")
        with patch("os.getcwd", return_value=str(project)), patch.dict(os.environ, {
            "PATH": os.pathsep.join(("", ".", "relative", str(project), str(self.bin))),
            "XDG_CACHE_HOME": "relative-cache", "XDG_DATA_HOME": str(self.home / "data"),
            "OPENAI_BASE_URL": "untrusted endpoint", "CODEX_API_KEY": "private key",
        }):
            env = quota.child_environment()
            self.assertEqual(env["PATH"], str(self.bin))
            self.assertEqual(env["XDG_DATA_HOME"], str(self.home / "data"))
            self.assertNotIn("XDG_CACHE_HOME", env)
            self.assertNotIn("OPENAI_BASE_URL", env)
            self.assertNotIn("CODEX_API_KEY", env)
            self.assertEqual(quota.provider_cli("codex", env), str(self.bin / "codex"))

    def test_back_and_quit_interrupt_an_in_flight_stalled_refresh(self):
        self.fake_codex("stalled")
        screen = Mock()
        screen.getmaxyx.return_value = (12, 34)

        def replay():
            self.wait_until(lambda: "initialize" in self.calls())
            self.frame(screen)
            yield ord("U")
            self.assertIn("Subscription usage", self.frame(screen)[0])
            yield 27
            self.assertIn("U details", self.frame(screen)[0])
            yield ord("q")

        screen.getch.side_effect = replay()
        start = time.monotonic()
        self.dashboard(als_pane, screen)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(self.calls(), ["initialize"])
        self.assert_reaped()


if __name__ == "__main__":
    unittest.main()

import contextlib
import io
import json
import unittest
from types import SimpleNamespace

if __package__:
    from . import _isolated_environment
    from . import test_saved, test_saves_browser
    from .test_saved import A, B, C, D
else:
    import _isolated_environment
    import test_saved
    import test_saves_browser
    from test_saved import A, B, C, D

from cat_herdr import saved


class NameClashTests(test_saved.RestoreTests):
    def plan(self):
        return saved.restore_plan([], {})

    def seed_three(self):
        self.seed([self.chat("claude", A, "web", "a", "alpha"), self.chat("claude", B, "web", "b", "bravo"),
                   self.chat("claude", C, "api", "c", "charlie"), self.chat("claude", D, "fresh", "a", "kilo")])

    def test_clashes_are_the_existing_sessions_in_file_order(self):
        self.seed_three()
        self.tmux(sessions={"api", "web"})
        self.assertEqual(saved.clashing_sessions(self.plan()), ["web", "api"])

    def test_a_running_chat_is_not_a_clash(self):
        self.seed([self.chat("claude", A, "web", "a", "alpha"), self.chat("claude", D, "fresh", "a", "kilo")])
        self.tmux(sessions={"web"})
        row, records = self.row("alpha", "cc", A, session="web")
        plan = saved.restore_plan([row], records)
        self.assertEqual(saved.clashing_sessions(plan), [])

    def test_new_names_skip_taken_and_reserved_names(self):
        self.seed([self.chat("claude", A, "web", "a", "alpha"), self.chat("claude", B, "web-3", "b", "bravo")])
        self.tmux(sessions={"web", "web-2"})
        plan = self.plan()
        self.assertEqual(saved.new_session_names(plan, ["web"], {"web", "web-2"}), {"web": "web-4"})

    def test_a_launcher_ending_stays_last_only_for_a_chat_saved_with_that_launcher(self):
        launchers = (("clf", "launch {base}"),)
        taken = {"jev-clf", "jev-2-clf", "jev"}
        marked = dict(tmux_session="jev-clf", launcher="clf")
        self.assertEqual(saved.numbered_name(marked, taken, launchers), "jev-3-clf")
        self.assertEqual(saved.numbered_name(dict(marked, launcher="zz"), taken, launchers), "jev-clf-2")
        self.assertEqual(saved.numbered_name(dict(tmux_session="jev-clf"), taken, launchers), "jev-clf-2")
        self.assertEqual(saved.numbered_name(dict(tmux_session="jev", launcher="clf"), {"jev"}, launchers), "jev-2")

    def test_a_rename_opens_under_the_new_name_and_changes_no_chat(self):
        self.seed_three()
        tmux = self.tmux(sessions={"web", "api"})
        plan = self.plan()
        before = self.path.read_text()
        saved.restore_chats(plan, {"web": "web-2"})
        made = [call for call in tmux.calls if call[1] in ("new-session", "new-window")]
        self.assertEqual([(call[1], call[call.index("-s" if call[1] == "new-session" else "-t") + 1]) for call in made],
                         [("new-session", "web-2"), ("new-window", "=web-2:"), ("new-window", "=api:"),
                          ("new-session", "fresh")])
        self.assertEqual(json_chats(self.path), json_chats_text(before))

    def test_without_renames_a_clash_opens_a_new_window_and_is_recorded(self):
        self.seed_three()
        tmux = self.tmux(sessions={"web"})
        plan = self.plan()
        saved.restore_chats(plan)
        self.assertEqual([chat["name"] for chat in plan["clashed"]], ["alpha", "bravo"])
        self.assertEqual([call[1] for call in tmux.calls if call[1] in ("new-session", "new-window")],
                         ["new-window", "new-window", "new-session", "new-session"])

    def test_the_command_line_warns_once_per_clashing_chat(self):
        self.seed_three()
        self.tmux(sessions={"web"})
        out = self.run_restore()
        self.assertEqual(out.count("warning: session web exists · opened as a new window in it"), 2)

    def test_dry_run_shows_exists_without_warning(self):
        self.seed_three()
        tmux = self.tmux(sessions={"web"})
        out = self.run_restore("-n")
        self.assertIn("exists", next(line for line in out.splitlines() if "alpha" in line))
        self.assertNotIn("exists", next(line for line in out.splitlines() if "kilo" in line))
        self.assertNotIn("warning", out)
        self.assertEqual(tmux.changes(), [])

    def run_restore(self, *args):
        pane = SimpleNamespace(session_snapshot=lambda *a, **k: ([], {}, ""),
                               dashboard_settings=lambda: SimpleNamespace(cctop=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            saved.restore_command(list(args), pane)
        return out.getvalue()


def json_chats(path):
    import json
    return json.loads(path.read_text())["chats"]


def json_chats_text(text):
    import json
    return json.loads(text)["chats"]


if __name__ == "__main__":
    unittest.main()


class PromptTests(test_saves_browser.SavedChatsPageTests):
    """The dashboard asks once per clashing session before it opens anything."""

    def seed_save(self):
        self.entry("newest", "manual", [self.chat(A, "web", "a", "one"), self.chat(B, "web", "b", "two"),
                                        self.chat(C, "fresh", "c", "three")])
        self.seed([self.chat(D, "kept", "c", "kept")])

    def answer(self, pane, answer):
        self.fresh_tmux()
        self.tmux.sessions.add("web")
        seen = {}

        def keys():
            yield ord("s")
            yield ord("r")
            yield 10
            yield ord("y")
            seen["changes"] = list(self.tmux.changes())
            yield answer
            yield ord("q")

        frames = [self.text(frame) for frame in self.play(pane, keys())]
        return frames, seen

    def test_w_opens_new_windows_and_n_opens_a_new_session(self):
        self.seed_save()
        for pane in test_saves_browser.PANES:
            for answer, first in ((ord("w"), "new-window"), (ord("n"), "new-session")):
                with self.subTest(pane=pane.__name__, answer=chr(answer)):
                    frames, seen = self.answer(pane, answer)
                    self.assertTrue(any("Session web exists \u00b7 w new window \u00b7 n restore as web-2 \u00b7 Esc cancel"
                                        in frame for frame in frames))
                    self.assertEqual(seen["changes"], [])
                    self.assertEqual(self.tmux.changes()[0], first)
                    self.assertTrue(any("Opened 3 chats" in frame for frame in frames))
                    self.assertEqual(json.loads(self.path.read_text())["chats"][0]["name"], "kept")

    def test_esc_cancels_the_whole_restore(self):
        self.seed_save()
        for pane in test_saves_browser.PANES:
            with self.subTest(pane=pane.__name__):
                frames, _ = self.answer(pane, 27)
                self.assertEqual(self.tmux.changes(), [])
                self.assertTrue(any("Restore cancelled" in frame for frame in frames))

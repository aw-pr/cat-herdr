"""Interactive view of live agents and Autometta's operator inbox."""

import calendar
import curses
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import sysconfig
import time
import textwrap
import unicodedata
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache, partial
from pathlib import Path
from collections import Counter, defaultdict
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from typing import NamedTuple, Optional

from . import saved
from .activity import ACTIVITY_LINES, bind_codex_panes, chat_steps, collect
from .build import build_label
from .als_alerts import LABELS, controller_home, current_alerts, current_notices
from .als_tmux import PROVIDER_COMMANDS, agent_panes, fallback_state, nested_attach, output, pane_attach, pane_matches
from .als_tmux import PS_COLUMNS, process_rows
from .als_runs import (active_runs, card_progress, failure_card, finished_runs, orchestrators, owns_agent, run_card_rows, run_cards,
                       run_figures, stage_models, SEAT_OF_ROLE)
from .native import link_parents, merge_rows, pane_hints, published_identity, snapshots
from .usage import Usage, held, log_path, records as transcript_records, session_model, session_usage, transcript_identity
from .config import ConfigError, Settings, config_path, dashboard_settings, load_settings, toggle_integration
from .list_view import load_list_views, toggle_list_view
from .subscription_usage import CLAUDE_WINDOWS, SubscriptionUsage
from .quota import quota_header, quota_palette, read_quota


CCTOP = Path.home() / ".cctop"
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
STATES = {
    "waiting_permission": ("approve", "!", curses.COLOR_YELLOW),
    "waiting_input": ("reply", "?", curses.COLOR_YELLOW),
    "needs_attention": ("check", "!", curses.COLOR_YELLOW),
    "working": ("working", "●", curses.COLOR_GREEN),
    "compacting": ("compact", "≈", curses.COLOR_CYAN),
    "idle": ("idle", "○", curses.COLOR_WHITE),
    "waiting": ("waiting", "○", curses.COLOR_WHITE),
    "worker": ("worker", "●", curses.COLOR_CYAN),
    "verifier": ("verify", "●", curses.COLOR_MAGENTA),
    "fixer": ("fix", "●", curses.COLOR_CYAN),
    "referee": ("referee", "●", curses.COLOR_MAGENTA),
    "absent": ("no chat", "·", curses.COLOR_WHITE),
    "run_done": ("done", "✓", curses.COLOR_GREEN),
    "run_failed": ("failed", "✗", curses.COLOR_RED),
    "run_halted": ("halted", "‖", curses.COLOR_YELLOW),
}
FAILURE_KINDS = {"failed", "verifier_failed"}
FAINT_GREY = 241
PACE_GREEN = 65  # a muted green that frames the usage fill without competing with it
ORCHESTRATOR_COLOUR = 141
UNKNOWN = ("unknown", "·", curses.COLOR_WHITE)
ACTIVE_ACTIVITY = {"working", "worker", "verifier", "compacting", "fixer", "referee"}
ATTENTION_ACTIVITY = {"waiting_input", "waiting_permission", "needs_attention"}


def activity_rank(status):
    """Priority band for the main list: active, then attention, then idle, then the rest."""
    if status in ACTIVE_ACTIVITY:
        return 0
    if status in ATTENTION_ACTIVITY:
        return 1
    if status == "idle":
        return 2
    return 3


def parent_cycles(parent_of):
    """Keys whose parent_key chain leads back to themselves."""
    looped = set()
    for start in parent_of:
        seen, key = set(), start
        while key in parent_of and key not in seen:
            seen.add(key)
            key = parent_of[key]
        if key == start:
            looped.add(start)
    return looped


def agent_families(rows, show_without_tmux):
    """Group visible chats with their descendants, depth first, in activity order within each level."""
    ranked = sorted(rows, key=lambda row: activity_rank(row["status"]))
    keys = {row["key"] for row in ranked}
    parent_of = {row["key"]: row["parent_key"] for row in ranked if row.get("parent_key") in keys}
    for key in parent_cycles(parent_of):
        del parent_of[key]
    children = defaultdict(list)
    for row in ranked:
        if row["key"] in parent_of:
            children[parent_of[row["key"]]].append(row)

    visible = {row["key"] for row in ranked if show_without_tmux or row.get("tmux")}
    pending = list(visible)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child["key"] not in visible:
                visible.add(child["key"])
                pending.append(child["key"])

    for root in ranked:
        if root["key"] not in visible or parent_of.get(root["key"]) in visible:
            continue
        family = []
        stack = [(root, 0, None)]
        while stack:
            row, depth, above = stack.pop()
            if row["key"] in visible:
                visible.remove(row["key"])
                family.append(dict(row, depth=depth, **({"parent_preview": above} if above else {})))
                preview = row.get("preview") or above
                stack.extend((child, depth + 1, preview) for child in reversed(children.get(row["key"], ())))
        yield family


def agent_list(rows, show_without_tmux):
    families = sorted(agent_families(rows, show_without_tmux), key=lambda group: not group[0].get("tmux"))
    return [row for family in families for row in family]


def list_name(row, field="name", *, numbered=True):
    name = row.get("title") or row.get(field, row["name"])
    name = f"↳ {name}" if row.get("depth") else name
    return f"{name} ({row['line']}) {row['hop']}" if numbered and row.get("line") else name


def numbered(rows, selected):
    """Copies of the rows, each knowing its place in the list, which 3G or 3gg selects, and
    how many rows it is from the selected one, the count for j or k. That row keeps the
    room blank, so the columns stay put as the selection moves."""
    return [dict(row, line=line, hop=str(abs(line - 1 - selected)) if line - 1 != selected else " ")
            for line, row in enumerate(rows, 1)]


def paint_hop(put, y, end, row, style):
    """Grey the distance at the end of a label that finishes at column `end`."""
    hop = row["hop"].strip()
    if hop:
        put(y, end - len(hop), hop, style)


PROVIDERS = {"cc": "Claude", "codex": "Codex", "opencode": "OpenCode", "pi": "Pi"}
PROVIDER_COLOURS = {
    "cc": (209, curses.COLOR_YELLOW),
    "codex": (80, curses.COLOR_CYAN),
    "opencode": (252, curses.COLOR_WHITE),
    "pi": (177, curses.COLOR_MAGENTA),
}
HOOK_GUIDE = "docs/hooks.md"
if not (Path(__file__).resolve().parents[2] / HOOK_GUIDE).is_file():
    HOOK_GUIDE = str(Path(sysconfig.get_path("data")) / "share/doc/cat-herdr/hooks/hooks.md")
# The pages draw() lays out: the main list, and its run sections alone on the Runs page.
LIST_PAGES = ("agents", "runs")
BACK_KEYS = (27, ord("b"), curses.KEY_BACKSPACE, 127, 8, curses.KEY_DC)
PAGE_KEYS = (curses.KEY_NPAGE, curses.KEY_PPAGE, ord(" "), 4, 21, ord("g"), ord("G"),
             curses.KEY_HOME, curses.KEY_END)
# Help is a table of key and action rows grouped under headings, read like a
# man page. A row with no key is a note; a third field marks an Autometta key.
BACK_HELP = ("Go back", (("Esc b Del", "back one level"), ("?", "this help"), ("q", "quit")))
DETACH_HELP = ("prefix d", "detach an attached tmux view and return here; the agent keeps running. "
                           "The prefix is Ctrl-b by default.")
BACK_TMUX_HELP = ("Go back", (BACK_HELP[1][0], DETACH_HELP, *BACK_HELP[1][1:]))
TMUX_HELP = ("Tmux", (
    ("", "By default in tmux 3.2 or later, Enter opens a popup. Prefix d closes it and "
         'returns here. To switch to the agent instead, set jump = "switch" under [tmux] in the settings file.'),
    ("", 'Set jump = "split" under [tmux] to open live agents beside the dashboard with Enter; n then opens the popup.'),
    ("prefix n / p", "next or previous window in the outer session"),
    ("prefix w", "choose a window, including the dashboard"),
    ("prefix L", "last session, after switching within tmux"),
    ("prefix l", "last window"),
    ("prefix ;", "last pane"),
    ("C-b C-b d", "detach a nested view when both tmux layers use Ctrl-b"),
    ("", "Check your bindings with tmux list-keys -T prefix."),
))
SESSION_COLUMNS_HELP = ("Session rows", (
    ("", "Rows show the provider or pane command, name, activity age, model and effort, status, "
         "tokens, context left and attachment where available. Narrow panes hide some columns."),
    ("", "Chat details come from the active pane's chat, or the most recent chat in the session. "
         "Status shows the most urgent chat. Sessions without a chat use tmux activity for age."),
    ("", "The selected session's caption shows when it was last attached, when known."),
))
COUNT_HELP = ("3j  3↓", "a count before a move repeats it, as in vim")
ENDS_HELP = ("Home End", "first or last row")
LIST_HELP = ("More keys", (ENDS_HELP, ("?", "this help")))
SCREEN_JUMPS = (("H M L", "top, middle or bottom row on screen"),
                ("C-u C-d", "half a screen up or down"),
                ("PgUp PgDn", "a whole screen up or down"))
JUMP_HELP = (("g  G", "first or last row. 5G goes to row five"), *SCREEN_JUMPS, ENDS_HELP)
NUMBERED_JUMP_HELP = ("Move by more than one row", (
    COUNT_HELP,
    ("g  G", "first or last row; 10G or 10gg selects the row numbered (10)"),
    ("", "The number after a name is its row in the list. Cards, seats and failures count as rows "
         "and show no number, so the numbers skip over them."),
    ("", "The grey number after it counts the rows from the selected one: type it, then j or k."),
    *SCREEN_JUMPS,
))
FOLD_HELP = ("Fold and unfold", (
    ("-  +", "fold every repo heading and run, or unfold every heading and live run. Finished runs stay folded"),
))
VIEW_HELP = (("a", "open Alerts", True), ("o", "open Notices", True))
SUBSCRIPTION_HELP = ("U", "open subscription usage details when enabled in Settings")
CARD_COLUMNS_HELP = ("Card columns", (
    ("try", "worker attempts so far, out of the card's ceiling where it sets one"),
    ("worker", "the worker and verifier models: blue while that seat works, "
               "green once it is done, dim before it starts"),
    ("tokens", "total tokens so far, cache included, across every attempt"),
    ("est", "uncached tokens spent against the estimate: the median spend of earlier worker and "
            "verifier runs in this repo. Over 100% is over estimate."),
    ("", "As the pane narrows, the words try and est go first, so the figures stay. "
         "Then model names can shorten to their family and effort. "
         "Accounting columns give way before the seats. When only one seat fits, the active seat takes priority. "
         "A shared seat column marks worker values W and verifier values V."),
    ("", "The selected card's detail shows the full models, attempts, tokens, percentage of estimate and objective."),
))
MODEL_HELP = (
    ("", "A chat row shows its observed model and effort when there is room: min, L, M, H, xH (xhigh) or max. "
         "A model alone means the effort is unknown; a blank field means nothing was observed yet."),
    ("", "As the pane narrows the tokens go first, then the model shortens. "
         "On the selected chat the Enter hint takes the place of its tokens, then its status, then its model. "
         "The selected chat's detail has the full model and usage."),
)
SCROLL_HELP = ("", "↑ N more or ↓ N more at the right end of a row marks N rows out of view above or "
                   "below it. ↑ N ↓ M more marks both directions.")
REPO_TREE_HELP = ("Repository tree", (
    ("", "Each repo heading shows a count of visible chats. Linked worktrees share their main repo's heading."),
    ("", "On a heading, Left or h folds it. Right or l expands it or selects its first chat if already "
         "expanded. On a chat, Left or h returns to its heading once the preview is closed."),
    ("", "Repos are alphabetical. Chats within each repo keep their activity order."),
))
SAVE_HELP = ("Save and restore", (
    ("", "Claude Code and Codex chats with a tmux pane are saved when the dashboard starts and quits and "
         "every 15 minutes, so you can reopen them after a reboot. Saves are kept for 7 days in Cat Herdr's "
         "state directory, and the last one from before the restart for longer. OpenCode and Pi chats are "
         "skipped."),
    ("", "After a restart of tmux the last line names the save from before the restart until you restore "
         "from it: s then B opens it."),
    ("", "A Codex chat's id comes from its status feed, its command line or the session file it has open. "
         "A status feed is the surest: press s in Help to set one up."),
    ("", "On Saved chats, r restores, S saves now and ? explains the rest."),
))
SAVE_DETAIL_HELP = ("What a save holds", (
    ("", "Claude Code and Codex chats with a tmux pane; OpenCode and Pi chats are skipped."),
    ("", "Each tmux window's session, name and layout, and each pane's folder and program name. S saves these "
         "even with no chat running; the automatic save needs a chat. No scrollback, command line or "
         "environment is kept."),
    ("", "Automatic saves carry on at once after a restart of tmux. The save from before the restart stays "
         "among the saves however old it is. After another restart it stays until the save that followed "
         "it is over 7 days old."),
    ("", "Until something is restored from it, Agents and Saved chats name it on one line, and count the "
         "older ones. A restore from any save of the same tmux ends the line, and so does r on one whose "
         "chats are all running. It stays when a chat or session failed or nothing could be opened, and "
         "after a preview."),
    ("", "cat-herdr restore uses the current save, which soon after a restart is a new one. For the earlier "
         "save, find its number with cat-herdr saves and add --from with it."),
    ("", "cat-herdr saves lists every save; the file is in Cat Herdr's state directory."),
    ("", "A restored chat reopens with the model, effort and flags it was running with. Cat Herdr adds no "
         "permission flags or other defaults of its own. To use other flags, start chats through your own "
         "launcher and list it under [restore.launchers]; see the configuration guide."),
    ("", "When the save is stale or missing, cat-herdr restore --from-disk rebuilds the list from recent transcripts."),
))
SAVED_CHATS_HELP = (
    ("Keys", (
        ("↑ k  ↓ j", "move the selection"),
        ("g  G", "first or last row"),
        *SCREEN_JUMPS, ENDS_HELP,
        ("→ l  Enter", "open a day, a save or a tmux session. Enter on a chat asks to restore it"),
        ("← h", "close an open row, or go to the row it sits under"),
        ("r", "restore the selected chat, tmux session or save. Confirm one chat with y or choose in the grid"),
        ("D", "choose a destination for one chat"),
        ("R", "preview a saved session's layout. Press y to rebuild it or Esc to cancel"),
        ("a", "review a restore of the whole save with everything ticked that can be restored"),
        ("S", "save the chats in tmux now, along with all windows"),
        ("B", "select the save from before the restart; again for the next older one"),
        ("A", "open the archive of every chat kept in transcripts, however old"),
        ("Esc b Del q", "go back to Agents"),
        ("?", "this help for the tree, grid and archive"),
        ("w  n", "when a chat's session exists, open a new window or restore under a new name"),
        ("", "While typing a filter or a destination, Del deletes a character and Ctrl-U clears the text."),
    )),
    ("The tree", (
        ("", "Saves cover 7 days, newest first, and the last from before a restart for longer. Each shows "
             "time, kind, count and changes."),
        ("", "Chat rows show state, provider, model and effort when known, name and folder. "
             "A via label names the launcher that would reopen the chat."),
        ("", "r on a session or a save opens the grid of that save; see Choose what to restore."),
        ("", "Open Recent transcripts to find interactive Claude Code and Codex chats from the last "
             "7 days, grouped by folder name. r restores from it as from a save."),
    )),
    ("States", (
        ("open", "will open on r, in a tmux session of its old name and in its old folder; when a "
                 "session of that name exists you choose a new window of it or a new name"),
        ("running", "already open in tmux, so it is left alone"),
        ("no folder", "the folder it ran in is gone, so it is not opened"),
        ("no claude", "claude is not on the PATH, so it is not opened"),
        ("no codex", "codex is not on the PATH, so it is not opened"),
        ("dropped", "an earlier chat of the same save has the same provider and chat id, so only that one opens; "
                    "the row ends with same chat as and its name"),
        ("", "States are worked out when the page opens and again before a restore. Nothing already "
             "in tmux is typed into or restarted, and a session is closed only when you answer that the "
             "saved one is to replace it."),
    )),
    ("Choose what to restore", (
        ("", "r on a save, on a session under it, or on Recent transcripts once it is open lists the chats in a "
             "grid, one row for each saved chat, last used first. A save starts with every chat in the open "
             "state ticked, a session with its own chats ticked. One chat has no grid: r asks on its row."),
        ("", "After the chats comes a row for each saved session without chats, with session under Provider and the "
             "folder of its first pane. From r these start clear, except on such a session's own row, which ticks "
             "that one. a opens the same grid with everything ticked."),
        ("", "The columns are the tick box, Name, Last used, Created, Provider, Folder and State. Last used is "
             "the age of the last message and Created the date of the transcript's first dated line. … marks a "
             "transcript not read yet and - a time it does not give. A narrow window drops Folder first, then "
             "Created."),
        ("Space", "tick or clear the selected row. A chat that is not open is dim, has no box and cannot be "
                  "ticked; the line that counts the ticked chats says why"),
        ("↑ k  ↓ j", "move, with the same jumps as the tree"),
        ("a", "tick every chat that can be ticked, or clear them when all are ticked"),
        ("s", "do the same for the sessions without chats"),
        ("Enter", "review the ticked rows after checking their states again. Nothing opens yet, and a "
                  "ticked row that can no longer be restored loses its tick"),
        ("y", "in the review, open the ticked chats and then rebuild the ticked sessions, starting the programs "
              "under [restore.programs] and the rebuild commands of those sessions. Every question about a session "
              "tmux already has comes first, and the line afterwards counts the ticked rows alone. When the save "
              "or the lines of a session have changed since the review, nothing opens"),
        ("Esc b Del q", "go back from the review to the grid with its ticks, or from the grid to the tree with "
                      "nothing restored"),
        ("", "Space pages nowhere on Saved chats, its archive or its reviews. PgUp and PgDn do."),
        ("", "In a review, b, Del and q also go back or cancel, just like Esc."),
    )),
    ("States of a session row", (
        ("", "open: can be rebuilt, from its layout or by its command under [restore.sessions]"),
        ("", "exists: tmux has a session of that name. It can be ticked when it could be replaced or restored under a "
             "new name; otherwise Space says what it runs, or that it is already in tmux"),
        ("", "skipped: [restore.sessions] or skip_folders skips it"),
        ("", "cannot rebuild: its layout cannot be built; Space says why"),
        ("", "settings error: the settings cannot be used; Space shows the cat-herdr config --check message. Chats "
             "can still be restored from r"),
    )),
    ("Choose a destination", (
        ("", "Press D on one chat in a save, Recent transcripts or the archive. Type a tmux session name "
             "of 1 to 64 ASCII letters, digits, underscores or hyphens, starting with a letter or digit."),
        ("Enter", "preview the provider, chat id and new session or new window in that exact session"),
        ("", "For a new session, via names the launcher marked on that saved chat. Both {name} and {base} "
             "use the full destination. Existing sessions and transcripts use built-in resume."),
        ("y", "recheck the chat and destination, then open just that chat. Esc cancels at either step."),
    )),
    ("Whole sessions", (
        ("", "Shell rows show the window, command and folder for information only. They add no chats "
             "to the count. R works even on a session with only shells."),
        ("", "For sessions without chats, [restore.sessions] marks a name as skipped or rebuilt by settings. "
             "An exact name wins, then the longest prefix ending in *. A rebuild command comes only from "
             "settings, never from a save."),
        ("", "Without a name match, restore.skip_folders marks a session as skipped if every pane is in "
             "a listed folder or below one. The grid follows these rules for its session rows; R does not."),
        ("", "R checks the same save again before creating a detached session. Chats resume once. "
             "Other panes open shells in their saved folders. Recorded programs never run here. "
             "The chats must be stopped. For a configured launcher, use r on the chat."),
        ("", "When a session of that name is in tmux, the review of R asks NAME exists. Enter replaces it: "
             "the saved session is built beside it, every tmux client that shows the old one is moved "
             "over, and the old one is then closed. n restores the saved session under a new name such "
             "as NAME-2 and leaves the old one. Esc cancels, and y does nothing there."),
        ("", "A busy session is never replaced, and the review says NAME is running and the program. "
             "Busy means a pane has a program in front other than its own shell, a nested tmux client "
             "or the dashboard: an editor, a script, a chat, or something that cannot be read. A program "
             "left in the background of a waiting shell is not seen, so replacing a session ends it."),
        ("", "With R and a, a pane that showed another tmux session gets a client attached to it again, and "
             "the pane that ran the dashboard runs it again. When either ends the pane becomes a login shell. "
             "Editors and other programs still need [restore.programs]."),
        ("", "Such a pane opens a shell instead, and the review says why: unsafe session name, could not "
             "read tmux clients, would show itself (a session never shows itself, directly or through "
             "others), or session NAME missing. A client that has not appeared after about three seconds "
             "is counted too. The message then ends with the count, as in 1 not attached."),
    )),
    ("Restore a whole save", (
        ("a", "on a save or any session, chat or shell under it, open its grid, titled Restore all, with every chat "
              "and session ticked that can be. A settings error is shown in place of the grid."),
        ("", "From a, a session with chats comes back whole, with its layout, as cat-herdr restore --all brings it "
             "back, while every chat of it that can be ticked is ticked. Otherwise, or when it cannot be rebuilt, "
             "its ticked chats open one to a window, as they always do from r. A session with chats has a row "
             "of its own only from a, when none of its chats can be ticked, as when they run elsewhere."),
        ("Enter  y", "Enter lists the ticked rows, each session with the lines cat-herdr restore --all -n prints for "
                     "it. y restores them. Sessions follow [restore.sessions] and skip_folders, and for ticked "
                     "sessions, from a or r, the programs listed under [restore.programs] start in their saved "
                     "folders. R never starts them."),
        ("", "A session in tmux is offered when it differs from the saved one, is not busy and no setting "
             "or launcher governs it: its line ends can be replaced or restored as NAME-2. When such a session is "
             "ticked, y is followed by one question about all of them, and y does nothing there. Enter "
             "replaces them as R does, n restores them under new names, l leaves them and Esc cancels all of it. "
             "A session that is back already or busy is left alone."),
        ("", "The line after it counts the chats opened and the sessions restored and failed. A session that has "
             "appeared in tmux since the questions is left alone and named. A session fails when its "
             "folder is gone, a chat in it cannot resume, a program or rebuild command will not start, or "
             "tmux refuses it. A session made for it is removed again. Press a again to see what is left; "
             "Space on a session that cannot be rebuilt says why."),
    )),
    ("The archive", (
        ("", "A lists every interactive Claude Code and Codex chat kept in transcripts, of any age and "
             "number, newest message first. Chats already running or whose folder is gone are left out, "
             "as in Recent transcripts."),
        ("", "Each row shows the time of the last message in UTC, the provider, the title or else the first "
             "prompt, and the folder. mtime marks the transcript file's modification time, shown when no "
             "message has a time. The selected chat's session id and first prompt are under the list."),
        ("/", "filter by text in the name or title, the folder or the first prompt, as typed, in either case; "
              "Enter applies it and Esc leaves the filter as it was"),
        ("↑ k  ↓ j", "move, with the same jumps as the tree"),
        ("Esc", "clear the filter, then go back to Saved chats"),
        ("b Del q", "go back to Saved chats at once"),
        ("r Enter", "show a reminder to use D for a destination"),
        ("D", "choose where to reopen the selected chat. Browsing and filtering leave transcripts unchanged."),
    )),
    SAVE_DETAIL_HELP,
)
LIVE_SEAT_HELP = ("", "A live worker, verifier, fixer or referee whose chat was found has a seat row "
                      "under its card: its role, then the chat's age and status. Its detail shows the "
                      "chat's model and latest reply.")
READ_KEYS = (("↑ k  ↓ j", "scroll a line"), COUNT_HELP,
             ("PgUp PgDn", "scroll a page up or down"), ("Space", "page down"),
             ("C-u C-d", "scroll half a page up or down"))
READ_VIEWS = ("Views", (("← h", "back to the previous page"), ("m", "Manage tmux sessions"),
                        ("r", "open Runs"), *VIEW_HELP))
SEAT_ACTIVITY_HELP = (
    ("Read", (
        ("", "The seat's chat, newest last: each reply, and one line per tool call with its file or "
             "command. It rereads the transcript as the seat works and never sends anything to it."),
        *READ_KEYS,
        ("g G Home End", "jump to the top or the end. At the end new activity stays in view"),
    )),
    READ_VIEWS,
    BACK_HELP,
)
AGENTS_HELP = (
    ("Everyday keys", (
        ("↑ k  ↓ j", "move the selection without opening the preview"),
        ("u", "show or hide chats without a tmux pane"),
        ("r", "open Runs", True),
        *VIEW_HELP,
        ("t", "group chats by repo in a tree, or return to the flat list"),
        ("c", "show or hide recent messages under all agents, keeping the live preview open if present"),
        ("s", "Open Saved chats to reopen chats from the last 7 days"),
        ("Enter", "open a chat, toggle a repo heading or run, open a card or show halt detail"),
        ("Esc b Del", "close the preview or halt detail"),
        ("q", "quit"),
        DETACH_HELP,
    )),
    NUMBERED_JUMP_HELP,
    ("Preview and sessions", (
        ("→ l", "show chat detail in the live tmux preview"),
        ("← h", "close the live preview without changing the chat lines. In the tree, press again for the repo heading"),
        ("n", "open the chat in a new split beside the dashboard, or in a popup when jump is split"),
        ("3n", "show the chat in pane 3 of this window and move there. Panes count from 1 in reading order: along the top row, then down"),
        ("", "The pane must hold a nested tmux client or an idle shell. Anything else is refused by name. A half-typed "
             "command line there is dropped. Cat Herdr must be in a tmux pane. A session shown twice is mirrored."),
        ("z", "zoom the chat to fill the terminal. Prefix then d returns here and undoes the zoom"),
        ("Shift+N", "attach all live agents in tiles with Enter. To pick a few, clear with a, mark with Space, then Enter"),
        ("", "Up to six sessions per window. Agents in the same session share a tile. Esc cancels."),
        ("", "Use the outer tmux prefix then n or p for the next or previous window, or w to choose."),
        ("", "If Hyper+A sends Ctrl+Alt+A for the outer session, Ctrl+B still controls the agent inside a tile."),
        ("m", "open Manage Sessions, starting on the chat's session"),
        SUBSCRIPTION_HELP,
    )),
    ("Activity", (
        ("", "Agents starts with chat lines under the selected chat only. Press c for every chat's, in either "
             "the flat list or the repo tree. "
             "Look for c:chat on beside t and in the footer. The selected row shows [c]hat when space permits. "
             "While messages show, the hint reads c:chat off or c:off."),
        ("", "Working and idle chats show two lines: the latest prompt in cyan and the newest reply. "
             "Branches line up with status dots and text with chat names. When space is tight, the runs below "
             "give up rows first, then prompts go from the bottom of the list, then other chats' lines. "
             "Chat lines cannot be selected."),
        ("", "Right opens the selected chat's live preview below the list. Left closes just the preview. "
             "Press c before or after Right. Each launch starts with the selected chat's lines."),
        ("V", "cycle through the selected chat, the shared feed, working chats only, and off. From chat lines, "
              "advance from the view c covered"),
        ("P", "pause the shared feed or resume at the newest message"),
        ("[  ]", "scroll the shared feed one message older or newer. Scrolling back pauses it"),
        ("", "The shared feed follows all listed chats, even those off screen. Its highlight follows the "
             "selection unless paused. The working-only view shows replies in the flat list and the shared "
             "feed in the tree. The live preview hides all but the selected chat's lines."),
        ("", "Anyone watching your screen can read prompts and replies. Close the preview with Left, "
             "turn off chat lines with c if enabled, and cycle V to off if needed."),
    )),
    ("What Enter does", (
        ("", "↵ split opens a pane beside the dashboard and n opens the popup. ↵ jump opens the original pane or a popup. A chat without a pane offers y/n to fork or resume it."),
        ("", "A run unfolds its cards. On a card or seat row, Left or h folds the run and selects its heading."),
        ("", "Right on a halt opens its detail. PgUp and PgDn scroll it."),
        ("v", "open a selected card in nvim or vim, read-only"),
        ("", "A seat row opens its chat's recent activity, read-only; Esc returns to the row."),
        ("", "The selected row shows its own hint, such as ↵ jump, ↵ tmux, ↵ cards, ↵ fold, ↵ open card, "
             "↵ activity or ↵ inspect failure."),
    )),
    REPO_TREE_HELP,
    SAVE_HELP,
    ("Agents rows", (
        ("", "Chats with a tmux pane come first, then working, reply and idle within each group."),
        ("", "A chat's name is green when a terminal is attached to its tmux session, orange when none is. "
             "A child chat without its own pane takes its parent's colour."),
        ("", "A chat with no name of its own goes by its title, else its first prompt, else the start of "
             "its session id."),
        ("", "↳ marks child chats in the same name column as their parents. A listed "
             "parent shows its children even when u hides chats without tmux. When the parent leaves, the "
             "child moves to the top level with its own children."),
        ("", "Live runs open with their cards showing. A finished run stays here, folded, for 6 hours; "
             "Runs lists every run."),
        ("", "Every chat, run and repo heading shows its row number after its name."),
        ("", "Failures lists repo-wide halts from the past 3 days. A failed card is in its run's cards, on Runs or Alerts."),
        ("", "A run row ends with its worker and verifier models. The one at work is blue, with the share of "
             "its token estimate spent so far."),
        ("", "The fleet orchestrator heads the Autometta section. An unfolded run shows its repo's "
             "orchestrator; Left on it folds the run. A dimmed orchestrator is no longer listening."),
        LIVE_SEAT_HELP,
    )),
    ("Observed model and effort", MODEL_HELP),
    ("Scrolling", (SCROLL_HELP,)),
    FOLD_HELP,
    LIST_HELP,
    TMUX_HELP,
)
RUNS_HELP = (
    ("Everyday keys", (
        ("↑ k  ↓ j", "move the selection"),
        ("r", "return to Agents"),
        *VIEW_HELP,
        ("t", "group runs by repo in a tree, or return to the flat list"),
        ("Enter", "toggle a run's cards or a repo heading, or open the selected card"),
    )),
    ("Go back", (
        ("Esc b Del", "return to the previous page"),
        ("q", "quit"),
    )),
    NUMBERED_JUMP_HELP,
    ("Cards and sessions", (
        ("← h", "fold the cards onto their run and select its heading"),
        ("→ l", "in the tree, open a run's cards or enter an open repo"),
        ("v", "open a selected card in nvim or vim, read-only"),
        ("m", "open Manage Sessions"),
    )),
    ("Subscription header", (
        SUBSCRIPTION_HELP,
    )),
    ("Browse runs", (
        ("", "Live runs appear first, followed by every finished run, newest first."),
        ("", "The tree keeps that order within each repo. On a heading, Left folds it and Right "
             "opens it or selects its first run. Left on a folded run selects its repo heading."),
        ("", "Use Up and Down to reach the run's cards or its orchestrator. A click toggles a run's cards. "
             "A click on a card selects it and shows its detail below the list."),
        ("", "Look for ↵ cards, ↵ fold, ↵ open card or ↵ activity on the selected row."),
        LIVE_SEAT_HELP,
        ("", "Enter on a seat row opens its chat's recent activity, read-only; Esc returns to the row."),
    )),
    ("Read a full card", (
        ("", "The full card includes the objective and acceptance criteria."),
        ("", "Up and Down scroll one line at a time. The page and jump keys also work here."),
        ("", "Space pages down. Esc returns to the run and ? opens the card's own Help."),
    )),
    CARD_COLUMNS_HELP,
    ("Scrolling", (SCROLL_HELP,)),
    FOLD_HELP,
    ("Run rows", (
        ("", "Flat rows show the repo with the card name or count. Tree rows show the card name or count."),
        ("", "A live run shows its state: worker, verify, fix or referee while an agent "
             "runs the stage, waiting between dispatches. Its active model is blue with the percentage "
             "of that seat's token estimate spent so far."),
        ("", "A finished run gives its outcome, cards done, finish time, duration, percentage of "
             "estimate and tokens. A narrow row drops duration, then finish time, then cards done."),
        ("", "The detail below shows the selected run's full figures. A dash means no spend receipt yet."),
        ("", "Every run and repo heading shows its row number after its name."),
    )),
    LIST_HELP,
)
HELP_TITLES = {"sessions": "Manage Sessions", "saves": "Saved chats", "seat": "Seat activity"}
PAGE_HELP = {
    "saves": SAVED_CHATS_HELP,
    "agents": AGENTS_HELP,
    "runs": RUNS_HELP,
    "alerts": (
        ("Select", (("↑ k  ↓ j", "select an alert"), COUNT_HELP, *JUMP_HELP)),
        ("Act on the selection", (
            ("Enter  → l", "show the alert's detail below the list"),
            ("PgUp PgDn", "scroll the detail"),
            ("Esc b Del", "close the detail and keep the selection"),
            ("m", "Manage tmux sessions"),
        )),
        ("Views", (("a", "back to Agents"), ("r", "Runs"), ("o", "Notices"))),
        BACK_HELP,
    ),
    "notices": (
        ("Select", (("↑ k  ↓ j", "select a notice"), COUNT_HELP, *JUMP_HELP)),
        ("Views", (("o", "back to Agents"), ("r", "Runs"), ("a", "Alerts"), ("m", "Manage tmux sessions"))),
        BACK_HELP,
    ),
    "sessions": (
        ("Select", (("↑ k  ↓ j", "select a session; the preview follows"), COUNT_HELP,)),
        ("Act on the selection", (
            ("Enter", "jump to or attach the session"),
            ("x", "close the session after confirmation"),
            ("y n", "at the question, y closes it and n cancels"),
            ("", "The dashboard's own session is protected."),
        )),
        SESSION_COLUMNS_HELP,
        BACK_TMUX_HELP,
        TMUX_HELP,
    ),
    "card": (
        ("Read", (
            *READ_KEYS,
            ("g G Home End", "jump to the top or the end"),
            ("v", "open the card in nvim or vim, read-only"),
        )),
        READ_VIEWS,
        BACK_HELP,
    ),
    "seat": SEAT_ACTIVITY_HELP,
}


def read_json(path):
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def cctop_sessions():
    if not CCTOP.exists():
        # cctop was never installed here; stay quiet rather than naming it.
        return [], ""
    data = read_json(CCTOP / "display-state.json")
    if not data:
        return [], "Waiting for cctop…"
    if data.get("version") != 2:
        return [], "Unsupported cctop feed"
    pid = data.get("app_pid")
    started = data.get("app_start_time")
    if not data.get("app_running") or not isinstance(pid, int) or pid <= 0:
        return [], "Open cctop to see sessions"
    # The publisher writes on change. Even an old snapshot can still be live.
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
            text=True, env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
    except OSError:
        return [], "Cannot verify cctop process"
    if not isinstance(started, (float, int)) or not proc.stdout.strip():
        return [], "Open cctop to see sessions"
    try:
        observed = time.strptime(proc.stdout.strip(), "%a %b %d %H:%M:%S %Y")
        matches = calendar.timegm(observed) == int(started)
    except (ValueError, OverflowError):
        return [], "Cannot verify cctop process"
    if not matches:
        return [], "Open cctop to see sessions"
    sessions = data.get("sessions")
    if not isinstance(sessions, list):
        return [], "Waiting for session list…"
    rows = [row for row in sessions if isinstance(row, dict)
            and isinstance(row.get("name"), str)
            and isinstance(row.get("status"), str)
            and isinstance(row.get("cctop_session_id"), str)
            and SESSION_ID.fullmatch(row["cctop_session_id"])]
    return rows, "No active sessions"


@lru_cache(maxsize=256)
def session_record(path, modified):
    # Hook records can change while the ordered display feed stays identical.
    return read_json(path)


def details_for(rows):
    ids = {row["cctop_session_id"] for row in rows}
    details = {}
    for path in (CCTOP / "sessions").glob("*.json"):
        try:
            record = session_record(path, path.stat().st_mtime_ns)
        except OSError:
            continue
        sid = record.get("cctop_session_id")
        if sid in ids and not record.get("hidden"):
            previous = activity_time(details.get(sid, {}).get("last_activity"))
            current = activity_time(record.get("last_activity"))
            if previous is None or (current is not None and current >= previous):
                details[sid] = record.copy()
    return details


def codex_session_ended(record):
    stamp = record.get("ended_at")
    if record.get("source") != "codex" or not isinstance(stamp, str):
        return False
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-5][0-9]"
                        r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", stamp):
        return False
    try:
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


PANE_SCAN_FAILED = "Could not read live tmux panes"


CHAT_TITLE_CHARS = 32
LEADING_COMMENT = re.compile(r"\A\s*<!--.*?-->\s*", re.S)
# What read_title found by log path, and what the list shows by chat.
_titles = {}
_chat_titles = {}


def read_title(provider, path, modified, size):
    """A chat's title, else its first prompt. One found before stands until the log's end names another."""
    known_size, known = _titles.get(path, (0, ""))
    if size < known_size:
        known = ""
    elif known and size == known_size:
        return known
    title = saved.latest_title(path) if provider == "cc" else ""
    if not title:
        title = known or next(filter(None, saved.title_and_prompt("claude" if provider == "cc" else provider, path)), "")
        title = LEADING_COMMENT.sub("", title, count=1) or title
    _titles[path] = size, title
    return title


def id_named(rows, records):
    """(row, identity) of each chat with no pane and no name but its session id."""
    for row in rows:
        identity = published_identity(records.get(row["key"], {}))
        if identity and not row.get("tmux") and row["name"] == identity[1]:
            yield row, identity


def read_titles(rows, records):
    """Read the title of each listed chat known only by its id, on the refresh thread as this reads chat logs."""
    for _, identity in id_named(rows, records):
        if identity[0] in ("cc", "codex"):
            title = saved.plain_line(read_transcript(identity, read_title, ""), 4 * CHAT_TITLE_CHARS)
            _chat_titles[identity] = fit(title, CHAT_TITLE_CHARS)


def title_chats(rows, records):
    """Show the titles read so far, or the start of the id. The name stays the id, which other lookups match on."""
    for row, identity in id_named(rows, records):
        row["title"] = _chat_titles.get(identity) or identity[1][:8]
    return rows


def session_snapshot(cctop=True):
    published, empty = cctop_sessions() if cctop else ([], "")
    details = details_for(published) if published else {}
    ended = {sid for sid, record in details.items() if codex_session_ended(record)}
    ended_ids = {published_identity(details[sid]) for sid in ended}
    for sid in ended:
        del details[sid]
    native = snapshots()
    panes = agent_panes([*details.values(), *pane_hints(native)], report_failure=True)
    if panes is None:
        panes, empty = [], PANE_SCAN_FAILED
    candidates = {sid: [p for p in panes if pane_matches(p, record)] for sid, record in details.items()}
    counts = Counter(p["key"] for matches in candidates.values() for p in matches)
    records, claimed, rows = {}, set(), []
    for row in published:
        sid = row["cctop_session_id"]
        if sid in ended:
            continue
        matches = candidates.get(sid, [])
        pane = matches[0] if len(matches) == 1 and counts[matches[0]["key"]] == 1 else None
        key = pane["key"] if pane else sid
        claimed.add(key)
        rows.append(dict(row, name=pane["name"] if pane else row["name"], key=key, tmux=pane))
        records[key] = details.get(sid, {})
    for pane in panes:
        key = pane["key"]
        if key in claimed:
            continue
        rows.append(dict(key=key, name=pane["name"], tmux=pane))
        records[key] = dict(source=pane["source"], last_tool_detail=f"tmux · {pane['address']}")
    bind_codex_panes(rows, records, native, ended_ids)
    merge_rows(rows, records, native, ended_ids, activity_time)
    link_parents(rows, records)
    native_pids = {item["sid"]: item["pid"] for item in native if item["provider"] == "claude" and item["pid"]}
    for row in rows:
        record = records[row["key"]]
        if not row.get("tmux") and record.get("source") == "cc" and not record.get("pid"):
            pid = native_pids.get(record.get("harness_session_id"))
            if pid:
                records[row["key"]] = dict(record, pid=pid)
        if "status" not in row:
            row["status"] = fallback_state(row["tmux"])
    return rows, records, empty


def tmux_version():
    """(major, minor) of the tmux on PATH; (0, 0) when `tmux -V` cannot be read."""
    try:
        told = subprocess.run(["tmux", "-V"], capture_output=True, text=True)
    except OSError:
        return (0, 0)
    found = re.search(r"(\d+)\.(\d+)", told.stdout) if told.returncode == 0 else None
    return (int(found[1]), int(found[2])) if found else (0, 0)


def tmux_has_popups(version=None):
    """Whether this tmux is 3.2 or later, the first with display-popup; an unreadable version is older."""
    return (version or tmux_version()) >= (3, 2)


POPUP_INSET = (2, 1)


def full_popup_shape(version):
    """display-popup flags that cover the whole client; tmux 3.3 added borderless and styled popups."""
    shape = ["-w", "100%", "-h", "100%", "-x", "0", "-y", "0"]
    if version >= (3, 3):
        shape += ["-B", "-s", "fg=terminal,bg=terminal"]
    return shape


def popup_shape(tmux, caller, version):
    """display-popup flags that lay the popup over the caller's pane, inset a little from its top left.

    The popup keeps the pane's bottom right corner, so it reads as a layer over the dashboard.
    When the pane's size cannot be read it covers 90% of the client instead. From tmux 3.3,
    which added popup styles, it draws in the terminal's own colours: tmux 3.8's theme gives
    popups a grey style that would wash over the agent.
    """
    size = output(*tmux, "display-message", "-p", "-t", caller, "#{pane_width} #{pane_height}").split()
    if len(size) == 2 and all(word.isdigit() for word in size):
        width, height = (int(word) - inset for word, inset in zip(size, POPUP_INSET))
    else:
        width = height = 0
    if width >= 3 and height >= 3:
        shape = ["-t", caller, "-w", str(width), "-h", str(height),
                 "-x", f"#{{e|+|:#{{popup_pane_left}},{POPUP_INSET[0]}}}", "-y", "#{popup_pane_bottom}"]
    else:
        shape = ["-w", "90%", "-h", "90%"]
    if version >= (3, 3):
        shape += ["-s", "fg=terminal,bg=terminal", "-S", "fg=terminal,bg=terminal"]
    return shape


def caller_client(tmux, caller):
    """tty of the most recently active client whose active pane is the caller's, or None."""
    clients = output(*tmux, "list-clients", "-t", caller,
                     "-F", "#{pane_id} #{client_activity} #{client_tty}").splitlines()
    visible = [line.split() for line in clients if line.startswith(caller + " ")]
    return max(visible, key=lambda c: int(c[1]))[2] if visible else None


def own_tmux():
    """tmux argv for the server the dashboard runs in, or None when its socket cannot be told."""
    parts = os.environ.get("TMUX", "").rsplit(",", 2)
    socket = parts[0] if len(parts) == 3 else output("tmux", "display-message", "-p", "#{socket_path}").strip()
    return ["tmux", "-S", socket] if socket else None


def popup_jump(settings, target, *, tmux=None, tty=None, select=False, fresh=False, full=False):
    """Show target in a tmux popup over the caller's own client and wait until it closes.

    Returns the status-line message, "" after a clean close or detach. Returns None when
    the caller should switch-client as before: by setting, on a tmux without popups,
    without a client on the caller's pane, when a step before the popup fails, or for a
    target in the caller's own session, where a popup would mirror the dashboard or move
    its window. Without `tmux` the target is on the dashboard's own server. `select` shows
    a target pane in its own session first; `fresh` marks a session just created, which
    cannot be the caller's. `full` covers the whole client instead of the caller's pane.
    """
    caller = os.environ.get("TMUX_PANE")
    if not caller or settings.tmux_jump == "switch":
        return None
    version = tmux_version()
    if not tmux_has_popups(version):
        return None
    tmux = tmux or own_tmux()
    tty = tty or (caller_client(tmux, caller) if tmux else None)
    if not tty:
        return None
    if not fresh:
        here, there = (output(*tmux, "display-message", "-p", "-t", place, "#{session_id}").strip()
                       for place in (caller, target))
        if not here or not there or here == there:
            return None
    if select:
        for step in ("select-window", "select-pane"):
            if subprocess.run([*tmux, step, "-t", target], capture_output=True).returncode:
                return None
    # Not run_in_terminal: tmux draws the popup over the dashboard, whose screen stays as it is.
    shape = full_popup_shape(version) if full else popup_shape(tmux, caller, version)
    popup = subprocess.run([*tmux, "display-popup", "-c", tty, "-E", *shape,
                            shlex.join(nested_attach(tmux, target))], capture_output=True)
    return "" if popup.returncode == 0 else "Could not open tmux popup"


def focus_session(row, settings=Settings()):
    pane = row.get("tmux")
    if not pane:
        return "No live tmux pane for this session"
    caller = os.environ.get("TMUX_PANE")
    if caller:
        command = ["tmux", "-S", pane["socket"]]
        tty = caller_client(command, caller)
        if not tty:
            return "Attach to this pane to jump"
        message = popup_jump(settings, pane["pane"], tmux=command, tty=tty, select=True)
        if message is None:
            result = subprocess.run(command + ["switch-client", "-c", tty, "-t", pane["pane"]], capture_output=True)
            message = "" if result.returncode == 0 else "Could not switch tmux panes"
        return message
    return attach_here(["tmux", "-S", pane["socket"]], pane["pane"])


def zoom_session(row, settings=Settings()):
    """Show a chat's pane alone over the whole terminal, as tmux's own zoom does.

    Zoom belongs to the window, so every client on it sees it. It is undone when the popup
    or attached client closes, unless the window was zoomed already or was unzoomed meanwhile.
    A switched client leaves the dashboard behind, so there the zoom stays.
    """
    pane = row.get("tmux")
    if not pane:
        return "No live tmux pane for this session"
    tmux, target = ["tmux", "-S", pane["socket"]], pane["pane"]
    caller = os.environ.get("TMUX_PANE")
    tty = caller_client(tmux, caller) if caller else None
    if caller and not tty:
        return "Attach to this pane to zoom"

    def zoomed():
        return output(*tmux, "display-message", "-p", "-t", target, "#{window_zoomed_flag}").strip() == "1"

    # -Z carries an existing zoom over to the chat's pane instead of dropping it.
    for step in (["select-window"], ["select-pane", "-Z"]):
        if subprocess.run([*tmux, *step, "-t", target], capture_output=True).returncode:
            return "Tmux pane is no longer available"
    toggle = [*tmux, "resize-pane", "-Z", "-t", target]
    undo = not zoomed()
    if undo:
        subprocess.run(toggle, capture_output=True)
    try:
        if not caller:
            return attach_here(tmux, target)
        message = popup_jump(settings, target, tmux=tmux, tty=tty, full=True)
        if message is None:
            switched = subprocess.run([*tmux, "switch-client", "-c", tty, "-t", target], capture_output=True)
            undo = undo and switched.returncode != 0
            message = "Could not switch tmux panes" if switched.returncode else ""
        return message
    finally:
        if undo and zoomed():
            subprocess.run(toggle, capture_output=True)


def run_in_terminal(argv, **options):
    """Hand the terminal to argv until it exits, then restore the dashboard's screen."""
    curses.def_prog_mode()
    curses.endwin()
    try:
        return subprocess.run(argv, **options).returncode
    finally:
        curses.reset_prog_mode()
        # Repaint the last frame at once so the shell never shows; a fresh frame
        # follows the data reload. Without a live screen there is nothing to repaint.
        try:
            curses.doupdate()
        except curses.error:
            pass


def attach_here(command, target):
    # tmux prints "[detached ...]" to stdout on exit; it would sit on the shell's screen.
    code = run_in_terminal(command + ["attach-session", "-t", target], stdout=subprocess.DEVNULL)
    return "" if code == 0 else "Could not attach to tmux"


@lru_cache(maxsize=1)
def card_viewer():
    """nvim or vim, whichever this machine has, for reading a card; None with neither."""
    return next(filter(None, map(shutil.which, ("nvim", "vim"))), None)


def view_card(path):
    viewer = card_viewer()
    if not viewer:
        return "No nvim or vim on this machine"
    if not path or not Path(path).is_file():
        return "No card file to open"
    # Read-only: a queued card is frozen against its contract's digest.
    return "" if run_in_terminal([viewer, "-R", str(path)]) == 0 else "Could not open the card"


def reopen_identity(record):
    identity = published_identity(record)
    return identity if identity and identity[0] in ("cc", "codex") else None


def process_gone(pid):
    if type(pid) is int and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (OSError, OverflowError):
            pass
    return False


def open_chat_in_tmux(identity, record, settings=Settings()):
    provider, sid = identity
    gone = process_gone(record.get("pid"))
    if provider == "cc":
        command = ["claude", "--resume", sid]
        if not gone:
            command.append("--fork-session")
    else:
        command = ["codex", "resume" if gone else "fork", sid]
    directory = record.get("project_path") or str(Path.home())
    try:
        created = subprocess.run(["tmux", "new-session", "-dP", "-F", "#{session_id}",
                                  "-c", directory, *command], capture_output=True, text=True)
        target = created.stdout.strip()
        if created.returncode or not target:
            return "Could not create tmux session"
        if os.environ.get("TMUX_PANE"):
            message = popup_jump(settings, target, fresh=True)
            if message is None:
                switch = subprocess.run(["tmux", "switch-client", "-t", target], capture_output=True)
                message = "" if switch.returncode == 0 else "Could not switch tmux session"
            return message
        return attach_here(["tmux"], target)
    except OSError:
        return "Could not open tmux session"


def conversation_turn(stream, provider, prompted=True):
    """The latest prompt and its reply; unprompted, a reply also counts before any prompt is seen."""
    prompt = reply = ""
    for entry in transcript_records(stream):
        kind = entry.get("type")
        if provider == "cc" and kind in ("user", "assistant"):
            role = kind
            message = entry.get("message")
            text_kind = "text"
        elif provider == "codex" and kind == "response_item":
            message = entry.get("payload")
            if not isinstance(message, dict) or message.get("type") != "message":
                continue
            role = message.get("role")
            text_kind = "input_text" if role == "user" else "output_text"
        else:
            continue
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = " ".join(block["text"] for block in content if isinstance(block, dict)
                               and block.get("type") == text_kind and isinstance(block.get("text"), str))
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            prompt, reply = content.strip(), ""
        elif role == "assistant" and (prompt or not prompted):
            reply = content.strip()
    return prompt, reply


@lru_cache(maxsize=128)
def read_last_turn(provider, path, modified, size, tail_only=False):
    """With tail_only, a prompt above the last 64 KiB is never searched for, so the read stays bounded."""
    with path.open("rb") as stream:
        tail = 65536
        while size > tail:
            stream.seek(size - tail)
            stream.readline()
            turn = conversation_turn(stream, provider, prompted=not tail_only)
            if turn[0] or tail_only:
                return turn
            tail *= 8
        stream.seek(0)
        return conversation_turn(stream, provider, prompted=not tail_only)


def transcript_file(identity):
    provider, sid = identity
    if provider == "cc":
        root, pattern = Path.home() / ".claude/projects", f"*/{sid}.jsonl"
    else:
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        pattern = f"**/rollout-*-{sid}.jsonl"
    return log_path(root, pattern)


def read_transcript(identity, reader, empty):
    """reader(provider, path, mtime, size) on the chat's transcript, or empty when there is none."""
    path = None
    try:
        path = transcript_file(identity)
        stat = path.stat()
        return reader(identity[0], path, stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        log_path.forget(path)
    except (OSError, StopIteration):
        pass
    return empty


def last_turn(identity):
    return held.get(("turn", identity), read_transcript, identity, read_last_turn, ("", ""))


def hold_turns(rows, records):
    """Read the last turn of each listed chat ahead of the selection reaching it."""
    if held.on:
        for row in rows:
            identity = transcript_identity(records.get(row["key"], {}))
            if identity and identity[0] in ("cc", "codex"):
                last_turn(identity)


def read_last_reply(provider, path, modified, size):
    return read_last_turn(provider, path, modified, size, tail_only=True)[1]


def last_reply(identity):
    """A headless seat's latest reply: its only prompt sits at the top, beyond the bounded tail."""
    return held.get(("reply", identity), read_transcript, identity, read_last_reply, "")


ACTIVITY_TAIL = 262144
ACTIVITY_ITEMS = 200
TOOL_ARGUMENTS = ("file_path", "notebook_path", "path", "command", "cmd", "pattern", "query", "url",
                  "skill", "description", "prompt")
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


def tool_argument(arguments):
    """A tool call's main argument, such as its file path or command, on one line."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            patched = PATCH_FILE.search(arguments)
            return patched[1].strip() if patched else " ".join(arguments.split())
    if not isinstance(arguments, dict):
        return ""
    for name in TOOL_ARGUMENTS:
        value = arguments.get(name)
        if isinstance(value, list) and value and all(isinstance(part, str) for part in value):
            # A shell wrapper's script is the command that matters.
            value = value[2] if len(value) == 3 and value[1] in ("-c", "-lc") else shlex.join(value)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def activity_items(stream, provider):
    """("text", reply) and ("tool", name, argument) for each assistant step, oldest first."""
    items = []
    for entry in transcript_records(stream):
        if provider == "cc":
            message = entry.get("message") if entry.get("type") == "assistant" else None
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                content = [dict(type="text", text=content)]
            for block in content if isinstance(content, list) else ():
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                    items.append(("text", block["text"].strip()))
                elif block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                    items.append(("tool", block["name"], tool_argument(block.get("input"))))
            continue
        payload = entry.get("payload") if entry.get("type") == "response_item" else None
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind == "message" and payload.get("role") == "assistant":
            content = payload.get("content")
            text = " ".join(block["text"] for block in content if isinstance(block, dict)
                            and block.get("type") == "output_text" and isinstance(block.get("text"), str)) \
                if isinstance(content, list) else ""
            if text.strip():
                items.append(("text", text.strip()))
        elif kind in ("function_call", "custom_tool_call") and isinstance(payload.get("name"), str):
            arguments = payload.get("arguments") if kind == "function_call" else payload.get("input")
            items.append(("tool", payload["name"], tool_argument(arguments)))
        elif kind == "local_shell_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            items.append(("tool", "shell", tool_argument(action)))
    return items


@lru_cache(maxsize=8)
def read_recent_activity(provider, path, modified, size):
    """The latest assistant steps, from at most the last ACTIVITY_TAIL bytes of the transcript."""
    with path.open("rb") as stream:
        if size > ACTIVITY_TAIL:
            stream.seek(size - ACTIVITY_TAIL)
            stream.readline()
        return tuple(activity_items(stream, provider)[-ACTIVITY_ITEMS:])


def recent_activity(identity):
    return read_transcript(identity, read_recent_activity, ())


SGR = re.compile(r"\x1b\[[0-9;:]*m")
# Lines a shown preview keeps before the list stops growing into it.
PREVIEW_LINES = 6


def preview_line(text, width):
    """Keep tmux colour attributes while clipping printable cells to their pane."""
    pieces = []
    offset = 0
    for match in SGR.finditer(text):
        plain = printable(text[offset:match.start()])
        size = prefix_length(plain, width)
        pieces.append(plain[:size])
        if size < len(plain):
            return "".join(pieces)
        width -= sum(map(cell_width, plain))
        pieces.append(match.group())
        offset = match.end()
    plain = printable(text[offset:])
    pieces.append(plain[:prefix_length(plain, width)])
    return "".join(pieces)


PROMPT_MARKS = ("❯", "›", ">")


def is_rule(plain):
    plain = plain.strip()
    return len(plain) >= 8 and plain.startswith("─") and plain.endswith("─") and plain.count("─") * 2 > len(plain)


def without_composer(lines):
    """Drop the Claude or Codex input box so the preview cannot be mistaken for a place to type."""
    plain = [SGR.sub("", line) for line in lines]
    end = len(plain)
    while end and not plain[end - 1].strip():
        end -= 1
    rules = [i for i in range(end - 1, max(-1, end - 30), -1) if is_rule(plain[i])]
    if len(rules) < 2:
        return lines
    bottom, upper = rules[0], rules[1]
    if end - bottom > 8 or not 1 < bottom - upper <= 16 \
            or not plain[upper + 1].lstrip().startswith(PROMPT_MARKS):
        return lines
    return lines[:upper] + lines[bottom + 1:]


def paint_window(panes, caller, top, height, width, previous):
    # Curses owns the controls. Only this rectangle is painted directly so RGB
    # colours and terminal-font glyphs survive without a curses palette mapping.
    if height < 1 or width < 2 or not panes:
        return {}
    full_w = max(x + w for _, x, _, w, _ in panes)
    full_h = max(y + h for _, _, y, _, h in panes)
    rows_by_y = {}
    def write(y, x, value):
        rows_by_y.setdefault(y, []).append(f"\x1b[{top+y+1};{x+1}H\x1b[0m{value}\x1b[0m")

    for pane, x, y, w, h in panes:
        left, upper = x * width // full_w, y * height // full_h
        right = (x + w) * width // full_w
        bottom = (y + h) * height // full_h
        if right < width:
            right = min(right, (x + w + 1) * width // full_w - 1)
        if bottom < height:
            bottom = min(bottom, (y + h + 1) * height // full_h - 1)
        cols, rows = right - left, bottom - upper
        if cols <= 0 or rows <= 0:
            continue
        if right < width:
            for row in range(upper, bottom):
                write(row, right, "│")
        if bottom < height:
            write(bottom, left, "─" * cols)
        if pane == caller:
            write(upper, left, preview_line("cat-herdr · this pane", cols))
            continue
        lines = without_composer(output("tmux", "capture-pane", "-ept", pane).splitlines())
        while lines and not SGR.sub("", lines[-1]).strip():
            lines.pop()
        for row, value in enumerate(lines[-rows:]):
            write(upper + row, left, preview_line(value, cols))
    changes = []
    for y in sorted(previous.keys() | rows_by_y.keys()):
        if previous.get(y) != rows_by_y.get(y):
            changes.append(f"\x1b[{top+y+1};1H\x1b[0m\x1b[2K")
            changes.extend(rows_by_y.get(y, ()))
    if changes:
        sys.stdout.write("\x1b7" + "".join(changes) + "\x1b8")
        sys.stdout.flush()
    return rows_by_y


def tmux_sessions():
    return read_tmux_sessions(output)


def read_tmux_sessions(output):
    caller = os.environ.get("TMUX_PANE") if os.environ.get("TMUX") else None
    fields = ("session_id", "session_name", "session_attached", "session_activity", "session_last_attached",
              "window_index", "window_name", "window_active", "pane_id", "pane_index", "pane_active",
              "pane_current_command", "pane_left", "pane_top", "pane_width", "pane_height", "window_zoomed_flag")
    fmt = "\t".join("#{" + field + "}" for field in fields)
    sessions = {}
    protected = set()
    for row in output("tmux", "list-panes", "-aF", fmt).splitlines():
        parts = row.split("\t", len(fields) - 1)
        if len(parts) != len(fields):
            continue
        (sid, name, attached, activity, last_attached, wi, window, active, pane, _pi, foremost,
         command, x, y, w, h, zoomed) = parts
        item = sessions.setdefault(sid, dict(name=name, attached=attached, windows={}, pane=None,
                                             activity=activity, last_attached=last_attached))
        if active == "1":
            item["window"] = f"{wi}: {window}"
            if zoomed != "1" or foremost == "1":
                item["windows"][pane] = (pane, int(x), int(y), int(w), int(h))
        if active == foremost == "1":
            item["pane"] = pane
            item["command"] = command
        if pane == caller:
            protected.add(sid)
    return sessions, protected


def attachment_ink(item, palette):
    if not item:
        return 0
    return palette.get("orange" if item["attached"] == "0" else curses.COLOR_GREEN, 0)


def hook_setup_lines(cctop=True):
    adapter = "Native setup: cat-herdr hook-adapter PROVIDER"
    if not cctop:
        return (adapter, "cctop is disabled in user settings.", "Guide: " + HOOK_GUIDE)
    if sys.platform != "darwin":
        return ("Guide: " + HOOK_GUIDE, adapter, "Linux uses live tmux panes.")
    published, _ = cctop_sessions()
    current_sources = {record.get("source") for record in details_for(published).values()}
    missing = [PROVIDERS[source] for command, source in PROVIDER_COMMANDS.items()
               if shutil.which(command) and source not in current_sources]
    diagnostic = ("No current cctop feed: " + ", ".join(missing),) if missing else ()
    return (
        "Guide: " + HOOK_GUIDE,
        adapter,
        *diagnostic,
        "In cctop Settings → Tools:",
        "Claude Code: Copy Install Command.",
        "Codex: Install Hooks, review and trust via /hooks, then restart.",
        "Pi and OpenCode: Install Plugin.",
        "Restart each CLI after setup.",
    )


def count_digit(count, key, *, limit=999):
    """The count after a digit key, as in vim (3j moves three), or None for any other key."""
    if ord("1") <= key <= ord("9") or (count and key == ord("0")):
        return min(limit, count * 10 + key - ord("0"))
    return None


def page_offset(key, offset, page, last):
    """Scroll offset after a paging key: a page, half a page (Ctrl-d, Ctrl-u), or either end."""
    if key in (ord("g"), curses.KEY_HOME):
        return 0
    if key in (ord("G"), curses.KEY_END):
        return last
    step = max(1, page // 2) if key in (4, 21) else page
    return offset - step if key in (curses.KEY_PPAGE, 21) else offset + step


LIST_JUMP_KEYS = (ord("g"), ord("G"), curses.KEY_HOME, curses.KEY_END, ord("H"), ord("M"), ord("L"),
                  4, 21, curses.KEY_NPAGE, curses.KEY_PPAGE)


def list_jump(key, selected, shown, total, count=0):
    """Row after a vim jump: g and G the ends (5G row five), H M L the top, middle and
    bottom of the screen, Ctrl-d Ctrl-u half a screen, PgDn PgUp a whole one."""
    shown = sorted(shown) or [selected]
    if key in (ord("g"), curses.KEY_HOME):
        target = count - 1 if count else 0
    elif key in (ord("G"), curses.KEY_END):
        target = count - 1 if count else total - 1
    elif key in (ord("H"), ord("M"), ord("L")):
        target = shown[{ord("H"): 0, ord("M"): len(shown) // 2, ord("L"): -1}[key]]
    else:
        step = max(1, len(shown) // 2) if key in (4, 21) else len(shown)
        target = selected - step if key in (21, curses.KEY_PPAGE) else selected + step
    return max(0, min(target, total - 1))


def help_rows(sections, room, autometta_available):
    """Lay out help sections as rows of (x, text, style) segments, keys in one column."""
    bold = curses.A_BOLD
    shown = []
    for title, items in sections:
        items = [item for item in items if autometta_available or not item[2:]]
        if items:
            shown.append((title, items))
    keys = [item[0] for _, items in shown for item in items if item[0]]
    key_room = max((sum(map(cell_width, key)) for key in keys), default=0)
    text_x = 2 + key_room + 2
    hanging = room - text_x < 16
    rows = []
    for title, items in shown:
        if rows:
            rows.append([])
        rows.append([(0, title.upper(), bold)])
        # A note under keyed rows lines up with their descriptions.
        note_x = 2 if hanging or not any(item[0] for item in items) else text_x
        for key, text, *_ in items:
            if not key:
                rows.extend([(note_x, line, 0)] for line in textwrap.wrap(text, max(1, room - note_x)))
            elif hanging:
                rows.append([(2, key, bold)])
                rows.extend([(4, line, 0)] for line in textwrap.wrap(text, max(1, room - 4)))
            else:
                lines = textwrap.wrap(text, room - text_x) or [""]
                rows.append([(2, key, bold), (text_x, lines[0], 0)])
                rows.extend([(text_x, line, 0)] for line in lines[1:])
    return rows


def show_settings(screen, running_settings, list_views=None):
    if list_views is None:
        list_views = load_list_views()
    options = (("subscription_usage", "Subscription usage"), ("cctop", "cctop"), ("autometta", "Autometta"),
               (None, "Display"), ("agents", "Agents view"), ("runs", "Runs view"))
    selectable = [index for index, (key, _) in enumerate(options) if key is not None]
    notice = ""
    try:
        saved_settings = load_settings(config_path()) or Settings()
    except ConfigError:
        saved_settings = running_settings
        notice = "Cannot load saved settings. Showing active settings."
    selected = 0
    screen.clearok(True)
    screen.timeout(-1)
    while True:
        height, width = screen.getmaxyx()
        room = max(1, width - 1)
        status = textwrap.wrap(notice, room)[:max(0, height - 3)]
        capacity = max(0, min(len(options), height - 2 - len(status)))
        selected_row = selectable[selected]
        first = max(0, selected_row - capacity + 1)
        screen.erase()
        if width > 1:
            screen.addstr(0, 0, fit("Settings", room), curses.A_BOLD)
            for i, (key, label) in enumerate(options[first:first + capacity], first):
                if key is None:
                    line = label
                else:
                    marker = "›" if i == selected_row else " "
                    state = list_views[key] if key in list_views else ("on" if getattr(saved_settings, key) else "off")
                    line = f"{marker} {label:<18}  {state}"
                style = curses.A_BOLD if key is None or i == selected_row else 0
                screen.addstr(i - first + 1, 0, fit(line, room), style)
            for y, line in enumerate(status, height - 1 - len(status)):
                screen.addstr(y, 0, fit(line, room), curses.A_BOLD)
            if height >= 2:
                keys = fullest_footer(room, "Esc b Del q back · ↑↓ select · Space or Return toggle",
                                      "Esc b Del q back · ↑↓ · Space/Enter toggle",
                                      "Esc b Del q back · ↑↓ · Space/Enter",
                                      "Esc b Del q ↑↓ Space/Enter", "Esc ↑↓ Space/Enter", "Esc ↑↓", "Esc")
                screen.addstr(height - 1, 0, fit(keys, room), curses.A_DIM)
        screen.refresh()
        pressed = screen.getch()
        if pressed in (*BACK_KEYS, ord("q")):
            return
        if pressed in (curses.KEY_UP, ord("k")):
            selected = max(0, selected - 1)
        elif pressed in (curses.KEY_DOWN, ord("j")):
            selected = min(len(selectable) - 1, selected + 1)
        elif pressed in (ord(" "), curses.KEY_ENTER, 10, 13):
            key = options[selected_row][0]
            if key in list_views:
                toggle_list_view(list_views, key)
                continue
            try:
                saved_settings = toggle_integration(key)
            except ConfigError as error:
                notice = str(error)
            else:
                notice = "Restart Cat Herdr to apply"


def help_footer(room, setup, scroll):
    suffix = (" · ↑↓ scroll" if room >= 40 else " · ↑↓") if scroll else ""
    if not setup:
        return "Esc back · s Hook setup · , Settings" + suffix
    arrows = " ↑↓" if scroll else ""
    return fullest_footer(room, "Esc b Del q back" + suffix, "Esc b Del q back" + arrows,
                          "Esc b Del q" + arrows, "Esc back" + arrows, "Esc")


def show_help(screen, page, settings=Settings(), *, autometta_available=False, list_views=None, idle=None):
    """A page's Help. `idle`, when given, is called every two seconds while Help waits for a key."""
    heading = HELP_TITLES.get(page, page.title())
    sections = (*PAGE_HELP[page],
                ("See also", (("s", "Hook setup for agent status feeds"), (",", "Settings"),
                              ("", "Guide: " + HOOK_GUIDE), ("", "Cat Herdr " + build_label()))))
    offset = help_offset = count = 0
    setup = None
    screen.clearok(True)
    while True:
        height, width = screen.getmaxyx()
        room = max(1, width - 1)
        if setup is None:
            rows = help_rows(sections, room, autometta_available)
        else:
            rows = help_rows((("Status feeds", tuple(("", line) for line in setup)),), room, True)
        capacity = max(0, height - 3)
        last = max(0, len(rows) - capacity)
        offset = max(0, min(offset, last))
        screen.erase()
        if width > 1:
            title = f"{heading} Help" if setup is None else "Hook Setup"
            screen.addstr(0, 0, fit(title, room), curses.A_BOLD)
            if room >= len(title) + 12:
                brand_x = len(title) + 2 if width > ROW_HINT_WIDTH else room - 9
                screen.addstr(0, brand_x, "cat-herdr", curses.A_DIM)
            if height >= 2:
                hint = help_footer(room, setup is not None, last)
                screen.addstr(height - 1, 0, fit(hint, room), curses.A_DIM)
            for y, segments in enumerate(rows[offset:offset + capacity], 2):
                for x, text, style in segments:
                    if x < room:
                        screen.addstr(y, x, fit(text, room - x), style)
        screen.refresh()
        screen.timeout(-1 if idle is None else 2000)
        key = screen.getch()
        if key == -1 and idle is not None:
            idle()
            continue
        if count_digit(count, key) is not None:
            count = count_digit(count, key)
            continue
        repeat, count = max(1, count), 0
        if key in (*BACK_KEYS, ord("q")):
            if setup is None:
                return
            setup, offset = None, help_offset
        elif key == ord("s") and setup is None:
            setup, help_offset, offset = hook_setup_lines(settings.cctop), offset, 0
        elif key == ord(",") and setup is None:
            show_settings(screen, settings, list_views)
        elif key in (curses.KEY_UP, ord("k")):
            offset -= repeat
        elif key in (curses.KEY_DOWN, ord("j")):
            offset += repeat
        elif key in PAGE_KEYS:
            offset = page_offset(key, offset, max(1, capacity), last)


class SavedChatsTree:
    """Which rows of the Saved chats page are open, and which one is selected."""

    def __init__(self):
        self.days = []
        self.folds = {}
        self.selected = None
        self.position = 0
        self.offset = 0

    def load(self, days, reveal):
        """Take a newly built tree. With reveal, the newest save not seen before is opened and selected."""
        known = {save["key"] for day in self.days for save in day["rows"]}
        self.days = days
        new = next(((day, save) for day in days for save in day["rows"] if save["key"] not in known), None)
        if reveal and new:
            for row in new:
                self.folds[row["key"]] = True
            self.selected = new[1]["key"]

    def reveal(self, path):
        """Open and select the save of this history file with its day; False when the tree does not hold it."""
        found = holding_save(self.days, dict(kind="save", key=("save", path.name)))
        if found:
            self.folds.update({row["key"]: True for row in found})
            self.selected = found[1]["key"]
        return bool(found)

    def is_open(self, row):
        if row.get("lazy"):
            return bool(self.folds.get(row["key"]))
        return bool(row.get("rows")) and self.folds.get(row["key"], row["kind"] == "session")

    def visible(self):
        """[(row, depth, parent row)] for the rows on show, from the top."""
        shown = []

        def walk(rows, depth, parent):
            for row in rows:
                shown.append((row, depth, parent))
                if self.is_open(row):
                    walk(row["rows"], depth + 1, row)

        walk(self.days, 0, None)
        return shown

    def index(self, shown):
        """Where the selection is in the rows on show; a row that has gone leaves it at the same height."""
        keys = [row["key"] for row, _, _ in shown]
        self.position = keys.index(self.selected) if self.selected in keys else max(0, min(self.position, len(keys) - 1))
        self.selected = keys[self.position] if keys else None
        return self.position

    def scroll(self, index, capacity, total):
        """The first row to draw so that the selected one is on screen."""
        self.offset = max(0, min(self.offset, index, total - capacity), index - capacity + 1)
        return self.offset

    def text(self, row, depth, selected, room):
        fold = "" if not (row.get("rows") or row.get("lazy")) else "▾ " if self.is_open(row) else "▸ "
        label = f"{'›' if selected else ' '} {'  ' * depth}{fold}{row['text']}"
        return label if row["kind"] != "shell" else row_with_fields(label, row["fields"], room)


def row_with_fields(label, fields, room):
    """A row's label then its fields. Short fields give up their spare columns, so a long one cannot hide the rest."""
    fields = list(map(printable, fields))
    available = room - len(label) - 2 * len(fields)
    sizes = [sum(map(cell_width, field)) for field in fields]
    for i, column in enumerate(sorted(range(len(fields)), key=sizes.__getitem__)):
        width = max(1, available // (len(fields) - i))
        fields[column] = fit(fields[column], width)
        available -= min(sizes[column], width)
    return "  ".join([label, *fields])


SAVED_CHATS_EMPTY = "No saves yet · S saves the chats in tmux"
SAVED_CHATS_KEYS = "r restore · a all · S save · R layout · ? Help · Esc back"
SAVED_CHATS_ARCHIVE_KEYS = "r restore · a all · S save · R layout · A archive · ? Help · Esc back"
SAVED_CHATS_DESTINATION_KEYS = "r restore · a all · S save · R layout · A archive · D destination · ? Help · Esc back"
SAVED_CHATS_WIDE_KEYS = SAVED_CHATS_DESTINATION_KEYS + " · ↑↓ move · →← open, close"
LAYOUT_PROMPT = "Restore layout? y yes · Esc no"
ENTER_KEYS = (curses.KEY_ENTER, 10, 13)
RESTORE_ALL_SELECT = "Select a save to restore all of it"
RESTORE_ALL_FAILURES = (saved.LayoutError, OSError, ValueError, subprocess.SubprocessError, RecursionError)
ARCHIVE_TITLE = "Saved chats · Archive"
ARCHIVE_KEYS = "/ filter · D destination · ? Help · Esc back"
ARCHIVE_WIDE_KEYS = ARCHIVE_KEYS + " · ↑↓ move"
ARCHIVE_READING = "Reading transcripts…"
ARCHIVE_EMPTY = "No interactive Claude Code or Codex chats in the transcripts"
ARCHIVE_BROWSE_ONLY = "Press D to choose a destination for one chat"
ARCHIVE_QUERY_CHARS = 200
ARCHIVE_DETAIL_LINES = 3


class ChatArchive:
    """The chats of the archive as they were read, the filter on them, and the chat selected by provider and id."""

    def __init__(self, chats):
        self.chats = chats
        self.list = SavedChatsTree()
        self.apply("")

    def apply(self, query):
        self.query = query
        self.list.days = [dict(kind="archive", key=("archive", chat["provider"], chat["session_id"]), chat=chat,
                               time=saved.archive_time(chat))
                          for chat in self.chats if saved.archive_matches(chat, query)]
        self.time_width = max((len(row["time"]) for row in self.list.days), default=0)
        if self.list.selected not in [row["key"] for row in self.list.days]:
            self.list.position = self.list.offset = 0

    def title(self):
        if not self.query:
            return f"{ARCHIVE_TITLE} · {saved.chat_count(len(self.chats))}"
        return f"{ARCHIVE_TITLE} · {len(self.list.days)} of {saved.chat_count(len(self.chats))} · /{self.query}"

    def empty(self):
        return f"No chat matches /{self.query} · Esc clears the filter" if self.query and self.chats else ARCHIVE_EMPTY

    def text(self, row, chosen, room):
        chat = row["chat"]
        label = f"{'›' if chosen else ' '} {row['time']:<{self.time_width}}  {chat['provider']:<6}"
        fields = [chat["title"] or chat["prompt"], saved.home_path(chat["folder"])]
        return row_with_fields(label, [field for field in fields if field], room)

    @staticmethod
    def detail(chat, room, limit):
        """Up to `limit` lines on the selected chat: what names it for a restore, then the first prompt typed."""
        lines = [fit(f"{chat['provider']} {chat['session_id']}  {saved.home_path(chat['folder'])}", room)]
        if chat["prompt"]:
            lines += wrap_detail("First prompt: " + chat["prompt"], room, limit - 1, words=True)
        return lines[:limit]


def paint_destination(screen, chat, name, preview):
    height, width = screen.getmaxyx()
    room = max(1, width - 1)
    lines = ["Saved chats · Place one chat", ""]
    lines += wrap_detail(f"{chat['provider']} {chat['session_id']}", room)
    lines += [fit(chat["name"], room), fit(saved.home_path(chat["folder"]), room), ""]
    prompt = len(lines)
    if preview:
        action = "New window in" if preview.session else "New session"
        lines += wrap_detail(f"{action} {name}", room, words=True)
        if preview.launcher:
            lines.append(f"via {preview.launcher[0]}")
        keys = "y open · Esc cancel"
    else:
        lines += wrap_detail(f"Destination session: {name}█", room) if len(name) <= 64 else [
            "Name exceeds 64 characters", "Ctrl-U clears the name"]
        keys = "Enter preview · Esc cancel"
    ready = room >= len(keys) and height >= len(lines) + 1
    screen.erase()
    if ready:
        for y, line in enumerate(lines):
            screen.addstr(y, 0, fit(line, room), curses.A_BOLD if y == 0 or y >= prompt else 0)
        screen.addstr(height - 1, 0, keys, curses.A_DIM)
    elif width > 1 and height > 1:
        screen.addstr(0, 0, fit("Enlarge window · Esc cancel", room), curses.A_BOLD)
    screen.refresh()
    return ready


def destination_dialog(screen, row, snapshot):
    """Return (message, opened session). A None message asks the dashboard to quit."""
    chat = deepcopy(row["chat"] if row["kind"] == "archive" else row["chats"][0])
    history_path = row.get("plan", {}).get("history_path")
    name, preview = "", None
    screen.timeout(2000)
    while True:
        ready = paint_destination(screen, chat, name, preview)
        try:
            key = screen.get_wch()
        except curses.error:
            continue
        if key == curses.KEY_RESIZE:
            screen.clearok(True)
        elif key == "\x03":
            return None, ""
        elif key == "\x1b":
            return "Restore cancelled", ""
        elif preview is not None:
            if key == "y" and ready:
                saved.place_chat(chat, history_path, preview, *snapshot())
                return f"Opened 1 chat in {name}", name
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if ready:
                preview = saved.placement_plan(chat, history_path, name, *snapshot())
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE, curses.KEY_DC):
            name = name[:-1]
        elif key == "\x15":
            name = ""
        elif isinstance(key, str):
            # Keep invalid characters through Enter. Dropping them could choose a different session.
            name += key


def archive_page(screen, chats, idle, help_page, place=None):
    """The archive of the Saved chats page, open until a back key. Returns True when the dashboard is to quit.

    The transcripts are read once, as the page opens, against the (rows, records) in `chats`. `idle` is called
    while the page waits for a key and reads none of them. Only D starts a placement.
    """
    screen.erase()
    height, width = screen.getmaxyx()
    if width > 1 and height > 2:
        screen.addstr(0, 0, fit(ARCHIVE_TITLE, width - 1), curses.A_BOLD)
        screen.addstr(2, 0, fit(ARCHIVE_READING, width - 1))
    screen.refresh()
    archive = ChatArchive(saved.archive_chats(*chats))
    message, typing = "", None
    screen.clearok(True)
    while True:
        shown = archive.list.visible()
        index = archive.list.index(shown)
        height, width = screen.getmaxyx()
        room = max(1, width - 1)
        detail = ChatArchive.detail(shown[index][0]["chat"], room, min(ARCHIVE_DETAIL_LINES, height - 8)) \
            if shown and height > 8 else []
        capacity = max(1, height - 4 - len(detail))
        offset = archive.list.scroll(index, capacity, len(shown))
        screen.erase()
        if width > 1 and height > 1:
            screen.addstr(0, 0, fit(archive.title(), room), curses.A_BOLD)
            if not shown and height > 4:
                screen.addstr(2, 0, fit(archive.empty(), room))
            for y, (row, _, _) in enumerate(shown[offset:offset + capacity], 2):
                if y >= height - 2:
                    break
                chosen = y - 2 + offset == index
                text = fit(archive.text(row, chosen, room), room)
                screen.addstr(y, 0, text, curses.A_BOLD if chosen else 0)
                if chosen and typing is None:
                    paint_row_hints(screen.addstr, y, width, text, "D destination")
            for y, line in enumerate(detail, height - 2 - len(detail)):
                screen.addstr(y, 0, line, curses.A_DIM)
            # A filter longer than the line shows its end, where the typing is.
            status = message if typing is None else f"/{typing[-max(1, room - 2):]}█"
            if status and height > 2:
                screen.addstr(height - 2, 0, fit(status, room), curses.A_BOLD)
            keys = "Enter filter · Esc cancel" if typing is not None else \
                ARCHIVE_WIDE_KEYS if room >= len(ARCHIVE_WIDE_KEYS) else ARCHIVE_KEYS
            screen.addstr(height - 1, 0, fit(keys, room), curses.A_DIM)
        screen.refresh()
        screen.timeout(2000)
        if typing is not None:
            # Every key is text here, so the letters that move, go back or restore elsewhere can be searched for.
            try:
                key = screen.get_wch()
            except curses.error:
                idle()
                continue
            if key == curses.KEY_RESIZE:
                screen.clearok(True)
            elif key == "\x03":
                return True
            elif key in ("\n", "\r", curses.KEY_ENTER):
                archive.apply(typing)
                typing = None
            elif key == "\x1b":
                typing = None
            elif key in ("\x7f", "\b", curses.KEY_BACKSPACE, curses.KEY_DC):
                typing = typing[:-1]
            elif key == "\x15":
                typing = ""
            elif isinstance(key, str) and key.isprintable() and len(typing) < ARCHIVE_QUERY_CHARS:
                typing += key
            continue
        key = screen.getch()
        if key == curses.KEY_RESIZE:
            screen.clearok(True)
            continue
        if key == -1:
            idle()
            continue
        message = ""
        if key == 3:
            return True
        if key == 27 and archive.query:
            archive.apply("")
        elif key in (*BACK_KEYS, ord("q")):
            return False
        elif key == ord("/"):
            typing = archive.query
        elif key == ord("?"):
            help_page(idle)
            screen.clearok(True)
        elif key in (ord("r"), curses.KEY_ENTER, 10, 13):
            message = ARCHIVE_BROWSE_ONLY
        elif not shown:
            continue
        elif key == ord("D") and place:
            row = shown[index][0]
            message, opened = place(row)
            if message is None:
                return True
            if opened:
                archive.chats.remove(row["chat"])
                archive.apply(archive.query)
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            archive.list.position = index + (-1 if key in (curses.KEY_UP, ord("k")) else 1)
            archive.list.selected = None
        elif key in LIST_JUMP_KEYS:
            on_screen = range(offset, min(len(shown), offset + capacity))
            archive.list.position = list_jump(key, index, on_screen, len(shown))
            archive.list.selected = None


def existing_prompt(name, busy=""):
    """What a layout review asks when its session is in tmux; replace is not offered for one that is busy."""
    if busy:
        return f"{name} is running {busy} · n new name · Esc cancel"
    return f"{name} exists · Enter replace · n new name · Esc cancel"


def offered_prompt(names):
    """The one question about the sessions to restore that are in tmux and could be replaced."""
    found = f"{names[0]} exists" if len(names) == 1 else f"{len(names)} sessions exist"
    return f"{found} · Enter replace · n new name · l leave · Esc cancel"


def review_footer(room, message, back, total, offset, capacity, choices=""):
    scroll = f" · ↑↓ scroll {offset + 1}–{offset + capacity}/{total}" if total > capacity else ""
    keys = f"b Del q {back} · Ctrl-C quit"
    arrows = " ↑↓" if scroll else ""
    action = f"{choices} · " if choices else ""
    return fullest_footer(room, f"{message} · {keys}{scroll}",
                          f"{action}{keys}{scroll}", f"{action}{keys}{arrows}",
                          f"{action}b Del q {back} · ^C quit{arrows}",
                          f"{action}b Del q ^C{arrows}", f"{choices} b Del q ^C{arrows}".strip(),
                          choices or "b Del q", choices.split()[0] if choices else "b")


def paint_layout_preview(screen, row, lines, offset, capacity, room, prompt=LAYOUT_PROMPT):
    title = f"Saved chats · {row['plan']['history_path'].stem}"
    screen.addstr(0, 0, fit(title, room), curses.A_BOLD)
    label = f"› {row['name']}"
    if not paint_row_prompt(screen, 2, label, prompt, room, curses.A_BOLD):
        screen.addstr(2, 0, fit(label, room), curses.A_BOLD)
        screen.addstr(1, 0, prompt, curses.A_BOLD)
    for y, line in enumerate(lines[offset:offset + capacity], 3):
        screen.addstr(y, 0, fit(line, room))
    hint = review_footer(room, "Other panes open shells", "cancel", len(lines), offset, capacity)
    screen.addstr(capacity + 3, 0, fit(hint, room), curses.A_DIM)


def holding_save(days, row):
    """(day row, save row) of the save a tree row is part of; None for a day, Recent transcripts or no row."""
    if not row or row["kind"] in ("day", "transcripts"):
        return None
    owner = row["key"][1]
    return next(((day, save) for day in days if day["kind"] == "day" for save in day["rows"]
                 if save["key"] == ("save", owner)), None)


def paint_review_page(screen, review, offset, capacity, room):
    screen.addstr(0, 0, fit(review["title"], room), curses.A_BOLD)
    screen.addstr(1, 0, fit(review["prompt"], room), curses.A_BOLD)
    lines = review["lines"]
    for y, line in enumerate(lines[offset:offset + capacity], 2):
        screen.addstr(y, 0, fit(line, room))
    choices = review.get("keys", "y")
    hint = review_footer(room, f"Nothing changes until {choices}", "cancel" if review.get("keys") else "back",
                         len(lines), offset, capacity, "Enter n l" if review.get("keys") else "y yes")
    screen.addstr(capacity + 2, 0, fit(hint, room), curses.A_DIM)


def paint_review(screen, review, offset):
    """Draw a review that asks before a restore, from line `offset`, or ask for a larger window.

    Returns (the offset within the review, the lines a page holds, the last offset, whether its prompt is shown).
    """
    height, width = screen.getmaxyx()
    room = max(1, width - 1)
    capacity = max(1, height - 3)
    last = max(0, len(review["lines"]) - capacity)
    offset = min(last, max(0, offset))
    can_confirm = room >= cells(review["prompt"]) and height >= 5
    if can_confirm:
        paint_review_page(screen, review, offset, capacity, room)
    elif width > 1 and height > 1:
        screen.addstr(0, 0, fit("Enlarge window · Esc cancel", room), curses.A_BOLD)
    return offset, capacity, last, can_confirm


def restored_message(chats, sessions, left=()):
    """What a restore of ticked rows did: the summary of each kind asked for, where to read why something failed,
    an old session that stays, and the sessions tmux had by their turn. `left` names those the user chose to leave."""
    parts = [saved.restore_message(chats)] if chats else []
    if sessions:
        parts.append(saved.all_summary(sessions))
        if any(result.outcome == saved.FAILED for result in sessions):
            parts = [part.replace(EXPLAINS, "") for part in parts]
            parts[-1] += EXPLAINS
        parts += [result.problem for result in sessions if result.problem][:1]
        there = [printable(result.name) for result in sessions if result.exists and result.name not in left]
        if there:
            parts.append(f"{', '.join(there)} {'exists' if len(there) == 1 else 'exist'}, left alone")
    return " · ".join(parts)


EXPLAINS = " · ? explains"
GRID_SHORT_KEYS = "Space tick · Enter review · ? Help · Esc back"
GRID_KEYS = "Space tick · Enter review · a chats · s sessions · ? Help · Esc back"
GRID_WIDE_KEYS = GRID_KEYS + " · ↑↓ move"
GRID_NOTHING_TICKED = "Tick a chat to restore"
GRID_NO_ROW_TICKED = "Tick a chat or a session to restore"
GRID_CHANGED = "Changed since the review · Enter reviews again"
GRID_NOT_READ = "…"
GRID_UNKNOWN = "-"
GRID_BOX_CELLS = 6
GRID_USED_CELLS = len("Last used")
GRID_CREATED_CELLS = len("2026-11-03")
GRID_PROVIDER_CELLS = len("Provider")
GRID_STATE_CELLS = len("no folder")
GRID_SESSION_STATE_CELLS = len("cannot rebuild")
# Folder, then Created, gives way once the name beside it would have fewer cells than this.
GRID_TEXT_ROOM = 12
GRID_FIRST_WAIT = 0.1
GRID_QUICK_POLL_SECONDS = 5
GRID_SLOW_POLL_MS = 500
GRID_UNTICKABLE = {"running": "already running", "no folder": "its folder is gone",
                   saved.DROPPED: "the same chat is in a row above"}
# Space ticks in the grid, so it pages nowhere on the Saved chats pages.
SAVED_PAGE_KEYS = tuple(key for key in PAGE_KEYS if key != ord(" "))


class TranscriptTimes:
    """When saved chats were last used and created, found and read from their transcripts on a daemon thread.

    The page collects what has been read so far. A read that does not come back is left behind: closing tells
    the thread to stop before its next chat, and nothing waits for it.
    """

    def __init__(self, chats):
        self.results = SimpleQueue()
        self.closed, self.done = Event(), Event()
        Thread(target=self.read, args=(list(chats), saved.TranscriptFinder()), daemon=True).start()

    def read(self, chats, finder):
        try:
            for number, chat in enumerate(chats):
                if self.closed.is_set():
                    break
                try:
                    times = saved.chat_times(chat, finder)
                except (OSError, ValueError, RecursionError):
                    times = None, None
                self.results.put((number, times))
        finally:
            self.done.set()

    def collect(self):
        """[(number of the chat, (last used, created))] read since the last call."""
        found = []
        while True:
            try:
                found.append(self.results.get_nowait())
            except Empty:
                return found

    def close(self):
        self.closed.set()


def grid_cell(text, width):
    text = fit(text, width)
    return text + " " * (width - cells(text))


def grid_widths(room, name_cells, folder_cells, state_cells=GRID_STATE_CELLS):
    """(cells for the name, cells for the folder, whether Created shows); no cells means the folder is left out."""
    spare = room - GRID_BOX_CELLS - GRID_USED_CELLS - GRID_PROVIDER_CELLS - state_cells - 6
    with_created = spare - GRID_CREATED_CELLS - 2
    with_folder = with_created - 2
    if with_folder >= 2 * GRID_TEXT_ROOM:
        name = min(name_cells, max(GRID_TEXT_ROOM, with_folder - folder_cells))
        return name, min(folder_cells, with_folder - name), True
    if with_created >= GRID_TEXT_ROOM:
        return min(name_cells, with_created), 0, True
    return max(1, min(name_cells, spare)), 0, False


class SessionRow(NamedTuple):
    """One saved session as a row of the grid; reason says why it cannot be ticked and is "" when it can."""
    name: str
    state: str
    reason: str
    folder: str


class SessionSurvey(NamedTuple):
    """The saved sessions judged against live tmux and the settings: {name: AllStep}, what they were judged by,
    and the failure that kept them from being judged."""
    steps: dict
    ground: tuple = ()
    failure: Optional[Exception] = None


def survey_sessions(data, pane, everything):
    """Judge every session of a save, or without `everything` only those that no saved chat names."""
    named = {chat["tmux_session"] for chat in saved.saved_entries(data)}
    names = None if everything else [name for name in saved.window_sessions(data) if name not in named]
    if names == []:
        return SessionSurvey({})
    try:
        ground = saved.restore_ground(data, pane)
        return SessionSurvey({step.name: step for step in saved.plan_all(data, *ground, names)}, ground)
    except RESTORE_ALL_FAILURES as failure:
        return SessionSurvey({}, failure=failure)


def session_state(step, failure):
    """(the state a session row shows, why it cannot be ticked)."""
    if isinstance(failure, saved.SettingsError):
        return "settings error", str(failure)
    if failure or step is None:
        return "cannot rebuild", str(failure or "the save holds no layout for it")
    if step.kind == "exists":
        return "exists", "" if saved.offered(step) else f"running {step.busy}" if step.busy else "already in tmux"
    if step.kind == "skip":
        return "skipped", "skipped by settings"
    if step.kind == "unfit":
        return "cannot rebuild", step.work
    return "open", ""


class RestoreGrid:
    """The chats and sessions of one save as rows to tick, and the review of the ticked ones.

    Chats come first, newest use first. A chat row is one saved entry and is known by its number in the save, so
    two copies of a chat are two rows. A session row is known by its name. With `everything`, as `a` opens it, a
    session with chats comes back whole while every chat of it that can be ticked is ticked, and has a row of its
    own when none can.
    """

    def __init__(self, title, plan, chats, ticked, survey, sessions=(), everything=False):
        """`ticked` holds the chats and `sessions` the names of the session rows ticked at first."""
        self.title, self.plan, self.chats = title, plan, list(chats)
        self.survey, self.everything = survey, everything
        self.names = [printable(chat["name"] or chat["tmux_session"]) for chat in self.chats]
        self.folders = [printable(saved.home_path(chat["folder"])) for chat in self.chats]
        self.states = self.states_in(plan)
        self.sessions = self.session_rows()
        wanted = {id(chat) for chat in ticked}
        self.ticked = {number for number in self.open_chats() if id(self.chats[number]) in wanted}
        self.ticked |= set(self.open_sessions()) & set(sessions)
        self.times = {}
        self.order = list(range(len(self.chats)))
        self.selected = None
        self.offset = 0
        self.note = ""
        self.review = None
        self.review_offset = 0
        self.opened = time.monotonic()
        self.reader = TranscriptTimes(self.chats)
        # A quick local read lands on the first frame, and a slow one does not hold it up.
        self.reader.done.wait(GRID_FIRST_WAIT)
        self.collect()

    def open_chats(self, session=None):
        """The numbers of the chats that can be ticked, all of them or those of one session."""
        return [number for number, chat in enumerate(self.chats)
                if self.states[number] == "open" and session in (None, chat["tmux_session"])]

    def open_sessions(self):
        """The names of the session rows that can be ticked."""
        return [row.name for row in self.sessions if not row.reason]

    def session_rows(self):
        with_chats = {chat["tmux_session"] for chat in self.chats}
        rows = []
        for name, folder in saved.window_sessions(self.plan["data"]).items():
            step = self.survey.steps.get(name)
            if name in with_chats and (not self.everything or not step or not saved.can_restore(step) or self.open_chats(name)):
                continue
            state, reason = session_state(step, self.survey.failure)
            rows.append(SessionRow(name, state, reason, saved.home_path(folder) if folder else GRID_UNKNOWN))
        return rows

    def whole_sessions(self):
        """The names of the sessions with chats whose every chat that can be ticked is ticked."""
        found = {name: self.open_chats(name) for name in dict.fromkeys(chat["tmux_session"] for chat in self.chats)}
        return {name for name, numbers in found.items() if numbers and self.ticked.issuperset(numbers)}

    def states_in(self, plan):
        """The state of each row in a plan of its save; a later copy of a chat is dropped."""
        listed = {id(chat): state for chat, state in saved.choose(plan, self.chats)["listed"]}
        return [listed.get(id(chat), "") for chat in self.chats]

    def collect(self):
        """Take the times read since the last call, and give each row its place by them."""
        found = self.reader.collect()
        if found:
            self.times.update(found)

            def newest_first(number):
                used = self.times.get(number, (None, None))[0]
                return used is None, -(used or 0)

            # The sort keeps the save order among rows of one time, and among those of unknown last use, which come last.
            self.order = sorted(range(len(self.chats)), key=newest_first)

    def rows(self):
        """The key of each row from the top: the number of a chat or the name of a session."""
        return [*self.order, *(row.name for row in self.sessions)]

    def index(self):
        """Where the selection is among the rows: the top one until a move or a tick, then with its own row."""
        rows = self.rows()
        return rows.index(self.selected) if self.selected in rows else 0

    def select(self, position):
        rows = self.rows()
        if rows:
            self.selected = rows[max(0, min(position, len(rows) - 1))]

    def scroll(self, index, capacity):
        self.offset = max(0, min(self.offset, index, len(self.rows()) - capacity), index - capacity + 1)
        return self.offset

    def untickable(self, key):
        """Why this row cannot be ticked, "" when it can."""
        if isinstance(key, str):
            return next(row.reason for row in self.sessions if row.name == key)
        state = self.states[key]
        return "" if state == "open" else GRID_UNTICKABLE.get(state) or f"{state.removeprefix('no ')} is not on the PATH"

    def toggle(self):
        """Tick or clear the selected row; a row that cannot open stays clear and the note says why."""
        if not self.rows():
            return
        self.select(self.index())
        reason = self.untickable(self.selected)
        if reason:
            self.note = f"Cannot tick this row: {reason}"
        else:
            self.ticked ^= {self.selected}

    def toggle_all(self, keys):
        """Tick these rows, or clear them when all of them are ticked already."""
        self.select(self.index())
        if self.ticked.issuperset(keys):
            self.ticked.difference_update(keys)
        else:
            self.ticked.update(keys)

    def count(self):
        sessions = sum(row.name in self.ticked for row in self.sessions)
        chats = saved.chat_count(len(self.ticked) - sessions)
        return f"{chats} · {saved.session_count(sessions)} ticked" if self.sessions else f"{chats} ticked"

    def look_again(self, rows, records, survey):
        """Work the states out from this snapshot and survey; a ticked row that can no longer open loses its tick.

        With `everything`, a session that was to come back whole still is when a chat of it starts or stops
        elsewhere, whether its chats or a row of its own now stand for it.
        """
        whole = self.whole_sessions() | {row.name for row in self.sessions if row.name in self.ticked}
        self.states = self.states_in(saved.restore_plan(rows, records, self.plan["data"]))
        self.survey = survey
        self.sessions = self.session_rows()
        chats, sessions = self.open_chats(), self.open_sessions()
        self.ticked &= {*chats, *sessions}
        if self.everything:
            self.ticked.update(number for number in chats if self.chats[number]["tmux_session"] in whole)
            self.ticked.update(whole.intersection(sessions))

    def open_review(self, rows, records, pane):
        """The review of the ticked rows as they stand now, or a note when none of them is left.

        Its `chats` open on their own and its `names` are the sessions to rebuild, whose lines are `session_lines`.
        """
        survey = survey_sessions(self.plan["data"], pane, self.everything)
        if self.everything and survey.failure:
            self.note = f"Cannot restore: {survey.failure}"
            return
        self.look_again(rows, records, survey)
        if not self.ticked:
            self.note = GRID_NO_ROW_TICKED if self.sessions else GRID_NOTHING_TICKED
            return
        names = {row.name for row in self.sessions if row.name in self.ticked}
        if self.everything:
            steps = self.survey.steps
            names |= {name for name in self.whole_sessions() if name in steps and saved.can_restore(steps[name])}
        chats = [self.chats[number] for number in self.order
                 if number in self.ticked and self.chats[number]["tmux_session"] not in names]
        steps = saved.review_chosen(dict(self.plan, entries=[(chat, "open") for chat in chats]), names,
                                    self.survey.ground) if names else []
        session_lines = saved.review_lines(steps)
        asked = [saved.chat_count(len(chats))] * bool(chats) + [saved.session_count(len(names))] * bool(names)
        self.review = dict(title=self.title, prompt=f"Restore {' · '.join(asked)}? y yes · Esc back",
                           lines=[saved.entry_line(chat, "open") for chat in chats] + session_lines,
                           chats=chats, names=[step.name for step in steps], session_lines=session_lines,
                           offered=[step.name for step in steps if saved.offered(step)])
        self.review_offset = 0

    def poll_ms(self):
        """Milliseconds until the next look for more times, None once all are read; a read that hangs is looked for less often."""
        if len(self.times) == len(self.chats):
            return None
        return READ_POLL_MS if time.monotonic() - self.opened < GRID_QUICK_POLL_SECONDS else GRID_SLOW_POLL_MS

    def close(self):
        self.reader.close()

    def time_cells(self, number, now):
        """(last used, created) as a row shows them."""
        if number not in self.times:
            return GRID_NOT_READ, GRID_NOT_READ
        used, created = self.times[number]
        return (GRID_UNKNOWN if used is None else saved.age_text(now - used),
                GRID_UNKNOWN if created is None else saved.local_date(created) or GRID_UNKNOWN)

    def paint(self, screen, room, height, now):
        """Draw the grid: title, column names, rows, the count line and the keys."""
        sessions = {row.name: (printable(row.name), GRID_UNKNOWN, GRID_UNKNOWN, "session", printable(row.folder), row.state)
                    for row in self.sessions}
        name_width, folder_width, created = grid_widths(
            room, max([len("Name"), *map(cells, self.names), *(cells(row[0]) for row in sessions.values())]),
            max([len("Folder"), *map(cells, self.folders), *(cells(row[4]) for row in sessions.values())]),
            GRID_SESSION_STATE_CELLS if sessions else GRID_STATE_CELLS)

        def line(start, name, used, made, provider, folder, state):
            fields = [grid_cell(name, name_width), grid_cell(used, GRID_USED_CELLS)]
            if created:
                fields.append(grid_cell(made, GRID_CREATED_CELLS))
            fields.append(grid_cell(provider, GRID_PROVIDER_CELLS))
            if folder_width:
                fields.append(grid_cell(folder, folder_width))
            return fit(start + "  ".join([*fields, state]), room)

        index = self.index()
        capacity = max(1, height - 4)
        offset = self.scroll(index, capacity)
        screen.addstr(0, 0, fit(self.title, room), curses.A_BOLD)
        if height > 4:
            screen.addstr(1, 0, line(" " * GRID_BOX_CELLS, "Name", "Last used", "Created", "Provider", "Folder", "State"),
                          curses.A_DIM)
        rows = self.rows()
        for y, key in enumerate(rows[offset:offset + capacity], 2):
            if y >= height - 2:
                break
            fields = sessions.get(key) or (self.names[key], *self.time_cells(key, now), self.chats[key]["provider"],
                                           self.folders[key], self.states[key])
            closed = bool(self.untickable(key))
            box = "   " if closed else "[x]" if key in self.ticked else "[ ]"
            chosen = y - 2 + offset == index
            start = f"{'›' if chosen else ' '} {box} "
            style = curses.A_DIM if closed else curses.A_BOLD if chosen else 0
            text = line(start, *fields)
            screen.addstr(y, 0, text, style)
            if chosen:
                paint_row_hints(screen.addstr, y, room + 1, text, "Space tick", "↵ review")
        if height > 2:
            status = printable(self.count() + (f" · {self.note}" if self.note else ""))
            screen.addstr(height - 2, 0, fit(status, room), curses.A_BOLD)
        keys = next((keys for keys in (GRID_WIDE_KEYS, GRID_KEYS) if room >= len(keys)), GRID_SHORT_KEYS)
        screen.addstr(height - 1, 0, fit(keys, room), curses.A_DIM)
        return range(offset, min(len(rows), offset + capacity))


def restore_grid(days, row, pane):
    """The grid that r opens on a save, on a session, or on Recent transcripts once it is open.

    It holds every row of the save, or every chat listed under Recent transcripts, and ticks the chats under the
    row, or the session itself on the row of one without chats. None when the row has nothing that can be ticked.
    """
    if row["kind"] not in ("save", "session", "transcripts") or not row.get("plan"):
        return None
    found = holding_save(days, row)
    if found:
        title, owner = f"Restore · {found[0]['text']} {found[1]['text']}", found[1]
    else:
        title = f"Restore · {saved.TRANSCRIPTS_TEXT}"
        owner = row if row["kind"] == "transcripts" else next(day for day in days if day["kind"] == "transcripts")
    alone = [row["name"]] if row["kind"] == "session" and not row["chats"] else []
    opens = saved.restorable(row)
    if not opens and row["kind"] != "save" and not alone:
        return None
    data = owner["plan"]["data"]
    survey = survey_sessions(data, pane, False)
    if not opens and not any(saved.can_restore(survey.steps[name]) for name in alone or survey.steps if name in survey.steps):
        return None
    return RestoreGrid(title, owner["plan"], owner["chats"], row["chats"], survey, alone)


def everything_grid(day, save, pane):
    """The grid that a opens on a save, with everything ticked that can be; None for a save with nothing in it.

    LayoutError when the save has gone or changed, the settings are unfit or live tmux cannot be read.
    """
    plan = save["plan"]
    saved.check_selected_save(plan["history_path"], plan["data"])
    survey = survey_sessions(plan["data"], pane, True)
    if survey.failure:
        raise survey.failure
    if not survey.steps:
        return None
    return RestoreGrid(f"Restore all · {day['text']} {save['text']}", plan, save["chats"], save["chats"], survey,
                       list(survey.steps), everything=True)


def saved_row_hints(row):
    if row["kind"] == "save":
        return "r restore", "a all"
    if row["kind"] == "session" and "history_path" in row["plan"]:
        return "r restore", "R layout"
    if row["kind"] == "chat":
        return "r restore", "D destination"
    if row["kind"] in ("session", "transcripts") and row.get("plan"):
        return ("r restore",)
    return ()


def saved_chats_page(screen, autosave, snapshot, chats, refresh_at, sessions, help_page, *, pane=None):
    """The Saved chats page, open until a back key. Returns True when the dashboard is to quit.

    `chats` is the (rows, records) the calling dashboard holds, `snapshot` takes its next pair and
    `refresh_at` is when that is due. `sessions` are the tmux session names it holds.
    `help_page(idle)` opens the page's Help, which calls `idle` while it waits for a key.
    """
    tree = SavedChatsTree()
    sessions = set(sessions)
    message = error = ""
    asking = choosing = layout = existing = grid = None
    earlier = saved.EarlierSaves()
    layout_offset = existing_offset = 0
    if pane is None:
        pane = sys.modules[__name__]

    def refresh():
        nonlocal chats, refresh_at, error
        if time.monotonic() >= refresh_at:
            chats = snapshot()
            failed = autosave.refresh_when_due()
            # The status line below says this for as long as it is true, and after the page's own message.
            if failed != saved.UNKNOWN_VERSION:
                error = failed or error
            earlier.refresh(chats[0])
            refresh_at = time.monotonic() + 2

    def load(reveal):
        tree.load(saved.saves_tree(*chats, sessions, tree.folds.get(("transcripts",), False)), reveal)
        earlier.refresh(chats[0])
        earlier.ask_server()

    def already_there(row):
        """D or R found all it was asked for, as r does on a row whose chats all run. The archive has no save."""
        if row.get("plan"):
            saved.record_restore(row["plan"]["data"])
            earlier.read()

    def place(row):
        try:
            result, opened = destination_dialog(screen, row, snapshot)
        except (saved.LayoutError, OSError, ValueError, subprocess.SubprocessError, RecursionError) as failure:
            if isinstance(failure, saved.AlreadyThere):
                already_there(row)
            return f"Cannot place chat · {failure}", ""
        if opened:
            sessions.add(opened)
            load(False)
        return result, opened

    def look_again():
        nonlocal chats
        chats = snapshot()
        return chats

    def say(text):
        """Draw a line at once: a replace may then close the session this page runs in."""
        rows, columns = screen.getmaxyx()
        if columns > 1 and rows > 1:
            line = fit(text, columns - 1)
            screen.addstr(rows - 1, 0, line + " " * (columns - 1 - cells(line)), curses.A_BOLD)
            screen.refresh()

    def restore(plan, review, renames=None, choice=None, asked=False):
        """Carry out a restore whose every question is answered; the line that says what it did.

        `choice` is the answer about the sessions of the review that are in tmux, and `asked` says that a
        question came after y. ReviewChanged, with nothing opened, when the review no longer holds.
        """
        nonlocal chats
        if review is None:
            try:
                results = saved.restore_chats(plan, renames, look_again)
            except saved.LayoutError as failure:
                return str(failure)
            sessions.update(chat["tmux_session"] for chat, _, opened in results if opened)
            load(False)
            return saved.restore_message(results)
        left = review["offered"] if choice == "leave" else ()

        def told(opened, built):
            return restored_message(opened, built, left)

        if review["names"]:
            say("Restoring…")
        try:
            opened, built = saved.restore_chosen(
                plan, review["names"], review["session_lines"], pane, look_again, renames=renames, if_exists=choice,
                only=set(review["offered"]), summary=lambda *results: say(told(*results)))
        except saved.ReviewChanged:
            raise
        except RESTORE_ALL_FAILURES as failure:
            changed = asked and isinstance(failure, saved.SaveChanged)
            return f"{'Changed since the review · ' if changed else 'Cannot restore: '}{failure}"
        sessions.update(chat["tmux_session"] for chat, _, done in opened if done)
        sessions.update(result.name for result in built if result.outcome == saved.RESTORED)
        if built:
            chats = snapshot()
        load(False)
        return told(opened, built)

    def after_questions(job, choice=None):
        """Restore once the last question is answered; the grid is closed by then, so a change is told on the tree."""
        try:
            return restore(job["plan"], job["review"], job["renames"], choice, asked=True)
        except saved.ReviewChanged as failure:
            return str(failure)

    def ask_about_existing(job):
        """The one question about the sessions to restore that are in tmux."""
        nonlocal existing, existing_offset
        names = job["review"]["offered"]
        existing, existing_offset = dict(job, title=job["review"]["title"], prompt=offered_prompt(names),
                                         lines=job["review"]["lines"], keys="Enter, n or l"), 0

    def still_holds(plan, review):
        """Check the review before anything is asked; "" or why the restore stops. ReviewChanged as restore."""
        try:
            # Another restore changes the review as it runs, so it is named before the review is compared.
            with saved.restore_lock() if review["names"] else nullcontext():
                saved.check_chosen(plan, review["names"], review["session_lines"], pane)
        except saved.ReviewChanged:
            raise
        except RESTORE_ALL_FAILURES as failure:
            return f"Cannot restore: {failure}"
        return ""

    def begin(row, review=None):
        """Plan the chats of a row again, then restore them with the sessions of the review, or ask first about
        the session names that tmux has. ReviewChanged, with nothing asked or opened, when the review no longer holds."""
        nonlocal choosing, message
        plan = saved.restore_row_plan(row, *chats)
        taken = saved.session_names() if saved.openable(plan) else set()
        clashes = saved.clashing_sessions(plan, taken)
        job = dict(plan=plan, review=review, renames=None)
        if review and (clashes or review["offered"]):
            message = still_holds(plan, review)
            if message:
                return
        if clashes:
            names = saved.new_session_names(plan, clashes, taken.union(review["names"] if review else ()))
            choosing = dict(job, clashes=clashes, renames={}, names=names)
        elif review and review["offered"]:
            ask_about_existing(job)
        else:
            message = restore(plan, review)

    refresh()
    load(True)
    screen.clearok(True)
    while True:
        refresh()
        shown = tree.visible()
        index = tree.index(shown)
        height, width = screen.getmaxyx()
        room = max(1, width - 1)
        status_text = error or message
        if not status_text and saved.unknown_version(saved.save_path()):
            status_text = saved.UNKNOWN_VERSION
        elif not status_text:
            status_text = earlier.notice("B opens it")
        status_lines = wrap_detail(status_text, room, min(3, max(1, height - 4)), words=True)
        capacity = max(1, height - 4 - max(0, len(status_lines) - 1))
        offset = tree.scroll(index, capacity, len(shown))
        screen.erase()
        if grid and grid.review:
            grid.review_offset, review_capacity, last, can_confirm = paint_review(screen, grid.review, grid.review_offset)
        elif grid:
            grid.collect()
            on_screen = grid.paint(screen, room, height, time.time()) if width > 1 and height > 1 else range(0)
        elif existing:
            existing_offset, review_capacity, last, can_confirm = paint_review(screen, existing, existing_offset)
        elif layout:
            row, lines, there = layout
            last = max(0, len(lines) - capacity)
            layout_offset = min(last, max(0, layout_offset))
            prompt = existing_prompt(row["name"], there.busy) if there else LAYOUT_PROMPT
            can_confirm = room >= cells(prompt) and height >= 5
            if can_confirm:
                paint_layout_preview(screen, row, lines, layout_offset, capacity, room, prompt)
            elif width > 1 and height > 1:
                screen.addstr(0, 0, fit("Enlarge window · Esc cancel", room), curses.A_BOLD)
        elif width > 1 and height > 1:
            screen.addstr(0, 0, fit("Saved chats", room), curses.A_BOLD)
            top = 2
            if not any(day["kind"] == "day" for day in tree.days) and height > 4:
                screen.addstr(2, 0, fit(SAVED_CHATS_EMPTY, room))
                top = 4
            prompt = ""
            if asking:
                prompt = f"Restore {saved.chat_count(saved.restorable(asking))}? y yes · Esc no"
            if choosing:
                name = choosing["clashes"][len(choosing["renames"])]
                prompt = f"Session {name} exists · w new window · n restore as {choosing['names'][name]} · Esc cancel"
            beside_row = False
            for y, (row, depth, _) in enumerate(shown[offset:offset + capacity], top):
                if y >= height - 2:
                    break
                chosen = y - top + offset == index
                style = curses.A_BOLD if chosen or row["kind"] == "day" else \
                    curses.A_DIM if row.get("state", "open") != "open" else 0
                text = tree.text(row, depth, chosen, room)
                if chosen and prompt and paint_row_prompt(screen, y, text, prompt, room, style):
                    beside_row = True
                else:
                    screen.addstr(y, 0, fit(text, room), style)
                    if chosen:
                        paint_row_hints(screen.addstr, y, width, text, *saved_row_hints(row), prompt=prompt)
            if not beside_row and height > 2:
                status = [prompt] if prompt else status_lines
                for y, line in enumerate(status, height - 1 - len(status)):
                    screen.addstr(y, 0, fit(line, room), curses.A_BOLD)
            hints = (SAVED_CHATS_WIDE_KEYS, SAVED_CHATS_DESTINATION_KEYS, SAVED_CHATS_ARCHIVE_KEYS)
            keys = next((keys for keys in hints if room >= len(keys)), SAVED_CHATS_KEYS)
            screen.addstr(height - 1, 0, fit(keys, room), curses.A_DIM)
        screen.refresh()
        wait = max(1, int((refresh_at - time.monotonic()) * 1000))
        poll = grid.poll_ms() if grid and not grid.review else None
        screen.timeout(min(wait, poll) if poll else wait)
        key = screen.getch()
        if key == curses.KEY_RESIZE:
            screen.clearok(True)
            continue
        if key == -1:
            continue
        error = message = ""
        if key == 3:
            if grid:
                grid.close()
            return True
        if grid and grid.review:
            if key == ord("y") and can_confirm:
                try:
                    begin(dict(plan=grid.plan, chats=grid.review["chats"]), grid.review)
                except saved.ReviewChanged:
                    grid.review, grid.note = None, GRID_CHANGED
                else:
                    grid.close()
                    grid = None
            elif key in (*BACK_KEYS, ord("q")):
                grid.review = None
            elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
                grid.review_offset += -1 if key in (curses.KEY_UP, ord("k")) else 1
            elif key in SAVED_PAGE_KEYS:
                grid.review_offset = page_offset(key, grid.review_offset, review_capacity, last)
            continue
        if grid:
            grid.note = ""
            if key in (*BACK_KEYS, ord("q")):
                grid.close()
                grid, message = None, "Restore cancelled"
            elif key == ord("?"):
                help_page(refresh)
                screen.clearok(True)
            elif key == ord(" "):
                grid.toggle()
            elif key in (ord("a"), ord("s")):
                grid.toggle_all(grid.open_chats() if key == ord("a") else grid.open_sessions())
            elif key in ENTER_KEYS:
                grid.open_review(*chats, pane)
            elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
                grid.select(grid.index() + (-1 if key in (curses.KEY_UP, ord("k")) else 1))
            elif key in LIST_JUMP_KEYS:
                grid.select(list_jump(key, grid.index(), on_screen, len(grid.rows())))
            continue
        if existing:
            # Enter, n or l answers for all of them, and y does nothing.
            choice = {**dict.fromkeys(ENTER_KEYS, "replace"), ord("n"): "rename", ord("l"): "leave"}.get(key)
            if can_confirm and choice:
                job, existing = existing, None
                message = after_questions(job, choice)
            elif key in (*BACK_KEYS, ord("q")):
                existing, message = None, "Restore cancelled"
            elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
                existing_offset += -1 if key in (curses.KEY_UP, ord("k")) else 1
            elif key in SAVED_PAGE_KEYS:
                existing_offset = page_offset(key, existing_offset, review_capacity, last)
            continue
        if layout:
            # A session in tmux is replaced on Enter, unless it is busy, or the saved one takes a new name on n.
            choice = None if not there else "rename" if key == ord("n") else \
                "replace" if key in ENTER_KEYS and not there.busy else None
            if can_confirm and (choice or key == ord("y") and not there):
                layout = None
                answered = dict(if_exists=choice, announce=lambda built: say(built.summary)) if choice else {}
                try:
                    done = saved.session_layout(row, pane, dry_run=False, **answered)
                except saved.LayoutError as failure:
                    message = str(failure)
                    earlier.read()
                else:
                    sessions.add(done.name)
                    message = done.summary + (f" · {done.problem}" if done.problem else "")
                    load(False)
            elif key in (*BACK_KEYS, ord("q")):
                layout, message = None, "Restore cancelled"
            elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
                layout_offset += -1 if key in (curses.KEY_UP, ord("k")) else 1
            elif key in SAVED_PAGE_KEYS:
                layout_offset = page_offset(key, layout_offset, capacity, last)
            continue
        if choosing:
            name = choosing["clashes"][len(choosing["renames"])]
            if key == 27:
                choosing, message = None, "Restore cancelled"
            elif key in (ord("w"), ord("n")):
                choosing["renames"][name] = choosing["names"][name] if key == ord("n") else name
                if len(choosing["renames"]) == len(choosing["clashes"]):
                    renames = {old: new for old, new in choosing["renames"].items() if new != old}
                    job, choosing = dict(choosing, renames=renames), None
                    if job["review"] and job["review"]["offered"]:
                        ask_about_existing(job)
                    else:
                        message = after_questions(job)
            continue
        if asking:
            row, asking = asking, None
            if key == ord("y"):
                begin(row)
            continue
        row, _, parent = shown[index] if shown else (None, 0, None)
        if key in (*BACK_KEYS, ord("q")):
            return False
        if key == ord("?"):
            help_page(refresh)
            screen.clearok(True)
        elif key == ord("S"):
            chats = snapshot()
            message = autosave.manual_save(*chats)
            load(True)
        elif key == ord("B"):
            earlier.read()
            path = earlier.next_path(row["plan"]["history_path"] if row and row["kind"] == "save" else None)
            if path and not tree.reveal(path):
                # The save entered the history after the tree was built.
                load(False)
                tree.reveal(path)
            if not path:
                message = "No save from before a restart"
        elif key == ord("A"):
            if archive_page(screen, chats, refresh, help_page, place):
                return True
            screen.clearok(True)
        elif key == ord("D"):
            if not row or row["kind"] != "chat":
                message = "Select one chat to choose its destination"
            else:
                message, _ = place(row)
                if message is None:
                    return True
        elif key == ord("a"):
            found = holding_save(tree.days, row)
            if not found:
                message = RESTORE_ALL_SELECT
            else:
                try:
                    grid = everything_grid(*found, pane)
                except RESTORE_ALL_FAILURES as failure:
                    message = f"Cannot restore: {failure}"
                else:
                    message = "" if grid else "No saved sessions"
        elif key == ord("R"):
            if not row or row["kind"] != "session":
                message = "Select a saved tmux session to restore its layout"
            else:
                try:
                    # A session of that name in tmux is no refusal: the review then asks what to do about it.
                    found = saved.session_layout(row, pane, dry_run=True, if_exists="rename")
                except saved.LayoutError as failure:
                    message = str(failure)
                    if isinstance(failure, saved.AlreadyThere):
                        already_there(row)
                else:
                    layout = row, list(saved.layout_preview(found.windows)), found.existing
                    layout_offset = 0
        elif key == ord("r") or (row and row.get("kind") == "chat" and key in (curses.KEY_ENTER, 10, 13)):
            # One chat leaves nothing to choose; a save, a session or Recent transcripts opens the grid.
            if row and row["kind"] == "chat" and saved.restorable(row):
                asking = row
            else:
                grid = restore_grid(tree.days, row, pane) if row else None
            if not asking and not grid:
                message = saved.nothing_to_open_message(row) if row else "Nothing to restore here"
                if row:
                    saved.found_running(row)
                    earlier.read()
        elif not row:
            continue
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            tree.position = index + (-1 if key in (curses.KEY_UP, ord("k")) else 1)
            tree.selected = None
        elif key in LIST_JUMP_KEYS:
            on_screen = range(offset, min(len(shown), offset + capacity))
            tree.position = list_jump(key, index, on_screen, len(shown))
            tree.selected = None
        elif key in (curses.KEY_RIGHT, ord("l"), curses.KEY_ENTER, 10, 13):
            if row.get("lazy") and not tree.is_open(row):
                tree.folds[row["key"]] = True
                tree.selected = row["key"]
                load(False)
            elif row.get("rows") and not tree.is_open(row):
                tree.folds[row["key"]] = True
            elif row.get("rows") and key in (curses.KEY_RIGHT, ord("l")):
                tree.selected = row["rows"][0]["key"]
        elif key in (curses.KEY_LEFT, ord("h")):
            if tree.is_open(row):
                tree.folds[row["key"]] = False
                if row.get("lazy"):
                    tree.selected = row["key"]
                    load(False)
            elif parent:
                tree.selected = parent["key"]


def session_chats(rows, records):
    chats = defaultdict(list)
    for row in rows:
        pane = row.get("tmux")
        if pane:
            chats[pane["session"]].append((row, records.get(row["key"], {})))
    return chats


def tmux_session_age(value, now):
    try:
        seconds = int(value)
        if seconds > 0:
            return list_age(datetime.fromtimestamp(seconds, timezone.utc).isoformat(), now)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return ""


def session_caption(item, protected, width, now):
    title = f"─ {item['name']} · {item.get('window', '')}"
    suffix = " · here" if protected else ""
    last_attached = tmux_session_age(item.get("last_attached"), now)
    if last_attached:
        suffix += f" · last attached {last_attached} ago"
        if width - len(suffix) > 3:
            title = fit(title, width - len(suffix))
    return (title + suffix + " ").ljust(width, "─")


def session_row(item, chats, now):
    name = item["name"]
    if not chats:
        command = item.get("command", "")
        source = "" if re.fullmatch(r"[0-9.]+", command) else command
        return dict(key=name, name=name, status=None), {}, source, tmux_session_age(item.get("activity"), now)
    states = {row["status"] for row, _ in chats}
    status = next((key for key in STATES if key in states), "unknown")
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    _, record = max(chats, key=lambda chat: (
        chat[0]["tmux"].get("pane") == item.get("pane"),
        activity_time(chat[1].get("last_activity")) or oldest,
    ))
    return dict(key=name, name=name, status=status), record, record.get("source") or "", list_age(
        record.get("last_activity"), now)


def paint_session_rows(line, items, selected, chats, palette, width, stride, now, prompt=""):
    rows, records, sources, ages = [], {}, {}, {}
    for i, (_, item) in enumerate(items):
        row, record, sources[i], ages[i] = session_row(item, chats.get(item["name"], ()), now)
        rows.append(row)
        records[row["key"]] = record

    name_x = 11 if width >= 40 else 4
    attachment_x = width - len("detached") - 1
    narrow = width < 26
    if not narrow:
        end = attachment_x - 1
        label_width = max((len(STATES.get(row["status"], UNKNOWN)[0]) for row in rows), default=0)
        status_x = min(name_x + 28, end - label_width)
        age_room = min(8, max(0, status_x - name_x - 2 - 8)) if any(ages.values()) else 0
        name_room = status_x - name_x - age_room - 2
        figures, models, columns = agent_row_fields(
            range(len(rows)), rows, records, lambda i: name_x, width, {}, lambda i: end,
            lambda i, label: (status_x, age_room, name_room),
            lambda i: session_usage(records[rows[i]["key"]]), ages, uniform=True)
        if width >= ROW_HINT_WIDTH:
            # Keep the figures right-aligned against attachment, with one column for all rows.
            status_end = max((x for x, _ in columns.values()), default=status_x) + label_width
            figure_width = max((cells(text) + 1 for _, text in figures.values()), default=0)
            attachment_x = min(attachment_x, status_end + 2 + figure_width)
            figures = {i: (attachment_x - 1 - cells(text), text) for i, (_, text) in figures.items()}

    bold, dim = curses.A_BOLD, curses.A_DIM
    for i, (sid, item) in enumerate(items):
        y = 1 + i * stride
        row = rows[i]
        status = row["status"]
        label, symbol, color = STATES.get(status, UNKNOWN) if status else ("", "·", curses.COLOR_WHITE)
        ink = palette.get(color, 0)
        attachment = "detached" if item["attached"] == "0" else "attached"
        line(y, 0, "›" if sid == selected else "", bold)
        line(y, 2, symbol, ink)
        if narrow:
            x = 0 if stride == 2 else max(name_x + 2, width - 18)
            room = width - name_x if stride == 2 else x - 1 - name_x
            line(y, name_x, fit(row["name"], max(1, room)), ink | (bold if sid == selected else 0))
            line(y + stride - 1, x, label, ink)
            line(y + stride - 1, x + 9, attachment, attachment_ink(item, palette))
            continue
        if name_x == 11:
            line(y, 4, fit(PROVIDERS.get(sources[i], sources[i]), 6), dim)
        line(y, name_x, name_layout(printable(row["name"]), name_room), ink | (bold if sid == selected else 0))
        label_x, age_x = columns.get(i, (status_x, status_x - age_room))
        if age_room == 8 and ages[i]:
            line(y, age_x + 6 - len(ages[i]), ages[i], dim)
        if i in models:
            line(y, *models[i], dim)
        line(y, label_x, label, ink)
        if i in figures:
            line(y, *figures[i], dim)
        line(y, attachment_x, attachment, attachment_ink(item, palette))
        if sid == selected:
            paint_row_hints(line, y, width, attachment, "↵ jump", "x close", x=attachment_x, prompt=prompt)


def manage_sessions(screen, palette, cctop=True, preselect=None, *, list_views=None, settings=Settings()):
    caller = os.environ.get("TMUX_PANE")
    previous = {}
    geometry = None
    selected = pending = None
    notice = ""
    count = 0
    refresh_activity = 0
    preselect_pending = preselect is not None
    while True:
        if time.monotonic() >= refresh_activity:
            held.refresh()
            rows, records, _ = session_snapshot(cctop)
            chats = session_chats(rows, records)
            refresh_activity = time.monotonic() + 2
        sessions, protected = tmux_sessions()
        ids = list(sessions)
        if selected not in sessions:
            if preselect_pending:
                preselect_pending = False
                selected = next((sid for sid, item in sessions.items()
                                  if item["name"] == preselect), None)
            if selected not in sessions:
                selected = ids[0] if ids else None
        index = ids.index(selected) if selected else 0
        height, width = screen.getmaxyx()
        screen.erase()

        capture = None

        def line(y, x, value, style=0):
            room = width - x - int(y == height - 1)
            if 0 <= y < height and room > 0:
                value = fit(value, room)
                if capture is None or not capture.holds(y, x, value, style):
                    screen.addstr(y, x, value, style)

        bold, dim = curses.A_BOLD, curses.A_DIM
        cyan = palette.get(curses.COLOR_CYAN, 0)
        line(0, 0, f"SESSIONS {len(ids)}", bold | cyan)
        stride = 2 if width < 26 and height >= 4 else 1
        capacity = min(len(ids), max(1, (height // 2 if height >= 8 else height - 2) // stride))
        start = max(0, index - capacity + 1)
        now = datetime.now(timezone.utc)
        visible = [(sid, sessions[sid]) for sid in ids[start:start + capacity]]
        kill_prompt = f"Kill {pending[1]}? y/n" if pending else ""
        shown_ids = [sid for sid, _ in visible]
        if pending and pending[0] in shown_ids:
            capture = RowCapture(1 + shown_ids.index(pending[0]) * stride)
        paint_session_rows(line, visible, selected, chats, palette, width, stride, now, kill_prompt)
        prompt_placed = capture is not None and capture.paint(screen, kill_prompt, max(1, width - 1), bold)
        capture = None
        if not selected:
            line(1, 0, "No tmux sessions", dim)
        elif height >= 8:
            item = sessions[selected]
            y = capacity * stride + 1
            line(y, 0, session_caption(item, selected in protected, width, now), dim)
        if kill_prompt and not prompt_placed:
            prompt = kill_prompt
        else:
            keys = fullest_footer(width - 9, hint_line("Esc back", "↑↓ move", "↵ jump", "x close", "q quit")
                                  if selected else "Esc back  q quit", "Esc back  x close ↵ jump q")
            prompt = "? Help  " + (notice or keys)
        line(height - 1, 0, prompt)
        layout = (height, width, capacity)
        if geometry != layout:
            screen.clearok(True)
            previous = {}
            geometry = layout
        screen.refresh()
        if selected and height >= 8:
            top = capacity * stride + 2
            previous = paint_window(sessions[selected]["windows"].values(), caller, top, height - top - 1, width, previous)
        screen.timeout(1000)
        key = screen.getch()
        if key in (-1, curses.KEY_RESIZE):
            continue
        if pending:
            sid, name = pending
            pending = None
            if key == ord("y") and sid not in protected and sessions.get(sid, {}).get("name") == name:
                result = subprocess.run(["tmux", "kill-session", "-t", sid], capture_output=True, text=True)
                notice = result.stderr.strip() if result.returncode else f"Closed {name}"
            continue
        if count_digit(count, key) is not None:
            count = count_digit(count, key)
            notice = str(count)
            continue
        repeat, count = max(1, count), 0
        notice = ""
        if key in (ord("q"), 3):
            return "quit"
        if key in BACK_KEYS:
            return
        if key == ord("?"):
            show_help(screen, "sessions", list_views=list_views)
            screen.clearok(True)
            previous = {}
        elif selected and key == ord("x"):
            if selected in protected:
                notice = "Dashboard session is protected"
            else:
                pending = selected, sessions[selected]["name"]
        elif selected and key in (curses.KEY_ENTER, 10, 13):
            if caller:
                notice = popup_jump(settings, selected)
                if notice is None:
                    result = subprocess.run(["tmux", "switch-client", "-t", selected], capture_output=True, text=True)
                    notice = result.stderr.strip()
            else:
                notice = attach_here(["tmux"], selected)
                geometry = None
        elif selected and key in (ord("j"), curses.KEY_DOWN, ord("k"), curses.KEY_UP):
            step = repeat if key in (ord("j"), curses.KEY_DOWN) else -repeat
            selected = ids[max(0, min(index + step, len(ids) - 1))]


AGENTS_PER_WINDOW = 6


def agent_window_hint(prefix, multiple, room):
    key = {"C-M-a": "Ctrl+Alt+A", "C-b": "Ctrl+B"}.get(prefix, prefix or "prefix")
    label = key + " (Hyper+A if mapped)" if prefix == "C-M-a" else key
    actions = "n next · p previous · w choose" if multiple else "w choose window · l last window"
    compact = "n/p next/prev · w list" if multiple else "w list · l last"
    for text in (f"{label} then {actions}", f"{key} then {compact}"):
        if len(text) <= room:
            return text
    return f"{key} " + ("n/p · w" if multiple else "w")


def choose_agents(screen, rows):
    caller = os.environ.get("TMUX_PANE")
    location = (output("tmux", "display-message", "-pt", caller, "#{prefix} #{session_name}").strip()
                if caller else "")
    prefix, _, session = location.partition(" ")
    selected = set(range(len(rows)))
    cursor = first = 0
    screen.timeout(-1)
    while True:
        height, width = screen.getmaxyx()
        room = max(1, width - 1)
        show_keys = height >= 7 and bool(session)
        capacity = max(1, height - 3 - int(show_keys))
        first = max(0, min(first, cursor, len(rows) - capacity), cursor - capacity + 1)
        screen.erase()
        if width > 1 and height >= 4:
            title = f"Open agents  {len(selected)}/{len(rows)} selected"
            sessions = {(rows[i]["tmux"]["socket"], rows[i]["tmux"]["session"]) for i in selected}
            if sessions:
                windows = 1 + (len(sessions) - 1) // AGENTS_PER_WINDOW
                tiles = "tile" if len(sessions) == 1 else "tiles"
                title += f" · {len(sessions)} {tiles} · {windows} window" + ("s" if windows > 1 else "")
            title += " · " + (session or ("current session" if caller else "new tmux session"))
            screen.addstr(0, 0, fit(title, room), curses.A_BOLD)
            for i, row in enumerate(rows[first:first + capacity], first):
                pane = row["tmux"]
                provider = PROVIDERS.get(pane.get("source"), "")
                mark = "[x]" if i in selected else "[ ]"
                label = f"{mark} {provider:<8} {row['name']}"
                if row["name"] != pane["session"]:
                    label += " · " + pane["session"]
                screen.addstr(1 + i - first, 0, fit(label, room), curses.A_REVERSE if i == cursor else 0)
            toggle = "clear" if len(selected) == len(rows) else "all"
            screen.addstr(height - 2, 0, fit(f"Space:toggle  a:{toggle}  ↑↓:move", room), curses.A_DIM)
            action = "Enter:open" if selected else "Select agents"
            if show_keys:
                hint = agent_window_hint(prefix, len(sessions) > AGENTS_PER_WINDOW, room)
                screen.addstr(height - 3, 0, fit(hint, room), curses.A_DIM)
            short = "Enter" if selected else "Select"
            keys = fullest_footer(room, f"{action}  Esc b q:cancel", f"{short}  Esc b q:cancel", f"{action}  Esc b q",
                                  "Enter Esc b q" if selected else "Esc b q", "Enter" if selected else "Esc")
            screen.addstr(height - 1, 0, fit(keys, room), curses.A_BOLD)
        elif width > 1:
            keys = fullest_footer(room, "Resize or Esc b q", "Resize Esc b q", "Esc b q", "Esc")
            screen.addstr(0, 0, fit(keys, room))
        screen.refresh()
        key = screen.getch()
        if key in (27, ord("q"), ord("b")):
            return []
        if height < 4 or width < 2:
            continue
        if key in (curses.KEY_ENTER, 10, 13) and selected:
            return [rows[i] for i in sorted(selected)]
        if key == ord(" "):
            selected ^= {cursor}
        elif key == ord("a"):
            selected = set() if len(selected) == len(rows) else set(range(len(rows)))
        elif key in (ord("j"), curses.KEY_DOWN):
            cursor = min(len(rows) - 1, cursor + 1)
        elif key in (ord("k"), curses.KEY_UP):
            cursor = max(0, cursor - 1)
        elif key in LIST_JUMP_KEYS:
            cursor = list_jump(key, cursor, range(first, min(first + capacity, len(rows))), len(rows))


def open_agent_group(screen, agents, snapshot):
    rows = [row for row in agents if row.get("tmux")]
    if not rows:
        return "No live tmux agents"
    chosen = choose_agents(screen, rows)
    if not chosen:
        return ""
    current = {row["key"]: row["tmux"] for row in snapshot()[0]["agents"] if row.get("tmux")}
    sessions = {}
    for row in chosen:
        pane = current.get(row["key"])
        if not pane or any(pane[k] != row["tmux"][k] for k in ("socket", "pane", "session")):
            return "Agent list changed. Press N to review again"
        # Clients of a session share its active window and pane.
        sessions.setdefault((pane["socket"], pane["session"]), pane)
    return tile_agent_sessions(screen, list(sessions.values()))


def tile_agent_sessions(screen, panes):
    caller = os.environ.get("TMUX_PANE")
    tmux = own_tmux() if caller else ["tmux", "-S", panes[0]["socket"]]
    if caller:
        tty = caller_client(tmux, caller) if tmux else None
        if not tty:
            return "Attach to the dashboard to open agents"
    windows = []
    host = None
    count = 1 + (len(panes) - 1) // AGENTS_PER_WINDOW

    def run(*args):
        return subprocess.run([*tmux, *args], capture_output=True, text=True, check=True).stdout.strip()

    try:
        if caller:
            host, prefix, session = run("display-message", "-pt", caller,
                                        "#{session_id} #{prefix} #{session_name}").split(" ", 2)
            if any(p["session"] == session for p in panes):
                return f"Already in {session}. Deselect its agents to avoid nesting it inside itself"
            # Append beyond the highest index so gaps never scatter a group across existing windows.
            indices = run("list-windows", "-t", host, "-F", "#{window_index}")
            start = max(map(int, indices.splitlines())) + 1
        for i, pane in enumerate(panes):
            client = pane_attach(["tmux", "-S", pane["socket"]], pane["pane"])
            if i % AGENTS_PER_WINDOW == 0:
                title = f"Agents {len(windows) + 1}/{count}"
                if not host:
                    height, width = screen.getmaxyx()
                    names = set(run("list-sessions", "-F", "#{session_name}").splitlines())
                    name = "ch-agents"
                    if name in names:
                        name = saved.numbered_name({"tmux_session": name}, names, {})
                    host, target = run("new-session", "-dP", "-F", "#{session_id} #{window_id}",
                                       "-s", name, "-n", title, "-x", str(width), "-y", str(height), *client).split()
                else:
                    destination = f"{host}:{start + len(windows)}" if caller else host + ":"
                    target = run("new-window", "-dP", "-F", "#{window_id}", "-t", destination, "-n", title, *client)
                windows.append(target)
            else:
                run("split-window", "-d", "-t", target, *client)
                run("select-layout", "-t", target, "tiled")
        run("select-window", "-t", f"{host}:{windows[0]}")
        if caller:
            hint = agent_window_hint(prefix, count > 1, screen.getmaxyx()[1] - 1)
            output(*tmux, "display-message", "-c", tty, "-d", "5000", "-l", hint)
            return ""
        error = attach_here(tmux, host)
    except (OSError, subprocess.CalledProcessError, ValueError):
        error = "Could not open agent windows. Check pane sizes and try again"
    if error and caller:
        for window in reversed(windows):
            output(*tmux, "kill-window", "-t", window)
    elif error and host:
        output(*tmux, "kill-session", "-t", host)
    return error


def split_session(row, screen, *, jump_if_shared=False):
    pane = row.get("tmux")
    if not pane:
        return "No live tmux pane for this session"
    tmux = ["tmux", "-S", pane["socket"]]
    caller = os.environ.get("TMUX_PANE")
    host = None
    height, width = screen.getmaxyx()
    if caller:
        location = "#{session_id} #{window_id}"
        origin = output(*tmux, "display-message", "-pt", caller, location).split()
        target = output(*tmux, "display-message", "-pt", pane["pane"], location).split()
        if len(origin) != 2 or len(target) != 2:
            return "Tmux pane is no longer available"
        if origin[0] == target[0] or origin[1] == target[1]:
            if jump_if_shared:
                return focus_session(row, Settings(tmux_jump="switch"))
            return "Already in this session; Enter jumps"
    else:
        # A plain Ghostty shell needs an outer tmux session to hold both panes.
        created = subprocess.run(tmux + ["new-session", "-dP", "-F", "#{session_id} #{pane_id}",
                                 "-x", str(width), "-y", str(height), sys.executable,
                                 "-m", "cat_herdr", "--dash"], capture_output=True, text=True)
        if created.returncode:
            return "Could not create a dashboard session"
        host, caller = created.stdout.split()
    direction = "-h" if width >= 2 * height else "-v"
    split = subprocess.run(tmux + ["split-window", direction, "-t", caller, *pane_attach(tmux, pane["pane"])],
                           capture_output=True, text=True)
    if split.returncode:
        if host:
            subprocess.run(tmux + ["kill-session", "-t", host], capture_output=True)
        return split.stderr.strip() or "Could not split pane"
    return attach_here(tmux, host) if host else "Opened session in split"


SHELLS = frozenset(("sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"))
SHELL_OPTIONS = frozenset(("-l", "-i", "-il", "-li", "--login", "--interactive"))
NUMBERED_PANE_FIELDS = ("pane_id", "session_id", "window_id", "pane_top", "pane_left", "pane_tty", "pane_pid",
                        "pane_dead", "pane_in_mode", "pane_synchronized", "pane_input_off")


def read_numbered_panes(socket):
    """(a dict for each pane of each session, {terminal: session id} of its clients), or None when tmux fails.

    A window linked into several sessions gives its panes once for each of them.
    """
    listed = saved.tmux_listing("-S", socket, "list-panes", "-a", "-F",
                                "\t".join("#{" + field + "}" for field in NUMBERED_PANE_FIELDS))
    fence = secrets.token_hex(8)
    attached = saved.tmux_listing("-S", socket, "list-clients", "-F",
                                  "\t".join([fence, "#{client_tty}", "#{session_id}", fence]))
    if listed is None or attached is None:
        return None
    rows = [line.split("\t") for line in listed.splitlines()]
    if any(len(row) != len(NUMBERED_PANE_FIELDS) for row in rows):
        return None
    return [dict(zip(NUMBERED_PANE_FIELDS, row)) for row in rows], saved.parse_clients(attached, fence)


def front_of_pane(pid):
    """(program, whether it is the pane's own shell with no script or command) for the pane tmux started pid in.

    The program is that of the process leading the terminal's foreground group, "" when ps does not tell.
    """
    processes = {row[0]: row for row in process_rows(output("ps", "-axo", PS_COLUMNS))}
    if pid not in processes:
        return "", False
    leader = processes.get(processes[pid][2])
    if leader is None or leader[1] != leader[0]:
        return "", False
    path, words = leader[4], (leader[6] or "").split()
    program = "claude" if "/claude/versions/" in path else Path(path).name.lstrip("-")
    # ps names a process whose arguments it cannot read in brackets, which must not pass for a shell without any.
    plain = bool(words) and Path(words[0]).name.lstrip("-") == program and SHELL_OPTIONS.issuperset(words[1:])
    return program, leader[0] == pid and program in SHELLS and plain


def open_in_numbered_pane(row, number, name):
    """Show a chat in pane `number` of the dashboard's window, and return the message.

    Panes count from 1 in reading order, top edge then left edge, whatever order tmux made them in.

    A nested client there is switched to the chat. An idle shell has the attach typed at its prompt, which
    keeps the shell for after a detach. Any other pane is left alone. The pane that took the chat gets the focus.
    """
    chat = row.get("tmux")
    if not chat:
        return "No live tmux pane for this session"
    caller = os.environ.get("TMUX_PANE")
    if not caller:
        return "Run Cat Herdr in a tmux pane to open a chat in a numbered pane"
    tmux = ["tmux", "-S", chat["socket"]]
    reading = read_numbered_panes(chat["socket"])
    own = [pane for pane in reading[0] if pane["pane_id"] == caller] if reading else ()
    if not own:
        return "Could not read the tmux panes"
    panes, clients = reading
    try:
        beside = sorted((pane for pane in panes if pane["window_id"] == own[0]["window_id"]),
                        key=lambda pane: (int(pane["pane_top"]), int(pane["pane_left"])))
    except ValueError:
        return "Could not read the tmux panes"
    window = dict(enumerate(beside, 1))
    pane = window.get(number)
    if pane is None:
        return f"No pane {number} in this window"
    if pane["pane_id"] == caller:
        return f"Pane {number} is Cat Herdr's own"
    places = [place for place in panes if place["pane_id"] == chat["pane"]]
    if not places:
        return "Tmux pane is no longer available"
    sessions = {place["session_id"] for place in places}
    if places[0]["window_id"] == own[0]["window_id"] or not sessions.isdisjoint(place["session_id"] for place in own):
        return "Already in this session; Enter jumps"
    if pane["pane_tty"] in clients:
        command = ["switch-client", "-c", pane["pane_tty"], "-t", chat["pane"]]
    else:
        program, plain_shell = front_of_pane(pane["pane_pid"])
        if program and program not in SHELLS:
            return f"Pane {number} is running {printable(program)}; nothing changed"
        off = ("pane_dead", "pane_in_mode", "pane_synchronized", "pane_input_off")
        if not plain_shell or any(pane[flag] != "0" for flag in off):
            return f"Pane {number} is not at an idle prompt; nothing changed"
        send = ["send-keys", "-t", pane["pane_id"]]
        command = [*send, "C-c", ";", *send, "-l", shlex.join(nested_attach(tmux, chat["pane"])), ";", *send, "Enter"]
    if subprocess.run([*tmux, *command], capture_output=True).returncode:
        return f"Could not open the chat in pane {number}"
    subprocess.run([*tmux, "select-pane", "-t", pane["pane_id"]], capture_output=True)
    mirrors = [index for index, other in window.items()
               if index != number and clients.get(other["pane_tty"]) in sessions]
    also = f"; pane {min(mirrors)} shows that session too" if mirrors else ""
    return f"Opened {printable(name)} in pane {number}{also}"


def numbered_pane_hint(row, hints_end, right_edge):
    """(column, text) of the #n hint with two blank columns either side, or None without room, a chat pane or tmux."""
    hint = "#n:pane #"
    if row.get("tmux") and os.environ.get("TMUX_PANE") and hints_end + 2 + len(hint) + 2 <= right_edge:
        return hints_end + 2, hint
    return None


def activity_time(timestamp):
    if not isinstance(timestamp, str):
        return None
    try:
        then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return then if then.tzinfo is not None else None


def elapsed_seconds(timestamp, now):
    then = activity_time(timestamp)
    if then is not None:
        return max(0, int((now - then).total_seconds()))
    return None


def list_age(timestamp, now):
    seconds = elapsed_seconds(timestamp, now)
    if seconds is None:
        return ""
    hours, minutes = divmod(seconds // 60, 60)
    days, hours = divmod(hours, 24)
    if days >= 1000:
        return "1000d+"
    if days:
        label = f"{days}d{hours}h"
        return label if len(label) <= 6 else f"{days}d"
    if hours:
        return f"{hours}h{minutes}m"
    return f"{minutes}m" if minutes else "<1m"


def age(timestamp):
    seconds = elapsed_seconds(timestamp, datetime.now(timezone.utc))
    if seconds is None:
        return ""
    for unit, divisor in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= divisor:
            return f"{seconds // divisor}{unit} ago"
    return "just now"


def activity_line(row, record):
    if row["status"].startswith(("waiting", "needs")) and record.get("notification_message"):
        return record["notification_message"]
    return record.get("last_tool_detail") or record.get("last_tool") or record.get("last_prompt") or ""


def printable(text):
    text = str(text)
    return text if text.isprintable() else "".join(c if c.isprintable() else " " for c in text)


@lru_cache(maxsize=4096)
def cell_width(char):
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def prefix_length(text, width):
    used = 0
    for i, char in enumerate(text):
        used += cell_width(char)
        if used > width:
            return i
    return len(text)


def fit(text, width):
    text = printable(text)
    if prefix_length(text, width) == len(text):
        return text
    return text[:prefix_length(text, width - 1)] + "…"


ROW_HINT_WIDTH = 120
ROW_PROMPT_MIN_TEXT = 8


def paint_trailing_fields(put, y, width, text_end, edge, figure, segments):
    """Keep narrow rows right-aligned. On wide rows place the hints after all the data."""
    if figure:
        start, text = figure
        segments = [(text, curses.A_DIM)]
        span = cells(text)
    else:
        span = model_span(segments)
        start = edge - span
    if width >= ROW_HINT_WIDTH:
        start = min(start, text_end + 2)
        text_end = max(text_end, start + span)
    else:
        edge = start
    for text, style in segments:
        put(y, start, text, style)
        start += cells(text) + 2
    return text_end, edge


def paint_row_hints(put, y, width, text, *hints, x=0, edge=None, prompt=""):
    """Add whole actions after the last field. Return their end only if all fit."""
    if width < ROW_HINT_WIDTH or prompt:
        return
    end = x + cells(printable(text).rstrip())
    limit = width - 1 if edge is None else edge
    for hint in hints:
        if not hint:
            continue
        start = end + 2
        end = start + cells(hint)
        if end > limit:
            return
        put(y, start, hint, curses.A_DIM)
    return end


def paint_row_prompt(screen, y, text, prompt, room, style=0, prompt_style=curses.A_BOLD):
    """Draw `prompt` flush with column `room` of line `y`, after `text` cut to what is left.

    Returns False, with nothing drawn, when fewer than ROW_PROMPT_MIN_TEXT cells would be left for the text.
    """
    prompt = printable(prompt)
    left = room - sum(cell_width(char) for char in prompt) - 1
    if left < ROW_PROMPT_MIN_TEXT:
        return False
    screen.addstr(y, 0, fit(text, left), style)
    screen.addstr(y, left + 1, prompt, prompt_style)
    return True


OPEN_PROMPT = "Open in tmux? y/n"


class RowCapture:
    """Holds what one row would draw, so a pending prompt can take the row's right edge."""

    def __init__(self, y):
        self.y = y
        self.pieces = []

    def holds(self, y, x, text, style):
        if y != self.y:
            return False
        self.pieces.append((x, text, style))
        return True

    def paint(self, screen, prompt, room, style=0):
        cells = {}
        for x, text, _ in self.pieces:
            for char in text:
                cells[x] = char
                for extra in range(1, cell_width(char)):
                    cells[x + extra] = ""
                x += cell_width(char)
        text = "".join(cells.get(x, " ") for x in range(max(cells, default=-1) + 1)).rstrip()
        if paint_row_prompt(screen, self.y, text, prompt, room, style):
            return True
        for x, text, piece_style in self.pieces:
            screen.addstr(self.y, x, text, piece_style)
        return False


def subscription_header(usage, width, palette, *, now=None):
    now = time.time() if now is None else now

    def window_for(windows, minutes):
        candidates = (item for item in windows if item.minutes == minutes)
        item = min(candidates, key=lambda item: item.bucket.lower() not in ("", "codex"), default=None)
        return item if item is not None and not item.expired(now) else None

    providers = [(name, printable(provider.status), window_for(provider.windows, CLAUDE_WINDOWS["five_hour"]),
                  window_for(provider.windows, CLAUDE_WINDOWS["seven_day"]))
                 for name, provider in (("Claude", usage.claude), ("Codex", usage.codex))]

    def percentage(item):
        colour = curses.COLOR_RED if item.percent >= 90 else "orange" if item.percent >= 70 else curses.COLOR_BLUE
        return f"{item.percent:g}%", palette.get(colour, 0)

    def span(seconds):
        minutes = max(0, int(seconds // 60))
        days, hours = divmod(minutes // 60, 24)
        if days:
            return f"{days}d {hours}h"
        return f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"

    def provider_spans(provider, compact, week_left=True):
        name, status, session, week = provider
        readings = [item for item in (session, week) if item is not None]
        if not readings:
            label = status if name.lower() in status.lower() else f"{name} {status or '—'}"
            return [(label, 0)]
        spans = [(name, 0)]

        def left(item):
            if item.reset is not None:
                remaining = span(item.reset - now)
                spans.append((f" {remaining}" if compact else f" · {remaining} left", 0))

        if session is not None:
            spans.extend([(" " if compact else " session ", 0), percentage(session)])
            left(session)
        if week is not None:
            label = " wk " if compact else " · week " if session is not None else " week "
            spans.extend([(label, 0), percentage(week)])
            if week_left:
                left(week)
        oldest = min(readings, key=lambda item: item.observed)
        age = now - oldest.observed
        if age >= 90:
            spans.extend([(" " if compact else " · ", 0),
                          (f"{span(age)} ago", curses.A_DIM if oldest.stale(now) else 0)])
        return spans

    def fits(spans):
        return sum(cell_width(char) for text, _ in spans for char in text) <= width

    gap = [("    ", 0)]
    for compact, week_left in ((False, True), (False, False), (True, True), (True, False)):
        line = provider_spans(providers[0], compact, week_left) + gap + provider_spans(providers[1], compact, week_left)
        if fits(line):
            return line
    most_used = max(range(len(providers)), key=lambda i: max(
        (item.percent for item in providers[i][2:] if item is not None), default=-1))
    for week_left in (True, False):
        line = provider_spans(providers[most_used], True, week_left)
        if fits(line):
            return line
    return [("U details"[:width], 0)]


def paint_header_spans(put, spans):
    x = 0
    for text, style in spans:
        put(0, x, text, style)
        x += sum(map(cell_width, text))


def paint_subscription_header(put, usage, width, palette):
    paint_header_spans(put, subscription_header(usage, width, palette))


def status_column(rows, name_x, width, age_room=0, *, name_field="name"):
    if width < 17:
        return None
    # Wide panes leave room for the selected row's hints; narrow ones keep it for a run's figures.
    anchor = min(name_x + max(28, min(36, width - 44)), width - 8)
    longest_name = longest_label = 0
    for row in rows:
        label = STATES.get(row["status"], UNKNOWN)[0]
        longest_label = max(longest_label, sum(map(cell_width, label)))
        name = list_name(row, name_field)
        longest_name = max(longest_name, sum(map(cell_width, printable(name))))
    return min(max(anchor, name_x + longest_name + 2 + age_room), width - longest_label - 1)


def name_layout(name, room):
    if sum(map(cell_width, name)) <= room:
        return name
    if room < 2:
        return "…" if room == 1 else ""
    head = name[:prefix_length(name, room // 2)]
    tail_start = len(name) - prefix_length(name[::-1], (room - 1) // 2)
    while tail_start < len(name) and cell_width(name[tail_start]) == 0:
        tail_start += 1
    return head + "…" + name[tail_start:]


def row_name_layout(row, name, room):
    """Fit a list row's name and number. The distance goes first, then the number if the name then fits whole.

    A name too long even alone is cut with its number kept, while three cells of its end still show."""
    name = printable(name)
    number, distance = f" ({row.get('line')})", f" {row.get('hop')}"
    if cells(name) <= room or not name.endswith(number + distance):
        return name_layout(name, room)
    near = name[:-len(distance)]
    bare = near[:-len(number)]
    for shorter in (near, bare):
        if cells(shorter) <= room:
            return shorter
    return name_layout(name if (room - 1) // 2 >= len(number + distance) + 3 else bare, room)


def wrap_detail(text, width, limit=None, *, words=False):
    remaining = printable(text)
    lines = []
    while remaining and (limit is None or len(lines) < limit):
        if len(lines) + 1 == limit:
            lines.append(fit(remaining, width))
            break
        stop = max(1, prefix_length(remaining, width))
        if words and stop < len(remaining) and remaining[stop] != " ":
            space = remaining.rfind(" ", 0, stop)
            if space > 0:
                stop = space
        lines.append(remaining[:stop])
        remaining = remaining[stop:]
        if words:
            remaining = remaining.lstrip()
    return lines


def prepare_agents(agents, records):
    """Use the transcript when a Codex pane has no hook time. Only idle chats sort by recency."""
    for row in agents:
        row["section"] = "agents"
        record = records.get(row["key"], {})
        if row.get("tmux") and record.get("source") == "codex" and not activity_time(record.get("last_activity")):
            identity = transcript_identity(record)
            if not identity:
                continue
            with ACTIVITY_LOCK:
                steps = chat_steps(identity)
            if steps:
                record["last_activity"] = datetime.fromtimestamp(steps[-1][0], timezone.utc).isoformat()

    # The stable activity-band sort in agent_families keeps working chats in their original order.
    oldest = datetime.min.replace(tzinfo=timezone.utc)

    def idle_time(row):
        if row.get("status") == "idle":
            return activity_time(records.get(row["key"], {}).get("last_activity")) or oldest
        return oldest

    return sorted(agents, key=idle_time, reverse=True)


def dashboard_snapshot(known_managed, settings=Settings()):
    agents, records, empty = session_snapshot(settings.cctop)
    agents = prepare_agents(agents, records)
    if not settings.autometta:
        known_managed.clear()
        return ({"agents": agents, "all_agents": agents, "runs": [], "finished": [], "alerts": [],
                 "failures": [], "orchestrators": {}}, records, empty)
    runs = active_runs()
    known_managed.intersection_update(row["key"] for row in agents)
    run_rows = []
    for run in runs:
        key, status = run["key"], run["role"]
        waiting = status == "waiting"
        if waiting:
            identifier = run["run_id"]
        else:
            identifier = run["stage"].partition("-")[0]
            observed, live_spent, seats = set(), [], []
            for row in agents:
                if owns_agent(run, row, records[row["key"]]):
                    known_managed.add(row["key"])
                    observed.add(row["status"])
                    live_spent.append(session_usage(records[row["key"]]).uncached)
                    seats.append(row["key"])
            state = next((state for state in STATES if state in observed), "working")
            if state != "working":
                status = state
        name = f"{Path(run['repo']).name} · {identifier}"
        run_rows.append(dict(key=key, name=name, status=status, repo=run["repo"], section="runs",
                             waiting=waiting))
        records[key] = dict(run, branch=run["run_id"], chats=[] if waiting else seats,
                            figures=run_figures(run["repo"], run["run_id"], run["stage"] or None),
                            models=stage_models(run["repo"], run["run_id"], run["stage"], run["role"],
                                                None if waiting or not live_spent or None in live_spent
                                                else sum(live_spent)))
    finished = []
    for run in finished_runs({(str(run["repo"]), run["run_id"]) for run in runs}):
        key = ("finished", run["repo"], run["run_id"])
        finished.append(dict(key=key, name=f"{Path(run['repo']).name} · {run['run_id']}",
                             status=f"run_{run['state']}", repo=run["repo"], section="finished"))
        records[key] = dict(run, branch=run["run_id"], source="",
                            last_activity=run["finished"].isoformat() if run["finished"] else None)
    visible_agents = [row for row in agents if row["key"] not in known_managed]
    alerts = [dict(a, key=(a["repo"], a.get("stage"), a["kind"], a.get("run_id"))) for a in current_alerts()]
    failures = recent_failures(alerts, datetime.now(timezone.utc))
    for row in failures:
        row["section"] = "failures"
    owners = {scope: dict(owner, chat=registered_chat(owner["session"], visible_agents, records))
              for scope, owner in orchestrators().items()}
    return ({"agents": visible_agents, "all_agents": agents, "runs": run_rows, "finished": finished,
             "alerts": alerts, "failures": failures, "orchestrators": owners}, records, empty)


def registered_chat(session, agents, records):
    """The key of the chat behind a registered session, preferring its tmux row.

    Some Codex clients share an app server and expose no thread id.
    For those, the hook record leads to its tmux row by name: the tmux session
    name that starts it, or the pane title a renamed thread puts before " | ",
    less the spinner Codex prefixes while it works.
    """
    named = [row for row in agents if session in (records.get(row["key"], {}).get("session_id"),
                                                  records.get(row["key"], {}).get("harness_session_id"))]
    for row in named:
        if row.get("tmux"):
            return row["key"]
    for row in named:
        name = records.get(row["key"], {}).get("session_name") or row.get("name") or ""
        for other in agents:
            pane = other.get("tmux") or {}
            if name and (pane.get("session") == name.split(" ")[0]
                         or re.sub(r"^\W+", "", (pane.get("title") or "").split(" | ")[0]) == name):
                return other["key"]
    return named[0]["key"] if named else None


def orchestrator_row(scope, owner, chat, records):
    """A registered orchestrator uses its chat's row under a key of its own."""
    key = ("orch", scope)
    if chat:
        row = dict(chat, key=key, chat=chat["key"])
        records[key] = records.get(chat["key"], {})
        name = chat["name"]
    else:
        row = dict(key=key, chat=None, tmux=None, status="absent")
        records[key] = dict(source="cc" if owner["family"] == "claude" else owner["family"])
        name = f"session {owner['session'][:8]}"
    row.update(name=f"fleet orch · {name}" if scope == "fleet" else name,
               section="agents", orch=scope, listening=owner["listening"])
    return row


def no_agents_hint(restorable=0):
    """What an empty Agents list says when no status feed has a message of its own."""
    if not shutil.which("tmux"):
        return "tmux not found on PATH · install tmux, then run an agent in it"
    if restorable:
        return f"No agents in tmux · s restores {restorable} saved chat" + ("" if restorable == 1 else "s")
    return "No agents in tmux · start claude or codex in a tmux pane"


def autometta_live(pages):
    """Whether Alerts/Runs have anything to show, or were ever set up at all."""
    if pages["runs"] or pages.get("finished") or pages["alerts"] or pages["failures"]:
        return True
    return controller_home().exists()


def git_path_file(file, prefix=""):
    if file.is_file():
        with file.open(encoding="utf-8", errors="surrogateescape") as stream:
            raw = stream.read(4097)
        value = raw.strip()
        if len(raw) <= 4096 and value.startswith(prefix):
            value = value[len(prefix):].strip()
            if value and "\0" not in value and "\n" not in value:
                return file.parent / value
    return None


def repository_folder(folder):
    """Read only Git's local directory pointers, including linked worktree metadata."""
    for depth, root in enumerate((folder, *folder.parents)):
        if depth == 64:
            break
        marker = root / ".git"
        git_dir = marker if marker.is_dir() else git_path_file(marker, "gitdir:")
        if git_dir is None or not (git_dir / "HEAD").is_file():
            if not ((root / "HEAD").is_file() and (root / "objects").is_dir() and (root / "refs").is_dir()):
                continue
            git_dir = root
        common = (git_path_file(git_dir / "commondir") or git_dir).resolve(strict=True)
        if not common.is_dir():
            break
        display = common.parent if common.name == ".git" else common
        return ("git", common), display
    return ("folder", folder), folder


class AgentRepoTree:
    """Session-local projection and directory cache for the Agents list."""

    def __init__(self):
        self.active = False
        self.closed = set()
        self.parents = {}
        self.first = {}
        self.folders = {}
        self.resolved = {}
        self.pending = set()
        self.results = SimpleQueue()

    def discover(self, paths):
        # This thread can outlive the screen if a filesystem stops responding.
        # Keep all filesystem calls here and publish each completed path separately.
        for path in paths:
            folder = path
            try:
                if path.is_absolute():
                    folder = path.resolve()
            except (OSError, RuntimeError, ValueError):
                pass
            if folder not in self.resolved:
                result = ("folder", folder), folder
                try:
                    if folder.is_absolute() and folder.is_dir():
                        result = repository_folder(folder)
                except (OSError, RuntimeError, ValueError):
                    pass
                self.resolved[folder] = result
            self.results.put((path, self.resolved[folder]))

    def collect(self, paths):
        wait = 0
        if not self.pending:
            batch = tuple(dict.fromkeys(path for path in paths if path is not None and path not in self.folders))
            if batch:
                self.pending.update(batch)
                Thread(target=self.discover, args=(batch,), daemon=True).start()
                # Allow a quick local lookup to land on the first frame.
                wait = time.monotonic() + 0.025
        while self.pending:
            try:
                path, result = self.results.get(timeout=max(0, wait - time.monotonic()))
            except Empty:
                break
            self.pending.remove(path)
            self.folders[path] = result

    def project(self, chats, records, show_without_tmux=True):
        families = list(agent_families(chats, show_without_tmux))
        paths = {}
        for family in families:
            chat = family[0]
            key = chat["key"]
            directory = records.get(key, {}).get("project_path") or (chat.get("tmux") or {}).get("cwd")
            paths[key] = Path(directory) if isinstance(directory, (str, Path)) and directory else None
        self.collect(paths.values())
        groups = defaultdict(list)
        locations = {}
        self.parents = {}
        for family in families:
            path = paths[family[0]["key"]]
            ident, location = self.folders.get(path, (("folder", path), path))
            heading = ("repo_group", ident)
            for chat in family:
                self.parents[chat["key"]] = heading
            locations[heading] = location
            groups[heading].extend(family)

        names = self.heading_names(locations)
        self.first = {key: chats[0]["key"] for key, chats in groups.items()}
        rows = []
        for key in sorted(groups, key=lambda key: (locations[key] is None, names[key].casefold(), str(key[1][1]))):
            folded = key in self.closed
            rows.append(dict(key=key, name=names[key], section="repo_group", folder=locations[key],
                             chat_count=len(groups[key]), folded=folded))
            if not folded:
                rows.extend(dict(chat, section="agents") for chat in groups[key])
        return rows

    @staticmethod
    def heading_names(locations):
        parts = {key: location.parts if location else ("Unknown folder",) for key, location in locations.items()}
        names = {key: (path[-1] if path else ".") for key, path in parts.items()}
        peers = defaultdict(list)
        for key, name in names.items():
            peers[name.casefold()].append(parts[key])
        for key, path in parts.items():
            same_name = peers[names[key].casefold()]
            if locations[key] is None or len(same_name) == 1:
                continue
            depth = next((depth for depth in range(2, len(path) + 1)
                          if sum(other[-depth:] == path[-depth:] for other in same_name) == 1), 0)
            parent = str(Path(*path[-depth:-1])) if depth else str(key[1][1])
            names[key] = f"{path[-1]} · {parent}"
        return names


class RunRepoTree:
    """Group the Runs list, keeping each run's expanded rows with it."""

    def __init__(self):
        self.active = False
        self.closed = set()
        self.parents = {}
        self.first = {}

    @staticmethod
    def heading(repo):
        return "repo_group", ("run_repo", repo)

    def project(self, tree, records):
        groups = defaultdict(list)
        locations = {}
        counts = Counter()
        seen = set()
        self.parents = {}
        rows = []
        for row in tree:
            section = row.get("section")
            ident = row_run(records, row, section)
            if ident is None:
                rows.append(row)  # The fleet orchestrator is outside the repo groups.
                continue
            repo, run_id = ident
            heading = self.heading(repo)
            self.parents[row["key"]] = heading
            if section in ("runs", "finished"):
                if run_id and ident in seen:
                    continue
                seen.add(ident)
                counts[heading] += 1
                locations[heading] = Path(repo) if repo else None
                record = records.get(row["key"], {})
                card_ids = record.get("card_ids", ())
                name = one_card_label(card_ids)
                if len(card_ids) > 1:
                    name = f"{len(card_ids)} cards"
                row = dict(row, flat_name=row["name"], name=name or run_id or record.get("stage") or "Run")
            groups[heading].append(row)

        names = AgentRepoTree.heading_names(locations)
        self.first = {heading: children[0]["key"] for heading, children in groups.items()}
        for heading in sorted(groups, key=lambda key: (
                locations[key] is None, locations[key].name.casefold() if locations[key] else "", key[1][1] or "")):
            folded = heading in self.closed
            rows.append(dict(key=heading, name=names[heading], section="repo_group", folder=locations[heading],
                             run_count=counts[heading], folded=folded))
            if not folded:
                rows.extend(groups[heading])
        return rows


def list_sections(pages, page, rows):
    """Section heights for the rows on the current list page."""
    if page == "agents":
        chats = len(pages.get("agent_rows", pages["agents"]))
        failures = len(pages["failures"])
        return [(None, chats), ("Autometta", len(rows) - chats - failures), ("Failures · 3d", failures)]
    if pages.get("runs_tree"):
        return [(None, 0), (None, 0), (None, len(rows))]
    split = next((i for i, row in enumerate(rows) if row.get("section") == "finished"), len(rows))
    return [(None, 0), (None, split), ("Finished", len(rows) - split)]


def visible_rows(groups, selected, lines, first=0):
    """Lay out each nonempty section, keeping the selected row in view.

    The first section gets `first` rows before the rest are shared out."""
    groups = [(label, count) for label, count in groups if count]
    total = sum(count for _, count in groups)
    headers = sum(label is not None for label, _ in groups)
    divided = lines >= len(groups) + headers
    capacity = min(total, max(1, lines - (headers if divided else 0)))
    if capacity < len(groups):
        start = max(0, selected - capacity + 1)
        return list(range(start, start + capacity))

    # Give every section a row before giving more space to a busy section.
    limits = [0] * len(groups)
    if first:
        limits[0] = min(first, groups[0][1], capacity - len(groups) + 1)
    remaining = capacity - sum(limits)
    while remaining:
        for i, (_, count) in enumerate(groups):
            if limits[i] < count:
                limits[i] += 1
                remaining -= 1
                if not remaining:
                    break
    layout = []
    begin = 0
    for (label, count), limit in zip(groups, limits):
        if divided and label is not None:
            layout.append(label)
        start = max(begin, selected - limit + 1) if begin <= selected < begin + count else begin
        layout.extend(range(start, start + limit))
        begin += count
    return layout


def yield_rows(groups, selected, lines, short):
    """(layout, rows given up): the sections below the chats give up to `short` rows to chat messages.

    They keep at least a third of the rows they had and never fewer than CHAT_KEEPS_ROWS. No chat gives way."""
    def chats(layout):
        return [i for i in layout if isinstance(i, int) and i < groups[0][1]]

    full = visible_rows(groups, selected, lines)
    others = sum(isinstance(i, int) for i in full) - len(chats(full))
    for given in range(min(short, others - max(CHAT_KEEPS_ROWS, (others + 2) // 3)), 0, -1):
        layout = visible_rows(groups, selected, lines - given, len(chats(full)))
        if chats(layout) == chats(full) and len(layout) == len(full) - given:
            return layout, given
    return full, 0


def hidden_counts(groups, layout):
    """Rows each section leaves out of view, keyed by its first and last shown row."""
    marks = {}
    begin = 0
    for _, count in groups:
        shown = [i for i in layout if isinstance(i, int) and begin <= i < begin + count]
        if shown:
            above, below = shown[0] - begin, begin + count - 1 - shown[-1]
            if above:
                marks.setdefault(shown[0], {})["↑"] = above
            if below:
                marks.setdefault(shown[-1], {})["↓"] = below
        begin += count
    return marks


def scroll_marker(arrows):
    """The right-hand field of a row with more rows above or below it."""
    return "│ " + " ".join(f"{arrow} {count}" for arrow, count in arrows.items()) + " more"


def alert_timestamp(alert):
    try:
        stamp = datetime.fromisoformat(alert["created"].replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def recent_failures(alerts, now):
    cutoff = now - timedelta(days=3)
    return [alert for alert in alerts
            if alert["kind"] == "halted" and not alert.get("stage")
            and (stamp := alert_timestamp(alert)) is not None and cutoff <= stamp <= now]


def alert_time(alert, full=False):
    stamp = alert_timestamp(alert)
    if stamp is None:
        return "time unknown"
    return stamp.astimezone().strftime("%d %b %Y %H:%M %Z" if full else "%d/%m %H:%M")


def notice_timestamp(notice):
    try:
        stamp = datetime.fromisoformat(notice["created_at"].replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def notice_time(notice, full=False):
    stamp = notice_timestamp(notice)
    if stamp is None:
        return "time unknown"
    return stamp.strftime("%d %b %Y %H:%M UTC" if full else "%H:%M")


def notice_label(notice):
    repo = Path(notice["repo"]).name
    text = notice.get("summary") or notice["kind"]
    return " ".join(filter(None, (notice_time(notice), repo, notice.get("stage"), text)))


def cards_progress_line(record):
    repo, run_id = record.get("repo"), record.get("run_id")
    if not repo or not isinstance(run_id, str) or not run_id.strip():
        return None
    progress = card_progress(run_cards(Path(repo), run_id))
    if not progress:
        return None
    complete, total, percent = progress
    return f"{complete} of {total} cards complete ({percent}%)"


def run_figures_line(record):
    total, percent = record.get("figures") or (None, None)
    parts = []
    if percent is not None:
        parts.append(f"{percent}% of estimate")
    if total is not None:
        parts.append(f"{total:,} tok")
    return " · ".join(parts)


def run_clock(moment, now=None):
    """A finish time: HH:MM today, else the day and month."""
    local = moment.astimezone()
    today = (now or datetime.now(timezone.utc)).astimezone().date()
    return local.strftime("%H:%M") if local.date() == today else local.strftime("%d %b")


def run_span(started, finished):
    if not started or not finished or finished < started:
        return ""
    minutes = int((finished - started).total_seconds()) // 60
    days, hours = divmod(minutes // 60, 24)
    return f"{days}d{hours}h" if days else f"{hours}h{minutes % 60:02d}m" if hours else f"{minutes}m"


def finished_note(record, room):
    """Cards done, finish time and length of a finished run, as much as fits in room."""
    count = f"{record['done']} of {record['total']}".ljust(8)
    ended = (run_clock(record["finished"]) if record.get("finished") else "").ljust(6)
    span = run_span(record.get("started"), record.get("finished"))
    for parts in ((count, ended, span), (count, ended), (count,)):
        note = "  ".join(parts).rstrip()
        if len(note) <= room:
            return note
    return ""


def one_card_label(card_ids):
    return card_ids[0].replace("-", " ") if len(card_ids) == 1 else ""


def run_name_suffix(card_ids, room):
    separator = " · "
    if label := one_card_label(card_ids):
        if room > len(separator) + 1:
            return separator + fit(label, room - len(separator))
    elif len(card_ids) > 1:
        count = f"{separator}{len(card_ids)} cards"
        if len(count) <= room:
            return count
    return ""


def finished_details(record, width, limit):
    stamp = "%d %b %H:%M"
    times = [f"{label} {moment.astimezone().strftime(stamp)}" for label, moment in
             (("started", record.get("started")), ("finished", record.get("finished"))) if moment]
    span = run_span(record.get("started"), record.get("finished"))
    title = f"{record['run_id']} · {Path(record['repo']).name}"
    if card := one_card_label(record.get("card_ids", ())):
        lines = [(line, curses.A_BOLD) for line in wrap_detail(f"{title} · {card}", width, limit)]
    else:
        lines = [(title, curses.A_BOLD)]
    lines.append((" · ".join(times + ([f"took {span}"] if span else [])) or "time unknown", curses.A_DIM))
    progress = card_progress(run_cards(Path(record["repo"]), record["run_id"]))
    if progress:
        complete, total, percent = progress
        lines.append((f"{complete} of {total} cards complete ({percent}%) · {record['state']}", curses.A_DIM))
    figures = run_figures_line(record)
    if figures:
        lines.append((figures, curses.A_DIM))
    return lines[:limit]


def selection_details(row, record, section, width, limit, show_name, palette, usage=Usage(), seen=()):
    if section == "seats":
        return seat_detail_lines(row, record, width, limit, palette)
    if section == "finished":
        return finished_details(record, width, limit)
    if section == "cards":
        header, *rest = card_detail_lines(row, width)
        return [(header, curses.A_BOLD), *((line, 0) for line in rest)][:limit]
    if section == "failures":
        return [(row.get("stage") or Path(row["repo"]).name, curses.A_BOLD),
                (f"{alert_time(row, full=True)} · {row.get('summary') or row['kind']}", curses.A_DIM)]

    name = printable(row.get("title") or row["name"])
    identity = reopen_identity(record) if section == "agents" and not row.get("tmux") else None
    prompt, reply = last_turn(identity) if identity else ("", "")
    # The chat view may already show this turn whole under the row.
    repeated = turn_in_view(prompt, reply, seen)
    if repeated:
        prompt = reply = ""
    # Leave room for the provider line and both sides of the turn below a long name.
    turn_lines = (2 + bool(reply)) if prompt else 0
    name_limit = max(0, limit - turn_lines)
    lines = [(line, curses.A_BOLD) for line in wrap_detail(name, width, name_limit)] if show_name else []
    models = (record.get("models") or ()) if section == "runs" else ()
    run_info = []
    if models:
        run_info.extend(wrap_detail(run_figures_line(record), width, words=True))
        run_info.extend(run_model_details(models, width))
    card = one_card_label(record.get("card_ids", ())) if section == "runs" else ""
    if card:
        title = f"{record['run_id']} · {card}"
        lines = [(line, curses.A_BOLD) for line in wrap_detail(title, width, limit)]
    if section == "runs" and row["status"] == "waiting":
        if not card and (not show_name or record["run_id"] != name):
            lines.append((record["run_id"], curses.A_BOLD))
        lines.extend((line, curses.A_DIM) for line in run_info)
        lines.append((row["repo"], curses.A_DIM))
        progress = cards_progress_line(record)
        if progress:
            lines.append((progress, curses.A_DIM))
        figures = run_figures_line(record)
        if figures and not models:
            lines.append((figures, curses.A_DIM))
        return lines[:limit]

    if section == "runs":
        if not card:
            lines.append((record.get("stage") or name, curses.A_BOLD))
        lines.extend((line, curses.A_DIM) for line in run_info)
        if record.get("description"):
            # Reserve a line for run metadata when the pane has room, and bound
            # the automatic preview itself to two lines plus a detail hint.
            room = min(2, max(1, limit - len(lines) - 1))
            description = record["description"]
            preview = wrap_detail(description, width, room, words=True)
            lines.extend((line, 0) for line in preview)
            if len(textwrap.wrap(printable(description), max(1, width))) > len(preview):
                lines.append(("…more · ↵ cards for details", curses.A_DIM))
        progress = cards_progress_line(record)
        if progress:
            lines.append((progress, curses.A_DIM))
        figures = run_figures_line(record)
        if figures and not models:
            lines.append((figures, curses.A_DIM))
    source = record.get("source", "")
    branch = record.get("branch")
    meta = (PROVIDERS.get(source, source), age(record.get("last_activity")), branch if not card and branch != "unknown" else "")
    style = curses.A_BOLD if section == "agents" else curses.A_DIM
    summary = (chat_detail_line(usage, record, width, meta) if section == "agents"
               else " · ".join(filter(None, meta)))
    metadata = (summary, style)
    if ("provider", source) in palette:
        metadata += ((PROVIDERS[source], palette["provider", source] | (style & curses.A_BOLD)),)
    lines.append(metadata)
    if prompt:
        room = max(0, limit - len(lines))
        prompt, reply = tidy_turn(prompt) or "(no text)", tidy_turn(reply)
        speaker = PROVIDERS.get(source, source)
        if room < (4 if reply else 2):
            prompt_room = max(1, room // 2) if reply else room
            lines.extend((line, 0) for line in wrap_detail("You: " + prompt, width, prompt_room, words=True))
            if reply:
                answer = speaker + ": " + reply
                lines.extend((line, 0) for line in wrap_detail(answer, width, limit - len(lines), words=True))
            return lines[:limit]
        # The reply is the news, so the prompt gets at most a third of the room.
        lines.append(("You", curses.A_BOLD))
        prompt_room = max(1, room // 3 - 1) if reply else room - 1
        lines.extend((line, 0) for line in turn_paragraphs(prompt, width, prompt_room))
        if reply:
            label = (speaker, curses.A_BOLD)
            if ("provider", source) in palette:
                label += ((speaker, palette["provider", source] | curses.A_BOLD),)
            lines.append(label)
            lines.extend((line, 0) for line in turn_paragraphs(reply, width, limit - len(lines)))
    else:
        recent = activity_line(row, record)
        if recent and ("prompt", flat_text(recent)) in seen:
            recent, repeated = "", True
        if recent or not repeated:
            lines.append((recent or "No recent activity", curses.A_DIM))
    return lines[:limit]


def chat_detail_floor(row, record, width, palette, usage):
    """Keep the chat summary and both sides of a saved turn visible beside activity."""
    identity = None if row.get("tmux") else reopen_identity(record)
    if identity and last_turn(identity)[0]:
        return ACTIVITY_DETAIL_LINES
    needed = selection_details(row, record, "agents", width, sys.maxsize, True, palette, usage)
    return max(ACTIVITY_DETAIL_LINES, len(needed))


TURN_NOISE = re.compile(r"<(system-reminder|local-command-caveat|command-message|oai-mem-citation)>"
                        r".*?</\1>\s*", re.S)
SKILL_BLOCK = re.compile(r"<skill>.*?<name>\s*([^<]*?)\s*</name>.*?(?:</skill>|\Z)", re.S)
MARKUP = (
    (re.compile(r"</?(command-name|command-args|local-command-stdout)>"), ""),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"\*\*|`"), ""),
    (re.compile(r"^[ \t]{0,3}(#{1,6}|>)[ \t]+", re.M), ""),
)


def tidy_turn(text):
    """Plain text of a chat turn: injected skills and harness tags shrink to their names."""
    text = SKILL_BLOCK.sub(lambda match: f"[skill: {match.group(1)}]", TURN_NOISE.sub("", text))
    for pattern, replacement in MARKUP:
        text = pattern.sub(replacement, text)
    return text.strip()


def turn_paragraphs(text, width, limit):
    """Indented, word-wrapped paragraphs of a turn, ending in … when cut short."""
    if limit <= 0:
        return []
    lines = []
    for paragraph in text.splitlines():
        if paragraph.strip() and len(lines) <= limit:
            lines.extend(("  " + line).rstrip() for line in
                         wrap_detail(paragraph.strip(), max(1, width - 2), limit + 1 - len(lines), words=True))
    if len(lines) > limit:
        lines, last = lines[:limit], lines[limit - 1]
        if sum(map(cell_width, last)) + 2 > width:
            last = last[:prefix_length(last, width - 2)]
            space = last.rfind(" ", 2)
            last = last[:space] if space > 2 else last
        lines[-1] = last.rstrip() + " …"
    return lines


def failure_lines(row, width):
    fields = [row["repo"]]
    if row.get("stage"):
        title, objective = failure_card(row)
        fields.extend((row["stage"], title or "Card title unavailable", objective or "Card objective unavailable"))
    else:
        fields.append("No stage or card recorded")
    reason = row.get("summary")
    body = row.get("body") or ""
    if reason and not body.startswith(reason):
        fields.append(reason)
    if body:
        fields.extend(body.splitlines())
    elif not reason:
        fields.append("No failure detail recorded")
    return [line for field in fields
            for line in (wrap_detail(field, width, words=True) or [""])]


def failure_content(row, width, height, budget, scroll):
    lines = failure_lines(row, width)
    capacity = max(1, min(height // 2, budget - 1))
    offset = min(max(0, scroll["offset"]), max(0, len(lines) - capacity))
    scroll.update(offset=offset, capacity=capacity)
    return [(line, 0) for line in lines[offset:offset + capacity]]


def paint_detail(put, divider, width, content):
    put(divider, 0, "─" * width, curses.A_DIM)
    for offset, (line, style, *prefix) in enumerate(content, 1):
        put(divider + offset, 0, line, style)
        if prefix:
            put(divider + offset, 0, *prefix[0])


def list_row_gutter(indent, name_x, width, source):
    """Place the status cue, provider and name within the row indentation."""
    cue_x = 2 + indent
    provider = PROVIDERS.get(source, source) if width >= 30 else ""
    if width < 40:
        provider = {"Claude": "CL", "Codex": "CX"}.get(provider, provider[:2])
    provider = fit(provider, name_x - 5) if provider else ""
    provider_x = max(4 + indent, cue_x + 1)
    name_start = max(name_x + indent, cue_x + 2)
    if provider:
        provider_width = sum(map(cell_width, provider))
        if cue_x + 2 + provider_width < name_start:
            provider_x = max(provider_x, cue_x + 2)
        name_start = max(name_start, provider_x + provider_width + 1)
    return cue_x, provider_x, provider, name_start


MODEL_FAMILY = re.compile(
    r"(?:GPT-[0-9]+(?:\.[0-9]+)* (Astra|Sol|Terra|Luna)|"
    r"(?:Claude )?(Opus|Sonnet|Haiku|Fable) [0-9]+(?:\.[0-9]+)*)(?: (min|L|M|H|xH|max))?"
)


def compact_model(label):
    match = MODEL_FAMILY.fullmatch(label)
    if not match:
        return label
    return " ".join(filter(None, (match[1] or match[2], match[3])))


def chat_provider(source, width, short=False):
    """The provider word a chat row shows after its name; "" where the row has no room for one."""
    if width < 30 or not source:
        return ""
    provider = PROVIDERS.get(source, source)
    if short or width < 40:
        return {"Claude": "CL", "Codex": "CX"}.get(provider, provider[:2])
    return fit(provider, 8)


CHAT_PROVIDER_REACH = 33


class HintSpot(NamedTuple):
    """Where a selected chat's hint goes and which fields it covers. No x means the end of the row."""
    x: Optional[int]
    figure: bool = False
    label: bool = False
    model: bool = False
    age: bool = False


def chat_hint_spot(hint, label_x, label, age_x, right_edge, figure_x, model_x):
    """A narrow chat row gives the hint its tokens, then its status word, then its model, then its age."""
    size = len(hint)
    figure_x = right_edge if figure_x is None else figure_x
    after_label = label_x + len(label) + 2
    if after_label + size < figure_x - 1:
        return HintSpot(after_label)
    if after_label + size <= right_edge:
        return HintSpot(after_label, figure=True)
    if label_x + size <= right_edge:
        return HintSpot(label_x, figure=label_x + size >= figure_x, label=True)
    if model_x is not None and model_x + size <= right_edge:
        return HintSpot(model_x, figure=model_x + size >= figure_x, label=True, model=True)
    if age_x is not None and age_x + size <= right_edge:
        return HintSpot(age_x, figure=age_x + size >= figure_x, label=True, model=True, age=True)
    return HintSpot(None, figure=True, label=True, model=True)


def chat_fields(indices, rows, records, name_start, width, marks, row_end, row_columns, usage_for, ages,
                selected=None, hint=""):
    """Fit chat rows as name, provider, then the other fields.

    The provider gives way first: a name that runs past the shared column gives up its own, then the rest
    shorten, then go, before a name, a model or a missing hook loses anything.
    Returns {row: (x, provider)} and agent_row_fields' result.
    """
    indices = list(indices)
    # An orchestrator inside a run is painted in the run's own columns.
    chats = [i for i in indices if rows[i].get("run") is None]
    usages = {}

    def usage(i):
        if i not in usages:
            usages[i] = usage_for(i)
        return usages[i]

    def fields(providers):
        return agent_row_fields(indices, rows, records, name_start, width, marks, row_end, row_columns, usage, ages,
                                tails={i: x + cells(provider) for i, (x, provider) in providers.items()})

    labels = {i: STATES.get(rows[i]["status"], UNKNOWN)[0] for i in chats}
    columns = {i: row_columns(i, labels[i]) for i in chats}

    def kept(placed, i, figures):
        """The model and figure row i shows, after its hint has covered what it must."""
        figure_x, figure = placed[0].get(i) or (None, "")
        model_x, model = placed[1].get(i) or (None, "")
        spot = None
        if i == selected and hint and columns[i][0] is not None:
            label_x, age_x = placed[2].get(i, (columns[i][0], columns[i][0] - columns[i][1]))
            spot = chat_hint_spot(hint, label_x, labels[i], age_x if columns[i][1] and i in ages else None,
                                  row_end(i), figure_x, model_x)
            model = "" if spot.model else model
            figure = "" if spot.figure else figure
        return (model, figure if figures or rows[i].get("listening") is False else ""), spot

    def losses(placed, providers, *, figures):
        """The rows that show less than they would without a provider, or whose hint would cover it."""
        lost = set()
        for i in chats:
            fields_kept, spot = kept(placed, i, figures)
            if fields_kept != kept(plain, i, figures)[0]:
                lost.add(i)
            elif spot is not None and i in providers:
                x = row_end(i) - len(hint) - 1 if spot.x is None else spot.x
                if x < providers[i][0] + cells(providers[i][1]) + 1:
                    lost.add(i)
        return lost

    plain = fields({})
    ends, limits = {}, {}
    for i in chats:
        room = columns[i][2]
        ends[i] = name_start(i) + min(cells(printable(list_name(rows[i]))), room) + 2
        limits[i] = name_start(i) + room
    # Long names keep the provider beside them instead of pushing everyone's column away.
    column = max((end for i, end in ends.items() if end <= name_start(i) + CHAT_PROVIDER_REACH), default=0)
    beyond = sorted((i for i in chats if ends[i] > column), key=ends.get, reverse=True)

    def place(short, without=()):
        providers = {}
        for i in chats:
            provider = chat_provider(records.get(rows[i]["key"], {}).get("source") or "", width, short)
            x = max(column, ends[i])
            if i not in without and provider and x + cells(provider) <= limits[i]:
                providers[i] = x, provider
        return providers

    def crowded(providers):
        """Whether the shared column has no room for a word that its short form might fit."""
        return any(i not in providers and i not in beyond
                   and chat_provider(records.get(rows[i]["key"], {}).get("source") or "", width) for i in chats)

    for count in range(len(beyond) + 1):
        providers = place(False, beyond[:count])
        if crowded(providers):
            break
        placed = fields(providers)
        lost = losses(placed, providers, figures=True)
        if not lost:
            return providers, placed
        if lost == {selected} and selected not in beyond:
            break
    without = set(beyond)
    if not crowded(place(False)) and selected in chats:
        # Only the selected row carries a hint, so it alone gives up its provider for one.
        providers = place(False, without | {selected})
        placed = fields(providers)
        if not losses(placed, providers, figures=True):
            return providers, placed
    providers = place(True, without)
    placed = fields(providers)
    lost = losses(placed, providers, figures=False)
    if not lost:
        return providers, placed
    providers = {i: spot for i, spot in providers.items() if i not in lost}
    placed = fields(providers)
    if losses(placed, providers, figures=False):
        return {}, plain
    return providers, placed


class AgentFieldOption(NamedTuple):
    rank: int
    model: str
    figure: str
    model_width: int
    last_status: int


class AgentFieldSpace(NamedTuple):
    name_end: int
    first_model: int
    original_status: int
    age_room: int
    edge: int
    options: list


def agent_row_fields(indices, rows, records, name_start, width, marks, row_end, row_columns, usage_for, ages,
                     *, uniform=False, tails=None):
    """Fit complete chat fields with common model and status columns off the scroll edges."""
    figures, models, columns = {}, {}, {}
    ordinary, marked = {}, {}
    lapsed = {}
    for i in indices:
        row = rows[i]
        label = STATES.get(row["status"], UNKNOWN)[0]
        status, age_room, name_room = row_columns(i, label)
        if status is None:
            continue
        listening = row.get("listening") is not False
        usage = usage_for(i) if (uniform or width >= 64) and listening else Usage()
        figure = usage.compact() if listening else "not listening"
        context = Usage(remaining=usage.remaining).compact() if listening else figure
        edge = row_end(i)
        last_status = edge - len(label)
        figure_status = last_status - len(figure) - bool(figure)
        fallback = figure if status <= figure_status else ""
        if fallback:
            figures[i] = edge - len(fallback), fallback

        model = printable(session_model(records.get(row["key"], {})))
        short = compact_model(model)
        name = row_name_layout(row, list_name(row), name_room)
        name_end = max(name_start(i) + sum(map(cell_width, name)), (tails or {}).get(i, 0))
        age_width = len(ages.get(i) or "—") if age_room else 0
        start = name_end + age_width + 1 + bool(age_width)
        options = []
        if model:
            pairs = [(model, figure), (model, context), (short, context)]
            if listening:
                pairs.append((short, ""))
            for rank, (tag, suffix) in enumerate(pairs):
                options.append(AgentFieldOption(rank, tag, suffix, sum(map(cell_width, tag)),
                                               last_status - len(suffix) - bool(suffix)))
        if listening and figure and not fallback:
            # A shared status column may move left when neighbouring rows have models.
            options.append(AgentFieldOption(4, "", figure, 0, figure_status))
            if context and context != figure:
                options.append(AgentFieldOption(4, "", context, 0, last_status - len(context) - 1))
        options.append(AgentFieldOption(4, "", fallback, 0, figure_status if fallback else last_status))
        group = marked if i in marks else ordinary
        space = AgentFieldSpace(name_end, start, status, age_room, edge, options)
        group[i] = space
        if not listening:
            lapsed[i] = space

    def place(group):
        if not group:
            return
        start = max(space.first_model for space in group.values())
        original = max(space.original_status for space in group.values())
        widths = {option.model_width for space in group.values() for option in space.options if option.model}
        candidates = widths | {max(size, original - start - 1) for size in widths}
        has_model = [any(option.model for option in space.options) for space in group.values()]
        best = (0,)
        for size in sorted(candidates):
            status = start + size + 1
            selected = []
            for space in group.values():
                choice = next((option for option in space.options
                               if option.model_width <= size and status <= option.last_status), None)
                if choice is None:
                    break
                selected.append(choice)
            if len(selected) != len(group):
                continue
            if uniform:
                # Resize the model column as a whole so neighbouring rows cannot trade detail.
                rank = max((choice.rank for choice, modeled in zip(selected, has_model) if modeled), default=4)
                if rank == 4:
                    continue
                selected = [next(option for option in space.options if option.rank == rank) if modeled else choice
                            for space, choice, modeled in zip(group.values(), selected, has_model)]
            ranks = [option.rank for option in selected if option.model]
            score = (len(ranks), *(ranks.count(rank) for rank in range(4)), -abs(status - original))
            if score > best and ranks:
                best = score
                placement = status, selected
        if not best[0]:
            return
        status, selected = placement
        longest = max(option.model_width for option in selected)
        model_start = max(start, min(original - 1, status - longest - 1))
        for (i, space), option in zip(group.items(), selected):
            columns[i] = status, min(space.original_status, model_start + 1) - space.age_room
            if option.model:
                models[i] = model_start, option.model
            if option.figure:
                figures[i] = space.edge - len(option.figure), option.figure
            else:
                figures.pop(i, None)

    place(ordinary)
    for i, space in marked.items():
        place({i: space})
    for i, space in lapsed.items():
        if i in figures:
            continue
        status, age_x = columns.get(i, (space.original_status, space.original_status - space.age_room))
        first_field = age_x + 6 - len(ages.get(i) or "—") if space.age_room else status
        cue = "not listening"
        if space.name_end + len(cue) + 2 <= first_field:
            figures[i] = space.name_end + 1, cue
    return figures, models, columns


def draw(screen, rows, selected, records, message, empty, palette, pages, page, preview=None, *,
         preview_open=False, autometta_available=True, failure_scroll=None, no_tmux_hint="", restore_hint="",
         subscription_usage=None, row_prompt="", quota=(), activity=None, build="", notice=None):
    rows = numbered(rows, selected)
    height, width = screen.getmaxyx()
    quota_line = quota_header(quota, width, palette) if quota else None
    screen.erase()
    capture = None
    prompt_placed = False

    def put(y, x, text, style=0, limit=None):
        available = width - x - int(y == height - 1)
        if limit is not None:
            available = min(available, limit)
        if 0 <= y < height and available > 0:
            text = fit(text, available)
            if capture is None or not capture.holds(y, x, text, style):
                screen.addstr(y, x, text, style)

    ink = curses.A_BOLD
    muted = curses.A_DIM
    groups = list_sections(pages, page, rows)
    live_runs = groups[1]
    repo_view = "agent_rows" in pages and page == "agents"
    runs_tree = page == "runs" and pages.get("runs_tree", False)
    run_indent = (2 if width >= 20 else 1) if runs_tree else 0
    card_x = 2 + 2 * run_indent
    card_width = width - card_x - 1
    minimum = sum(1 + int(label is not None) for label, count in groups if count)
    header = height >= 4
    heading_y = int((subscription_usage is not None or bool(quota_line)) and height >= 5)
    first = heading_y + int(header)
    footer = bool(heading_y) or (height >= 3 and height - first > minimum)
    selected_page = row_page(pages, page, selected, rows)
    activity_view = activity.view(repo_view) if activity is not None and failure_scroll is None else "off"
    feed_rows = pages.get("agent_rows", pages["agents"]) if activity_view == "feed" else ()
    feed_rows = [row for row in feed_rows if row.get("section") != "repo_group"]
    has_feed = activity_view == "feed" and bool(activity.listed({row["key"] for row in feed_rows}))
    chat_view = activity_view == "chat"
    selected_view = activity_view == "selected"
    chat_hint = CHAT_HINTS[chat_view] if page == "agents" and activity is not None and failure_scroll is None else ""
    hint_view = activity_view if has_feed or activity_view in ("inline", "chat") else "off"

    def footer_lines(footer_rows, can_preview, index=selected, chat=chat_hint):
        toggles = (page == "agents" and pages.get("repo_toggle")) or (page == "runs" and autometta_available)
        record = records.get(rows[index]["key"], {}) if rows else {}
        section = row_page(pages, page, index, rows) if rows else None
        hints = footer_hints(
            page, section, rows[index] if rows else {}, record, pages,
            can_open=bool(rows) and bool(reopen_identity(record)),
            viewer=section == "cards" and bool(card_viewer()), can_preview=can_preview,
            preview_open=preview_open, autometta_available=autometta_available, no_tmux_hint=no_tmux_hint,
            restore_hint=restore_hint,
            tree=(repo_view or runs_tree) if toggles else None, wide=width >= 64, activity_view=hint_view,
            chat_hint=chat)
        lines = stacked_hints(width - 1, hints, footer_rows)
        if activity is None:
            return lines
        return with_activity_hint(lines, width - 1)

    listing = footer and not message and not row_prompt and failure_scroll is None
    # A footer too long for one row takes a second when the pane is tall enough to spare it. Any
    # listed row's footer decides. The chat toggle fits that allocation without taking a row.
    two_rows = (listing and height >= FOOTER_TWO_ROWS_HEIGHT and height - first - 1 > minimum
                and any(len(footer_lines(2, bool((row.get("preview") or {}).get("windows")), index, chat="")) > 1
                        for index, row in enumerate(rows or [{}])))
    reserved = int(footer) + int(two_rows)
    alerts = pages["failures"] if page == "agents" else pages["alerts"]
    detail_budget = height - first - reserved - minimum
    details = bool(rows) and height >= 8 and detail_budget >= 3
    selected_usage = Usage()
    if details and selected_page == "agents":
        selected_usage = session_usage(records.get(rows[selected]["key"], {}))
    name_x = 13 if width >= 48 else 11 if width >= 40 else 7 if width >= 30 else 4
    chat_name_x = name_x + (2 if repo_view and width >= 20 else int(repo_view))
    branch_x = list_row_gutter(chat_name_x - name_x, name_x, width, "")[0]
    window = rows[selected].get("preview") if rows else None

    def in_run(j):
        return j < len(rows) and (row_page(pages, page, j, rows) in ("cards", "seats")
                                  or rows[j].get("run") is not None)

    def rules_after(i):
        """Place rules before cards of a run without an orchestrator and at run boundaries."""
        row, section = rows[i], row_page(pages, page, i, rows)
        starts = []
        if row.get("orch") == "fleet":
            starts.append(2)
        elif section in ("runs", "finished") and i + 1 < len(rows) and row_page(pages, page, i + 1, rows) == "cards":
            starts.append(name_x + run_indent)
        if (section == "runs" or in_run(i)) and not in_run(i + 1):
            starts.append(2 + run_indent)
        return starts

    furniture = sum(len(rules_after(i)) for i in range(len(rows)))
    # When the live runs themselves cannot fit with them, the run detail and
    # rules give way; other sections may scroll, so moving between rows never toggles them.
    needed = sum((group[1] if group is live_runs else 1) + bool(group[0]) for group in groups if group[1])
    everything = sum(count + bool(label) for label, count in groups if count)
    body = height - first - reserved
    previewable = bool(window and window["windows"] and width > 1)

    def list_room(cap):
        """Lines the list takes under a cap, and whether its rules give way."""
        bare = cap - furniture < needed
        return max(minimum, min(everything + (0 if bare else furniture), cap)), bare

    preview_height = 0
    previewing = False
    if details:
        # The list outranks the preview, and an open preview sizes it the same for
        # every selected row, so moving the selection never moves the list.
        beside, beside_plain = list_room(body - 4 - PREVIEW_LINES)
        fits_preview = body - beside >= 5
        can_preview = previewable and fits_preview
        previewing = preview_open and can_preview
        any_preview = any((row.get("preview") or {}).get("windows") for row in rows)
        sized_for_preview = preview_open and fits_preview and any_preview
        list_lines, plain = (beside, beside_plain) if sized_for_preview else list_room(body - 3)
        detail_limit = body - list_lines - 1
        end = first + list_lines
    else:
        preview_space = min(height // 2, max(0, detail_budget - 1))
        can_preview = previewable and bool(preview_space)
        preview_height = preview_space if can_preview and preview_open else 0
        end = height - reserved - preview_height
        # Without a detail the preview comes and goes with the selection, so it does not count here.
        plain = end + preview_height - first - furniture < needed
    if message or row_prompt or not footer or not (details or preview_height):
        # A message comes first, and without a detail or preview the hints are on the last line.
        notice = None
    notice = notice(width - 1) if notice else ""
    headed = 0 if plain else furniture
    layout = visible_rows(groups, selected, max(1, end - first - headed))
    inline = {}
    gapped = False
    if details and (chat_view or selected_view or (activity_view == "inline" and not previewing)):
        reserve = ACTIVITY_DETAIL_LINES
        # Other details keep all their lines; a chat keeps its figures and a line each of its last turn.
        row = rows[selected]
        if previewing:
            reserve = 3 + PREVIEW_LINES + int(bool(footer and (message or notice)))
        elif selected_page in ("cards", "finished", "runs", "failures") or (chat_view and selected_page == "seats"):
            reserve = max(reserve, len(selection_details(row, records.get(row["key"], {}), selected_page, width,
                                                         detail_limit, True, palette, selected_usage)))
        elif selected_page == "agents":
            reserve = chat_detail_floor(row, records.get(row["key"], {}), width, palette, selected_usage)
        if chat_view or selected_view:
            def is_chat(i):
                return (row_page(pages, page, i, rows) == "agents"
                        and rows[i].get("run") is None and not rows[i].get("orch"))

            roomy = width - 1 - branch_x >= CHAT_MIN_ROOM
            if roomy:
                # Sized for a plain chat, not the selected row, so moving the selection never moves the list.
                kept = 4 + PREVIEW_LINES if sized_for_preview else ACTIVITY_DETAIL_LINES
                wanted = chat_activity(activity, rows, layout, is_chat, selected, sys.maxsize)
                heights = [len(messages) for messages in wanted.values()]
                # The selected view keeps a line for the blank under its one turn.
                room = max(heights, default=0) + bool(heights) if selected_view else sum(heights)
                short = room - (detail_limit - kept)
                layout, given = yield_rows(groups, selected, max(1, end - first - headed), short)
                end -= given
                detail_limit += given
            spare = detail_limit - reserve if roomy else 0
            takes_lines = (lambda i: i == selected and is_chat(i)) if selected_view else is_chat
            inline = chat_activity(activity, rows, layout, takes_lines, selected, spare)
            gapped = gaps_fit(inline, spare)
        else:
            inline = inline_activity(activity, rows, layout, pages["agents"],
                                     lambda i: row_page(pages, page, i, rows) == "agents",
                                     detail_limit - reserve)
        extra = sum(map(len, inline.values())) + (len(inline) if gapped else 0)
        if previewing and selected_view and roomy:
            # Room for the longest turn in view, so moving the selection never moves the preview.
            extra = max(extra, min(room, spare))
        end += extra
        detail_limit -= extra
    if previewing:
        detail_limit = 3
    feeding = details and not previewing and activity_view == "feed"
    feed_detail = 0
    if activity is not None:
        activity.ready = feeding
        activity.shown = False
        if feeding and feed_rows and selected_page in ("agents", "repo_group"):
            # All chats share a baseline. An unattached chat may have a prompt and a reply.
            has_turns = any(not item.get("tmux") and item.get("section") != "repo_group" for item in feed_rows)
            reserve = 3 if has_turns else 2
            if detail_limit >= reserve + 2:
                feed_detail = detail_limit = reserve
    now = datetime.now(timezone.utc)
    ages = {}
    if width >= 48:
        for i in layout:
            if (isinstance(i, int) and rows[i].get("run") is None
                    and row_page(pages, page, i, rows) == "agents"):
                stamp = records.get(rows[i]["key"], {}).get("last_activity")
                ages[i] = list_age(stamp, now)
    age_room = 8 if any(ages.values()) else 0
    status_rows = (rows[i] for i in layout if isinstance(i, int)
                   and rows[i].get("run") is None
                   and row_page(pages, page, i, rows) not in ("failures", "cards", "seats", "repo_group"))
    # Names start nine cells left of name_x, which leaves room for every provider of up to seven cells.
    wide_provider = int(any(cells(chat_provider(records.get(rows[i]["key"], {}).get("source") or "", width)) > 7
                            for i in layout if isinstance(i, int) and rows[i].get("run") is None
                            and row_page(pages, page, i, rows) == "agents"))
    status_x = status_column(status_rows, chat_name_x + run_indent + wide_provider, width, age_room,
                             name_field="flat_name" if runs_tree else "name")
    marks = {}
    for i, arrows in hidden_counts(groups, layout).items():
        marker = scroll_marker(arrows)
        marks[i] = (max(4, width - 1 - len(marker)), marker)

    def row_end(i):
        return marks[i][0] - 1 if i in marks else width - 1

    def gutter(i):
        section = row_page(pages, page, i, rows)
        indent = chat_name_x - name_x if section == "agents" else run_indent
        source = records.get(rows[i]["key"], {}).get("source") or ""
        if section in ("runs", "finished"):
            return 2 + indent, 0, "", 4 + indent
        if section == "agents":
            return 2 + indent, 0, "", 4 + indent
        return list_row_gutter(indent, name_x, width, source)

    def name_start(i):
        return gutter(i)[3]

    def row_columns(i, label):
        end = row_end(i)
        row_name_x = name_start(i)
        label_x, age_width = status_x, age_room
        if i in marks and label_x is not None:
            label_x = min(label_x, end - len(label))
            # Keep the name readable before spending cells on age or status.
            label_min = row_name_x + 5 + 2
            if label_x - age_width < label_min:
                age_width = 0
            if label_x < label_min:
                label_x = None
        name_room = end - row_name_x if label_x is None else label_x - row_name_x - 2 - age_width
        return label_x, age_width, name_room

    def usage_for(i):
        if i == selected and details:
            return selected_usage
        return session_usage(records.get(rows[i]["key"], {}))

    agents = (i for i in layout if isinstance(i, int) and row_page(pages, page, i, rows) == "agents")
    chat_providers, (agent_figures, chat_models, chat_columns) = chat_fields(
        agents, rows, records, name_start, width, marks, row_end, row_columns, usage_for, ages, selected,
        row_hint("agents", rows[selected], records.get(rows[selected]["key"], {}), pages)
        if rows and selected_page == "agents" and width < ROW_HINT_WIDTH else "")

    if notice:
        detail_limit = min(detail_limit, height - 2 - end - reserved)
    content = []
    if details and failure_scroll is not None and selected_page == "failures":
        content = failure_content(rows[selected], width, height, detail_limit + 1, failure_scroll)
    elif details and selected_page == "repo_group":
        row = rows[selected]
        content = [(printable(str(row["folder"] or row["name"])), muted)]
    elif details:
        row = rows[selected]
        # A name the list clips is given in full in the detail.
        show_name = False
        if selected_page != "failures" and not feed_detail:
            label = STATES.get(row.get("status"), UNKNOWN)[0]
            _, _, name_room = row_columns(selected, label)
            listed = f"{list_name(row, numbered=False)} ({row['line']})"
            show_name = sum(map(cell_width, printable(listed))) > name_room
        seen = ()
        if (chat_view or selected_view) and selected in inline:
            seen = messages_in_full(inline[selected], branch_x, width)
        content = selection_details(row, records.get(row["key"], {}), selected_page,
                                    width, detail_limit, show_name, palette, selected_usage, seen=seen)
    if previewing:
        preview_height = height - reserved - end - (1 + len(content) if content else 0)
    hits, tabs = {}, {}
    if quota_line and heading_y:
        paint_header_spans(put, quota_line)
    elif heading_y:
        paint_subscription_header(put, subscription_usage, width, palette)
    if header:
        name = "Agents" if page == "agents" else "Runs"
        heading = f"{name.upper()} {len(pages[page])}"
        if pages.get("stale_panes"):
            heading += " · stale"
        finished = len(pages["finished"]) if runs_tree else sum(row.get("section") == "finished" for row in rows)
        if page == "runs" and finished:
            heading += f" · {finished} finished"
        put(heading_y, 0, heading, ink | palette.get(curses.COLOR_CYAN, 0))
        x = len(heading) + 2
        if (page == "agents" and pages.get("repo_toggle")) or (page == "runs" and autometta_available):
            hint = "t:flat" if repo_view or runs_tree else "t:tree"
            put(heading_y, x, hint, muted)
            x += len(hint) + 2
        if chat_hint:
            label = fullest_footer(width - x, chat_hint, CHAT_SHORT_HINTS[chat_view], "")
            if label:
                put(heading_y, x, label, ink if chat_view else muted)
                x += len(label) + 2
        if page == "agents":
            fold = fold_hint(pages, repo_view, width - x - 40)
            if fold:
                put(heading_y, x, fold, muted)
                x += cells(fold) + 2
            group_hint = attach_hint(pages, width - x, autometta_available)
            if group_hint:
                put(heading_y, x, group_hint, muted)
                x += len(group_hint) + 2
        if autometta_available:
            other = "runs" if page == "agents" else "agents"
            alert_tab = "a:alerts" if page == "agents" else f"a:alerts {len(alerts)}"
            other_tab = f"r:{other} {len(pages[other])}"
            view_tabs = [(other, other_tab), ("alerts", alert_tab), ("notices", "o:notices")]
            if page == "runs" and x + len(alert_tab) <= width < x + len(other_tab) + 2 + len(alert_tab):
                view_tabs[0], view_tabs[1] = view_tabs[1], view_tabs[0]
            for target, label in view_tabs:
                put(heading_y, x, label, ink if target == "alerts" and alerts else muted)
                tabs.update(((heading_y, col), target) for col in range(x, min(width, x + len(label))))
                x += len(label) + 2
        build_x = width - 1 - len(build)
        if build and build_x >= x:
            put(heading_y, x if width > ROW_HINT_WIDTH else build_x, build, muted)
    if not rows:
        put(first, 0, empty, muted)
    y = first
    tree_cards = list(pages.get("tree", ()))
    orch_names = [row["name"] for row in rows if row.get("run") is not None]
    shared_layout = card_layout(tree_cards, {card["id"]: card.get("live") for card in tree_cards},
                                card_width, stage_names=orch_names)

    def faint_rules(i, y):
        for x in () if plain else rules_after(i):
            put(y, x, "─" * (width - 1 - x), palette.get("faint", muted))
            y += 1
        return y
    for i in layout:
        if isinstance(i, str):
            put(y, 0, f"─ {i} ".ljust(width, "─"), muted)
            y += 1
            continue
        row = rows[i]
        section = row_page(pages, page, i, rows)
        right_edge = row_end(i)
        room = right_edge - 2
        in_card_table = in_run(i)
        hits[y] = i
        if i in marks:
            marker_x, marker = marks[i]
            put(y, marker_x, marker, ink, limit=width - 1 - marker_x)
        if section == "repo_group":
            put(y, 0, "›" if i == selected else " ", ink)
            marker = "▸" if row["folded"] else "▾"
            name = printable(row["name"])
            count, unit = (row["run_count"], "run") if runs_tree else (row["chat_count"], "chat")
            suffix = f" · {count} {unit}{'' if count == 1 else 's'} ({row['line']}) {row['hop']}".rstrip()
            prefix = f"{marker} "
            name = name_layout(name, room - len(prefix) - len(suffix))
            caption = f"{prefix}{name}{suffix}" if name else prefix + printable(row["name"])
            put(y, 2, caption, ink, limit=room)
            if name and 2 + cells(caption) <= room:
                paint_hop(put, y, 2 + cells(caption), row, muted)
            if i == selected and width >= ROW_HINT_WIDTH:
                toggle = "↵ expand" if row["folded"] else "↵ fold"
                paint_row_hints(put, y, width, caption, toggle, *repo_arrows(row, runs_tree), x=2, edge=right_edge)
            elif i == selected:
                arrows = hint_line(*repo_arrows(row, runs_tree))
                if cells(caption) + 2 + cells(arrows) <= room:
                    put(y, 4 + cells(caption), arrows, muted)
            y += 1
            continue
        if section == "failures":
            put(y, 0, "›" if i == selected else " ", ink)
            label_room = room if i in marks else width - 2
            title = alert_label(row, main_width=label_room)
            put(y, 2, title, palette.get(curses.COLOR_RED, 0), limit=label_room)
            if i == selected and failure_scroll is None:
                paint_row_hints(put, y, width, title, "↵ inspect failure", x=2, edge=right_edge)
            y += 1
            continue
        if in_card_table:
            put(y, 0, "›" if i == selected else " ", ink)
            emphasis = ink if i == selected else 0
            room = right_edge - card_x
            if row.get("run") is not None and (i not in marks or room > 3):
                stamp = records.get(row["key"], {}).get("last_activity")
                style = palette.get(ORCHESTRATOR_COLOUR, curses.A_UNDERLINE)
                paint_orchestrator_row(put, y, card_x, row, list_age(stamp, now), room, shared_layout, style | emphasis)
            elif section == "seats":
                paint_seat_row(put, y, card_x, row, records.get(row["key"], {}), now, room, shared_layout,
                               palette, emphasis, "↵ activity" if i == selected else "", width=width)
            elif row.get("run") is None and 0 <= y < height and room > 3:
                card_room = room - int(y == height - 1)
                card_columns = (edge_card_columns(shared_layout, card_room, row, row.get("live"))
                                if card_room < card_width else shared_layout)
                paint_card_row(screen, y, card_x, row, " ", card_room, row.get("live"),
                               card_columns, palette, emphasis, "↵ open" if i == selected else "",
                               width=width, viewer=i == selected and card_viewer())
            y = faint_rules(i, y + 1)
            continue
        record = records.get(row["key"], {})
        label, symbol, color = STATES.get(row["status"], UNKNOWN)
        state_ink = palette.get(color, 0)
        chosen = i == selected
        capture = RowCapture(y) if chosen and row_prompt else None
        put(y, 0, "›" if chosen else " ", ink)
        cue_x, provider_x, provider, row_name_x = gutter(i)
        put(y, cue_x, symbol, state_ink | ink)
        a_run = section in ("runs", "finished")
        # A flat run is named by its repo and cards, so its number follows both.
        flat_run = a_run and not runs_tree and record.get("repo")
        tag = f" ({row['line']}) {row['hop']}" if flat_run else ""
        shown = Path(record["repo"]).name if flat_run else list_name(row)
        label_x, age_width, name_room = row_columns(i, label)
        run_provider = ""
        if a_run and width >= 30:
            source = record.get("source") or ""
            run_provider = PROVIDERS.get(source, source)
            if width < 40:
                run_provider = {"Claude": "CL", "Codex": "CX"}.get(run_provider, run_provider[:2])
            suffix = sum(map(cell_width, run_provider)) + 1
            if run_provider and name_room >= suffix + 5:
                name_room -= suffix
            else:
                run_provider = ""
        name = row_name_layout(row, shown, name_room - len(tag))
        run_segments = []
        if section == "runs" and label_x is not None:
            def fit_models(text, provider_cells):
                end = row_name_x + sum(map(cell_width, text)) + provider_cells + len(tag)
                return run_row_models(record.get("models") or (), palette, muted, end, label_x, len(label), right_edge)

            placed = fit_models(name, suffix if run_provider else 0)
            if run_provider:
                # As on a chat row, the provider goes before a model does.
                whole = row_name_layout(row, shown, name_room + suffix - len(tag))
                alone = fit_models(whole, 0)
                if model_span(alone[1]) > model_span(placed[1]):
                    placed, name, run_provider = alone, whole, ""
            label_x, run_segments = placed
        note = run_suffix = ""
        note_offset = len("halted") + 2
        suffix_x = row_name_x + sum(map(cell_width, name))
        if run_provider:
            suffix_x += 1 + sum(map(cell_width, run_provider))
        if a_run and label_x is not None:
            fields_edge = right_edge - model_span(run_segments)
            occupied = len(label)
            if section == "finished":
                total, percent = record.get("figures") or (None, None)
                percent = fmt_percent(percent)
                tokens = Usage(total).compact() or UNKNOWN_FIGURE
                padded = f"{percent:>5}  {tokens:>6}"
                figures = (padded, f"{percent}  {tokens}", tokens, percent) if i in marks else (padded,)
                figure_min = label_x + (len(label) + 2 if i in marks else 8)
                for figure in figures:
                    figure_x = right_edge - len(figure)
                    if figure_x > figure_min:
                        run_segments = [(figure, muted)]
                        fields_edge = figure_x
                        occupied = max(occupied, figure_min - label_x + 1)
                        break
                note = finished_note(record, fields_edge - label_x - note_offset - 2)
                if note:
                    occupied = note_offset + len(note)
            hint = row_hint(section, row, record, pages) if chosen else ""
            if width < ROW_HINT_WIDTH and hint and label_x + occupied + len(hint) + 3 < fields_edge:
                occupied += len(hint) + 2
            # Use spare cells only after choosing the existing status, figures and model fields.
            last_status_x = max(label_x, fields_edge - occupied - 2)
            if runs_tree:
                name = row_name_layout(row, shown, max(name_room, last_status_x - row_name_x - 2))
                label_x = max(label_x, row_name_x + sum(map(cell_width, name)) + 2)
            else:
                run_suffix = run_name_suffix(record.get("card_ids", ()), last_status_x - suffix_x - 2 - len(tag))
            if run_suffix:
                label_x = max(label_x, suffix_x + sum(map(cell_width, run_suffix)) + len(tag) + 2)
        hint = row_hint(section, row, record, pages) if chosen and (label_x is not None or section == "agents") else ""
        hide_figure = hide_label = hide_model = hide_age = overlay = False
        if label_x is not None:
            label_x, age_x = chat_columns.get(i, (label_x, label_x - age_width))
            if hint and section == "agents" and width < ROW_HINT_WIDTH:
                spot = chat_hint_spot(hint, label_x, label, age_x if age_width and i in ages else None, right_edge,
                                      agent_figures[i][0] if i in agent_figures else None,
                                      chat_models[i][0] if i in chat_models else None)
                hide_figure, hide_label, hide_model, hide_age = spot[1:]
                overlay = spot.x is None
            if age_width and i in ages and not hide_age:
                stamp = ages[i] or "—"
                if i in chat_columns:
                    put(y, age_x + 6 - len(stamp), stamp, muted)
                else:
                    put(y, age_x, stamp.rjust(6), muted)
            if i in chat_models and not hide_model:
                model_x, model = chat_models[i]
                put(y, model_x, model, muted | (ink if chosen else 0))
            if not hide_label:
                put(y, label_x, label, state_ink)
        text_end = label_x + len(label) if label_x is not None else 0
        if note:
            note_x = label_x + note_offset
            put(y, note_x, note, muted)
            text_end = note_x + len(note)
        figure = None if hide_figure else agent_figures.get(i)
        if figure or run_segments:
            text_end, right_edge = paint_trailing_fields(put, y, width, text_end, right_edge, figure, run_segments)
        if provider:
            source = record.get("source") or ""
            put(y, provider_x, provider, palette.get(("provider", source), muted))
        chat_x, chat_word = chat_providers.get(i, (0, ""))
        if chat_word and not (overlay and right_edge - len(hint) - 1 < chat_x + cells(chat_word)):
            put(y, chat_x, chat_word, palette.get(("provider", record.get("source") or ""), muted))
        name_ink = row_ink(row, palette)
        if name:
            put(y, row_name_x, name.rstrip(), name_ink | (ink if chosen else 0))
            if not tag and name.endswith(f"({row['line']}) {row['hop']}"):
                paint_hop(put, y, row_name_x + sum(map(cell_width, name)), row, muted)
        if run_provider:
            after_name = row_name_x + sum(map(cell_width, name)) + 1
            put(y, after_name, run_provider, palette.get(("provider", source), muted))
        if run_suffix:
            put(y, suffix_x, run_suffix, muted if len(record["card_ids"]) > 1 else name_ink | (ink if chosen else 0))
        if tag:
            tag_x = suffix_x + sum(map(cell_width, run_suffix))
            put(y, tag_x, tag.rstrip(), name_ink | (ink if chosen else 0))
            paint_hop(put, y, tag_x + len(tag), row, muted)
        # Say what Enter does in the room after the row's own text, never over a figure.
        if width >= ROW_HINT_WIDTH and chosen and label_x is not None:
            if a_run:
                paint_row_hints(put, y, width, "", hint, x=text_end, edge=right_edge)
            elif section == "agents":
                arrows = chat_arrows(can_preview, preview_open, hint_view, repo_view)
                paint_chat_hints(put, y, width, text_end, right_edge, row, record, pages,
                                 arrows, chat_hint, row_prompt)
        elif overlay or (hint and section == "agents" and label_x is None):
            # Nothing gives enough room, so the hint covers the end of the row.
            hint_x = max(row_name_x + 1, right_edge - len(hint))
            put(y, hint_x - 1, " " + hint, muted)
        elif hint and (section == "agents" or text_end + 2 + len(hint) < right_edge - 1):
            hint_x = age_x if hide_age else chat_models[i][0] if hide_model else label_x if hide_label else text_end + 2
            put(y, hint_x, hint, muted)
            hints_end = hint_x + len(hint)
            if section == "agents" and (can_preview or repo_view or chat_hint):
                first_field = min(age_x, chat_models[i][0]) if i in chat_models else age_x
                for start, extra in chat_actions(
                        chat_x + cells(chat_word) if chat_word else suffix_x, first_field, hint_x + len(hint), right_edge,
                                                 pages, chat_arrows(can_preview, preview_open, hint_view, repo_view),
                                                 bool(row.get("tmux")), show_chat=bool(chat_hint)):
                    put(y, start, extra, muted)
                    hints_end = max(hints_end, start + cells(extra))
            pane_hint = numbered_pane_hint(row, hints_end, right_edge) if page == section == "agents" else None
            if pane_hint:
                put(y, *pane_hint, muted)
        if capture is not None:
            prompt_placed = capture.paint(screen, row_prompt, max(1, width - 1), ink)
            capture = None
        y = faint_rules(i, paint_inline(put, y + 1, branch_x, width, inline.get(i, ()), palette)
                        + int(gapped and i in inline))
    # The keys sit right under the list, so the detail and preview start below them.
    if content:
        paint_detail(put, end + reserved, width, content)
    if row_prompt and not prompt_placed:
        message = row_prompt
    if footer:
        if not rows:
            keys = "m:manage r/a q"
        elif selected_page in ("runs", "finished"):
            fold = run_expanded(pages, records.get(rows[selected]["key"], {}))
            keys = ("↵ fold" if fold else "↵ cards") + ("  m:manage r/a q" if width >= 22 else " m r/a q")
        elif selected_page == "cards":
            keys = "↵ open card  " + ("v vim  " if card_viewer() else "") + "← fold run  q"
        elif selected_page == "seats":
            keys = "↵ activity  ← fold run  q"
        elif selected_page == "failures":
            keys = "Esc back · PgUp/PgDn scroll" if failure_scroll is not None else "↵ inspect failure"
        elif selected_page == "repo_group":
            keys = "↵ expand" if rows[selected]["folded"] else "↵ fold"
        elif not rows[selected].get("tmux"):
            can_open = reopen_identity(records.get(rows[selected]["key"], {}))
            keys = ("↵ tmux" if can_open else "no tmux pane") + "  m:manage r/a q"
        else:
            keys = (("↵split n r/a m q" if width < 22 else "↑↓ ↵split n:popup m:manage r/a q")
                    if pages.get("split_agents") else
                    ("↵jump n r/a m q" if width < 22 else "↑↓ ↵jump n:split m:manage r/a q"))
        if can_preview:
            toggle = chat_arrows(True, preview_open, hint_view, repo_view)[0]
            keys = f"{toggle}  ? Help  {keys if width >= 56 else ('↵split n m q' if pages.get('split_agents') else '↵jump n m q')}"
        else:
            keys = "? Help  " + keys
        if not autometta_available:
            keys = keys.replace("r/a ", "").replace(" r/a", "")
        if page == "agents" and no_tmux_hint and width >= 64:
            keys = f"{no_tmux_hint}  {keys}"
        elif page == "agents" and no_tmux_hint:
            # Narrow footers keep u, which the arrows' obvious hint makes room for.
            compact = "u:hide" if "hide" in no_tmux_hint else "u:+" + no_tmux_hint.split()[-1]
            keys = keys.replace("↑↓ ", "").replace("? Help  ", f"? Help  {compact}  ", 1)
        if page == "agents" and restore_hint and width >= 64:
            keys = f"{restore_hint}  {keys}"
        lines = (footer_lines(1 + int(two_rows), can_preview) if failure_scroll is None else []) or [keys]
        for y, line in enumerate(lines, end + reserved - len(lines)):
            put(y, 0, line, muted)
    if feeding and content:
        focus = rows[selected] if selected_page == "agents" else None
        activity.shown = paint_feed(put, end + reserved + 1 + (feed_detail or len(content)), height - int(bool(footer and (message or notice))),
                                    width, activity, feed_rows, palette, focus=focus,
                                    records=records, pages=pages, can_preview=can_preview)
    if footer and (message or notice):
        # A message keeps the pane's last line, under the detail or preview.
        put(height - 1, 0, message or notice, ink)
    if preview is not None:
        top = height - preview_height
        geometry = (top, height, width) if preview_height else None
        if geometry != preview.get("geometry"):
            screen.clearok(True)
            preview.clear()
            preview["geometry"] = geometry
    screen.refresh()
    if preview is not None and preview_height:
        # Leave the last line to a message.
        rows_shown = preview_height - bool(footer and (message or notice))
        preview["rows"] = paint_window(window["windows"].values(), os.environ.get("TMUX_PANE"),
                                       top, rows_shown, width, preview.get("rows", {}))
    return hits, tabs, can_preview


def card_path(target, row):
    """The card file behind a card row, or None when the run or row names none."""
    if target and target[0] and row.get("path"):
        return Path(target[0]) / row["path"]
    return None


UNKNOWN_FIGURE = "—"


def fmt_tokens(value):
    return str(value) if value is not None else UNKNOWN_FIGURE


def fmt_percent(value):
    return f"{value}%" if value is not None else UNKNOWN_FIGURE


CARD_STATES = {
    "completed": ("done", "✓", curses.COLOR_GREEN),
    "awaiting": ("awaiting", "!", curses.COLOR_YELLOW),
    "in progress": ("running", "○", curses.COLOR_WHITE),
    "pending": ("pending", "·", curses.COLOR_WHITE),
    "failed": ("failed", "✗", curses.COLOR_RED),
    "verifier failed": ("rejected", "✗", curses.COLOR_RED),
    "stalled": ("stalled", "!", curses.COLOR_YELLOW),
}
CARD_COLUMNS = ("stage", "status", "try", "worker", "verifier", "tokens", "est")
RIGHT_ALIGNED = {"try", "tokens", "est"}
CARD_SEATS = ("worker", "verifier")
CARD_ACCOUNTING = ("est", "tokens")
CARD_INDENT = 4  # marker, space, symbol, space
# The words that say what a figure is, written in its cell: (before, after).
# As the pane narrows they give way in this order, before any figure does.
CARD_LABELS = {"try": ("try ", ""), "est": ("", " est")}


def card_status(card, live=None):
    """(label, symbol, colour) for a card: its live dispatch as on the main list, then its queue state."""
    if live in STATES:
        return STATES[live]
    state = card["state"] or ""
    return CARD_STATES.get(state, (state, "·", curses.COLOR_WHITE))


def card_try(card):
    attempts = card.get("attempts") or 0
    if not attempts:
        return UNKNOWN_FIGURE
    return f"{attempts}/{card['ceiling']}" if card.get("ceiling") else str(attempts)


def card_cells(card, live=None):
    return dict(stage=card["id"], status=card_status(card, live)[0], **{"try": card_try(card)},
                worker=card.get("worker") or "", verifier=card.get("verifier") or "",
                tokens=Usage(card["total"]).compact() or UNKNOWN_FIGURE, est=fmt_percent(card["percent"]))


def seat_states(card, live=None):
    """(worker, verifier) as "active", "done", "pending" or None, for colouring each model."""
    if card["state"] in ("completed", "awaiting"):
        return "done", "done"
    if live in ("worker", "fixer"):
        return "active", None
    if live in ("verifier", "referee"):
        return "done", "active"
    if card["state"] == "pending":
        return "pending", "pending"
    return None, None


class CardLayout(list):
    def __init__(self, columns, *, compact=False, labelled=()):
        super().__init__(columns)
        self.compact = compact
        self.labelled = frozenset(labelled)


def labelled_cells(cells, columns=CARD_LABELS):
    """The cells with each known figure's label written beside it, for the named columns."""
    named = dict(cells)
    for column in columns:
        before, after = CARD_LABELS[column]
        if cells[column] != UNKNOWN_FIGURE:
            named[column] = before + cells[column] + after
    return named


def preferred_card_seat(cells, live):
    active = SEAT_OF_ROLE.get(live)
    if active and cells[active]:
        return active
    return next((seat for seat in CARD_SEATS if cells[seat]), None)


def card_model_cells(cells, live, compact):
    seats = {seat: compact_model(cells[seat]) if compact else cells[seat] for seat in CARD_SEATS}
    preferred = preferred_card_seat(cells, live)
    seats["seat"] = f"{preferred[0].upper()}: {seats[preferred]}" if preferred else ""
    return seats


def card_layout(cards, live, width, *, stage_names=()):
    """Share column widths and label style across every unfolded run at this pane width."""
    cells = [card_cells(card, live.get(card["id"])) for card in cards]
    roles = [live.get(card["id"]) for card in cards]
    widths = {column: max([1] + [sum(map(cell_width, cell[column])) for cell in cells])
              for column in CARD_COLUMNS}
    bare = {column: widths[column] for column in CARD_LABELS}
    labelled = list(CARD_LABELS)
    for column in CARD_LABELS:
        widths[column] = max([1] + [sum(map(cell_width, labelled_cells(cell)[column])) for cell in cells])
    shown = [column for column in CARD_COLUMNS
             if column not in CARD_SEATS or any(cell[column] for cell in cells)]
    stage_goal = widths["stage"]
    gap = 2
    compact = False

    def span():
        return CARD_INDENT + sum(widths[column] for column in shown) + gap * (len(shown) - 1)

    def measure_seats():
        models = [card_model_cells(cell, role, compact) for cell, role in zip(cells, roles)]
        for column in (*CARD_SEATS, "seat"):
            widths[column] = max([1] + [sum(map(cell_width, model[column])) for model in models])

    # A label gives way before any figure, model or stage name does.
    widest_name = max((sum(map(cell_width, printable(name))) for name in stage_names), default=0)
    widths["stage"] = max(stage_goal, min(widest_name, 30))
    while labelled and span() > width:
        column = labelled.pop(0)
        widths[column] = bare[column]
    widths["stage"] = min(stage_goal, 30)
    if span() > width:
        for column in (*CARD_ACCOUNTING, "try"):
            if not any(cell[column] != UNKNOWN_FIGURE for cell in cells):
                shown.remove(column)
    if span() > width:
        compact = True
        measure_seats()
    if span() > width:
        gap = 1
    for column in CARD_ACCOUNTING:
        if span() > width and column in shown:
            shown.remove(column)

    # Keep stage IDs at their full width when dropping accounting frees enough room.
    stage_width = widths["stage"]
    widths["stage"] = max(min(20, stage_width), stage_width - max(0, span() - width))
    if span() > width and all(seat in shown for seat in CARD_SEATS):
        preferred = {preferred_card_seat(cell, role) for cell, role in zip(cells, roles)} - {None}
        shown = [column for column in shown if column not in CARD_SEATS]
        shown.append(next(iter(preferred)) if len(preferred) == 1 else "seat")

    # Try a shorter stage before giving up the last seat or the attempt count.
    widths["stage"] = max(min(12, stage_width), widths["stage"] - max(0, span() - width))
    for column in ("seat", *CARD_SEATS, "try"):
        if span() > width and column in shown:
            shown.remove(column)

    stage_goal = max(stage_goal, min(widest_name, 30))
    widths["stage"] = max(1, min(stage_goal, widths["stage"] + width - span()))
    layout, x = [], CARD_INDENT
    for column in shown:
        layout.append((column, x, widths[column]))
        x += widths[column] + gap
    return CardLayout(layout, compact=compact, labelled=labelled)


def aligned(column, text, size):
    return text.rjust(size) if column in RIGHT_ALIGNED else fit(text, size)


def edge_card_columns(layout, room, card, live):
    """Keep shared column starts where possible while reserving the full scroll marker."""
    columns = [(column, x, min(size, room - x)) for column, x, size in layout
               if x < room and (column == "stage" or x + size <= room)]
    active = SEAT_OF_ROLE.get(live)
    seats = [(column, x, size) for column, x, size in layout if column in CARD_SEATS]
    if active and any(column == active for column, _, _ in seats):
        if not any(column == active for column, _, _ in columns):
            label = card_model_cells(card_cells(card, live), live, compact=True)["seat"]
            width = sum(map(cell_width, label))
            start = seats[0][1]
            if label and start + width <= room:
                columns = [(column, x, size) for column, x, size in columns if x < start]
                return CardLayout([*columns, ("seat", start, width)], compact=True, labelled=layout.labelled)
    return CardLayout(columns, compact=layout.compact, labelled=layout.labelled)


def shown_card_cells(card, live, layout):
    """A card's cells as this layout writes them: labelled figures, and models as short as it needs."""
    cells = card_cells(card, live)
    shown = labelled_cells(cells, layout.labelled)
    shown.update(card_model_cells(cells, live, layout.compact))
    return shown


def card_row_text(card, marker, width, live=None, layout=None):
    if layout is None:
        layout = card_layout([card], {card["id"]: live}, width)
    cells = shown_card_cells(card, live, layout)
    line = f"{marker} {card_status(card, live)[1]} "
    for column, x, size in layout:
        gap = x - sum(map(cell_width, line))
        line += " " * max(0, gap) + aligned(column, cells[column], size)
    return line.rstrip()


def paint_card_row(screen, y, x, card, marker, room, live, layout, palette, emphasis, hint="", *, width=0, viewer=False):
    """One card row at (y, x), as it hangs under its run on the main list and the Runs page."""
    cells = card_cells(card, live)
    _, symbol, colour = card_status(card, live)
    seat_ink = {"active": palette.get(curses.COLOR_BLUE, curses.A_BOLD),
                "done": palette.get(curses.COLOR_GREEN, 0), "pending": curses.A_DIM, None: 0}
    worker, verifier = seat_states(card, live)
    inks = dict(status=palette.get(colour, 0), worker=seat_ink[worker], verifier=seat_ink[verifier])
    inks["seat"] = inks.get(preferred_card_seat(cells, live), 0)
    figures = cells
    cells = shown_card_cells(card, live, layout)
    text = fit(card_row_text(card, marker, room, live, layout), room)
    screen.addstr(y, x, text, emphasis)
    if room > 3:
        screen.addstr(y, x + 2, symbol, palette.get(colour, 0) | curses.A_BOLD)
    for column, cx, size in layout:
        if column in inks and cx < room:
            cell = fit(aligned(column, cells[column], size), room - cx).rstrip()
            if cell:
                screen.addstr(y, x + cx, cell, inks[column] | emphasis)
        if column in layout.labelled and figures[column] != UNKNOWN_FIGURE and cx + size <= room:
            before, after = (word.strip() for word in CARD_LABELS[column])
            end = x + cx + size
            if before:
                screen.addstr(y, end - sum(map(cell_width, cells[column])), before, curses.A_DIM | emphasis)
            if after:
                screen.addstr(y, end - len(after), after, curses.A_DIM | emphasis)
    if hint and width >= ROW_HINT_WIDTH:
        paint_row_hints(screen.addstr, y, width, text, "↵ open card", "v vim" if viewer else "", "← fold run",
                        x=x, edge=x + room)
    elif hint:
        hint_x = sum(map(cell_width, text)) + 2
        if hint_x + len(hint) <= room:
            screen.addstr(y, x + hint_x, hint, curses.A_DIM)


def paint_orchestrator_row(put, y, x, row, age, room, layout, style):
    """Place the chat in the card columns, keeping room for its role and chat status."""
    label, symbol, _ = STATES.get(row["status"], UNKNOWN)
    role = "orchestrator"
    suffix = f"{age}  {label}" if age else label
    if row["listening"] is False:
        suffix = "not listening"
        style |= curses.A_DIM

    _, stage_x, stage_width = layout[0]
    _, status_x, _ = layout[1]
    suffix_x = max(stage_x, room - len(suffix))
    role_x = min(status_x, max(stage_x, suffix_x - len(role) - 1))
    if x + room >= ROW_HINT_WIDTH - 1:
        suffix_x = min(suffix_x, role_x + len(role) + 2)
    name_room = min(stage_width, role_x - stage_x - 1)

    put(y, x + 2, symbol, style)
    if name_room > 0:
        put(y, x + stage_x, name_layout(printable(row["name"]), name_room), style)
    put(y, x + role_x, role, style, limit=suffix_x - role_x - 1)
    put(y, x + suffix_x, suffix, style, limit=room - suffix_x)


ATTACH_ALL = "Shift+N:attach all"


FOLD_KEYS = "+▾ -▸"


def fold_hint(pages, repo_view, room):
    """The + and - keys as glyphs: + opens every live branch, - folds them all."""
    return FOLD_KEYS if (repo_view or pages.get("runs")) and cells(FOLD_KEYS) <= room else ""


def attach_hint(pages, room, autometta_available):
    if not any(chat.get("tmux") for chat in pages["agents"]):
        return ""
    tabs = f"  r:runs {len(pages['runs'])}  a:alerts  o:notices" if autometta_available else ""
    return fullest_footer(room - len(tabs), ATTACH_ALL, "N:attach all", "N:tile", "")


def chat_arrows(can_preview, preview_open, view, tree):
    """Full and compact hints for actions that change the selected chat's view."""
    if can_preview and preview_open:
        if view == "feed":
            return "← latest (all)", "← latest"
        if view == "inline":
            return "← inline", "← inline"
        return "← hide preview", "← hide"
    left = "← repo" if tree else ""
    if not can_preview:
        return left, left
    right = {"chat": "→ live chat", "off": "→ preview"}.get(view, "→ chat detail")
    return (f"{left} {right}", "←repo →detail") if tree else (right, "→ detail")


def repo_arrows(row, runs_tree):
    if row["folded"]:
        return ("→ expand",)
    return "← fold", "→ first run" if runs_tree else "→ first chat"


def paint_chat_hints(put, y, width, text_end, edge, row, record, pages, arrows, chat_hint, prompt):
    attached = bool(row.get("tmux"))
    pane = ("n popup" if pages.get("split_agents") else "[n]ew") if attached else ""
    end = paint_row_hints(put, y, width, "", enter_hint("agents", row, record, pages), pane,
                          "[c]hat" if chat_hint else "", "z:zoom" if attached else "", arrows[0],
                          "m manage" if attached else "", x=text_end, edge=edge, prompt=prompt)
    if end is not None:
        numbered_hint = numbered_pane_hint(row, end, edge)
        if numbered_hint:
            put(y, *numbered_hint, curses.A_DIM)


def chat_actions(name_end, first_field, enter_end, right_edge, pages, arrows, attached, *, show_chat=False):
    """Use the wider of the name gap and the space after Enter before shortening the arrows."""
    room = first_field - name_end - 4
    pane = "[n]ew" if attached and not pages.get("split_agents") else ""
    if pane and enter_end + 2 + len(pane) < right_edge:
        yield enter_end + 2, pane
        enter_end += 2 + len(pane)
        pane = ""
    full, short = arrows
    manage = "m manage" if attached else ""
    chat = "[c]hat" if show_chat else ""
    tail_room = right_edge - enter_end - 3
    if cells(hint_line(pane, full)) <= room:
        if chat and len(chat) <= tail_room:
            yield enter_end + 2, chat
            chat = ""
        extra = fullest_footer(room, hint_line(pane, full, chat, manage), hint_line(pane, full, chat),
                               hint_line(pane, full))
    else:
        tail = fullest_footer(tail_room, full, short, "")
        if tail:
            if chat and (cells(hint_line(chat, tail)) <= tail_room or len(chat) > room):
                combined = fullest_footer(tail_room, hint_line(chat, full), hint_line(chat, short), "")
                if combined:
                    tail, chat = combined, ""
            yield enter_end + 2, tail
            extra = fullest_footer(room, hint_line(pane, chat), pane, "")
        else:
            extra = fullest_footer(room, hint_line(pane, short, chat), hint_line(pane, short), pane or short, chat, "")
    if extra:
        yield name_end + 2, extra


def row_hint(section, row, record, pages):
    """The hint beside the selected row: what Enter does, plus n when it opens the popup."""
    hint = enter_hint(section, row, record, pages)
    if section == "agents" and row.get("tmux") and pages.get("split_agents"):
        return f"{hint}  n popup"
    return hint


def enter_hint(section, row, record, pages):
    """What Enter does on the selected row, shown dimmed beside it."""
    if section == "agents":
        if row.get("tmux"):
            return "↵ split" if pages.get("split_agents") else "↵ jump"
        return "↵ tmux" if reopen_identity(record) else ""
    if section in ("runs", "finished"):
        return "↵ fold" if run_expanded(pages, record) else "↵ cards"
    return ""


def fullest_footer(room, *tiers):
    """The first of `tiers`, fullest first, that fits in `room` cells; else the last, the most compact."""
    return next((tier for tier in tiers if sum(map(cell_width, tier)) <= room), tiers[-1])


def hint_line(*hints):
    return "  ".join(hint for hint in hints if hint)


def view_hints(page, autometta_available, tree=None):
    """The page-switching keys, which the list heading also shows."""
    hints = [("t:flat" if tree else "t:tree") if tree is not None else ""]
    if autometta_available:
        hints += ["r:agents" if page == "runs" else "r:runs", "a:agents" if page == "alerts" else "a:alerts",
                  "o:agents" if page == "notices" else "o:notices"]
    return hints


# Rank orders the footer's keys: the lowest-ranked shorten first, then go, as the pane narrows.
FOOTER_TWO_ROWS_HEIGHT = 20


@lru_cache(maxsize=8192)
def cells(text):
    return sum(map(cell_width, text))


def pack_hints(room, hints, rows=1):
    """Lay out (text, rank, short[, short_rank]) hints in their order on at most `rows` lines of `room` cells.

    Until the rest fit, the lowest-ranked step is taken: a hint takes its short form at its
    short_rank (its rank by default) and is left out at its rank. A narrow footer so keeps
    whole keys rather than cutting one in half."""
    return list(packed_hints(room, tuple(map(tuple, hints)), rows))


@lru_cache(maxsize=1024)
def packed_hints(room, hints, rows):
    hints = [[text, rank, short, short_rank[0] if short_rank else rank]
             for text, rank, short, *short_rank in hints if text]

    def lines():
        laid = []
        for text, *_ in hints:
            if laid and cells(laid[-1]) + 2 + cells(text) <= room:
                laid[-1] += "  " + text
            else:
                laid.append(text)
        return laid

    while hints:
        laid = lines()
        if len(laid) <= rows and all(cells(line) <= room for line in laid):
            return laid
        steps = [(hint[3], 1, index) for index, hint in enumerate(hints) if hint[2] and hint[2] != hint[0]]
        steps += [(hint[1], 0, index) for index, hint in enumerate(hints)]
        _, shorten, index = max(steps)
        if shorten:
            hints[index][0] = hints[index][2]
        else:
            del hints[index]
    return []


def stacked_hints(room, hints, rows=1):
    """The footer on at most `rows` lines, the last one as a single-row footer would show it.

    Keys that did not fit there go on the line above, so the bottom line always holds the
    most important ones."""
    bottom = pack_hints(room, hints)
    shown = set(bottom[0].split("  ")) if bottom else set()
    left = [hint for hint in hints if hint[0] and hint[0] not in shown and not (hint[2] and hint[2] in shown)]
    above = pack_hints(room, left) if rows > 1 and left else []
    return above + bottom


def footer_hints(page, section, row, record, pages, *, can_open, viewer, can_preview, preview_open, autometta_available,
                 no_tmux_hint, restore_hint, tree, wide=True, activity_view="off",
                 chat_hint=""):
    """Every key that acts on the selected row, as (text, rank, short) in footer order.

    Below 64 columns the restore count is left out, as the compact footer always has."""
    if section in ("runs", "finished"):
        fold = run_expanded(pages, record)
        row_keys = [("↵ fold" if fold else "↵ cards", 0, ""), ("← fold" if fold else "", 1, "")]
    elif section == "cards":
        row_keys = [("↵ open card", 0, ""), ("v vim" if viewer else "", 2, ""), ("← fold run", 2, "")]
    elif section == "seats":
        row_keys = [("↵ activity", 0, ""), ("← fold run", 2, "")]
    elif section == "failures":
        row_keys = [("↵ inspect failure", 0, "↵ inspect")]
    elif section == "repo_group":
        row_keys = [("↵ expand" if row.get("folded") else "↵ fold", 0, "")]
        row_keys.extend((label, 2, "") for label in repo_arrows(row, page == "runs"))
    elif section == "agents":
        attached = bool(row.get("tmux"))
        enter = enter_hint(section, row, record, pages) if attached else ("↵ tmux" if can_open else "no tmux pane")
        arrows, short = chat_arrows(can_preview, preview_open, activity_view, "agent_rows" in pages)
        row_keys = [(enter, 0, ""), (arrows, 0, short if activity_view != "off" else "", 1)]
        if attached:
            pane_rank = 1 if chat_hint else 0
            row_keys.append(("n:popup", pane_rank, "") if pages.get("split_agents")
                            else ("n:new pane", pane_rank, "n:pane", 4))
            row_keys.append(("z:zoom", 5, ""))
    else:
        row_keys = []
    agents = page == "agents"
    no_tmux = "u:hide" if "hide" in no_tmux_hint else "u:+" + no_tmux_hint.split()[-1] if no_tmux_hint else ""
    views = [view for view in view_hints(page, autometta_available) if view]
    return [(restore_hint if agents and wide else "", 0, ""), (no_tmux_hint if agents else "", 1, no_tmux),
            ("? Help", 0, "?", 1 if chat_hint else 0), ("↑↓ move" if section else "", 5, ""), *row_keys,
            (("t:flat" if tree else "t:tree") if tree is not None else "", 1, ""),
            (chat_hint, 0, CHAT_SHORT_HINTS[activity_view == "chat"], 2),
            (ATTACH_ALL if agents and any(chat.get("tmux") for chat in pages.get("agents", ()))
             else "", 4, "N:attach all"),
            ("- fold all, + expand live" if agents and (tree or pages.get("runs")) else "", 5, FOLD_KEYS),
            ("m:manage sessions" if agents else "m:manage", 3, "m:manage", 6), ("s:saved chats" if agents and not restore_hint else "", 3, "s:saved", 6),
            ("3G row 3" if section else "", 5, ""), ("Esc back" if not agents else "", 1, "Esc"),
            ("  ".join(views), 2, "/".join(view[0] for view in views), 6), ("q:quit", 1, "q", 6)]


RECENT_RUN_HOURS = 6


def recent_finished(pages, records, now):
    """Finished runs that ended in the last RECENT_RUN_HOURS hours, which Agents keeps below the live ones."""
    since = now - timedelta(hours=RECENT_RUN_HOURS)
    return [row for row in pages.get("finished", ())
            if (records.get(row["key"], {}).get("finished") or since) > since]


def unfold_new_live_runs(pages, records, expanded, seen_live):
    """Open the cards of runs that have just gone live, and fold runs that have just finished.

    Returns the live runs now seen. A live run the user folds stays folded."""
    live = {ident for ident in (run_ident(records, row) for row in pages["runs"]) if ident[0]}
    expanded.update(live - seen_live)
    expanded.difference_update(seen_live - live)
    return live


def fold_all(tree, expanded, pages, records, row, section, *, opening):
    """Open or close every repo heading and run at once.

    Opening unfolds the live runs only: a finished run's cards are read when it is opened, and
    there can be hundreds of them. Returns the row to select when closing hides the selected one."""
    if opening:
        tree.closed.clear()
        expanded.update(ident for ident in (run_ident(records, run) for run in pages["runs"]) if ident[0])
        return None
    expanded.clear()
    if tree.active:
        tree.closed.update(tree.first)
    if row is None or section == "repo_group":
        return None
    if tree.active and row["key"] in tree.parents:
        return tree.parents[row["key"]]
    ident = row_run(records, row, section)
    if ident is None or section in ("runs", "finished"):
        return None
    return next((run["key"] for run in pages["runs"] + pages.get("finished", [])
                 if run_ident(records, run) == ident), None)


def run_expanded(pages, record):
    ident = record.get("repo"), record.get("run_id")
    return any(card["target"][:2] == ident for card in pages.get("tree", ()))


def run_ident(records, row):
    """(repo, run_id) for a run row: stable while its dispatches come and go."""
    record = records.get(row["key"], {})
    return record.get("repo"), record.get("run_id")


def live_cards(pages, records, target):
    """{stage: status} for a run's live dispatches, the status its row shows on the main list.

    A run is its repo and run id together: two repos may each have a run of the same id.
    """
    return {records[run["key"]].get("stage"): run["status"] for run in pages["runs"]
            if not run.get("waiting") and run_ident(records, run) == tuple(target[:2])}


def card_tree(pages, records, run_row):
    """The rows that unfold beneath a run, live or finished: its cards in queue order, each
    with the status its dispatch shows while one is running."""
    repo, run_id = run_ident(records, run_row)
    target = (repo, run_id, run_row["name"])
    live = live_cards(pages, records, target)
    cards = run_card_rows(Path(repo), run_id)[0] if repo else []
    rows = []
    for card in cards:
        key = ("card", (repo, run_id, card["id"]))
        rows.append(dict(card, key=key, section="cards", target=target, name=card["id"], status="",
                         live=live.get(card["id"])))
        rows.extend(card_seats(pages, records, target, card["id"], key))
    return rows


SEAT_TITLES = {"worker": "Worker", "verifier": "Verifier", "fixer": "Fixer", "referee": "Referee"}


def card_seats(pages, records, target, card_id, card_key):
    """A row for each live dispatch on the card whose chat was matched, in dispatch order.

    A seat's key holds its card's, so a seat that has gone can hand the selection to its card."""
    chats = {row["key"]: row for row in pages.get("all_agents", pages["agents"])}
    seats = []
    for run in pages["runs"]:
        record = records.get(run["key"], {})
        if run.get("waiting") or record.get("stage") != card_id or run_ident(records, run) != tuple(target[:2]):
            continue
        matched = [key for key in record.get("chats", ()) if key in chats]
        # Of several matched chats, prefer one whose transcript can be read.
        chat_key = next((key for key in matched if reopen_identity(records.get(key, {}))), matched[0] if matched else None)
        if chat_key is None:
            continue
        key = ("seat", card_key, run["key"])
        records[key] = records.get(chat_key, {})
        seats.append(dict(key=key, section="seats", target=target, card=card_id, role=record.get("role"),
                          name=STATES.get(record.get("role"), UNKNOWN)[0], status=chats[chat_key]["status"]))
    return seats


def seat_card_key(key):
    """The card a seat row hangs under, for a seat key; else None."""
    return key[1] if isinstance(key, tuple) and len(key) == 3 and key[0] == "seat" else None


def paint_seat_row(put, y, x, row, record, now, room, layout, palette, emphasis, hint="", *, width=0):
    """A live seat beneath its card: its role, then its chat's provider, age and status while they fit."""
    label, _, colour = STATES.get(row["role"], UNKNOWN)
    status, _, status_colour = STATES.get(row["status"], UNKNOWN)
    source = record.get("source") or ""
    segments = [("└ " + label, palette.get(colour, 0) | emphasis),
                (PROVIDERS.get(source, source), palette.get(("provider", source), curses.A_DIM)),
                (list_age(record.get("last_activity"), now), curses.A_DIM),
                (status, palette.get(status_colour, 0))]
    if width < ROW_HINT_WIDTH:
        segments.append((hint, curses.A_DIM))
    seat_x = (layout[0][1] if layout else CARD_INDENT) + 2
    for text, style in segments:
        if not text:
            continue
        size = cells(text)
        if seat_x + size > room:
            return
        put(y, x + seat_x, text, style)
        seat_x += size + 2
    if hint:
        paint_row_hints(put, y, width, "", hint, "← fold run", x=x + seat_x - 2, edge=x + room)


def seat_detail_lines(row, record, width, limit, palette):
    """The selected seat: its role and card, its chat's model and state, then its latest reply."""
    source = record.get("source") or ""
    speaker = PROVIDERS.get(source, source)
    title = f"{SEAT_TITLES.get(row['role'], row['name'])} · {row['card']}"
    meta = " · ".join(filter(None, (speaker, session_model(record), age(record.get("last_activity")),
                                    STATES.get(row["status"], UNKNOWN)[0])))
    lines = [(line, curses.A_BOLD) for line in wrap_detail(title, width, 1)]
    meta = [(line, curses.A_DIM) for line in wrap_detail(meta, width, words=True)]
    identity = reopen_identity(record)
    reply = tidy_turn(last_reply(identity)) if identity else ""
    if not reply:
        return [*lines, *meta, ("No reply yet · ↵ shows recent activity", curses.A_DIM)][:limit]
    label = (speaker or "Reply", curses.A_BOLD)
    if ("provider", source) in palette:
        label += ((speaker, palette["provider", source] | curses.A_BOLD),)
    # In a short pane the reply keeps a line before the model and state, then before its label.
    heading = [*lines, *meta, label]
    if limit - len(heading) < 1:
        heading = [*lines, label]
    if limit - len(heading) < 1:
        heading = lines
    return [*heading, *((line, 0) for line in turn_paragraphs(reply, width, limit - len(heading)))][:limit]


def seat_activity_lines(items, width, palette, source):
    """A seat's recent replies as wrapped paragraphs and each tool call on one line, newest last."""
    width = max(1, width)
    tool_ink = palette.get(("provider", source), curses.A_DIM)
    lines = []
    for item in items:
        if item[0] == "tool":
            _, name, argument = item
            lines.append((fit(f"• {name}  {argument}".rstrip(), width), tool_ink))
            continue
        if lines:
            lines.append(("", 0))
        for paragraph in tidy_turn(item[1]).splitlines():
            lines.extend((line, 0) for line in wrap_detail(paragraph, width, words=True) or [""])
    return lines or [("No recent activity in this chat's transcript", curses.A_DIM)]


def seat_view(row, record):
    """What the activity page needs from a seat row, kept while the seat itself comes and goes."""
    source = record.get("source") or ""
    model = session_model(record)
    title = " · ".join(filter(None, (f"{SEAT_TITLES.get(row['role'], row['name'])} · {row['card']}",
                                     PROVIDERS.get(source, source), model)))
    return dict(key=row["key"], title=title, source=source, identity=reopen_identity(record))


def draw_seat_activity(screen, view, live, offset, palette, message):
    """The seat's recent activity, read-only. Returns the offset shown and whether it is the end."""
    height, width = screen.getmaxyx()
    screen.erase()

    def put(y, text, style=0):
        if 0 <= y < height and width > 1:
            screen.addstr(y, 0, fit(text, width - 1), style)

    items = recent_activity(view["identity"]) if view["identity"] else ()
    lines = seat_activity_lines(items, width - 1, palette, view["source"])
    title = view["title"] + ("" if live else " · ended")
    put(0, title, curses.A_BOLD | palette.get(curses.COLOR_CYAN, 0))
    capacity = max(1, height - 2)
    last = max(0, len(lines) - capacity)
    offset = max(0, min(offset, last))
    for y, (line, style) in enumerate(lines[offset:offset + capacity], 1):
        put(y, line, style)
    if height >= 2:
        full = "Esc back · ↑↓ scroll · PgUp/PgDn page · g/G ends · read-only · q quit"
        keys = message or fullest_footer(width - 9, full, "Esc back · ↑↓ PgUp/PgDn scroll · q quit")
        put(height - 1, "? Help  " + keys, curses.A_DIM)
    screen.refresh()
    return offset, offset == last


ACTIVITY_MODES = ("selected", "feed", "inline", "off")
ACTIVITY_MESSAGES = {"selected": "Activity: messages under the selected chat",
                     "feed": "Activity: shared feed", "inline": "Activity: messages under working chats",
                     "off": "Activity: off"}
ACTIVITY_HINT = "V:activity"
# Like t:tree and t:flat, the hint names what the key does next.
CHAT_HINTS = {False: "c:chat on", True: "c:chat off"}
CHAT_SHORT_HINTS = {False: "c:on", True: "c:off"}
CHAT_MESSAGE = "Chat: messages under agents"
# Below this many cells beside the list's names the chat view shows no messages.
CHAT_MIN_ROOM = 8
# Messages the chat view shows under each agent: its latest prompt and newest reply.
CHAT_LINES = 2
# Rows the sections below the chats keep when chat messages need room.
CHAT_KEEPS_ROWS = 6
# Lines a selected chat's detail keeps above the shared feed or below inline steps.
ACTIVITY_DETAIL_LINES = 4
FEED_CHAT_HEIGHT = 1 + ACTIVITY_LINES
ACTIVITY_LABEL_CELLS = 16
# Below this many cells a feed line leaves out its time.
ACTIVITY_CLOCK_ROOM = 32
ACTIVITY_LOCK = Lock()


def read_activity(rows, records):
    """The listed chats' recent steps, newest last, or None when they cannot be read now.

    Only the snapshot path calls this, the background read included, so it is serialised: an
    overtaken background read may still be running when a foreground one starts."""
    with ACTIVITY_LOCK:
        try:
            return collect(rows, records, text_only=True)
        except (OSError, subprocess.SubprocessError):
            return None


def feed_chat_height(messages):
    if not messages:
        return 2
    if len(messages) == 1 and messages[0]["kind"] == "text":
        return 1
    return FEED_CHAT_HEIGHT


def rolling_messages(events):
    """Each chat's rolling ACTIVITY_LINES messages, newest first, keyed by chat in newest-first order."""
    groups = {}
    prompted = set()
    for event in reversed(events):
        key = event["key"]
        messages = groups.setdefault(key, [])
        if event["kind"] == "prompt":
            if key in prompted:
                continue
            prompted.add(key)
            # Pin just the latest prompt. Older replies fill any space above it.
            del messages[ACTIVITY_LINES - 1:]
            messages.append(event)
        elif len(messages) < ACTIVITY_LINES:
            messages.append(event)
    return groups


def shown_messages(messages, lines):
    """Up to `lines` of a chat's rolling messages, oldest first. Two keep the prompt above the latest reply."""
    count = min(len(messages), lines)
    if count == 2 and messages[-1]["kind"] == "prompt":
        return [messages[-1], messages[0]]
    return messages[:count][::-1]


class ActivityFeed:
    """The Agents page's activity for one dashboard session: the steps the last snapshot read,
    the chosen view, and the shared feed's pause and scroll.

    A pause holds the steps of that moment; chats that leave the list drop out of them at once."""

    def __init__(self):
        self.mode = ACTIVITY_MODES[0]
        self.chat = False
        self.events = []
        self.held = None
        self.order = []
        self.start = 0
        self.back = 0
        self.capacity = 1
        self.total = 0
        self.ready = False
        self.shown = False

    def cycle(self):
        """Step to the next view. From the chat view that is the one after the view it covered."""
        self.chat = False
        self.mode = ACTIVITY_MODES[(ACTIVITY_MODES.index(self.mode) + 1) % len(ACTIVITY_MODES)]
        return ACTIVITY_MESSAGES[self.mode]

    def toggle_chat(self, *, preview=False):
        """Toggle message rows independently of the selected pane's live preview."""
        self.chat = not self.chat
        if preview:
            # A status message would displace a preview row and change the footer height.
            return ""
        return CHAT_MESSAGE if self.chat else ACTIVITY_MESSAGES[self.mode]

    @property
    def wanted(self):
        """Whether the snapshot should read the chats' steps."""
        return self.chat or self.mode != "off"

    def view(self, tree):
        """The view to draw: the repo tree has no inline steps, so it shows the feed in their place."""
        if self.chat:
            return "chat"
        return "feed" if self.mode == "inline" and tree else self.mode

    def take(self, events):
        if events is not None:
            self.events = [e for e in events if e["kind"] in ("text", "prompt") and e["text"].strip()]

    @property
    def paused(self):
        return self.held is not None

    def toggle_pause(self):
        self.held = None if self.paused else list(self.events)
        self.back = 0

    def scroll(self, step):
        """Show the feed `step` steps older, or newer when negative. Scrolling back pauses it."""
        if not self.paused:
            if step <= 0:
                return
            self.toggle_pause()
        self.back = max(0, min(self.back + step, self.total - self.capacity))

    def listed(self, members):
        return [event for event in (self.held if self.paused else self.events) if event["key"] in members]

    def window(self, members, capacity, focus=None):
        """Follow Agents order, keeping the selected group in view with minimal scrolling."""
        events = self.listed(members)
        self.total = len(events)
        # Clamp at the oldest page without counting blank slots as history.
        counts = Counter()
        page_size = max(1, capacity // FEED_CHAT_HEIGHT)
        lines = min(ACTIVITY_LINES, max(1, capacity - 1))
        self.capacity = 0
        for event in events:
            key = event["key"]
            if key not in counts and len(counts) == page_size:
                break
            if counts[key] == lines or (counts[key] and event["kind"] == "prompt"):
                break
            counts[key] += 1
            self.capacity += 1
        self.back = max(0, min(self.back, self.total - self.capacity))
        groups = rolling_messages(events[:self.total - self.back])
        if not self.paused or not self.order:
            self.order = list(members)
        keys = [key for key in self.order if key in members and (not self.back or key in groups)]
        heights = [feed_chat_height(groups.get(key)) for key in keys]
        start = min(self.start, max(0, len(keys) - 1))
        if self.back:
            focus = next(iter(groups), None)
        elif self.paused:
            focus = None
        if focus in keys:
            index = keys.index(focus)
            start = min(start, index)
            needed = sum(heights[start:index + 1])
            while start < index and needed > capacity:
                needed -= heights[start]
                start += 1
        needed = sum(heights[start:])
        while start and needed + heights[start - 1] <= capacity:
            start -= 1
            needed += heights[start]
        if not self.paused:
            self.start = start
        visible = {}
        for key in keys[start:]:
            messages = groups.get(key, [])
            height = feed_chat_height(messages)
            if visible and height > capacity:
                break
            capacity -= height
            visible[key] = shown_messages(messages, lines)
        return visible, self.back


def inline_steps(events, keys, budget):
    """Each chat's newest messages, oldest first, keyed by chat, within `budget` lines in all.

    Every chat gets one step before any gets a second, so a tight list shrinks them evenly."""
    newest = {key: [] for key in keys}
    for event in events:
        if event["key"] in newest:
            newest[event["key"]].append(event)
    granted = dict.fromkeys(keys, 0)
    for step in range(ACTIVITY_LINES):
        for key in keys:
            if budget > 0 and granted[key] == step < len(newest[key]):
                granted[key] += 1
                budget -= 1
    return {key: newest[key][-count:] for key, count in granted.items() if count}


def activity_clock(at):
    return time.strftime("%H:%M:%S", time.localtime(at))


def row_ink(row, palette):
    """The colour of a chat's name in the list. A child without a pane takes its parent's."""
    if row.get("listening") is False:
        return curses.A_DIM
    return attachment_ink(row.get("preview") or row.get("parent_preview"), palette)


def feed_line(event, label, label_cells, room, hints=(), live=""):
    """(x, text, part) for a feed line's time, chat label and summary, within `room` cells.

    The label gives way before the summary, and the time goes in a narrow pane."""
    parts = []
    x = 0
    label_cells = min(label_cells, ACTIVITY_LABEL_CELLS, room // 4)
    if label_cells >= 3 and label:
        parts.append((x, fit(label, label_cells), "label"))
        x += label_cells + 2
    if room >= ACTIVITY_CLOCK_ROOM and "at" in event:
        clock = activity_clock(event["at"])
        parts.append((x, clock, "time"))
        x += len(clock) + 1
        if live:
            parts.append((x, live, "live"))
            x += cells(live) + 1
    if room > x:
        summary = fit(event["text"], room - x)
        parts.append((x, summary, "summary"))
        # Selection must not shift or shorten the message.
        if hints:
            end = x + cells(summary) + 2
            hint = fullest_footer(room - end, *hints, "")
            if hint:
                parts.append((end, hint, "hint"))
    return parts


def feed_heading(paused, back, width):
    title = "Activity · paused" + (f" · {back} newer" if back else "") if paused else "Activity"
    keys = "P resume  [ ] scroll" if paused else "P pause  [ ] scroll  V view"
    heading = f"─ {title} "
    if cells(heading) + cells(keys) + 4 <= width:
        heading += f"─ {keys} "
    return heading.ljust(width, "─")


def message_ink(event, palette):
    if event["kind"] == "empty":
        return curses.A_DIM
    return palette.get(curses.COLOR_CYAN, curses.A_BOLD) if event["kind"] == "prompt" else 0


INLINE_BRANCHES = ("├ ", "└ ")
FEED_BRANCHES = ("├─ ", "└─ ")


def paint_messages(put, y, x, room, messages, palette, branches=FEED_BRANCHES):
    indent = len(branches[0]) if room > 4 else 0
    for index, event in enumerate(messages):
        last = index == len(messages) - 1
        if indent:
            put(y, x, branches[1] if last else branches[0], curses.A_DIM)
        if room > indent:
            put(y, x + indent, fit(event["text"], room - indent), message_ink(event, palette))
        y += 1
    return y


def feed_actions(row, record, pages, can_preview):
    """Action choices shared with the selected agent row, longest first."""
    enter = enter_hint("agents", row, record, pages)
    if not row.get("tmux"):
        return (enter,)
    pane = "n popup" if pages.get("split_agents") else "n:new pane"
    detail = chat_arrows(True, False, "feed", False)[0] if can_preview else ""
    return hint_line(enter, pane, detail), hint_line(enter, pane), enter


def paint_feed(put, top, bottom, width, activity, chats, palette, *, focus=None, records=None,
               pages=None, can_preview=False):
    """Give each visible chat a single heading in the order shown above."""
    if bottom - top < 2 or width < 2:
        return False
    members = {row["key"]: row for row in chats}
    selected = (focus.get("chat") or focus["key"]) if focus else None
    groups, back = activity.window(members, bottom - top - 1, selected)
    if not groups:
        return False
    put(top, 0, feed_heading(activity.paused, back, width), curses.A_DIM)
    y = top + 1
    x = 2 if width >= 5 else 0
    room = width - 1 - x
    for key, messages in groups.items():
        row = members[key]
        label = printable(row.get("title") or row["name"])
        ink = row_ink(row, palette)
        hints = ()
        if key == selected:
            hints = feed_actions(row, (records or {}).get(key, {}), pages or {}, can_preview)
            ink |= curses.A_BOLD | curses.A_REVERSE
            if x:
                put(y, 0, "›", curses.A_BOLD)
        live = ""
        live_ink = 0
        if not activity.paused and not (pages or {}).get("stale_panes") and row.get("status") in ACTIVE_ACTIVITY:
            state, symbol, color = STATES[row["status"]]
            live = f"{symbol} {state}" if room >= 64 else symbol
            live_ink = palette.get(color, 0) | curses.A_BOLD
        height = min(feed_chat_height(messages), bottom - y)
        if not messages:
            filler = "No recent messages"
            if row.get("tmux"):
                filler = "Waiting for first message…" if row.get("status") in ACTIVE_ACTIVITY else "Waiting for first prompt…"
            messages = [dict(kind="empty", text=filler)]
        if height == 1:
            styles = {"time": curses.A_DIM, "live": live_ink, "label": ink, "hint": curses.A_DIM,
                      "summary": message_ink(messages[0], palette)}
            for offset, text, part in feed_line(messages[0], label, cells(label), room, hints, live):
                put(y, x + offset, text, styles[part])
            y += height
            continue
        clock = activity_clock(messages[-1]["at"]) if room >= ACTIVITY_CLOCK_ROOM and "at" in messages[-1] else ""
        if room < ACTIVITY_CLOCK_ROOM:
            live = ""
        name = fit(label, room - (len(clock) + 2 if clock else 0) - (cells(live) + 1 if live else 0))
        put(y, x, name, ink)
        end = x + cells(name)
        if clock:
            put(y, end + 2, clock, curses.A_DIM)
            end += 2 + len(clock)
        if live:
            put(y, end + 1, live, live_ink)
            end += 1 + cells(live)
        hint = fullest_footer(width - end - 3, *hints, "")
        if hint:
            put(y, end + 2, hint, curses.A_DIM)
        start = y + 1
        if any(event["kind"] == "prompt" for event in messages):
            start = y + height - len(messages)
        paint_messages(put, start, 0, width - 1, messages, palette)
        y += height
    return True


def paint_inline(put, y, x, width, events, palette):
    """Use the agent row as the parent, with one timestamp beside its newest message."""
    room = width - 1 - x
    if events and room >= ACTIVITY_CLOCK_ROOM and "at" in events[-1]:
        put(y + len(events) - 1, x + room - 8, activity_clock(events[-1]["at"]), curses.A_DIM)
        room -= 10
    return paint_messages(put, y, x, room, events, palette, INLINE_BRANCHES)


def inline_activity(activity, rows, layout, chats, is_chat, budget):
    """Steps to show under the working chats in view, keyed by row index, within `budget` lines."""
    working = {rows[i]["key"]: i for i in layout if isinstance(i, int) and is_chat(i)
               and rows[i].get("status") in ACTIVE_ACTIVITY}
    members = {row["key"] for row in chats}
    events = [event for event in activity.events if event["key"] in members and event["kind"] == "text"]
    return {working[key]: steps for key, steps in inline_steps(events, list(working), budget).items()}


def gaps_fit(inline, budget):
    """Whether a blank line fits under every message group; messages come first."""
    return bool(inline) and sum(map(len, inline.values())) + len(inline) <= budget


def chat_activity(activity, rows, layout, is_chat, selected, budget):
    """The chat view's messages under the agents in view, oldest first, keyed by row index.

    The richest layout within `budget` lines wins: the latest of every agent, with both lines of the
    selected agent and then of as many others as fit from the top, or else the selected agent's
    alone, cut to the lines left. Agents without readable messages take no line."""
    shown = {rows[i]["key"]: i for i in layout if isinstance(i, int) and is_chat(i)}
    recent = {shown[key]: messages for key, messages
              in rolling_messages([event for event in activity.events if event["key"] in shown]).items()}
    focus = selected if selected in recent else None
    filled = {i: CHAT_LINES if i == focus else 1 for i in recent}
    left = budget - sum(min(count, len(recent[i])) for i, count in filled.items())
    for i in sorted(recent):
        if left > 0 and filled[i] < min(CHAT_LINES, len(recent[i])):
            filled[i] += 1
            left -= 1
    alone = {} if focus is None else {focus: min(CHAT_LINES, budget)}
    for counts in (filled, alone):
        lines = {i: shown_messages(recent[i], count) for i, count in counts.items() if count > 0}
        if sum(map(len, lines.values())) <= budget:
            return lines
    return {}


def inline_text_room(x, width, clocked=True):
    """Cells each message has under a row whose branch starts at `x`. A time beside the newest narrows them all."""
    room = width - 1 - x
    if clocked and room >= ACTIVITY_CLOCK_ROOM:
        room -= 10
    return room - (len(INLINE_BRANCHES[0]) if room > 4 else 0)


def flat_text(text):
    return " ".join(tidy_turn(text).split())


def messages_in_full(events, x, width):
    """The (kind, text) of the messages under a row that are readable whole, none of them clipped."""
    seen = set()
    room = inline_text_room(x, width, clocked=bool(events) and "at" in events[-1])
    for event in events:
        line = event["text"]
        if fit(line, room) == printable(line) and "\n" not in event["text"].strip():
            seen.add((event["kind"], flat_text(event["text"])))
    return seen


def turn_in_view(prompt, reply, seen):
    """Whether a chat's last prompt and reply are both among the messages `seen` whole under its row."""
    return (bool(prompt) and ("prompt", flat_text(prompt)) in seen
            and (not reply or ("text", flat_text(reply)) in seen))


def with_activity_hint(lines, room):
    """Add the optional V hint without reserving a row for it."""
    for index in range(len(lines) - 1, -1, -1):
        if cells(lines[index]) + 2 + cells(ACTIVITY_HINT) <= room:
            return [*lines[:index], f"{lines[index]}  {ACTIVITY_HINT}", *lines[index + 1:]]
    return lines


def run_tree(runs, records, tree_cards, orch_rows):
    """The run sections' rows: the fleet orchestrator, then each run in the order given, an
    unfolded one followed by its repo's orchestrator and its cards."""
    fleet = orch_rows.get("fleet")
    # A closed or expired fleet registration with no chat is a leftover, and reads as a stuck run.
    tree = [fleet] if fleet and (fleet["listening"] or fleet.get("chat")) else []
    for run_row in runs:
        tree.append(run_row)
        ident = run_ident(records, run_row)
        owner = orch_rows.get(os.path.realpath(ident[0])) if ident[0] else None
        if owner and ident in tree_cards and not any(row is owner for row in tree):
            owner["run"] = ident
            tree.append(owner)
        if ident in tree_cards and not any(card in tree for card in tree_cards[ident][:1]):
            tree.extend(tree_cards[ident])
    return tree


def row_run(records, row, section):
    """(repo, run_id) of the run a list row is, or hangs under; None for any other row."""
    if section in ("cards", "seats"):
        return tuple(row["target"][:2])
    return run_ident(records, row) if section in ("runs", "finished") else row.get("run")


def open_card(target, row):
    """The full-card view for a card row of the given (repo, run_id, label) run."""
    path = card_path(target, row)
    try:
        text = path.read_text(encoding="utf-8") if path else None
    except OSError:
        text = None
    return dict(id=row["id"], state=row["state"], path=path,
                text=text or "No markdown content found for this card.")


def model_segments(models, palette, muted, room):
    """Keep both run seats together when possible, with the active seat's spend if it fits."""
    models = [model for model in models if model[1]]
    active = [model for model in models if model[3]]
    single = active or models[:1]
    for seats, compact, accounting in (
        (models, False, True), (models, True, True), (models, True, False),
        (single, False, True), (single, True, True), (single, True, False),
    ):
        segments = []
        for _, model, percent, working in seats:
            label = compact_model(model) if compact else model
            if working and accounting and percent is not None:
                label += f" {fmt_percent(percent)}"
            style = palette.get(curses.COLOR_BLUE, curses.A_BOLD) if working else muted
            segments.append((label, style))
        if model_span(segments) <= room:
            return segments
    return []


def run_row_models(models, palette, muted, name_end, status_x, label_width, edge):
    earliest_status = min(status_x, name_end + 2)
    segments = model_segments(models, palette, muted, edge - earliest_status - label_width - 2)
    if segments:
        status_x = min(status_x, edge - model_span(segments) - label_width - 2)
    return status_x, segments


def model_span(segments):
    return sum(sum(map(cell_width, text)) for text, _ in segments) + 2 * max(0, len(segments) - 1)


def chat_detail_line(usage, record, width, meta):
    """Keep the preview and feed anchored when model and token readings change."""
    provider, elapsed, branch = meta
    model = session_model(record)
    fresh = f"{usage.uncached:,} uncached tok" if usage.uncached is not None else ""
    compact_fresh = f"{Usage(usage.uncached).compact()} fresh" if fresh else ""
    detail = usage.detail()
    short = usage.compact()

    def join(*parts, sep=" · "):
        return sep.join(filter(None, parts))

    return fullest_footer(width,
                          join(provider, elapsed, branch, model, detail, fresh),
                          join(provider, elapsed, branch, model, detail, fresh, sep=" "),
                          join(provider, model, detail, fresh, sep=" "),
                          join(provider, elapsed, branch, model, short, compact_fresh, sep=" "),
                          join(provider, model, short, compact_fresh, sep=" "),
                          join(provider, model, detail),
                          join(provider, model, short, sep=" "),
                          join(provider, compact_model(model), short, sep=" "),
                          fit(join(provider, elapsed, branch, model, short), width))


def run_model_details(models, width):
    seats = []
    for seat, model, percent, _ in models:
        accounting = f" ({fmt_percent(percent)} of estimate)" if percent is not None else ""
        seats.append(f"{seat.title()}: {model}{accounting}")
    combined = " · ".join(seats)
    if combined and sum(map(cell_width, combined)) <= width:
        return [combined]
    return [line for seat in seats for line in wrap_detail(seat, width, words=True)]


def card_detail_lines(card, width):
    """Labelled, wrapped detail for the selected card row."""
    header = card_title(card["id"], card["state"], width)
    tokens, percent = fmt_tokens(card["total"]), fmt_percent(card["percent"])
    tries = f"attempt {card_try(card)}" if card.get("attempts") else "no attempts"
    figures = f"{tries} · {tokens} tok · {percent} of estimate"
    models = [(seat, card[seat], None, False) for seat in CARD_SEATS if card.get(seat)]
    objective = wrap_detail(card.get("objective") or "No objective recorded", width, 3, words=True)
    accounting = wrap_detail(figures, width, words=True)
    if not models:
        return [header, *objective, *accounting]
    return [header, *accounting, *run_model_details(models, width), *objective]


def markdown_lines(text, width):
    """Word-wrap Markdown while keeping paragraph and list-item boundaries intact."""
    width = max(1, width)
    lines = []
    for block in re.split(r"\n{2,}", text.strip("\n")):
        for raw in block.split("\n"):
            raw = raw.rstrip()
            if raw.strip():
                lines.extend(textwrap.wrap(raw, width) or [raw[:width]])
            else:
                lines.append("")
        lines.append("")
    return lines


def card_title(card_id, state, width):
    """Stage id and status, reserving status's own room before truncation."""
    suffix = f" · {state}" if state else ""
    budget = max(1, width - prefix_length(suffix, width))
    if prefix_length(card_id, budget) < len(card_id):
        card_id = card_id[:prefix_length(card_id, max(0, budget - 1))] + "…"
    return f"{card_id}{suffix}"


def draw_card(screen, card_id, state, lines, offset, palette, message):
    height, width = screen.getmaxyx()
    screen.erase()

    def put(y, text, style=0):
        if 0 <= y < height and width > 1:
            screen.addstr(y, 0, fit(text, width - 1), style)

    put(0, card_title(card_id, state, width - 1), curses.A_BOLD | palette.get(curses.COLOR_CYAN, 0))
    capacity = max(1, height - 2)
    offset = max(0, min(offset, max(0, len(lines) - capacity)))
    for i, line in enumerate(lines[offset:offset + capacity]):
        put(1 + i, line)
    if height >= 2:
        viewer = card_viewer()
        compact = "Esc back · ↑↓ PgUp/PgDn · v vim · q quit" if viewer else "Esc back · ↑↓ PgUp/PgDn scroll · q quit"
        full = " · ".join(hint for hint in ("Esc back", "↑↓ scroll", "PgUp/PgDn page", "g/G ends",
                                            "v vim" if viewer else "", "m manage") if hint)
        views = " · ".join(hint for hint in view_hints("card", True) if hint)
        keys = message or fullest_footer(width - 9, f"{full} · {views} · q quit", f"{full} · q quit", compact)
        put(height - 1, "? Help  " + keys, curses.A_DIM)
    screen.refresh()
    return offset


def show_subscription_usage(screen, usage):
    offset = 0
    read_at = 0
    while True:
        usage.poll()
        if time.monotonic() >= read_at:
            usage.read_statusline()
            read_at = time.monotonic() + 2
        height, width = screen.getmaxyx()
        room = max(1, width - 1)
        capacity = max(0, height - 2)
        lines = [line for entry in usage.detail() for line in wrap_detail(entry, room, words=True)]
        last = max(0, len(lines) - capacity)
        offset = max(0, min(offset, last))
        screen.erase()
        if width > 1:
            screen.addstr(0, 0, fit("Subscription usage", room), curses.A_BOLD)
            for y, line in enumerate(lines[offset:offset + capacity], start=1):
                screen.addstr(y, 0, line)
            if height >= 2:
                scroll = " · ↑↓ scroll" if last else ""
                footer = fullest_footer(room, "Esc b Del back · q Ctrl-C quit" + scroll,
                                        "Esc b Del back q ^C quit" + (" ↑↓scroll" if last else ""),
                                        "Esc b Del q ^C quit" + (" ↑↓" if last else ""),
                                        "Esc b Del q ^C" + (" ↑↓" if last else ""), "Esc q ^C", "Esc q", "Esc")
                screen.addstr(height - 1, 0, fit(footer, room), curses.A_DIM)
        screen.refresh()
        screen.timeout(250 if usage.refreshing else 1000)
        key = screen.getch()
        if key in BACK_KEYS:
            return False
        if key in (ord("q"), 3):
            return True
        if key in (curses.KEY_UP, ord("k")):
            offset -= 1
        elif key in (curses.KEY_DOWN, ord("j")):
            offset += 1
        elif key in PAGE_KEYS:
            offset = page_offset(key, offset, max(1, capacity), last)


def alert_label(alert, main_width=None):
    stage = (alert.get("stage") or "").split("-", 1)[0]
    label = LABELS.get(alert["kind"], alert["kind"].replace("_", " "))
    if alert["kind"] == "verifier_failed":
        label = "v-fail"
    repo = Path(alert["repo"]).name
    if main_width is not None:
        repo = printable(repo)
        for fields in ((stage, alert_time(alert)), (stage,), ()):
            text = " ".join(filter(None, (repo, *fields, label)))
            if sum(map(cell_width, text)) <= main_width:
                return text
        repo = name_layout(repo, max(1, main_width - sum(map(cell_width, label)) - 1))
        return f"{repo} {label}"
    return " ".join(filter(None, (alert_time(alert), label, stage, repo)))


def row_page(pages, page, index, rows=None):
    """Which section a displayed row belongs to, by its own identity where tagged.

    A row carrying an explicit "section" (as run() tags the activity-ordered main
    list) is looked up directly, since activity order interleaves agents and runs
    and the old index boundaries no longer hold. Callers that still hand in plain,
    source-ordered rows (direct draw() tests and frozen contracts) fall back to the
    original index math unchanged.
    """
    if rows is not None and page in ("agents", "runs") and 0 <= index < len(rows):
        section = rows[index].get("section")
        if section is not None:
            return section
    if page != "agents" or index < len(pages["agents"]):
        return page
    return "runs" if index < len(pages["agents"]) + len(pages["runs"]) else "failures"


def draw_alerts(screen, alerts, selected, palette, message, *, failure_scroll=None):
    height, width = screen.getmaxyx()
    screen.erase()

    def put(y, x, text, style=0):
        available = width - x - int(y == height - 1)
        if 0 <= y < height and available > 0:
            screen.addstr(y, x, fit(text, available), style)

    put(0, 0, f"ALERTS {len(alerts)}", curses.A_BOLD | palette.get(curses.COLOR_YELLOW, 0))
    hits = {}
    if not alerts:
        put(1, 0, "No outstanding alerts", curses.A_DIM)
    else:
        item = alerts[selected]
        capacity = max(1, (height - 3) // 2)
        start = max(0, selected - capacity + 1)
        for i, row in enumerate(alerts[start:start + capacity], start):
            text = f"{'›' if i == selected else ' '} {alert_label(row)}"
            style = curses.A_BOLD if i == selected else 0
            if row["kind"] in FAILURE_KINDS:
                style |= palette.get(curses.COLOR_RED, 0)
            put(1 + i - start, 0, text, style)
            if i == selected and failure_scroll is None:
                paint_row_hints(put, 1 + i - start, width, text, "↵ detail")
            hits[1 + i - start] = i
        y = 2 + min(capacity, len(alerts))
        if failure_scroll is not None:
            if y < height - 1:
                content = failure_content(item, width, height, height - y, failure_scroll)
                paint_detail(put, y - 1, width, content)
        else:
            for field in (alert_time(item, full=True), Path(item["repo"]).name, item.get("stage"), item.get("summary")):
                for line in textwrap.wrap(field or "", max(1, width - 1)):
                    if y >= height - 1:
                        break
                    put(y, 0, line)
                    y += 1
    if height >= 3:
        if failure_scroll is not None:
            keys = "Esc back · PgUp/PgDn scroll"
        else:
            full = hint_line("Esc back", "↑↓ move" if alerts else "", "↵ detail" if alerts else "", "m manage")
            keys = fullest_footer(width - 9, hint_line(full, *view_hints("alerts", True), "q quit"),
                                  hint_line(full, "q quit"), "Esc back  ↵ detail  m manage  q")
        put(height - 1, 0, "? Help  " + (message or keys), curses.A_DIM)
    screen.refresh()
    return hits, {}


def draw_notices(screen, notices, selected, palette, message):
    height, width = screen.getmaxyx()
    screen.erase()

    def put(y, text, style=0):
        if 0 <= y < height and width > 1:
            screen.addstr(y, 0, fit(text, width - 1), style)

    put(0, f"NOTICES {len(notices)}", curses.A_BOLD | palette.get(curses.COLOR_CYAN, 0))
    hits = {}
    if not notices:
        put(1, "No notices", curses.A_DIM)
    else:
        item = notices[selected]
        capacity = max(1, (height - 3) // 2)
        start = max(0, selected - capacity + 1)
        for i, row in enumerate(notices[start:start + capacity], start):
            text = f"{'›' if i == selected else ' '} {notice_label(row)}"
            put(1 + i - start, text, curses.A_BOLD if i == selected else 0)
            hits[1 + i - start] = i
        y = 2 + min(capacity, len(notices))
        for field in (notice_time(item, full=True), Path(item["repo"]).name, item.get("stage"),
                      item.get("summary") or item["kind"]):
            for line in textwrap.wrap(field or "", max(1, width - 1)):
                if y >= height - 1:
                    break
                put(y, line)
                y += 1
    if height >= 3:
        full = hint_line("Esc back", "↑↓ move" if notices else "", "m manage")
        keys = fullest_footer(width - 9, hint_line(full, *view_hints("notices", True), "q quit"),
                              hint_line(full, "q quit"), "Esc back  q quit")
        put(height - 1, "? Help  " + (message or keys), curses.A_DIM)
    screen.refresh()
    return hits, {}


def terminal_palette():
    if not curses.has_colors():
        return {}
    curses.use_default_colors()
    palette = {}
    colours = sorted({state[2] for state in STATES.values()} | {curses.COLOR_RED, curses.COLOR_BLUE})
    if curses.COLORS >= 256:
        colours.extend([208, FAINT_GREY, PACE_GREEN, *(extended for extended, _ in PROVIDER_COLOURS.values()),
                        ORCHESTRATOR_COLOUR])
    for pair, colour in enumerate(colours, 1):
        if pair < curses.COLOR_PAIRS and colour < curses.COLORS:
            curses.init_pair(pair, colour, -1)
            palette[colour] = curses.color_pair(pair)
    palette.update(quota_palette(len(colours) + 1))
    palette["orange"] = palette.get(208, palette.get(curses.COLOR_YELLOW, 0))
    palette["faint"] = palette.get(FAINT_GREY, curses.A_DIM)
    palette["pace"] = palette.get(PACE_GREEN, palette.get(curses.COLOR_GREEN, 0) | curses.A_DIM)
    for source, (extended, basic) in PROVIDER_COLOURS.items():
        if extended in palette or basic in palette:
            palette["provider", source] = palette.get(extended, palette.get(basic))
    return palette


SHUTDOWN_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class Shutdown(BaseException):
    pass


@contextmanager
def ending_on_shutdown_signals():
    ended = []

    def end(signum, frame):
        if not ended:
            ended.append(signum)
            raise Shutdown()

    earlier = {}
    try:
        for number in SHUTDOWN_SIGNALS:
            earlier[number] = signal.signal(number, end)
    except ValueError:
        pass
    try:
        yield
    finally:
        ended.append(0)
        for number, handler in earlier.items():
            signal.signal(number, handler)


def background_refresh(screen):
    """Whether the dashboard's timed refresh reads off the key thread: only on a real curses window."""
    return isinstance(screen, curses.window)


READ_POLL_MS = 50


class TimedRead:
    """One timed read of the dashboard's feeds on a daemon thread, collected by the loop that started it.

    A read that is overtaken is discarded: its thread runs to the end and its result is never applied.
    """

    def __init__(self, read, *args):
        self.done = Event()
        self.discarded = False
        self.result = self.error = None
        self.thread = Thread(target=self.run, args=(read, *args), daemon=True)
        self.thread.start()

    def run(self, read, *args):
        try:
            self.result = read(*args)
        except BaseException as error:
            self.error = error
        finally:
            self.done.set()

    def discard(self):
        self.discarded = True

    def outcome(self):
        if self.error is not None:
            raise self.error
        return self.result


def next_key(screen, timeout, read):
    """screen.getch() within `timeout` ms that also gives up with -1 as soon as `read` has finished."""
    deadline = time.monotonic() + timeout / 1000
    while True:
        screen.timeout(max(1, min(READ_POLL_MS, int((deadline - time.monotonic()) * 1000))))
        key = screen.getch()
        if key != -1 or read.done.is_set() or time.monotonic() >= deadline:
            return key


def run(screen, settings=Settings()):
    autosave = saved.DashboardAutosave()
    usage = SubscriptionUsage() if settings.subscription_usage else None
    with ending_on_shutdown_signals():
        try:
            run_dashboard(screen, settings, autosave, usage)
        except Shutdown:
            pass
        finally:
            held.stop()
            if usage is not None:
                usage.close()
            autosave.save()


def run_dashboard(screen, settings, autosave, usage=None):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    palette = terminal_palette()
    screen.keypad(True)
    curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_RELEASED)
    page = "agents"
    history = []
    cursors = {}
    preview = {}
    preview_open = settings.preview == "open"
    known_managed = set()
    message = ""
    refresh_at = 0
    show_without_tmux = False
    pending_chat = None
    failure_scroll = None
    card_view = None
    card_offset = 0
    seat = None
    seat_offset, seat_follow = 0, True
    count = 0
    zero_typed = False
    second_g_until = 0.0
    expanded = set()
    seen_live = set()
    tree_cards = {}
    orch_rows = {}
    restorable = 0
    quota = ()
    autosave_error = ""
    repo_tree = AgentRepoTree()
    runs_repo_tree = RunRepoTree()
    list_views = load_list_views()
    run_identities = {}
    agent_selection = 0
    records = {}
    background = background_refresh(screen)
    if background:
        held.start()
    timed = None
    activity = ActivityFeed()
    build = build_label()
    earlier = saved.EarlierSaves()

    def remember(snapshot, read_at):
        pages, records, _ = snapshot
        autosave.remember(pages.get("all_agents", pages["agents"]), records, read_at)
        return snapshot

    def take_snapshot():
        if timed is not None:
            timed.discard()
        held.refresh()
        read_at = saved.save_contents()
        return remember(dashboard_snapshot(known_managed, settings), read_at)

    def timed_read(managed, shown, wanted):
        read_at = saved.save_contents()
        snapshot = dashboard_snapshot(managed, settings)
        listed = agent_list(snapshot[0]["agents"], shown)
        held.refresh()
        hold_turns(listed, snapshot[1])
        read_titles(listed, snapshot[1])
        events = read_activity(listed, snapshot[1]) if wanted else None
        return snapshot, managed, tmux_sessions(), events, wanted, read_at

    def wants_activity():
        return page == "agents" and activity.wanted

    def saved_chats(snapshot):
        current, latest, _ = snapshot
        return current.get("all_agents", current["agents"]), latest

    while True:
        repo_tree.active = list_views["agents"] == "tree"
        runs_repo_tree.active = list_views["runs"] == "tree"
        previous_cursor = cursors.get("agents")
        previous_parent = repo_tree.parents.get(previous_cursor)
        previous_first = repo_tree.first.get(previous_cursor)
        previous_identity = published_identity(records.get(previous_cursor, {}))
        if usage is not None:
            usage.poll()
        due = time.monotonic() >= refresh_at
        forced = due and not (background and refresh_at)
        landed = None
        if timed is not None and timed.done.is_set():
            if not (forced or timed.discarded):
                landed = timed.outcome()
            timed = None
        if landed is not None and landed[0][2] == PANE_SCAN_FAILED and any(row.get("tmux") for row in chats):
            # A missing process table can turn every pane into an unrelated, unattached chat.
            # Keep the whole applied snapshot, including selection and autosave, until the next read.
            pages["stale_panes"] = True
            refresh_at = time.monotonic() + 2
            continue
        if forced or landed is not None:
            if usage is not None:
                usage.read_statusline()
            events, asked = None, True
            if landed is None:
                pages, records, empty = take_snapshot()
            else:
                snapshot, managed, (sessions, _), events, asked, read_at = landed
                known_managed.clear()
                known_managed.update(managed)
                pages, records, empty = remember(snapshot, read_at)
            quota = read_quota()
            restorable, error = autosave.refresh()
            autosave_error = error or autosave_error
            earlier.refresh(pages.get("all_agents", pages["agents"]))
            pages = pages.copy()
            autometta_available = settings.autometta and autometta_live(pages)
            if landed is None:
                sessions, _ = tmux_sessions()
            by_name = {item["name"]: item for item in sessions.values()}
            for row in pages["agents"]:
                item = by_name.get((row.get("tmux") or {}).get("session"))
                if item:
                    row["preview"] = item
            chats = pages["agents"]
            # Transcripts can take a second to read. The default view leaves them to the next
            # background read, so launching and leaving Help never wait for them.
            if landed is None and wants_activity() and not (background and activity.view(False) == "selected"):
                events = read_activity(agent_list(chats, show_without_tmux), records)
            activity.take(events)
            by_key = {row["key"]: row for row in chats}
            orch_rows = {scope: orchestrator_row(scope, owner, by_key.get(owner["chat"]), records)
                         for scope, owner in pages.get("orchestrators", {}).items()}
            seen_live = unfold_new_live_runs(pages, records, expanded, seen_live)
            tree_cards = {}
            pages["notices"] = ([dict(notice, key=notice["id"]) for notice in current_notices()]
                                 if page == "notices" and autometta_available else [])
            refresh_at = time.monotonic() + (2 if asked or not wants_activity() else 0)
        elif due and timed is None:
            timed = TimedRead(timed_read, set(known_managed), show_without_tmux, wants_activity())
        tree_cards = {ident: cards for ident, cards in tree_cards.items() if ident in expanded}
        if expanded - tree_cards.keys():
            for run_row in pages["runs"] + pages.get("finished", []):
                ident = run_ident(records, run_row)
                if ident in expanded and ident not in tree_cards:
                    tree_cards[ident] = card_tree(pages, records, run_row)
        pages["agents"] = title_chats(agent_list(chats, show_without_tmux), records)
        hidden_count = len(chats) - len(pages["agents"])
        if page in ("card", "seat"):
            rows, keys, selected = [], [], 0
        else:
            if page in LIST_PAGES:
                main = page == "agents"
                if main:
                    listed_runs = (sorted(pages["runs"], key=lambda row: bool(row.get("waiting")))
                                   + recent_finished(pages, records, datetime.now(timezone.utc)))
                else:
                    listed_runs = pages["runs"] + pages.get("finished", [])
                tree = run_tree(listed_runs, records, tree_cards, orch_rows)
                pages["runs_tree"] = not main and runs_repo_tree.active
                if pages["runs_tree"]:
                    tree = runs_repo_tree.project(tree, records)
                pages["tree"] = [row for row in tree if row.get("section") == "cards"]
                pages["orch"] = [row for row in tree if row.get("orch")]
                if main:
                    pages["repo_toggle"] = True
                    if repo_tree.active:
                        pages["agent_rows"] = repo_tree.project(chats, records, show_without_tmux)
                    else:
                        pages.pop("agent_rows", None)
                    rows = pages.get("agent_rows", pages["agents"]) + tree + pages["failures"]
                else:
                    rows = tree
            else:
                rows = pages[page]
            keys = [row["key"] for row in rows]
            cursor = cursors.get(page)
            if cursor not in keys and seat_card_key(cursor) in keys:
                cursor = seat_card_key(cursor)
            if page == "agents" and repo_tree.active and cursor not in keys:
                matches = [key for key in repo_tree.parents
                           if previous_identity and published_identity(records.get(key, {})) == previous_identity]
                if len(matches) == 1:
                    cursor = matches[0]
                if cursor not in keys:
                    parent = repo_tree.parents.get(cursor, previous_parent)
                    moved_heading = repo_tree.parents.get(previous_first)
                    cursor = next((key for key in (parent, moved_heading) if key in keys), cursor)
            if page == "runs":
                previous_run = run_identities.get(cursor)
                if cursor not in keys and previous_run and previous_run[1]:
                    cursor = next((row["key"] for row in rows if row.get("section") in ("runs", "finished")
                                   and run_ident(records, row) == previous_run), cursor)
                run_identities = {row["key"]: run_ident(records, row) for row in listed_runs}
            fallback = min(agent_selection, len(rows) - 1) if rows and page == "agents" and repo_tree.active else 0
            selected = keys.index(cursor) if cursor in keys else fallback
            if page == "agents":
                agent_selection = selected
            if rows:
                cursors[page] = keys[selected]
        if failure_scroll is not None and (not rows or (page, keys[selected]) != failure_scroll["selection"]):
            failure_scroll = None
        status = autosave_error or (OPEN_PROMPT if pending_chat else message)
        if page == "alerts":
            can_preview = False
            if preview:
                screen.clearok(True)
                preview.clear()
            hits, tabs = draw_alerts(screen, rows, selected, palette, status, failure_scroll=failure_scroll)
        elif page == "notices":
            can_preview = False
            if preview:
                screen.clearok(True)
                preview.clear()
            hits, tabs = draw_notices(screen, rows, selected, palette, status)
        elif page == "card":
            can_preview = False
            if preview:
                screen.clearok(True)
                preview.clear()
            height, width = screen.getmaxyx()
            lines = markdown_lines(card_view["text"], width - 1)
            card_offset = draw_card(screen, card_view["id"], card_view["state"], lines, card_offset, palette, status)
            hits, tabs = {}, {}
        elif page == "seat":
            can_preview = False
            if preview:
                screen.clearok(True)
                preview.clear()
            live = any(row["key"] == seat["key"] for listed in tree_cards.values() for row in listed)
            seat_offset, seat_follow = draw_seat_activity(screen, seat, live, 10 ** 9 if seat_follow else seat_offset,
                                                          palette, status)
            hits, tabs = {}, {}
        else:
            empty_text = "No Autometta runs" if page == "runs" else empty
            if page == "agents" and not rows and hidden_count:
                empty_text = "No tmux chats · u shows others"
            elif page == "agents" and not rows and not empty_text:
                empty_text = no_agents_hint(restorable)
            hint = "u:hide no tmux" if show_without_tmux else f"u:no tmux {hidden_count}"
            pages["split_agents"] = settings.tmux_jump == "split"
            hits, tabs, can_preview = draw(screen, rows, selected, records, autosave_error or message, empty_text,
                                           palette, pages, page, preview, preview_open=preview_open,
                                           autometta_available=autometta_available, failure_scroll=failure_scroll,
                                           no_tmux_hint=hint if hidden_count or show_without_tmux else "",
                                           restore_hint=f"s:restore {restorable}" if restorable else "",
                                           subscription_usage=usage, quota=quota,
                                           row_prompt=OPEN_PROMPT if pending_chat and not autosave_error else "",
                                           activity=activity if page == "agents" else None,
                                           build=build,
                                           notice=partial(earlier.notice, "s then B opens it") if page == "agents" else None)
        timeout = 2000 if timed is not None else max(1, int((refresh_at - time.monotonic()) * 1000))
        if page == "agents" and repo_tree.active and repo_tree.pending:
            timeout = min(timeout, 125)
        timeout = min(timeout, 250) if usage and usage.refreshing else timeout
        if timed is None:
            screen.timeout(timeout)
        key = screen.getch() if timed is None else next_key(screen, timeout, timed)
        if key == curses.KEY_RESIZE:
            screen.clearok(True)
            continue
        if (count or zero_typed) and page in LIST_PAGES and key == curses.KEY_MOUSE:
            count, zero_typed, message = 0, False, ""
        if key != -1:
            autosave_error = ""
        if key == 3:
            return
        if pending_chat:
            if key == -1:
                continue
            chat_key, identity = pending_chat
            pending_chat, message = None, ""
            if key == ord("y"):
                current, latest, _ = take_snapshot()
                record = latest.get(chat_key, {})
                if reopen_identity(record) == identity and any(row["key"] == chat_key and not row.get("tmux")
                                                               for row in current["agents"]):
                    message = open_chat_in_tmux(identity, record, settings)
                else:
                    message = "Chat no longer available"
                preview.clear()
                screen.clearok(True)
                refresh_at = 0
            continue
        if key == curses.KEY_MOUSE:
            try:
                _, x, y, _, buttons = curses.getmouse()
            except curses.error:
                continue
            if not buttons & (curses.BUTTON1_CLICKED | curses.BUTTON1_RELEASED):
                continue
            if (y, x) in tabs:
                target = tabs[y, x]
                if target == "agents":
                    history.clear()
                elif target != page:
                    history.append(page)
                page, message = target, ""
                continue
            if y not in hits:
                continue
            selected = hits[y]
            cursors[page] = keys[selected]
            if page == "agents" and row_page(pages, page, selected, rows) == "agents":
                continue  # A click on a chat only selects it; Enter opens.
            if page in LIST_PAGES and (rows[selected].get("run") is not None
                                       or row_page(pages, page, selected, rows) in ("cards", "seats")):
                continue  # A click inside a card table only selects its row.
            if page == "alerts" and failure_scroll is not None and (page, keys[selected]) != failure_scroll["selection"]:
                message = ""
                continue
            key = curses.KEY_ENTER
        if key == -1:
            continue
        # 3gg is one motion: its first g has already moved, so the second is not a jump to the top.
        second_g, second_g_until = key == ord("g") and time.monotonic() < second_g_until, 0.0
        if second_g:
            continue
        section = row_page(pages, page, selected, rows) if rows else None
        current_repo_tree = repo_tree if page == "agents" else runs_repo_tree
        new_count = count_digit(count, key, limit=sys.maxsize if page in LIST_PAGES else 999)
        if new_count is not None:
            count, zero_typed = new_count, False
            message = str(count)
            continue
        if page == "agents" and key == ord("0"):
            zero_typed, message = True, "0"
            continue
        counted, repeat = count, max(1, min(count, 999))
        pane_number = count if count or zero_typed else None
        if pane_number is not None:
            count, zero_typed, message = 0, False, ""
        if key == ord("q"):
            return
        if page == "agents" and key == ord("c"):
            if not activity.wanted:
                refresh_at = time.monotonic()
            message = activity.toggle_chat(preview=preview_open and can_preview)
        elif page == "agents" and key == ord("V"):
            if not activity.wanted:
                refresh_at = time.monotonic()
            message = activity.cycle()
        elif page == "agents" and key == ord("P") and activity.ready and (activity.shown or activity.paused):
            activity.toggle_pause()
            message = ""
        elif page == "agents" and key in (ord("["), ord("]")) and activity.shown:
            activity.scroll(1 if key == ord("[") else -1)
            message = ""
        elif key == ord("U") and usage is not None and page in LIST_PAGES:
            preview.clear()
            screen.clearok(True)
            if show_subscription_usage(screen, usage):
                return
            screen.clearok(True)
            refresh_at = 0
        elif key == ord("?"):
            show_help(screen, page, settings, autometta_available=autometta_available, list_views=list_views)
            preview.clear()
            screen.clearok(True)
            refresh_at = 0
        elif page == "agents" and key == ord("N"):
            preview.clear()
            message = open_agent_group(screen, pages["agents"], take_snapshot)
            screen.clearok(True)
            refresh_at = 0
        elif key == ord("m"):
            preview.clear()
            screen.clearok(True)
            preselect = None
            if section == "agents":
                pane = rows[selected].get("tmux")
                if pane:
                    preselect = pane.get("session")
            if manage_sessions(screen, palette, settings.cctop, preselect, list_views=list_views,
                               settings=settings) == "quit":
                return
            screen.clearok(True)
            message = ""
            refresh_at = 0
        elif failure_scroll is not None and key in (curses.KEY_NPAGE, curses.KEY_PPAGE):
            step = failure_scroll.get("capacity", 1)
            failure_scroll["offset"] += step if key == curses.KEY_NPAGE else -step
        elif key in BACK_KEYS:
            if failure_scroll is not None:
                failure_scroll = None
            elif page == "agents":
                preview_open = False
            else:
                page = history.pop() if history else "agents"
            message = ""
        elif key in (ord("a"), ord("r"), ord("o")):
            target = {ord("a"): "alerts", ord("r"): "runs", ord("o"): "notices"}[key]
            if target in ("alerts", "runs", "notices") and not autometta_available:
                continue  # Quiet dashboard: nothing from Autometta to show.
            if target == page or target == "agents":
                page = "agents"
                history.clear()
            else:
                history.append(page)
                page = target
            message = ""
            if target == "notices":
                refresh_at = 0
        elif page in LIST_PAGES and key == ord("t"):
            toggle_list_view(list_views, page)
            if list_views[page] == "flat" and section == "repo_group":
                cursors[page] = current_repo_tree.first[keys[selected]]
            elif page == "runs" and list_views[page] == "tree" and rows:
                ident = row_run(records, rows[selected], section)
                if ident:
                    runs_repo_tree.closed.discard(runs_repo_tree.heading(ident[0]))
            message = ""
        elif page in LIST_PAGES and key in (ord("-"), ord("+"), ord("=")):
            landing = fold_all(current_repo_tree, expanded, pages, records, rows[selected] if rows else None,
                               section, opening=key != ord("-"))
            if landing is not None:
                cursors[page] = landing
            message = ""
        elif page == "agents" and key == ord("u"):
            show_without_tmux = not show_without_tmux
            message = ""
        elif page == "agents" and key == ord("s"):
            preview.clear()
            if saved_chats_page(
                    screen, autosave, lambda: saved_chats(take_snapshot()), saved_chats((pages, records, empty)),
                    refresh_at, by_name,
                    lambda idle: show_help(screen, "saves", settings, autometta_available=autometta_available,
                                           list_views=list_views, idle=idle)):
                return
            screen.clearok(True)
            message = ""
            refresh_at = 0
        elif section == "repo_group" and key in (curses.KEY_LEFT, ord("h"), curses.KEY_RIGHT, ord("l"),
                                                   curses.KEY_ENTER, 10, 13):
            heading = keys[selected]
            if key in (curses.KEY_LEFT, ord("h")):
                current_repo_tree.closed.add(heading)
            elif key in (curses.KEY_RIGHT, ord("l")) and heading not in current_repo_tree.closed:
                cursors[page] = current_repo_tree.first[heading]
            else:
                current_repo_tree.closed ^= {heading}
            message = ""
        elif page == "agents" and repo_tree.active and section == "agents" and key in (curses.KEY_LEFT, ord("h")):
            if not (can_preview and preview_open):
                cursors[page] = repo_tree.parents[keys[selected]]
            preview_open, message = False, ""
        elif page in LIST_PAGES and key in (curses.KEY_LEFT, ord("h")):
            ident = row_run(records, rows[selected], section) if rows else None
            if ident in expanded:
                # Collapse the run's tree and land on the run itself.
                expanded.discard(ident)
                cursors[page] = next((row["key"] for row in rows if row.get("section") in ("runs", "finished")
                                      and run_ident(records, row) == ident), cursors.get(page))
            elif page == "runs" and runs_repo_tree.active and section in ("runs", "finished"):
                cursors[page] = runs_repo_tree.parents[keys[selected]]
            else:
                preview_open = False
            message = ""
        elif page in ("card", "seat") and key in (curses.KEY_LEFT, ord("h")):
            page = history.pop() if history else "agents"
            message = ""
        elif page == "seat" and key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            seat_offset += -repeat if key in (curses.KEY_UP, ord("k")) else repeat
            seat_follow, message = False, ""
        elif page == "seat" and key in PAGE_KEYS:
            # draw_seat_activity clamps the offset and follows new activity from the end.
            seat_offset = page_offset(key, seat_offset, max(1, screen.getmaxyx()[0] - 2), 10 ** 9)
            seat_follow, message = False, ""
        elif page == "card" and key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            card_offset += -repeat if key in (curses.KEY_UP, ord("k")) else repeat
            message = ""
        elif page == "card" and key in PAGE_KEYS:
            # draw_card clamps the offset, so G can overshoot to reach the end.
            card_offset = page_offset(key, card_offset, max(1, screen.getmaxyx()[0] - 3), 10 ** 9)
            message = ""
        elif can_preview and key in (curses.KEY_RIGHT, ord("l")):
            preview_open, message = True, ""
        elif rows and page != "card" and key in LIST_JUMP_KEYS:
            cursors[page] = keys[list_jump(key, selected, set(hits.values()), len(rows), counted)]
            if counted and key == ord("g"):
                second_g_until = time.monotonic() + 1.0
            message = ""
        elif rows and key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            step = -repeat if key in (curses.KEY_UP, ord("k")) else repeat
            message = ""
            cursors[page] = keys[max(0, min(selected + step, len(rows) - 1))]
        elif key == ord("v") and (page == "card" or section == "cards"):
            message = view_card(card_view["path"] if page == "card"
                                else card_path(rows[selected]["target"], rows[selected]))
            preview.clear()
            screen.clearok(True)
        elif section == "cards" and key in (curses.KEY_ENTER, 10, 13):
            row = rows[selected]
            card_view = open_card(row["target"], row)
            card_offset = 0
            history.append(page)
            page, message = "card", ""
        elif section == "seats" and key in (curses.KEY_ENTER, 10, 13):
            seat = seat_view(rows[selected], records.get(keys[selected], {}))
            seat_offset, seat_follow = 0, True
            history.append(page)
            page, message = "seat", ""
        elif section in ("failures", "alerts") and key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT, ord("l")):
            failure_scroll = dict(selection=(page, keys[selected]), offset=0)
            message = ""
        elif section in ("runs", "finished") and page == "runs" and runs_repo_tree.active \
                and key in (curses.KEY_RIGHT, ord("l")):
            ident = run_ident(records, rows[selected])
            expanded.add(ident)
            message = ""
        elif section in ("runs", "finished") and key in (curses.KEY_ENTER, 10, 13):
            expanded ^= {row_run(records, rows[selected], section)}
            message = ""
        elif section == "agents" and key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT, ord("l")) \
                and not rows[selected].get("tmux"):
            message = ""
            if key in (curses.KEY_ENTER, 10, 13):
                identity = reopen_identity(records.get(keys[selected], {}))
                if identity:
                    pending_chat = keys[selected], identity
        elif section not in (None, "notices", "repo_group") and key in (curses.KEY_ENTER, 10, 13, ord("n"), ord("z")):
            if key == ord("z") and section != "agents":
                message = "Select an agent to zoom"
                continue
            if key == ord("n") and section != "agents":
                message = "Select an agent to " + ("open" if settings.tmux_jump == "split" else "split")
                continue
            current, _, _ = take_snapshot()
            chosen_key = rows[selected].get("chat") or keys[selected]
            target = next((row for row in current[section] if row["key"] == chosen_key), None)
            if not target:
                message = "Selection is no longer active"
            elif key == ord("z"):
                message = zoom_session(target, settings)
            elif page == section == "agents" and key == ord("n") and pane_number is not None:
                message = open_in_numbered_pane(target, pane_number, rows[selected].get("title") or rows[selected]["name"])
            elif section == "agents":
                # In split mode Enter and n swap: Enter splits, n opens the usual popup.
                if (key == ord("n")) != (settings.tmux_jump == "split"):
                    message = split_session(target, screen, jump_if_shared=key != ord("n"))
                else:
                    message = focus_session(target, settings)
            preview.clear()
            screen.clearok(True)
            refresh_at = 0


def show_pane():
    # Esc means back here, so answer it without curses' default one-second wait.
    os.environ.setdefault("ESCDELAY", "25")
    settings = dashboard_settings()
    with saved.dashboard_mark():
        curses.wrapper(run, settings)

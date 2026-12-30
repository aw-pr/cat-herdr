"""Interactive view of live agents and Autometta's operator inbox."""

import calendar
import curses
import json
import os
import re
import shutil
import subprocess
import sys
import time
import textwrap
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import lru_cache, partial
from pathlib import Path
from collections import Counter

from als_alerts import LABELS, controller_home, current_alerts, current_notices
from als_tmux import PROVIDER_COMMANDS, agent_panes, fallback_state, output, pane_matches
from als_runs import (active_runs, card_progress, failure_card, finished_runs, orchestrators, owns_agent, run_card_rows, run_cards,
                      run_figures, stage_models)
from src.cat_herdr import saved
from src.cat_herdr.activity import bind_codex_panes
from src.cat_herdr.build import build_label
from src.cat_herdr.quota import quota_header, quota_palette, read_quota
from src.cat_herdr.als_pane import SAVED_CHATS_HELP, TMUX_HELP, saved_chats_page, open_agent_group, open_in_numbered_pane, numbered_pane_hint
from src.cat_herdr.als_pane import TimedRead, background_refresh, next_key, PANE_SCAN_FAILED
from src.cat_herdr.als_pane import (ACTIVITY_DETAIL_LINES, ActivityFeed, inline_activity, gaps_fit, chat_fields, chat_hint_spot, chat_provider, paint_feed, paint_inline,
                                    read_activity, with_activity_hint, prepare_agents,
                                    CHAT_HINTS, CHAT_SHORT_HINTS, CHAT_MIN_ROOM, chat_activity, yield_rows, row_ink, title_chats, read_titles, flat_text, messages_in_full, turn_in_view)
from src.cat_herdr.als_pane import (hold_turns, attach_hint, fold_hint, chat_actions, chat_arrows, repo_arrows, cells, OPEN_PROMPT, FOOTER_TWO_ROWS_HEIGHT, recent_finished, unfold_new_live_runs, footer_hints, stacked_hints, fullest_footer, hint_line, view_hints, RowCapture, Shutdown, ending_on_shutdown_signals, AGENTS_HELP, CARD_STATES, HELP_TITLES, RUNS_HELP, SESSION_COLUMNS_HELP,
                                    AgentRepoTree, RunRepoTree, SEAT_ACTIVITY_HELP, agent_list, agent_row_fields,
                                    card_seats, draw_seat_activity, paint_seat_row, seat_card_key,
                                    seat_detail_lines, seat_view,
                                    caller_client, card_cells, card_detail_lines, card_layout, chat_detail_line,
                                    card_row_text, card_status, card_try, edge_card_columns, last_turn, numbered, paint_hop,
                                    list_name, list_row_gutter, row_name_layout, model_span, nested_attach, open_chat_in_tmux, pane_attach, popup_jump, run_row_models,
                                    paint_card_row, fold_all, paint_orchestrator_row, paint_subscription_header, paint_header_spans,
                                    paint_session_rows, read_tmux_sessions, reopen_identity, run_model_details,
                                    seat_states, session_caption, session_chats, show_settings, show_subscription_usage, zoom_session)
from src.cat_herdr.native import link_parents, merge_rows, pane_hints, published_identity, snapshots
from src.cat_herdr.usage import Usage, held, session_usage
from src.cat_herdr.config import Settings, dashboard_settings
from src.cat_herdr.list_view import load_list_views, toggle_list_view
from src.cat_herdr.subscription_usage import SubscriptionUsage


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


PROVIDERS = {"cc": "Claude", "codex": "Codex", "opencode": "OpenCode", "pi": "Pi"}
PROVIDER_COLOURS = {
    "cc": (209, curses.COLOR_YELLOW),
    "codex": (80, curses.COLOR_CYAN),
    "opencode": (252, curses.COLOR_WHITE),
    "pi": (177, curses.COLOR_MAGENTA),
}
HOOK_GUIDE = "docs/hooks.md"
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
COUNT_HELP = ("3j  3↓", "a count before a move repeats it, as in vim")
JUMP_HELP = (("g  G", "first or last row; 5G goes to row five"),
             ("H M L", "top, middle or bottom row on screen"),
             ("C-u C-d", "half a screen up or down; PgUp PgDn a whole screen"))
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
        ("Views", (("o", "back to Agents"), ("r", "Runs"), ("a", "Alerts"))),
        BACK_HELP,
    ),
    "sessions": (
        ("Select", (("↑ k  ↓ j", "select a session; the preview follows"), COUNT_HELP,)),
        ("Act on the selection", (
            ("Enter", "jump to or attach the session"),
            ("x", "close the session, after y/n"),
            ("", "The dashboard's own session is protected."),
        )),
        SESSION_COLUMNS_HELP,
        BACK_TMUX_HELP,
        TMUX_HELP,
    ),
    "card": (
        ("Read", (
            ("↑ k  ↓ j", "scroll a line"), COUNT_HELP,
            ("PgUp PgDn", "scroll a page; Space also pages down"),
            ("^u  ^d", "scroll half a page"),
            ("g  G", "jump to the top or the end"),
            ("v", "open the card in nvim or vim, read-only"),
        )),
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
    title_chats(rows, records)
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
                screen.addstr(0, room - 9, "cat-herdr", curses.A_DIM)
            if height >= 2:
                hint = "Esc back · s Hook setup · , Settings" if setup is None else "Esc back"
                if last:
                    hint += " · ↑↓ scroll" if room >= 40 else " · ↑↓"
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
        paint_session_rows(line, visible, selected, chats, palette, width, stride, now)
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
                                 str(Path(__file__).with_name("cat-herdr")), "--dash"], capture_output=True, text=True)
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

    Codex chats in tmux share one app-server process and carry no session id,
    so a session's hook record leads to its tmux row by name: the tmux session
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


def visible_rows(groups, selected, lines):
    """Lay out each nonempty section, keeping the selected row in view."""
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
    remaining = capacity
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
        if rows and selected_page == "agents" else "")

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
                x += len(fold) + 2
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
        # x is two past whatever was drawn last; the last column stays blank.
        build_x = width - 1 - len(build)
        if build and build_x >= x:
            put(heading_y, build_x, build, muted)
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
            if i == selected:
                arrows = hint_line(*repo_arrows(row, runs_tree))
                if cells(caption) + 2 + cells(arrows) <= room:
                    put(y, 4 + cells(caption), arrows, muted)
            y += 1
            continue
        if section == "failures":
            put(y, 0, "›" if i == selected else " ", ink)
            label_room = room if i in marks else width - 2
            put(y, 2, alert_label(row, main_width=label_room), palette.get(curses.COLOR_RED, 0), limit=label_room)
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
                               palette, emphasis, "↵ activity" if i == selected else "")
            elif row.get("run") is None and 0 <= y < height and room > 3:
                card_room = room - int(y == height - 1)
                card_columns = (edge_card_columns(shared_layout, card_room, row, row.get("live"))
                                if card_room < card_width else shared_layout)
                paint_card_row(screen, y, card_x, row, " ", card_room, row.get("live"),
                               card_columns, palette, emphasis, "↵ open" if i == selected else "")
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
                        put(y, figure_x, figure, muted)
                        fields_edge = right_edge = figure_x
                        occupied = max(occupied, figure_min - label_x + 1)
                        break
                note = finished_note(record, fields_edge - label_x - note_offset - 2)
                if note:
                    occupied = note_offset + len(note)
            hint = row_hint(section, row, record, pages) if chosen else ""
            if hint and label_x + occupied + len(hint) + 3 < fields_edge:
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
            if hint and section == "agents":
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
        if i in agent_figures and not hide_figure:
            figure_x, figure = agent_figures[i]
            put(y, figure_x, figure, muted)
            right_edge = figure_x
        elif run_segments:
            x = right_edge = right_edge - model_span(run_segments)
            for text, style in run_segments:
                put(y, x, text, style)
                x += sum(map(cell_width, text)) + 2
        elif note:
            note_x = label_x + note_offset
            put(y, note_x, note, muted)
            text_end = note_x + len(note)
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
        if hint and section == "agents" and label_x is None:
            overlay = True
        if overlay:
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
        pages["agents"] = agent_list(chats, show_without_tmux)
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
                                           list_views=list_views, idle=idle), pane=sys.modules[__name__]):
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

"""Cat Herdr shows the foreground Claude Code and Codex agents in tmux.

USAGE
  cat-herdr [-w] [-a] [-b]
  cat-herdr -d | --dash | --pane
  cat-herdr save
  cat-herdr restore [-n] [--from N] [name...]
  cat-herdr restore --from-disk [--pick N,...]
  cat-herdr restore --layout NAME [--from N] [-n|--dry-run] [--programs]
                    [--if-exists replace|rename|leave]
  cat-herdr restore --all [--from N] [-n|--dry-run]
  cat-herdr saves
  cat-herdr --session-state <name> [claude|codex]
  cat-herdr install-shortcut [--existing <command>]
  cat-herdr hook-event PROVIDER
  cat-herdr hook-adapter PROVIDER
  cat-herdr statusline claude
  cat-herdr config --check
  cat-herdr --version

With no options, open the dashboard in a terminal or print a table when piped.

OPTIONS
  -w, --watch   refresh the table every 2s (q or Ctrl+C to quit in a terminal)
  -a, --all     include tmux sessions without a foreground agent
  -b, --brief   print working/total for a status bar, or nothing if empty
  -d, --dash    open the interactive dashboard (also --pane)
  save          save chats from tmux so you can reopen them after a reboot
  restore [-n] [--from N] [name...]
                reopen the saved chats in tmux; -n lists what would open and opens nothing;
                uses save N from cat-herdr saves; names reopen only the chats
                with that name or tmux session
  restore --from-disk [--pick N,...]
                list recent interactive chats found in Claude Code and Codex transcripts and open
                nothing; --pick N,... opens the numbered ones; names are taken from folders
  restore --layout NAME [--from N] [-n|--dry-run] [--programs]
                rebuild one saved tmux session with its windows, splits, shells and chats
                in a new detached session. Preview with -n or --dry-run. A pane that showed
                another tmux session is attached to it again and the pane that ran the
                dashboard runs it again; one that cannot be attached opens a shell and the
                output says why. --programs also starts the programs you list under
                [restore.programs] in config.toml in the panes saved with exactly that
                program name, which editors still need; other panes get a shell.
                When a session of that name is in tmux, a terminal is asked once: Enter
                replaces it, n restores the saved one under a new name such as NAME-2 and
                l leaves it. --if-exists replace|rename|leave answers in advance; without
                a terminal and without it the session is left and the command exits 1.
                A replace builds the saved session beside the old one, moves every tmux
                client over and then closes the old one, which ends programs left in the
                background of its shells. A busy session is never replaced: one where a
                pane has a program in front other than its own shell, a nested tmux
                client or the dashboard, such as an editor, a script or a chat.
  restore --all [--from N] [-n|--dry-run]
                restore a whole save: rebuild every saved tmux session that is not in tmux,
                with its windows, splits and chats, and reopen the chats saved without a layout.
                Nested tmux clients and the dashboard pane come back as with --layout; the
                last line counts the panes left as shells, as in 1 not attached.
                Starts the programs you list under [restore.programs] and follows
                [restore.sessions] and skip_folders in config.toml. -n or --dry-run reviews
                what would happen and changes nothing. Exits 1 when a session failed.
                --all takes --if-exists too. A session in tmux that differs from the saved
                one and is not busy is offered: the review says it can be replaced or
                restored under a new name, and a terminal is asked once about all of them.
                Sessions that are back already, are busy or follow a settings rule are left.
  saves         list the saves kept for 7 days, newest first
  --session-state <name> [claude|codex]
                print the state of the named session's active pane
  install-shortcut [--existing <command>]
                set up the optional `ch` shortcut next to this launcher
  config --check
                validate dashboard settings and the programs restore may start
                (see config --help)
  --version     print the installed version
  --version     print the version and commit
  -h, --help    show this help

AGENTS KEYS
  t             switch between the flat list and the repo tree
  c             toggle recent messages under each agent in either view
  Right / l     open the selected chat's live tmux preview below the list
  Left / h      close the preview without changing the message lines
  ?             show help for the current page

To show Claude's remaining context, use the shipped claude-statusline.sh
(requires jq and git). In a custom script with the input JSON in $input, add:
  printf '%s\\n' "$input" | cat-herdr statusline claude >/dev/null 2>&1 || true

The where column identifies the session, window and pane. A trailing * on
the directory means a client is attached. Model names are shown when supplied
by a matching launcher entry. An unrecognised state is displayed as ?.
"""

import hashlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .als_tmux import agent_panes, fallback_state, output, state_of

HERE = os.path.dirname(os.path.realpath(__file__))
TC_CORE = os.path.join(HERE, "_tc-core.sh")

# How long a --brief answer may be reused. Below the status interval, so the
# count is never more stale than the bar itself.
BRIEF_CACHE_SECONDS = 4

STATE_COLOUR = {"working": "\033[33m", "idle": "\033[32m", "?": "\033[90m"}
RESET = "\033[0m"
TTY = sys.stdout.isatty()

KNOWN_FLAGS = {"-h", "--help", "-w", "--watch", "-a", "--all", "-b", "--brief",
               "-d", "--dash", "--pane", "--version"}
USAGE = ("usage: cat-herdr [-h] [-w] [-a] [-b] [-d] [--version] "
         "[--session-state <name>] [install-shortcut] [config] [save] [restore] [saves]")


def suffix_table():
    """suffix -> (agent, model), read from _tc-core.sh so it cannot drift."""
    out = {}
    if not os.access(TC_CORE, os.X_OK):
        return out
    for line in output(TC_CORE, "table").splitlines():
        parts = line.split("|")
        if len(parts) == 5:
            out[parts[0]] = (parts[1], parts[2] or "default")
    return out


def tidy(path):
    return path.replace(os.path.expanduser("~"), "~")


def tmux_rows(show_all):
    panes = agent_panes()
    table = suffix_table() if panes else {}
    fmt = "#{session_name}\t#{pane_current_path}\t#{session_attached}"
    sessions = {}
    for line in output("tmux", "list-sessions", "-F", fmt).splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            sessions[parts[0]] = parts[1:]
    rows = []
    occupied = set()
    for pane in panes:
        session = pane["session"]
        occupied.add(session)
        agent = "claude" if pane["source"] == "cc" else pane["source"]
        name = pane["tag"] or session
        suffix = name.rsplit("-", 1)[-1] if "-" in name else ""
        launcher, model = table.get(suffix, (None, "-"))
        path = tidy(pane["cwd"])
        if sessions.get(session, ("", "0"))[1] != "0":
            path += " *"
        rows.append([pane["name"], agent, model if launcher == agent else "-",
                     fallback_state(pane), pane["address"], path])
    if show_all:
        for name, (path, _) in sessions.items():
            if name not in occupied:
                rows.append([name, "", "", "-", "session", tidy(path)])
    rows.sort(key=lambda row: row[0])
    return ["name", "agent", "model", "state", "where", "dir"], rows


def table_lines(headers, rows):
    if not rows:
        yield "  no agents running", "", ""
        return
    widths = [max(len(h), *(len(str(r[i])) for r in rows)) for i, h in enumerate(headers)]
    yield ("  " + "  ".join(h.upper().ljust(w) for h, w in zip(headers, widths))).rstrip(), "", ""
    state_col = headers.index("state")
    for r in rows:
        cells = [str(v).ljust(w) for v, w in zip(r, widths)]
        state = str(r[state_col])
        prefix = "  " + "  ".join(cells[:state_col]) + "  "
        suffix = cells[state_col][len(state):] + "  " + "  ".join(cells[state_col + 1:])
        yield prefix, state, suffix.rstrip()


def watch_table(screen, show_all):
    import curses

    try:
        curses.curs_set(0)
    except curses.error:
        pass
    styles = {}
    if curses.has_colors():
        curses.use_default_colors()
        for index, (state, colour) in enumerate((("working", curses.COLOR_YELLOW), ("idle", curses.COLOR_GREEN)), 1):
            curses.init_pair(index, colour, -1)
            styles[state] = curses.color_pair(index)
        styles["?"] = curses.A_DIM

    while True:
        headers, rows = tmux_rows(show_all)
        # Keep the physical screen intact until curses can diff the complete frame.
        screen.erase()
        try:
            screen.addstr(f"  agents · q quit · tmux · {time.strftime('%H:%M:%S')}\n\n")
            for prefix, state, suffix in table_lines(headers, rows):
                screen.addstr(prefix)
                screen.addstr(state, styles.get(state, 0))
                screen.addstr(suffix + "\n")
        except curses.error:
            pass  # The table reached the bottom of the pane.
        screen.refresh()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            screen.timeout(max(1, int((deadline - time.monotonic()) * 1000)))
            key = screen.getch()
            if key in (ord("q"), 3):
                return
            if key in (curses.ERR, curses.KEY_RESIZE):
                break


def warn_shortcut_collision(in_use):
    # `command -v` prints a bare name for a shell function or builtin.
    what = "defined in your shell" if in_use == "ch" else in_use
    sys.stderr.write(f"ch is already in use ({what}) and was left untouched; "
                     "the canonical command remains cat-herdr\n")


def canonical_launcher():
    # A package manager's bin dir (Homebrew's opt/bin, uv's ~/.local/bin) is
    # usually a symlink farm into a Cellar or tool venv. sys.argv[0] gets
    # resolved through that farm by the time Python sees it, so look cat-herdr
    # up on PATH instead: that is the path the shortcut must sit next to.
    found = shutil.which("cat-herdr")
    return Path(found or sys.argv[0]).absolute()


def points_at(shortcut, canonical):
    try:
        return os.path.samefile(shortcut, canonical)
    except OSError:
        return False


def install_shortcut(existing):
    canonical = canonical_launcher()
    shortcut = canonical.parent / "ch"
    if os.path.lexists(shortcut):
        if not points_at(shortcut, canonical):
            warn_shortcut_collision(shortcut)
        return
    in_use = existing.strip().partition("\n")[0] or shutil.which("ch")
    if in_use:
        warn_shortcut_collision(in_use)
        return
    try:
        shortcut.symlink_to(canonical)
    except FileExistsError:
        if not points_at(shortcut, canonical):
            warn_shortcut_collision(shortcut)


def run_install_shortcut(rest):
    existing = ""
    if rest[:1] == ["--existing"]:
        existing = rest[1] if len(rest) > 1 else ""
    elif rest:
        sys.exit("usage: cat-herdr install-shortcut [--existing <command>]")
    install_shortcut(existing)


def print_version():
    from .build import build_label
    print(f"cat-herdr {build_label()}")


def main():
    args = sys.argv[1:]
    if args[:1] == ["save"]:
        from . import als_pane, saved
        return saved.command(args[1:], als_pane)
    if args[:1] == ["saves"]:
        from . import saved
        return saved.saves_command(args[1:])
    if args[:1] == ["restore"]:
        from . import als_pane, saved
        return saved.restore_command(args[1:], als_pane)
    if args[:1] == ["statusline"]:
        if args != ["statusline", "claude"]:
            sys.exit("usage: cat-herdr statusline claude")
        from .native import statusline_claude
        return statusline_claude()
    if args[:1] in (["hook-event"], ["hook-adapter"]):
        from .native import command
        return command(args)
    if args and args[0] == "config":
        from .config import run_config
        run_config(args[1:])
        return
    if args and args[0] == "install-shortcut":
        run_install_shortcut(args[1:])
        return
    if not args and sys.stdin.isatty() and TTY:
        args = ["--dash"]
    if any(a in ("-h", "--help") for a in args):
        print(__doc__.strip())
        return
    if "--version" in args:
        print_version()
        return
    if args and args[0] == "--session-state":
        if len(args) not in (2, 3) or (len(args) == 3 and args[2] not in ("claude", "codex")):
            sys.exit("usage: cat-herdr --session-state <name> [claude|codex]")
        target = "=" + args[1] + ":"
        if len(args) == 3:
            print(state_of(output("tmux", "capture-pane", "-p", "-t", target), args[2]))
        else:
            active = output("tmux", "display-message", "-pt", target, "#{pane_id}").strip()
            pane = next((p for p in agent_panes() if p["pane"] == active), None)
            print(fallback_state(pane) if pane else "?")
        return
    if any(arg in ("-d", "--dash", "--pane") for arg in args):
        if len(args) != 1:
            sys.exit("usage: cat-herdr -d  (or cat-herdr --dash)")
        if not (sys.stdin.isatty() and TTY):
            sys.exit(f"cat-herdr {args[0]} needs an interactive terminal")
        from .als_pane import show_pane
        show_pane()
        return
    for arg in args:
        if arg.startswith("-") and arg not in KNOWN_FLAGS:
            sys.exit(f"{USAGE}\ncat-herdr: error: unrecognized option: {arg}\n"
                     "Try 'cat-herdr --help' for more information.")
    watch = any(a in ("-w", "--watch") for a in args)
    show_all = any(a in ("-a", "--all") for a in args)
    brief = any(a in ("-b", "--brief") for a in args)

    if brief:
        # A status line asks every client, every interval, so the same answer
        # gets computed several times a second apart. Cache it briefly: the
        # count is worth nothing more precise than the refresh interval anyway.
        server = os.environ.get("TMUX") or os.environ.get("TMUX_TMPDIR", "")
        cache_key = hashlib.sha256(os.fsencode(server)).hexdigest()[:16]
        cache = os.path.join(tempfile.gettempdir(), f"cat-herdr-brief-{os.getuid()}-{cache_key}")
        try:
            if time.time() - os.path.getmtime(cache) < BRIEF_CACHE_SECONDS:
                with open(cache) as fh:
                    sys.stdout.write(fh.read())
                return
        except (OSError, ValueError):
            pass

        headers, rows = tmux_rows(False)
        working = sum(1 for r in rows if r[3] == "working")
        # Nothing to say when nothing is running, so say nothing: a status line
        # is worth more empty than padded.
        out = f"{working}/{len(rows)}\n" if rows else ""
        try:
            tmp = f"{cache}.{os.getpid()}"
            with open(tmp, "w") as fh:
                fh.write(out)
            os.replace(tmp, cache)   # atomic, so a reader never sees half a line
        except OSError:
            pass
        sys.stdout.write(out)
        return

    if not shutil.which("tmux"):
        sys.stderr.write("cat-herdr: tmux not found on PATH; install tmux to list agents\n")

    if watch and TTY and sys.stdin.isatty():
        import curses
        curses.wrapper(watch_table, show_all)
        return

    while True:
        headers, rows = tmux_rows(show_all)
        lines = []
        if watch:
            lines.append(f"  agents · tmux · {time.strftime('%H:%M:%S')}")
        lines.append("")
        for prefix, state, suffix in table_lines(headers, rows):
            if TTY and state in STATE_COLOUR:
                state = f"{STATE_COLOUR[state]}{state}{RESET}"
            lines.append(prefix + state + suffix)
        lines.append("")
        if watch and TTY:
            print("\033[H" + "\033[K\n".join(lines) + "\033[J", end="", flush=True)
        else:
            print("\n".join(lines), flush=watch)
        if not watch:
            return
        time.sleep(2)


def run():
    try:
        return main()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    status = run()
    if status:
        sys.exit(status)

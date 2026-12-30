"""Task groups and command help shared by both launchers."""

VIEW = """Watch Claude Code and Codex in tmux
  cat-herdr           Open the dashboard in a terminal or show a table if piped.
  -d, --dash, --pane  Open the dashboard in an interactive terminal.
  -w, --watch         Refresh the table every two seconds. Press q in the
                      interactive table or Ctrl+C to quit.
  -a, --all           Include sessions without a foreground agent in the table.
  -b, --brief         Print working/total for a status bar, or nothing if empty.
  NAME is the exact tmux session name.
  --session-state NAME [claude|codex]
      Print the state of its active pane. Add claude or codex to specify
      which agent to look for."""

SAVE = """  cat-herdr save
      Save chats and window layouts from tmux. Report what was saved or
      skipped. You can save windows even without chats."""

SAVES = """  cat-herdr saves
      List saves by number, newest first, with chats added and removed.
      Use the number after --from when you run cat-herdr restore."""

RESTORE = """  N is a save number from cat-herdr saves. The default is the current save.
  name is a saved chat name or tmux session name. You can give several.
  Square brackets mark optional parts. A vertical bar separates alternatives.
  cat-herdr restore [-n] [--from N] [name...]
      Reopen saved chats in tmux. Give names to reopen only matching chats.
  --from N       Use save N for chats, a session layout or the whole save.
  -n, --dry-run  Preview what would open without opening anything.

  NAME is the exact saved tmux session name.
  cat-herdr restore --layout NAME [--from N] [-n|--dry-run] [--programs]
      Rebuild the session with its windows, splits and chats, detached.
      Reconnect nested tmux clients where possible and restart the dashboard
      in its saved pane. Other panes normally open shells.
  --programs     With --layout, start programs listed in [restore.programs]
                 in panes saved with the same program name.
  cat-herdr restore --all [--from N] [-n|--dry-run]
      Restore the whole save, including sessions without chats and chats
      without layouts. Apply session and folder rules and start configured
      programs. Only existing sessions offered in the review can change.
  --if-exists replace|rename|leave
      With --layout or --all, answer the terminal prompt in advance.
      replace moves clients to the rebuilt session and closes the old one.
      This can end background jobs. Busy sessions are never replaced.
      rename restores under a new name and keeps the old session.
      leave skips that session. Without --if-exists, Cat Herdr asks in a
      terminal and leaves existing sessions alone if there is no terminal.

  For --pick, N is a chat number from the --from-disk list.
  cat-herdr restore --from-disk [--pick N,...]
      List recent interactive chats from Claude Code and Codex transcripts
      without opening them. This works even without a save.
  --pick N,...   Open chats by number from --from-disk. Separate the numbers
                 with commas."""

CONFIG = """  cat-herdr config --check
      Validate settings in $XDG_CONFIG_HOME/cat-herdr/config.toml
      (default ~/.config/cat-herdr/config.toml).
  --check  Check settings and executables in [restore.programs] and
           [restore.sessions]. If the file is missing, say defaults apply."""

SHORTCUT = """  COMMAND is the output of command -v ch in your shell.
  cat-herdr install-shortcut [--existing COMMAND]
      Create the optional ch shortcut beside cat-herdr if the name is free.
  --existing COMMAND  Pass the quoted result so a shell alias or function
                      also counts as a name already in use."""

PROVIDER = "  PROVIDER is claude, codex, opencode or pi."
ADAPTER = """  cat-herdr hook-adapter PROVIDER
      Print the provider's status adapter without installing it."""
EVENT = """  cat-herdr hook-event PROVIDER
      Read a JSON event from standard input, record it and print the status
      label. Installed adapters call this command."""
STATUSLINE = """  cat-herdr statusline claude
      Read Claude status line JSON from standard input to record remaining
      context and model details when available."""

INFO = """Check the version or get help
  --version   Print the version and the commit when known.
  -h, --help  Show this guide. Put the flag after a command for its help."""

EXAMPLES = """Examples of saving and restoring
  cat-herdr save                 Save the current chats and windows.
  cat-herdr saves                Find the number of an earlier save.
  cat-herdr restore --from 2 -n  Preview chats from the second save listed.
                                 Nothing opens."""

MAIN = "\n\n".join((
    VIEW,
    "Save and restore chats and windows\n" + SAVE + "\n" + SAVES + "\n\n" + RESTORE,
    EXAMPLES,
    "Check settings and set up a shortcut\n" + CONFIG + "\n" + SHORTCUT,
    "Connect status feeds\n" + "\n".join((PROVIDER, ADAPTER, EVENT, STATUSLINE)),
    INFO,
))

COMMANDS = {
    "save": SAVE,
    "saves": SAVES,
    "restore": RESTORE,
    "config": CONFIG,
    "install-shortcut": SHORTCUT,
    "hook-adapter": PROVIDER + "\n" + ADAPTER,
    "hook-event": PROVIDER + "\n" + EVENT,
    "statusline": STATUSLINE,
}


def show_command_help(args):
    if len(args) == 2 and args[1] in ("-h", "--help") and args[0] in COMMANDS:
        print(COMMANDS[args[0]])
        return True
    return False

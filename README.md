# Cat Herdr

<img src="https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/lion-badge.png" width="72" height="72" align="right" alt="Cat Herdr’s gold lion">

**Keep your coding agents organised in tmux and pick up where you left off after a restart.**

Cat Herdr is a terminal dashboard for people running several Claude Code and Codex chats in tmux. It finds the chats you already started, lets you switch between them, and keeps a save history so you can bring back your chats, window layouts and nested tmux sessions.

![A tour of fourteen chats in one tmux window: moving through the list, the selected chat’s live terminal below it, the latest prompt and reply of every chat, a chat opened in a popup and two more in numbered panes, then the saved chats and the restore grid](https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/screenshots/tour.gif)

*Demo data, driven by hand · 170 columns × 60 rows · Beta. Long pauses are shortened. The close views and the caption line were added afterwards.*

![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![MIT licence](https://img.shields.io/badge/licence-MIT-green)
[![CI](https://github.com/aw-pr/cat-herdr/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/aw-pr/cat-herdr/actions/workflows/ci.yml)

## Install

Cat Herdr needs macOS or Linux, tmux and Python 3.9 or later.

For the numbered panes and restore grid shown in the demo,
[install from GitHub with uv](https://github.com/aw-pr/cat-herdr/blob/main/docs/controls.md#installation-and-settings-tips).
The Homebrew and PyPI commands below install the latest release.

**Homebrew (macOS)**

```sh
brew install aw-pr/cat-herdr/cat-herdr &&
cat-herdr install-shortcut --existing "$(command -v ch || true)"
```

**uv (verified on Linux)**

Install tmux with your system package manager.

```sh
uv tool install cat-herdr &&
cat-herdr install-shortcut --existing "$(command -v ch || true)"
```

Homebrew installs tmux for you. The optional second line sets up `ch` when
the name is free. If your shell cannot find the uv install, run
`uv tool update-shell` and open a new shell.

## First run

Start Claude Code or Codex as usual in tmux, then open Cat Herdr:

```sh
tmux new -d -s web claude    # or codex
cat-herdr
```

If the shortcut is available, `ch` also opens the dashboard. For an
alternative, check `command -v cath` and, if free, add
`alias cath='cat-herdr'` to `~/.zshrc` or `~/.bashrc`, then open a new shell.

## Controls

| What you want to do | Key |
| --- | --- |
| Move between chats | `↑` or `↓` |
| Jump to the selected chat | `Enter`. Prefix then `d` returns from a popup or a separate tmux attach. With tmux session switching, prefix then `L` returns to the previous session. |
| See the selected chat below the list | `→` opens the live preview. `←` closes it. |
| Group chats by repository | `t` |
| Browse saves and recover chats | `s` |
| Open Help | `?` |

Press `V` once from the default view to follow all chats below the list,
or `c` to see each chat’s latest prompt and reply under its name.
Inside tmux 3.2 or later, `Enter` opens a chat from another session in a
popup by default. Press `Ctrl-b` then `d` to return with the default prefix.

In the split window in the demo, Cat Herdr
stays on the left. Select a chat and type `2n` to open it in the top right
pane or `3n` for the bottom right. Panes are numbered from 1 in reading order.

[Agents screenshot](https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/screenshots/agents.png) ·
[Full controls reference](https://github.com/aw-pr/cat-herdr/blob/main/docs/controls.md) ·
`man cat-herdr` · `cat-herdr -h`

### Save and restore

Cat Herdr saves chats found in tmux on startup, on exit and every 15 minutes.
Save history normally spans 7 days and keeps the last save before the most
recent restart for longer. Press `s` to open Saved chats, then `B` to select the
pre-restart save. Pick the chats or whole sessions you want, review the
selection, then confirm.

Cat Herdr resumes chats with their saved model and adds no permission flags.
When a session name is already in use, one option opens the chats in a new
window of it. If a save is missing or stale, `--from-disk` finds recent
transcripts. See [reopening chats through your own launcher](https://github.com/aw-pr/cat-herdr/blob/main/docs/ai-configuration.md#reopening-chats-through-your-own-launcher)
for custom launch commands after a reboot.

[Restore grid screenshot](https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/screenshots/saved-chats.png)

| Key or command | Action |
| --- | --- |
| `s` | Open Saved chats from Agents. |
| `S` | On Saved chats, save chats and tmux windows now. |
| `r` | Restore selected chats. From a save, open the grid. Use `a` from the save tree to include whole sessions and their layouts. |
| `cat-herdr saves` | Find the number of an earlier save. |
| `cat-herdr restore [-n] [--from N] [name...]` | Reopen chats. Use `-n` to preview. |
| `cat-herdr restore --from-disk` | Find recent transcripts. Use `--pick` to reopen selected chats. |

### How it compares

| Tool category | What it does |
| --- | --- |
| Agent session managers | Start and manage agent sessions, often with their own workflow for worktrees and review. |
| tmux agent dashboards | Discover and show agents already running in tmux. Switching and monitoring are their main jobs. |
| Cat Herdr | Finds agents in your existing tmux sessions, adds a dashboard for switching, and saves the chats and layout for recovery. |

## Optional integrations

[Provider hooks and cctop](https://github.com/aw-pr/cat-herdr/blob/main/docs/hooks.md)
add richer status for Claude Code, Codex, OpenCode and Pi.
[Autometta](https://github.com/aw-pr/autometta-public) is a separate tool
for running work from stage cards. With the integration enabled, Cat Herdr
shows its runs, cards, alerts and notices.
[Runs screenshot](https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/screenshots/runs.png) ·
[Configuration guide](https://github.com/aw-pr/cat-herdr/blob/main/docs/ai-configuration.md)

[Contributor guide](https://github.com/aw-pr/cat-herdr/blob/main/CONTRIBUTING.md)

## Limitations

- Restore covers Claude Code and Codex. tmux scrollback and shell environment
  variables are outside the save.
- Without a status feed, Cat Herdr reads activity from the pane. An unfamiliar
  prompt shows `?`. Pi under Node may be missing on Linux.
- Homebrew and uv are the verified installers. The plain-text table shows
  `-` in its model column.

## Uninstall

Run this while the package is still installed. It removes the sibling
`ch` symlink only when its stored target is the installed launcher path.

```
(
  launcher=$(command -v cat-herdr) || exit 1
  case "$launcher" in /*) ;; *) exit 1 ;; esac
  [ -f "$launcher" ] && [ -x "$launcher" ] || exit 1
  shortcut="${launcher%/*}/ch"
  if [ -L "$shortcut" ] && [ "$(readlink "$shortcut")" = "$launcher" ]; then
    rm "$shortcut"
  fi
)
```

Then run `brew uninstall cat-herdr` or `uv tool uninstall cat-herdr`,
depending on how you installed it. If you added the `cath` alias, remove its
line from your shell startup file.

## Licence

MIT. See [LICENSE](https://github.com/aw-pr/cat-herdr/blob/main/LICENSE).

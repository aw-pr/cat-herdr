# Cat Herdr

<img src="https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/lion-badge.png" width="96" height="96" alt="A gold lion on a midnight blue tile">

**Cat Herdr is a terminal dashboard that finds, watches and switches between
Claude Code and Codex sessions running in tmux.** This is a beta release.

![Runtime](https://img.shields.io/badge/python-3.9%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Tests](https://img.shields.io/badge/tests-138%20passed-brightgreen)
![Status](https://img.shields.io/badge/status-beta-orange)

![The dashboard listing three agent sessions, with a live preview of the selected one](https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/screenshots/agents.png)

*The screenshots show demo sessions and a demo run.*

It needs tmux, Python 3.9 or newer, and macOS or Linux. Everything else is
optional.

## Install

### Homebrew (macOS)

```
brew install aw-pr/cat-herdr/cat-herdr &&
cat-herdr install-shortcut --existing "$(command -v ch || true)"
```

Homebrew installs tmux for you. The second line is optional and safe to
repeat: it sets up the short `ch` command next to `cat-herdr` when the name
is free on your PATH, and otherwise warns once, leaves whatever is already
using `ch` untouched, and leaves `cat-herdr` working either way.

### uv (verified on Linux)

```
uv tool install cat-herdr &&
cat-herdr install-shortcut --existing "$(command -v ch || true)"
```

Install tmux through your system package manager. If your shell cannot find
`cat-herdr` afterwards, run `uv tool update-shell` and start a new shell.

To install from the repository instead of the package index, make the first
line `uv tool install git+https://github.com/aw-pr/cat-herdr &&`.

Other installers (pipx, pip) are not yet verified.

## First run

Check the install, start an agent in a tmux session, then open the dashboard:

```
cat-herdr --version
tmux new -d -s web claude    # or codex
cat-herdr
```

Press `Enter` to jump into the session. From a plain terminal, tmux's prefix
then `d` (`Ctrl-b` `d` by default) brings you back and leaves the agent
running. When the dashboard itself runs inside tmux 3.2 or later, the session
opens in a popup over it and the same keys close the popup.

The selected chat shows its latest prompt and newest reply. Press `c` to see
them under every agent. Press `→` for the selected
chat's live preview below the list. Use `←` to close just the preview, `?` for
help and `q` to quit.

`cat-herdr --version`, the heading on Agents and Runs, and
the last line of Help show which build is running: the version and the commit,
such as `0.4.0 (8caecf7)`. A narrow pane leaves it out of the heading, so look in
Help. An install from a package index shows the version alone, as does any copy
whose commit cannot be read. A dashboard keeps the label it started with.

With no agent running, the dashboard says so and waits. It refreshes every
two seconds. If tmux is not installed, `cat-herdr` tells you.

The canonical command is always `cat-herdr`. If `install-shortcut` set up
`ch` for you, either name opens the dashboard. If you'd rather type `cath`,
or `ch` was already taken on your machine, add your own alias instead:

```
# zsh
command -v cath >/dev/null || printf '%s\n' "alias cath='cat-herdr'" >> ~/.zshrc
# Bash
command -v cath >/dev/null || printf '%s\n' "alias cath='cat-herdr'" >> ~/.bashrc
```

Start a new shell (or `source ~/.zshrc` / `source ~/.bashrc`) to pick it up.

Run `cat-herdr -h` for all options, add `--help` after a command for its own
help (for example `cat-herdr restore --help`), or use `man cat-herdr` for the
installed manual. With uv, if `man cat-herdr` can't find the page, point
`MANPATH` at the tool's venv and keep your normal manuals too:

```
MANPATH="$(uv tool dir)/cat-herdr/share/man:${MANPATH-}" man cat-herdr
```

## Controls

With no arguments, `cat-herdr` opens the dashboard in a terminal, or prints a
plain table when piped. Press `?` on a list, a full card or seat activity for its keys.
The tables below list the same keys. On Agents and Runs the main keys sit right
under the list, under the Autometta section when it shows, with the selected
row's detail and the live preview below them. Messages show on the pane's last
line. From 120 columns, the selected row also shows as many of its actions
as fit beside the text. A question on the row takes their place.

### Move

| Key | Action |
| --- | --- |
| `↑` `k`, `↓` `j` | Move the selection without opening the preview. Press `→` or `l` to open it. |
| `3j`, `3↓` | Repeat a move on Agents, Runs, Alerts, Notices and Sessions, in Help, on a full card or in seat activity. |
| `g` or `Home`, `G` or `End` | First or last row. On Agents, Runs, Alerts and Notices, `10G` or `10gg` goes to row ten. |
| `H`, `M`, `L` | Top, middle or bottom row on screen. |
| `Ctrl-u`, `Ctrl-d` | Half a screen up or down. |
| `PgUp`, `PgDn` | A whole screen up or down. |
| Click | Select a row. On Agents and on a card a click only selects; elsewhere it acts as `Enter` does. A click on a view name in the top line opens that view. |

The jumps work on Agents, Runs, Alerts, Notices, the agent picker and the
Saved chats tree, grid and archive. Sessions uses only up and down with
optional counts.

Working chats and chats waiting for input keep priority. Idle chats show
the most recently active first, with child chats under their parents.
A chat with no name of its own goes by its title, else its first prompt, else
the start of its session id.
For Codex in tmux, Cat Herdr matches the thread to its status feed and uses
recent transcript activity if the feed has no time. A dash means no time
could be established.

### Act on the selected chat

| Key | Action |
| --- | --- |
| `Enter` | Follow the row hint. `↵ split` opens a pane beside the dashboard, `↵ jump` opens the chat, and `↵ tmux` offers to reopen it. On a repo heading, toggle the group. |
| `→` `l` | Open the selected agent’s live tmux chat below the list. |
| `←` `h` | Close the live chat and keep the list as it was. In the repo tree, press again to select the heading. |
| `n` | Open the chat in a new split beside the dashboard. With `jump = "split"`, `n` opens the popup instead and the row hint shows `n popup`. |
| `3n` | Show the chat in pane 3 of the dashboard's tmux window. Any pane number works; see below. |
| `z` | Zoom the chat to fill the whole terminal, hiding the other panes in its window. Prefix then `d` returns to the dashboard and undoes the zoom. Other clients on that window see the zoom too. A chat in the dashboard's own tmux session, or any chat with `jump = "switch"`, is switched to and stays zoomed until you press prefix then `z`. |
| `Shift+N` | Open the picker for tiled agent windows. Enter opens all live sessions. |
| `m` | Manage tmux sessions, starting on the chat's session. |
| `u` | Show or hide chats without a tmux pane. |
| `t` | On Agents, group chats by repo in a tree, or return to the flat list. |
| `c` | Show or hide recent messages under all agents in either view. The live preview stays open. |
| `-` `+` | Fold every repo heading and run, or unfold every heading and live run. Finished runs stay folded. |

**Open a chat in a numbered pane.** On Agents, type a pane number then `n`: `3n` shows the selected chat in pane 3 of the tmux window Cat Herdr is in, whatever `jump` is set to. Panes count from 1 in reading order: along the top row from the left, then down, whatever order tmux made them in. The pane that takes the chat gets the focus.

- **A pane showing a nested tmux session** is switched to the chat. The session it showed carries on.
- **A pane with an idle shell** has the attach command typed at its prompt. A half-typed command line there is dropped. Prefix then `d` in that pane's inner tmux detaches and returns you to the same shell.
- **Any other pane** is refused and left alone, and the message names what is running: an editor, `ssh`, a pager or an agent, for example. A shell in copy mode, a synchronised pane, a script or a shell started inside another shell is refused too.

Cat Herdr itself must be in a tmux pane, not a popup. If another pane of the window already shows the chat's session, both stay and mirror each other, and the message says which pane.

**Open several agents together.** On Agents, press `Shift+N` then `Enter` for all live tmux agents. To pick a few, press `a` to clear the list, move with the arrows or `j` and `k`, and press Space to mark each one. Enter opens the selection. `Esc`, `b` or `q` cancels.

The picker shows how many tiles and windows will open and which tmux session will hold them. Inside tmux, Cat Herdr keeps the dashboard window and adds up to six tiles per new window. With ten sessions, `Agents 1/2` holds six and `Agents 2/2` holds four. A five-second reminder shows the outer session’s navigation keys.

| After the outer tmux prefix | Action with standard bindings |
|---|---|
| `n` / `p` | Next / previous window. Use `n` to see sessions seven onward. |
| `w` | Choose any window, including the dashboard. |
| `l` (lowercase L) | Return to the last window. |

For example, if your outer session uses `Ctrl+Alt+A` and you mapped `Hyper+A` to it, press `Hyper+A`, release it, then press `n`. With that setup, `Ctrl+B` reaches the agent inside the tile. If both layers use `Ctrl+B`, press it twice to send the prefix to the inner session.

Each tile attaches to an existing tmux session. Agents in the same session share a tile. Deselect agents running directly in the dashboard’s own session to avoid nesting it inside itself. Chats without a live tmux pane stay out of the picker. Closing the tiled windows leaves the original sessions running. Outside tmux, Cat Herdr creates a new `ch-agents` session with a numbered suffix if needed.

On Agents and Runs, each chat, run and repo heading shows its row number in
brackets after its name, as in `car-clf (3)`. Type the number, then `G` or
`gg`, to select that row: `3G` selects `car-clf (3)`. A number alone selects
nothing. The grey number after it counts the rows from the selected one:
type it, then `j` or `k`. Cards, seats and failures count as rows and show no number, so the
numbers skip over them. A run or repo heading shows its number after its
card or chat count, as in `cat-herdr · 4 chats (1)`. In a narrow pane the
numbers give way when that lets a name fit whole.
Enter toggles the selected run. Use ↑ and ↓ to move between visible headings and chats.
On a heading, Enter toggles it, ← collapses it, and → expands it or selects
its first chat if it is already expanded. On a chat, ← closes an open preview
or returns to the heading. Linked worktrees share a heading with their main
repository. The `u` filter still controls which chats appear.

Agents and Runs each remember their flat or tree view between launches. Both
default to flat. Press `t` on either page to switch, or open Help with `?`,
then `,` for Settings and change **Agents view** or **Runs view** under
**Display** with Space or Enter. Cat Herdr stores the choices in
`$XDG_STATE_HOME/cat-herdr/list-view.json` or, when `XDG_STATE_HOME` is unset,
`~/.local/state/cat-herdr/list-view.json`.

The selected row says, dimmed, what `Enter` does there: `↵ jump`, `↵ tmux`,
`↵ cards`, `↵ fold`, `↵ open card`, `↵ activity` or `↵ inspect failure`.

### Follow chat activity

Agents starts with the latest prompt and newest reply under the selected chat
only. They follow the selection. Press **`c`** to show recent messages
under all working and idle agents. Press it again to return to the previous
view. The heading and footer show `c:chat on` beside `t:tree` or `t:flat`
when space permits. While messages show, it reads `c:chat off`. Narrow panes
shorten these to `c:on` and `c:off`. The selected row also shows `[c]hat` where it fits.
This shortcut affects the whole list.

Press **`→`** or `l` to open the selected chat's live tmux preview below
the list. Press **`←`** or `h` to close it. You can use `c` before or after
opening the preview. The flat or tree view is remembered between launches.
Each launch starts with the selected chat's lines only.

A child has a `↳` before its name. Message branches line up with status dots,
and text starts under the chat name. Each chat shows two lines: your latest
prompt in cyan and the newest reply under it. A prompt with no reply yet sits
under the previous reply. Without a prompt, the latest two replies appear.
The newest line shows the local time when space permits.
Agents with no readable messages, folded repos, hidden chats and Autometta
rows get no message lines.

On shorter screens the runs below give up some rows, keeping at least a third,
so every chat can show its prompt. If that is not enough, every chat shows its
newest line, and prompts are added for the selected chat and then from the
top. With less room it shows only the selected chat's messages,
then just the list. Message lines are never selection or click targets.
The detail keeps the model, usage and age and omits a saved turn already
shown in full above.

#### Optional Activity views

| Key | Action |
| --- | --- |
| `V` | Cycle through the selected chat only, the shared feed, working chats only, and off. When chat lines are on, advance from the view `c` covered. |
| `P` | Pause the shared feed or resume at its newest message. |
| `[` `]` | Scroll the shared feed one message older or newer. Scrolling back pauses it. |

The shared feed below the detail follows listed chats in Agents order,
including rows off screen. Its highlight follows the selection unless paused.
A live status symbol beside the time disappears on pause or stale data.
An empty chat gets a waiting message. A lone reply without a prompt shares
the name row. A new prompt expands the chat to three lines below its name.
The working-only view puts up to three replies under each working agent
in the flat list and shows the shared feed in the repo tree.

The preview temporarily hides these optional views, except the selected
chat's own lines. Closing it restores the view and any pause. If a background scan cannot read the pane list
or process table, the heading says `stale` and the last good list stays visible.

Cat Herdr reads existing transcripts into memory without saving a copy.
Tool calls and automatic status markers stay out of the activity display.
Anyone looking at the screen can read prompts and replies. To hide the
preview and activity, close the preview with `←`, turn off chat lines with
`c` if enabled and cycle `V` to off if needed.

Chats without a tmux pane appear once a status feed reports them (see
[Optional integrations](#optional-integrations)). Selecting one shows its
last prompt and reply. `Enter` asks for confirmation before opening a new
tmux pane. It forks a running chat or one in an unknown state, and resumes
an exited chat.

### Save and restore

Cat Herdr saves your Claude Code and Codex chats so you can reopen them after a reboot. Chats are found in tmux: every pane with a Claude Code or Codex chat in the foreground is saved with its provider, session id, tmux session name, folder and name. A Codex chat's id comes from its status feed, its command line or the session file it has open. A status feed is the surest; press `s` in Help to set one up. OpenCode and Pi chats are skipped. The save is `saved-chats.json` in Cat Herdr's state directory.

The dashboard saves by itself when it starts, when it quits or is shut down, and every 15 minutes. Automatic saves carry on at once after a restart of tmux, such as a reboot, so `saved-chats.json` soon holds what runs now. The save from before the restart stays in the history, and Saved chats (`s` on Agents) opens it with `B`. With two dashboards open, a dashboard skips an automatic save when the save file has changed since it last read its chats and windows. `S` and `cat-herdr save` always write. An automatic save never replaces a save file of another version, such as one left by a newer Cat Herdr: the dashboard says `Unknown save file version · automatic saves off · S on Saved chats replaces it`, and `S` or `cat-herdr save` replaces the file.

Every save is also kept in a `saves` folder beside `saved-chats.json`, the history, for 7 days. An automatic save is kept only when the chats or the tmux windows changed. Some saves are kept for longer: the newest one always, the last one from before the latest restart however old it is, and the last one from before any earlier restart until the save that came after it is over 7 days old. `cat-herdr saves` lists them, newest first, with the chats added and removed since the one before, and numbers them. In `cat-herdr restore --from N`, replace `N` with the number beside the save you want.

Until you restore something from the save from before the restart, the last line of Agents and a line on Saved chats name it, for example `Save from before the restart · 2026-12-28 19:02 · 13 chats · 22 windows · s then B opens it`. In a narrow pane the line on Agents leaves out the figures and then the time. When older ones are waiting for a restore too, the line counts them, as in `1 older`. Press `s` and then `B` to select that save and open it; `B` again goes on to the next older one. `r`, `a`, `R` and `D` then work on it as on any save. The line goes once a restore from any save of the same tmux server opened something and nothing it tried failed, or found all it was asked for already running or in tmux; pressing `r` on a save whose chats all run is enough. It stays after a preview, a cancelled restore, a chat or session that failed, and a restore that could open nothing or skipped every session. The save itself stays in the history either way.

`cat-herdr restore`, `restore --layout` and `restore --all` use the current save, which soon after a restart is a new one. To restore the earlier save from the command line, find its number with `cat-herdr saves` and add `--from N`.

A save also records the windows of the tmux server, with or without a chat in them: each window's session, name and layout, and each pane's folder and the name of the program in its foreground. A pane that holds a saved chat is linked to it. For any other pane, a save also keeps the name of the tmux session that a tmux client nested in the pane shows, and which pane ran the Cat Herdr dashboard. Rebuilding a session uses these two to attach the client again and to run the dashboard in its pane. Nothing else is kept from a pane: no scrollback, command line or environment. `cat-herdr save` and `S` save the windows even when no chat is running and say how many, as in `Saved 0 chats and 2 windows`. The automatic save never writes a save without a chat. A window is left out when a folder or program name in it holds a tab or a line break. When tmux cannot list its windows, or one of them lacks a layout, a folder or a program name, the save holds chats only.

Press `s` on the Agents page to open Saved chats. The tree groups saves by day (`Today`, `Yesterday`, `2 days ago` to `6 days ago`, then the date). Each save shows its time, kind, number of chats and the chats added and removed since the save before. Expand a save to see its tmux sessions, including sessions without chats. Under each session, shell rows show the window, command and folder for each non-chat pane. These rows are informational and leave the chat counts unchanged.

For sessions without chats, use `[restore.sessions]` to mark an exact name or a prefix such as `"preview-*"` as `skipped by settings` or `rebuilt by settings`. An exact name wins, then the longest matching prefix. With no name match, `restore.skip_folders` marks a session for skipping if every pane is in or under a listed folder. A rebuild command comes only from your settings, never from a save. `cat-herdr restore --all` and the sessions you tick in the grid of `r` or `a` on Saved chats follow these rules. `R`, `cat-herdr restore` and `cat-herdr restore --layout` do not. See the [worked example](docs/ai-configuration.md#session-restore-rules).

The newest day and its newest save start open with that save selected. Up and Down, or `k` and `j`, move. `H`, `M` and `L` jump to the top, middle and bottom of the screen. Right, `l` or `Enter` opens a row. Left or `h` closes it or goes to the row it sits under. `r` restores chats under the selection: on one chat it asks on the row, and `Enter` on a chat does the same; on a save, a session or `Recent transcripts` once it is open, it opens the grid described below. Space pages nowhere on Saved chats, its archive or its reviews; `PgUp` and `PgDn` do. When every chat under the row is already running the page says `1 chat is already running` or `All N chats are already running`, and when nothing else can open it says `Nothing to restore here`. `S` saves now. `?` is Help and `Esc`, `b`, `Del` or `q` goes back to Agents.

To rebuild a whole session, select its heading in a save and press **`R`**. Review the windows, chat resumes and shell folders. Press `Esc` to cancel or `y` to recheck that exact save and create the detached session with its saved splits. A missing or changed save stops the restore. Its chats must be stopped. When a session of that name is in tmux, the review asks `work exists · Enter replace · n new name · Esc cancel` instead: Enter replaces the session as `cat-herdr restore --layout work --if-exists replace` does, `n` restores the saved session under a numbered new name and leaves the old one, and `y` does nothing. A busy session is never replaced, so its prompt is `work is running vim · n new name · Esc cancel`. For a configured launcher, use `r` on the individual chat. A pane that showed another tmux session gets a client attached to that session again, and the pane that ran the Cat Herdr dashboard runs it again. Other panes open shells, even if you configured programs under `[restore.programs]`. When a pane that showed a session has to open a shell instead, the review says why and the message afterwards ends with the count, such as `· 1 not attached`.

To restore a **whole save** from the page, select it, or any session, chat or shell row under it, and press **`a`**. It opens the grid described below, titled `Restore all · ` with the day and the save, with every chat and session ticked that can be. `Enter` opens the review and `y` there restores it, as `cat-herdr restore --all` does; with everything left ticked, the review holds the lines `cat-herdr restore --all -n` prints for the sessions it will restore. If the settings cannot be used the page shows the `config --check` message instead of the grid. On a day row or `Recent transcripts`, `a` asks you to select a save.

`a` and `r` open the same grid and differ in two ways. `a` starts with everything ticked, while `r` leaves sessions without chats clear. And from `a` a session that holds chats comes back **whole**, with its windows, splits and programs, as long as every chat of it that can be ticked is ticked. When you clear one of its chats, or when the session cannot be rebuilt, its ticked chats open one to a window instead, as they always do from `r`. If none of a session's chats can be ticked, for instance because they run elsewhere, `a` gives the session a row of its own.

`r` on a save opens a **grid** of its chats and of its sessions without chats, so that you can choose what to restore. The title is `Restore · ` with the day and the save. There is one row for each saved chat, the last used first, under the column names `Name`, `Last used`, `Created`, `Provider`, `Folder` and `State`, after a tick box: `[x]` ticked, `[ ]` clear. `Last used` is the age of the last message, such as `2h ago`, and `Created` is the local date of the first dated line of the transcript; the transcript file's own modification time is never used. Transcripts are read in the background, so a cell not read yet shows `…`, and `-` stands for a time the transcript does not give; those chats come last among the chats. When the window is too narrow for every column, `Folder` goes first, then `Created`.

On a save, every chat in the `open` state starts ticked. `r` on a session under a save opens the same grid with only that session's chats ticked, and `r` on `Recent transcripts` once it is open, or on a session under it, opens the grid of the chats listed there by the same rule. `r` or `Enter` on one chat has no grid and asks `Restore 1 chat? y yes · Esc no` on its row. In the grid, Space ticks or clears the selected row and does not move; the arrows, `k`, `j` and the jump keys of the tree move. A chat that is not `open`, the second copy of a chat saved twice included, is dimmed, has no box and cannot be ticked, and the line that counts the ticked chats, as in `3 chats ticked`, says why. `a` ticks every chat that can be ticked, or clears them when all are ticked, and `s` does the same for the sessions without chats. `Enter` works the states out again and lists only the ticked rows for review under a question such as `Restore 3 chats? y yes · Esc back`; a ticked row that can no longer be restored loses its tick, and with nothing ticked the page asks you to tick a row. Nothing opens until you press `y` there. `Esc`, `b`, `Del` or `q` goes back from the review to the grid with its ticks, and from the grid to the tree with `Restore cancelled`. The message afterwards counts the ticked rows alone, as in `Opened 3 chats`.

After the chats the grid has a row for each saved tmux session **without chats**, in save order. Its `Provider` is `session`, its `Folder` is that of its first saved pane, and it has no times. The count line then covers both kinds, as in `2 chats · 1 session ticked`. From `r` these rows start clear; `r` on such a session's own row ticks that one alone. Their states are:

| State | Meaning | Can be ticked |
| --- | --- | --- |
| `open` | It can be rebuilt, from its layout or by its command under `[restore.sessions]`. | yes |
| `exists` | tmux has a session of that name. | when it could be replaced or restored under a new name; otherwise Space says `running vim`, for example, or that it is already in tmux |
| `skipped` | Your settings skip it. | no |
| `cannot rebuild` | Its layout cannot be built, for example because a folder is gone. Space says why. | no |
| `settings error` | The settings cannot be used. Space shows the `config --check` message. Chats can still be restored from `r`. | no |

With sessions ticked, the review asks for example `Restore 1 chat · 2 sessions? y yes · Esc back` and shows the windows, panes, programs and command of each session. `y` opens the chats first and then rebuilds the sessions. Programs under `[restore.programs]` and rebuild commands **start for the ticked sessions only**. Every question comes before anything opens: first about chats whose session name is taken, then, once for all ticked sessions that are in tmux, `work exists · Enter replace · n new name · l leave · Esc cancel`, or `2 sessions exist` for several. Enter replaces them, `n` restores them under new names and `l` leaves them; each also restores the other ticked rows. `Esc` at any question restores nothing.

If the save has gone or changed since the review, or a session would now be rebuilt differently, nothing opens. The grid says `Changed since the review · Enter reviews again`, or the page `Changed since the review` when a question had been asked in between. The message afterwards counts both kinds, as in `Opened 1 chat · Restored 2 sessions`, with `· 1 failed` and `· ? explains` when a session failed, which stops none of the others, and `· N not attached` when panes that showed another session came back as shells. A session that has appeared in tmux since the questions is left alone and named, as in `work exists, left alone`.

Each chat row gives a state: `open` will reopen, `running` is already open in tmux and is left alone, `no folder` means its folder is gone, and `no claude` or `no codex` means that program is not on the `PATH`. A chat saved twice is opened once: the later copy is `dropped`, its row ends `same chat as` and the name of the chat that opens, and `cat-herdr restore` and `restore -n` print the same line. When a saved chat can open, the keys under the main list say `s:restore` with the number.

A restored chat reopens with the model, effort and flags it was running with. Cat Herdr adds no permission flags or other defaults of its own, so a chat never reopens with more permission than it had. If you want other flags, start your chats through your own launcher and have Cat Herdr reopen them through it: chats your launcher marked with `@cat-herdr-launcher`, whose key you list under `[restore.launchers]`, reopen through your launcher command. Setting this up is optional; see [Reopening chats through your own launcher](docs/ai-configuration.md#reopening-chats-through-your-own-launcher).

Each chat reopens in a tmux session of its old name and in its old folder. When a session of that name already exists, `r` gives you a choice. `w` opens the chats in a new window of it, `n` restores them in a session with a numbered new name (`name-2`, and so on), and `Esc` cancels the whole restore. Nothing already there is typed into, restarted or closed, and a chat that is already running is never opened twice. `cat-herdr restore` opens such a chat in a new window of the session and warns for each one. `-n` shows `exists` after its state. Plain restore reopens chats only. Only one Cat Herdr restores at a time: while one does, a second opens nothing and says `Another Cat Herdr is restoring`, with exit status 1 on the command line. A chat found running just before it would open is left alone.

When the save is stale or missing, `cat-herdr restore --from-disk` rebuilds the list from recent transcripts. It lists up to 30 interactive Claude Code and Codex chats whose transcripts changed in the last 7 days, newest first, and opens nothing; `cat-herdr restore --from-disk --pick 1,3` opens the numbered ones. Names are taken from folders: a Claude chat uses its last title when it has one, and each chat's tmux session is its folder's name. Chats already running, with a missing folder or not started from the command line are left out. Saved chats ends with a `Recent transcripts` row that shows the same list once you open it; `r` restores from it as from any save.

To find an older chat, press `A` on Saved chats. The archive lists every interactive Claude Code and Codex chat still kept in transcripts, with no limit of age or number, by the rules of `Recent transcripts`: chats already running, with a missing folder or not started from the command line are left out. It is a list of its own, newest message first, and it scrolls. Each row gives the time of the chat's last message as `YYYY-MM-DD HH:MM UTC`, the provider, the chat's title or else the first prompt typed, and its folder. A chat with no dated message shows its transcript file's modification time, marked `mtime`. Under the list are the selected chat's provider, session id, folder and first prompt.

In the archive, `/` opens a filter. Type any text; `Enter` applies it and `Esc` leaves the filter as it was. The filter keeps the chats whose name or title, folder or first prompt holds the text as typed, in either case, and it looks through every chat before the screen shows any. `Esc` on a filtered list clears the filter, and `Esc`, `b`, `Del` or `q` goes back to Saved chats. Browsing and filtering open nothing. Transcripts are never changed or indexed. `Recent transcripts` and `cat-herdr restore --from-disk` keep their 7 days and 30 chats.

To choose where **one chat** reopens, select it in a save, `Recent transcripts` or the `A` archive and press **`D`**. Type a tmux session name of 1 to 64 ASCII letters, digits, underscores or hyphens, starting with a letter or digit. Press `Enter` to check the provider, chat ID and destination. A free name creates a new session. An exact match opens a new window in that session. Press `y` to recheck and open just that chat, or `Esc` to cancel at either step.

For a new session, `via KEY` identifies the configured launcher marked on that saved chat. Both `{name}` and `{base}` receive the full destination. Chats from transcripts and new windows always use the built-in resume command. If the chat starts elsewhere, its folder or program becomes unavailable, or the destination or launcher changes, placement stops.

| Key | Action |
| --- | --- |
| `s` | On the Agents page, open the Saved chats page. |
| `r` | On Saved chats, restore the selected chat after `y`, or open the grid of a save or tmux session to choose what to restore: Space ticks, `a` ticks all chats, `s` all sessions without chats, `Enter` reviews, `y` restores, `Esc` goes back. |
| `R` | On a saved tmux session, preview its layout. `y` rebuilds it, `Esc` cancels. |
| `a` | On Saved chats, open the grid of the whole save that holds the selection with everything ticked. `Enter` reviews, `y` restores it and starts the programs under `[restore.programs]`, `Esc` goes back. |
| `S` | On Saved chats, save the chats and windows in tmux. |
| `A` | On Saved chats, open the archive of every chat kept in transcripts. `/` filters it, `Esc` goes back. |
| `B` | On Saved chats, select and open the save from before the restart. Again for the next older one. |
| `D` | Choose a destination for one chat. `Enter` previews, `y` opens, `Esc` cancels. |
| `Enter`, `→`, `l` | Open a day, save or session. On a chat, `Enter` asks to restore it. In the archive, `Enter` and `r` remind you to use `D`. |
| `←`, `h` | Close a row or select its parent. |
| `Del`, `Ctrl-U` while typing | Delete one character or clear the filter or destination text. |
| `?` | Open Saved chats Help from the tree, grid or archive. |
| `Esc`, `b`, `Del`, `q` | Go back one level from the tree, grid, review or archive. In the archive, `Esc` clears an active filter first. These keys cancel a layout or existing-session review. |

Square brackets mark optional parts. Use the exact saved session name for
`NAME`. For `[name...]`, give any chat or session names to match, separated
by spaces. Use numbers from `cat-herdr saves` for `--from` and from
`cat-herdr restore --from-disk` for `--pick`.

| Command | Result |
| --- | --- |
| `cat-herdr save` | Save chats and window layouts from tmux and report what was saved or skipped. |
| `cat-herdr saves` | List the saves in the history, newest first. |
| `cat-herdr restore [-n] [--from N] [name...]` | Reopen the saved chats. `-n` lists what would open and opens nothing; names reopen only the chats with that name or tmux session. |
| `cat-herdr restore --from-disk [--pick N,...]` | List recent transcripts, or open the numbered ones. |
| `cat-herdr restore --layout NAME [--from N] [-n\|--dry-run]` | Rebuild one saved tmux session, or preview it with `-n`. |
| `cat-herdr restore --layout NAME --programs` | Rebuild it and start the programs you allow in your settings. |
| `cat-herdr restore --layout NAME --if-exists replace` | Rebuild it in place of a session of that name that is already in tmux. `rename` restores it under a new name and `leave` leaves it. |
| `cat-herdr restore --all [--from N] [-n\|--dry-run]` | Restore a whole save: every session and chat that is not back yet. `-n` reviews it and changes nothing. |

Save before a reboot (not needed if the dashboard was running, as it saved when the machine shut down) and restore after it:

```sh
cat-herdr save
cat-herdr restore
```

This restores the earlier save only while it is still the current one, so before a dashboard has saved again. After that, use `cat-herdr saves` and `cat-herdr restore --from N`, or `s` then `B` in the dashboard.

To rebuild one whole session, preview it with `cat-herdr restore --layout work -n`. Use the exact saved session name in place of `work`. Add `--from 2` to use the second save listed by `cat-herdr saves`. Remove `-n` to create a detached session with the saved window names, order, sizes and splits. Each chat resumes in its chat folder. A pane that showed another tmux session gets a tmux client attached to that session again, and the pane that ran the Cat Herdr dashboard runs it again. When the client or the dashboard ends, the pane becomes your login shell in its folder. Every other pane opens a shell in its saved folder, even if it was running an editor or a server.

A pane that showed a session opens a shell instead in five cases: the saved name is not a safe session name (`unsafe session name`), tmux cannot list its clients (`could not read tmux clients`), the client would make a session show itself, directly or through other sessions (`would show itself`), the session is not in tmux (`session NAME missing`), or the client had not appeared after about three seconds (`could not attach NAME`; it is left alone and still attaches if it was only slow). The preview shows the reason on the pane's line, and the output has a line for each such pane, `shell`, its folder and the reason. The last line then ends with the count, as in `Restored 2 windows in detached session work · 1 not attached`. That is not a failure and the exit status stays 0. Cat Herdr builds the client from the checked session name and runs no command line from the save. Neither the client nor the dashboard needs `--programs`, and both come before a `[restore.programs]` entry for the pane's program name. An editor or any other program still comes back only through `[restore.programs]`.

To start such a program again, list it under `[restore.programs]` in your settings file and add `--programs` to the command. Each entry maps a saved program name to the exact command to run, starting with the absolute path of its executable. Cat Herdr runs it as written, without a shell, in the pane's saved folder. A pane whose saved name is not in your table still gets a shell, and nothing recorded in a save is ever run. Without `--programs` a layout restore ignores the table. The only other command that uses it is `cat-herdr restore --all`; on Saved chats, so do the sessions you restore from the grid of `a` or `r`. The [configuration guide](docs/ai-configuration.md) has the rules and an example.

When a session of that name is already in tmux, the command asks once on a terminal: `Session work exists. Enter replaces it · n restores it as work-2 · l leaves it:`. Enter replaces the session. Cat Herdr builds the saved session beside the old one, moves every tmux client that shows the old one into the new one, whichever terminal or pane it is in, and then closes the old one. The last line is then `Restored 2 windows in session work, replacing the old one`. `n` restores the saved session under the first free numbered name and leaves the old one alone. `l`, any other answer, the end of input or Ctrl-C leaves it, and the command exits 1. `--if-exists replace`, `--if-exists rename` or `--if-exists leave` gives the answer in advance. Without a terminal and without the option the session is left, as it is in a preview. With the option, the preview's heading says `Session work · replaces the one in tmux` or `Session work · restored as work-2`. Nothing is ever replaced without the answer or the option.

A busy session is never replaced. A session is busy when one of its panes has a program in front other than the pane's own shell, a nested tmux client, the Cat Herdr dashboard or the restore itself. An editor, a script run by a shell, a chat and an editor opened from the dashboard all make it busy. So does a pane that cannot be judged, which is reported as `something unknown`. The question then offers only the new name, as in `Session work is running vim. n restores it as work-2 · Enter leaves it:`, and `--if-exists replace` exits 1 and names the program. A program left in the background of a waiting shell is not seen, so replacing a session ends it. If a replace fails partway, the clients are moved back, the old session gets its name again and the new one is removed. If that cannot be done either, both sessions are kept and the message gives their names. An old session that became busy at the last moment, or could not be closed, stays under a spare name, which the command reports with exit status 1. When you run the command in a pane of the session it replaces, that session is closed last, after the output is complete.

Cat Herdr checks the whole layout, folders and chats before opening anything. If a chat uses a configured launcher, reopen it individually with `cat-herdr restore name`. If tmux fails partway through, inspect the new session before trying again. Cat Herdr leaves the windows it created in place.

To bring back a whole save in one go, run `cat-herdr restore --all`. Review it first with `cat-herdr restore --all -n`, which changes nothing. It uses the current save, which soon after a restart is a new one; add `--from 2` to use the second save listed by `cat-herdr saves`. It takes no names and, apart from `--if-exists`, no other option. Saved sessions are handled in save order, except that a session waits for the sessions its panes show and a session with a dashboard pane comes last. Each is handled by the first line that fits:

- A session that is already in tmux is left alone unless you say otherwise, and nothing is typed into it. The review says `exists`, or `exists · 1 chat not running` when a chat saved in it has stopped. Reopen such a chat with `cat-herdr restore name`. The line ends `· can be replaced or restored as NAME-2` when the session is offered: it has saved windows, no setting skips or rebuilds it, none of its chats needs a launcher, its layout can be rebuilt, it is not busy and it is not back already. It is back when its windows have the saved names in the saved order with the same number of panes, each of the same kind: a chat, the dashboard, a client of the same session, or none of these. Folders, programs and split sizes are not compared. A busy session's line ends `· running` and the program. On a terminal the command asks once about all the offered sessions, `Sessions desk, notes exist. Enter replaces them · n restores them under new names · l leaves them:`, and `--if-exists` answers in advance as it does for `--layout`. Every other existing session is left alone whatever the answer, and is not a failure. Replaced and renamed sessions count as restored, and their lines end `, replacing the old one` or ` as NAME-2`. With the option, the review shows an offered session under the heading `Session NAME · replaces the one in tmux` or `Session NAME · restored as NAME-2`, with its layout.
- A session your settings skip is left out and marked `skipped by settings`. A session with a rebuild command under `[restore.sessions]` gets a new detached session whose one pane runs that command, in the session's first saved folder or in your home folder when that folder is gone.
- Any other session with saved windows is rebuilt as `--layout NAME --programs` rebuilds it. Chats resume once in their saved panes, a pane that showed another session is attached to it again, also when that session was rebuilt a moment earlier in the same run, the dashboard pane runs the dashboard, a pane whose saved program name is a key under `[restore.programs]` starts that command, and every other pane opens a shell. Of two sessions that showed each other, the one saved first is attached and the other's pane opens a shell.
- A session saved without windows has its chats reopened as `cat-herdr restore` reopens them. So has a session with a chat that reopens through your launcher: its windows are not rebuilt, and the review says `layout not rebuilt (launcher)`.

A chat saved twice is opened once and its later copy is listed as `dropped`. A pane that pointed at the dropped copy, or at a chat that is already running, opens a shell in its saved folder. The settings are checked before anything is built, so an invalid file or a missing executable stops the whole restore with exit status 1. After that, a session that cannot be rebuilt, for example because a folder is gone, is reported with its reason and the others still go ahead. A session that fails part-way, whether while its windows are built, its command starts or its chats open, is removed again, so the next run can retry it. The last line counts the result, such as `Restored 4 sessions · 1 skipped · 1 failed`, and the exit status is 1 when a session failed. It ends `· N not attached` when panes that showed another session came back as shells, which is not a failure. Sessions that were already there are not counted.

For example, to have an editor come back with its files, keep a `Session.vim` in the pane's folder (`:mksession` writes one) and list the editor in your settings:

```toml
[restore.programs]
nvim = ["/usr/bin/nvim", "-S"]
```

`nvim -S` reloads the `Session.vim` in the folder it starts in, which is the pane's saved folder. Use the path of the editor on your machine.

### Help, back and quit

| Key | Action |
| --- | --- |
| `?` | Help for the current page. |
| `s` | In Help, open Hook Setup for status feeds. |
| `,` | In Help, open Settings. |
| `Esc`, `b`, `Backspace`, `Delete` | Close the preview or detail, or go back one level. On Runs, return to the previous page. |
| `q` | Quit from Agents, Runs, Alerts, Notices, a full card, seat activity, Sessions or Subscription usage. Elsewhere follow the key line. |
| `Ctrl-C` | Quit from those pages or Saved chats. |
| `Esc`, `b`, `Del`, `q` | Leave Help, Hook Setup or Settings. In Settings, `Space` or `Enter` toggles the selection. |
| tmux prefix then `d` | Detach the tmux view and return to the dashboard. The agent keeps running. |

### Subscription usage

| Key | Action |
| --- | --- |
| `U` | On Agents and Runs, open subscription usage details when enabled in Settings. |
| `Esc`, `b`, `Del` | Return to the list. |

The optional header shows Claude and Codex session and weekly usage, with time
left before each available window resets. Older readings show their age.
Narrow panes show fewer figures. The details screen lists all reported windows
and their local reset and observation times.

### Quota bars

If another tool keeps quota readings in `~/.local/state/ai-quota/claude.json`
or `codex.json`, the top line shows one bar for each window in them, such as
`Claude wk▕ 34% 1d 6h  ▏`: the share used and the time until the window
resets. A bar turns orange from 70% and red from 90%. A weekly bar also shows
pace: red where use is ahead of the week, green where it is behind. A reading
over 15 minutes old is dimmed and marked `(stale)`. Cat Herdr only reads these
files, and shows nothing when they are absent. The
[configuration guide](https://github.com/aw-pr/cat-herdr/blob/main/docs/ai-configuration.md#quota-files)
gives the format.

### Chat rows

A chat's name is green when a terminal is attached to its tmux session and orange
when none is. A child chat without its own pane takes its parent's colour.

Agents shows the observed Claude or Codex model and effort when available.
If the Claude status line supplies no model, Cat Herdr reads the model and
effort from the latest complete assistant turn with a known model in that
chat’s transcript. As the pane narrows, the token total gives way first, then the model can shorten
to its family and effort, and the context figure can give way. On the selected
chat the Enter hint takes the place of its tokens, then its status, then its
model, so it stays in view. The selected chat’s provider, age, branch, model and token figures share
one line. Narrow panes shorten the figures or omit fields to keep the feed
and preview in place. “Fresh” counts uncached tokens.

### Manage sessions

`m` lists every tmux session, with or without an agent in it.

Rows show the provider or pane command, session name, activity age, model and
effort, status, tokens, context left and attachment, where available. The active
pane's chat supplies the age, model and figures. If that pane has no chat, the
most recent chat in the session supplies them. Status reflects the most urgent
chat. Sessions without a chat use tmux activity for age. Narrow panes hide some
columns. The selected session's caption shows how long ago it was last attached,
when known.

| Key | Action |
| --- | --- |
| `↑` `k`, `↓` `j` | Select a session. The preview follows. |
| `Enter` | Jump to the session, or attach it. |
| `x` | Close the session after `y` or `n`. The dashboard's own session is protected. |

### Autometta views

These keys work once [Autometta](https://github.com/aw-pr/autometta-public)
is set up on the machine. Without it they do nothing, and the dashboard and
its Help leave them out.

| Key | Action |
| --- | --- |
| `r` | Open Runs for live and finished runs. Press `r` in Runs to return to Agents. |
| `t` on Runs | Switch between the flat list and the repo tree. |
| `-` `+` on Runs | Fold every repo heading and run, or unfold every heading and live run. |
| `a` | Open Alerts for outstanding escalations. Press `a` in Alerts to return to Agents. |
| `o` | Open Notices from Autometta. Press `o` in Notices to return to Agents. |
| `Enter` on a run | Toggle its cards beneath it. `←` or `h` folds the cards onto the run. In the tree, `→` or `l` opens the cards, and `←` on a folded run returns to its repo heading. |
| `Enter`, `←`, `→` on a Runs repo heading | Enter toggles the repo. Left folds it. Right opens it or selects its first run if already open. |
| `←` or `h` on a card or seat row | `← fold run` hides the run’s cards and selects its heading. The run keeps going. |
| `Enter` on a card or seat | Open the full card or seat activity. Scroll with `↑` `k`, `↓` `j`, `PgUp`, `PgDn` or `Space` (page down). `Ctrl-u` and `Ctrl-d` move half a page. `g` or `Home` goes to the top, `G` or `End` to the end. |
| `←`, `h` in a full card or seat activity | Return to the previous page. |
| `m`, `r`, `a`, `o` | From a full card or seat activity, open Sessions, Runs, Alerts or Notices. `m` also works on Runs, Alerts and Notices. |
| `v` on a card | Open the card read-only in nvim or vim, when either is installed. |
| `Enter`, `→`, `l` on a halt or alert | Show its detail below the list. `PgUp` and `PgDn` scroll it. `Esc` or `b` closes it and keeps the selection. Failures on Agents lists repo-wide halts from the past 72 hours. Find a card failure in its run's cards on Agents or Runs, or in Alerts. |

![The main list with an Autometta run unfolded into its stage cards](https://raw.githubusercontent.com/aw-pr/cat-herdr/main/assets/screenshots/runs.png)

- On Agents and flat Runs, the repo is followed by the card name for a one-card
  run or a dim card count for a multi-card run. The name shortens on narrow
  panes, and either label can drop away to keep the other columns visible.
  The detail pane for a one-card run shows its run ID and card name.
- A run row ends with its stage's worker and verifier models. The one at
  work is blue, with the percentage of its own token estimate spent so far.
- Each card shows its state with the main list's symbol and colour, and
  reads `worker · in progress` while an agent works on it. The detail pane
  below shows the selected card's objective, attempts, full models and
  accounting. On narrow panes, model labels can shorten to their family and
  effort. Accounting columns give way before the seat models, and the active
  seat takes priority if only one fits.
- Under a card, each live worker, verifier, fixer or referee whose chat
  cat-herdr found has a seat row with the chat's age and status; selecting it
  shows the latest reply, and Enter opens the chat's recent replies and tool
  calls read-only until Esc returns to the row.
- Flat Runs shows live runs followed by finished runs, newest first. The
  tree groups runs under alphabetical repo headings with counts, keeping that
  order within each repo and labelling each run by card name or count. Each
  finished row shows whether it is done, failed or halted, its cards done,
  when it ended, how long it took, the percentage of its token estimate used
  and its total tokens. A narrow row drops the duration, then the finish time,
  then the cards done.
- Select a run, press Enter to open it, and use ↑ and ↓ to reach its cards and
  orchestrator. A `↓ N more` marker says how many rows lie below. Runs Help
  explains each column.

### Command line

`NAME` is an exact tmux session name. A lower-case `name` matches a saved
chat or its session. For `--from`, `N` is a save number from `cat-herdr saves`.
For `--pick`, use comma-separated chat numbers from `cat-herdr restore --from-disk`.
`COMMAND` is the output of `command -v ch` in your shell.
`PROVIDER` is `claude`, `codex`, `opencode` or `pi`.

| Command | Result |
| --- | --- |
| `cat-herdr` | The dashboard in a terminal, a plain table when piped. |
| `cat-herdr -d`, `--dash`, `--pane` | Open the dashboard in an interactive terminal. |
| `cat-herdr --help` | Show help. Add `--help` after a command to see just its help. |
| `cat-herdr --version` | Print the version and the commit when known. |
| `cat-herdr install-shortcut [--existing COMMAND]` | Create the optional `ch` shortcut if free. Quote the shell result to include aliases and functions in the check. |
| `cat-herdr hook-adapter PROVIDER` | Print the status adapter without installing it. |
| `cat-herdr -w` | Refresh the table every two seconds. Press `q` in a terminal or Ctrl+C to quit. |
| `cat-herdr -a` | Also list tmux sessions with no agent in them. |
| `cat-herdr -b` | A one-line `working/total` count for a status bar. Prints nothing when no agent is running. |
| `cat-herdr save` | Save chats and window layouts from tmux and report what was saved or skipped. |
| `cat-herdr restore [-n] [--from N] [name...]` | Reopen the saved chats in tmux. `-n` lists what would open and opens nothing; `--from N` uses save N from `cat-herdr saves`; names reopen only the chats with that name or tmux session. Exits 1 when a chat that could open did not, or when a name matches no saved chat. |
| `cat-herdr saves` | List the saves in the history, newest first, with the chats added and removed since the one before. |
| `cat-herdr restore --from-disk [--pick N,...]` | List recent interactive chats found in Claude Code and Codex transcripts and open nothing; `--pick N,...` opens the numbered ones. |
| `cat-herdr restore --layout NAME [--from N] [-n\|--dry-run]` | Rebuild one detached session from the current or numbered save. Preview with `-n` or `--dry-run`. Panes that showed another tmux session are attached to it again and the dashboard pane runs the dashboard. Use separately from chat names and disk picks. |
| `cat-herdr restore --layout NAME --if-exists replace\|rename\|leave` | Say in advance what to do when a session of that name is in tmux: replace it unless it is busy, restore the saved one under a numbered new name, or leave it and exit 1. Without the option a terminal is asked once, and without a terminal the session is left. |
| `cat-herdr restore --layout NAME --programs` | The same, and start the programs listed under `[restore.programs]` in your settings in the panes saved with exactly that program name. Takes `--from N`, `-n` and `--dry-run` too. Exits 1 and opens nothing when the settings are invalid or a listed executable is missing. |
| `cat-herdr restore --all [--from N] [-n\|--dry-run]` | Restore every session of the current or numbered save that is not in tmux: rebuild layouts with their chats and the programs under `[restore.programs]`, follow `[restore.sessions]` and `skip_folders`, and reopen chats saved without a layout. `-n` or `--dry-run` reviews it and changes nothing. Takes `--if-exists replace\|rename\|leave` for the sessions in tmux that the review offers, but no names and no other option. Ends with `Restored N sessions`, and `· N not attached` when panes that showed another session came back as shells. Exits 1 when a session failed. |
| `cat-herdr --session-state NAME [claude\|codex]` | The state of the named session's active pane. |
| `cat-herdr config --check` | Validate your settings file and check executables under `[restore.programs]` and `[restore.sessions]`. |

Stock tmux return keys apply inside the dashboard's own panes: prefix then
`d` to detach (the agent keeps running), prefix then `L` for the last
session, prefix then `l` for the last window, prefix then `;` for the last
pane. Check your own bindings with `tmux list-keys -T prefix`.

By default, inside tmux 3.2 or later, `Enter` on a chat, `Enter` in Manage
sessions (`m`) and `y` on a reopened chat open the session in a popup over
the dashboard. Prefix then `d` closes the popup, and the dashboard is on the
page and row you left. A chat in the dashboard's own tmux session is switched to
instead, as is every chat on an older tmux. Set `jump = "split"` under
`[tmux]` to open live agents in a pane beside the dashboard with Enter;
`n` then opens the popup. A chat in the same tmux session still opens in its original pane.
To switch every time, set `jump = "switch"`. See
[the configuration guide](docs/ai-configuration.md).

## Optional integrations

Cat Herdr works on its own. It finds agents by the foreground process of each
tmux pane and reads working or idle from the pane's screen. Three optional
sources add detail, and the dashboard stays quiet about any that are absent.

| Source | Adds | Set up |
| --- | --- | --- |
| Native adapters | Working and idle from the provider's own events for Claude Code, Codex, OpenCode and Pi, and reply and approve for Claude Code and OpenCode. | `cat-herdr hook-adapter PROVIDER` prints the adapter. See [docs/hooks.md](https://github.com/aw-pr/cat-herdr/blob/main/docs/hooks.md). |
| [cctop](https://github.com/st0012/cctop) | Session status from its maintained hooks for the same four providers, on macOS. | Install cctop, then press `?` and `s` in the dashboard. |
| [Autometta](https://github.com/aw-pr/autometta-public) | Runs, stage cards, alerts and notices for card runs that pair a worker with a verifier. | The views appear when Autometta's home directory exists and the integration is enabled. Reading its state needs [`yq`](https://github.com/mikefarah/yq) version 4 on your PATH, not the Debian and Ubuntu package of the same name. |

[docs/hooks.md](https://github.com/aw-pr/cat-herdr/blob/main/docs/hooks.md) has setup, confirmation and repair steps per
provider. To switch cctop or Autometta off, press `?`, then `,` for Settings.

## Known limitations

- **State comes from the screen.** Without a status feed, Cat Herdr knows
  working and idle only, and an unfamiliar prompt reads `?`.
- **Pi on Linux.** When Pi runs under Node, Cat Herdr finds it only through
  cctop, which is macOS-only, so on Linux it may be missing from the list.
- **Model column.** The plain table's MODEL column reads `-` in this release.
- **Installers.** Homebrew and uv are the tested routes. pipx and pip are not
  yet verified.

## Configure or contribute

Press `?`, then `,` for Settings. Use the arrow keys to select subscription
usage, cctop or Autometta, then press Space to toggle and save. Press Esc
twice to return to the dashboard. Restart Cat Herdr to apply the changes.

To edit the file by hand or ask an assistant to configure your install, use
[the configuration guide](https://github.com/aw-pr/cat-herdr/blob/main/docs/ai-configuration.md).
Run `cat-herdr config --help` for the file location and `cat-herdr config --check`
to validate it.

Use [the contributor guide](https://github.com/aw-pr/cat-herdr/blob/main/CONTRIBUTING.md) to change the source, work in a
fork, or optionally submit a pull request upstream.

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

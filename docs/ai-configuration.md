# Configure an installed Cat Herdr

From Agents, press `?` for Help, then `,` for Settings. Use the arrow keys to
select a setting, then press Space or Enter to change and save it. Press Esc
twice to return to Agents. Restart Cat Herdr to apply changes to subscription
usage, cctop or Autometta. Changes under **Display** apply immediately.

## Edit the settings file

Edit `$XDG_CONFIG_HOME/cat-herdr/config.toml` when `XDG_CONFIG_HOME` is an
absolute path. If the variable is unset, empty or relative, use
`~/.config/cat-herdr/config.toml`. The dashboard reads the file at startup.
Each setting is optional. If the file is missing, Cat Herdr uses the defaults
and leaves the config directory untouched.

```toml
[display]
preview = "open"

[integrations]
cctop = false
autometta = false
subscription_usage = false

[tmux]
jump = "switch"
```

- `display.preview` defaults to `"hidden"`. `"open"` shows the preview as soon
  as a selected pane and enough space are available. Use Right or `l` to open
  it and Left or `h` to hide it for the current dashboard session. The
  `c` key independently toggles recent messages under every agent. Each launch
  starts with them under the selected chat only, with or without an open preview.
- `integrations.cctop` defaults to `true`. Set it to `false` to skip cctop and
  keep live tmux discovery.
- `integrations.autometta` defaults to `true`. Set it to `false` to hide Runs,
  Alerts and Notices and show any live agent panes in the Agents list. With the
  defaults, absent integrations stay quiet. Run rows on Agents and flat Runs show
  the repo followed by the card name for a one-card run or a dim count for a
  multi-card run. The suffix can drop away in narrow panes. The detail pane
  for a one-card run shows its run ID and card name.
- `integrations.subscription_usage` defaults to `false`. Set it to `true`
  for a line at the top of Agents and Runs showing Claude and Codex session
  usage, time left in the session, weekly usage and time left in the week,
  such as `3h 5m` or `5d 4h`, where available. On narrow panes the line
  drops the weekly countdown first, then shortens the display. It may show
  only the provider with the highest reported usage or just `U details`.
  The line is hidden below five rows. Press uppercase `U` on Agents or Runs
  for all reported windows, local reset times and observation times. Use
  the arrow keys to scroll and Esc to return.
- `tmux.jump` defaults to `"popup"`. It applies when Cat Herdr itself runs
  inside tmux 3.2 or later: `Enter` on a chat, `Enter` on the
  Sessions page and `y` on a reopened chat open it in a tmux popup over Cat
  Herdr. Press the tmux prefix then `d` (`Ctrl-b` `d` by default) to close the
  popup; Cat Herdr is on the page and row you left. `"switch"` moves your tmux
  client to the chat instead. A chat in Cat Herdr's own tmux session is always
  switched to, because a popup of that session would show Cat Herdr inside
  itself, and so is every chat on a tmux older than 3.2, which has no popups.
  Outside tmux both of these modes attach directly to the chat.
- Set `tmux.jump` to `"split"` to swap Enter and `n` on live agents: Enter
  opens a pane beside the dashboard, and `n` opens the popup. Cat
  Herdr creates a dashboard session first if needed. In a shared session or window it jumps to the
  original pane to avoid nesting the session inside itself. Manage Sessions
  and reopening offline chats keep their usual behaviour.
- `z` on a live agent zooms its pane over the whole terminal in both
  `"popup"` and `"split"`. With `"switch"` it moves your tmux client to the
  chat and leaves it zoomed.

## Tiled agent windows

`Shift+N` on Agents opens the live session picker independently of
`tmux.jump`. Press Enter to open all, or press `a` to clear the selection
and Space to mark individual rows. Agents sharing a session share a tile.
The dashboard keeps its window. Cat Herdr appends windows of up to six
tiles to the current session. Outside tmux it starts a new session.

The picker and the brief reminder after opening use the current session’s
tmux prefix and assume standard window bindings. If your outer session
uses `C-M-a` (Ctrl+Alt+A) and your keyboard maps Hyper+A to it, press
Hyper+A then `n` for the next window, `p` for the previous one or `w` to
choose the dashboard. Ctrl+B still reaches an inner agent using the
default prefix. To check custom bindings, run `tmux list-keys -T prefix`.

## What a save holds

There is nothing to set here. `cat-herdr save`, the `S` key on the Saved chats page and the automatic save write
`saved-chats.json` in Cat Herdr's state directory and a dated copy in `saves` beside it, both readable only by you.
Alongside the chats, a save lists the windows of the tmux server under `windows`, ordered by session and then by
window:

```json
{
  "session": "work",
  "window": "build",
  "layout": "<the window layout exactly as tmux gives it>",
  "panes": [
    {"folder": "/work/project", "command": "zsh"},
    {"folder": "/work/project", "command": "codex", "chat": "codex:<session id>"},
    {"folder": "/work/project", "command": "tmux", "shows": "notes"},
    {"folder": "/work/project", "command": "Python", "dashboard": true}
  ]
}
```

`command` is only the name of the program in the pane's foreground, and `chat` appears on a pane that holds a saved
chat. A pane without a chat may have one of two other fields. `"dashboard": true` marks the pane that ran the Cat
Herdr dashboard. `shows` is the name of the session that a tmux client nested in the pane shows, whatever program is
in the foreground. It is left out when the client shows the pane's own session or belongs to another tmux server,
when two clients claim the pane's terminal, and when tmux cannot list its clients. A rebuilt session uses both;
see [Nested sessions and the dashboard](#nested-sessions-and-the-dashboard). No scrollback, command line or environment is saved. A manual save writes the windows
even when no chat is running; the automatic save never writes a save without a chat. A window is left out when a
folder or program name in it holds a tab or a line break. `windows` is absent when tmux cannot list its windows or
when one of them lacks a layout, a folder or a program name, and the chats are then saved as before. Plain restore
and `r` or `Enter` on one chat on Saved chats reopen chats only.

On Saved chats, `r` on one chat asks on its row. On a save, on a session under it, or on `Recent transcripts`
once it is open, `r` opens a grid instead, one row for each chat: a tick box, then `Name`, `Last used`, `Created`,
`Provider`, `Folder` and `State`, the last used first. A save starts with every chat in the `open` state ticked
and a session with its own chats ticked. Space ticks or clears the selected row and pages nowhere on Saved
chats; a chat that is not `open` cannot be ticked. `Enter` lists the ticked rows for review and `y` there
restores them.

After the chats come the saved sessions without chats, which start clear from `r`; `r` on such a session's
own row ticks that one. `a` in the grid ticks or clears every chat and `s` every session without chats. These
rows follow your settings:

- `open`: it can be rebuilt, from its layout or by its command under `[restore.sessions]`.
- `exists`: tmux has a session of that name. It can be ticked when it is
  [offered for replacing or a new name](#a-session-that-already-exists); otherwise Space says what it runs, or
  that it is already in tmux.
- `skipped`: `[restore.sessions]` or `skip_folders` skips it.
- `cannot rebuild`: its layout cannot be built, and Space says why.
- `settings error`: the settings cannot be used, and Space shows the `config --check` message. Chats can
  still be restored from `r`.

`[restore.programs]` recipes and rebuild commands start for the sessions you tick and for no others. `a` on the
tree opens the same grid with everything ticked; see [Restoring a whole save](#restoring-a-whole-save).

When a save holds one chat twice, with the same provider and session id, only the first opens. The later
one has the state `dropped`, beside `open`, `running`, `no folder`, `no claude` and `no codex`, and
`cat-herdr restore`, `restore -n` and the Saved chats row end it with `same chat as` and the first chat's name.

## Rebuilding a saved tmux session

On Saved chats (`s` from Agents), the newest save starts selected. Expand a save to see each session,
including sessions without chats. A shell row shows the window, command and folder of a non-chat pane.
It has no action of its own and adds nothing to the chat count.

Select a session heading and press `R` to preview its layout. Press `Esc` to cancel or `y` to recheck
the same history file and rebuild that session detached. If the save disappears or changes, reopen
Saved chats to review the available saves. A new save cannot redirect the restore. `R` never starts
the programs under `[restore.programs]`: apart from chats, nested tmux clients and the dashboard, its
panes open shells. Its review ends with the hint `Other panes open shells`. To restore a whole
save, with its programs, press `a` instead; see [Restoring a whole save](#restoring-a-whole-save).

Use `cat-herdr restore --layout NAME [--from N] [-n|--dry-run]` with one exact saved session name.
For example, `cat-herdr restore --layout work --from 2 -n` previews the windows, shell folders and chats in
the second save listed by `cat-herdr saves`. Omit `--from 2` for the current save. Do not add chat names,
`--from-disk` or `--pick`.

When a session of that name is already in tmux, see
[a session that already exists](#a-session-that-already-exists).

Remove `-n` to create the session detached. Cat Herdr uses the saved window order, names, dimensions and
splits. A linked pane resumes its chat once with the built-in provider command, allowed flags and folder
from the chat record. A pane that showed another tmux session, or ran the Cat Herdr dashboard, gets that
back; see [Nested sessions and the dashboard](#nested-sessions-and-the-dashboard). Each other pane starts
a shell in its pane folder. The recorded program name is informational. A session with only shells works
too. To start programs of your choice instead of a shell, see
[Starting programs in a rebuilt session](#starting-programs-in-a-rebuilt-session).

The session name must be unused. Both preview and restore check the layout, chat links, settings, folders,
running chats and provider availability. If a chat matches a configured launcher, use
`cat-herdr restore CHAT_NAME` for that chat, adding the same `--from N` if needed. The launcher builds its
own session. If creation fails partway through, Cat Herdr stops and leaves the new work available to inspect.

## Nested sessions and the dashboard

A rebuilt session acts on the two fields a save keeps for a pane without a chat. They apply to `R`,
`cat-herdr restore --layout NAME`, `cat-herdr restore --all` and the `a` key, with or without `--programs`.
The first row that fits a pane decides what starts in it:

| Saved pane | What starts in it | Review line |
| --- | --- | --- |
| holds a chat, whatever else it holds | the chat | `resume` and the chat |
| `"dashboard": true` | the Cat Herdr that is doing the restore, as the dashboard | `dashboard  FOLDER` |
| `"shows": "NAME"`, and NAME can be attached | a tmux client attached to session NAME | `attach NAME  FOLDER` |
| `shows` with a name that is not a safe session name | a shell | `shell  FOLDER · unsafe session name` |
| `shows` when tmux cannot list its clients | a shell | `shell  FOLDER · could not read tmux clients` |
| `shows` that would make a session show itself | a shell | `shell  FOLDER · would show itself` |
| `shows` naming a session that is not in tmux | a shell | `shell  FOLDER · session NAME missing` |
| anything else | a `[restore.programs]` command or a shell, as before | `run` and the executable, or `shell` |

- **The client.** It is `tmux attach-session` on the exact saved name, on the tmux server the pane belongs
  to. Cat Herdr builds it from the checked name; no command line from the save is run. A safe name starts
  with a letter, digit or underscore and holds only those, spaces and hyphens. When the client ends, for
  example because you detach it, the pane stays and becomes your login shell in its folder.
- **The dashboard.** A checkout starts its own `cat-herdr`, and the installed command starts the installed
  package with the same Python. A file in the pane's folder is never loaded by it. When the dashboard
  ends, the pane becomes your login shell.
- **Loops.** A session is never attached inside itself, directly or through other sessions. Cat Herdr
  follows what the sessions in tmux show through clients in their panes, and what the sessions it is
  rebuilding will show, and leaves a shell where a client would close a loop. Of two sessions that showed
  each other, the one saved first is attached. A client you attach by hand in the seconds after the check
  is not guarded against; it draws a picture in a picture and loses nothing.
- **Missing sessions.** A session counts as there when it is in tmux at that moment. The review of
  `restore --all` also counts a session that the same restore would rebuild or that a rebuild command
  would make.
- **Slow clients.** After a session is built Cat Herdr waits up to about three seconds for its clients
  to appear. One that has not is reported as `could not attach NAME`. It is not stopped, so a client that
  was only slow still attaches.
- **Programs.** Both fields come before a `[restore.programs]` entry for the pane's program name, so a
  key named `tmux` never replaces a client. Editors, servers and every other program still come back
  only through `[restore.programs]`.

Each pane that showed a session and opened a shell gets a line in the output under its session: `shell`,
the folder and the reason. The last line then ends `· N not attached`, as in
`Restored 2 windows in detached session work · 1 not attached`. Such a pane is not a failure: the session
counts as restored and the exit status does not change.

## Starting programs in a rebuilt session

This is optional. By default a pane without a chat gets a shell, unless it showed another session or ran
the dashboard. To have a rebuilt session start a
program again, such as an editor or a development server, list it under `[restore.programs]` and add
`--programs` to the command: `cat-herdr restore --layout NAME --programs`.

```toml
[restore.programs]
vim = ["/usr/bin/vim"]
"python3.12" = ["/usr/bin/python3", "-m", "http.server", "8000"]
```

Each key is a program name as a save records it under `command`. Each value is the whole command to
run: an array of strings that starts with the absolute path of an executable, followed by its
arguments, one string each. Use paths that exist on your machine.

- A name is 1 to 64 letters, digits, `.`, `_`, `+` or `-` and does not start with a dot. Put a name
  that holds a dot in quotes, as above. TOML reads an unquoted dot as a table inside a table.
- The command runs exactly as written, in the pane's saved folder. No shell reads it, so a space, a
  quote, `;`, `$` or `~` inside a string reaches the program unchanged. Nothing is looked up on your
  `PATH` and no words are replaced.
- A save supplies only the name. A pane starts a program when it holds no saved chat, is not marked
  `dashboard` or `shows`, and its saved
  name is one of your keys, letter for letter. Any other name gets a shell, including one that only
  starts with a key or has more text after it. Nothing else in a save, such as arguments, is run or
  passed on.
- Programs start only with `cat-herdr restore --layout NAME --programs`, with
  `cat-herdr restore --all` and, on Saved chats, for the sessions restored from the grid of `a` or
  `r`. A layout restore without `--programs` ignores the table. Plain restore, chats that open on
  their own, `R` on Saved chats and the automatic save never start them.

`cat-herdr restore --layout NAME --programs -n` previews the session and shows `run` with the
executable for each pane that would start a program. `cat-herdr config --check` rejects a value that
is a plain string, an empty array, an array holding anything but strings, a NUL character, a first
string that is not an absolute path, and an executable that is missing or cannot be run. With
`--programs`, preview and restore make the same checks first and open nothing if one fails. A layout
restore without `--programs` also stops on an invalid settings file. If a program exits within a
second of starting, the restore stops and leaves the windows it created in place.

## Session restore rules

Saved chats can mark sessions without chats as `skipped by settings` or `rebuilt by settings`.
Both settings default to empty. The labels show what your rules select and run nothing.
`cat-herdr restore --all` and the session rows in the grid of `a` or `r` on Saved chats follow
them; see [Restoring a whole save](#restoring-a-whole-save). `R`, `cat-herdr restore` and
`cat-herdr restore --layout NAME` do not.

For example, to mark temporary previews for skipping and keep a rebuild command for one editor,
add these entries to your settings. Use the absolute path of your own editor.

```toml
[restore]
skip_folders = ["/tmp/previews", "/tmp/builds"]

[restore.sessions]
"preview-*" = "skip"
"preview-work" = ["/usr/bin/nvim", "work notes.txt"]
```

- A session with a saved chat always keeps its usual row, even if its name or folders match.
- The exact name `preview-work` wins over `"preview-*"`. It gets the rebuild label. For other names
  the longest matching prefix wins, so `preview-site` gets the skip label.
- Without a name match, every pane in every window must be in or below a listed folder for the skip
  label to appear. One pane in `/tmp/previews/site` and another in `/tmp/builds` qualify together.
  A pane in `/tmp/previews2` prevents that match. Use absolute paths for all folders.

Use 1 to 64 letters, digits, underscores, spaces or hyphens for a name or prefix. Start with a letter,
digit or underscore and leave off trailing spaces. Quote keys containing spaces or a final `*`.
Only one `*` is allowed, after a nonempty prefix. Names match case exactly.

Each value is `"skip"` or a nonempty array of strings starting with an absolute executable path.
The rebuild command and all its arguments come only from settings, never from a save. Each argument
is one string, so `work notes.txt` stays one word. There is no shell or variable expansion.
`cat-herdr config --check` checks that each executable exists and can run without starting it.

## A session that already exists

A restore never closes a session unless you say so. When a saved session with windows is already in
tmux, `cat-herdr restore --layout NAME` asks once on a terminal:

```text
Session desk exists. Enter replaces it · n restores it as desk-2 · l leaves it:
```

- **Enter** replaces it. Cat Herdr builds the whole saved session under a spare name, looks at tmux
  again, gives the new session the name, moves every tmux client of the old session into it with
  `switch-client`, whichever terminal or pane the client is in, and then closes the old session. The
  last line is `Restored N windows in session desk, replacing the old one`.
- **n** restores the saved session under the first free numbered name and leaves the old one alone.
  The last line names the new session.
- **l**, any other answer, the end of input or Ctrl-C leaves it. The command exits 1 and nothing
  has changed.

`--if-exists replace`, `--if-exists rename` or `--if-exists leave` is the same answer given in
advance. It goes with `--layout` or `--all` and with nothing else. The question is asked only when
standard input and output are both terminals, the option is absent and it is not a dry run.
Otherwise an absent option means `leave`, and the refusal names the option. With `-n` and the
option, the heading is `Session desk · replaces the one in tmux` or `Session desk · restored as desk-2`.

**What is never replaced.** A session is busy when one of its panes has a program in front other
than these:

- the pane's own first process, when that is a shell;
- a nested tmux client on that pane, or a process above it;
- the Cat Herdr dashboard that runs in that pane, a process above it, or a `tmux`, `ps`, `lsof`,
  `git` or `yq` it started to read something;
- the restore itself, or a process above it.

So an editor, a script run by a shell, a chat and an editor opened from the dashboard all make a
session busy. A pane that cannot be judged, or a process table that cannot be read, makes it busy
with `something unknown`. For a busy session the question offers only the new name, as in
`Session desk is running vim. n restores it as desk-2 · Enter leaves it:`, and
`--if-exists replace` exits 1 and names the program. A program left in the background of a waiting
shell is not seen: replacing a session ends it.

**When a replace fails.** Until the clients have moved, a failure moves them back, gives the old
session its name again, removes the new one and is reported as a failure. If part of that cannot be
done either, neither session is closed and the message says under which names both are kept. Just
before closing, Cat Herdr looks once more: a client that has attached since is moved too, and an old
session that is busy by now is kept under its spare name, which is reported with exit status 1.
What starts in the moment after that look is not guarded against. When the restore runs in a pane of
the session it replaces, that session is closed last of all, after the output is complete.

**With `--all` and the `a` key.** A session in tmux is offered when it has saved windows, no setting
skips or rebuilds it, none of its chats needs a launcher, its layout can be rebuilt, it is not busy
and it is not back already. It is back when its windows have the saved names in the saved order,
with the same number of panes, and each pane is of the same kind: a chat, the dashboard, a client of
the same session, or none of these. Folders, programs and split sizes are not compared, since you
may have moved on in a session that did come back. One question, or the option, covers every
offered session:

```text
Sessions desk, notes exist. Enter replaces them · n restores them under new names · l leaves them:
```

Every other existing session is left alone whatever the answer and is not a failure. Without the
option the review marks them: `· exists · can be replaced or restored as NAME-2` when offered,
`· exists · running PROGRAM` when busy, and plain `· exists` otherwise. With the option an offered
session is reviewed under the heading `Session NAME · replaces the one in tmux` or
`Session NAME · restored as NAME-2`, with its layout. Replaced and renamed sessions count as
restored, and their lines end `, replacing the old one` or ` as NAME-2`. A chat is still never
opened twice: a chat that runs anywhere refuses `--layout`, and under `--all` its pane opens a shell.

**Nested sessions.** The rule that no session shows itself is applied by name, as if the new session
already had the saved name, for a rename too. A pane elsewhere that showed the old session shows the
new one after a replace. After a rename it keeps showing the session that was there.

**On Saved chats.** `R` on a session that is in tmux opens the layout review with the prompt
`desk exists · Enter replace · n new name · Esc cancel`, or `desk is running vim · n new name · Esc cancel`
for a busy one. In the grid of `a` or `r`, an offered session can be ticked. `y` in the review is then
followed by one question for all of them,
`desk exists · Enter replace · n new name · l leave · Esc cancel`, or `2 sessions exist` for
several. `l` restores the other ticked rows and leaves them, `Esc` restores nothing, and `y` does nothing
there. The review is checked again after the answer, and that covers which sessions are offered.

## Restoring a whole save

`cat-herdr restore --all` brings back every session and chat of a save with one command. It is the
one command that starts the programs under `[restore.programs]` and follows `[restore.sessions]` and
`skip_folders` without being asked for each session. Review it first:

```sh
cat-herdr restore --all -n
cat-herdr restore --all
```

`-n` or `--dry-run` prints the review and changes nothing. Without it the command acts at once. It
uses the current save, which soon after a restart is a new one. Add `--from N` for save N of
`cat-herdr saves`; see [the save from before a restart](#the-save-from-before-a-restart). It takes no names, `--layout`, `--programs`, `--from-disk`
or `--pick`. It does take `--if-exists`; see
[a session that already exists](#a-session-that-already-exists).

On Saved chats, the `a` key does the same for the save that holds the selected row: the save itself or
any session, chat or shell row under it. It opens the grid that `r` opens, titled `Restore all ·` and
the save, with every chat and session ticked that can be. Clear what you do not want, press `Enter` for
the review and `y` to restore. With everything left ticked, the review holds exactly the lines
`cat-herdr restore --all -n` prints for the sessions it will restore; the others are rows of the grid
with their state.

A session that holds chats comes back whole from `a`, layout and programs included, while every chat of
it that can be ticked is ticked. When one is cleared, or when the session cannot be rebuilt, its ticked
chats open one to a window, as they always do from `r`. When none of its chats can be ticked, for
instance because they run elsewhere, the session has a row of its own.

`y` checks the save and the settings again and then opens the chats, followed by the sessions. A missing
or changed save stops it, and when a session would now be rebuilt differently nothing opens and the grid
says `Changed since the review · Enter reviews again`. A settings error shows the `config --check` message
in place of the grid. Afterwards the page shows what was done, such as
`Opened 1 chat · Restored 2 sessions`, followed by `· ? explains` when a session failed. Rows that could
not be ticked are not counted as skipped. On a day row or `Recent transcripts`, `a` asks you to select a
save.

Each saved session gets one line in the review and is handled by the first row that fits it. The
review, the restore and the page take the sessions in save order, with two exceptions for
[nested sessions and the dashboard](#nested-sessions-and-the-dashboard): a session comes after the
sessions its panes will show, and a session that holds a dashboard pane comes last. A save without
either keeps its order.

| Session | Review line | What happens |
| --- | --- | --- |
| already in tmux | `Session NAME · exists`, with `· can be replaced or restored as NAME-2` when it is offered and `· running PROGRAM` when it is busy | Left alone unless it is offered and you answer replace or rename. Nothing is typed into it. |
| skipped by your rules | `Session NAME · skipped by settings (RULE)` | Nothing. |
| has a rebuild command | `Session NAME · command` and the command words | A new detached session with one window whose pane runs the command. |
| has saved windows | `Session NAME` and the layout preview | Rebuilt as `--layout NAME --programs` rebuilds it. |
| has chats but no saved windows, or a chat that reopens through a launcher | `Session NAME` and one line per chat | Its chats reopen as `cat-herdr restore` reopens them. |

- **Sessions that exist.** A session that exists is left alone even when chats saved in it are not
  running. Its line then ends `· 1 chat not running`. That is not a failure. Reopen them with
  `cat-herdr restore NAME`, adding `--from N` when the review used it.
  A session that differs from the saved one may be offered for replacing; see
  [a session that already exists](#a-session-that-already-exists).
- **Rebuild commands.** The command runs word for word, with no shell, in the session's first saved
  pane folder, or in your home folder when that folder is no longer a directory. It should keep
  running or leave the session with a window: a session that is gone a second after it started is
  reported as failed. A command that attaches to another session should wait for it or create it:
  the order above looks only at what a save records, not at what a command does.
- **Rebuilt layouts.** Chats resume once in their saved panes. A pane that showed another session is
  attached to it again, also when that session was rebuilt earlier in the same run, and the dashboard
  pane runs the dashboard. A pane whose saved program name is a
  key under `[restore.programs]`, letter for letter, starts that command in its saved folder. Other
  panes open shells. A pane that points at a dropped chat, at a chat that is already running, or a
  second time at a chat already placed opens a shell in its saved folder.
- **Launcher sessions.** If any chat of a session reopens through a configured launcher, all that
  session's chats open as plain restore opens them and none of its saved windows is rebuilt. The
  review line ends `· layout not rebuilt (launcher)` and shows `via` and the launcher key.
- **Dropped chats.** A chat saved twice is opened once. The later copy is listed with its `dropped`
  line in the review and in the output and is never opened.

The settings are checked before anything is built. An invalid file or a missing executable prints
`check configuration with cat-herdr config --check`, exits 1 and creates nothing. After that, a
session that cannot be rebuilt is reported on a line with its name and the reason, such as
`folder unavailable`, and the others still go ahead. If building a session's windows, starting its
command or opening one of its chats fails after the session was created, that new session is removed
again so that a later run can retry it. The chats that had opened in it are listed as `closed` and
reopen on that later run. A session of that name that a launcher made is removed in the same way,
whether or not the launcher then failed or timed out. A session that existed before is never removed
or changed. A session of that name that appeared during the run, but not while one of its launchers
was running and without a chat of this run in it, is left alone too: its line ends
`· check NAME for partial work`.

The last line is `Restored N sessions`, followed by `· M skipped` and `· K failed` when those are
not zero, and then by `· N not attached` when panes that showed another session opened shells. Sessions that already exist are in none of the counts. The exit status is 0 when nothing
failed, including when there was nothing left to do, and 1 otherwise.

To have an editor come back with its files, keep a session file in the pane's folder and list the
editor. In nvim, `:mksession` writes `Session.vim` to the current folder, and `nvim -S` reloads the
`Session.vim` of the folder it starts in:

```toml
[restore.programs]
nvim = ["/usr/bin/nvim", "-S"]

[restore.sessions]
"preview-*" = "skip"
```

With these settings, `cat-herdr restore --all` rebuilds a saved session `work`, starts nvim in each
pane saved as `nvim`, resumes the chats of `work` in their panes and leaves `preview-site` out.

## The save from before a restart

A restart here is a change of tmux server: a reboot, or tmux ending and starting again. Automatic saves
carry on at once after it, so the current save soon holds what runs now. The save from before the
restart stays in the history. If it is not there yet, an automatic save puts it there before it
replaces the file, and replaces nothing when that fails. There is nothing to set here.

The history keeps a save for 7 days, and some for longer:

| Save | Kept |
| --- | --- |
| The newest save | always |
| The newest save of another tmux server than the one just saved | however old it is |
| The last save from before any earlier restart | until the save that came next in the history is over 7 days old |
| Any other save | 7 days |

While the history holds a save from before a restart that nothing was restored from, one line says so.
On Agents it is the last line of the pane, for example
`Save from before the restart · 2026-12-28 19:02 · 13 chats · 22 windows · s then B opens it`, and
Saved chats shows the same line ending `B opens it`. It names the newest such save and counts the
others, as in `1 older`. A narrow pane leaves out the windows, the chats, that count and the time, in
that order. Messages and questions come before the line, and it returns after them.

- `B` on Saved chats selects that save and opens it. Pressed again it goes on to the next older one,
  then round. Without one it says `No save from before a restart`.
- A restore from any save of the same tmux server ends the line when it opened or rebuilt something and
  nothing it tried failed, or when all it was asked for was already running or in tmux. That holds for
  `r`, `Enter`, `a`, `R` and `D` on Saved chats and for `cat-herdr restore` with or without names,
  `--from N`, `--layout` and `--all`. `r` on a save whose chats all run is enough.
- The line stays when a chat or session failed, when every chat found was one that cannot open, when
  every session was skipped, and after a preview, a review or a cancelled restore. Restores from
  transcripts and the archive do not count.
- The save stays in the history after the restore. Restores are remembered in `restored-saves.json`
  beside `saved-chats.json`. Without that file the line shows again; nothing else depends on it.
- `cat-herdr restore`, `cat-herdr restore --layout NAME` and `cat-herdr restore --all` use the current
  save. Soon after a restart that is a new one, so find the earlier save with `cat-herdr saves` and add
  `--from N`.

With two dashboards open, a dashboard skips an automatic save when the save file has changed since
it last read its chats and windows. `S` and `cat-herdr save` always write.

Only one Cat Herdr restores at a time: while one does, a second opens nothing and says
`Another Cat Herdr is restoring`, with exit status 1 on the command line. A chat found running just
before it would open is left alone.

An automatic save never replaces a save file of another version, such as one left by a newer Cat
Herdr. The dashboard then says
`Unknown save file version · automatic saves off · S on Saved chats replaces it`, and `S` or
`cat-herdr save` replaces the file.

## Reopening chats through your own launcher

This is optional. Without a table, `cat-herdr restore` and the Saved chats page reopen a chat with the command it was running with: the same provider, session id, model, effort and flags. Cat Herdr adds no permission flags or other defaults of its own, so nothing here is needed unless you want to start chats another way.

If you start chats through a script of your own, for example to give them a standard set of flags, do two things. Have the script mark the tmux pane it starts with the user option `@cat-herdr-launcher`, set to a short key (1 to 16 letters, digits or `_`), and add a `[restore.launchers]` table whose key is that same word and whose value is the command that reopens such a chat.

```sh
tmux set-option -p -t "$pane" @cat-herdr-launcher work
```

```toml
[restore.launchers]
work = "~/bin/start-chat {base} --resume {session_id} --no-attach"
```

You can set the option on the pane, the window or the session; tmux gives a pane
the value from the nearest level that sets it. When Cat Herdr saves chats, either
by `cat-herdr save` or by its automatic save, it records the mark on each saved
chat. A mark that is not 1 to 16 letters, digits or `_` is ignored, and so is a
chat with no mark. The session name plays no part in the choice.

A saved chat marked `work` reopens through that command. A chat with no mark, a
mark that is not a key of the table, or a save made before marks existed keeps
Cat Herdr's own reopen, and so does every chat when there is no table. These words
are replaced in the command:

- `{base}` is the session name without a trailing `-work`, when something is left before it; otherwise the whole session name.
- `{name}` is the full session name.
- `{session_id}` is the chat's provider session id.
- `{folder}` is the chat's working folder.
- `{provider}` is `claude` or `codex`.
- `{effort}` is the thinking level the chat last showed, such as `high`, or else the `--effort` it was started with. It is empty when neither is known, so write it as `--effort={effort}` if your launcher treats an empty level as its default.

When you choose a new session with `D`, both `{name}` and `{base}` are the full destination you typed,
even if it ends in `-work`. The launcher must create that exact session. Only the mark on the selected
saved chat counts. A transcript result or an existing destination always uses the built-in resume command.

Your launcher decides which flags the chat gets; Cat Herdr passes only what you
put in the value. The value is split into words the way a shell splits quotes, a leading `~` in
the first word becomes your home directory, and no shell runs it. It runs in the
chat's folder and has 20 seconds. Cat Herdr uses it only when no tmux session
with that name exists yet, so the command should create the session and leave it
running without attaching. A launcher that fails, times out or leaves no session
means the chat did not open; `cat-herdr restore` shows the last line of its
standard error. `cat-herdr restore -n` shows `via work` on the chats that would
use it. `cat-herdr config --check` rejects a bad key, an empty value, a command
it cannot split and any other placeholder. This table and `[restore.programs]`
are separate: a launcher reopens a chat, and a program fills a pane without one.

Run `cat-herdr config --check` after an edit. The checker prints the file path
and reports invalid TOML or unsupported settings without rewriting the file.
Fix any error it reports before starting the dashboard.

## Searching older chats

There is nothing to set here. On Saved chats, `A` opens an archive of every interactive Claude Code and Codex
chat kept in transcripts, past the 7 days and 30 chats of `Recent transcripts` and
`cat-herdr restore --from-disk`, which stay as they are. Claude Code transcripts are read from
`~/.claude/projects` and Codex ones from `$CODEX_HOME/sessions`, or `~/.codex/sessions` when `CODEX_HOME` is
unset. Chats already running, with a missing folder or not started from the command line are left out.

Rows are ordered by last message, newest first, and show that time as `YYYY-MM-DD HH:MM UTC`, the provider,
the title or else the first prompt, and the folder. Times written in a transcript's headers are not used; a chat
with no dated message shows the file's modification time, marked `mtime`. `/` filters by text in the name or
title, the folder or the first prompt, as typed and in either case: `Enter` applies it, `Esc` leaves the filter
as it was, and `Esc` on a filtered list clears it. Browsing opens nothing. Cat Herdr reads the transcripts
when the archive opens and rechecks a selected transcript for placement. It never edits them or writes an index.

To place a single chat, select a chat in a save, Recent transcripts or the archive and press `D`.
Enter a tmux session name of 1 to 64 ASCII letters, digits, underscores or hyphens, starting with a
letter or digit. Press `Enter` to review the provider, chat ID and destination. The preview shows a
new window in the exact existing session or a new session, with `via KEY` when a launcher applies.
Press `Esc` to cancel at either step. Press `y` to recheck the selected chat, its folder and program,
the launcher and the destination. If the chat is running or those checks have changed, placement stops.

## Agents and Runs views

Agents and Runs each remember their flat or tree view between launches. Both
default to flat. Press `t` on either page to switch, or change **Agents view**
or **Runs view** under **Display** in Settings. Cat Herdr stores these choices
in `$XDG_STATE_HOME/cat-herdr/list-view.json` or, when `XDG_STATE_HOME` is unset,
`~/.local/state/cat-herdr/list-view.json`.

In the Runs tree, each repo heading shows its run count and lists live runs
first, then finished runs newest first. Each run shows its card name or count.

| Key | Action in the Runs tree |
| --- | --- |
| `t` | Return to the flat list. |
| `Enter` | Toggle the selected repo or run, or open the selected card. |
| `-` | Fold every repo and run. The selection moves to the heading of the row it was on. |
| `+` or `=` | Unfold every repo and every live run. Finished runs stay folded. |
| Left | Fold the selected repo or run. On a folded run, select its repo heading. |
| Right | Open the selected repo or run. On an open repo, select its first run. |
| `3G`, `3gg` | Select the row numbered `(3)`. Each repo heading and run shows its row number after its name. |

## Subscription accounts

Codex usage comes from the installed Codex CLI in ChatGPT sign-in mode.
The detail screen reports a missing CLI, signed-out account, API-key mode or
an unavailable reading. These checks use the account and rate-limit endpoints
and consume no billable turn. For Claude, follow the Subscription usage
section of the Provider Hooks guide to forward the status-line feed.
Claude subscription readings arrive after Claude Code reports its account
windows. Until then Cat Herdr shows “awaiting Claude reading”. API-key sessions
can still supply per-chat context through the same feed. When the last Claude
reading is over five minutes old, Cat Herdr checks the local Claude CLI’s
`/usage` report in the background. It accepts the all-models weekly figure
even when the subscription has no session window. A newer status-line
reading takes priority.

The header shows the age of a reading from 90 seconds and dims the age after
five minutes. Usage remains visible until its window resets. A reading without
a reset time shows the percentage on its own.

## Quota files

Cat Herdr can show quota bars from files that another tool writes. It reads
`claude.json` and `codex.json` in the first of these folders that applies:
`$AI_QUOTA_DIR`, `$XDG_STATE_HOME/ai-quota`, `~/.local/state/ai-quota`. It
never writes them and calls no provider for them. There is no setting: a
readable file shows that provider's bars on the top line, in place of the
subscription usage line, and a missing or malformed file shows nothing.

```json
{"observed_at": "2026-01-05T10:00:00Z",
 "windows": [{"key": "weekly", "label": "Weekly",
              "resets_at": "2026-01-08T00:00:00Z", "utilization": 34}]}
```

`utilization` is the percentage used. Every window that has not reset gets a
bar 12 to 36 cells wide showing the percentage and time left. When the
labelled Fable and weekly bars share a reset, only the weekly bar shows the
countdown. On 256-colour terminals, partial blocks show fractions of a cell
where space permits. Digits stay readable over whole cells. A label of
`5-hour` is shown as `5h`, `Weekly` as `wk`, and `Weekly (Name)` as `Name`.
The fill is blue, orange from 70% and red from 90%. A window whose label
starts with `Weekly` also shows pace against a seven-day week: the stretch
between use and the share of the week gone is red when use is ahead and green
when it is behind. A file whose `observed_at` is over 15 minutes old is dimmed
and marked `(stale)`. A narrow window drops the labels, then all but each
provider's fullest bar.

Sign in through the provider CLI. Codex supports `cli_auth_credentials_store = "keyring"`
in its own config if you want its login in OS storage such as macOS Keychain.
Cat Herdr leaves provider settings and credential stores untouched. If you
keep credentials in 1Password, use it separately from the dashboard and
approve vault access outside agent terminals.
[Codex credential storage](https://developers.openai.com/codex/auth) ·
[1Password CLI app integration security](https://developer.1password.com/docs/cli/app-integration-security/)

An agent running as your OS user can have access to that user's files and
unlocked credential stores. Run unattended agents as a separate OS user,
with a separate home and no access to your provider files or unlocked vault,
to protect the login in your own account.

## Try a setting in isolation

With Cat Herdr already installed, run this in a terminal with a live agent pane
available to preview. Quit the dashboard with `q`.

```sh
scratch=$(mktemp -d) || exit 1
(
  trap 'rm -r "$scratch"' EXIT
  export XDG_CONFIG_HOME="$scratch"
  mkdir -p "$XDG_CONFIG_HOME/cat-herdr"
  cat > "$XDG_CONFIG_HOME/cat-herdr/config.toml" <<'TOML'
[display]
preview = "open"
TOML
  cat-herdr config --check && cat-herdr
)
```

## Prompt for your assistant

> Open the Cat Herdr preview by default. Edit only my Cat Herdr user
> `config.toml`, preserving my other settings, and run
> `cat-herdr config --check`. This only needs user settings access. Leave the
> source checkout, provider settings and installation alone.

To change Cat Herdr itself, follow the [source contribution guide](../CONTRIBUTING.md).
If your change could help other users, consider an upstream pull request.

# Provider hooks and tmux

## Native Agents status

Choose a provider below to opt in. Each adapter invokes the local `cat-herdr` on the provider's PATH. The dashboard picks up events on its next refresh, including with the cctop integration disabled.

| Provider and observing surface | Working and idle | Reply and approve | Evidence |
| --- | --- | --- | --- |
| Claude Code command hooks | Prompt submission and Stop | AskUserQuestion and PermissionRequest | Pinned SDK payloads through shipped commands. Full live prompt smoke outstanding. |
| OpenCode 1.18.30 server plugin | Chat message, session status and idle | Question and permission events with request IDs | Pinned SDK payloads through shipped plugin callbacks. Full live prompt smoke outstanding. |
| Codex CLI 0.172.0 command hooks | Prompt submission, Stop and Interrupt | Unavailable in this adapter | Disposable TUI trace for submission, interruption and exit. Ordinary Stop covered by documented hook replay. |
| Pi 0.73.1 interactive extension | Agent start and end | Unavailable for another extension's dialogs | Disposable interactive TUI turn, selector and confirmation dialog. |

### Chat tokens and remaining context

Select a Claude or Codex chat in Agents to see its full token count. At 64 columns
or wider, the row also shows compact figures when they fit beside the status.
Codex records its context window and observed model and reasoning effort in the
session rollout log. For Claude, enable a status line feed to show the observed
model, effort and percentage left alongside the transcript's token count.

The package ships `claude-statusline.sh`, which requires jq and git. Set Claude
Code's `statusLine.command` to the script's path. In a checkout it lives at
`src/cat_herdr/claude-statusline.sh`. To find an installed copy, ask the Python
that runs Cat Herdr. Your own `python3` does not have the package, so use the
line for your installer:

```sh
# uv
"$(uv tool dir)/cat-herdr/bin/python" -c 'from importlib.resources import files; print(files("cat_herdr") / "claude-statusline.sh")'
# Homebrew
"$(brew --prefix cat-herdr)/libexec/bin/python" -c 'from importlib.resources import files; print(files("cat_herdr") / "claude-statusline.sh")'
```

If your status line script already holds the JSON from standard input in
`$input`, add this line before printing its output:

```sh
printf '%s\n' "$input" | cat-herdr statusline claude >/dev/null 2>&1 || true
```

The command silently saves the session's remaining percentage and latest
reported model name and effort in owner-private state under
`${XDG_STATE_HOME:-$HOME/.local/state}/cat-herdr`. A model can update without a
context reading. A model observation with missing or unsupported effort displays
the model alone.

### Subscription usage

With `integrations.subscription_usage = true` in Cat Herdr's configuration file,
the same receiver accepts Claude Code's five-hour and seven-day account windows.
The shipped status-line script already forwards the payload. If you only want
to supply Cat Herdr with readings, set Claude Code's `statusLine.command` to
`cat-herdr statusline claude` on the provider's PATH. The receiver is quiet
and works without jq. To keep an existing visual status line, add the
`printf` forwarding line above to its script after it reads stdin.
[Claude Code status-line fields](https://code.claude.com/docs/en/statusline)

The owner-private `claude-subscription.json` in Cat Herdr's state directory
holds only the window labels, percentages, reset times and observation times.
The per-chat context and model feed continues to work with subscription usage
disabled. A missing provider needs no setup. Readings over five minutes old
are marked stale in Details, and expired windows lose their percentages.

### Install one adapter

1. Run `cat-herdr hook-adapter PROVIDER` to inspect the exact configuration or source. Replace `PROVIDER` with `claude`, `codex`, `opencode` or `pi`. This command prints the packaged asset and makes no changes.
2. **Claude Code**. For a trial, run `claude --settings "$(cat-herdr hook-adapter claude)"`. For persistent use, append the printed matcher groups to the corresponding arrays under `hooks` in your Claude settings. Create an array for each missing event. Keep existing entries and review the result in `/hooks`.
3. **Codex**. Append the printed matcher groups in the same way to `hooks.json` in your active Codex home (normally `~/.codex`). Review Cat Herdr's commands in `/hooks` and trust them individually. Restart the CLI after review so the startup hook is active.
4. **OpenCode or Pi**. Write just the adapter you want into its own new file. These shell examples use a subshell with noclobber to preserve existing files. Substitute your provider's active configuration directory if customised.

```sh
dir="${OPENCODE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/opencode}/plugins"
mkdir -p "$dir" && (set -C; cat-herdr hook-adapter opencode > "$dir/cat-herdr.js")
```

```sh
dir="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/extensions"
mkdir -p "$dir" && (set -C; cat-herdr hook-adapter pi > "$dir/cat-herdr.ts")
```

Restart the chosen provider. For removal, close its sessions, remove only the Cat Herdr matcher groups or its dedicated plugin file, then restart. A one-session Claude trial ends when that invocation exits.

### Event ordering and row identity

**Claude Code.** The pre-tool callback for `AskUserQuestion` opens **reply**. Its matching post-tool success or failure clears the question. A permission callback for another tool opens **approve**. When the permission payload omits the tool-use ID, the decision can remain visible until the next submission, Stop or session end. A Stop yields **idle** even when the final assistant message asks a question. The fixture uses the Python Agent SDK v0.1.48 hook types and the CLI lifecycle reference. [Pinned input types](https://github.com/anthropics/claude-agent-sdk-python/blob/v0.1.48/src/claude_agent_sdk/types.py) · [Claude Code hooks](https://code.claude.com/docs/en/hooks)

**OpenCode.** The plugin receives `event({ event })`. A question or permission opens with `properties.id`. A reply or question rejection closes the matching `requestID` within that session. When requests overlap the latest pending one is shown. Session idle clears the turn, session deletion removes the chat, and plugin disposal withdraws its observed sessions. A TUI disconnect from a still-running shared server can leave a server-side session visible. [1.18.30 event schemas](https://github.com/anomalyco/opencode/blob/v1.18.30/packages/sdk/js/src/v2/gen/types.gen.ts) · [Plugin callbacks](https://github.com/anomalyco/opencode/blob/v1.18.30/packages/plugin/src/index.ts)

**Codex.** On a disposable CLI with trusted hooks, the observed sequence was `SessionStart → UserPromptSubmit → Interrupt → SessionEnd`. The test interrupted a turn directed at an offline endpoint. The local CLI's `codex app-server generate-json-schema --out DIR` places `item/tool/requestUserInput` in `ServerRequest.json` and omits it from the configured hook events. The TUI owns that protocol exchange. The adapter stays on the command-hook surface. A pre-tool callback alone would precede argument and mode validation, so it cannot confirm that a question was displayed. Codex also documents a separate permission hook. Interactive prompt and resolution traces for these paths are outstanding, so both explicit-input labels are unavailable here. [Codex hook reference](https://developers.openai.com/codex/hooks) · [0.172.0 input handler](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/handlers/request_user_input.rs)

**Pi.** The interactive extension reads the session manager's ID. A disposable TUI with a local fixture model produced `session_start → agent_start → agent_end → session_shutdown`. Between startup and the turn, a second extension opened a `ctx.ui.select` selector followed by a `ctx.ui.confirm` dialog. The installed dashboard showed idle during both and working during the local model turn. Pi exposes dialog methods to the calling extension and lifecycle callbacks to other extensions. [Pi 0.73.1 extension API](https://github.com/earendil-works/pi/blob/v0.73.1/packages/coding-agent/src/core/extensions/types.ts)

Native state is keyed by provider and session ID. A matching published harness ID retains its existing row. For Claude and Pi, a unique socket, pane and foreground process match preserves the tmux row's name and jump target. Shared-server and unbound sessions get their own session-ID rows. A separately discovered pane can remain visible with its usual activity estimate. The activity age comes from the observed event time.

When a provider hook carries a valid `CODEX_THREAD_ID` different from the chat's own session ID, Cat Herdr remembers that thread as its parent. A later hook can supply a new parent, even when the chat's status stays the same. If the thread ID is missing, invalid or the chat's own ID, Cat Herdr keeps the last parent.

Claude and Pi hooks also report the provider's process ID. On each hook Cat Herdr reads the process table and walks up from that process, nearest ancestor first. The first ancestor process held by another live chat makes that chat the parent, so a headless run started from a chat's shell nests under that chat. This process parent takes precedence over any `CODEX_THREAD_ID` parent. If two live chats hold the nearest such process, Cat Herdr links to neither and does not look further up. When that happens, when no ancestor matches, or when the process table cannot be read within one second, the chat keeps its last process parent or, with none recorded, its Codex thread parent. A slow or failed read never fails the hook. Cat Herdr reads only process and parent IDs, never process environments.

Agents matches the parent to a single chat by its native or published session ID. In both list views, `↳ ` marks each child below its parent, indented one step further at each level, so a grandchild sits two steps in. The repository tree uses the top-level chat's heading even if a descendant runs in another folder. A listed parent shows its children even when **u** hides chats without tmux panes. When the parent ends or leaves Agents, the child returns to the top level with its own children still below it, and follows the usual tmux filter. A chat whose parent links form a loop is listed once at the top level.

### Diagnose and replay

To diagnose ingestion, pipe a disposable native JSON event to `cat-herdr hook-event PROVIDER`. It prints the resulting label. Provider-installed commands discard this output and leave the provider in control of its own prompts. The private SQLite file at `${XDG_STATE_HOME:-$HOME/.local/state}/cat-herdr/native.sqlite3` contains session and request identifiers, display state, timestamps and optional pane coordinates. Prompt text, tool arguments, responses and transcript contents are excluded. A process killed before its exit callback can leave a stale row. After shutting down the adapters, removing this file resets native history.

From a checkout run `python3 -m unittest discover -s tests -p test_native_status.py`. The tests use empty homes, disposable state and two sessions sharing a directory. The TypeScript replay uses Node 23.6 or newer. The reduced Codex and Pi TUI traces are in `tests/fixtures/native-interactive.json`. To verify a wheel, install it in a fresh virtual environment, set `CAT_HERDR_TEST_BIN` to its `cat-herdr`, then run the same test file with that environment's Python.

## Optional cctop integration

On macOS, [cctop](https://github.com/st0012/cctop/blob/v0.21.4/README.md#install)
supplies the maintained integrations for Claude Code, Codex, Pi and OpenCode.
Install the signed app from the [release page](https://github.com/st0012/cctop/releases/tag/v0.21.4)
or use `brew install --cask st0012/cctop/cctop`. Launch cctop and open
**Settings → Tools**. The paths below describe cctop 0.21.4.

In Cat Herdr, press `?` then `s` for Hook Setup. On macOS it lists installed
CLIs on your PATH that have no current published cctop session. This can also
mean the provider is closed or the session is hidden.

## Claude Code

- **Set up.** In cctop click **Copy Install Command** for Claude Code. Review
  and run `claude plugin marketplace add st0012/cctop` and
  `claude plugin install cctop`. Start a fresh Claude Code session.
- **Confirm.** Check that the cctop plugin is enabled in `/plugin` and its
  lifecycle hooks appear in `/hooks`. Use the activity check below.
- **Repair.** Update the cctop marketplace and plugin in `/plugin`, check that
  the plugin is enabled in the intended scope, then restart Claude Code.
- **Remove.** Run `claude plugin remove cctop` and, to remove its marketplace,
  `claude plugin marketplace remove cctop`. Restart Claude Code.

[Claude Code hook events and plugin hooks](https://code.claude.com/docs/en/hooks)

## Codex

- **Set up.** Click **Install Hooks** for Codex. The default install adds
  cctop entries to `~/.codex/hooks.json` and installs `~/.codex/cctop-shim.sh`.
  Start a new Codex CLI session. Choose **Review hooks** at startup or open
  `/hooks` to inspect the cctop commands. If you approve every command in the
  startup list, choose **Trust all and continue**. You can also review and
  trust individual hooks in `/hooks`. Exit and restart Codex after granting
  trust so the fresh session runs `SessionStart`.
- **Confirm.** Check `/hooks` for enabled, trusted cctop entries. Use the
  activity check below.
- **Check exit reporting.** In `/hooks`, expand `SessionEnd` and look for
  the cctop shim among its commands. An Autometta entry alone sends the
  event only to Autometta. To verify delivery, archive a disposable Codex
  chat and inspect its record in `~/.cctop/sessions/`, matching the
  `harness_session_id` to the thread. A delivered end event sets
  `ended_at` even when the status still reads `waiting_input`. Resuming
  that chat clears the timestamp.
- **If the cctop command is missing.** If you want exit reporting, review
  the Codex hook installation or update in cctop **Settings → Tools**.
  Preserve existing hooks, then review the cctop command under `SessionEnd`
  in Codex, trust it if appropriate, and restart. This route is optional.
  Without a valid end timestamp Cat Herdr keeps the published chat eligible
  for the Agents list.
- **Repair.** Apply cctop's update for the hooks if it offers one. Check the
  Codex hook feature is enabled and the CLI reads the configuration directory
  cctop updated. Review changed commands in `/hooks`, approve them if
  appropriate, and restart.
- **Remove.** Use the removal button on the Codex row in cctop Settings. For
  manual removal, remove the cctop shim and only entries invoking it in
  `hooks.json`. Restart Codex.

[Codex hook events and trust review](https://developers.openai.com/codex/hooks)

## Pi

- **Set up.** Click **Install Plugin** for Pi. cctop installs
  `~/.pi/agent/extensions/cctop.ts`. Restart Pi in interactive mode.
- **Confirm.** Check that Pi's active agent directory contains the extension
  and use the activity check below. The extension reports interactive session
  startup, prompt submission and agent completion.
- **Repair.** Reinstall the bundled plugin through cctop and check the
  extension is in the directory Pi loads, especially if you use
  `PI_CODING_AGENT_DIR`. Restart Pi.
- **Remove.** Use the removal button on the Pi row in cctop Settings. If you
  copied the extension to a custom directory, remove that copy and restart Pi.

[Pi extension loading and lifecycle events](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/extensions.md)

## OpenCode

- **Set up.** Click **Install Plugin** for OpenCode. cctop installs
  `~/.config/opencode/plugins/cctop.js`. Restart OpenCode.
- **Confirm.** Check that OpenCode is loading the plugin from its active config
  directory and use the activity check below. The plugin reports startup,
  `chat.message` and `session.idle` among its events.
- **Repair.** Apply cctop's plugin update or reinstall it through Settings.
  If you use a custom config directory, check where OpenCode loads plugins.
  Restart OpenCode.
- **Remove.** Use the removal button on the OpenCode row in cctop Settings.
  If you copied the plugin to a custom directory, remove that copy and restart
  OpenCode.

[OpenCode plugin loading and events (v1)](https://github.com/anomalyco/opencode/blob/v1.18.30/packages/web/src/content/docs/plugins.mdx)

## Check activity

With cctop running, start a fresh interactive CLI in a tmux pane and look for
its session in cctop and Cat Herdr. A fresh session can show **idle**. Send a
prompt and look for **working** during the turn and **reply** after completion.
cctop eventually ages the waiting session back to idle. Check each provider in
its own session. If a session is missing, check whether
`~/.cctop/sessions/` has a recent record for it and whether the record is
hidden. If the cctop publisher has stopped, reopen cctop and check again.

Enter jumps to a matched live tmux pane. A hook-only row can show activity
without a pane to jump to. When a record specifies a tmux location, Cat Herdr
requires its exact socket and pane on the dashboard's tmux server.

## Linux and returning from tmux

On Linux, run `cat-herdr --dash` in your tmux server or from a terminal that
can reach it. Cat Herdr discovers live foreground agent processes in tmux and
uses the pane's screen for activity estimates. Claude Code and Codex have
prompt markers for this path. OpenCode can be discovered by its executable.
Pi running under Node needs a matching cctop record for pane discovery, so
the Linux tmux path may omit it. An unfamiliar prompt shows an unknown state.

The following are [stock tmux bindings](https://github.com/tmux/tmux/blob/master/tmux.1).
Check local bindings with `tmux list-keys -T prefix`. The default prefix is
`Ctrl-b`.

- After attaching from a plain terminal, use **prefix then d** to detach and
  return to the dashboard. Detaching leaves the agent running.
- After switching sessions inside tmux, use **prefix then L** to go back to the
  last session. Use **prefix then l** for the last window and **prefix then ;**
  for the last pane.
- In a nested split, send the prefix through the outer tmux before pressing
  `d`. With the stock bindings, press `Ctrl-b` twice and then `d` to detach
  the inner view.

# Configure an installed Cat Herdr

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
```

- `display.preview` defaults to `"hidden"`. `"open"` shows the preview as soon
  as a selected pane and enough space are available. Use Right or `l` to open
  it and Left or `h` to hide it for the current dashboard session.
- `integrations.cctop` defaults to `true`. Set it to `false` to skip cctop and
  keep live tmux discovery.
- `integrations.autometta` defaults to `true`. Set it to `false` to hide Runs
  and Alerts and show any live agent panes in the Agents list. With the
  defaults, absent integrations stay quiet.

Run `cat-herdr config --check` after an edit. The checker prints the file path
and reports invalid TOML or unsupported settings without rewriting the file.
Fix any error it reports before starting the dashboard.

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

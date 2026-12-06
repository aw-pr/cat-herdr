# Contributing to Cat Herdr

Use the [configuration guide](docs/ai-configuration.md) to tailor an installed
copy. Follow this guide to change Cat Herdr itself.

## Work locally

Clone the project or clone your own fork if you want a remote for your
changes. A local clone is enough to develop and test without a forge account.
Use Python 3.11 or newer for the commands below and have tmux on your PATH.
The Autometta tests also need [`yq`](https://github.com/mikefarah/yq) version
4. The `yq` package in Debian and Ubuntu is a different tool and fails them.
Run the commands from the checkout root.

```sh
git switch -c my-change
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
XDG_STATE_HOME="$(mktemp -d)" python -B -m unittest discover -s tests -v
cat-herdr --help
cat-herdr config --check
```

The unit tests run with `XDG_STATE_HOME` set to an empty directory so they never read the saved chats of the person running them.

Test interactive changes by opening the dashboard in a terminal with an agent
running in tmux. Read `AGENTS.md` for the source entry points.

To install from the checkout's committed `main`, replace `<checkout>` with
the absolute checkout path. Quote the `git+file://` URL if the path contains
spaces.

```sh
uv tool install git+file://<checkout>@main && cat-herdr install-shortcut
```

## Keep a fork or submit a change

You can keep your changes in your clone or fork for your own use. Forking is
optional and there is no requirement to submit changes. To keep a hosted copy,
create a fork from the upstream project, clone your fork and push your branch
to it after testing.

If the change could help others, you can open an upstream pull request from
your fork's branch. Include what changed, why it helps and which checks you ran.

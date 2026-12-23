# Working on Cat Herdr

For session pickup, read through the first history marker with
`sed '/^<!-- handoff:history -->$/q' HANDOFF.md` when the marker exists.
Search the indexed topics for the task. Check live Git and runtime state before
acting. Treat older instructions as dated evidence.

For an installed user's settings, follow [the configuration guide](docs/ai-configuration.md).
For changes to Cat Herdr source, use the local setup and checks in
[CONTRIBUTING.md](CONTRIBUTING.md).

The installed Python entry point and dashboard live in `src/cat_herdr/`.
The root `cat-herdr` launcher and `als` compatibility entry also run directly
from a checkout. Exercise both when changing behaviour they share.

"""Set up a private environment before the tests import Cat Herdr."""

import atexit
import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


environment = ExitStack()
atexit.register(environment.close)
root = Path(environment.enter_context(TemporaryDirectory(prefix="cat-herdr-tests-")))
for directory in ("home", "config", "state"):
    (root / directory).mkdir()

# A controller directory's existence signals that Autometta is installed.
# Reserve its path without creating it, so tests start with no controller.
environment.enter_context(patch.dict(os.environ, {
    "HOME": str(root / "home"),
    "XDG_CONFIG_HOME": str(root / "config"),
    "XDG_STATE_HOME": str(root / "state"),
    "AUTOMETTA_HOME": str(root / "autometta"),
}))
# Let escalation paths follow the temporary controller home and test overrides.
os.environ.pop("AUTOMETTA_ESCALATIONS", None)

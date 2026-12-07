"""Remember the Agents and Runs list views in the dashboard state directory."""

import fcntl
import json
import os

from .native import db_path
from .saved import write_save


def list_view_path():
    return db_path().with_name("list-view.json")


def load_list_views():
    try:
        data = json.loads(list_view_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {page: "tree" if data.get(page) == "tree" else "flat" for page in ("agents", "runs")}


def toggle_list_view(views, page):
    views[page] = "flat" if views[page] == "tree" else "tree"
    try:
        path = list_view_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Lock across the read and atomic replacement so another dashboard's change survives.
            fcntl.flock(directory, fcntl.LOCK_EX)
            remembered = load_list_views()
            remembered[page] = views[page]
            write_save(path, remembered)
        finally:
            os.close(directory)
    except (OSError, ValueError):
        pass

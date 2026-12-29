"""Which build of Cat Herdr is running: the version, and the commit when it can be known.

Everything is read from files. No program is started, and anything missing or
malformed only shortens the label.
"""

import json
import os
import re
import stat
from email.parser import HeaderParser
from functools import lru_cache
from pathlib import Path

UNKNOWN = "(unknown version)"
READ_LIMIT = 16 * 1024 * 1024

COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
VERSION = re.compile(r"[0-9A-Za-z.+!_-]{1,64}")
METADATA_FOLDER = re.compile(r"cat[-_.]herdr(-.*)?\.(dist|egg)-info", re.IGNORECASE)


def _read(path):
    # A pipe or device in place of a file must not hold up the start.
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError(f"not a file: {path}")
    with open(path, "rb") as handle:
        return handle.read(READ_LIMIT).decode("utf-8")


def _commit(text):
    return text if isinstance(text, str) and COMMIT.fullmatch(text) else None


def _project(root):
    """The `[project]` table of Cat Herdr's own pyproject.toml, or None for any other folder."""
    try:
        text = _read(root / "pyproject.toml")
    except (OSError, ValueError):
        return None
    table = re.search(r"(?ms)^\[project\][ \t]*\r?$(.*?)(?=^\[|\Z)", text)
    if table and re.search(r"""(?m)^name\s*=\s*["']cat-herdr["']""", table.group(1)):
        return table.group(1)
    return None


def _head_commit(root):
    """HEAD of the repository whose `.git` is in `root` itself."""
    git = root / ".git"
    if not git.is_dir():
        pointer = _read(git).strip()
        if not pointer.startswith("gitdir: "):
            return None
        git = root / pointer[len("gitdir: "):]
    head = _read(git / "HEAD").strip()
    if not head.startswith("ref: "):
        return _commit(head)
    ref = head[len("ref: "):]
    if not ref.startswith("refs/") or ".." in ref:
        return None
    try:
        common = git / _read(git / "commondir").strip()
    except FileNotFoundError:
        common = git
    try:
        return _commit(_read(common / ref).strip())
    except FileNotFoundError:
        pass
    for line in _read(common / "packed-refs").splitlines():
        commit, _, name = line.partition(" ")
        if name == ref:
            return _commit(commit)
    return None


def _installed_metadata(site):
    """The one Cat Herdr metadata folder in `site` and its version."""
    found = []
    for folder in site.iterdir():
        if not METADATA_FOLDER.fullmatch(folder.name):
            continue
        name = "METADATA" if folder.name.lower().endswith(".dist-info") else "PKG-INFO"
        headers = HeaderParser().parsestr(_read(folder / name))
        if re.sub(r"[-_.]+", "-", headers.get("Name", "")).lower() == "cat-herdr":
            found.append((folder, headers.get("Version", "")))
    # With two, there is no telling which one describes the running files.
    return found[0] if len(found) == 1 else (None, "")


def _installed_commit(metadata):
    origin = json.loads(_read(metadata / "direct_url.json"))
    return _commit(origin["vcs_info"]["commit_id"])


def label_for(module):
    """The label for the Cat Herdr whose package holds the file `module`."""
    version, commit_of, source = "", None, None
    try:
        package = Path(os.path.realpath(module)).parent
        root = package.parent.parent
        project = _project(root) if package.parent.name == "src" else None
        if project is not None:
            match = re.search(r"""(?m)^version\s*=\s*["']([^"'\r\n]*)["']""", project)
            version, commit_of, source = match.group(1) if match else "", _head_commit, root
        else:
            # Not resolved: an installer may link each file in from a shared cache.
            site = Path(os.path.abspath(module)).parent.parent
            source, version = _installed_metadata(site)
            commit_of = _installed_commit
    except Exception:
        return UNKNOWN
    if not VERSION.fullmatch(version):
        return UNKNOWN
    try:
        commit = commit_of(source)
    except Exception:
        commit = None
    return f"{version} ({commit[:7]})" if commit else version


@lru_cache(maxsize=None)
def build_label():
    """The running build, read on first use and kept: a later commit is not the running code."""
    return label_for(__file__)

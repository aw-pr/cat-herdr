"""Read Cat Herdr's settings and save optional integration toggles."""

import argparse
import fcntl
import os
import re
import stat
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path


INTEGRATION_KEYS = {"cctop", "autometta", "subscription_usage"}
INTEGRATIONS_HEADER = re.compile(r"[ \t]*\[[ \t]*integrations[ \t]*\][ \t]*(?:#[^\r]*)?\r?")
LAUNCHER_SUFFIX = re.compile(r"[A-Za-z0-9_]{1,16}")
PROGRAM_NAME = re.compile(r"[A-Za-z0-9_+-][A-Za-z0-9._+-]{0,63}")
BOOLEAN_LINE = re.compile(r"[ \t]*([a-z_]+)[ \t]*=[ \t]*(true|false)[ \t]*(?:#[^\r]*)?\r?")


@dataclass(frozen=True)
class Settings:
    preview: str = "hidden"
    cctop: bool = True
    autometta: bool = True
    subscription_usage: bool = False
    launchers: tuple = ()
    tmux_jump: str = "popup"
    programs: tuple = ()
    sessions: tuple = ()
    skip_folders: tuple = ()


class ConfigError(ValueError):
    pass


def config_path():
    base = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ".config"
    return base / "cat-herdr" / "config.toml"


def parse_launchers(table):
    """((suffix, command), ...) from [restore.launchers]; the command is checked but kept as written."""
    from .saved import launcher_words

    if not isinstance(table, dict):
        raise ConfigError("restore.launchers must be a TOML table")
    launchers = []
    for key, value in table.items():
        if not LAUNCHER_SUFFIX.fullmatch(key):
            raise ConfigError(f"restore.launchers.{key}: the key must be 1 to 16 letters, digits or _")
        if not isinstance(value, str) or not value:
            raise ConfigError(f"restore.launchers.{key} must be a non-empty string")
        try:
            launcher_words(value)
        except ValueError as error:
            raise ConfigError(f"restore.launchers.{key}: {error}") from error
        launchers.append((key, value))
    return tuple(launchers)


def parse_argv(key, value):
    if not isinstance(value, list) or not value or not all(isinstance(word, str) for word in value):
        raise ConfigError(f"{key} must be a non-empty array of strings")
    if any("\0" in word for word in value):
        raise ConfigError(f"{key} must not hold a NUL character")
    if not os.path.isabs(value[0]):
        raise ConfigError(f"{key} must start with the absolute path of an executable")
    return tuple(value)


def parse_programs(table):
    """((name, argv), ...) from [restore.programs]; each argv is kept word for word and nothing is run or looked up."""
    if not isinstance(table, dict):
        raise ConfigError("restore.programs must be a TOML table")
    programs = []
    for key, value in table.items():
        if not PROGRAM_NAME.fullmatch(key):
            raise ConfigError(f"restore.programs.{key}: the name must be 1 to 64 letters, digits or ._+- "
                              "and must not start with a dot")
        if isinstance(value, dict):
            raise ConfigError(f"restore.programs.{key} must be an array of strings; put a name that holds a dot in quotes")
        programs.append((key, parse_argv(f"restore.programs.{key}", value)))
    return tuple(programs)


def parse_sessions(table):
    if not isinstance(table, dict):
        raise ConfigError("restore.sessions must be a TOML table")
    sessions = []
    for key, value in table.items():
        name = key.removesuffix("*")
        if (not 1 <= len(name) <= 64 or name.startswith((" ", "-")) or name.endswith(" ")
                or any(not (char.isalnum() or char in "_ -") for char in name)):
            raise ConfigError(f"restore.sessions.{key!r}: use 1 to 64 letters, digits, underscores, spaces or hyphens "
                              "with no leading hyphen or outer spaces, optionally followed by *")
        if isinstance(value, str) and value != "skip":
            raise ConfigError(f'restore.sessions.{key} must be "skip" or an array of command words')
        sessions.append((key, "skip" if value == "skip" else parse_argv(f"restore.sessions.{key}", value)))
    return tuple(sessions)


def parse_skip_folders(value):
    if not isinstance(value, list) or not all(isinstance(path, str) and "\0" not in path and os.path.isabs(path)
                                              for path in value):
        raise ConfigError("restore.skip_folders must be an array of absolute paths without NUL characters")
    return tuple(value)


def check_executable(key, argv):
    if not os.path.isfile(argv[0]) or not os.access(argv[0], os.X_OK):
        raise ConfigError(f"{key}: {argv[0]} is not an executable file")


def check_programs(settings):
    """Raise ConfigError for the first recipe whose executable is not a file this user may run."""
    for name, argv in settings.programs:
        check_executable(f"restore.programs.{name}", argv)


def checked_settings(path, *, check_sessions=True):
    """Check every executable, or only pane programs for an explicit layout restore."""
    settings = load_settings(path)
    if settings is not None:
        try:
            check_programs(settings)
            if check_sessions:
                for name, value in settings.sessions:
                    if value != "skip":
                        check_executable(f"restore.sessions.{name}", value)
        except ConfigError as error:
            raise ConfigError(f"{path}: {error}") from error
    return settings


def parse_settings(data):
    sections = {"display": {"preview"}, "integrations": INTEGRATION_KEYS, "tmux": {"jump"},
                "restore": {"launchers", "programs", "sessions", "skip_folders"}}
    for section, values in data.items():
        if section not in sections:
            raise ConfigError(f"unknown section or key {section!r}")
        if not isinstance(values, dict):
            raise ConfigError(f"{section} must be a TOML table")
        for key in values:
            if key not in sections[section]:
                raise ConfigError(f"unknown key {section}.{key}")

    defaults = Settings()
    preview = data.get("display", {}).get("preview", defaults.preview)
    if preview not in ("hidden", "open"):
        raise ConfigError('display.preview must be "hidden" or "open"')
    jump = data.get("tmux", {}).get("jump", defaults.tmux_jump)
    if jump not in ("popup", "switch", "split"):
        raise ConfigError('tmux.jump must be "popup", "switch" or "split"')
    integrations = data.get("integrations", {})
    for key, value in integrations.items():
        if not isinstance(value, bool):
            raise ConfigError(f"integrations.{key} must be true or false")
    restore = data.get("restore", {})
    launchers = parse_launchers(restore["launchers"]) if "launchers" in restore else ()
    programs = parse_programs(restore["programs"]) if "programs" in restore else ()
    sessions = parse_sessions(restore.get("sessions", {}))
    skip_folders = parse_skip_folders(restore.get("skip_folders", []))
    return Settings(preview=preview, launchers=launchers, tmux_jump=jump, programs=programs,
                    sessions=sessions, skip_folders=skip_folders, **integrations)


def _parse_toml(source):
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError as error:
            raise ConfigError("reading TOML requires Python 3.11+ or tomli") from error

    return tomllib.loads(source)


def load_settings(path):
    try:
        source = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from error

    try:
        return parse_settings(_parse_toml(source.decode("utf-8")))
    except ValueError as error:
        raise ConfigError(f"{path}: {error}") from error


def _edit_integration(source, data, key, enabled):
    """Change a bare boolean in a simple table while preserving the source text."""
    unsupported = "Unsupported integrations syntax. Edit the configuration file manually."
    literal = "true" if enabled else "false"
    assignment = f"{key} = {literal}"
    first_break = source.find("\n")
    newline = "\r\n" if first_break > 0 and source[first_break - 1] == "\r" else "\n"
    if "integrations" not in data:
        separator = newline if source and not source.endswith("\n") else ""
        return f"{source}{separator}[integrations]{newline}{assignment}{newline}"

    lines = source.split("\n")
    headers = [i for i, line in enumerate(lines) if INTEGRATIONS_HEADER.fullmatch(line)]
    if len(headers) != 1:
        raise ConfigError(unsupported)
    header = headers[0]
    entries = {}
    for i in range(header + 1, len(lines)):
        line = lines[i].lstrip(" \t")
        if line.startswith("["):
            break
        if not line.strip() or line.startswith("#"):
            continue
        match = BOOLEAN_LINE.fullmatch(lines[i])
        if match is None:
            raise ConfigError(unsupported)
        entries[match[1]] = (i, match.span(2))
    if entries.keys() != data["integrations"].keys():
        raise ConfigError(unsupported)

    if key in entries:
        i, (start, end) = entries[key]
        lines[i] = lines[i][:start] + literal + lines[i][end:]
    else:
        i = max((i for i, _ in entries.values()), default=header)
        if i == len(lines) - 1:
            return source + newline + assignment
        suffix = "\r" if lines[i].endswith("\r") else ""
        lines.insert(i + 1, assignment + suffix)
    return "\n".join(lines)


def _atomic_config_write(path, source, mode):
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".config-", delete=False) as file:
            pending = Path(file.name)
            file.write(source.encode("utf-8"))
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        os.replace(pending, path)
        pending = None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def toggle_integration(key):
    if key not in INTEGRATION_KEYS:
        raise ConfigError("Unknown integration setting.")
    path = config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # The directory lock survives config.toml being created or replaced.
            fcntl.flock(directory, fcntl.LOCK_EX)
            try:
                with path.open("rb") as file:
                    raw = file.read()
                    mode = stat.S_IMODE(os.fstat(file.fileno()).st_mode)
            except FileNotFoundError:
                raw, mode = b"", 0o600
            try:
                source = raw.decode("utf-8")
                data = _parse_toml(source)
            except ValueError as error:
                raise ConfigError("Invalid TOML in the configuration file.") from error
            try:
                current = parse_settings(data)
            except ConfigError as error:
                raise ConfigError("Invalid settings. Run cat-herdr config --check for details.") from error

            enabled = not getattr(current, key)
            updated = _edit_integration(source, data, key, enabled)
            expected = replace(current, **{key: enabled})
            try:
                result = parse_settings(_parse_toml(updated))
            except ValueError as error:
                raise ConfigError("The settings edit did not produce valid TOML.") from error
            if result != expected:
                raise ConfigError("The settings edit would change other values.")
            _atomic_config_write(path, updated, mode)
            return result
        finally:
            os.close(directory)
    except PermissionError as error:
        raise ConfigError("Permission denied while saving settings.") from error
    except OSError as error:
        raise ConfigError("Could not read or write the configuration file.") from error


def dashboard_settings():
    try:
        return load_settings(config_path()) or Settings()
    except ConfigError as error:
        raise SystemExit(f"cat-herdr: {error}") from None


def run_config(args):
    parser = argparse.ArgumentParser(
        prog="cat-herdr config",
        description="Validate $XDG_CONFIG_HOME/cat-herdr/config.toml "
                    "(default: ~/.config/cat-herdr/config.toml).",
    )
    parser.add_argument("--check", action="store_true", required=True,
                        help="check the user file or report that defaults apply")
    parser.parse_args(args)
    path = config_path()
    try:
        settings = checked_settings(path)
    except ConfigError as error:
        parser.exit(1, f"cat-herdr: {error}\n")
    if settings is None:
        print(f"{path}: no configuration file, using defaults")
    else:
        print(f"{path}: configuration is valid")

"""Load and validate Cat Herdr's user settings without writing files."""

import argparse
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    preview: str = "hidden"
    cctop: bool = True
    autometta: bool = True


class ConfigError(ValueError):
    pass


def config_path():
    base = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ".config"
    return base / "cat-herdr" / "config.toml"


def parse_settings(data):
    sections = {"display": {"preview"}, "integrations": {"cctop", "autometta"}}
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
    integrations = data.get("integrations", {})
    for key, value in integrations.items():
        if not isinstance(value, bool):
            raise ConfigError(f"integrations.{key} must be true or false")
    return Settings(preview=preview, cctop=integrations.get("cctop", defaults.cctop),
                    autometta=integrations.get("autometta", defaults.autometta))


def load_settings(path):
    try:
        source = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from error

    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError as error:
            raise ConfigError(f"{path}: reading TOML requires Python 3.11+ or tomli") from error

    try:
        return parse_settings(tomllib.loads(source.decode("utf-8")))
    except ValueError as error:
        raise ConfigError(f"{path}: {error}") from error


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
        settings = load_settings(path)
    except ConfigError as error:
        parser.exit(1, f"cat-herdr: {error}\n")
    if settings is None:
        print(f"{path}: no configuration file, using defaults")
    else:
        print(f"{path}: configuration is valid")

"""Unified configuration access for Osh.

All Osh configuration is now stored as TOML. This module provides a single
place to read and write every config source:

- User config: ``~/.config/osh/config.toml``
- Project config: ``.osh/config.toml``
- Docker runtime config: ``.osh/docker.toml``
"""

import re
import warnings
from pathlib import Path

import click

try:
    import tomllib
except ImportError:  # pragma: no cover (<3.11)
    import tomli as tomllib


def get_user_config_path():
    """Return the path to the global user configuration file."""
    return Path.home() / ".config" / "osh" / "config.toml"


def get_project_config_path(base):
    """Return the path to the project-level TOML configuration file."""
    from .common import env_root

    return env_root(base) / ".osh" / "config.toml"


def get_docker_config_path(base):
    """Return the path to the Docker runtime TOML configuration file."""
    from .common import env_root

    return env_root(base) / ".osh" / "docker.toml"


# ---------------------------------------------------------------------------
# TOML helpers


_KEY_BARE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _format_toml_key(key):
    """Return a TOML-safe representation of *key* (quoted if not bare-legal)."""
    if _KEY_BARE_RE.match(key):
        return key
    escaped = key.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _format_toml_section(section):
    """Return a TOML-safe section header body, quoting each dotted segment."""
    return ".".join(_format_toml_key(part) for part in section.split("."))


def _format_toml_value(value):
    """Return a simple TOML representation of *value*."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Path):
        value = str(value)
    if isinstance(value, str):
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    raise ValueError(f"Unsupported TOML value type: {type(value)}")


def _dump_toml(path, data):
    """Write *data* (a mapping of sections to option dicts) to *path* as TOML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for section, options in data.items():
        if not isinstance(options, dict):
            continue
        if lines:
            lines.append("")
        lines.append(f"[{_format_toml_key(section)}]")
        for key, value in options.items():
            lines.append(f"{_format_toml_key(key)} = {_format_toml_value(value)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _load_toml(path):
    """Load *path* as TOML and return a dict, or an empty dict if missing."""
    if not path.exists():
        return {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError) as exc:  # pragma: no cover
        warnings.warn(f"Could not load config from {path}: {exc}")
        return {}
    return data if isinstance(data, dict) else {}


def _toml_header_section(stripped):
    """If *stripped* is a TOML table header, return ``(True, section)``."""
    if not stripped.startswith("["):
        return False, None
    try:
        parsed = tomllib.loads(stripped)
    except ValueError:
        return False, None
    if stripped.startswith("[["):
        return True, None
    parts = []
    cur = parsed
    while isinstance(cur, dict) and len(cur) == 1:
        k, v = next(iter(cur.items()))
        parts.append(k)
        cur = v
    return True, ".".join(parts) if parts and cur == {} else None


def _find_toml_section_key(lines, section, key):
    """Return ``(key_line, section_start)`` for *key* inside *section*."""
    in_section = False
    section_start = None
    key_pattern = re.compile(rf'^\s*(?:"{re.escape(key)}"|{re.escape(key)})\s*=.*$')
    for i, line in enumerate(lines):
        is_header, header_section = _toml_header_section(line.strip())
        if is_header:
            if header_section == section:
                in_section = True
                section_start = i
            else:
                in_section = False
            continue
        if in_section and key_pattern.match(line):
            return i, section_start
    return None, section_start


def _insert_after_section_header(lines, section_start, new_line):
    insert_pos = section_start + 1
    while insert_pos < len(lines) and (
        lines[insert_pos].strip() == "" or lines[insert_pos].strip().startswith("#")
    ):
        insert_pos += 1
    lines.insert(insert_pos, new_line)


def _append_new_toml_section(lines, section, new_line):
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    if lines and lines[-1].strip() != "":
        lines.append("\n")
    lines.append(f"[{_format_toml_section(section)}]\n")
    lines.append(new_line)


def _write_toml_section_key(path, section, key, value):
    """Persist ``key = value`` inside *section*, preserving other content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    formatted = _format_toml_value(value)

    lines = (
        path.read_text(encoding="utf-8").splitlines(keepends=True)
        if path.exists()
        else []
    )

    key_line, section_start = _find_toml_section_key(lines, section, key)

    formatted_key = _format_toml_key(key)
    if key_line is not None:
        lines[key_line] = f"{formatted_key} = {formatted}\n"
    elif section_start is not None:
        _insert_after_section_header(
            lines, section_start, f"{formatted_key} = {formatted}\n"
        )
    else:
        _append_new_toml_section(lines, section, f"{formatted_key} = {formatted}\n")

    path.write_text("".join(lines), encoding="utf-8")


def _remove_toml_section_key(path, section, key):
    """Remove ``key`` from *section* in *path* if present."""
    if not path.exists():
        return
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    key_line, _ = _find_toml_section_key(lines, section, key)
    if key_line is None:
        return
    del lines[key_line]
    path.write_text("".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Config store


class ConfigStore:
    """Simple TOML-backed configuration object.

    Provides a small ``configparser``-like interface so callers can keep using
    ``get``, ``set``, ``has_section`` and ``items`` while the file format is
    now TOML.
    """

    def __init__(self, data=None):
        self._data = data if data is not None else {}

    def _ensure_section(self, section):
        if section not in self._data or not isinstance(self._data[section], dict):
            self._data[section] = {}
        return self._data[section]

    def has_section(self, section):
        """Return True if *section* exists and is a mapping."""
        return section in self._data and isinstance(self._data[section], dict)

    def has_option(self, section, option):
        """Return True if *option* exists in *section*."""
        return self.has_section(section) and option in self._data[section]

    def add_section(self, section):
        """Create *section* if it does not already exist."""
        self._ensure_section(section)

    def get(self, section, option, fallback=None):
        """Return the value for *section*/*option* or *fallback*."""
        if not self.has_option(section, option):
            return fallback
        return self._data[section][option]

    def set(self, section, option, value):
        """Set *option* in *section* to *value*."""
        self._ensure_section(section)[option] = value

    def remove(self, section, option):
        """Remove *option* from *section* if it exists."""
        if self.has_option(section, option):
            del self._data[section][option]

    def items(self, section):
        """Return ``(key, value)`` pairs for *section*."""
        if not self.has_section(section):
            return []
        return list(self._data[section].items())

    def to_dict(self):
        """Return the raw nested dict."""
        return self._data


# ---------------------------------------------------------------------------
# User config (TOML)


def load_user_init_config():
    """Load optional user-level init defaults.

    Merges the ``init`` and ``user`` sections, with ``user`` taking precedence,
    and converts string booleans to real booleans.
    """
    data = _load_toml(get_user_config_path())

    result = {}
    if isinstance(data.get("init"), dict):
        result.update(data["init"])
    if isinstance(data.get("user"), dict):
        result.update(data["user"])

    for key, value in result.items():
        if isinstance(value, str) and value.lower() in ("true", "false"):
            result[key] = value.lower() == "true"
    return result


def save_user_preference(key, value, section="user"):
    """Persist *key* = *value* in the specified section of the user config."""
    _write_toml_section_key(get_user_config_path(), section, key, value)


def get_user_preference(key, section="user", fallback=None):
    """Return *key* from *section* of the user config, or *fallback*."""
    data = _load_toml(get_user_config_path())
    section_data = data.get(section)
    if not isinstance(section_data, dict):
        return fallback
    return section_data.get(key, fallback)


# ---------------------------------------------------------------------------
# Project config (TOML)


def _no_project_error():
    """Error for project-config writes attempted outside an Osh project."""
    return click.ClickException(
        "Not inside an Osh project; run 'osh init' to create one."
    )


def _ensure_default_sections(data):
    for section in ("db", "user"):
        if section not in data or not isinstance(data[section], dict):
            data[section] = {}
    return data


def _flatten_section(options, prefix=""):
    """Flatten nested TOML tables produced by dotted keys back to flat keys."""
    result = {}
    for key, value in options.items():
        dotted = f"{prefix}{key}"
        if isinstance(value, dict):
            result.update(_flatten_section(value, prefix=f"{dotted}."))
        else:
            result[dotted] = value
    return result


def load_project_config(base):
    """Load or create the Osh project configuration.

    *base* ``None`` means "no project": an empty store with the default
    sections is returned, so reads fall back cleanly.
    """
    if base is None:
        return ConfigStore(_ensure_default_sections({}))
    data = _load_toml(get_project_config_path(base))
    for section, options in list(data.items()):
        if isinstance(options, dict):
            data[section] = _flatten_section(options)
    return ConfigStore(_ensure_default_sections(data))


def save_project_config(base, cfg):
    """Write the Osh project configuration file.

    *base* ``None`` (no project) is a ``ClickException`` — there is no
    ``.osh/config.toml`` to write.
    """
    if base is None:
        raise _no_project_error()
    if isinstance(cfg, ConfigStore):
        data = cfg.to_dict()
    else:
        data = cfg
    _dump_toml(get_project_config_path(base), _ensure_default_sections(data))


def get_project_config(base, section, option, fallback=None):
    """Return a value from ``.osh/config.toml`` or *fallback* if it is missing."""
    cfg = load_project_config(base)
    if not cfg.has_option(section, option):
        return fallback
    return cfg.get(section, option)


def set_project_config(base, section, option=None, value=None, *, values=None):
    """Set one or more values in ``.osh/config.toml``, creating the section if absent.

    *base* ``None`` (no project) is a ``ClickException``.
    """
    if base is None:
        raise _no_project_error()
    cfg = load_project_config(base)
    if option is not None:
        if value is None:
            raise ValueError(f"value required for option {option!r}")
        cfg.set(section, option, value)
    if values is not None:
        for opt, val in values.items():
            cfg.set(section, opt, val)
    save_project_config(base, cfg)


def unset_project_config(base, section, option):
    """Remove *option* from *section* in ``.osh/config.toml`` if it exists.

    *base* ``None`` (no project) is a ``ClickException``.
    """
    if base is None:
        raise _no_project_error()
    cfg = load_project_config(base)
    if not cfg.has_option(section, option):
        return
    cfg.remove(section, option)
    save_project_config(base, cfg)


def read_project_config(base, option, fallback=None):
    """Read *option* from the ``user`` section of ``.osh/config.toml``."""
    return get_project_config(base, "user", option, fallback)


def get_init_parent(base):
    """Return the enclosing project recorded by ``osh init``, or None.

    ``init.parent`` in ``.osh/config.toml`` is stored relative to *base* so
    the config stays valid when a checkout moves; absolute paths written by
    older versions are still resolved.
    """
    parent = get_project_config(base, "init", "parent")
    if not parent:
        return None
    path = Path(parent)
    if not path.is_absolute():
        path = Path(base) / path
    return path.resolve()


# ---------------------------------------------------------------------------
# Docker runtime config (TOML)


def load_docker_config(base):
    """Load the Docker runtime configuration from ``.osh/docker.toml``."""
    return _load_toml(get_docker_config_path(base))


def save_docker_config(base, data):
    """Write ``.osh/docker.toml`` from the flat *data* mapping."""
    config_path = get_docker_config_path(base)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key} = {_format_toml_value(value)}" for key, value in data.items()]
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

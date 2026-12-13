"""Project-local backup cache helpers.

The backup cache lives under ``.osh/backups`` and is shared by the
``osh db backup`` and ``osh db restore`` commands. These helpers are kept in
core so that both plugins can use them without depending on each other.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import click

from ...common import env_root


def get_cache_dir(base):
    """Return the backup cache directory for an Osh project."""
    return env_root(base) / ".osh" / "backups"


def _metadata_path(backup_path):
    """Return the sidecar metadata path for a cached backup."""
    return Path(str(backup_path) + ".meta.json")


def write_metadata(
    backup_path,
    *,
    source,
    format,
    requested_format=None,
    created_at=None,
    published_path=None,
):
    """Write the metadata sidecar next to a cached backup.

    *published_path* is where the backup will live once published —
    recorded as ``path`` instead of the staging location.
    """
    created_at = created_at or datetime.now(timezone.utc).isoformat()
    meta = {
        "source": source,
        "format": format,  # Always the detected format (source of truth)
        "created_at": created_at,
        "path": str(backup_path if published_path is None else published_path),
    }
    # Only include requested_format if user explicitly specified it
    if requested_format is not None:
        meta["requested_format"] = requested_format
    _metadata_path(backup_path).write_text(json.dumps(meta, indent=2))


def read_metadata(backup_path):
    """Read metadata for a cached backup, falling back to file metadata."""
    meta_path = _metadata_path(backup_path)
    if meta_path.exists():
        try:
            return json.loads(meta_path.read_text())
        except json.JSONDecodeError:
            pass
    stat = backup_path.stat()
    return {
        "source": "unknown",
        "format": backup_path.suffix.lstrip("."),
        "created_at": datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        ).isoformat(),
        "path": str(backup_path),
    }


def list_cache(base, *, limit=20, reverse=False):
    """Return cached backups sorted newest first by default.

    Entries have their filename as a stable cache ID when selectable, or
    ``None`` when restorable by explicit path only — reordering or adding
    backups can never rebind an id to a different file.
    """
    cache_dir = get_cache_dir(base)
    if not cache_dir.exists():
        return []

    backups = []
    for path in cache_dir.iterdir():
        if path.is_file() and not path.name.endswith(".meta.json"):
            backups.append(path)

    backups.sort(key=lambda p: p.stat().st_mtime, reverse=not reverse)

    result = []
    for path in backups[:limit]:
        meta = read_metadata(path)
        try:
            _resolve_cache_candidate(cache_dir, path.name)
        except click.ClickException:
            cache_id = None
        else:
            cache_id = path.name
        result.append(
            {
                "id": cache_id,
                "filename": path.name,
                "source": meta.get("source", "unknown"),
                "created_at": meta.get("created_at", ""),
                "path": path,
            }
        )
    return result


def resolve_cache_id(base, cache_id):
    """Return the cached backup path for a ``cache:<filename>`` reference.

    Only a bare filename inside the cache directory is accepted — no
    positions (legacy numeric ids), paths, dot entries or metadata
    sidecars — so a reference can never escape the cache or silently
    select a different backup after the listing changes.
    """
    return _resolve_cache_candidate(get_cache_dir(base), str(cache_id))


def _resolve_cache_candidate(cache_dir, name):
    if not name or name in (".", ".."):
        raise click.ClickException(
            f"Invalid cache reference 'cache:{name}'. "
            "Use cache:<filename> — run 'osh db backups' to list them."
        )
    if name.isdigit():
        raise click.ClickException(
            "Numeric backup IDs are no longer supported. "
            "Run 'osh db backups' and use cache:<filename>."
        )
    if "/" in name or "\\" in name:
        raise click.ClickException(
            f"Invalid cache reference 'cache:{name}': "
            "use a backup filename, not a path."
        )
    if name.endswith(".meta.json"):
        raise click.ClickException(
            f"Invalid cache reference 'cache:{name}': "
            ".meta.json files are metadata, not backups."
        )
    candidate = cache_dir / name
    if not candidate.is_file():
        raise click.ClickException(
            f"Cache entry '{name}' not found. "
            "Run 'osh db backups' to list cached backups."
        )
    resolved = candidate.resolve()
    if resolved.parent != cache_dir.resolve():
        raise click.ClickException(
            f"Cache entry '{name}' escapes the backup cache directory."
        )
    return candidate

"""Named backup sources ("remotes") for ``osh db backup``/``osh db restore``.

Remotes give a backup source string a short, stable name — git-remote style —
so ``osh db backup prod`` works instead of retyping a full
``odoosh://``/``https://`` URL. ``osh db restore <name>`` still resolves the
newest cached backup fetched from the remote, but prints a deprecation
warning — prefer the backup file path printed by ``osh db backup`` or listed
by ``osh db backups``. Remotes are stored in the project's
``.osh/config.toml`` under the ``[remote]`` section, next to the ``[db]``
branch mappings.
"""

import re

import click

from ... import echo
from ...backup_sources import SourceError
from ...cli_utils import emit_json
from ...common import find_project_root
from ...db import load_osh_config, set_project_config
from ...handlers import CommandHandler, subcommand
from .cache import list_cache
from .registry import canonical_source, parse_source

_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def get_remotes(base):
    """Return the ``{name: source}`` remotes stored in ``.osh/config.toml``."""
    if base is None:
        return {}
    return dict(load_osh_config(base).items("remote"))


def resolve_remote(base, name):
    """Return the source string registered for remote *name*, or None."""
    return get_remotes(base).get(name)


def resolve_remote_source(base, arg):
    """Return the source for *arg*, resolving a registered remote name."""
    return resolve_remote(base, arg) or arg


def newest_cache_for_remote(base, name):
    """Return the newest cached backup fetched from remote *name*.

    Returns None when *name* is not a registered remote. Raises
    ``ClickException`` when the remote exists but has no cached backup yet.
    """
    source = resolve_remote(base, name)
    if source is None:
        return None
    return _newest_cache_matching(
        base, source, what=f"remote '{name}' ({source})", hint=name
    )


def newest_cache_for_source(base, source):
    """Return the newest cached backup fetched from *source*.

    Cache entries are matched by canonical source identity, so cosmetic
    differences (e.g. an Odoo ``/web`` path copied from the browser) still
    match. Returns None when *source* is not a recognized ``scheme://``
    source string. Raises ``ClickException`` when it is recognized but has
    no cached backup yet.
    """
    if source is None or canonical_source(source) is None:
        return None
    return _newest_cache_matching(base, source, what=source, hint=source)


def _newest_cache_matching(base, source, *, what, hint):
    """Return the newest cached backup whose source matches *source*."""
    key = canonical_source(source)
    for entry in list_cache(base, limit=None):
        if key is None:
            match = entry["source"] == source
        else:
            entry_key = canonical_source(entry["source"])
            match = entry_key is not None and entry_key == key
        if match:
            return entry["path"]
    raise click.ClickException(
        f"No cached backup from {what}. Run 'osh db backup {hint}' first."
    )


class DbRemote(CommandHandler):
    """Manage named backup sources (git-remote style).

    A remote maps a short name to a backup source string, so
    ``osh db backup prod`` can be used instead of the full source URL.
    ``osh db restore <name>`` still works as a deprecated selector for the
    newest cached backup fetched from that source.
    """

    _cli_name = "db.remote"

    @subcommand
    @click.argument("name")
    @click.argument("source")
    def add(self):
        """Register SOURCE under NAME for ``osh db backup``.

        NAME must not look like a source URL or cache reference, so it stays
        unambiguous when used as an argument to ``osh db backup``/``osh db
        restore``.
        """
        base = find_project_root(required=True)
        if not _REMOTE_NAME_RE.match(self.name):
            raise click.ClickException(
                f"Invalid remote name '{self.name}'. "
                "Use letters, digits, '-', '_' or '.'."
            )
        if resolve_remote(base, self.name) is not None:
            raise click.ClickException(f"Remote '{self.name}' already exists.")
        try:
            parse_source(self.source, base=base, prompt_for_format=False)
        except SourceError as exc:
            raise click.ClickException(f"Invalid backup source: {exc}") from exc
        set_project_config(base, "remote", self.name, self.source)
        echo.info(f"Remote '{self.name}' -> {self.source}")

    @subcommand
    @click.option(
        "--json",
        "as_json",
        is_flag=True,
        help="Print the remotes as JSON for machine consumption.",
    )
    def list(self):
        """List registered remotes."""
        base = find_project_root(required=True)
        remotes = get_remotes(base)
        if self.as_json:
            emit_json(
                {
                    "remotes": [
                        {"name": name, "source": source}
                        for name, source in sorted(remotes.items())
                    ]
                }
            )
            return
        if not remotes:
            echo.info("No remotes configured.", err=True)
            return
        for name, source in sorted(remotes.items()):
            echo.info(f"{name}\t{source}")


class BackupRemote(DbRemote):
    """Deprecated alias of ``osh db remote``, kept for compatibility."""

    _cli_name = "backup.remote"
    _cli_hidden = True

    def add(self):
        echo.warning(
            "'osh backup remote' is deprecated — use 'osh db remote'.",
            err=True,
        )
        super().add()

    def list(self):
        echo.warning(
            "'osh backup remote' is deprecated — use 'osh db remote'.",
            err=True,
        )
        super().list()

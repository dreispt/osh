"""Staging artifact inspection and cleanup for ``osh db restore``.

``DbRestoreCleanup`` is the ``osh db restore-cleanup`` command; the
module-level routines are shared with ``restore_cmd``, which removes the
staging database and filestore a failed replacement restore created.
"""

import re
from pathlib import PurePosixPath

import click

from ... import cli_utils, db, echo
from ...common import find_project_root
from ...handlers import CommandHandler

_STAGING_NAME = re.compile(r"osh-restore-[0-9a-f]{32}")


class DbRestoreCleanup(CommandHandler):
    """Preview or remove abandoned ``osh db restore`` staging artifacts.

    With no NAME, lists staging candidates — databases and filestore
    directories matching ``osh-restore-<32 lowercase hex>`` — found on
    the configured server and in the runtime data directory. A match is
    a candidate, not proof a restore is abandoned; the listing changes
    nothing.

    With NAME, interactively confirms removal of that exact staging
    database and its matching filestore. The name must match the
    generated staging format; recovery names, the current branch
    database, incoming filestore links, and a present cutover lock are
    refused. There is no bulk or non-interactive deletion — removal
    always asks and defaults to no.
    """

    _cli_name = "db.restore-cleanup"

    name = None

    @click.argument("name", required=False)
    def run(self):
        base = find_project_root()
        name = self.name
        if name is None:
            _preview(self.ctx, base)
            return
        if not _STAGING_NAME.fullmatch(name):
            raise click.ClickException(f"'{name}' is not a restore staging name.")
        if base is not None and db.resolve_db_name(base, verbose=False) == name:
            raise click.ClickException(f"'{name}' is the current branch database.")
        cli_utils.require_input("Restore staging cleanup")
        if not cli_utils.stdin_is_tty():
            raise click.ClickException(
                "Restore staging cleanup requires an interactive terminal."
            )
        path = db.filestore_path(base, name)
        exists = db.require_database_status(base, name, ctx=self.ctx)
        has_store = _filestore_exists(self.ctx, base, path)
        if not exists and not has_store:
            echo.info(f"No staging database or filestore named '{name}'.")
            return
        _check_cutover_locks(self.ctx, base, name, path)
        removal = f"staging database '{name}'" if exists else f"filestore for '{name}'"
        if path is not None:
            removal += (
                f" and its matching filestore ({path})" if exists else f" ({path})"
            )
        click.confirm(
            "Stop any running restores, reconcile any cutover lock, and "
            f"verify this staging is abandoned. Remove {removal}?",
            default=False,
            abort=True,
        )
        _check_cutover_locks(self.ctx, base, name, path)
        if not exists and db.require_database_status(base, name, ctx=self.ctx):
            raise click.ClickException(
                f"Database '{name}' appeared during cleanup; refusing to "
                "remove unapproved artifacts — run the preview again."
            )
        remove_staging(self.ctx, base, name, path, drop_database=exists)


def _preview(ctx, base):
    """List staging candidates from the catalog and the filestore root."""
    returncode, stdout, stderr = db.run_in_runtime(
        ctx, base, ["psql", "-X", "-w", "-l"], dry_run=True
    )
    if returncode != 0 or not stdout or db._psql_table_split(stdout)[1] is None:
        detail = (stderr or "").strip()
        raise click.ClickException(
            "Could not list databases for the restore-cleanup preview: "
            f"{detail or 'unrecognized psql output'}"
        )
    db_names = {
        name for name in db._list_db_names(stdout) if _STAGING_NAME.fullmatch(name)
    }
    store_names = _filestore_candidates(ctx, base)
    current = db.resolve_db_name(base, verbose=False) if base is not None else None
    candidates = (db_names | store_names) - ({current} if current else set())
    if not candidates:
        echo.info("No restore staging candidates found.")
        return
    for name in sorted(candidates):
        present = [
            label
            for label, names in (
                ("database", db_names),
                ("filestore", store_names),
            )
            if name in names
        ]
        echo.info(f"{name}  ({', '.join(present)})")
    echo.info(
        "Staging candidates can still belong to a running restore. "
        "Inspect first, then remove one with 'osh db restore-cleanup NAME' "
        "— it asks for interactive confirmation.",
        err=True,
    )


def _filestore_candidates(ctx, base):
    """Return staging-shaped directory names under the filestore root."""
    path = db.filestore_path(base, "unused")
    if path is None:
        return set()
    root = str(PurePosixPath(path).parent)
    script = db.PATH_PARENT_PROBE + (
        'path_parent_accessible "$1" || exit 2; '
        '[ -e "$1" ] || [ -L "$1" ] || exit 1; '
        '[ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ] || exit 2; '
        'for entry in "$1"/osh-restore-*; do '
        '[ -d "$entry" ] && [ ! -L "$entry" ] || continue; '
        'printf "%s\\000" "${entry##*/}"; '
        "done; exit 0"
    )
    status, stdout, stderr = db.run_in_runtime(
        ctx, base, ["sh", "-c", script, "osh-fs-list", root], dry_run=True
    )
    if status == 1:
        return set()
    if status != 0:
        detail = (stderr or "").strip()
        raise click.ClickException(
            f"Could not list filestore staging candidates in '{root}': "
            f"{detail or f'exit status {status}'}"
        )
    return {
        name for name in stdout.split("\0") if name and _STAGING_NAME.fullmatch(name)
    }


def require_unused_filestore(ctx, base, path):
    """Refuse to start staging when its filestore path already exists."""
    if _filestore_exists(ctx, base, path):
        raise click.ClickException(f"Staging filestore '{path}' already exists.")


def remove_staging(ctx, base, name, path, *, drop_database):
    """Drop the staging database and remove its filestore directory."""
    if not _STAGING_NAME.fullmatch(name):
        raise click.ClickException(f"'{name}' is not a restore staging name.")
    has_store = _filestore_exists(ctx, base, path)
    if path is not None:
        links = db.find_filestore_links(ctx, base, path)
        if links:
            linked = ", ".join(links)
            raise click.ClickException(
                f"Cannot remove '{name}': filestore linked by {linked}."
            )
    if drop_database:
        status, _, stderr = db.run_in_runtime(
            ctx, base, ["dropdb", "--no-password", "--if-exists", "--", name]
        )
        if status != 0:
            raise click.ClickException(
                f"Could not drop staging database '{name}': {stderr}"
            )
    if has_store:
        status, _, stderr = db.run_in_runtime(ctx, base, ["rm", "-rf", "--", path])
        if status != 0:
            raise click.ClickException(
                f"Could not remove staging filestore '{path}': {stderr}"
            )
    echo.success(f"Removed staging artifacts for '{name}'.", err=True)


def _check_cutover_locks(ctx, base, name, path):
    """Refuse cleanup while any cutover lock exists under the data dir."""
    if path is None:
        return
    locks = str(PurePosixPath(path).parent.parent / ".osh-restore-locks")
    script = db.PATH_PARENT_PROBE + (
        'root="$1"; '
        'path_parent_accessible "$root" || exit 3; '
        '[ -L "$root" ] && exit 2; '
        '[ -e "$root" ] || exit 1; '
        '[ -d "$root" ] || exit 4; '
        '[ -r "$root" ] && [ -x "$root" ] || exit 3; '
        'found=""; '
        'for entry in "$root"/* "$root"/.[!.]* "$root"/..?*; do '
        '[ -e "$entry" ] || [ -L "$entry" ] || continue; '
        'found="$found ${entry##*/}"; '
        "done; "
        'if [ -n "$found" ]; then printf "%s" "$found"; exit 0; fi; '
        "exit 1"
    )
    status, stdout, stderr = db.run_in_runtime(
        ctx, base, ["sh", "-c", script, "osh-locks", locks]
    )
    if status == 0:
        raise click.ClickException(
            f"Cannot remove '{name}': cutover lock(s) present in '{locks}':"
            f" {stdout.strip()}. Reconcile the databases and filestores "
            "before clearing the lock — never remove it while a restore "
            "may be active."
        )
    if status == 1:
        return
    detail = (stderr or "").strip()
    raise click.ClickException(
        f"Could not inspect cutover locks '{locks}': "
        f"{detail or f'exit status {status}'}"
    )


def _filestore_exists(ctx, base, path):
    """Return True/False for *path*; raise when it is not a plain dir."""
    if path is None:
        return False
    script = db.PATH_PARENT_PROBE + (
        'path_parent_accessible "$1" || exit 3; '
        '[ -L "$1" ] && exit 2; '
        '[ -e "$1" ] || exit 1; '
        '[ -d "$1" ] || exit 2; '
        "exit 0"
    )
    status, _, stderr = db.run_in_runtime(
        ctx, base, ["sh", "-c", script, "osh-fs-exists", path]
    )
    if status == 0:
        return True
    if status == 1:
        return False
    if status == 2:
        raise click.ClickException(
            f"Staging filestore '{path}' exists but is not a plain "
            "directory — refusing to touch it."
        )
    detail = (stderr or "").strip()
    raise click.ClickException(
        f"Could not inspect staging filestore '{path}': "
        f"{detail or f'exit status {status}'}"
    )

"""Backup restore internals for ``osh db restore``.

These helpers resolve a backup file from the project cache or a path, pick
the right restore tool for its format, restore the dump, copy the filestore
for ``.zip`` backups, and run neutralization SQL scripts.

Backup contents are streamed through the runtime's stdin, so the same
commands work identically on host and container runtimes — no host file
path ever reaches the execution environment.
"""

import contextlib
import gzip
import os
import shlex
import shutil
import stat
import tempfile
import time
import zipfile
import zlib
from pathlib import Path, PurePosixPath

import click

from ... import db, echo
from ...db import (
    _maintenance_db,
    filestore_path,
    install_filestore,
    move_filestore,
    run_in_runtime,
    run_psql_script,
)
from ...sql_scripts import filter_sql_scripts, resolve_sql_scripts, run_sql_scripts
from ...termui import human_duration, human_size, stdin_progress
from .cache import get_cache_dir, list_cache, read_metadata, resolve_cache_id
from .format_detect import detect_backup_format_by_content

SOURCE_COLUMN_WIDTH = 40
SOURCE_TRUNCATE_AT = SOURCE_COLUMN_WIDTH - len("...")
FALLBACK_SCRIPT = "000_osh_default.sql"

# Single transaction that renames the live target to the recovery name
# and the staging database into its place. psql variable binding quotes
# the identifiers; ``-w`` fails instead of prompting for a password.
PROMOTE_SQL = (
    "BEGIN;\n"
    'ALTER DATABASE :"target" RENAME TO :"recovery";\n'
    'ALTER DATABASE :"staging" RENAME TO :"target";\n'
    "COMMIT;\n"
)


def resolve_backup_path(base, dump):
    """Resolve a dump argument to an existing file path.

    *base* ``None`` (no project) means there is no backup cache: *dump*
    must be a plain file path — ``cache:`` references and cache lookups
    are unavailable.
    """
    if dump is None:
        if base is None:
            raise click.ClickException(
                "No backup file given — outside an Osh project there is "
                "no backup cache; pass a dump file path."
            )
        entries = list_cache(base, limit=1)
        if not entries:
            raise click.ClickException(
                "No cached backup found. Run 'osh db backup <source>' first."
            )
        return warn_legacy_backup_selector(entries[0]["path"])

    if dump.startswith("cache:"):
        if base is None:
            raise click.ClickException(
                f"Invalid cache reference outside an Osh project: {dump}. "
                "Pass a plain backup file path instead."
            )
        return warn_legacy_backup_selector(resolve_cache_id(base, dump[6:]))

    path = Path(dump).expanduser()
    if base is not None and _is_cache_basename(dump):
        cache_dir = get_cache_dir(base)
        if cache_dir.exists():
            cached = cache_dir / path.name
            if cached.is_file():
                return warn_legacy_backup_selector(cached)

    if not path.exists():
        raise click.ClickException(f"Backup file not found: {path}")

    return path.resolve()


def warn_legacy_backup_selector(path):
    """Warn about cache-based selection and return the selected backup."""
    command = shlex.join(["osh", "db", "restore", str(path.absolute())])
    echo.warning(
        f"Selecting a backup from the cache is deprecated. Use: {command}",
        err=True,
    )
    return path


def _is_cache_basename(dump):
    """True when *dump* is a bare filename with no directory component.

    Only bare names fall back to the backup cache — a path containing
    ``/`` or ``\\`` (including explicit ``./`` and ``../``) always wins
    over the cache and resolves relative to the working directory.
    """
    return (
        not Path(dump).is_absolute()
        and "/" not in dump
        and "\\" not in dump
        and dump not in (".", "..")
    )


def list_cached_backups(base, *, limit, reverse):
    """List backups stored in the project cache."""
    entries = list_cache(base, limit=limit, reverse=reverse)
    if not entries:
        echo.info("No cached backups.", err=True)
        return

    echo.info(f"{'Source':<{SOURCE_COLUMN_WIDTH}} {'Created':<20} {'Path'}")
    for entry in entries:
        source = entry["source"]
        if len(source) > SOURCE_TRUNCATE_AT + len("..."):
            source = source[:SOURCE_TRUNCATE_AT] + "..."
        echo.info(
            f"{source:<{SOURCE_COLUMN_WIDTH}} "
            f"{entry['created_at']:<20} {entry['path']}"
        )


def backup_format(dump_path):
    """Return the restore format for *dump_path*, validating it first.

    Detection keeps the historical precedence — cached metadata, then
    file content, then the file suffix — and additionally requires the
    file to exist and a ``.zip`` backup to actually contain a real
    ``dump.sql`` file. The check confirms the archive's structure, not
    every entry's contents; it runs before any database is created or
    modified.
    """
    dump_path = Path(dump_path)
    if dump_path.is_dir():
        raise click.ClickException(f"Backup path is a directory: {dump_path}")
    if not dump_path.is_file():
        raise click.ClickException(f"Backup file not found: {dump_path}")

    # Use metadata format when available, falling back to content inspection
    meta = read_metadata(dump_path)
    fmt = meta.get("format")

    # If metadata format is missing or invalid, try content inspection
    if not fmt or fmt not in ("dump", "sql", "sql.gz", "zip"):
        detected = detect_backup_format_by_content(dump_path)
        if detected:
            fmt = detected
        else:
            # Last resort: try file extension
            fmt = _dump_suffix(dump_path).lstrip(".")
            if fmt not in ("dump", "sql", "sql.gz", "zip"):
                raise click.ClickException(
                    f"Could not determine backup format from file: {dump_path}"
                )

    if fmt == "zip":
        try:
            with zipfile.ZipFile(dump_path, "r") as zf:
                entry = zf.getinfo("dump.sql")
        except zipfile.BadZipFile as exc:
            raise click.ClickException(
                f"Backup file is not a valid zip archive: {dump_path}"
            ) from exc
        except OSError as exc:
            raise click.ClickException(
                f"Could not read backup archive '{dump_path}': {exc}"
            ) from exc
        except KeyError as exc:
            raise click.ClickException(
                f"Backup zip does not contain dump.sql: {dump_path}"
            ) from exc
        if entry.is_dir() or stat.S_ISDIR(entry.external_attr >> 16):
            raise click.ClickException(
                f"Backup zip's dump.sql is a directory, not a file: " f"{dump_path}"
            )
    return fmt


def restore_dump(base, dump_path, target_db, *, dry_run=False, ctx=None, fmt=None):
    """Restore *dump_path* into an existing *target_db*.

    *fmt* is the format already resolved by ``backup_format`` — callers
    that preflight the backup pass it through; direct calls detect it
    here (validation is retained either way).
    """
    if fmt is None:
        fmt = backup_format(dump_path)

    if dry_run:
        echo.info(
            f"Would restore database '{target_db}' from {dump_path} "
            f"(format: {fmt})",
            err=True,
        )
        return

    echo.info(
        f"Restoring database '{target_db}' from {dump_path} (format: {fmt})",
        err=True,
    )

    # The dump is streamed through stdin, so the host path is never passed
    # to the runtime environment (e.g. a container that cannot see it).
    # psql runs with ON_ERROR_STOP so a broken script aborts the import
    # instead of leaving a half-restored database; pg_restore gets the
    # equivalent --exit-on-error.
    started = time.monotonic()
    if fmt == "zip":
        # For .zip backups the filestore install follows the dump restore,
        # so _restore_zip reports the dump step itself.
        _restore_zip(ctx, base, dump_path, target_db, started=started)
        return
    if fmt == "dump":
        _run_db_tool(
            ctx,
            base,
            [
                "pg_restore",
                "--verbose",
                "--no-owner",
                "--exit-on-error",
                "--no-password",
                "--dbname",
                target_db,
            ],
            "pg_restore failed",
            stdin_path=dump_path,
        )
    elif fmt in ("sql", "sql.gz"):
        _restore_sql(ctx, base, dump_path, target_db, gunzip=fmt == "sql.gz")
    else:
        raise click.ClickException(f"Unsupported backup format: {fmt}")

    _report_dump_restored(started, dump_path)


def neutralize_with_sql(base, db_name, ctx=None):
    """Run the SQL fallback neutralization script.

    A same-named ``000_osh_default.sql`` in the user or project layer
    replaces the bundled fallback.
    """
    fallback = next(
        script
        for script in resolve_sql_scripts(base, "neutralize")
        if script.name == FALLBACK_SCRIPT
    )
    run_psql_script(base, db_name, fallback.resource, ctx=ctx)


def resolve_neutralize_scripts(base, *, only=(), skip=()):
    """Return the selected neutralize scripts, without the fallback.

    The fallback (``000_osh_default.sql``) is not a post-neutralize hook:
    ``neutralize_with_sql`` runs it directly when the restore needs the
    SQL path, so it is dropped from every layer here. An unknown
    *only*/*skip* name raises a usage error.
    """
    scripts = [
        script
        for script in resolve_sql_scripts(base, "neutralize")
        if script.name != FALLBACK_SCRIPT
    ]
    return filter_sql_scripts(scripts, only=only, skip=skip)


def run_project_neutralize_scripts(base, db_name, scripts, *, dry_run=False, ctx=None):
    """Run the resolved neutralize *scripts* against *db_name* in order."""
    run_sql_scripts(base, "neutralize", db_name, scripts, dry_run=dry_run, ctx=ctx)


def _restore_sql(ctx, base, dump_path, target_db, *, gunzip=False):
    """Stream a SQL dump through ``psql`` with fail-fast flags."""
    _run_db_tool(
        ctx,
        base,
        ["psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-d", target_db],
        "psql failed",
        stdin_path=dump_path,
        gunzip=gunzip,
    )


def _run_db_tool(ctx, base, argv, error_msg, *, stdin_path, gunzip=False):
    """Run a database CLI tool inside the active runtime environment.

    *stdin_path* is opened on the host and streamed as the command's
    stdin, so no host path ever reaches the runtime environment.
    *gunzip* decompresses the file on the host in Python first — the
    runtime only ever sees plain SQL, and no ``gunzip`` binary is needed.
    """
    stdin_path = Path(stdin_path)
    stream = _decompressed_stream(stdin_path) if gunzip else stdin_path.open("rb")
    with stream as stdin:
        # The stream holds decompressed bytes under gunzip — the
        # archive's on-disk size would misreport the total.
        total = os.fstat(stdin.fileno()).st_size if gunzip else None
        with stdin_progress(
            stdin, stdin_path, f"Restoring {stdin_path.name}", total=total
        ):
            returncode, _, stderr = run_in_runtime(ctx, base, argv, stdin=stdin)
    if returncode is None:
        raise click.ClickException(f"{error_msg}: command not found")
    if returncode != 0:
        raise click.ClickException(f"{error_msg}: {stderr}")


@contextlib.contextmanager
def _decompressed_stream(path):
    """Yield a binary stream of the gunzipped *path* contents.

    The archive is decompressed on the host into a temporary file before
    it is streamed to the runtime, so a corrupt or truncated ``.sql.gz``
    fails loudly here instead of feeding psql garbage through a pipe.
    """
    with tempfile.TemporaryFile() as tmp:
        try:
            with gzip.open(path, "rb") as src:
                shutil.copyfileobj(src, tmp)
        except (OSError, EOFError, zlib.error) as exc:
            raise click.ClickException(
                f"Could not decompress backup '{path}': {exc}"
            ) from exc
        tmp.seek(0)
        yield tmp


def promote_restore(
    base,
    target,
    staging,
    recovery,
    *,
    ctx=None,
    allow_linked_filestore=False,
    approved_filestore_links=(),
    keep_filestore=False,
):
    """Swap the restored *staging* database into place as *target*.

    The old target is renamed to *recovery* (never dropped) inside the
    same transaction that renames *staging* to *target*, so a failed
    promotion leaves the live database untouched. Filestore directories
    rotate first — old target's to *recovery*'s, staging's to the
    target's — using moves that never overwrite or delete. When
    *keep_filestore* is true, only the databases are renamed; the cutover
    lock is still held.

    The target must be idle: stop Odoo and any other client connections
    before promoting — an open session blocks ``ALTER DATABASE ...
    RENAME``. On a filestore-rotation or explicit SQL error (psql exit 3)
    the transaction has rolled back, so the known moves are reversed; on
    a connection/transport error the outcome is unknown and nothing is
    rolled back. *recovery* is kept for manual inspection or restore.

    If the command is interrupted mid-promotion, locate the leftovers
    before retrying: databases named ``osh-restore-*`` and
    ``osh-recovery-*`` (``psql -l`` or ``osh db list``) and the matching
    ``filestore/<name>`` directories under the Odoo data dir — the names
    are logged on stderr before the filestore moves start.
    """
    # The maintenance connection is chosen before any filestore moves so
    # an unavailable probe fails while nothing has been touched. It must
    # differ from every database being renamed — an open session on one
    # of them would block the ALTER.
    maintenance = _maintenance_db(base, ctx=ctx, exclude=(target, staging, recovery))
    if maintenance is None:
        raise click.ClickException(
            "Could not find a maintenance database ('postgres' or "
            "'template1') to promote the restored database."
        )

    filestore = filestore_path(base, target)
    target_path = PurePosixPath(filestore) if filestore is not None else None
    with _promotion_lock(ctx, base, target_path):
        if target_path is not None and not keep_filestore:
            _check_linked_filestores(
                ctx,
                base,
                target_path,
                target_path.with_name(staging),
                allow_linked_filestore=allow_linked_filestore,
                approved_filestore_links=approved_filestore_links,
            )
        _promote_locked(
            ctx,
            base,
            maintenance,
            target,
            staging,
            recovery,
            None if keep_filestore else target_path,
        )


@contextlib.contextmanager
def _promotion_lock(ctx, base, target_path):
    """Hold a runtime-local cutover lock while the database and files move."""
    if target_path is None:
        yield
        return
    lock = str(target_path.parent.parent / ".osh-restore-locks" / target_path.name)
    status, _, stderr = db.run_in_runtime(
        ctx,
        base,
        [
            "sh",
            "-c",
            'mkdir -p -- "${1%/*}" || exit 12; '
            'if mkdir -- "$1"; then exit 0; fi; '
            'if [ -e "$1" ] || [ -L "$1" ]; then exit 11; fi; exit 12',
            "sh",
            lock,
        ],
    )
    if status == 11:
        raise click.ClickException(
            f"Restore target '{target_path.name}' is locked at '{lock}'. "
            "Wait for the other restore, or inspect the database and filestore "
            "before removing a lock left by an interrupted cutover."
        )
    if status != 0:
        raise click.ClickException(
            f"Could not lock restore target at '{lock}': {stderr}"
        )
    echo.info(f"Restore cutover lock: {lock}", err=True)
    try:
        yield
    except _PromotionNeedsInspection:
        raise
    except click.ClickException:
        _release_promotion_lock(ctx, base, lock)
        raise
    else:
        _release_promotion_lock(ctx, base, lock)


def _release_promotion_lock(ctx, base, lock):
    """Release a known-safe cutover without masking the original result."""
    try:
        status, _, stderr = db.run_in_runtime(ctx, base, ["rmdir", "--", lock])
    except click.ClickException as exc:
        status, stderr = None, exc.message
    if status != 0:
        echo.warning(
            f"Could not release restore cutover lock '{lock}': {stderr}",
            err=True,
        )


def linked_restore_filestores(base, target, *, ctx=None):
    """Return incoming filestore link names before restore."""
    path = filestore_path(base, target)
    return db.find_filestore_links(ctx, base, path) if path is not None else ()


def linked_filestore_refusal(target, links):
    names = ", ".join(map(repr, links))
    return (
        f"Cannot replace '{target}': linked filestores: {names}. "
        "Use --allow-linked-filestore to let them use the restored files, "
        "restore to a different database, or make the linked copies independent."
    )


def linked_filestore_warning(target, links):
    names = ", ".join(map(repr, links))
    return (
        f"Linked filestores for '{target}': {names}. "
        "They will use the restored filestore; attachments absent from the backup "
        "may no longer be available to the linked databases."
    )


def _check_linked_filestores(
    ctx,
    base,
    target,
    replacement,
    *,
    allow_linked_filestore,
    approved_filestore_links,
):
    """Require approval and a replacement directory for incoming links."""
    links = db.find_filestore_links(ctx, base, target)
    if not links:
        return
    if not allow_linked_filestore and not set(links).issubset(approved_filestore_links):
        raise click.ClickException(linked_filestore_refusal(target.name, links))
    status, _, stderr = db.run_in_runtime(
        ctx,
        base,
        ["sh", "-c", '[ -d "$1" ] && [ ! -L "$1" ]', "sh", str(replacement)],
    )
    if status == 1:
        names = ", ".join(map(repr, links))
        raise click.ClickException(
            f"Cannot promote '{target.name}': linked filestores: {names}, "
            "but staging has no replacement filestore directory."
        )
    if status != 0:
        raise click.ClickException(
            f"Could not inspect replacement filestore '{replacement}': {stderr}"
        )
    if allow_linked_filestore:
        echo.warning(linked_filestore_warning(target.name, links), err=True)


class _PromotionNeedsInspection(click.ClickException):
    """The lock must be kept until the database and files are reconciled."""


def _promote_locked(ctx, base, maintenance, target, staging, recovery, target_path):
    """Rotate files and rename databases while nothing else can promote."""
    echo.info(
        f"Promoting '{staging}' to '{target}' — the previous database is "
        f"kept as '{recovery}'. If this is interrupted, inspect these "
        "database and filestore names before retrying.",
        err=True,
    )
    moved = _rotate_filestore_moves(ctx, base, target_path, staging, recovery)
    try:
        returncode, _, stderr = run_in_runtime(
            ctx,
            base,
            [
                "psql",
                "-X",
                "-w",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                maintenance,
                "-v",
                f"target={target}",
                "-v",
                f"recovery={recovery}",
                "-v",
                f"staging={staging}",
            ],
            input=PROMOTE_SQL,
        )
    except click.ClickException as exc:
        # Transport-level failure: the transaction's outcome is unknown —
        # do not guess or roll back filestores for a possibly committed
        # rename.
        returncode, detail = None, exc.message
    else:
        detail = (stderr or "").strip() or f"psql exited {returncode}"
    if returncode == 0:
        echo.success(
            f"Promoted '{staging}' to '{target}'; the previous database "
            f"is preserved as '{recovery}'.",
            err=True,
        )
        return
    if returncode == 3:
        # Explicit SQL error with ON_ERROR_STOP: the transaction rolled
        # back, so the databases are untouched — put filestores back.
        if not _restore_filestore_moves(ctx, base, moved):
            raise _PromotionNeedsInspection(
                f"Could not promote '{staging}' to '{target}': {detail}. "
                "Filestore rollback was incomplete; inspect recovery "
                f"'{recovery}' before clearing the cutover lock."
            )
        raise click.ClickException(
            f"Could not promote '{staging}' to '{target}': {detail}"
        )
    raise _PromotionNeedsInspection(
        f"Could not promote '{staging}' to '{target}' (recovery database "
        f"name: '{recovery}'): {detail}. The rename transaction's "
        "outcome is unknown — check which of the databases exist and "
        "inspect the filestore directories before retrying."
    )


def _rotate_filestore_moves(ctx, base, target_path, staging, recovery):
    """Move known filestores into their promoted positions.

    The old target's filestore goes to *recovery* first, then the
    staging filestore takes the target's place. *recovery* and the
    staging filestore paths are uuid-derived so their destinations
    cannot pre-exist. Returns the ``(src, dst)`` pairs that moved; a
    failure reverses the moves already done — nothing is deleted.
    """
    if target_path is None:
        return []
    staging_path = target_path.with_name(staging)
    recovery_path = target_path.with_name(recovery)
    moved = []
    try:
        for src, dst in (
            (target_path, recovery_path),
            (staging_path, target_path),
        ):
            if move_filestore(ctx, base, src, dst):
                moved.append((src, dst))
    except click.ClickException as exc:
        _restore_filestore_moves(ctx, base, moved)
        raise _PromotionNeedsInspection(
            f"Filestore rotation for '{target_path.name}' failed: "
            f"{exc.message} Inspect '{target_path.name}', '{staging}', "
            f"and '{recovery}' before clearing the cutover lock."
        ) from exc
    return moved


def _restore_filestore_moves(ctx, base, moved):
    """Reverse recorded filestore moves, last-in-first-out."""
    complete = True
    for src, dst in reversed(moved):
        try:
            restored = move_filestore(ctx, base, dst, src)
        except click.ClickException as exc:
            complete = False
            echo.warning(
                f"Could not restore filestore '{dst}' to '{src}': {exc.message}",
                err=True,
            )
            continue
        if not restored:
            complete = False
            echo.warning(
                f"Could not restore filestore '{dst}' to '{src}': "
                "the moved directory is missing.",
                err=True,
            )
    return complete


def _dump_suffix(path):
    """Return the normalized dump extension (e.g. .sql.gz, .zip, .dump)."""
    name = path.name
    if name.endswith(".sql.gz"):
        return ".sql.gz"
    return path.suffix


def _report_dump_restored(started, dump_path):
    """Report the elapsed time and size of the restored dump."""
    elapsed = time.monotonic() - started
    echo.success(
        f"Dump restored in {human_duration(elapsed)} "
        f"(dump size: {human_size(dump_path.stat().st_size)})",
        err=True,
    )


def _restore_zip(ctx, base, dump_path, target_db, *, started):
    """Restore an Odoo backup zip (dump.sql + filestore/).

    The filestore is installed only after ``dump.sql`` restores
    successfully — a failing ``psql`` never reaches it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with zipfile.ZipFile(dump_path, "r") as zf:
            zf.extractall(tmp_path)

        dump_sql = tmp_path / "dump.sql"
        if not dump_sql.exists():
            raise click.ClickException("Backup zip does not contain dump.sql")

        _restore_sql(ctx, base, dump_sql, target_db)
        _report_dump_restored(started, dump_path)

        filestore_src = tmp_path / "filestore"
        if filestore_src.exists():
            install_filestore(ctx, base, filestore_src, target_db)

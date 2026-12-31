"""`osh db restore` command provided by the osh_backup plugin."""

import traceback
import uuid

import click

from ... import cli_utils, echo
from ...cli_utils import confirm_or_force, emit_json
from ...commands.helpers import check_run_diagnostics
from ...commands.odoo_cmd import odoo
from ...common import find_project_root
from ...db import (
    create_db,
    database_exists,
    filestore_path,
    get_database_version,
    require_database_status,
    resolve_db_name,
    resolve_runtime,
    sanitize_db_name,
    set_last_db,
)
from ...handlers import CommandHandler
from ...utils.odoo_layout import find_odoo_executable
from ...utils.version import get_version_tuple
from . import restore_ops, staging
from .cache import list_cache
from .remotes import newest_cache_for_remote, newest_cache_for_source

DATABASE_ONLY_FILESTORE_WARNING = (
    "The restored database will use the existing filestore and links "
    "as-is. Some attachments may be unavailable; the recovery database "
    "will not get a separate filestore."
)


# `osh db restore` handler — extensions subclass DbRestore and override
# step methods, calling super(). Command state is on ``self``: ``ctx``,
# the parsed params plus ``base``, ``runtime``, ``dump_path`` and
# ``db_name`` as ``run()`` fills them in.
class DbRestore(CommandHandler):
    """Restore a backup file into the current branch's database.

    DUMP is the path to a backup file — the path `osh db backup` printed
    or one listed under Path by `osh db backups`. For compatibility the
    legacy cache selectors still work with a deprecation warning: no
    argument, `cache:<filename>`, a cached basename, a remote name
    (see `osh db remote`), or a backup source URL.

    When the target database already exists, the backup is first restored
    into a staging database (``osh-restore-<id>``) and then promoted: the
    live database is renamed to ``osh-recovery-<id>`` — never dropped —
    inside the same transaction that installs the staging database under
    the target name. Stop Odoo and other client connections to the target
    before promoting; an open session blocks the rename. If the restore
    into staging fails or is interrupted, osh tries to remove the staging
    database and filestore that run created — pass ``--keep-staging``
    to preserve them for inspection instead. If promotion is interrupted,
    the staging/recovery names are logged — inspect those databases and
    filestore directories before retrying. Abandoned staging left behind
    by ``--keep-staging`` or an interrupted run is removed interactively
    with ``osh db restore-cleanup``.

    PostgreSQL credentials are read from ``.osh/odoo.conf`` (or ``.odoorc``)
    for every spawned tool, so no process environment changes are needed.

    The restore tool is chosen based on the backup format:

    \b
      .dump   -> pg_restore
      .sql    -> psql
      .sql.gz -> psql (decompressed on the host first)
      .zip    -> unzip + psql + filestore copy

    Backup contents are streamed to the tool's standard input, so host file
    paths never reach the runtime environment — this works the same on the
    host and inside a Docker container.

    For `.zip` backups, the filestore directory is copied into the configured
    Odoo `data_dir` under `filestore/<dbname>/`. If `data_dir` cannot be
    determined, `osh db restore` warns and continues without the filestore.
    When replacing an existing database with a `.zip` backup, the old
    filestore moves to the recovery name's directory — it is archived, not
    shared with the replacement. `.dump`, `.sql` and `.sql.gz` backups carry
    no filestore: the restored database keeps using the existing filestore
    and its links as-is, and a warning before confirmation notes that
    attachment references may not match and the recovery database gets no
    separate filestore.

    When other filestores link to a `.zip` restore's target, interactive
    restores ask before importing. Non-interactive restores require
    --allow-linked-filestore. ZIP cutover requires a replacement filestore
    directory. The links will use the restored files, and attachments
    absent from the backup may be unavailable. Stop Odoo for the linked
    databases as well as the target before cutover.

    After the dump is restored, the database is neutralized. Odoo 16.0+ uses
    `odoo-bin neutralize -d <db>`; older versions get the bundled SQL
    fallback script instead.

    Once the restore (and neutralization) completes, plugins extending the
    ``db.restore`` handler through ``post_restore()`` run — e.g. to record
    module fingerprints in the restored database. Failures are reported as
    warnings; they cannot fail an already-completed restore.

    Neutralization hooks:

    `.sql` scripts run after the built-in neutralization step, resolved in
    sorted order from layered sources — bundled defaults, user scripts in
    `~/.config/osh/neutralize/`, then project scripts in `.osh/neutralize/`.
    A same-named script in a later layer overrides, so drop a file in
    `~/.config/osh/neutralize/` to maintain defaults centrally or in
    `.osh/neutralize/` for project-specific hooks. Use numeric prefixes to
    control the order (e.g. `100_anonymize_partners.sql`).

    Examples:

    \b
      osh db restore ./prod.zip
      osh db restore ./prod.zip --db prod_restore
      osh db restore ./prod.sql.gz --force
      osh db restore ./prod.zip --dry-run
    """

    _cli_name = "db.restore"

    dump = None
    force = False
    allow_linked_filestore = False
    approved_filestore_links = ()
    no_neutralize = False
    keep_staging = False
    _staging_created = False
    _staging_target = None
    scripts = ()
    skips = ()
    neutralize_scripts = ()
    target_db = None
    dry_run = False
    target_exists = False
    backup_fmt = None

    @click.argument("dump", required=False)
    @click.option(
        "--force",
        is_flag=True,
        help="Overwrite an existing target database without asking.",
    )
    @click.option(
        "--allow-linked-filestore",
        is_flag=True,
        help="Let linked filestores use restored ZIP attachments. Requires a replacement filestore when links exist.",
    )
    @click.option(
        "--no-neutralize",
        is_flag=True,
        help="Skip neutralizing the database after restoring.",
    )
    @click.option(
        "--keep-staging",
        is_flag=True,
        help="Keep a failed staging database and filestore for inspection.",
    )
    @click.option(
        "--script",
        "scripts",
        multiple=True,
        help="Run only the named neutralize scripts (repeatable).",
    )
    @click.option(
        "--skip",
        "skips",
        multiple=True,
        help="Drop the named neutralize scripts from the run (repeatable).",
    )
    @click.option(
        "-d",
        "--db",
        "target_db",
        default=None,
        help="Target database name to restore into (defaults to the "
        "branch database).",
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        help="Print the steps that would be executed without running them.",
    )
    def run(self):
        self.base = find_project_root()
        self.dump_path = self.resolve_dump_path()
        self.db_name = self.resolve_target_db()
        self.runtime = resolve_runtime(self.base)
        # Validate the backup before any database is touched — an
        # unreadable or incomplete archive must fail while nothing exists.
        self.backup_fmt = restore_ops.backup_format(self.dump_path)
        if self.base is not None:
            check_run_diagnostics(self.base, self.runtime, self.ctx)
        if not self.no_neutralize:
            # Validate --script/--skip before the target database is touched.
            self.neutralize_scripts = restore_ops.resolve_neutralize_scripts(
                self.base, only=self.scripts, skip=self.skips
            )
        self.target_exists = self.prepare_target()
        if not self.dry_run and self.target_exists:
            self._restore_with_promotion()
        else:
            self._restore_and_neutralize()
        if self.dry_run:
            return
        self.run_post_restore()
        set_last_db(self.base, self.db_name)
        self.report()

    def resolve_dump_path(self):
        """Resolve the DUMP argument to a local backup file path.

        Outside a project (*base* ``None``) there is no backup cache and
        no remotes — only plain file paths resolve.
        """
        if self.base is None:
            return restore_ops.resolve_backup_path(self.base, self.dump)
        cached = newest_cache_for_remote(
            self.base, self.dump
        ) or newest_cache_for_source(self.base, self.dump)
        if cached is not None:
            return restore_ops.warn_legacy_backup_selector(cached)
        return restore_ops.resolve_backup_path(self.base, self.dump)

    def resolve_target_db(self):
        """Return the database name to restore into.

        ``--db`` wins; inside a project the branch's resolved database is
        next; outside a project the sanitized dump file stem is used —
        ``osh db restore foo.dump`` restores into ``foo``.
        """
        if self.target_db:
            db_name = sanitize_db_name(self.target_db)
        elif self.base is not None:
            db_name = resolve_db_name(self.base, verbose=False)
        elif self.dump_path is not None:
            db_name = sanitize_db_name(self.dump_path.stem)
        else:
            db_name = None
        if not db_name:
            raise click.ClickException("Could not resolve a target database name.")
        if len(db_name.encode("utf-8")) > 63:
            raise click.ClickException(
                f"Database name '{db_name}' exceeds PostgreSQL's 63-byte limit."
            )
        return db_name

    def prepare_target(self):
        """Check the target's existence; confirm replacement when needed.

        Returns True when *db_name* already exists — a real run then
        restores into a staging database and promotes it, never dropping
        or overwriting the live database in place. In dry-run mode the
        probe is side-effect free: it returns the tri-state catalog
        answer (None when unreachable) and previews the staging swap
        instead of asking for confirmation.
        """
        if self.dry_run:
            exists = database_exists(
                self.base, self.db_name, ctx=self.ctx, dry_run=True
            )
            if exists is True:
                step = "restore and neutralize" if not self.no_neutralize else "restore"
                echo.info(
                    f"Would {step} in a staging database, then retain "
                    f"'{self.db_name}' under an osh-recovery-* name.",
                    err=True,
                )
                if self.backup_fmt != "zip":
                    echo.info(
                        "Would keep the existing filestore in place. "
                        f"{DATABASE_ONLY_FILESTORE_WARNING}",
                        err=True,
                    )
            elif exists is None:
                echo.info(
                    f"Could not determine whether database '{self.db_name}' "
                    "exists — a real run requires a reachable PostgreSQL",
                    err=True,
                )
            return exists
        exists = require_database_status(self.base, self.db_name, ctx=self.ctx)
        if not exists:
            if self.backup_fmt == "zip":
                links = restore_ops.linked_restore_filestores(
                    self.base, self.db_name, ctx=self.ctx
                )
                if links:
                    names = ", ".join(map(repr, links))
                    raise click.ClickException(
                        f"Cannot restore '{self.db_name}': the database is absent, "
                        f"but its filestore is linked by {names}. Restore to "
                        "a different database or make the linked copies independent."
                    )
            return False
        prompt = (
            f"Replace existing database '{self.db_name}' with backup "
            f"'{self.dump_path}'?"
        )
        if self.backup_fmt != "zip":
            echo.warning(DATABASE_ONLY_FILESTORE_WARNING, err=True)
        elif not self.allow_linked_filestore:
            links = restore_ops.linked_restore_filestores(
                self.base, self.db_name, ctx=self.ctx
            )
            if links:
                if cli_utils.no_input() or not cli_utils.stdin_is_tty():
                    raise click.ClickException(
                        restore_ops.linked_filestore_refusal(self.db_name, links)
                    )
                click.confirm(
                    f"{restore_ops.linked_filestore_warning(self.db_name, links)}"
                    f"\n{prompt}",
                    default=False,
                    abort=True,
                )
                self.approved_filestore_links = links
                return True
        confirm_or_force(
            prompt,
            force=self.force,
            non_interactive_error=(
                f"Database '{self.db_name}' already exists. "
                "Use --force to overwrite."
            ),
        )
        return True

    def restore_dump(self):
        """Create the target database and stream the dump into it."""
        if not self.dry_run:
            create_db(self.base, self.db_name, ctx=self.ctx)
            self._staging_created = True
            if self._staging_target is not None:
                staging.comment_staging(
                    self.ctx, self.base, self.db_name, self._staging_target
                )
        elif self.target_exists is False:
            # Only a confirmed-absent target is "would create" — an
            # unreachable probe must not preview a certainty.
            echo.info(f"Would create database '{self.db_name}'", err=True)
        restore_ops.restore_dump(
            self.base,
            self.dump_path,
            self.db_name,
            dry_run=self.dry_run,
            ctx=self.ctx,
            fmt=self.backup_fmt,
        )

    def _restore_and_neutralize(self):
        """Restore the dump, then neutralize unless ``--no-neutralize``."""
        self.restore_dump()
        if not self.no_neutralize:
            self.neutralize()

    def _restore_with_promotion(self):
        """Restore into staging, then promote it over the existing target.

        The live database is never dropped or written in place: the dump
        and neutralization run against a fresh ``osh-restore-<id>``
        database, and only after both succeed does the promotion rename
        it into place — the old database becomes ``osh-recovery-<id>``.
        A staging failure leaves the target untouched; osh tries to
        remove the staging database and filestore that run created,
        unless ``--keep-staging`` preserves them for inspection. Once promotion
        starts, nothing is deleted automatically — an interrupted or
        uncertain promotion keeps every artifact and reports the names.
        """
        target = self.db_name
        staging_name = staging.generated_name(self.base, "restore", uuid.uuid4().hex)
        recovery = staging.generated_name(self.base, "recovery", uuid.uuid4().hex)
        path = filestore_path(self.base, staging_name)
        staging.require_unused_filestore(self.ctx, self.base, path)
        echo.info(
            f"Restoring '{target}' through staging database '{staging_name}'.",
            err=True,
        )
        self.db_name = staging_name
        self._staging_created = False
        self._staging_target = target
        try:
            self._restore_and_neutralize()
        except (Exception, KeyboardInterrupt):
            if self._staging_created:
                if self.keep_staging:
                    echo.warning(
                        f"Keeping staging database '{staging_name}' and its "
                        "filestore for inspection.",
                        err=True,
                    )
                else:
                    try:
                        staging.remove_staging(
                            self.ctx,
                            self.base,
                            staging_name,
                            path,
                            drop_database=True,
                        )
                    except (Exception, KeyboardInterrupt) as cleanup_error:
                        echo.warning(
                            f"Could not clean staging '{staging_name}': "
                            f"{cleanup_error}. Inspect it with "
                            "'osh db restore-cleanup'.",
                            err=True,
                        )
            raise
        finally:
            self.db_name = target
            self._staging_target = None
        try:
            restore_ops.promote_restore(
                self.base,
                target,
                staging_name,
                recovery,
                ctx=self.ctx,
                allow_linked_filestore=self.allow_linked_filestore,
                approved_filestore_links=self.approved_filestore_links,
                keep_filestore=self.backup_fmt != "zip",
            )
        except (Exception, KeyboardInterrupt):
            echo.warning(
                "Promotion did not finish cleanly. Inspect database and "
                f"filestore names '{target}', '{staging_name}', and "
                f"'{recovery}' before retrying.",
                err=True,
            )
            raise

    def neutralize(self):
        """Neutralize the restored database (Odoo command and/or SQL scripts).

        The neutralization method is chosen from the *database* version, not
        the *local* Odoo version. This lets a user restore an older dump
        (e.g. 14.0) into a newer project (e.g. 19.0) without the built-in
        ``odoo-bin neutralize`` failing on missing tables/columns.
        """
        if self.dry_run:
            # Preview only: the target may not exist and ``odoo
            # neutralize`` would generate configs and could start the
            # runtime — describe the choice a real run would make
            # without invoking it or writing anything.
            if self.base is None:
                echo.info(
                    "Would neutralize with the bundled SQL scripts "
                    "(no local Odoo outside an Osh project)",
                    err=True,
                )
            else:
                echo.info(
                    "Would neutralize the restored database — "
                    "`odoo neutralize` when the database and local Odoo "
                    "versions match, otherwise the bundled SQL scripts",
                    err=True,
                )
            restore_ops.run_project_neutralize_scripts(
                self.base,
                self.db_name,
                self.neutralize_scripts,
                dry_run=True,
                ctx=self.ctx,
            )
            return

        db_version = get_database_version(self.base, self.db_name, ctx=self.ctx)
        exe = find_odoo_executable(self.base)
        local_version = get_version_tuple(exe) if exe else None

        use_odoo = (
            db_version is not None
            and db_version >= (16, 0)
            and local_version is not None
            and db_version == local_version
        )

        if use_odoo:
            self.odoo_neutralize(dry_run=False)
        else:
            if db_version is None:
                echo.warning(
                    f"Could not determine database version for '{self.db_name}'; "
                    "using SQL fallback neutralization."
                )
            elif local_version is not None and db_version != local_version:
                echo.warning(
                    f"Database is {db_version[0]}.{db_version[1]}, local Odoo is "
                    f"{local_version[0]}.{local_version[1]}; using SQL fallback "
                    "neutralization."
                )
            restore_ops.neutralize_with_sql(self.base, self.db_name, ctx=self.ctx)

        restore_ops.run_project_neutralize_scripts(
            self.base,
            self.db_name,
            self.neutralize_scripts,
            ctx=self.ctx,
        )

    def odoo_neutralize(self, *, dry_run):
        """Run ``odoo neutralize -d <db_name>`` through ``osh odoo``."""
        if self.base is None:
            raise click.ClickException(
                "'odoo neutralize' requires an Osh project — use the SQL "
                "neutralization path instead."
            )
        self.ctx.invoke(
            odoo,
            dry_run=dry_run,
            compose_file=None,
            no_db_filter=True,
            # ``osh odoo`` execs Odoo by default; neutralization must wait
            # for the command to finish so the restore can continue.
            wait_for_exit=True,
            extra_args=("neutralize", "-d", self.db_name),
        )

    def run_post_restore(self):
        """Run ``post_restore`` extensions; failures warn, never fail.

        The database is fully restored at this point, so a failing
        extension is reported as a warning instead of failing the command.
        Under ``--dry-run`` no database exists — extensions are skipped.
        """
        if self.dry_run:
            return
        try:
            self.post_restore()
        except Exception as exc:
            echo.warning(f"post-restore step failed: {type(exc).__name__}: {exc}")
            echo.internal(
                f"Traceback for post-restore step:\n{traceback.format_exc()}",
                err=True,
            )

    def post_restore(self):
        """Extension point — runs after the restore and neutralization.

        Plugins subclass ``DbRestore``, override this and call
        ``super()``; ``self.db_name`` is the restored database. Failures
        are reported as warnings and cannot fail the completed restore.
        """

    def report(self):
        """Print the restore success message."""
        if self.no_neutralize:
            echo.info(
                f"Restored database '{self.db_name}' from {self.dump_path} "
                "(neutralization skipped)",
                err=True,
            )
        else:
            echo.info(
                f"Restored and neutralized database '{self.db_name}' "
                f"from {self.dump_path}",
                err=True,
            )


class DbBackups(CommandHandler):
    """List cached backups in the project cache, newest first.

    The Path column shows the file to pass to `osh db restore PATH`.
    """

    _cli_name = "db.backups"

    limit = 20
    reverse = False

    @click.option(
        "--limit",
        default=20,
        show_default=True,
        help="Maximum number of backups to show.",
    )
    @click.option(
        "--reverse",
        is_flag=True,
        help="List oldest backups first.",
    )
    @click.option(
        "--json",
        "as_json",
        is_flag=True,
        help="Print the result as JSON for machine consumption.",
    )
    def run(self):
        base = find_project_root(required=True)
        if self.as_json:
            entries = list_cache(base, limit=self.limit, reverse=self.reverse)
            emit_json(
                {
                    "backups": [
                        {
                            "id": entry["id"],
                            "filename": entry["filename"],
                            "source": entry["source"],
                            "created_at": entry["created_at"],
                            "path": str(entry["path"]),
                        }
                        for entry in entries
                    ]
                }
            )
            return
        restore_ops.list_cached_backups(base, limit=self.limit, reverse=self.reverse)


class BackupRestore(DbRestore):
    """Deprecated alias of ``osh db restore``, kept for compatibility."""

    _cli_name = "backup.restore"
    _cli_hidden = True

    def run(self):
        echo.warning(
            "'osh backup restore' is deprecated — use 'osh db restore'.",
            err=True,
        )
        super().run()


class BackupList(DbBackups):
    """Deprecated alias of ``osh db backups``, kept for compatibility."""

    _cli_name = "backup.list"
    _cli_hidden = True

    def run(self):
        echo.warning(
            "'osh backup list' is deprecated — use 'osh db backups'.",
            err=True,
        )
        super().run()

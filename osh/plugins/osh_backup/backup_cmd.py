"""`osh db backup` command implementation."""

import tempfile
from pathlib import Path

import click

from ... import echo
from ...backup_sources import SourceError
from ...common import find_project_root
from ...db import resolve_db_name
from ...handlers import CommandHandler
from .cache import _metadata_path, get_cache_dir, write_metadata
from .format_detect import detect_backup_format_by_content
from .registry import get_backup_source_help, list_backup_schemes, parse_source
from .remotes import resolve_remote_source


# `osh db backup` handler — extensions subclass DbGet and override step
# methods, calling super(). Command state is on ``self``: ``ctx``, the
# parsed params plus ``base``, ``parsed`` and ``output_path`` as ``run()``
# fills them in.
class DbGet(CommandHandler):
    """Download or dump a backup source to the project cache or current directory.

    With no SOURCE, the current branch's database is dumped (``db://``).

    The available source schemes are listed below; they are registered by
    plugins, including the built-in backup source plugins.

    HTTPS / HTTP backups (Odoo database manager):

    Use ``https://HOST?db=DATABASE&format=FORMAT`` to download a backup from a
    remote Odoo ``/web/database/backup`` endpoint. ``FORMAT`` can be one of:

    \b
      sql  - plain SQL dump (no filestore)
      dump - compressed PostgreSQL dump (no filestore)
      zip  - full backup including filestore

    Alternatively, pass ``--format`` to select the format and override the
    URL. If neither is set, an interactive download prompts with ``sql``
    as the default; dry runs and non-interactive downloads use ``sql``.
    Odoo web-client paths in the URL are ignored, so a URL copied from the
    browser (``/web``, ``/odoo`` in Odoo 18+, or ``/web/database/manager``)
    works unchanged.

    \b
      osh db backup https://my.odoo.com?db=prod&format=zip
      osh db backup https://my.odoo.com?db=prod&format=sql
      osh db backup https://my.odoo.com?db=prod

    The downloaded backup is not neutralized. Neutralize after restoring with
    ``osh db restore`` (which neutralizes by default), or on a running database
    with ``osh odoo neutralize -d DB``.

    Odoo.sh quick start:

    1. Add your SSH key in the odoo.sh project profile.
    2. Copy the domain from the SSH tab of your branch.
    3. Download the latest daily SQL dump:

       osh db backup odoosh://PROJECT-BRANCH-BUILD

    The build id is the numeric suffix of the odoo.sh domain; `.dev.odoo.com`
    is optional. Add `--filestore` to also download the filestore over SSH and
    produce a full `.zip` backup that `osh db restore` can restore directly.

    Generic SSH (VPS / disabled dbmanager):

    If the Odoo web database manager is disabled but you have SSH access, copy
    an existing backup file from the server:

    \b
      osh db backup ssh://user@vps.example.com/var/backups/odoo.sql.gz
      osh db backup ssh://user@vps.example.com:2222/~/backups/odoo.sql.gz

    See docs/odoo-sh-backup-howto.md for the complete guide.

    Examples:

    \b
      osh db backup db://prod_db
      osh db backup https://my.odoo.com?db=prod&format=zip
      osh db backup https://my.odoo.com?db=prod /path/to/backups/
      osh db backup https://my.odoo.com?db=prod /path/to/prod.zip
      osh db backup odoosh://my-project-master-123456
      osh db backup odoosh://my-project-master-123456 --filestore
      osh db backup odoosh://my-project-master-123456.dev.odoo.com
      osh db backup odoosh://123456@my-project-master-123456.dev.odoo.com
      osh db backup ssh://user@vps.example.com/var/backups/odoo.sql.gz
    """

    _cli_name = "db.backup"

    source = None
    output = None
    output_format = "dump"
    master_password = None
    ssh_key = None
    filestore = False
    dry_run = False
    _backup_destination = None

    @classmethod
    def format_cli_help(cls, formatter):
        """Append the registered backup source schemes to ``--help``."""
        schemes = list_backup_schemes()
        if not schemes:
            return
        records = [(f"{scheme}://", desc) for scheme, desc in sorted(schemes.items())]
        with formatter.section("Supported source schemes"):
            formatter.write_dl(records)

    @click.option(
        "--help-scheme",
        metavar="SCHEME",
        is_eager=True,
        expose_value=False,
        callback=lambda ctx, param, value: _print_scheme_help(ctx, param, value),
        help="Show detailed help for a backup source scheme and exit.",
    )
    @click.argument("source", required=False)
    @click.argument("output", required=False, type=click.Path())
    @click.option(
        "--format",
        "output_format",
        type=click.Choice(["dump", "sql", "zip"], case_sensitive=False),
        default="dump",
        help="Output format for db:// (default: dump) and HTTP(S) sources.",
    )
    @click.option(
        "--master-password",
        help="Master password for https:// sources.",
    )
    @click.option(
        "--ssh-key",
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
        help="SSH private key for odoosh:// and ssh:// sources.",
    )
    @click.option(
        "--filestore",
        is_flag=True,
        help="For odoosh:// sources, also download the filestore and "
        "produce a .zip backup.",
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        help="Print the commands that would be run without executing them.",
    )
    def run(self):
        self.base = find_project_root()
        self.source = resolve_remote_source(self.base, self.source)
        if self.source is None:
            if self.base is None:
                raise click.UsageError("SOURCE is required outside an Osh project.")
            self.source = f"db://{resolve_db_name(self.base)}"
        self.parsed = self.parse()
        self.output_path = self.resolve_output_path()
        if self.dry_run:
            self.fetch()
        else:
            self.save_backup()
        echo.info(str(self.output_path))

    def parse(self):
        """Parse the (remote-resolved) source URL into a source instance."""
        return parse_source(
            self.source,
            base=self.base,
            output_format=(
                self.output_format
                if self.ctx.get_parameter_source("output_format")
                != click.core.ParameterSource.DEFAULT
                else None
            ),
            master_password=self.master_password,
            ssh_key=self.ssh_key,
            include_filestore=self.filestore,
            prompt_for_format=not self.dry_run,
        )

    def resolve_output_path(self):
        """Return the destination: explicit OUTPUT, the cache dir, or cwd.

        Nothing is created here — directories and files appear only when
        a real fetch publishes its result.
        """
        if self.output:
            candidate = Path(self.output).expanduser().absolute()
            candidate = candidate.parent.resolve() / candidate.name
            if self.output.endswith(("/", "\\")) or candidate.is_dir():
                return candidate.resolve() / self.parsed.default_output_name()
            return candidate
        if self.base is not None:
            return get_cache_dir(self.base) / self.parsed.default_output_name()
        return Path.cwd() / self.parsed.default_output_name()

    def fetch(self):
        """Fetch the source to ``output_path``.

        Only a dry run announces the transfer — real fetches are staged
        and published by ``save_backup``.
        """
        if self.dry_run:
            echo.info(f"Would download {self.source} to {self.output_path}", err=True)
        self.parsed.fetch(self.output_path, dry_run=self.dry_run)

    def save_backup(self):
        """Stage the fetch to a temporary file and publish it atomically.

        The completed backup is hard-linked into place without replacing
        anything: an occupied destination — including one created by a
        racing writer after the preflight check — is an error, and a
        failed fetch removes only the temporary directory. When the
        cached copy's metadata records a different final name, both the
        backup and its sidecar are published; a sidecar failure keeps
        the published backup and reports where it landed.
        """
        output = self.output_path
        if output.exists() or output.is_symlink():
            raise click.ClickException(
                f"Backup destination already exists: {output}. "
                "Choose a different path."
            )
        output.parent.mkdir(parents=True, exist_ok=True)
        self._backup_destination = output.parent
        final_result = output
        try:
            with tempfile.TemporaryDirectory(
                prefix=".osh-backup-", dir=output.parent
            ) as tmp:
                self.output_path = Path(tmp) / output.name
                self.fetch()
                if self.base is not None and output.is_relative_to(
                    get_cache_dir(self.base)
                ):
                    self.output_path = self.record_metadata()
                staged = self.output_path
                final = output.with_name(staged.name)
                sidecar = _metadata_path(staged)
                has_sidecar = sidecar.is_file()
                final_sidecar = _metadata_path(final)
                if has_sidecar and (
                    final_sidecar.exists() or final_sidecar.is_symlink()
                ):
                    raise click.ClickException(
                        "Backup metadata already exists: "
                        f"{final_sidecar}. Choose a different path."
                    )
                _publish_backup_file(staged, final)
                final_result = final
                if has_sidecar:
                    try:
                        _publish_backup_file(sidecar, final_sidecar)
                    except click.ClickException as exc:
                        raise click.ClickException(
                            f"Backup saved to '{final}', but its "
                            f"metadata could not be published: {exc}"
                        ) from exc
        finally:
            self.output_path = final_result
            self._backup_destination = None

    def record_metadata(self):
        """Normalize the cached filename and write metadata; return the path."""
        path = self.output_path
        detected = detect_backup_format_by_content(path)
        original = self.parsed.original_format
        explicit = getattr(self.parsed, "format_was_explicit", False)
        requested = original if explicit else None
        if explicit and detected and detected != original:
            echo.info(
                f"Detected backup format '{detected}' (requested '{requested}')",
                err=True,
            )
        if detected:
            final_path = path.with_suffix(f".{detected}")
            if final_path != path:
                path.rename(final_path)
                path = final_path
        write_metadata(
            path,
            source=self.source,
            format=detected or original,
            requested_format=requested,
            published_path=(
                self._backup_destination / path.name
                if self._backup_destination is not None
                else None
            ),
        )
        return path


class BackupGet(DbGet):
    """Deprecated alias of ``osh db backup``, kept for compatibility."""

    _cli_name = "backup.get"
    _cli_hidden = True

    def run(self):
        echo.warning(
            "'osh backup get' is deprecated — use 'osh db backup'.",
            err=True,
        )
        super().run()


def _print_scheme_help(ctx, param, value):
    """Eager callback that prints detailed help for a source scheme and exits."""
    if not value or ctx.resilient_parsing:
        return
    try:
        text = get_backup_source_help(value)
    except SourceError as exc:
        raise click.ClickException(str(exc)) from exc
    if text:
        click.echo(text.strip())
    else:
        click.echo(f"No detailed help available for scheme '{value}'.")
    ctx.exit()


def _publish_backup_file(staged, destination):
    """Publish *staged* at *destination* without replacing anything.

    A hard link is atomic and fails with ``FileExistsError`` when the
    destination exists — including a dangling symlink or a file created
    after the preflight check — so a racing writer is never overwritten.
    Staging lives inside the destination directory, so both paths are on
    the same filesystem.
    """
    try:
        destination.hardlink_to(staged)
    except FileExistsError as exc:
        raise click.ClickException(
            f"Backup destination already exists: {destination}. "
            "Choose a different path."
        ) from exc
    except OSError as exc:
        raise click.ClickException(
            f"Could not publish backup file '{destination}': {exc}"
        ) from exc

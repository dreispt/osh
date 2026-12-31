"""Backup source for downloading a backup from a remote Odoo manager."""

import os
import sys
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import click

from .... import echo
from ....backup_sources import BackupSource, SourceError, now_stamp, safe_name
from ....cli_utils import require_input
from ....termui import choose


class HttpsSource(BackupSource):
    """Download a backup from a remote Odoo manager."""

    scheme = "https"
    description = (
        "Download a backup from an Odoo /web/database/backup endpoint over HTTPS."
    )

    def __init__(
        self,
        url,
        master_password=None,
        *,
        output_format=None,
        prompt_for_format=True,
    ):
        parsed = urlparse(url)
        self.scheme = parsed.scheme
        self.host = parsed.netloc
        self.original_url = url
        query = parse_qs(parsed.query)
        self.db_name = self._first_or_none(query.get("db"))
        if not self.db_name:
            raise SourceError("Database name is required. Use ?db=<name> in the URL.")
        format_value = output_format or self._first_or_none(query.get("format"))
        self.backup_format = format_value or (
            self._resolve_backup_format() if prompt_for_format else "sql"
        )
        self.original_format = self.backup_format
        self.format_was_explicit = format_value is not None
        self.master_password = master_password

        prefix = self._deployment_prefix(parsed.path)
        self.endpoint = f"{self.scheme}://{self.host}{prefix}/web/database/backup"

    @staticmethod
    def _deployment_prefix(path):
        """Return the URL path prefix before the Odoo web-client routes.

        URLs copied from the browser may point at the web client (``/web``,
        or ``/odoo`` since Odoo 18) or at the database manager
        (``/web/database/manager``). The last ``web``/``odoo`` path segment
        marks where Odoo's own routing starts; anything before it is a real
        deployment prefix (e.g. a reverse-proxy subpath) and is kept.
        """
        segments = [seg for seg in path.split("/") if seg]
        for idx in range(len(segments) - 1, -1, -1):
            if segments[idx] in ("web", "odoo"):
                segments = segments[:idx]
                break
        return "/" + "/".join(segments) if segments else ""

    @classmethod
    def canonical_source(cls, source):
        """Identify a remote Odoo by scheme, host and ``?db=`` name only."""
        parsed = urlparse(source)
        query = parse_qs(parsed.query)
        db_name = cls._first_or_none(query.get("db"))
        key = f"{parsed.scheme}://{parsed.netloc.lower()}"
        if db_name:
            key = f"{key}?db={db_name}"
        return key

    def _resolve_backup_format(self):
        """Prompt when neither the CLI nor the URL specifies a format."""
        if not sys.stdin.isatty():
            return "sql"
        return choose(
            "Backup format",
            [
                ("sql", "sql — plain SQL"),
                ("dump", "dump — compressed pg_dump"),
                ("zip", "zip — with filestore"),
            ],
            default="sql",
            err=True,
        )

    @classmethod
    def from_source(
        cls,
        source,
        base,
        *,
        master_password=None,
        output_format=None,
        prompt_for_format=True,
        **kwargs,
    ):
        """Create an ``HttpsSource`` from an ``https://...`` URL."""
        return cls(
            source,
            master_password=master_password,
            output_format=output_format,
            prompt_for_format=prompt_for_format,
        )

    def default_output_name(self):
        safe_host = safe_name(self.host)
        safe_db = safe_name(self.db_name)
        return f"{safe_host}_{safe_db}_{now_stamp()}.{self.backup_format}"

    def fetch(self, output, *, dry_run=False):
        if dry_run:
            echo.info(
                f"Would POST {self.endpoint} with backup_format={self.backup_format} to {output}",
                err=True,
            )
            return
        master_pwd = self._resolve_master_password()
        payload = urlencode(
            {
                "master_pwd": master_pwd,
                "name": self.db_name,
                "backup_format": self.backup_format,
            }
        ).encode("utf-8")
        req = Request(self.endpoint, data=payload, method="POST")
        req.add_header("User-Agent", "osh")
        echo.info(
            f"Requesting backup for '{self.db_name}' from {self.endpoint} ...",
            err=True,
        )
        try:
            with urlopen(req, timeout=300) as resp:
                self._download(resp, output)
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(
                f"Failed to download backup from {self.endpoint}: {exc}"
            ) from exc
        echo.info(f"Backup saved to {output}.", err=True)

    def _download(self, resp, output):
        total = resp.headers.get("Content-Length")
        try:
            total = int(total) if total is not None else None
        except ValueError:
            total = None

        def _first_chunk(chunk):
            head = chunk[:200].lower()
            if head.startswith(b"<!doctype") or b"<html" in head:
                page = chunk.decode("utf-8", errors="replace")
                raise SourceError(
                    "Remote Odoo returned an HTML page instead of a backup. "
                    "Check the URL, database name, and master password.\n\n"
                    f"{page}"
                )

        chunk_size = 64 * 1024
        downloaded = 0
        label = f"Downloading {self.db_name} backup"
        with output.open("wb") as f:
            if total:
                with click.progressbar(
                    length=total,
                    label=label,
                    fill_char="=",
                    empty_char=" ",
                    bar_template="%(label)s  [%(bar)s]  %(info)s",
                    file=sys.stderr,
                ) as bar:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        if downloaded == 0:
                            _first_chunk(chunk)
                        f.write(chunk)
                        downloaded += len(chunk)
                        bar.update(len(chunk))
            else:
                # When size is unknown, show a growing progress bar
                # Each "=" represents 10 MB, bar grows as download progresses
                CHUNK_SIZE_MB = 10  # Each marker represents 10 MB
                CHUNK_SIZE_BYTES = CHUNK_SIZE_MB * 1024 * 1024
                last_mb = -1
                click.echo(f"{label} ...", nl=False, err=True)
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    if downloaded == 0:
                        _first_chunk(chunk)
                    f.write(chunk)
                    downloaded += len(chunk)
                    mb = downloaded // (1024 * 1024)
                    if mb > last_mb:
                        last_mb = mb
                        # Calculate number of markers (each = 10 MB)
                        markers = downloaded // CHUNK_SIZE_BYTES
                        bar = "=" * markers + ">"
                        mb_count = downloaded / (1024 * 1024)
                        click.echo(
                            f"\r{label} [{bar}] {mb_count:.0f} MB",
                            nl=False,
                            err=True,
                        )
                click.echo("", err=True)

        if downloaded == 0:
            raise SourceError(
                "Remote server returned an empty response. No backup was downloaded."
            )

    def _resolve_master_password(self):
        if self.master_password:
            return self.master_password
        env_pwd = os.environ.get("ODOO_MASTER_PASSWORD")
        if env_pwd:
            return env_pwd
        require_input("the remote Odoo master password")
        return click.prompt("Remote Odoo master password", hide_input=True, err=True)


class HttpSource(HttpsSource):
    """Download a backup from a remote Odoo manager over plain HTTP."""

    scheme = "http"
    description = (
        "Download a backup from an Odoo /web/database/backup endpoint over HTTP."
    )
    help_text = (
        "Like https://, but unencrypted: the master password and the backup "
        "contents travel in cleartext. Prefer https:// whenever possible."
    )

"""Tests for the `osh db backup` command."""

import json
import subprocess
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from osh.backup_sources import BackupSource, SourceError
from osh.cli_utils import handler_command
from osh.plugins.osh_backup.backup_cmd import DbGet
from osh.plugins.osh_backup.sources.https import HttpsSource
from osh.plugins.osh_backup.sources.odoosh import OdooshSource
from osh.plugins.osh_backup.sources.ssh import SshSource

get = handler_command("get", DbGet)


def test_download_db_source_writes_to_cache(in_project, subprocess_run_capture):
    """Downloading a db:// source writes the dump and metadata into the cache."""
    # Use PostgreSQL custom format data so content detection works correctly
    subprocess_run_capture.stdout = b"PGDMP" + b"\x00" * 100

    runner = CliRunner()
    result = runner.invoke(get, ["db://sourcedb"])

    assert result.exit_code == 0
    cache_dir = in_project / ".osh" / "backups"
    files = list(cache_dir.iterdir())
    dump_files = [p for p in files if not p.name.endswith(".meta.json")]
    assert len(dump_files) == 1
    assert dump_files[0].read_bytes() == b"PGDMP" + b"\x00" * 100

    meta_path = Path(str(dump_files[0]) + ".meta.json")
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text())
    assert meta["source"] == "db://sourcedb"
    assert meta["format"] == "dump"  # Detected format (source of truth)
    assert "requested_format" not in meta  # No explicit request for db:// source


def test_download_db_source_zip_format(in_project, monkeypatch):
    """A project user can export a ZIP with SQL, attachments and Odoo metadata."""
    data_dir = in_project / "data"
    attachment = data_dir / "filestore" / "sourcedb" / "ab" / "attachment"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"attachment contents")
    (in_project / ".osh" / "odoo.conf").write_text(
        f"[options]\ndata_dir = {data_dir}\n"
    )
    dump = b"-- PostgreSQL database dump\n"
    release = {
        "version": "19.0",
        "version_info": [19, 0, 0, "final", 0, ""],
        "major_version": "19.0",
    }
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] == "pg_dump":
            assert "--no-owner" in argv
            kwargs["stdout"].write(dump)
            return subprocess.CompletedProcess(argv, 0)
        if argv[0] == "psql":
            sql = kwargs["input"]
            if "ir_module_module" in sql:
                return subprocess.CompletedProcess(argv, 0, "base|19.0.1.3\n")
            assert "server_version_num" in sql
            return subprocess.CompletedProcess(argv, 0, "180006\n")
        if argv[:2] == ["python", "-c"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(release))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    result = CliRunner().invoke(get, ["db://sourcedb", "--format", "zip"])

    assert result.exit_code == 0, result.output
    (archive,) = (in_project / ".osh" / "backups").glob("*.zip")
    with zipfile.ZipFile(archive) as zf:
        assert zf.read("dump.sql") == dump
        assert zf.read("filestore/ab/attachment") == b"attachment contents"
        assert json.loads(zf.read("manifest.json")) == {
            "odoo_dump": "1",
            "db_name": "sourcedb",
            **release,
            "pg_version": "18.6",
            "modules": {"base": "19.0.1.3"},
        }


def test_download_uses_cwd_outside_project(
    monkeypatch, tmp_path, subprocess_run_capture
):
    """Outside a project, `osh db backup` writes to the current directory."""
    subprocess_run_capture.stdout = b"dump"
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(get, ["db://sourcedb"])

    assert result.exit_code == 0
    dump_files = list(tmp_path.glob("*.dump"))
    assert len(dump_files) == 1
    assert dump_files[0].read_bytes() == b"dump"


def test_download_with_output_outside_project(
    monkeypatch, tmp_path, subprocess_run_capture
):
    """With --output, `osh db backup` works outside a project."""
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "sourcedb.dump"

    subprocess_run_capture.stdout = b"dump"

    runner = CliRunner()
    result = runner.invoke(get, ["db://sourcedb", str(output)])

    assert result.exit_code == 0
    assert output.exists()
    assert output.read_bytes() == b"dump"
    assert not Path(str(output) + ".meta.json").exists()


def test_download_https_posts_payload(in_project, monkeypatch):
    """The HTTPS source POSTs the expected payload and streams the response."""
    requests = []

    class FakeResponse:
        headers = {"Content-Length": "15"}

        def __init__(self):
            self._data = b"PK\x03\x04zip content"

        def read(self, size=-1):
            data, self._data = self._data, b""
            return data

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    def fake_urlopen(req, **kwargs):
        requests.append(req)
        return FakeResponse()

    monkeypatch.setattr("osh.plugins.osh_backup.sources.https.urlopen", fake_urlopen)

    runner = CliRunner()
    result = runner.invoke(
        get,
        [
            "https://demo.odoo.com?db=prod&format=zip",
            "--master-password",
            "secret",
        ],
    )

    assert result.exit_code == 0
    assert len(requests) == 1
    req = requests[0]
    assert req.full_url == "https://demo.odoo.com/web/database/backup"
    payload = req.data.decode()
    assert "master_pwd=secret" in payload
    assert "name=prod" in payload
    assert "backup_format=zip" in payload

    cache_dir = in_project / ".osh" / "backups"
    zip_file = next(cache_dir.glob("*.zip"))
    assert zip_file.read_bytes() == b"PK\x03\x04zip content"


@pytest.mark.parametrize(
    "command,query,fmt",
    [("backup", "", "dump"), ("backup", "&format=zip", "sql"), ("get", "", "sql")],
)
def test_explicit_https_backup_format_skips_picker(
    in_project, monkeypatch, command, query, fmt
):
    """A user who chooses a backup format is not asked to choose it again."""
    from osh.plugins.osh_backup.backup_cmd import BackupGet

    monkeypatch.setattr("click.testing._NamedTextIOWrapper.isatty", lambda self: True)

    def unexpected_picker(*args, **kwargs):
        pytest.fail("Backup format was already provided")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.sources.https.choose", unexpected_picker
    )
    cli = handler_command(command, DbGet if command == "backup" else BackupGet)
    result = CliRunner().invoke(
        cli,
        [
            f"https://demo.odoo.com?db=prod{query}",
            f"--format={fmt}",
            "--master-password=secret",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert f"backup_format={fmt} " in result.output


@pytest.mark.parametrize("format_args", [[], ["--format=sql"]])
def test_https_backup_preview_needs_no_format_or_password(
    in_project, monkeypatch, format_args
):
    """A preview can show the request without asking for input or credentials."""
    monkeypatch.setattr("click.testing._NamedTextIOWrapper.isatty", lambda self: True)
    result = CliRunner().invoke(
        get,
        ["https://example.invalid?db=prod", "--dry-run", *format_args],
        env={"OSH_NO_INPUT": "1", "ODOO_MASTER_PASSWORD": None},
    )
    assert result.exit_code == 0, result.output
    assert "backup_format=sql" in result.output


def test_https_source_requires_db_name():
    """The HTTPS source rejects URLs without a ?db= query parameter."""
    with pytest.raises(SourceError, match="Database name is required"):
        HttpsSource("https://demo.odoo.com")


def test_https_source_tolerates_odoo_app_paths():
    """URLs copied from the web client or db manager hit the backup endpoint."""
    for path in (
        "/web",
        "/odoo",
        "/web/database/manager",
        "/web/database/selector",
        "/web/login",
        "/odoo/apps",
    ):
        source = HttpsSource(f"https://demo.odoo.com{path}?db=prod")
        assert source.endpoint == "https://demo.odoo.com/web/database/backup", path


def test_https_source_keeps_deployment_prefix():
    """A path before the Odoo routes is a real prefix and is preserved."""
    source = HttpsSource("https://demo.odoo.com/my-prefix/web/database/manager?db=prod")
    assert source.endpoint == "https://demo.odoo.com/my-prefix/web/database/backup"


def test_https_canonical_source_ignores_app_path_and_format():
    """Canonical identity keeps only scheme, host and the ?db= name."""
    key = HttpsSource.canonical_source("https://demo.odoo.com/web?db=prod&format=zip")
    assert key == "https://demo.odoo.com?db=prod"


def test_download_https_html_error_shows_page(in_project, monkeypatch):
    """An HTML error page is shown and the failed download leaves no cache file."""

    class FakeResponse:
        headers = {"Content-Length": "48"}

        def __init__(self):
            self._data = b"<html><body>Wrong master password</body></html>"

        def read(self, size=-1):
            data, self._data = self._data, b""
            return data

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    monkeypatch.setattr(
        "osh.plugins.osh_backup.sources.https.urlopen",
        lambda req, **kwargs: FakeResponse(),
    )

    runner = CliRunner()
    result = runner.invoke(
        get,
        [
            "https://demo.odoo.com?db=prod&format=zip",
            "--master-password",
            "wrong",
        ],
    )

    assert result.exit_code != 0
    assert "HTML page instead of a backup" in result.output
    assert "Wrong master password" in result.output
    cache_dir = in_project / ".osh" / "backups"
    assert list(cache_dir.iterdir()) == []


def test_download_odoosh_dry_run(in_project):
    """odoosh:// dry-run prints the expected ssh and scp commands."""
    runner = CliRunner()
    result = runner.invoke(
        get,
        [
            "odoosh://123456@my-project-master-123456.dev.odoo.com",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert "ssh" in result.output
    assert "scp" in result.output
    assert "123456@my-project-master-123456.dev.odoo.com" in result.output


def test_download_odoosh_dry_run_without_build_id(in_project):
    """odoosh:// dry-run infers the build id from the domain suffix."""
    runner = CliRunner()
    result = runner.invoke(
        get,
        [
            "odoosh://my-project-master-123456.dev.odoo.com",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert "ssh" in result.output
    assert "scp" in result.output
    assert "123456@my-project-master-123456.dev.odoo.com" in result.output


def test_odoosh_source_extracts_build_id_from_domain():
    """When the username is omitted, the build id is parsed from the domain."""
    source = OdooshSource("odoosh://my-project-master-123456.dev.odoo.com")

    assert source.build_id == "123456"
    assert source.domain == "my-project-master-123456.dev.odoo.com"
    assert source.ssh_target == "123456@my-project-master-123456.dev.odoo.com"


def test_odoosh_source_expands_shorthand_domain():
    """A slug without the .dev.odoo.com suffix is expanded automatically."""
    source = OdooshSource("odoosh://osi-sh-barberhood-main-29869268")

    assert source.build_id == "29869268"
    assert source.domain == "osi-sh-barberhood-main-29869268.dev.odoo.com"
    assert source.ssh_target == "29869268@osi-sh-barberhood-main-29869268.dev.odoo.com"


def test_odoosh_source_prefers_explicit_build_id():
    """An explicit username overrides the build id parsed from the domain."""
    source = OdooshSource("odoosh://999999@my-project-master-123456.dev.odoo.com")

    assert source.build_id == "999999"


def test_odoosh_source_parses_db_name_from_backup_filename():
    """The database name is extracted from the daily backup filename."""
    source = OdooshSource(
        "odoosh://my-project-master-123456.dev.odoo.com"
        "?backup=2023-09-07_010937-my-project-prod-123456_daily.sql.gz"
    )
    source._resolve_remote_file()

    assert source.db_name == "my-project-prod"


def test_odoosh_source_include_filestore_changes_format():
    """With include_filestore, the output becomes a .zip backup."""
    source = OdooshSource(
        "odoosh://my-project-master-123456.dev.odoo.com",
        include_filestore=True,
    )

    assert source.original_format == "zip"
    assert source.default_output_name().endswith(".zip")


def test_download_odoosh_with_filestore_dry_run(in_project):
    """--filestore dry-run reports the full backup download."""
    runner = CliRunner()
    result = runner.invoke(
        get,
        [
            "odoosh://my-project-master-123456.dev.odoo.com",
            "--filestore",
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    assert "filestore" in result.output
    assert "odoosh://my-project-master-123456.dev.odoo.com" in result.output
    assert ".zip" in result.output


def test_download_odoosh_with_filestore_creates_zip(
    in_project, monkeypatch, tmp_path, subprocess_run_capture
):
    """--filestream fetches the dump and filestore and packages them as a zip."""
    import gzip
    import io
    import tarfile
    import time
    import zipfile

    source = OdooshSource(
        "odoosh://my-project-master-123456.dev.odoo.com"
        "?backup=2023-09-07_010937-my-project-prod-123456_daily.sql.gz",
        include_filestore=True,
    )

    dump_gz = tmp_path / "dump.sql.gz"
    with gzip.open(dump_gz, "wb") as f:
        f.write(b"-- dump")

    filestore_buf = io.BytesIO()
    with tarfile.open(fileobj=filestore_buf, mode="w:gz") as tar:
        data = b"attachment content"
        info = tarfile.TarInfo(name="myfile.txt")
        info.size = len(data)
        info.mtime = time.time()
        tar.addfile(info, io.BytesIO(data))
    filestore_tar = filestore_buf.getvalue()

    def fake_run(args, **kwargs):
        if args[0] == "scp":
            Path(args[-1]).write_bytes(dump_gz.read_bytes())
        return subprocess.CompletedProcess(args, returncode=0)

    subprocess_run_capture.side_effect = fake_run

    def fake_pipeline(commands, **kwargs):
        tar_cmd = commands[-1]
        filestore_dir = Path(tar_cmd[tar_cmd.index("-C") + 1])
        with tarfile.open(fileobj=io.BytesIO(filestore_tar), mode="r:gz") as tar:
            tar.extractall(filestore_dir)
        return 0, b"", ""

    monkeypatch.setattr(
        "osh.plugins.osh_backup.sources.odoosh.run_shell_pipeline", fake_pipeline
    )

    output = tmp_path / "backup.zip"
    source.fetch(output)

    assert output.exists()
    with zipfile.ZipFile(output, "r") as zf:
        names = zf.namelist()
        assert "dump.sql" in names
        assert "filestore/myfile.txt" in names


def test_odoosh_source_without_build_id_raises():
    """A domain without a numeric odoo.sh build suffix is rejected."""
    with pytest.raises(SourceError):
        OdooshSource("odoosh://my-project-master.dev.odoo.com")


def test_ssh_source_parses_url_components():
    """An ssh:// source extracts user, host, port and remote path."""
    source = SshSource("ssh://admin@myhost:2222/var/backups/odoo.sql.gz")

    assert source.username == "admin"
    assert source.host == "myhost"
    assert source.port == 2222
    assert source.path == "/var/backups/odoo.sql.gz"
    assert source.original_format == "sql.gz"


def test_ssh_source_default_output_name_uses_host_and_file():
    """The default output name contains the host and remote filename."""
    source = SshSource("ssh://myhost/var/backups/odoo.sql.gz")

    name = source.default_output_name()
    assert name.startswith("myhost_odoo.sql.gz_")
    assert name.endswith(".sql.gz")


def test_ssh_source_dry_run_shows_scp_command(capsys):
    """A dry run prints the scp command that would be run."""
    source = SshSource("ssh://user@myhost/var/backups/odoo.sql.gz")

    source.fetch(Path("/tmp/ignored"), dry_run=True)
    captured = capsys.readouterr()

    assert "Would run: scp" in captured.err
    assert "user@myhost:/var/backups/odoo.sql.gz" in captured.err


def test_ssh_source_runs_scp(tmp_path, subprocess_run_capture):
    """Fetching an ssh:// source runs scp with the expected arguments."""

    def _scp_write(args, **kwargs):
        subprocess_run_capture.calls.append(list(args))
        # scp writes to the local destination (last argument) itself.
        Path(args[-1]).write_bytes(b"backup data")
        return subprocess.CompletedProcess(args, returncode=0)

    subprocess_run_capture.side_effect = _scp_write

    ssh_key = tmp_path / "id_rsa"
    ssh_key.write_text("key")
    source = SshSource("ssh://user@myhost/var/backups/odoo.sql.gz", ssh_key=ssh_key)
    output = tmp_path / "dump.sql.gz"

    source.fetch(output)

    assert output.read_bytes() == b"backup data"
    assert subprocess_run_capture.calls[0][:4] == [
        "scp",
        "-i",
        str(ssh_key),
        "user@myhost:/var/backups/odoo.sql.gz",
    ]
    assert subprocess_run_capture.calls[0][-1] == str(output)


def test_ssh_source_with_port_includes_p_flag(tmp_path, subprocess_run_capture):
    """A non-standard SSH port is passed to scp with -P."""
    output = tmp_path / "dump.sql.gz"
    source = SshSource("ssh://user@myhost:2222/var/backups/odoo.sql.gz")
    source.fetch(output)

    assert "-P" in subprocess_run_capture.calls[0]
    assert "2222" in subprocess_run_capture.calls[0]


def test_ssh_source_missing_host_or_path_raises():
    """An ssh:// source without host or path is rejected."""
    with pytest.raises(SourceError):
        SshSource("ssh:///var/backups/odoo.sql.gz")


def test_download_ssh_source_invokes_fetch(
    monkeypatch, tmp_project, subprocess_run_capture
):
    """`osh db backup ssh://...` copies the remote file into the cache."""
    monkeypatch.chdir(tmp_project)

    def _scp_write(args, **kwargs):
        # scp writes to the local destination (last argument) itself.
        Path(args[-1]).write_bytes(b"backup data")
        return subprocess.CompletedProcess(args, returncode=0)

    subprocess_run_capture.side_effect = _scp_write

    runner = CliRunner()
    result = runner.invoke(get, ["ssh://user@myhost/var/backups/odoo.sql.gz"])

    assert result.exit_code == 0
    cache_dir = tmp_project / ".osh" / "backups"
    files = [p for p in cache_dir.iterdir() if not p.name.endswith(".meta.json")]
    assert len(files) == 1
    assert files[0].read_bytes() == b"backup data"


def test_plugin_backup_source_registry(monkeypatch):
    """Plugins register backup sources by subclassing ``BackupSource``."""
    from osh.plugins.osh_backup import registry as sources

    class S3Source(BackupSource):
        scheme = "s3"

        @classmethod
        def from_source(cls, source, base, **kwargs):
            return cls()

        def default_output_name(self):
            return "s3.backup"

        def fetch(self, output, *, dry_run=False):
            pass

    monkeypatch.setattr(
        sources,
        "get_source_class",
        lambda scheme: S3Source if scheme == "s3" else None,
    )

    source = sources.parse_source("s3://my-bucket/path/to/backup.zip")
    assert isinstance(source, S3Source)


def test_download_help_scheme_prints_source_help():
    """``--help-scheme`` prints the detailed help for a registered source."""
    runner = CliRunner()
    result = runner.invoke(get, ["--help-scheme", "db"])

    assert result.exit_code == 0, result.output
    assert "Dump a local PostgreSQL database" in result.output
    assert "osh db backup db://mydb" in result.output


def test_download_help_scheme_unknown_reports_error():
    """``--help-scheme`` fails cleanly for an unknown scheme."""
    runner = CliRunner()
    result = runner.invoke(get, ["--help-scheme", "s3"])

    assert result.exit_code != 0
    assert "Unknown backup source scheme: s3" in result.output


def test_backup_detects_format_mismatch(monkeypatch, in_project):
    """`osh db backup` detects format mismatch and corrects metadata."""
    from osh.plugins.osh_backup.cache import read_metadata, write_metadata
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Create a file with PostgreSQL custom format but .sql extension
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)

    backup_file = cache_dir / "test_backup.sql"
    backup_file.write_bytes(b"PGDMP" + b"\x00" * 100)

    # Verify the detection works
    detected = detect_backup_format_by_content(backup_file)
    assert detected == "dump"

    # Test the new simplified metadata structure
    # Simulate what happens when user explicitly requested SQL but got dump
    write_metadata(
        backup_file,
        source="https://test",
        format=detected,  # Actual detected format
        requested_format="sql",  # User's explicit request
    )

    # Verify the metadata structure
    meta = read_metadata(backup_file)
    assert (
        meta["format"] == "dump"
    ), "Metadata should show detected format (source of truth)"
    assert (
        meta["requested_format"] == "sql"
    ), "Metadata should preserve user's explicit request"


def test_backup_defaults_to_current_database(in_project, subprocess_run_capture):
    """`osh db backup` with no SOURCE dumps the resolved branch database."""
    from osh.config import set_project_config

    set_project_config(in_project, "db", "default", "currentdb")
    subprocess_run_capture.stdout = b"PGDMP" + b"\x00" * 100

    result = CliRunner().invoke(get, [])

    assert result.exit_code == 0, result.output
    meta_files = list((in_project / ".osh" / "backups").glob("*.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text())
    assert meta["source"] == "db://currentdb"


def test_deprecated_backup_get_alias_warns(in_project, subprocess_run_capture):
    """`osh backup get` still works but warns it is deprecated."""
    from osh.plugins.osh_backup.backup_cmd import BackupGet

    deprecated_get = handler_command("get", BackupGet)
    subprocess_run_capture.stdout = b"dump"

    result = CliRunner().invoke(deprecated_get, ["db://sourcedb"])

    assert result.exit_code == 0, result.output
    assert "'osh backup get' is deprecated" in result.output
    assert "'osh db backup'" in result.output

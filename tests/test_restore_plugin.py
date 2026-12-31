"""Tests for the `osh db restore` command."""

import importlib
import json
import os
import types
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from osh.cli_utils import handler_command
from osh.commands.helpers import Diagnostics
from osh.db import set_project_config
from osh.plugins.osh_backup.restore_cmd import DbBackups, DbRestore
from osh.utils import plugin_loader

restore = handler_command("restore", DbRestore)
backup_list = handler_command("backups", DbBackups)


def _setup_fake_db_config(project, db_name="testdb"):
    """Write a branch database mapping into the project config."""
    set_project_config(project, "db", "default", db_name)


def test_restore_uses_latest_cache(patched_restore, in_project):
    """`osh db restore` with no argument uses the newest cached backup."""
    from osh.db import get_last_db

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    old = cache_dir / "old.dump"
    new = cache_dir / "new.dump"
    old.write_bytes(b"x")
    new.write_bytes(b"y")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))

    runner = CliRunner()
    result = runner.invoke(restore, [])

    db_name = patched_restore["db_name"]
    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [(new, db_name, False)]
    assert patched_restore["created"] == [db_name]
    assert patched_restore["dropped"] == []
    assert patched_restore["neutralize"]
    assert patched_restore["neutralize"][0]["extra_args"] == (
        "neutralize",
        "-d",
        db_name,
    )
    # A successful restore records the target as the last used database.
    assert get_last_db(in_project) == db_name


def test_restore_cache_filename(patched_restore, in_project):
    """`osh db restore cache:<filename>` selects the named cached backup."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    first = cache_dir / "first.dump"
    second = cache_dir / "second.dump"
    first.write_bytes(b"x")
    second.write_bytes(b"y")

    runner = CliRunner()
    result = runner.invoke(restore, ["cache:first.dump"])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [(first, patched_restore["db_name"], False)]


def test_restore_explicit_file(patched_restore, in_project):
    """`osh db restore <path>` restores an explicit file outside the cache."""
    dump = in_project / "custom.sql"
    dump.write_text("SELECT 1;")

    runner = CliRunner()
    result = runner.invoke(restore, [str(dump)])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [
        (dump.resolve(), patched_restore["db_name"], False)
    ]


def test_restore_no_cache_error(in_project):
    """`osh db restore` without an argument fails when the cache is empty."""
    _setup_fake_db_config(in_project)

    runner = CliRunner()
    result = runner.invoke(restore, [])

    assert result.exit_code != 0
    assert "No cached backup found" in result.output


def test_restore_dry_run(patched_restore, in_project):
    """`osh db restore --dry-run` does not execute subprocesses."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(restore, ["--dry-run"])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [(dump, patched_restore["db_name"], True)]
    assert patched_restore["dropped"] == []
    assert patched_restore["created"] == []
    # Dry-run previews neutralization without invoking `osh odoo` — no
    # config generation, no runtime start, no database writes.
    assert patched_restore["neutralize"] == []
    assert "Would neutralize" in result.output


def test_restore_db_exists_no_force(in_project, monkeypatch, pg_db):
    """`osh db restore` fails when the target database exists without --force."""
    _setup_fake_db_config(in_project, pg_db.create())
    dump = in_project / "dump.dump"
    dump.write_bytes(b"x")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_cmd.check_run_diagnostics",
        lambda *args, **kwargs: Diagnostics(
            runtime="none", info={}, warnings=[], errors=[]
        ),
    )

    runner = CliRunner()
    result = runner.invoke(restore, [str(dump)])

    assert result.exit_code != 0
    assert "already exists" in result.output
    assert "--force" in result.output


def test_restore_db_exists_confirms_on_tty(
    patched_restore, in_project, pg_db, monkeypatch
):
    """An existing target is overwritten only after an explicit yes."""
    db_name = patched_restore["db_name"]
    pg_db.create(db_name)
    dump = in_project / "dump.dump"
    dump.write_bytes(b"x")
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: True)

    declined = CliRunner().invoke(restore, [str(dump)], input="n\n")

    assert declined.exit_code != 0
    assert "Replace existing database" in declined.output
    assert patched_restore["dropped"] == []
    assert patched_restore["created"] == []
    assert pg_db.exists(db_name)

    accepted = CliRunner().invoke(restore, [str(dump)], input="y\n")

    assert accepted.exit_code == 0, accepted.output
    # The live database is never dropped: the dump lands in a staging
    # database that is then promoted over the target.
    assert patched_restore["dropped"] == []
    (created,) = patched_restore["created"]
    assert created.startswith("osh-restore-project-")
    assert patched_restore["restore"] == [(dump.resolve(), created, False)]
    assert len(patched_restore["promoted"]) == 1
    target, staging, recovery = patched_restore["promoted"][0]
    assert target == db_name
    assert staging == created
    assert recovery.startswith("osh-recovery-project-")


def test_restore_db_exists_no_input_requires_force(
    patched_restore, in_project, pg_db, monkeypatch
):
    """With input disabled, overwriting an existing target names --force."""
    db_name = patched_restore["db_name"]
    pg_db.create(db_name)
    dump = in_project / "dump.dump"
    dump.write_bytes(b"x")
    monkeypatch.setenv("OSH_NO_INPUT", "1")

    result = CliRunner().invoke(restore, [str(dump)])

    assert result.exit_code == 3
    assert "interactive input" in result.output
    assert "--force" in result.output
    assert patched_restore["dropped"] == []


def test_restore_unknown_script_fails_before_touching_target(
    patched_restore, in_project
):
    """A mistyped ``--script`` is rejected before any database is replaced."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    (cache_dir / "dump.dump").write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(restore, ["--force", "--script", "900_clera_assets"])

    assert result.exit_code != 0
    assert "Unknown script(s): 900_clera_assets" in result.output
    assert patched_restore["dropped"] == []
    assert patched_restore["created"] == []
    assert patched_restore["restore"] == []


def test_restore_script_selection_reaches_neutralize(patched_restore, in_project):
    """``--script``/``--skip`` pick which neutralize scripts run."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    (cache_dir / "dump.dump").write_bytes(b"x")
    # A second resolvable script proves --script actually filters.
    (in_project / ".osh" / "neutralize").mkdir(parents=True)
    (in_project / ".osh" / "neutralize" / "100_extra.sql").write_text("-- x\n")

    runner = CliRunner()
    result = runner.invoke(restore, ["--force", "--script", "900_clear_assets.sql"])

    assert result.exit_code == 0, result.output
    names = [script.name for script in patched_restore["neutralize_scripts"][0]]
    assert names == ["900_clear_assets.sql"]


def test_restore_no_neutralize(patched_restore, in_project):
    """`osh db restore --no-neutralize` skips neutralization."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(restore, ["--no-neutralize"])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"]
    assert patched_restore["neutralize"] == []


def test_backup_list_cached_backups(in_project):
    """`osh db backups` shows cached backups newest first."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True, exist_ok=True)
    first = cache_dir / "first.dump"
    second = cache_dir / "second.zip"
    first.write_bytes(b"x")
    second.write_bytes(b"y")
    Path(str(first) + ".meta.json").write_text(
        json.dumps({"source": "db://db1", "format": "dump", "created_at": "2026-01-01"})
    )
    Path(str(second) + ".meta.json").write_text(
        json.dumps(
            {
                "source": "https://host?db=prod",
                "format": "zip",
                "created_at": "2026-01-02",
            }
        )
    )
    os.utime(first, (1_000_000, 1_000_000))
    os.utime(second, (2_000_000, 2_000_000))

    runner = CliRunner()
    result = runner.invoke(backup_list, [])

    assert result.exit_code == 0, result.output
    assert "second.zip" in result.output
    assert "first.dump" in result.output
    assert "https://host?db=prod" in result.output
    assert result.output.index("second.zip") < result.output.index("first.dump")
    # File-first phase: the listing shows usable file paths, not just names.
    assert str(first) in result.output
    assert str(second) in result.output

    result = runner.invoke(backup_list, ["--reverse", "--limit", "1"])

    assert result.exit_code == 0, result.output
    assert "first.dump" in result.output
    assert "second.zip" not in result.output


def test_backup_list_json(in_project):
    """`osh db backups --json` emits cached backups as JSON."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dump = cache_dir / "first.dump"
    dump.write_bytes(b"x")
    Path(str(dump) + ".meta.json").write_text(
        json.dumps({"source": "db://db1", "format": "dump", "created_at": "2026-01-01"})
    )

    result = CliRunner().invoke(backup_list, ["--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert len(payload["backups"]) == 1
    entry = payload["backups"][0]
    assert entry["filename"] == "first.dump"
    assert entry["source"] == "db://db1"
    assert entry["created_at"] == "2026-01-01"
    assert entry["path"].endswith("first.dump")


def test_restore_list_option_is_gone(in_project):
    """Listing moved to `osh db backups`; `restore --list` is rejected."""
    result = CliRunner().invoke(restore, ["--list"])

    assert result.exit_code != 0
    assert "No such option" in result.output


def test_backup_list_outside_project(monkeypatch, tmp_path):
    """`osh db backups` reports when run outside an Osh project."""
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(backup_list, [])

    assert result.exit_code == 0
    assert "Not inside an Osh project" in result.output


def test_restore_uses_metadata_format(monkeypatch, in_project):
    """`osh db restore` uses metadata format when available, not just file extension."""
    from osh.plugins.osh_backup.cache import write_metadata
    from osh.plugins.osh_backup.restore_ops import restore_dump

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)

    # Create a file with .sql extension but metadata indicating it's a dump format
    dump = cache_dir / "backup.sql"
    dump.write_text("SELECT 1;")

    # Write metadata indicating this is actually a dump format
    write_metadata(
        dump,
        source="db://testdb",
        format="dump",  # Detected format (source of truth)
    )

    # Mock the runtime runner to track which tool is invoked
    restore_calls = []

    def mock_run_in_runtime(ctx, base, argv, **kwargs):
        restore_calls.append(argv[0])  # Track the command name
        return (0, "", "")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.run_in_runtime", mock_run_in_runtime
    )

    # Call the restore function directly
    restore_dump(in_project, dump, "testdb", dry_run=False)

    # Should use pg_restore because metadata says "dump", not psql because of .sql extension
    assert "pg_restore" in restore_calls
    assert "psql" not in restore_calls


def test_detect_format_by_content_zip(tmp_path):
    """Content detection correctly identifies ZIP format."""
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Create a file with ZIP magic bytes
    zip_file = tmp_path / "test.unknown"
    zip_file.write_bytes(b"PK\x03\x04" + b"\x00" * 12)  # ZIP file header

    detected = detect_backup_format_by_content(zip_file)
    assert detected == "zip"


def test_detect_format_by_content_gzip(tmp_path):
    """Content detection correctly identifies GZIP format."""
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Create a file with GZIP magic bytes
    gzip_file = tmp_path / "test.unknown"
    gzip_file.write_bytes(b"\x1f\x8b" + b"\x00" * 14)  # GZIP magic bytes

    detected = detect_backup_format_by_content(gzip_file)
    assert detected == "sql.gz"


def test_detect_format_by_content_dump(tmp_path):
    """Content detection correctly identifies PostgreSQL custom format."""
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Create a file with PostgreSQL custom format magic bytes
    dump_file = tmp_path / "test.unknown"
    dump_file.write_bytes(b"PGDMP" + b"\x00" * 11)  # PostgreSQL custom format header

    detected = detect_backup_format_by_content(dump_file)
    assert detected == "dump"


def test_detect_format_by_content_sql(tmp_path):
    """Content detection correctly identifies plain SQL format."""
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Create a file with SQL content
    sql_file = tmp_path / "test.unknown"
    sql_file.write_text("-- PostgreSQL dump\nSET client_encoding = 'UTF8';\nSELECT 1;")

    detected = detect_backup_format_by_content(sql_file)
    assert detected == "sql"


def test_detect_format_by_content_sql_keywords(tmp_path):
    """Content detection identifies SQL by keywords."""
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Test various SQL keywords
    for keyword in [
        "CREATE",
        "INSERT",
        "UPDATE",
        "DELETE",
        "SELECT",
        "BEGIN",
        "COMMIT",
    ]:
        sql_file = tmp_path / f"test_{keyword.lower()}.unknown"
        sql_file.write_text(f"{keyword} TABLE test;")
        detected = detect_backup_format_by_content(sql_file)
        assert detected == "sql"


def test_detect_format_by_content_unknown(tmp_path):
    """Content detection returns None for unknown formats."""
    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content

    # Create a file with unknown binary content
    unknown_file = tmp_path / "test.unknown"
    unknown_file.write_bytes(b"\xff\xfe\xfd\xfc" + b"\x00" * 12)

    detected = detect_backup_format_by_content(unknown_file)
    assert detected is None


def test_restore_dump_streams_file_via_stdin(monkeypatch, in_project, tmp_path):
    """`restore_dump` streams the dump via stdin — no host path reaches argv."""
    from osh.plugins.osh_backup.restore_ops import restore_dump

    dump = tmp_path / "backup.dump"
    dump.write_bytes(b"PGDMP-dump-contents")

    calls = []

    def mock_run_in_runtime(ctx, base, argv, **kwargs):
        calls.append((argv, kwargs["stdin"].read()))
        return (0, "", "")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.run_in_runtime", mock_run_in_runtime
    )
    restore_dump(in_project, dump, "testdb", dry_run=False)

    argv, payload = calls[0]
    assert argv == [
        "pg_restore",
        "--verbose",
        "--no-owner",
        "--exit-on-error",
        "--no-password",
        "--dbname",
        "testdb",
    ]
    assert payload == b"PGDMP-dump-contents"


def test_restore_sql_gz_decompresses_via_stdin(monkeypatch, in_project, tmp_path):
    """`.sql.gz` backups decompress on the host and stream to `psql`."""
    import gzip

    from osh.plugins.osh_backup.restore_ops import restore_dump

    dump = tmp_path / "backup.sql.gz"
    dump.write_bytes(gzip.compress(b"SELECT 1;\n"))

    calls = []

    def mock_run_in_runtime(ctx, base, argv, **kwargs):
        calls.append((argv, kwargs["stdin"].read()))
        return (0, "", "")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.run_in_runtime", mock_run_in_runtime
    )
    restore_dump(in_project, dump, "testdb", dry_run=False)

    argv, payload = calls[0]
    assert argv == ["psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-d", "testdb"]
    assert payload == b"SELECT 1;\n"


def test_restore_sql_gz_truncated_fails_before_psql(monkeypatch, in_project, tmp_path):
    """A corrupt ``.sql.gz`` fails during host decompression — psql never runs."""
    import gzip

    import click
    import pytest

    from osh.plugins.osh_backup.restore_ops import restore_dump

    dump = tmp_path / "backup.sql.gz"
    dump.write_bytes(gzip.compress(b"SELECT 1;\n" * 100)[:20])

    calls = []

    def mock_run_in_runtime(ctx, base, argv, **kwargs):
        calls.append(argv)
        return (0, "", "")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.run_in_runtime", mock_run_in_runtime
    )
    with pytest.raises(click.ClickException, match="decompress"):
        restore_dump(in_project, dump, "testdb", dry_run=False)
    assert calls == []


def test_restore_zip_streams_sql_and_installs_filestore(
    monkeypatch, in_project, tmp_path
):
    """`.zip` backups stream dump.sql via stdin and install the filestore."""
    import io
    import zipfile

    from osh.plugins.osh_backup.restore_ops import restore_dump

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("dump.sql", "SELECT 1;")
        zf.writestr("filestore/ab/cdef", "file-bytes")
    backup = tmp_path / "backup.zip"
    backup.write_bytes(buf.getvalue())

    calls = []
    installed = []

    def mock_run_in_runtime(ctx, base, argv, **kwargs):
        calls.append((argv, kwargs["stdin"].read()))
        return (0, "", "")

    def mock_install_filestore(ctx, base, src_dir, db_name):
        # The extracted filestore is a temp dir — inspect it while it exists.
        installed.append(((Path(src_dir) / "ab" / "cdef").read_text(), db_name))

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.run_in_runtime", mock_run_in_runtime
    )
    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.install_filestore",
        mock_install_filestore,
    )

    restore_dump(in_project, backup, "testdb", dry_run=False)

    argv, payload = calls[0]
    assert argv == ["psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-d", "testdb"]
    assert payload == b"SELECT 1;"

    content, db_name = installed[0]
    assert db_name == "testdb"
    assert content == "file-bytes"


def test_filestore_install_export_roundtrip(monkeypatch, in_project, tmp_path):
    """install_filestore/export_filestore round-trip through the host runtime."""
    from osh.db import export_filestore, install_filestore
    from osh.runtimes import HostRuntime

    data_dir = tmp_path / "data"

    class _Runtime(HostRuntime):
        def odoo_data_dir(self, base):
            return data_dir

    monkeypatch.setattr("osh.db.resolve_runtime", lambda base, **kw: _Runtime())

    src_dir = tmp_path / "src"
    (src_dir / "aa" / "bb").mkdir(parents=True)
    (src_dir / "aa" / "bb" / "file.txt").write_text("attachment")

    install_filestore(None, in_project, src_dir, "testdb")
    installed = data_dir / "filestore" / "testdb" / "aa" / "bb" / "file.txt"
    assert installed.read_text() == "attachment"

    dest_dir = tmp_path / "exported"
    assert export_filestore(None, in_project, "testdb", dest_dir)
    assert (dest_dir / "aa" / "bb" / "file.txt").read_text() == "attachment"


def test_export_filestore_missing_returns_false(monkeypatch, in_project, tmp_path):
    """export_filestore returns False when the filestore does not exist."""
    from osh.db import export_filestore
    from osh.runtimes import HostRuntime

    class _Runtime(HostRuntime):
        def odoo_data_dir(self, base):
            return tmp_path / "data"

    monkeypatch.setattr("osh.db.resolve_runtime", lambda base, **kw: _Runtime())

    assert not export_filestore(None, in_project, "missing-db", tmp_path / "out")


def test_restore_uses_content_detection(monkeypatch, in_project):
    """`osh db restore` falls back to content detection when metadata and extension fail."""
    import io
    import zipfile

    from osh.plugins.osh_backup.format_detect import detect_backup_format_by_content
    from osh.plugins.osh_backup.restore_ops import restore_dump

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)

    # A real zip with an unknown extension but ZIP content
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("dump.sql", "SELECT 1;")
    backup = cache_dir / "backup.unknown"
    backup.write_bytes(buf.getvalue())

    # First verify content detection works
    detected = detect_backup_format_by_content(backup)
    assert detected == "zip", f"Content detection should identify ZIP, got: {detected}"

    # Mock the runtime runner to track which tool is invoked
    restore_calls = []

    def mock_run_in_runtime(ctx, base, argv, **kwargs):
        restore_calls.append(argv[0])  # Track the command name
        return (0, "", "")

    def mock_restore_zip(ctx, base, dump_path, target_db, **kw):
        restore_calls.append("restore_zip")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.run_in_runtime", mock_run_in_runtime
    )
    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops._restore_zip", mock_restore_zip
    )

    # Call the restore function directly
    restore_dump(in_project, backup, "testdb", dry_run=False)

    # Should use restore_zip because content detection identified ZIP format
    assert "restore_zip" in restore_calls


def test_restore_older_db_uses_sql_fallback(patched_restore, in_project, monkeypatch):
    """Restoring a 14.0 dump into a 19.0 project falls back to SQL neutralization."""
    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_cmd.get_database_version",
        lambda base, db, **kw: (14, 0),
    )

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(restore, [str(dump)])

    assert result.exit_code == 0, result.output
    assert patched_restore["sql_neutralize"] == [patched_restore["db_name"]]
    assert patched_restore["neutralize"] == []
    assert "using SQL fallback" in result.output


def test_restore_available_under_db_group(patched_restore, in_project):
    """`osh db restore` is reachable through the db group; the deprecated
    `osh backup restore` spelling still works end to end."""
    from osh import cli

    main = importlib.reload(cli).main

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(main, ["db", "restore", str(dump)])
    assert result.exit_code == 0, result.output
    assert patched_restore["restore"]

    result = runner.invoke(main, ["backup", "restore", str(dump)])
    assert result.exit_code == 0, result.output
    assert "deprecated" in result.output


def test_restore_top_level_alias_is_gone(patched_restore, in_project):
    """The top-level `osh restore` alias was dropped with the db move."""
    from osh.cli import main

    assert main.commands.get("restore") is None

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(main, ["restore", str(dump)])

    assert result.exit_code != 0
    assert not patched_restore["restore"]


# Promotion ------------------------------------------------------------------


def _stage_promote_filestores(monkeypatch, tmp_path, in_project):
    """Real filestore dirs plus fakes for ``promote_restore``'s DB seam.

    Returns ``(filestore_dir, psql_calls, result)``. The filestore moves
    run for real — ``move_filestore`` shells out through the host
    runtime — while the maintenance probe and the rename transaction's
    psql are faked; *result* controls the fake's ``(rc, stderr)``.
    """
    from osh.plugins.osh_backup import restore_ops
    from osh.runtimes import HostRuntime

    data_dir = tmp_path / "odoo-data"
    filestore = data_dir / "filestore"
    for name, payload in (
        ("restore-target", "old-target-bytes"),
        ("osh-restore-stage1", "new-staging-bytes"),
    ):
        (filestore / name).mkdir(parents=True)
        (filestore / name / "payload.txt").write_text(payload)

    class _Runtime(HostRuntime):
        def odoo_data_dir(self, base):
            return data_dir

    monkeypatch.setattr("osh.db.resolve_runtime", lambda base, **kw: _Runtime())
    monkeypatch.setattr(
        restore_ops, "_maintenance_db", lambda *args, **kwargs: "postgres"
    )
    calls = []
    result = {"rc": 0, "stderr": ""}

    def fake_run_in_runtime(ctx, base, argv, **kwargs):
        calls.append((argv, kwargs.get("input")))
        return result["rc"], "", result["stderr"]

    monkeypatch.setattr(restore_ops, "run_in_runtime", fake_run_in_runtime)
    return filestore, calls, result


def test_promote_restore_swaps_filestores_and_runs_rename(
    monkeypatch, tmp_path, in_project
):
    """A successful promotion rotates filestores, then renames in one txn."""
    from osh.plugins.osh_backup import restore_ops

    filestore, calls, _ = _stage_promote_filestores(monkeypatch, tmp_path, in_project)
    target, staging, recovery = (
        "restore-target",
        "osh-restore-stage1",
        "osh-recovery-prev9",
    )

    restore_ops.promote_restore(in_project, target, staging, recovery)

    # Payloads landed under the promoted names — no cross-name leakage.
    assert (filestore / target / "payload.txt").read_text() == ("new-staging-bytes")
    assert (filestore / recovery / "payload.txt").read_text() == ("old-target-bytes")
    assert not (filestore / staging).exists()

    # One rename transaction on the maintenance database, names bound
    # as psql variables.
    assert len(calls) == 1
    argv, sql = calls[0]
    assert argv[0] == "psql"
    assert "ON_ERROR_STOP=1" in argv
    assert argv[argv.index("-d") + 1] == "postgres"
    for var, name in (
        ("target", target),
        ("recovery", recovery),
        ("staging", staging),
    ):
        assert f"{var}={name}" in argv
    assert 'ALTER DATABASE :"target" RENAME TO :"recovery"' in sql
    assert 'ALTER DATABASE :"staging" RENAME TO :"target"' in sql


def test_promote_restore_sql_error_rolls_back_filestores(
    monkeypatch, tmp_path, in_project
):
    """psql exit 3 means the transaction rolled back — filestores return."""
    import click
    import pytest

    from osh.plugins.osh_backup import restore_ops

    filestore, calls, result = _stage_promote_filestores(
        monkeypatch, tmp_path, in_project
    )
    result["rc"] = 3
    result["stderr"] = "ERROR:  could not rename database"
    target, staging, recovery = (
        "restore-target",
        "osh-restore-stage1",
        "osh-recovery-prev9",
    )

    with pytest.raises(click.ClickException, match="Could not promote"):
        restore_ops.promote_restore(in_project, target, staging, recovery)

    # Every filestore is back where it started.
    assert (filestore / target / "payload.txt").read_text() == ("old-target-bytes")
    assert (filestore / staging / "payload.txt").read_text() == ("new-staging-bytes")
    assert not (filestore / recovery).exists()
    assert len(calls) == 1


def test_promote_restore_rejects_a_concurrent_cutover(
    monkeypatch, tmp_path, in_project
):
    """Another cutover cannot move the filestore while the first is renaming."""
    import click
    import pytest

    from osh.plugins.osh_backup import restore_ops

    filestore, calls, _ = _stage_promote_filestores(monkeypatch, tmp_path, in_project)
    target, staging, recovery = (
        "restore-target",
        "osh-restore-stage1",
        "osh-recovery-prev9",
    )
    second = "osh-restore-stage2"
    (filestore / second).mkdir()
    (filestore / second / "payload.txt").write_text("second-staging-bytes")
    rename = restore_ops.run_in_runtime
    attempted = False

    def rename_with_contention(*args, **kwargs):
        nonlocal attempted
        if not attempted:
            attempted = True
            with pytest.raises(click.ClickException, match="locked"):
                restore_ops.promote_restore(
                    in_project, target, second, "osh-recovery-prev10"
                )
        return rename(*args, **kwargs)

    monkeypatch.setattr(restore_ops, "run_in_runtime", rename_with_contention)
    restore_ops.promote_restore(in_project, target, staging, recovery)
    assert len(calls) == 1
    assert (filestore / target / "payload.txt").read_text() == "new-staging-bytes"
    assert (filestore / recovery / "payload.txt").read_text() == "old-target-bytes"
    assert (filestore / second / "payload.txt").read_text() == "second-staging-bytes"


def test_promote_restore_refuses_to_break_a_linked_copy(
    monkeypatch, tmp_path, in_project
):
    """An existing linked copy keeps its attachments and blocks promotion."""
    import click
    import pytest

    from osh.plugins.osh_backup import restore_ops

    filestore, calls, _ = _stage_promote_filestores(monkeypatch, tmp_path, in_project)
    target, staging, recovery = (
        "restore-target",
        "osh-restore-stage1",
        "osh-recovery-prev9",
    )
    (filestore / "branch-copy").symlink_to(f"./{target}", target_is_directory=True)
    with pytest.raises(click.ClickException, match="branch-copy"):
        restore_ops.promote_restore(in_project, target, staging, recovery)
    assert not calls
    assert (filestore / "branch-copy" / "payload.txt").read_text() == (
        "old-target-bytes"
    )
    assert (filestore / staging / "payload.txt").read_text() == "new-staging-bytes"
    assert not (filestore / recovery).exists()


@pytest.mark.parametrize(
    "scenario",
    [
        "default",
        "allow",
        "missing",
        "late",
        "accept",
        "decline",
        "no-input",
        "late-after-approval",
    ],
)
def test_restore_replacing_shared_filestore(
    monkeypatch, tmp_path, in_project, scenario
):
    """An operator can explicitly restore over a shared filestore without unlinking copies."""
    from osh.plugins.osh_backup import restore_cmd, restore_ops

    filestore, renames, _ = _stage_promote_filestores(monkeypatch, tmp_path, in_project)
    target = "restore-target"
    original = filestore / target
    dump = in_project / "backup.zip"
    with zipfile.ZipFile(dump, "w") as archive:
        archive.writestr("dump.sql", "SELECT 1;")
    links = (filestore / "branch-copy", filestore / "another-copy")
    link_targets = (f"./{target}", str(original))
    late_link = filestore / "late-copy"

    def link_copies():
        for link, link_target in zip(links, link_targets):
            link.symlink_to(link_target, target_is_directory=True)

    if scenario != "late":
        link_copies()

    created = []

    def import_backup(base, dump_path, db_name, **kwargs):
        if scenario == "late":
            link_copies()
        if scenario == "late-after-approval":
            late_link.symlink_to(target, target_is_directory=True)
        if scenario != "missing":
            stage = filestore / db_name
            stage.mkdir()
            (stage / "payload.txt").write_text("restored attachments")

    monkeypatch.setattr(restore_cmd, "require_database_status", lambda *a, **kw: True)
    monkeypatch.setattr(restore_cmd, "check_run_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        restore_cmd, "create_db", lambda base, name, **kw: created.append(name)
    )
    monkeypatch.setattr(restore_ops, "restore_dump", import_backup)
    interactive = scenario in ("accept", "decline", "no-input", "late-after-approval")
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: interactive)
    args = [str(dump), "--db", target, "--no-neutralize"]
    if scenario != "accept":
        args.append("--force")
    if scenario in ("allow", "missing"):
        args.append("--allow-linked-filestore")

    result = CliRunner().invoke(
        restore,
        args,
        input="n\n" if scenario == "decline" else "y\n" if interactive else None,
        env={"OSH_NO_INPUT": "1" if scenario == "no-input" else "0"},
    )
    if interactive and scenario != "no-input":
        assert result.output.count("[y/N]") == 1, result.output
        prompt = result.output.split("[y/N]", 1)[0]
        assert str(dump) in prompt
        assert target in prompt
        assert "attachments" in prompt
        assert all(link.name in prompt for link in links)
    if scenario == "no-input":
        assert "[y/N]" not in result.output
    if scenario == "late-after-approval":
        assert late_link.name in result.output
        assert (late_link / "payload.txt").read_text() == "old-target-bytes"

    if scenario in ("allow", "accept"):
        assert result.exit_code == 0, result.output
        assert "attachments" in result.output
        assert len(renames) == 1
        (recovery,) = filestore.glob("osh-recovery-*")
        assert (recovery / "payload.txt").read_text() == "old-target-bytes"
        expected = "restored attachments"
    else:
        assert result.exit_code != 0, result.output
        assert not renames
        assert not list(filestore.glob("osh-recovery-*"))
        expected = "old-target-bytes"
        if scenario == "missing":
            assert "no replacement filestore directory" in result.output
        elif scenario == "decline":
            assert "Aborted" in result.output
        else:
            assert "--allow-linked-filestore" in result.output
    assert len(created) == (0 if scenario in ("default", "decline", "no-input") else 1)
    assert (original / "payload.txt").read_text() == expected
    for link, link_target in zip(links, link_targets):
        assert link.name in result.output
        assert os.readlink(link) == link_target
        assert (link / "payload.txt").read_text() == expected


def test_failed_promotion_only_unlocks_after_a_known_rollback(
    monkeypatch, tmp_path, in_project
):
    """An unknown-outcome promotion keeps the lock; a rolled-back one frees it."""
    import click
    import pytest

    from osh.plugins.osh_backup import restore_ops

    filestore, calls, result = _stage_promote_filestores(
        monkeypatch, tmp_path, in_project
    )
    target, staging, recovery = (
        "restore-target",
        "osh-restore-stage1",
        "osh-recovery-prev9",
    )

    # rc 3: the rename transaction rolled back, so the filestores return
    # and the cutover lock is released.
    result["rc"] = 3
    result["stderr"] = "ERROR:  could not rename database"
    with pytest.raises(click.ClickException, match="Could not promote"):
        restore_ops.promote_restore(in_project, target, staging, recovery)
    assert (filestore / target / "payload.txt").read_text() == "old-target-bytes"

    # rc 2: the outcome is unknown — filestores stay rotated and the
    # lock is kept until an operator reconciles the databases.
    result["rc"] = 2
    result["stderr"] = "FATAL:  connection lost"
    with pytest.raises(click.ClickException, match="outcome is unknown"):
        restore_ops.promote_restore(in_project, target, staging, recovery)
    assert (filestore / target / "payload.txt").read_text() == "new-staging-bytes"
    assert (filestore / recovery / "payload.txt").read_text() == "old-target-bytes"

    # The retained lock refuses the next cutover before anything moves.
    with pytest.raises(click.ClickException, match="locked"):
        restore_ops.promote_restore(in_project, target, staging, recovery)
    assert len(calls) == 2


# Post-restore extensions ---------------------------------------------------


def _register_post_restore(monkeypatch, cls):
    """Expose *cls* — a ``DbRestore`` subclass — via a fake plugin module.

    Subclasses without a ``_cli_name`` of their own are discovered as
    extenders of their nearest named ancestor.
    """
    module = types.SimpleNamespace(ext=cls)
    monkeypatch.setattr(
        plugin_loader, "_iter_plugin_modules", lambda: iter([("test", module)])
    )


def test_restore_runs_post_restore_extensions(patched_restore, in_project, monkeypatch):
    """``post_restore`` extensions run with op state after the restore."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    calls = []

    class Probe(DbRestore):
        def post_restore(self):
            super().post_restore()
            calls.append((self.base, self.db_name))

    _register_post_restore(monkeypatch, Probe)

    runner = CliRunner()
    result = runner.invoke(restore, [str(dump)])

    assert result.exit_code == 0, result.output
    assert calls == [(in_project, patched_restore["db_name"])]


def test_restore_post_restore_extensions_dry_run(
    patched_restore, in_project, monkeypatch
):
    """Under --dry-run no database exists — extensions are skipped."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    calls = []

    class Probe(DbRestore):
        def post_restore(self):
            super().post_restore()
            calls.append(self.db_name)

    _register_post_restore(monkeypatch, Probe)

    runner = CliRunner()
    result = runner.invoke(restore, [str(dump), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert calls == []


def test_restore_post_restore_failure_warns_only(
    patched_restore, in_project, monkeypatch
):
    """A failing extension warns without failing the completed restore."""

    class Boom(DbRestore):
        def post_restore(self):
            super().post_restore()
            raise RuntimeError("extension exploded")

    _register_post_restore(monkeypatch, Boom)

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(restore, [str(dump)])

    assert result.exit_code == 0, result.output
    assert "post-restore step failed" in result.output
    assert patched_restore["restore"]


def test_backup_list_does_not_run_extensions(patched_restore, in_project, monkeypatch):
    """`backup list` does no restore work — no restore extensions run."""
    calls = []

    class Probe(DbRestore):
        def post_restore(self):
            super().post_restore()
            calls.append(self.db_name)

    _register_post_restore(monkeypatch, Probe)

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    dump = cache_dir / "dump.dump"
    dump.write_bytes(b"x")

    runner = CliRunner()
    result = runner.invoke(backup_list, [])

    assert result.exit_code == 0, result.output
    assert calls == []
    assert not patched_restore["restore"]


def test_deprecated_backup_restore_alias_warns(monkeypatch, tmp_path):
    """`osh backup restore` warns about the deprecated spelling."""
    from osh.plugins.osh_backup.restore_cmd import BackupRestore

    monkeypatch.chdir(tmp_path)
    deprecated_restore = handler_command("restore", BackupRestore)

    result = CliRunner().invoke(deprecated_restore, [])

    assert "'osh backup restore' is deprecated" in result.output
    assert "'osh db restore'" in result.output


def test_deprecated_backup_list_alias_warns(monkeypatch, tmp_path):
    """`osh backup list` warns about the deprecated spelling."""
    from osh.plugins.osh_backup.restore_cmd import BackupList

    monkeypatch.chdir(tmp_path)
    deprecated_list = handler_command("list", BackupList)

    result = CliRunner().invoke(deprecated_list, [])

    assert "'osh backup list' is deprecated" in result.output
    assert "'osh db backups'" in result.output

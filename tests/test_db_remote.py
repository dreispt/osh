"""Tests for ``osh db remote`` and remote-name resolution in get/restore."""

import json
import os
from pathlib import Path

from click.testing import CliRunner

from osh.cli import main
from osh.cli_utils import handler_command, handler_group
from osh.plugins.osh_backup.backup_cmd import DbGet
from osh.plugins.osh_backup.remotes import (
    DbRemote,
    get_remotes,
    newest_cache_for_remote,
    newest_cache_for_source,
    resolve_remote,
)
from osh.plugins.osh_backup.restore_cmd import DbRestore

get = handler_command("get", DbGet)
restore = handler_command("restore", DbRestore)
remote = handler_group("remote", DbRemote)


def _write_cached_backup(cache_dir, filename, source, data=b"x"):
    """Create a cached backup file plus its metadata sidecar."""
    path = cache_dir / filename
    path.write_bytes(data)
    meta = {"source": source, "format": "dump", "path": str(path)}
    Path(str(path) + ".meta.json").write_text(json.dumps(meta))
    return path


# remote add / list -------------------------------------------------------


def test_remote_add_and_list(in_project):
    runner = CliRunner()

    result = runner.invoke(remote, ["add", "prod", "db://proddb"])
    assert result.exit_code == 0, result.output

    result = runner.invoke(remote, ["list"])
    assert result.exit_code == 0, result.output
    assert "prod" in result.output
    assert "db://proddb" in result.output

    assert get_remotes(in_project) == {"prod": "db://proddb"}


def test_remote_add_https_does_not_ask_for_format(in_project, monkeypatch):
    """Saving a named URL does not ask for a format that would not be saved."""
    monkeypatch.setattr("click.testing._NamedTextIOWrapper.isatty", lambda self: True)
    url = "https://example.invalid?db=prod"
    result = CliRunner().invoke(remote, ["add", "prod", url], env={"OSH_NO_INPUT": "1"})
    assert result.exit_code == 0, result.output
    assert resolve_remote(in_project, "prod") == url


def test_remote_add_rejects_bad_source(in_project):
    result = CliRunner().invoke(remote, ["add", "prod", "not-a-source"])
    assert result.exit_code != 0
    assert "Invalid backup source" in result.output


def test_remote_add_rejects_duplicate(in_project):
    runner = CliRunner()
    assert runner.invoke(remote, ["add", "prod", "db://a"]).exit_code == 0
    result = runner.invoke(remote, ["add", "prod", "db://b"])
    assert result.exit_code != 0
    assert "already exists" in result.output


def test_remote_list_json(in_project):
    """`osh db remote list --json` emits remotes as JSON."""
    CliRunner().invoke(remote, ["add", "prod", "db://proddb"])
    CliRunner().invoke(remote, ["add", "staging", "db://stagedb"])

    result = CliRunner().invoke(remote, ["list", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["remotes"] == [
        {"name": "prod", "source": "db://proddb"},
        {"name": "staging", "source": "db://stagedb"},
    ]


def test_remote_list_empty(in_project):
    result = CliRunner().invoke(remote, ["list"])
    assert result.exit_code == 0, result.output
    assert "No remotes" in result.output


def test_remote_registered_under_backup_group(in_project):
    """`osh db remote` is reachable through the backup group."""
    result = CliRunner().invoke(
        main, ["backup", "remote", "add", "prod", "db://proddb"]
    )
    assert result.exit_code == 0, result.output
    assert resolve_remote(in_project, "prod") == "db://proddb"


# get <remote> ------------------------------------------------------------


def test_get_resolves_remote_name(in_project, subprocess_run_capture):
    """`osh db backup <remote>` fetches from the remote's stored source."""
    runner = CliRunner()
    assert runner.invoke(remote, ["add", "prod", "db://proddb"]).exit_code == 0

    subprocess_run_capture.stdout = b"PGDMP" + b"\x00" * 100
    result = runner.invoke(get, ["prod"])

    assert result.exit_code == 0, result.output
    cache_dir = in_project / ".osh" / "backups"
    meta_path = next(cache_dir.glob("*.meta.json"))
    meta = json.loads(meta_path.read_text())
    assert meta["source"] == "db://proddb"


def test_get_raw_source_still_works(in_project, subprocess_run_capture):
    """Unregistered scheme:// sources keep working alongside remotes."""
    subprocess_run_capture.stdout = b"PGDMP" + b"\x00" * 100
    result = CliRunner().invoke(get, ["db://otherdb"])
    assert result.exit_code == 0, result.output


# restore <remote> --------------------------------------------------------


def test_restore_remote_picks_newest_from_that_remote(in_project, patched_restore):
    """`osh db restore <remote>` restores that remote's newest cached backup."""
    runner = CliRunner()
    runner.invoke(remote, ["add", "prod", "db://proddb"])

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    prod_old = _write_cached_backup(cache_dir, "prod_old.dump", "db://proddb")
    prod_new = _write_cached_backup(cache_dir, "prod_new.dump", "db://proddb")
    other = _write_cached_backup(cache_dir, "other.dump", "db://otherdb")
    # Make the other remote's backup the newest overall: remote restore must
    # still pick prod's newest, not the newest cache entry overall.
    now = 1_700_000_000
    os.utime(prod_old, (now - 200, now - 200))
    os.utime(prod_new, (now - 100, now - 100))
    os.utime(other, (now, now))

    result = runner.invoke(restore, ["prod"])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [(prod_new, patched_restore["db_name"], False)]


def test_restore_remote_without_cache_errors(in_project, patched_restore):
    runner = CliRunner()
    runner.invoke(remote, ["add", "prod", "db://proddb"])

    result = runner.invoke(restore, ["prod"])

    assert result.exit_code != 0
    assert "osh db backup prod" in result.output


def test_restore_unknown_name_falls_through(in_project, patched_restore):
    """A non-remote argument still resolves as a path/cache ref."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    cached = _write_cached_backup(cache_dir, "some.dump", "db://x")

    result = CliRunner().invoke(restore, ["cache:some.dump"])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [(cached, patched_restore["db_name"], False)]


def test_restore_never_contacts_external_source(
    in_project, patched_restore, monkeypatch
):
    """`osh db restore` reads only the local cache — no fetching."""
    import urllib.request

    def _boom(*args, **kwargs):
        raise AssertionError("restore must not fetch external sources")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr("osh.plugins.osh_backup.sources.https.urlopen", _boom)

    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    _write_cached_backup(cache_dir, "x.dump", "https://demo.odoo.com?db=prod")

    result = CliRunner().invoke(restore, [])

    assert result.exit_code == 0, result.output


def test_newest_cache_for_remote_not_a_remote(in_project):
    assert newest_cache_for_remote(in_project, "db://proddb") is None


# restore <source-url> ----------------------------------------------------


def test_restore_source_url_picks_newest_matching_cache(in_project, patched_restore):
    """`osh db restore <url>` restores the newest cache entry for that source."""
    cache_dir = in_project / ".osh" / "backups"
    cache_dir.mkdir(parents=True)
    old = _write_cached_backup(
        cache_dir, "old.zip", "https://demo.odoo.com/web?db=prod"
    )
    new = _write_cached_backup(
        cache_dir, "new.zip", "https://demo.odoo.com?db=prod&format=zip"
    )
    other = _write_cached_backup(
        cache_dir, "other.dump", "https://demo.odoo.com?db=other"
    )
    now = 1_700_000_000
    os.utime(old, (now - 200, now - 200))
    os.utime(new, (now - 100, now - 100))
    # Make the other database's backup the newest overall: a source restore
    # must still pick prod's newest, not the newest cache entry overall.
    os.utime(other, (now, now))

    result = CliRunner().invoke(restore, ["https://demo.odoo.com/web?db=prod"])

    assert result.exit_code == 0, result.output
    assert patched_restore["restore"] == [(new, patched_restore["db_name"], False)]


def test_restore_source_url_without_cache_errors(in_project, patched_restore):
    """A recognized source URL with no cached backup fails with a hint."""
    result = CliRunner().invoke(restore, ["https://demo.odoo.com?db=prod"])

    assert result.exit_code != 0
    assert "osh db backup" in result.output


def test_newest_cache_for_source_not_a_source(in_project):
    """Non-source arguments are not treated as backup sources."""
    assert newest_cache_for_source(in_project, "some.dump") is None
    assert newest_cache_for_source(in_project, "cache:1") is None
    assert newest_cache_for_source(in_project, None) is None


def test_deprecated_backup_remote_alias_warns(in_project):
    """`osh backup remote` still works but warns it is deprecated."""
    from osh.plugins.osh_backup.remotes import BackupRemote

    deprecated_remote = handler_group("remote", BackupRemote)

    result = CliRunner().invoke(deprecated_remote, ["add", "prod", "db://proddb"])

    assert result.exit_code == 0, result.output
    assert "'osh backup remote' is deprecated" in result.output
    assert "'osh db remote'" in result.output
    assert get_remotes(in_project) == {"prod": "db://proddb"}

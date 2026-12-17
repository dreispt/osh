"""Regression tests — each case names the bug it protects against."""

import inspect
import json
import os
import re
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from osh.backup_sources import SourceError
from osh.cli import main
from osh.cli_utils import handler_command
from osh.commands.db_cmd import db as db_group
from osh.commands.helpers import Diagnostics
from osh.db import get_project_config, set_project_config
from osh.plugins.osh_backup.backup_cmd import DbGet
from osh.plugins.osh_backup.restore_cmd import DbBackups, DbRestore
from osh.plugins.osh_backup.sources.ssh import SshSource

from .helpers import git, make_bare_repo, make_git_project


def test_explicit_init_binds_runtime_init_options(tmp_path, monkeypatch, user_config):
    """Explicit setup using a stored runtime still binds merged runtime options."""
    target = tmp_path / "fresh"
    target.mkdir()
    (target / ".git").mkdir()
    monkeypatch.chdir(target)
    monkeypatch.setenv("OSH_INIT_VERSION", "19.0")
    user_config.parent.mkdir(parents=True)
    user_config.write_text('[init]\nruntime = "venv"\nedition = "ce"\n')

    from osh.utils.plugin_loader import get_runtime_class

    calls = []
    monkeypatch.setattr(
        get_runtime_class("venv"),
        "init",
        lambda self, target, **kw: calls.append(kw) or True,
    )

    result = CliRunner().invoke(main, ["init", "--yes"])

    assert result.exit_code == 0, result.output
    assert calls and "odoo_source" in calls[0]
    assert get_project_config(target, "run", "runtime") == "venv"


def test_duplicate_module_warning_skips_symlinked_copies(tmp_path, capsys):
    """A module listed twice through a symlink aggregator is not a duplicate.

    Doodba's ``odoo/auto/addons`` links each module into ``custom/src``, so
    discovery found every module in two directories and commands like
    ``osh odoo`` or ``osh db list`` printed hundreds of warnings — one per
    module. The two entries resolve to the same directory and cannot
    diverge; only genuinely different copies should be reported.
    """
    module = tmp_path / "custom" / "src" / "repo" / "l10n_dup"
    module.mkdir(parents=True)
    (module / "__manifest__.py").write_text("{'name': 'x'}\n")
    aggregate = tmp_path / "auto" / "addons"
    aggregate.mkdir(parents=True)
    (aggregate / "l10n_dup").symlink_to(module)

    from osh.utils.odoo_layout import build_addons_paths

    build_addons_paths(tmp_path)

    assert "exists in" not in capsys.readouterr().err


def test_deleted_working_directory_reports_a_clean_error(tmp_path):
    """``osh`` started from a deleted directory fails cleanly.

    Removing a linked worktree while a shell still sits inside it leaves
    ``os.getcwd()`` raising ``FileNotFoundError``; the CLI must report
    that instead of crashing with a raw traceback.
    """
    gone = tmp_path / "gone"
    gone.mkdir()
    code = (
        "import os\n"
        f"os.chdir({str(gone)!r})\n"
        f"os.rmdir({str(gone)!r})\n"
        "from osh.cli import main\n"
        "main(['odoo', '--help'])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "no longer exists" in result.stderr


def test_release_py_version_info_is_parsed_without_executing(tmp_path):
    """Version detection parses ``version_info`` instead of exec'ing the file.

    Odoo's ``release.py`` computes ``version`` from a ``version_info``
    tuple. The file lives in a checkout that may come from an untrusted
    source, so reading it must never execute code.
    """
    release = tmp_path / "odoo" / "odoo" / "release.py"
    release.parent.mkdir(parents=True)
    marker = tmp_path / "executed"
    release.write_text(
        "version_info = (18, 0, 0, FINAL, 0, '')\n"
        f"open({str(marker)!r}, 'w').write('x')\n"
    )

    from osh.utils.version import detect_project_version

    version, _source = detect_project_version(tmp_path)

    assert version == "18.0"
    assert not marker.exists()


def test_export_filestore_never_extracts_link_members(tmp_path, monkeypatch):
    """A filestore tar must not let link members write outside dest_dir.

    ``export_filestore`` extracts the archive produced inside the runtime;
    a corrupted or hostile tar could plant a symlink and then write
    through it. Only regular files and directories are extracted.
    """
    import io
    import tarfile

    from osh import db as db_module

    outside = tmp_path / "outside"
    outside.mkdir()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        link = tarfile.TarInfo("escape")
        link.type = tarfile.SYMTYPE
        link.linkname = str(outside)
        tar.addfile(link)
        payload = b"pwned"
        member = tarfile.TarInfo("escape/pwned.txt")
        member.size = len(payload)
        tar.addfile(member, io.BytesIO(payload))
        ok = tarfile.TarInfo("ok.txt")
        ok.size = 2
        tar.addfile(ok, io.BytesIO(b"ok"))
    tar_bytes = buf.getvalue()

    monkeypatch.setattr(
        db_module, "filestore_path", lambda base, name: "/nonexistent/fs"
    )

    def fake_run(ctx, base, argv, **kwargs):
        kwargs["stdout"].write(tar_bytes)
        kwargs["stdout"].flush()
        return 0, "", ""

    monkeypatch.setattr(db_module, "run_in_runtime", fake_run)

    dest = tmp_path / "dest"
    assert db_module.export_filestore(None, tmp_path, "mydb", dest)

    assert (dest / "ok.txt").read_bytes() == b"ok"
    assert not (outside / "pwned.txt").exists()
    # The payload lands in a real directory, never through the skipped link.
    assert (dest / "escape" / "pwned.txt").read_bytes() == b"pwned"


def test_backup_get_odoosh_rejects_unsafe_backup_name(tmp_path, monkeypatch):
    """``?backup=`` reaches the remote command line — metacharacters refused.

    The name is interpolated into ssh/scp arguments evaluated by the
    remote shell; anything outside a plain filename charset is rejected
    before any command runs.
    """
    monkeypatch.chdir(tmp_path)
    from osh.cli_utils import handler_command
    from osh.plugins.osh_backup.backup_cmd import DbGet

    get = handler_command("get", DbGet)
    result = CliRunner().invoke(
        get,
        [
            "odoosh://123@my-project-master-123.dev.odoo.com?backup=x;id.sql.gz",
            "--dry-run",
        ],
    )

    assert result.exit_code != 0
    assert "Unsafe backup file name" in result.output


def test_update_sources_repairs_legacy_cache_origin(
    tmp_path, tmp_project, patch_cache, monkeypatch
):
    """Clones made through the accidental ``~/.utils.cache/osh`` cache update.

    Osh briefly created central source caches under ``~/.utils.cache/osh``.
    After the cache path was fixed, existing managed clones still had that
    legacy cache as their origin. ``osh init --update-sources`` refreshed only
    the new ``~/.cache/osh`` cache, then resolved branch tips through the
    stale legacy cache, so upstream commits never reached those clones.
    """
    upstream = make_bare_repo(tmp_path, "odoo")
    work = tmp_path / "odoo"
    legacy_cache = tmp_path / "legacy-home" / ".utils.cache" / "osh"
    legacy_cache.mkdir(parents=True)
    monkeypatch.setattr(
        "osh.sources.LEGACY_SOURCE_CACHE_DIR", legacy_cache, raising=False
    )
    legacy_repo = legacy_cache / "odoo.git"
    git(
        tmp_path,
        "clone",
        "--bare",
        "--depth",
        "1",
        "--branch",
        "master",
        f"file://{upstream}",
        str(legacy_repo),
    )
    link = tmp_project / ".osh" / "odoo"
    git(
        tmp_path,
        "clone",
        "--depth",
        "1",
        "--branch",
        "master",
        f"file://{legacy_repo}",
        str(link),
    )
    set_project_config(tmp_project, "init", "version", "master")
    old = _git_out(link, "rev-parse", "HEAD")

    (work / "upstream-commit").write_text("x")
    git(work, "add", "-A")
    git(
        work,
        "commit",
        "-m",
        "upstream-commit",
        env={
            "GIT_AUTHOR_DATE": "2026-10-05T10:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-10-05T10:00:00+00:00",
        },
    )
    git(work, "push", str(upstream), "HEAD:master")
    pushed = _git_out(work, "rev-parse", "HEAD")
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(main, ["init", "--update-sources"])

    assert result.exit_code == 0, result.output
    assert re.search(
        rf"odoo: {re.escape(old[:10])} \(\d{{4}}-\d{{2}}-\d{{2}}T[^)]*\) -> "
        rf"{re.escape(pushed[:10])} \(2026-10-05T10:00:00Z\)",
        result.output,
    )
    assert _git_out(link, "rev-parse", "HEAD") == pushed
    canonical = patch_cache / "odoo.git"
    assert _git_out(canonical, "rev-parse", "master") == pushed
    assert _git_out(link, "remote", "get-url", "origin") == f"file://{canonical}"


def _git_out(repo, *args):
    """Return stdout from a git command in *repo*."""
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


# ---------------------------------------------------------------------------
# Database target safety — specs/db-target-safety.md
#
# Each case pins a user-visible contract from the spec. Database transport
# is faked only at the ``run_in_runtime`` subprocess boundary, so no real
# PostgreSQL is needed; every mutating invocation is recorded in ``writes``
# and asserted on, which is what makes unexpected writes loud.
# ---------------------------------------------------------------------------

db_backup = handler_command("backup", DbGet)
db_restore = handler_command("restore", DbRestore)
db_backups = handler_command("backups", DbBackups)


def _git_show_database(project):
    """Return the parsed ``osh db show --json`` payload."""
    result = CliRunner().invoke(db_group, ["show", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _safety_git_project(tmp_path, monkeypatch):
    """Real git Osh project on the host runtime, with psql unreachable.

    A stub ``psql`` on PATH exits 1 so the existence probe reports "no"
    whether or not a real psql/PostgreSQL exists on the machine.
    """
    project = make_git_project(tmp_path / "project")
    (project / ".osh").mkdir()
    (project / ".osh" / "config.toml").write_text("[run]\nruntime = 'host'\n")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    psql = fakebin / "psql"
    psql.write_text("#!/bin/sh\nexit 1\n")
    psql.chmod(0o755)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(fakebin), os.environ.get("PATH", "")])
    )
    monkeypatch.setenv("PGHOST", str(tmp_path / "no-such-postgres"))
    monkeypatch.chdir(project)
    return project


def _install_fake_pg(
    monkeypatch, *, catalog_present=(), catalog_fail=(), allow_create=False
):
    """Install a strict fake ``osh.db.run_in_runtime``; no real PostgreSQL.

    Returns *writes* — mutating invocations recorded as ``(argv, input)``;
    the assertions on it are what makes an unexpected write loud. Catalog
    existence probes (``psql … -v database_name=NAME``) answer ``t``/``f``
    for *catalog_present* names and fail for *catalog_fail* names.
    ``createdb`` is recorded only when *allow_create*; every other call
    fails the test — ``pytest.fail`` is not caught by Click, so an
    unexpected transport call can never pass as a nonzero exit.
    """
    writes = []

    def fake(ctx, base, argv, **kwargs):
        if argv[0] == "psql":
            for arg in argv[1:]:
                if arg.startswith("database_name="):
                    name = arg.split("=", 1)[1]
                    if name in catalog_fail:
                        return 2, "", f"FATAL: could not probe '{name}'"
                    return 0, "t\n" if name in catalog_present else "f\n", ""
            if "COMMENT ON DATABASE" in (kwargs.get("input") or ""):
                # Staging provenance metadata, not a data write.
                return 0, "", ""
        if allow_create and argv[0] == "createdb":
            writes.append((argv, kwargs.get("input")))
            return 0, "", ""
        pytest.fail(f"Unexpected PostgreSQL/runtime call: {argv!r}")

    monkeypatch.setattr("osh.db.run_in_runtime", fake)
    return writes


def _install_failing_restore_stream(monkeypatch, writes):
    """Fail every streamed dump restore at the ``restore_ops`` seam.

    ``restore_ops`` binds ``run_in_runtime`` at import time, so it needs
    its own patch. Each invocation is recorded into *writes* (same shape
    as the pg fake) and answered with rc 3 — a SQL-error exit — so the
    test exercises the replacement-failure path. Returns the argv list.
    """
    streamed = []

    def fake(ctx, base, argv, **kwargs):
        argv = [str(a) for a in argv]
        streamed.append(argv)
        writes.append((argv, kwargs.get("input")))
        return 3, "", 'ERROR:  syntax error at or near "bogus"'

    monkeypatch.setattr("osh.plugins.osh_backup.restore_ops.run_in_runtime", fake)
    return streamed


def _quiet_restore_diagnostics(monkeypatch):
    """Skip runtime pre-flight diagnostics for ``db restore`` tests."""
    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_cmd.check_run_diagnostics",
        lambda *args, **kwargs: Diagnostics(
            runtime="host", info={}, warnings=[], errors=[]
        ),
    )


def _write_blob(write):
    """Return the searchable text of a recorded write invocation."""
    argv, text = write
    return " ".join(argv) + " " + str(text or "")


def test_db_safety_generated_branch_names_do_not_collide(tmp_path, monkeypatch):
    """``feature/foo`` and ``feature-foo`` must not share a database.

    The generated ``<project>-<branch>`` name is sanitized lossily —
    ``/`` used to collapse to ``-`` — so both branches resolved to the
    same ``project-feature-foo`` database and ``osh db show``/``osh
    odoo`` silently shared one database. ``/`` now encodes as ``--``
    (``project-feature--foo``); only names that still could not be told
    apart get a deterministic ``_osh_<hash>`` suffix, and the plain
    ``feature-foo`` name is unchanged.
    """
    project = _safety_git_project(tmp_path, monkeypatch)
    git(project, "switch", "-c", "feature/foo")
    slash = _git_show_database(project)["database"]
    git(project, "switch", "-c", "feature-foo")
    plain = _git_show_database(project)["database"]

    assert plain == "project-feature-foo"
    assert slash != plain
    assert slash.isascii()
    assert len(slash.encode("ascii")) <= 63


def test_db_safety_long_branch_names_fit_postgres_limit(tmp_path, monkeypatch):
    """Two branches sharing a >63-byte prefix still get distinct databases.

    PostgreSQL truncates identifiers at 63 bytes; generated names that
    differ only past that boundary collided silently. Generated names
    must stay within 63 ASCII bytes and remain distinct.
    """
    project = _safety_git_project(tmp_path, monkeypatch)
    git(project, "switch", "-c", "topic/" + "x" * 70 + "-one")
    db_a = _git_show_database(project)["database"]
    git(project, "switch", "-c", "topic/" + "x" * 70 + "-two")
    db_b = _git_show_database(project)["database"]

    for name in (db_a, db_b):
        assert name.isascii()
        assert len(name.encode("ascii")) <= 63
    assert db_a != db_b


def test_db_safety_explicit_db_mapping_is_preserved(tmp_path, monkeypatch):
    """An explicitly mapped database name is used verbatim.

    Projects that already mapped a branch (``osh db set``) keep that
    mapping — generated-name disambiguation must not rewrite or
    second-guess explicit configuration.
    """
    project = _safety_git_project(tmp_path, monkeypatch)
    git(project, "switch", "-c", "feature/foo")
    set_project_config(project, "db", "feature/foo", "legacy-explicit-db")

    payload = _git_show_database(project)

    assert payload["branch"] == "feature/foo"
    assert payload["database"] == "legacy-explicit-db"


def test_db_safety_backups_reverse_json_id_round_trips(in_project, monkeypatch):
    """``db backups --reverse --json`` ids must select the shown file.

    Cache ids were positional in the *displayed* order: ``--reverse``
    renumbered entries, but ``db restore cache:<id>`` always resolved
    against newest-first order — so the id shown for the oldest backup
    silently restored the newest one instead.
    """
    _quiet_restore_diagnostics(monkeypatch)
    _install_fake_pg(monkeypatch)
    cache = in_project / ".osh" / "backups"
    cache.mkdir(parents=True)
    old = cache / "old.sql"
    new = cache / "new.sql"
    old.write_text("SELECT 1; -- old")
    new.write_text("SELECT 1; -- new")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))
    runner = CliRunner()

    def listed_oldest_id():
        listed = runner.invoke(db_backups, ["--reverse", "--json", "--limit", "1"])
        assert listed.exit_code == 0, listed.output
        entry = json.loads(listed.output)["backups"][0]
        assert entry["filename"] == "old.sql"
        return entry["id"]

    def assert_restore_selects(cache_id, forbidden):
        result = runner.invoke(
            db_restore, [f"cache:{cache_id}", "--dry-run", "--no-neutralize"]
        )
        assert result.exit_code == 0, result.output
        assert str(old) in result.output
        for path in forbidden:
            assert str(path) not in result.output

    assert_restore_selects(listed_oldest_id(), forbidden=(new,))

    # A newer entry must not change what the displayed id selects.
    newer = cache / "newer.sql"
    newer.write_text("SELECT 1; -- newer")
    os.utime(newer, (3_000_000, 3_000_000))
    assert_restore_selects(listed_oldest_id(), forbidden=(new, newer))


def test_backups_list_path_only_entries_without_cache_ids(in_project, monkeypatch):
    """Numeric names and external links remain restorable by path, not by ID."""
    from osh.plugins.osh_backup.cache import write_metadata

    _quiet_restore_diagnostics(monkeypatch)
    _install_fake_pg(monkeypatch)
    cache = in_project / ".osh" / "backups"
    cache.mkdir(parents=True)
    numeric = cache / "12"
    numeric.write_text("SELECT 1;")
    write_metadata(numeric, source="db://prod", format="sql")
    external = in_project / "external.sql"
    external.write_text("SELECT 2;")
    linked = cache / "linked.sql"
    linked.symlink_to(external)
    runner = CliRunner()
    listed = runner.invoke(db_backups, ["--json"])
    assert listed.exit_code == 0, listed.output
    entries = {
        entry["filename"]: entry for entry in json.loads(listed.output)["backups"]
    }
    for path in (numeric, linked):
        entry = entries[path.name]
        assert entry["id"] is None
        assert entry["path"] == str(path)
        restored = runner.invoke(
            db_restore, [entry["path"], "--dry-run", "--no-neutralize"]
        )
        assert restored.exit_code == 0, restored.output


def test_db_safety_numeric_cache_reference_is_rejected(in_project, monkeypatch):
    """``cache:<n>`` positional ids are rejected, not silently re-bound.

    Positional ids changed meaning whenever the cache listing order
    changed (``--reverse``, ``--limit``, new entries). Numeric references
    are refused with instructions to list the cache again; entries are
    selected by ``cache:<filename>``.
    """
    _quiet_restore_diagnostics(monkeypatch)
    _install_fake_pg(monkeypatch)
    cache = in_project / ".osh" / "backups"
    cache.mkdir(parents=True)
    (cache / "dump.sql").write_text("SELECT 1;")

    result = CliRunner().invoke(db_restore, ["cache:1", "--dry-run", "--no-neutralize"])

    assert result.exit_code != 0
    assert "cache" in result.output.lower()


@pytest.mark.parametrize(
    "restore_args,expect_deprecated",
    [
        pytest.param([], True, id="no-argument"),
        pytest.param(["cache:backup with spaces.sql"], True, id="cache-reference"),
        pytest.param(["backup with spaces.sql"], True, id="cache-basename"),
        pytest.param(["prod"], True, id="remote-name"),
        pytest.param(["db://prod"], True, id="remote-url"),
        pytest.param(
            [".osh/backups/backup with spaces.sql"], False, id="explicit-path"
        ),
    ],
)
def test_db_safety_file_first_restore_warns_for_legacy_selectors(
    in_project, monkeypatch, restore_args, expect_deprecated
):
    """File-first restore: legacy selectors resolve but warn with the path.

    ``osh db restore PATH`` is the documented interface. The legacy
    selectors — no argument, ``cache:<filename>``, a remote name or
    source URL, and a bare cache basename — still resolve for this
    phase, but each must warn on stderr (dry runs included) and show
    the shell-quoted ``osh db restore PATH`` spelling for the selected
    file. An explicit path never warns.
    """
    from osh.plugins.osh_backup.cache import write_metadata

    _quiet_restore_diagnostics(monkeypatch)
    _install_fake_pg(monkeypatch)
    set_project_config(in_project, "remote", "prod", "db://prod")
    cache = in_project / ".osh" / "backups"
    cache.mkdir(parents=True)
    dump = cache / "backup with spaces.sql"
    dump.write_text("SELECT 1;")
    write_metadata(dump, source="db://prod", format="sql")

    runner_options = (
        {"mix_stderr": False}
        if "mix_stderr" in inspect.signature(CliRunner).parameters
        else {}
    )
    result = CliRunner(**runner_options).invoke(
        db_restore, [*restore_args, "--dry-run", "--no-neutralize"]
    )

    assert result.exit_code == 0, result.output + result.stderr
    # Every spelling resolves the same cached file.
    assert str(dump) in result.stderr
    if expect_deprecated:
        assert "deprecated" in result.stderr.lower()
        assert shlex.join(["osh", "db", "restore", str(dump)]) in result.stderr
    else:
        assert "deprecated" not in result.stderr.lower()


def _fake_ssh_fetch(monkeypatch, behavior):
    """Replace ``SshSource.fetch`` at the provider boundary.

    *behavior(output, dry_run=)* stands in for the scp call; ``output``
    is whatever path the command asked the source to write. Returns the
    recorded invocations.
    """
    calls = []

    def fake_fetch(self, output, *, dry_run=False):
        calls.append({"output": Path(output), "dry_run": dry_run})
        behavior(Path(output), dry_run=dry_run)

    monkeypatch.setattr(SshSource, "fetch", fake_fetch)
    return calls


@pytest.mark.parametrize("location", ["cache", "explicit-outside-cache"])
def test_backup_publish_failed_fetch_leaves_no_partial(
    in_project, monkeypatch, tmp_path, location
):
    """A failed download leaves no partial backup at the destination.

    ``osh db backup`` fetched straight into the destination path, so an
    interrupted source left a truncated file behind — inside the cache
    it was only removed by a narrow cleanup, and outside the cache
    nothing removed it at all. Fetches must stage to a private temporary
    file and publish only completed backups; a failure removes just the
    temporary file.
    """
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    output = None if location == "cache" else str(downloads / "backup.sql.gz")

    def fail_fetch(output, *, dry_run):
        Path(output).write_bytes(b"PARTIAL")
        raise SourceError("scp failed")

    calls = _fake_ssh_fetch(monkeypatch, fail_fetch)

    args = ["ssh://user@myhost/var/backups/odoo.sql.gz"]
    if output is not None:
        args.append(output)
    result = CliRunner().invoke(db_backup, args)

    assert result.exit_code != 0
    assert len(calls) == 1
    if location == "cache":
        cache_dir = in_project / ".osh" / "backups"
        leftovers = list(cache_dir.iterdir()) if cache_dir.exists() else []
    else:
        leftovers = list(downloads.iterdir())
    assert leftovers == []


@pytest.mark.parametrize("location", ["cache", "outside-cache"])
def test_backup_publish_refuses_to_replace_existing_output(
    in_project, monkeypatch, tmp_path, location
):
    """An explicit OUTPUT that already exists is refused before fetching.

    ``osh db backup SOURCE OUT`` fetched straight over OUT, destroying
    whatever was there. An occupied destination is an error — the fetch
    must not even start, and no metadata may be written for it.
    """
    if location == "cache":
        target = in_project / ".osh" / "backups" / "existing.sql.gz"
    else:
        target = tmp_path / "downloads" / "existing.sql.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"ORIGINAL")

    def winning_fetch(output, *, dry_run):
        Path(output).write_bytes(b"\x00\x01FETCHED")

    calls = _fake_ssh_fetch(monkeypatch, winning_fetch)

    result = CliRunner().invoke(
        db_backup, ["ssh://user@myhost/var/backups/odoo.sql.gz", str(target)]
    )

    assert result.exit_code != 0
    assert target.is_file() and target.read_bytes() == b"ORIGINAL"
    assert calls == []
    assert not Path(str(target) + ".meta.json").exists()


def test_backup_publish_format_rename_never_replaces_existing(in_project, monkeypatch):
    """Format detection picks the final name — that name is protected too.

    A fetch detected as ``dump`` publishes under ``.dump`` even when the
    requested output ended ``.sql``. An existing ``.dump`` at the
    normalized destination is an occupied path: the publish must fail,
    leaving the competitor byte-identical and no ``.sql`` partial or
    metadata sidecar behind.
    """
    cache = in_project / ".osh" / "backups"
    cache.mkdir(parents=True)
    competitor = cache / "detectme.dump"
    competitor.write_bytes(b"COMPETITOR")

    def pgdump_fetch(output, *, dry_run):
        Path(output).write_bytes(b"PGDMP" + b"\x00" * 100)

    _fake_ssh_fetch(monkeypatch, pgdump_fetch)

    result = CliRunner().invoke(
        db_backup,
        [
            "ssh://user@myhost/var/backups/odoo.sql",
            str(cache / "detectme.sql"),
        ],
    )

    assert result.exit_code != 0
    assert competitor.is_file() and competitor.read_bytes() == b"COMPETITOR"
    assert sorted(p.name for p in cache.iterdir()) == ["detectme.dump"]


@pytest.mark.parametrize(
    "fetch_fails", [True, False], ids=["fetch-error", "publish-collision"]
)
def test_backup_publish_failure_preserves_racing_destination(
    in_project, monkeypatch, fetch_fails
):
    """A destination created mid-fetch is never removed or overwritten.

    Another writer can create the final cache path while the download
    is in flight — before a failing fetch cleans up, or before a
    successful one publishes. Cleanup removes only the temporary file:
    the racing file keeps its bytes and gets no metadata sidecar.
    """
    cache = in_project / ".osh" / "backups"
    cache.mkdir(parents=True)
    final = cache / "racing.sql.gz"

    def racing_fetch(output, *, dry_run):
        Path(output).write_bytes(b"\x00\x01PARTIAL")
        final.write_bytes(b"COMPETITOR")
        if fetch_fails:
            raise SourceError("scp failed")

    _fake_ssh_fetch(monkeypatch, racing_fetch)

    result = CliRunner().invoke(
        db_backup,
        ["ssh://user@myhost/var/backups/odoo.sql.gz", str(final)],
    )

    assert result.exit_code != 0
    assert final.is_file() and final.read_bytes() == b"COMPETITOR"
    assert sorted(p.name for p in cache.iterdir()) == ["racing.sql.gz"]


@pytest.mark.parametrize("output_kind", ["explicit-dir", "default-cache"])
def test_backup_publish_dry_run_creates_nothing(
    in_project, monkeypatch, tmp_path, output_kind
):
    """``--dry-run`` creates no directories and writes no metadata.

    Output resolution used to ``mkdir`` the destination directory and
    record cache metadata even in dry-run — a preview that writes.
    The provider still sees ``dry_run=True`` so it can print the command
    it would run.
    """
    if output_kind == "explicit-dir":
        target_dir = tmp_path / "new-downloads"
        output = str(target_dir) + "/"
    else:
        target_dir = in_project / ".osh" / "backups"
        output = None

    def dry_fetch(output, *, dry_run):
        assert dry_run

    calls = _fake_ssh_fetch(monkeypatch, dry_fetch)

    args = ["ssh://user@myhost/var/backups/odoo.sql.gz"]
    if output is not None:
        args.append(output)
    args.append("--dry-run")
    result = CliRunner().invoke(db_backup, args)

    assert result.exit_code == 0, result.output
    assert len(calls) == 1 and calls[0]["dry_run"] is True
    assert not target_dir.exists()
    assert not list(in_project.rglob("*.meta.json"))


@pytest.fixture
def zip_backup_missing_dump_sql(tmp_path):
    """A real ZIP backup archive that contains no ``dump.sql``."""
    path = tmp_path / "filestore-only.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("filestore/ab/cd/file.txt", "data")
        zf.writestr("manifest.json", "{}")
    return path


def test_db_safety_restore_dry_run_rejects_zip_without_dump_sql(
    in_project, monkeypatch, zip_backup_missing_dump_sql
):
    """``--dry-run`` preflights ZIP contents: ``dump.sql`` is required.

    Restore tool selection trusted the ``.zip`` suffix; a ZIP without
    ``dump.sql`` only failed deep inside the real restore — after the
    target database had already been dropped.
    """
    _quiet_restore_diagnostics(monkeypatch)
    writes = _install_fake_pg(monkeypatch)

    result = CliRunner().invoke(
        db_restore,
        [str(zip_backup_missing_dump_sql), "--dry-run", "--no-neutralize"],
    )

    assert result.exit_code != 0
    assert writes == []


def test_db_safety_db_show_reports_unreachable_probe_as_null(
    tmp_project, in_project, monkeypatch
):
    """``db show --json`` reports an unreachable probe as ``exists: null``.

    Existence used to be a boolean: a failed connectivity probe was
    indistinguishable from "database absent", so ``exists: false`` was
    reported for a database that might well exist. Unknown is ``null``.
    """
    monkeypatch.setattr(
        "osh.db.run_in_runtime",
        lambda *args, **kwargs: (2, "", "FATAL: connection refused"),
    )

    result = CliRunner().invoke(db_group, ["show", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["database"] == "project-default"
    assert payload["exists"] is None


def test_db_safety_db_copy_fails_closed_when_target_probe_fails(
    in_project, monkeypatch
):
    """``db copy`` must not drop/copy when the target's existence is unknown.

    The copy path interpreted "cannot probe" as "does not exist" and
    proceeded to drop and recreate the target — even with ``--force``.
    A failed probe is *unknown*, and copy/drop/restore fail closed on
    unknown, even with ``--force``.
    """
    source, target = "srcdb", "tgtdb"
    writes = _install_fake_pg(
        monkeypatch,
        catalog_present={source, "postgres", "template1"},
        catalog_fail={target},
    )

    result = CliRunner().invoke(db_group, ["copy", source, target, "--force"])

    assert result.exit_code != 0
    assert target in result.output
    assert "Could not determine" in result.output
    assert writes == [], f"unexpected writes: {writes}"


def test_db_safety_restore_preview_never_prompts_for_existing_target(
    in_project, monkeypatch
):
    """``--dry-run`` previews an existing-target restore without asking.

    A preview must not request overwrite permission: it reports the
    resolved backup and target — including when the target exists — and
    changes nothing.
    """
    target = "restore-target"
    _quiet_restore_diagnostics(monkeypatch)
    writes = _install_fake_pg(monkeypatch, catalog_present={target})
    set_project_config(in_project, "db", "default", target)
    dump = in_project / "dump.sql"
    dump.write_text("SELECT 1;")

    monkeypatch.setenv("OSH_NO_INPUT", "1")
    result = CliRunner().invoke(db_restore, [str(dump), "--dry-run", "--no-neutralize"])

    assert result.exit_code == 0, result.output
    assert "dump.sql" in result.output
    assert target in result.output
    assert writes == [], f"unexpected writes: {writes}"


def test_db_safety_failed_restore_writes_only_to_staging(
    in_project, monkeypatch, tmp_path
):
    """A failed replacement restore leaves the live target untouched.

    Restoring over an existing database used to ``dropdb`` the live
    target first, then restore into it — a failed import destroyed the
    only copy. The restore now stages into ``osh-restore-*`` and only
    promotes after the dump and neutralize succeed; on failure nothing
    outside staging may be written.
    """
    from osh import db as db_helpers

    target = "restore-target"
    data_dir = tmp_path / "odoo-data"
    filestore = data_dir / "filestore"
    live_store = filestore / target
    live_store.mkdir(parents=True)
    attachment = live_store / "attachment"
    attachment.write_text("original attachment")
    (in_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    real_runtime = db_helpers.run_in_runtime
    _quiet_restore_diagnostics(monkeypatch)
    writes = _install_fake_pg(monkeypatch, catalog_present={target}, allow_create=True)
    fake_pg = db_helpers.run_in_runtime

    def runtime(ctx, base, argv, **kwargs):
        if argv[0] == "sh" and any(
            Path(arg).is_relative_to(filestore) for arg in argv[1:]
        ):
            return real_runtime(ctx, base, argv, **kwargs)
        if argv[0] == "dropdb":
            writes.append((argv, kwargs.get("input")))
            return 0, "", ""
        return fake_pg(ctx, base, argv, **kwargs)

    monkeypatch.setattr(db_helpers, "run_in_runtime", runtime)
    streamed = _install_failing_restore_stream(monkeypatch, writes)
    set_project_config(in_project, "db", "default", target)
    dump = in_project / "dump.sql"
    dump.write_text(
        "CREATE TABLE db_safety_smoke(id int);\n"
        "INSERT INTO db_safety_smoke VALUES (1);\n"
    )

    result = CliRunner().invoke(db_restore, [str(dump), "--force", "--no-neutralize"])

    assert result.exit_code != 0
    blobs = [_write_blob(write) for write in writes]
    assert not any(target in blob for blob in blobs), writes
    assert any("osh-restore-" in blob for blob in blobs), writes
    assert all("osh-restore-" in blob and target not in blob for blob in blobs), writes
    # The staging restore must run psql with the fail-fast flag, or SQL
    # errors cannot abort the import.
    assert any("ON_ERROR_STOP=1" in " ".join(argv) for argv in streamed)
    assert attachment.read_text() == "original attachment"
    assert list(filestore.iterdir()) == [live_store]


# ---------------------------------------------------------------------------
# ``osh test --dropdb`` target safety
# ---------------------------------------------------------------------------


def _record_test_side_effects(monkeypatch):
    """Record ``drop_db`` calls and ``OdooRun`` runs; execute neither.

    Returns ``(dropped, odoo_runs)``: *dropped* collects the database name
    handed to ``osh.plugins.osh_test.commands.drop_db`` and *odoo_runs*
    collects the params of each ``OdooRun`` construction.
    """
    dropped = []

    def fake_drop(base, db_name, ctx=None):
        dropped.append(db_name)

    odoo_runs = []

    class FakeOdooRun:
        def __init__(self, ctx, **params):
            self.params = params

        def run(self):
            odoo_runs.append(self.params)

    monkeypatch.setattr("osh.plugins.osh_test.commands.drop_db", fake_drop)
    monkeypatch.setattr("osh.plugins.osh_test.commands.OdooRun", FakeOdooRun)
    return dropped, odoo_runs


def test_oshtest_dropdb_refuses_implicit_existing_target(in_project, monkeypatch):
    """``osh test --dropdb`` cannot prove a generated name is its own.

    The implicit ``<project>-<branch>_oshtest`` target exists, but a
    generated name is not proof of ownership — it could be a database the
    user mapped for real work. ``--dropdb`` must require an explicit
    ``--db NAME`` and name both the flag and the resolved target. Both
    the legacy ``-test`` and current ``_oshtest`` spellings count as
    present so the guard — not the resolved name — decides the outcome.
    """
    _install_fake_pg(
        monkeypatch,
        catalog_present={"project-default-test", "project-default_oshtest"},
    )
    dropped, odoo_runs = _record_test_side_effects(monkeypatch)

    result = CliRunner().invoke(main, ["test", "example", "--dropdb"])

    assert result.exit_code != 0
    assert "--db" in result.output
    assert "project-default_oshtest" in result.output
    assert dropped == []
    assert odoo_runs == []


@pytest.mark.parametrize(
    "probe,cli_args,want",
    [
        pytest.param(
            {},
            [],
            {"ok": True, "dropped": [], "odoo": 2},
            id="absent-implicit-target",
        ),
        pytest.param(
            {"catalog_present": {"chosen"}},
            ["--db", "chosen"],
            {"ok": True, "dropped": ["chosen"], "odoo": 2},
            id="explicit-existing-target",
        ),
        pytest.param(
            {"catalog_fail": {"chosen"}},
            ["--db", "chosen"],
            {"ok": False, "dropped": [], "odoo": 0},
            id="explicit-unknown-target",
        ),
    ],
)
def test_oshtest_dropdb_only_drops_a_provably_owned_target(
    in_project, monkeypatch, probe, cli_args, want
):
    """``--dropdb`` drops only an explicitly named, confirmed-existing db.

    A generated name alone never authorizes a drop: a confirmed-absent
    implicit target installs fresh without ``dropdb``, an explicit ``--db``
    that exists drops exactly that database, and an unreachable catalog
    fails closed before any drop or Odoo run.
    """
    _install_fake_pg(monkeypatch, **probe)
    dropped, odoo_runs = _record_test_side_effects(monkeypatch)

    result = CliRunner().invoke(main, ["test", "example", "--dropdb", *cli_args])

    if want["ok"]:
        assert result.exit_code == 0, result.output
    else:
        assert result.exit_code != 0
    assert dropped == want["dropped"]
    assert len(odoo_runs) == want["odoo"]

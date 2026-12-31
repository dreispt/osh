"""Regression tests for the "Restore Staging Cleanup" spec contract.

A failed replacement restore drops only the staging database it created
(never the live target) unless ``--keep-staging``; ``osh db
restore-cleanup`` previews and removes only confirmed
``osh-restore-<32 lowercase hex>`` candidates interactively.
"""

import re
import uuid
import zipfile
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from osh.cli import main
from osh.commands.helpers import Diagnostics
from osh.db import set_project_config

STAGE_A = "osh-restore-" + "a" * 32
STAGE_B = "osh-restore-" + "b" * 32
STAGE_DB_ONLY = "osh-restore-" + "9" * 32
STAGE_FS_ONLY = "osh-restore-" + "f" * 32
RECOVERY_DB = "osh-recovery-" + "c" * 32
TARGET_DB = "restore-target"
OTHER_DB = "other-db"
SLUGGED_A = "osh-restore-project-" + "7" * 32
MALFORMED = (
    "osh-restore-xyz",
    "osh-restore-" + "d" * 31,
    "osh-restore-" + "e" * 33,
    "osh-restore-" + "g" * 32,
    "osh-restore-project-" + "d" * 31,
)


class _FakePg:
    """Stateful PostgreSQL fake at the host-runtime process boundary.

    Answers only the ``psql``/``createdb``/``dropdb`` shapes ``osh.db``
    issues — ``psql -l``, the ``database_name`` EXISTS probe, ``SELECT 1``,
    the rename transaction, create/drop — and raises on anything else.
    Every non-PostgreSQL command runs for real.
    """

    def __init__(self):
        self.databases = {"postgres", "template1"}
        self.created, self.dropped, self.promotions = [], [], []
        self.comments = {}
        self.promote_rc, self.promote_stderr = 0, ""
        self.fail_create, self.fail_drop = (), ()
        self._real = None

    def run_subprocess(self, args, **kwargs):
        argv = [str(a) for a in args]
        tool = Path(argv[0]).name if argv else ""
        if tool == "psql":
            return self._psql(argv, kwargs)
        if tool == "createdb":
            return self._createdb(argv[-1], kwargs.get("text", True))
        if tool == "dropdb":
            return self._dropdb(argv[-1], kwargs.get("text", True))
        return self._real(args, **kwargs)

    @staticmethod
    def _pack(rc, out="", err="", text=True):
        if not text:
            out = out.encode() if isinstance(out, str) else out
            err = err.encode() if isinstance(err, str) else err
        return rc, out, err

    def _psql(self, argv, kwargs):
        text = kwargs.get("text", True)

        def pack(rc, out="", err=""):
            return self._pack(rc, out, err, text)

        variables = {}
        for i, arg in enumerate(argv[:-1]):
            if arg == "-v" and "=" in argv[i + 1]:
                key, value = argv[i + 1].split("=", 1)
                variables[key] = value
        sql = kwargs.get("input") or ""
        if "-c" in argv:
            sql = argv[argv.index("-c") + 1]
        if "-l" in argv:
            return pack(0, self._list())
        if "database_name" in variables:
            return pack(
                0, "t\n" if variables["database_name"] in self.databases else "f\n"
            )
        if "ALTER DATABASE" in sql and "RENAME" in sql:
            return self._promote(variables, pack)
        if "COMMENT ON DATABASE" in sql:
            self.comments[variables["db"]] = variables["comment"]
            return pack(0)
        if "obj_description" in sql:
            rows = "".join(f"{n}\t{c}\n" for n, c in sorted(self.comments.items()))
            return pack(0, rows)
        if "SELECT 1" in sql:
            return pack(0, "1\n")
        raise AssertionError(f"unexpected psql call: {argv}")

    def _list(self):
        rows = "\n".join(f"{n} |" for n in sorted(self.databases))
        return f"List of databases\n-+-\n{rows}\n"

    def _promote(self, variables, pack):
        names = tuple(variables[key] for key in ("target", "staging", "recovery"))
        self.promotions.append(names)
        if self.promote_rc != 0:
            return pack(self.promote_rc, "", self.promote_stderr)
        target, staging, recovery = names
        self.databases -= {target, staging}
        self.databases |= {recovery, target}
        return pack(0)

    def _createdb(self, name, text):
        self.created.append(name)
        if name in self.databases or name.startswith(self.fail_create):
            return self._pack(1, "", "already exists", text)
        self.databases.add(name)
        return self._pack(0, "", "", text)

    def _dropdb(self, name, text):
        self.dropped.append(name)
        if name.startswith(self.fail_drop):
            return self._pack(1, "", "is being accessed", text)
        if name not in self.databases:
            return self._pack(1, "", "does not exist", text)
        self.databases.discard(name)
        return self._pack(0, "", "", text)


@pytest.fixture
def pg_env(monkeypatch, tmp_path, in_project):
    """Project whose PostgreSQL tools are faked; filestore stays real."""
    from osh import runtimes

    data_dir = tmp_path / "odoo-data"
    filestore = data_dir / "filestore"
    filestore.mkdir(parents=True)
    (in_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    pg = _FakePg()
    pg._real = runtimes.run_subprocess
    pg.project, pg.data_dir, pg.filestore = in_project, data_dir, filestore
    monkeypatch.setattr(runtimes, "run_subprocess", pg.run_subprocess)
    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_cmd.check_run_diagnostics",
        lambda *a, **k: Diagnostics(runtime="host", info={}, warnings=[], errors=[]),
    )
    return pg


def _mkstore(env, name):
    store = env.filestore / name
    store.mkdir()
    (store / "p.txt").write_text(f"payload-{name}")


def _seed_target(env):
    """Existing target and unrelated db, each with a filestore payload."""
    env.databases.update({TARGET_DB, OTHER_DB})
    for name in (TARGET_DB, OTHER_DB):
        _mkstore(env, name)
    set_project_config(env.project, "db", "default", TARGET_DB)


def _import_stub(monkeypatch, env, fail=None):
    """Stub the dump import; it leaves a payload in ``filestore/<db>``."""
    writes = []

    def restore_dump(base, dump_path, db_name, **kwargs):
        store = env.filestore / db_name
        store.mkdir(parents=True, exist_ok=True)
        (store / "p.txt").write_text("restored")
        writes.append(db_name)
        if fail is not None:
            raise fail

    monkeypatch.setattr("osh.plugins.osh_backup.restore_ops.restore_dump", restore_dump)
    return writes


def _promote_recorder(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_ops.promote_restore",
        lambda *a, **k: calls.append(a),
    )
    return calls


def _backup(tmp_path):
    """A real Odoo-style zip backup: ``dump.sql`` plus a filestore payload."""
    path = tmp_path / "backup.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("dump.sql", "CREATE TABLE t(id int);\n")
        zf.writestr("filestore/aa/bb/a.txt", "attachment-bytes")
    return path


def _run(pg_env, monkeypatch, tmp_path, fail=None, extra=(), skip_neutralize=True):
    """Seed an existing-target restore, run it, return (result, writes)."""
    _seed_target(pg_env)
    writes = _import_stub(monkeypatch, pg_env, fail=fail)
    flags = ["--no-neutralize"] if skip_neutralize else []
    result = CliRunner().invoke(
        main,
        ["db", "restore", str(_backup(tmp_path)), "--force", *flags, *extra],
    )
    return result, writes


def _state(env):
    return (
        set(env.databases),
        {p.name for p in env.filestore.iterdir()},
        list(env.dropped),
    )


def _assert_bystanders(env, gone):
    """Target and unrelated db keep database and filestore; no leftovers."""
    assert {TARGET_DB, OTHER_DB} <= env.databases and gone not in env.databases
    for name in (TARGET_DB, OTHER_DB):
        payload = env.filestore / name / "p.txt"
        assert payload.read_text() == f"payload-{name}"
    assert not list(env.filestore.glob("osh-*"))


# Staging failure ---------------------------------------------------------


@pytest.mark.parametrize(
    "failure,expected",
    [
        (click.ClickException("import failed"), "import failed"),
        (KeyboardInterrupt(), "Aborted"),
    ],
    ids=["error", "interrupt"],
)
def test_failed_restore_drops_only_its_staging(
    pg_env, monkeypatch, tmp_path, failure, expected
):
    """A failed import/interrupt drops only the staging it created."""
    promoted = _promote_recorder(monkeypatch)
    result, writes = _run(pg_env, monkeypatch, tmp_path, fail=failure)
    assert result.exit_code != 0 and expected in result.output
    (staging,) = writes
    assert re.fullmatch(r"osh-restore-project-[0-9a-f]{32}", staging)
    assert pg_env.created == [staging] == pg_env.dropped
    _assert_bystanders(pg_env, staging)
    assert promoted == []


def test_keep_staging_preserves_failed_staging(pg_env, monkeypatch, tmp_path):
    """``--keep-staging`` keeps the failed staging db and filestore."""
    _promote_recorder(monkeypatch)
    result, writes = _run(
        pg_env,
        monkeypatch,
        tmp_path,
        fail=click.ClickException("import failed"),
        extra=("--keep-staging",),
    )
    assert result.exit_code != 0 and "import failed" in result.output
    (staging,) = writes
    assert staging in result.output
    assert staging in pg_env.databases and pg_env.dropped == []
    assert (pg_env.filestore / staging / "p.txt").exists()
    assert (pg_env.filestore / TARGET_DB / "p.txt").exists()


def test_failed_staging_create_never_drops_the_name(pg_env, monkeypatch, tmp_path):
    """A staging name that could not be created is never dropped."""
    pg_env.fail_create = ("osh-restore-",)
    _promote_recorder(monkeypatch)
    result, writes = _run(pg_env, monkeypatch, tmp_path)
    assert result.exit_code != 0
    (staging,) = pg_env.created
    assert staging in result.output and writes == []
    assert pg_env.dropped == [] and staging not in pg_env.databases
    assert not (pg_env.filestore / staging).exists()
    assert (pg_env.filestore / TARGET_DB / "p.txt").exists()


def test_failed_staging_drop_keeps_the_filestore(pg_env, monkeypatch, tmp_path):
    """A failed staging drop keeps files and reports both failures."""
    pg_env.fail_drop = ("osh-restore-",)
    _promote_recorder(monkeypatch)
    result, writes = _run(
        pg_env, monkeypatch, tmp_path, fail=click.ClickException("import failed")
    )
    assert result.exit_code != 0 and "import failed" in result.output
    (staging,) = writes
    assert set(pg_env.dropped) == {staging}
    assert staging in pg_env.databases
    assert (pg_env.filestore / staging / "p.txt").exists()
    assert staging in result.output
    assert any(w in result.output.lower() for w in ("drop", "clean", "remov"))
    assert (pg_env.filestore / TARGET_DB / "p.txt").exists()


def test_failed_neutralization_also_cleans_staging(pg_env, monkeypatch, tmp_path):
    """A neutralization failure cleans staging like an import failure."""

    def fail_neutralize(self):
        raise click.ClickException("neutralize failed")

    monkeypatch.setattr(
        "osh.plugins.osh_backup.restore_cmd.DbRestore.neutralize", fail_neutralize
    )
    _promote_recorder(monkeypatch)
    result, writes = _run(pg_env, monkeypatch, tmp_path, skip_neutralize=False)
    assert result.exit_code != 0 and "neutralize failed" in result.output
    (staging,) = writes
    assert pg_env.dropped == [staging] and staging not in pg_env.databases
    _assert_bystanders(pg_env, staging)


def test_staging_database_records_provenance_comment(pg_env, monkeypatch, tmp_path):
    """A restore comments its staging db with target, project and time."""
    result, writes = _run(pg_env, monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    (staging,) = writes
    comment = pg_env.comments.get(staging)
    assert comment is not None
    assert TARGET_DB in comment and str(pg_env.project) in comment


def test_staging_filestore_collision_stops_restore(pg_env, monkeypatch, tmp_path):
    """A pre-existing staging filestore path stops the restore first."""
    fixed = uuid.UUID("0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
    store = pg_env.filestore / f"osh-restore-project-{fixed.hex}"
    store.mkdir()
    (store / "payload.txt").write_text("someone-else")
    _promote_recorder(monkeypatch)
    result, writes = _run(pg_env, monkeypatch, tmp_path)
    staging = f"osh-restore-project-{fixed.hex}"
    assert result.exit_code != 0 and staging in result.output
    assert writes == []
    assert (store / "payload.txt").read_text() == "someone-else"
    assert (pg_env.filestore / TARGET_DB / "p.txt").exists()


@pytest.mark.parametrize("flags", [(), ("--force", "--allow-linked-filestore")])
def test_zip_restore_refuses_to_replace_shared_store_without_database(
    pg_env, monkeypatch, tmp_path, flags
):
    """A linked copy keeps its attachments when its source database is gone."""
    _seed_target(pg_env)
    pg_env.databases.remove(TARGET_DB)
    link = pg_env.filestore / "linked-copy"
    link.symlink_to(TARGET_DB, target_is_directory=True)
    writes = _import_stub(monkeypatch, pg_env)
    result = CliRunner().invoke(
        main, ["db", "restore", str(_backup(tmp_path)), "--no-neutralize", *flags]
    )
    assert result.exit_code != 0, result.output
    assert "linked-copy" in result.output
    assert pg_env.created == [] and writes == []
    assert (link / "p.txt").read_text() == f"payload-{TARGET_DB}"


@pytest.mark.parametrize("choice", ["accept", "decline", "force", "preview"])
def test_database_only_refresh_keeps_shared_filestore(
    pg_env, monkeypatch, tmp_path, choice
):
    """Refreshing a database from SQL leaves shared attachments in place."""
    _seed_target(pg_env)
    target_store = pg_env.filestore / TARGET_DB
    linked_store = pg_env.filestore / "linked-copy"
    linked_store.symlink_to(TARGET_DB, target_is_directory=True)
    dump = tmp_path / "backup.sql"
    dump.write_text("SELECT 1;\n")
    imported = []

    def import_sql(base, dump_path, db_name, *, dry_run=False, **kwargs):
        if not dry_run:
            imported.append(db_name)

    monkeypatch.setattr("osh.plugins.osh_backup.restore_ops.restore_dump", import_sql)
    interactive = choice in ("accept", "decline")
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: interactive)
    args = ["db", "restore", str(dump), "--no-neutralize"]
    if choice == "force":
        args.append("--force")
    elif choice == "preview":
        args.append("--dry-run")
    result = CliRunner().invoke(
        main,
        args,
        input={"accept": "y\n", "decline": "n\n"}.get(choice),
        env={"OSH_NO_INPUT": "0" if interactive else "1"},
    )
    assert result.exit_code == (1 if choice == "decline" else 0), result.output
    assert "existing filestore" in result.output
    assert "attachments" in result.output
    assert result.output.count("[y/N]") == int(interactive)
    assert (target_store / "p.txt").read_text() == f"payload-{TARGET_DB}"
    assert linked_store.readlink() == Path(TARGET_DB)
    assert (linked_store / "p.txt").read_text() == f"payload-{TARGET_DB}"
    assert not list(pg_env.filestore.glob("osh-recovery-*"))
    assert not pg_env.dropped
    if choice in ("accept", "force"):
        (stage,) = imported
        ((target, promoted, recovery),) = pg_env.promotions
        assert (target, promoted) == (TARGET_DB, stage)
        assert recovery.startswith("osh-recovery-")
        assert {TARGET_DB, recovery} <= pg_env.databases
        assert stage not in pg_env.databases
    else:
        assert not imported and not pg_env.created and not pg_env.promotions


def test_promotion_failure_keeps_staging_and_reports_names(
    pg_env, monkeypatch, tmp_path
):
    """A failed promotion keeps staging/payload, names all three dbs."""
    pg_env.promote_rc = 3
    pg_env.promote_stderr = 'ERROR: could not rename database "restore-target"'
    result, writes = _run(pg_env, monkeypatch, tmp_path)
    assert result.exit_code != 0
    (staging,) = writes
    recovery = re.search(r"osh-recovery-project-[0-9a-f]{32}", result.output)
    assert recovery and TARGET_DB in result.output and staging in result.output
    assert pg_env.promotions == [(TARGET_DB, staging, recovery.group(0))]
    assert staging in pg_env.databases and pg_env.dropped == []
    assert (pg_env.filestore / staging / "p.txt").exists()
    payload = pg_env.filestore / TARGET_DB / "p.txt"
    assert payload.read_text() == f"payload-{TARGET_DB}"
    assert not list(pg_env.filestore.glob("osh-recovery-*"))
    assert not any(n.startswith("osh-recovery-") for n in pg_env.databases)


# restore-cleanup ---------------------------------------------------------


def _seed_candidates(env):
    """Catalog + filestore candidates of every shape, plus exclusions."""
    env.databases.update(
        {TARGET_DB, OTHER_DB, STAGE_A, STAGE_B, STAGE_DB_ONLY, RECOVERY_DB, *MALFORMED}
    )
    for name in (
        TARGET_DB,
        OTHER_DB,
        STAGE_A,
        STAGE_B,
        STAGE_FS_ONLY,
        RECOVERY_DB,
        *MALFORMED,
    ):
        _mkstore(env, name)
    set_project_config(env.project, "db", "default", TARGET_DB)


def _cleanup(*args, **kwargs):
    return CliRunner().invoke(main, ["db", "restore-cleanup", *args], **kwargs)


def _confirm(monkeypatch, name, answer):
    """Answer *answer* at an interactive, input-enabled confirmation."""
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: True)
    return _cleanup(name, input=answer, env={"OSH_NO_INPUT": "0"})


def test_cleanup_preview_lists_only_candidates(pg_env):
    """No args previews catalog+filestore union, strict hex format only."""
    _seed_candidates(pg_env)
    before = _state(pg_env)
    result = _cleanup()
    assert result.exit_code == 0, result.output
    for name in (STAGE_A, STAGE_B, STAGE_DB_ONLY, STAGE_FS_ONLY):
        assert name in result.output
    for name in (RECOVERY_DB, *MALFORMED):
        assert name not in result.output
    assert pg_env.created == [] and _state(pg_env) == before
    locks = pg_env.data_dir / ".osh-restore-locks"
    assert not locks.exists() or not list(locks.iterdir())
    result = _cleanup(env={"OSH_NO_INPUT": "1"})
    assert result.exit_code == 0 and STAGE_A in result.output


def test_cleanup_preview_attributes_candidates(pg_env):
    """Slugged names list as candidates; comments name target and origin."""
    _seed_candidates(pg_env)
    pg_env.databases.add(SLUGGED_A)
    pg_env.comments[SLUGGED_A] = (
        f"osh restore staging of '{TARGET_DB}' from project "
        f"{pg_env.project} created 2026-12-16T18:00:00+00:00"
    )
    before = _state(pg_env)
    result = _cleanup()
    assert result.exit_code == 0, result.output
    line = next(ln for ln in result.output.splitlines() if SLUGGED_A in ln)
    assert TARGET_DB in line and str(pg_env.project) in line
    assert _state(pg_env) == before


def test_cleanup_removes_project_slugged_candidate(pg_env, monkeypatch):
    """New-format staging names with a project slug are removable."""
    _seed_candidates(pg_env)
    pg_env.databases.add(SLUGGED_A)
    _mkstore(pg_env, SLUGGED_A)
    result = _confirm(monkeypatch, SLUGGED_A, "y\n")
    assert result.exit_code == 0, result.output
    assert SLUGGED_A not in pg_env.databases
    assert set(pg_env.dropped) == {SLUGGED_A}
    assert not (pg_env.filestore / SLUGGED_A).exists()
    assert STAGE_A in pg_env.databases


@pytest.mark.parametrize(
    "name,answer",
    [
        (STAGE_A, "n\n"),
        (RECOVERY_DB, "y\n"),
        (TARGET_DB, "y\n"),
        ("not-a-candidate", "y\n"),
        ("osh-restore-xyz", "y\n"),
        ("osh-restore-" + "d" * 31, "y\n"),
        ("osh-restore-project-" + "d" * 31, "y\n"),
    ],
    ids=[
        "declined",
        "recovery",
        "current-target",
        "plain",
        "malformed",
        "short-hex",
        "slugged-short-hex",
    ],
)
def test_cleanup_refuses_without_deleting(pg_env, monkeypatch, name, answer):
    """Declined answers and refused names remove nothing."""
    _seed_candidates(pg_env)
    before = _state(pg_env)
    result = _confirm(monkeypatch, name, answer)
    assert result.exit_code != 0 and name in result.output
    assert _state(pg_env) == before


def test_cleanup_confirmed_removes_only_that_candidate(pg_env, monkeypatch):
    """A confirmed 'y' drops the database and filestore of that name only."""
    _seed_candidates(pg_env)
    result = _confirm(monkeypatch, STAGE_A, "y\n")
    assert result.exit_code == 0, result.output
    assert STAGE_A not in pg_env.databases
    assert set(pg_env.dropped) == {STAGE_A}
    assert not (pg_env.filestore / STAGE_A).exists()
    db_survivors = (
        STAGE_B,
        STAGE_DB_ONLY,
        RECOVERY_DB,
        TARGET_DB,
        OTHER_DB,
        *MALFORMED,
    )
    fs_survivors = (
        STAGE_B,
        STAGE_FS_ONLY,
        RECOVERY_DB,
        TARGET_DB,
        OTHER_DB,
        *MALFORMED,
    )
    assert all(name in pg_env.databases for name in db_survivors)
    assert all((pg_env.filestore / name).exists() for name in fs_survivors)


def test_cleanup_removes_filestore_only_candidate(pg_env, monkeypatch):
    """A candidate that exists only as a filestore directory is removed."""
    _seed_candidates(pg_env)
    result = _confirm(monkeypatch, STAGE_FS_ONLY, "y\n")
    assert result.exit_code == 0, result.output
    assert not (pg_env.filestore / STAGE_FS_ONLY).exists()
    assert STAGE_A in pg_env.databases
    assert (pg_env.filestore / STAGE_A).exists()


@pytest.mark.parametrize("guard", ["current-db", "links", "links-dot", "lock"])
def test_cleanup_rejects_guarded_candidate(pg_env, monkeypatch, guard):
    """Branch-mapped db, incoming links and cutover locks all refuse."""
    _seed_candidates(pg_env)
    name = STAGE_B if guard == "lock" else STAGE_A
    if guard == "current-db":
        set_project_config(pg_env.project, "db", "default", name)
    elif guard in ("links", "links-dot"):
        target = f"./{name}/." if guard == "links-dot" else f"./{name}"
        (pg_env.filestore / "linked-copy").symlink_to(target, target_is_directory=True)
    else:
        # Cutover locks are named after the target, not the staging db.
        (pg_env.data_dir / ".osh-restore-locks" / TARGET_DB).mkdir(parents=True)
    before = _state(pg_env)
    result = _confirm(monkeypatch, name, "y\n")
    assert result.exit_code != 0 and name in result.output
    if guard in ("links", "links-dot"):
        assert "linked-copy" in result.output
        assert (pg_env.filestore / "linked-copy").is_symlink()
    assert _state(pg_env) == before
    if guard == "lock":
        assert (pg_env.data_dir / ".osh-restore-locks" / TARGET_DB).exists()


def test_cleanup_refuses_unsearchable_data_dir(pg_env, monkeypatch):
    """An unreadable path cannot establish that a cutover lock is absent."""
    _seed_candidates(pg_env)
    (pg_env.data_dir / ".osh-restore-locks" / TARGET_DB).mkdir(parents=True)
    before = _state(pg_env)
    pg_env.data_dir.chmod(0o600)
    try:
        try:
            (pg_env.data_dir / ".osh-restore-locks").stat()
        except PermissionError:
            pass
        else:
            pytest.skip("Runtime user can search directories without execute bits")
        result = _confirm(monkeypatch, STAGE_A, "y\n")
    finally:
        pg_env.data_dir.chmod(0o700)
    assert result.exit_code != 0, result.output
    assert "inspect" in result.output
    assert _state(pg_env) == before


@pytest.mark.parametrize(
    "args,expected",
    [
        ([STAGE_A, "--force"], "--force"),
        ([STAGE_A, STAGE_B], STAGE_B),
    ],
    ids=["no-force", "two-names"],
)
def test_cleanup_has_no_noninteractive_or_bulk_path(pg_env, args, expected):
    """``--force`` and multiple names are usage errors; nothing removed."""
    _seed_candidates(pg_env)
    before = _state(pg_env)
    result = _cleanup(*args)
    assert result.exit_code != 0 and expected in result.output
    assert _state(pg_env) == before


@pytest.mark.parametrize(
    "env", [{}, {"OSH_NO_INPUT": "1"}], ids=["piped-input", "no-input-env"]
)
def test_cleanup_never_deletes_without_tty(pg_env, env):
    """A piped ``y`` or disabled input cannot delete a candidate."""
    _seed_candidates(pg_env)
    before = _state(pg_env)
    result = _cleanup(STAGE_A, input="y\n", env=env)
    assert result.exit_code in (1, 3)
    assert _state(pg_env) == before

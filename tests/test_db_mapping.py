"""Tests for branch-to-database mapping resolution."""

import contextlib
import importlib
import inspect
import json
import shutil
import subprocess
import time

import click
import pytest
from click.testing import CliRunner

from osh.commands.db_cmd import db
from osh.config import get_project_config, set_project_config
from osh.db import (
    resolve_branch,
    resolve_db_name,
    resolve_test_db_name,
    sanitize_db_name,
)

requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git not available"
)


def _init_git(project):
    """Turn the tmp_project fixture into a real git repository."""
    for args in (
        ["init"],
        ["config", "user.email", "x@y"],
        ["config", "user.name", "x"],
    ):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)
    (project / "README").write_text("x")
    subprocess.run(["git", "add", "README"], cwd=project, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=project, check=True, capture_output=True
    )


def test_exact_branch_wins_over_pattern(tmp_project):
    """An exact branch entry takes precedence over a matching pattern."""
    set_project_config(
        tmp_project, "db", values={"feature/x": "pinned-db", "feature/*": "pattern-db"}
    )
    assert resolve_db_name(tmp_project, branch="feature/x") == "pinned-db"


def test_longest_pattern_wins(tmp_project):
    """The most specific (longest) matching pattern is used."""
    set_project_config(
        tmp_project, "db", values={"feature/*": "short-db", "feature/api/*": "long-db"}
    )
    assert resolve_db_name(tmp_project, branch="feature/api/v2") == "long-db"


def test_default_key_used_when_nothing_matches(tmp_project):
    """The ``default`` key applies when no branch or pattern matches."""
    set_project_config(tmp_project, "db", values={"default": "fallback-db"})
    assert resolve_db_name(tmp_project, branch="unmatched") == "fallback-db"


def test_default_key_is_not_used_as_a_pattern(tmp_project):
    """``default`` only matches as a fallback, never as a glob pattern."""
    set_project_config(tmp_project, "db", values={"default": "fallback-db"})
    assert resolve_db_name(tmp_project, branch="default") == "fallback-db"


def test_generated_name_when_unconfigured(tmp_project):
    """An unconfigured branch falls back to ``<project>-<branch>``."""
    assert resolve_db_name(tmp_project, branch="fix-bug-1") == "project-fix-bug-1"
    assert resolve_db_name(tmp_project, branch="release-19.0") == "project-release-19.0"


def test_generated_name_encodes_branch_slashes(tmp_project):
    """A slash in a simple branch name encodes as ``--``.

    ``fix/bug-1`` becomes ``project-fix--bug-1`` — distinct from the plain
    ``fix-bug-1`` branch's ``project-fix-bug-1`` without a hash. The name
    is deterministic and fits PostgreSQL's 63-byte limit.
    """
    slash = resolve_db_name(tmp_project, branch="fix/bug-1")
    dash = resolve_db_name(tmp_project, branch="fix-bug-1")
    assert slash != dash
    assert slash == "project-fix--bug-1"
    assert len(slash.encode()) <= 63
    # Deterministic: the same branch always resolves to the same name.
    assert resolve_db_name(tmp_project, branch="fix/bug-1") == slash
    release = resolve_db_name(tmp_project, branch="release/19.0")
    assert release == "project-release--19.0"


def test_generated_name_round_trips_through_db_set(tmp_project, monkeypatch):
    """A generated ``--``-encoded name survives ``db set``/``db show`` verbatim.

    ``db set``, ``db copy`` and ``db drop`` all sanitize their database
    arguments — an encoded ``--`` that did not survive sanitization would
    silently retarget a different database when a user pinned the
    generated name.
    """
    generated = resolve_db_name(tmp_project, branch="fix/bug-1")
    assert generated == "project-fix--bug-1"
    assert sanitize_db_name(generated) == generated

    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["set", generated, "--branch", "default"])
    assert result.exit_code == 0, result.output
    assert "Not inside an Osh project" not in result.output

    result = CliRunner().invoke(db, ["show", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["database"] == generated


def test_generated_test_db_name_round_trips_through_sanitizer(tmp_project, monkeypatch):
    """Generated ``_oshtest`` database names also survive sanitization."""
    monkeypatch.setattr(
        "osh.db.resolve_branch", lambda base, branch: branch or "fix/bug-1"
    )
    test_name = resolve_test_db_name(tmp_project, None, None)
    assert test_name == "project-fix--bug-1_oshtest"
    assert sanitize_db_name(test_name) == test_name


def test_oshtest_suffix_branches_do_not_collide_with_test_db(tmp_project, monkeypatch):
    """``main``'s test database is ``project-main_oshtest``.

    Test databases use the ``_oshtest`` suffix, so the legacy ``main-test``
    branch keeps its plain ``project-main-test`` name — but a branch
    literally named ``main_oshtest`` would resolve to ``main``'s test
    database, so it is hashed instead and the two names stay distinct.
    """
    monkeypatch.setattr("osh.db.resolve_branch", lambda base, branch: branch or "main")
    test_db = resolve_test_db_name(tmp_project, None, None)
    legacy_branch_db = resolve_db_name(tmp_project, branch="main-test")
    oshtest_branch_db = resolve_db_name(tmp_project, branch="main_oshtest")

    assert test_db == "project-main_oshtest"
    assert legacy_branch_db == "project-main-test"
    assert oshtest_branch_db != test_db
    assert "_osh_" in oshtest_branch_db


def test_generated_test_db_name_overlong_branch_ends_in_oshtest(
    tmp_project, monkeypatch
):
    """A hashed test database name keeps the ``_oshtest`` ending.

    A branch too long for PostgreSQL's 63-byte limit gets the deterministic
    ``_osh_<hash>`` form — the ``_oshtest`` marker must survive hashing so
    the name still reads as a generated test database.
    """
    long_branch = "topic/" + "x" * 75
    monkeypatch.setattr(
        "osh.db.resolve_branch", lambda base, branch: branch or long_branch
    )
    test_name = resolve_test_db_name(tmp_project, None, None)

    assert "_osh_" in test_name
    assert test_name.endswith("_oshtest")
    assert len(test_name.encode()) <= 63
    assert sanitize_db_name(test_name) == test_name


def test_generated_name_hashes_ambiguous_branch_forms(tmp_project):
    """Branch forms that ``--`` encoding cannot tell apart get hashed.

    ``feature/foo`` encodes cleanly as ``project-feature--foo``, but a
    literal ``feature--foo`` would produce the same text, and
    ``feature-/foo``/``feature/-foo``/``Feature/foo`` fold onto adjacent
    separators or a colliding case-folded form — those fall back to the
    deterministic ``_osh_<hash>`` name so no two branches silently share
    a database.
    """
    branches = (
        "feature/foo",
        "feature--foo",
        "feature-/foo",
        "feature/-foo",
        "Feature/foo",
    )
    names = {branch: resolve_db_name(tmp_project, branch=branch) for branch in branches}

    assert names["feature/foo"] == "project-feature--foo"
    for branch in branches[1:]:
        assert "_osh_" in names[branch], branch
    assert len(set(names.values())) == len(names)
    for name in names.values():
        assert sanitize_db_name(name) == name
        assert len(name.encode()) <= 63


def test_auto_value_raises_clear_error(tmp_project):
    """A legacy ``auto`` mapping reports that the marker was removed."""
    set_project_config(tmp_project, "db", values={"feature/*": "auto"})
    with pytest.raises(click.ClickException, match="no longer supported"):
        resolve_db_name(tmp_project, branch="feature/x")


def test_configured_name_is_sanitized_on_read(tmp_project):
    """Values are sanitized on read so hand-written names are always safe."""
    set_project_config(tmp_project, "db", values={"main": "My Legacy.DB"})
    assert resolve_db_name(tmp_project, branch="main") == "my-legacy.db"


def test_empty_mapping_raises_clear_error(tmp_project):
    """An empty mapping is a config error, not a silent ``auto``."""
    set_project_config(tmp_project, "db", values={"main": "   "})
    with pytest.raises(click.ClickException, match="Invalid database name"):
        resolve_db_name(tmp_project, branch="main")


def test_non_string_mapping_raises_clear_error(tmp_project):
    """A non-string mapping reports the offending key instead of crashing."""
    set_project_config(tmp_project, "db", values={"main": True})
    with pytest.raises(click.ClickException, match="Invalid database name for 'main'"):
        resolve_db_name(tmp_project, branch="main")


def test_sanitize_db_name_sanitizes_input():
    """Names are normalized to a safe form while preserving dots."""
    assert sanitize_db_name(" My Legacy.DB ") == "my-legacy.db"
    assert sanitize_db_name("vinha_test_19.0") == "vinha_test_19.0"


def test_sanitize_db_name_rejects_empty():
    """An empty or missing name is rejected with a user-facing error."""
    with pytest.raises(click.ClickException, match="database name is required"):
        sanitize_db_name("   ")
    with pytest.raises(click.ClickException, match="database name is required"):
        sanitize_db_name(None)


def test_sanitize_db_name_rejects_auto():
    """``auto`` is a reserved name and cannot be stored as a database."""
    with pytest.raises(click.ClickException, match="reserved"):
        sanitize_db_name("auto")


def test_sanitize_db_name_protects_relative_names():
    """Dot-only names cannot be used as filestore path components."""
    assert sanitize_db_name(".") == "._"
    assert sanitize_db_name("..") == "._"
    assert sanitize_db_name("...") == "._."


def test_set_sanitizes_name(tmp_project, monkeypatch):
    """`osh db set` stores the sanitized database name."""
    monkeypatch.chdir(tmp_project)
    runner = CliRunner()
    result = runner.invoke(db, ["set", " My Legacy.DB ", "--branch", "main"])
    assert result.exit_code == 0
    assert "my-legacy.db" in result.output


def test_db_group_command_surface():
    """`osh db` exposes `set`/`list` and neither dropped aliases nor create."""
    from osh.commands.db_cmd import db

    assert "list" in db.commands
    assert "set" in db.commands
    assert "unset" in db.commands
    assert "copy" in db.commands
    assert "exec" in db.commands
    assert "shell" not in db.commands
    assert "use" not in db.commands
    assert "pin" not in db.commands
    assert "unpin" not in db.commands
    assert "create" not in db.commands


def test_switch_command_removed():
    """The retired `osh switch` command is gone from the command surface."""
    from osh.cli import main

    assert "switch" not in main.commands


def test_backup_commands_come_from_plugin():
    """`osh db backup/restore/...` are contributed by the osh_backup plugin."""
    from osh import cli

    main = importlib.reload(cli).main
    db_commands = main.commands["db"].commands
    assert {"backup", "restore", "backups", "remote"} <= set(db_commands)
    # The former `osh backup` spellings remain as deprecated aliases.
    assert set(main.commands["backup"].commands) == {
        "get",
        "restore",
        "list",
        "remote",
    }
    assert "restore" not in main.commands


def test_db_drop_comes_from_plugin():
    """`osh db drop` is contributed by the osh_db_drop plugin."""
    from osh.cli import main

    assert "drop" in main.commands["db"].commands
    assert "drop" not in main.commands


def test_copy_command_copies_db(tmp_project, pg_db, monkeypatch):
    """`osh db copy` clones an idle database via CREATE DATABASE TEMPLATE."""
    from osh.commands.db_cmd import db

    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    monkeypatch.chdir(tmp_project)
    runner = CliRunner()
    with _spy_db_tools(monkeypatch) as calls:
        result = runner.invoke(db, ["copy", src, dst])
    assert result.exit_code == 0
    assert f"Copied database '{src}' to '{dst}'" in result.output
    assert pg_db.exists(dst)
    tools = {argv[0] for argv, _ in calls}
    assert not tools & {"pg_dump", "pg_restore"}
    assert any("TEMPLATE" in kwargs.get("input", "") for _, kwargs in calls)


def test_copy_command_refuses_missing_source(tmp_project, pg_db, monkeypatch):
    """`osh db copy` fails when the source database does not exist."""
    from osh.commands.db_cmd import db

    monkeypatch.chdir(tmp_project)
    runner = CliRunner()
    result = runner.invoke(db, ["copy", pg_db.name(), pg_db.name()])
    assert result.exit_code != 0
    assert "Source database" in result.output


def test_copy_to_current_targets_the_branch_database(tmp_project, pg_db, monkeypatch):
    """`osh db copy SRC --to-current` copies onto the branch's resolved db."""
    src = pg_db.create()
    target = resolve_db_name(tmp_project)
    pg_db.track(target)
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", src, "--to-current"])

    assert result.exit_code == 0
    assert f"Copied database '{src}' to '{target}'" in result.output
    assert pg_db.exists(target)


def test_copy_from_current_uses_the_branch_database(tmp_project, pg_db, monkeypatch):
    """`osh db copy --from-current DST` snapshots the branch's database."""
    src = resolve_db_name(tmp_project)
    pg_db.track(src)
    pg_db.create(src)
    dst = pg_db.name()
    pg_db.track(dst)
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", "--from-current", dst])

    assert result.exit_code == 0
    assert f"Copied database '{src}' to '{dst}'" in result.output
    assert pg_db.exists(dst)


def test_copy_onto_existing_target_requires_force(tmp_project, pg_db, monkeypatch):
    """`osh db copy` refuses to replace an existing database silently."""
    src = pg_db.create()
    dst = pg_db.create()
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", src, dst])

    assert result.exit_code != 0
    assert "already exists" in result.output
    assert "--force" in result.output
    assert pg_db.exists(dst)


def test_copy_onto_existing_target_with_force(tmp_project, pg_db, monkeypatch):
    """`--force` replaces the existing target database."""
    src = pg_db.create()
    dst = pg_db.create()
    pg_db.track(dst)
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", src, dst, "--force"])

    assert result.exit_code == 0, result.output
    assert pg_db.exists(dst)


def test_copy_onto_existing_target_confirms_on_tty(tmp_project, pg_db, monkeypatch):
    """On a terminal the replace is confirmed; declining keeps the target."""
    src = pg_db.create()
    dst = pg_db.create()
    monkeypatch.chdir(tmp_project)
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: True)

    declined = CliRunner().invoke(db, ["copy", src, dst], input="n\n")
    assert declined.exit_code != 0
    assert pg_db.exists(dst)

    accepted = CliRunner().invoke(db, ["copy", src, dst], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    pg_db.track(dst)
    assert pg_db.exists(dst)


def test_copy_same_source_and_target_is_a_usage_error(tmp_project, pg_db, monkeypatch):
    """`osh db copy X X` fails before touching anything."""
    name = pg_db.name()
    pg_db.track(name)
    pg_db.create(name)
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", name, name])

    assert result.exit_code == 2
    assert pg_db.exists(name)


def test_copy_current_flags_reject_ambiguous_targets(tmp_project, pg_db, monkeypatch):
    """Conflicting or incomplete --*-current/positional combos are usage errors."""
    monkeypatch.chdir(tmp_project)
    runner = CliRunner()
    name = pg_db.name()
    for args in (
        ["copy"],
        ["copy", "--to-current"],
        ["copy", "--from-current"],
        ["copy", "--from-current", "--to-current"],
        ["copy", name, "other", "--from-current"],
        ["copy", name, "other", "--to-current"],
    ):
        result = runner.invoke(db, args)
        assert result.exit_code == 2, args


def test_copy_db_open_connection_non_tty_uses_dump_restore(
    tmp_project, pg_db, monkeypatch
):
    """A source with open connections copies via pg_dump in non-TTY mode."""
    from osh.db import copy_db

    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with _open_connection(src), _spy_db_tools(monkeypatch) as calls:
        copy_db(tmp_project, src, dst)
    assert pg_db.exists(dst)
    tools = {argv[0] for argv, _ in calls}
    assert tools >= {"pg_dump", "pg_restore"}


def test_copy_db_prompt_close_connections(tmp_project, pg_db, monkeypatch):
    """Choosing ``[c]`` closes the open connections and clones the source."""
    from osh.db import copy_db

    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "c")
    with _open_connection(src):
        copy_db(tmp_project, src, dst)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _connection_count(src):
            time.sleep(0.05)
        assert not _connection_count(src)
    assert pg_db.exists(dst)


def test_copy_db_prompt_slow_copy_keeps_connections(tmp_project, pg_db, monkeypatch):
    """Choosing ``[s]`` keeps the open connections and copies anyway."""
    from osh.db import copy_db

    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "s")
    with _open_connection(src):
        copy_db(tmp_project, src, dst)
        assert _connection_count(src) == 1
    assert pg_db.exists(dst)


def test_copy_db_prompt_abort_preserves_target(tmp_project, pg_db, monkeypatch):
    """Aborting the connection prompt leaves the target untouched."""
    from osh.db import copy_db

    src = pg_db.create()
    dst = pg_db.create()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "a")
    with _open_connection(src), pytest.raises(click.Abort):
        copy_db(tmp_project, src, dst)
    assert pg_db.exists(dst)


def test_copy_db_rejects_same_source_and_target(tmp_project, pg_db):
    """Copying a database onto itself is rejected before anything drops."""
    from osh.db import copy_db

    src = pg_db.create()
    with pytest.raises(click.ClickException, match="same"):
        copy_db(tmp_project, src, src)
    assert pg_db.exists(src)


def test_copy_command_links_source_filestore(tmp_project, pg_db, monkeypatch, tmp_path):
    """`osh db copy` links the target filestore onto the source's.

    Copied attachment rows (asset bundles, images) resolve only when the
    new database's filestore directory exists; the copy links it onto
    the source's — the same behavior as the missing-database prompt.
    """
    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    data_dir = tmp_path / "data"
    source_store = data_dir / "filestore" / src
    source_store.mkdir(parents=True)
    (source_store / "attachment.bin").write_text("x")
    (tmp_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", src, dst])

    assert result.exit_code == 0, result.output
    assert pg_db.exists(dst)
    linked = data_dir / "filestore" / dst
    assert linked.is_symlink() and linked.readlink().name == src
    assert (linked / "attachment.bin").exists()


def test_copy_command_filestore_copy_gives_independent_filestore(
    tmp_project, pg_db, monkeypatch, tmp_path
):
    """`osh db copy --filestore copy` gives the target its own filestore.

    Unlike the default link, the copy is a real directory — attachments
    written through the new database never touch the source's files.
    """
    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    data_dir = tmp_path / "data"
    source_store = data_dir / "filestore" / src
    source_store.mkdir(parents=True)
    (source_store / "attachment.bin").write_text("x")
    (tmp_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", src, dst, "--filestore", "copy"])

    assert result.exit_code == 0, result.output
    assert pg_db.exists(dst)
    copied = data_dir / "filestore" / dst
    assert copied.is_dir() and not copied.is_symlink()
    assert (copied / "attachment.bin").read_text() == "x"


def test_copy_command_filestore_none_leaves_target_empty(
    tmp_project, pg_db, monkeypatch, tmp_path
):
    """`osh db copy --filestore none` skips the filestore entirely."""
    src = pg_db.create()
    dst = pg_db.name()
    pg_db.track(dst)
    data_dir = tmp_path / "data"
    source_store = data_dir / "filestore" / src
    source_store.mkdir(parents=True)
    (source_store / "attachment.bin").write_text("x")
    (tmp_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(db, ["copy", src, dst, "--filestore", "none"])

    assert result.exit_code == 0, result.output
    assert pg_db.exists(dst)
    assert not (data_dir / "filestore" / dst).exists()


@contextlib.contextmanager
def _spy_db_tools(monkeypatch):
    """Record ``(argv, kwargs)`` passed to ``osh.db.run_in_runtime``."""
    import osh.db as osh_db

    calls = []
    real_run = osh_db.run_in_runtime

    def spy(ctx, base, argv, *args, **kwargs):
        calls.append((argv, kwargs))
        return real_run(ctx, base, argv, *args, **kwargs)

    monkeypatch.setattr(osh_db, "run_in_runtime", spy)
    yield calls


def _connection_count(db_name):
    """Return the number of sessions connected to *db_name*."""
    result = subprocess.run(
        [
            "psql",
            "-d",
            "postgres",
            "-tAc",
            f"SELECT count(*) FROM pg_stat_activity WHERE datname = '{db_name}'",
        ],
        capture_output=True,
        text=True,
    )
    return int(result.stdout.strip() or 0)


@contextlib.contextmanager
def _open_connection(db_name):
    """Hold a client connection to *db_name* open for the block."""
    proc = subprocess.Popen(
        ["psql", "-d", db_name],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not _connection_count(db_name):
            time.sleep(0.05)
        yield proc
    finally:
        proc.terminate()


def test_drop_command_drops_db_filestore_and_last_db(
    tmp_project, pg_db, monkeypatch, tmp_path
):
    """`osh db drop --force` drops the database, its filestore and last_db."""
    from osh.cli_utils import handler_command
    from osh.db import get_last_db, set_last_db
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    data_dir = tmp_path / "data"
    filestore = data_dir / "filestore" / name
    filestore.mkdir(parents=True)
    (tmp_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    set_last_db(tmp_project, name)
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(drop, [name, "--force"])

    assert result.exit_code == 0, result.output
    assert f"Dropped database '{name}'" in result.output
    assert f"Removed filestore for '{name}'" in result.output
    assert not pg_db.exists(name)
    assert not filestore.exists()
    assert get_last_db(tmp_project) is None


def test_drop_command_asks_before_destroying(tmp_project, pg_db, monkeypatch):
    """`osh db drop` destroys the database only after an explicit yes."""
    from osh.cli_utils import handler_command
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    monkeypatch.chdir(tmp_project)
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: True)

    declined = CliRunner().invoke(drop, [name], input="n\n")

    assert declined.exit_code != 0
    assert "Drop database" in declined.output
    assert pg_db.exists(name)

    accepted = CliRunner().invoke(drop, [name], input="y\n")

    assert accepted.exit_code == 0, accepted.output
    assert not pg_db.exists(name)


def test_drop_command_pipe_requires_force(tmp_project, pg_db, monkeypatch):
    """A non-interactive drop cannot answer the prompt and names --force."""
    from osh.cli_utils import handler_command
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(drop, [name])

    assert result.exit_code != 0
    assert "--force" in result.output
    assert pg_db.exists(name)


def test_drop_command_reports_missing_db(tmp_project, pg_db, monkeypatch):
    """`osh db drop` on a missing database exits quietly without prompting."""
    from osh.cli_utils import handler_command
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    monkeypatch.chdir(tmp_project)

    # No input: a prompt would hit EOF and abort with a non-zero exit.
    result = CliRunner().invoke(drop, [pg_db.name()])

    assert result.exit_code == 0, result.output
    assert "does not exist" in result.output
    assert "?" not in result.output


def test_drop_command_defaults_to_the_branch_database(tmp_project, pg_db, monkeypatch):
    """`osh db drop` with no name drops the database the branch resolves to."""
    from osh.cli_utils import handler_command
    from osh.db import set_project_config
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    other = pg_db.create()
    set_project_config(tmp_project, "db", "default", name)
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(drop, ["--force"])

    assert result.exit_code == 0, result.output
    assert f"Dropped database '{name}'" in result.output
    assert not pg_db.exists(name)
    assert pg_db.exists(other)


def test_drop_command_positional_selects_the_database(tmp_project, pg_db, monkeypatch):
    """`osh db drop name` drops a specific database."""
    from osh.cli_utils import handler_command
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(drop, [name, "--force"])

    assert result.exit_code == 0, result.output
    assert f"Dropped database '{name}'" in result.output
    assert not pg_db.exists(name)


def test_drop_command_dash_d_warns_deprecated(tmp_project, pg_db, monkeypatch):
    """`osh db drop -d name` still works but warns it is deprecated."""
    from osh.cli_utils import handler_command
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(drop, ["-d", name, "--force"])

    assert result.exit_code == 0, result.output
    assert "deprecated" in result.output
    assert f"Dropped database '{name}'" in result.output
    assert not pg_db.exists(name)


def test_drop_command_rejects_name_and_dash_d_together(tmp_project, pg_db, monkeypatch):
    """Giving the name both ways is a usage error."""
    from osh.cli_utils import handler_command
    from osh.plugins.osh_db_drop.drop_cmd import DbDrop

    drop = handler_command("drop", DbDrop)

    name = pg_db.create()
    monkeypatch.chdir(tmp_project)

    result = CliRunner().invoke(drop, [name, "-d", name, "--force"])

    assert result.exit_code == 2
    assert pg_db.exists(name)


def test_list_command_reports_dangling_filestores(
    tmp_project, pg_db, monkeypatch, tmp_path
):
    """`osh db list` lists filestore dirs that no database owns anymore."""
    import uuid

    from osh.commands.db_cmd import db

    pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    data_dir = tmp_path / "data"
    filestore = data_dir / "filestore"
    (filestore / f"project-stale-{uuid.uuid4().hex[:8]}").mkdir(parents=True)
    (filestore / f"other-stale-{uuid.uuid4().hex[:8]}").mkdir(parents=True)
    (tmp_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    monkeypatch.chdir(tmp_project)
    prefix = "project-"

    result = CliRunner().invoke(db, ["list"])
    assert result.exit_code == 0, result.output
    assert "Filestore directories without a database" in result.output
    assert f"{prefix}stale-" in result.output
    assert "other-stale-" not in result.output

    result = CliRunner().invoke(db, ["list", "--all"])
    assert result.exit_code == 0, result.output
    assert "other-stale-" in result.output


def test_resolve_db_name_for_run_returns_existing_branch_db(tmp_project, branch_db):
    """An existing branch database is returned without prompt."""
    from osh.db import resolve_db_name_for_run

    result = resolve_db_name_for_run(tmp_project, verbose=False)
    assert result == branch_db


def test_resolve_db_name_for_run_missing_db_in_non_tty(tmp_project, pg_db, monkeypatch):
    """A missing branch database raises a clear error in non-interactive mode."""
    from osh.db import resolve_db_name_for_run

    missing = pg_db.name()
    set_project_config(tmp_project, "db", "default", missing)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(
        click.ClickException, match=f"Database '{missing}' does not exist"
    ):
        resolve_db_name_for_run(tmp_project)


def test_resolve_db_name_for_run_tty_prompt_reuse(tmp_project, pg_db, monkeypatch):
    """In TTY, a missing branch database prompts and reuses the last used one."""
    from osh.db import resolve_db_name_for_run

    previous = pg_db.create()
    missing = pg_db.name()
    set_project_config(
        tmp_project, "db", values={"default": missing, "last_db": previous}
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "u")
    result = resolve_db_name_for_run(tmp_project, verbose=False)
    assert result == previous


def test_resolve_db_name_for_run_tty_prompt_create(tmp_project, pg_db, monkeypatch):
    """In TTY, a missing branch database can be created empty."""
    from osh.db import resolve_db_name_for_run

    missing = pg_db.name()
    pg_db.track(missing)
    set_project_config(tmp_project, "db", "default", missing)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    # No last used database: [n] is the default choice.
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "n")
    result = resolve_db_name_for_run(tmp_project, verbose=False)
    assert result == missing
    assert pg_db.exists(missing)


def test_resolve_db_name_for_run_tty_prompt_copy(tmp_project, pg_db, monkeypatch):
    """In TTY, the missing-db prompt can copy the last used database."""
    from osh.db import get_last_db, resolve_db_name_for_run

    previous = pg_db.create()
    missing = pg_db.name()
    pg_db.track(missing)
    set_project_config(
        tmp_project, "db", values={"default": missing, "last_db": previous}
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "c")
    result = resolve_db_name_for_run(tmp_project, verbose=False)
    assert result == missing
    assert pg_db.exists(missing)
    assert get_last_db(tmp_project) == missing


def test_last_db_roundtrip(tmp_project):
    """``set_last_db`` records the most recently used database."""
    from osh.db import get_last_db, set_last_db

    set_last_db(tmp_project, "new-db")
    assert get_last_db(tmp_project) == "new-db"


PSQL_L_SAMPLE = """\
                              List of databases
     Name      | Owner  | Encoding
---------------+--------+---------
 project-main  | odoo   | UTF8
 project-fix-1 | odoo   | UTF8
 other-db      | odoo   | UTF8
(3 rows)
"""


def test_filter_db_listing_keeps_header_and_matching_rows():
    """The ``psql -l`` table header is kept, non-matching rows are dropped."""
    from osh.commands.db_cmd import _filter_db_listing

    out = _filter_db_listing(PSQL_L_SAMPLE, "project-")
    assert "project-main" in out
    assert "project-fix-1" in out
    assert "other-db" not in out
    assert "Name" in out
    assert out.rstrip().endswith("(2 rows)")


def test_filter_db_listing_uses_singular_footer():
    """A single matching row gets psql's ``(1 row)`` footer."""
    from osh.commands.db_cmd import _filter_db_listing

    out = _filter_db_listing(PSQL_L_SAMPLE, "project-main")
    assert "project-main" in out
    assert "project-fix-1" not in out
    assert out.rstrip().endswith("(1 row)")


def test_filter_db_listing_passes_through_unexpected_output():
    """Output without a table separator is returned unchanged."""
    from osh.commands.db_cmd import _filter_db_listing

    assert _filter_db_listing("some warning\n", "project-") == "some warning\n"


def test_list_command_filters_by_project_prefix(tmp_project, pg_db, monkeypatch):
    """`osh db list` shows only databases under the project prefix."""
    import uuid

    from osh.commands.db_cmd import db

    matching = pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    other = pg_db.create()
    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["list"])
    assert result.exit_code == 0, result.output
    assert matching in result.output
    assert other not in result.output


def test_list_command_all_shows_everything(tmp_project, pg_db, monkeypatch):
    """`osh db list --all` shows databases outside the project prefix."""
    import uuid

    from osh.commands.db_cmd import db

    matching = pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    other = pg_db.create()
    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["list", "--all"])
    assert result.exit_code == 0, result.output
    assert matching in result.output
    assert other in result.output


def test_list_command_reports_missing_psql(tmp_project, monkeypatch):
    """A missing `psql` executable reports a clear error."""
    from osh.commands.db_cmd import db

    monkeypatch.setattr(
        "osh.commands.db_cmd.run_in_runtime",
        lambda *args, **kwargs: (None, "", "command not found"),
    )
    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["list"])
    assert result.exit_code != 0
    assert "psql" in result.output


def test_resolve_db_name_for_run_tty_prompt_select_existing(
    tmp_project, pg_db, monkeypatch
):
    """In TTY, the missing-db prompt can pick any existing database."""
    import uuid

    from osh.db import resolve_db_name_for_run

    existing = pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    missing = pg_db.name()
    set_project_config(tmp_project, "db", "default", missing)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter(["s", existing])
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: next(answers))
    result = resolve_db_name_for_run(tmp_project, verbose=False)
    assert result == existing
    assert get_project_config(tmp_project, "db", "default") == existing


def test_resolve_db_name_for_run_tty_prompt_abort(tmp_project, pg_db, monkeypatch):
    """In TTY, the missing-db prompt can be aborted without side effects."""
    from osh.db import resolve_db_name_for_run

    missing = pg_db.name()
    set_project_config(tmp_project, "db", "default", missing)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: "a")
    with pytest.raises(click.Abort):
        resolve_db_name_for_run(tmp_project, verbose=False)
    assert not pg_db.exists(missing)


# Git-less and multi-repository projects ------------------------------------


def test_gitless_branch_is_default(tmp_project):
    """A project without a usable git repository resolves to ``default``."""
    # tmp_project's .git is an empty directory: not a usable repository.
    assert resolve_branch(tmp_project, None) == "default"
    assert resolve_db_name(tmp_project) == "project-default"


def test_list_db_names_filters_to_project_prefix(tmp_project, pg_db):
    """The database picker only offers names under the project prefix."""
    import uuid

    from osh.db import list_db_names

    mine = pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    pg_db.create()
    names = list_db_names(tmp_project)
    assert mine in names
    assert all(name.startswith("project-") for name in names)


def test_db_set_without_name_prompts_existing_database(tmp_project, pg_db, monkeypatch):
    """`osh db set` without a name opens the database picker."""
    import uuid

    existing = pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    monkeypatch.chdir(tmp_project)
    monkeypatch.setattr("click.prompt", lambda *args, **kwargs: existing)
    result = CliRunner().invoke(db, ["set"])
    assert result.exit_code == 0, result.output
    assert existing in result.output
    assert get_project_config(tmp_project, "db", "default") == existing


def test_db_set_gitless_uses_default_branch(tmp_project, monkeypatch):
    """`osh db set` in a git-less project maps the ``default`` branch."""
    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["set", "mydb"])
    assert result.exit_code == 0, result.output
    assert "Branch 'default' will use database 'mydb'" in result.output
    assert get_project_config(tmp_project, "db", "default") == "mydb"


@pytest.mark.parametrize("exists", [False, True, None])
def test_db_show_only_suggests_copy_when_target_is_absent(
    in_project, monkeypatch, exists
):
    """A copy hint requires a confirmed absent target and stays out of JSON."""
    from osh import echo
    from osh.cli import main

    monkeypatch.setattr(
        "osh.commands.db_cmd.database_exists",
        lambda *args, **kwargs: exists,
    )
    runner_options = (
        {"mix_stderr": False}
        if "mix_stderr" in inspect.signature(CliRunner).parameters
        else {}
    )
    runner = CliRunner(**runner_options)
    result = runner.invoke(main, ["db", "show"])
    assert result.exit_code == 0, result.output
    hint = "osh db copy <source-db> --to-current"
    assert (hint in result.stderr) is (exists is False)
    assert hint not in result.stdout
    result = runner.invoke(main, ["db", "show", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["exists"] is exists
    assert hint not in result.stderr
    try:
        result = runner.invoke(main, ["--silent", "db", "show"])
    finally:
        echo.reset_cache()
    assert result.exit_code == 0, result.output
    assert hint not in result.output


def test_db_show_gitless_reports_default(tmp_project, monkeypatch):
    """`osh db show` in a git-less project reports the ``default`` branch."""
    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["show"])
    assert result.exit_code == 0, result.output
    assert "Branch:   default" in result.output
    assert "Database: project-default" in result.output


@pytest.mark.parametrize(
    "store_type, target",
    [
        ("directory", None),
        ("symlink", "source-db"),
        ("symlink", "missing-db"),
        ("missing", None),
        ("other", None),
    ],
)
def test_db_show_filestore(in_project, monkeypatch, tmp_path, store_type, target):
    """`osh db show` reports the resolved database's filestore.

    The path is ``<data_dir>/filestore/<db>``; its type is ``directory``,
    ``symlink`` (recorded even when dangling), ``missing`` or ``other``,
    and a symlink's ``target`` is the stored link value — independent of
    whether PostgreSQL is reachable.
    """
    data_dir = tmp_path / "odoo data"
    store = data_dir / "filestore" / "project-default"
    store.parent.mkdir(parents=True)
    (in_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    if store_type == "directory":
        store.mkdir()
    elif store_type == "symlink":
        if target == "source-db":
            (data_dir / "filestore" / "source-db").mkdir()
        store.symlink_to(target)
    elif store_type == "other":
        store.write_text("not a directory")
    # "missing" leaves no entry at all.
    linked_by = []
    if store_type in ("directory", "missing"):
        (store.parent / "project-linked-z").symlink_to(f"./{store.name}")
        (store.parent / "project-linked-a").symlink_to(store)
        (store.parent / "project-unrelated").symlink_to("other-db")
        linked_by = ["project-linked-a", "project-linked-z"]
    monkeypatch.setattr(
        "osh.commands.db_cmd.database_exists", lambda *args, **kwargs: False
    )

    result = CliRunner().invoke(db, ["show", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "branch": "default",
        "database": "project-default",
        "exists": False,
        "filestore": {
            "path": str(store),
            "type": store_type,
            "target": target,
            "linked_by": linked_by,
        },
    }

    result = CliRunner().invoke(db, ["show"])
    assert result.exit_code == 0, result.output
    suffix = f" -> {target}" if target else ""
    assert f"Filestore: {store} ({store_type}{suffix})" in result.output
    if linked_by:
        assert (
            "Linked filestores for 'project-default': "
            "'project-linked-a', 'project-linked-z'"
        ) in result.output
    else:
        assert "Linked filestores for" not in result.output


def test_db_show_filestore_unavailable(in_project, monkeypatch, tmp_path):
    """When the runtime cannot answer the filestore probe, `db show`
    still reports the path with unknown type/target — and `exists`
    stays unknown rather than guessed."""
    data_dir = tmp_path / "odoo data"
    store = data_dir / "filestore" / "project-default"
    (in_project / ".odoorc").write_text(f"[options]\ndata_dir = {data_dir}\n")
    monkeypatch.setattr(
        "osh.commands.db_cmd.database_exists", lambda *args, **kwargs: None
    )

    def unavailable(ctx, base, argv, *, dry_run=False):
        assert dry_run
        return 1, "", ""

    monkeypatch.setattr("osh.commands.db_cmd.run_in_runtime", unavailable)

    result = CliRunner().invoke(db, ["show", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "branch": "default",
        "database": "project-default",
        "exists": None,
        "filestore": {
            "path": str(store),
            "type": None,
            "target": None,
            "linked_by": None,
        },
    }

    result = CliRunner().invoke(db, ["show"])
    assert result.exit_code == 0, result.output
    assert f"Filestore: {store} (unknown)" in result.output
    assert "Linked filestores for" not in result.output


def test_list_command_json(tmp_project, pg_db, monkeypatch):
    """`osh db list --json` emits the project databases as JSON."""
    import uuid

    matching = pg_db.create(f"project-{uuid.uuid4().hex[:12]}")
    pg_db.create()
    monkeypatch.chdir(tmp_project)
    result = CliRunner().invoke(db, ["list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["project"] == "project"
    assert payload["prefix"] == "project-"
    assert payload["all"] is False
    assert payload["databases"] == [matching]


@requires_git
def test_git_branch_resolves(tmp_project):
    """A real git repository resolves the checked out branch name."""
    _init_git(tmp_project)
    subprocess.run(
        ["git", "switch", "-c", "feature-x"],
        cwd=tmp_project,
        check=True,
        capture_output=True,
    )
    assert resolve_branch(tmp_project, None) == "feature-x"
    assert resolve_db_name(tmp_project) == "project-feature-x"


@pytest.fixture
def multi_repo_project(tmp_path, monkeypatch):
    """A project root without ``.git``, containing nested child repositories."""
    project = tmp_path / "project"
    (project / ".osh").mkdir(parents=True)
    (project / "not-a-repo").mkdir()
    for rel in ("odoo", "addons/custom"):
        repo = project / rel
        repo.mkdir(parents=True)
        _init_git(repo)
        subprocess.run(
            ["git", "switch", "-c", "19.0"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
    monkeypatch.chdir(project)
    return project


@requires_git
def test_find_project_repos_discovers_nested(multi_repo_project):
    """Repositories nested under non-repo directories are discovered."""
    from osh.common import find_project_repos

    assert find_project_repos(multi_repo_project) == [
        multi_repo_project / "addons" / "custom",
        multi_repo_project / "odoo",
    ]


def test_find_project_repos_empty(tmp_project):
    """A project with no valid repository reports an empty list."""
    from osh.common import find_project_repos

    # tmp_project's .git is an empty directory: not a usable repository.
    assert find_project_repos(tmp_project) == []


@requires_git
def test_get_current_branch_unanimous(multi_repo_project):
    """The shared branch is returned when all repositories agree."""
    from osh.db import get_current_branch

    assert get_current_branch(multi_repo_project) == "19.0"


@requires_git
def test_get_current_branch_diverged(multi_repo_project):
    """Diverged repositories fall back to the ``default`` branch name."""
    from osh.db import get_current_branch

    subprocess.run(
        ["git", "switch", "-c", "fix"],
        cwd=multi_repo_project / "odoo",
        check=True,
        capture_output=True,
    )
    assert get_current_branch(multi_repo_project) is None
    assert resolve_branch(multi_repo_project, None) == "default"


@requires_git
def test_multi_repo_shared_branch_resolves_db(multi_repo_project):
    """The generated database name uses the shared multi-repo branch."""
    assert resolve_db_name(multi_repo_project) == "project-19.0"

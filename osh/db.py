"""Database configuration and PostgreSQL helpers for Osh.

Tracks the preferred database per git branch in `.osh/config.toml` and provides
shared helpers for running PostgreSQL CLI tools with credentials from `.odoorc`.
"""

import fnmatch
import hashlib
import re
import shlex
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

import click

from . import config as _config
from . import echo
from .common import (
    _iter_conf_options,
    decode_stderr,
    env_root,
    find_project_repos,
    git_current_branch,
    merged_env,
    run_subprocess,
)
from .termui import choose, file_progress, human_duration, stdin_progress

_TEST_DB_SUFFIX = "_oshtest"

# Shell file tests conflate missing and inaccessible paths. Check that the
# nearest existing ancestor can be searched before treating a path as absent.
PATH_PARENT_PROBE = (
    "path_parent_accessible() { "
    'case "$1" in */*) set -- "${1%/*}"; [ -n "$1" ] || set -- /;; '
    "*) set -- .;; esac; "
    'if [ -d "$1" ]; then [ -x "$1" ]; '
    'elif [ "$1" = / ] || [ "$1" = . ] || [ -e "$1" ] || [ -L "$1" ]; '
    'then return 1; else path_parent_accessible "$1"; fi; '
    "}; "
)


def sanitize_db_name(name):
    """Return a sanitized database name or raise if one is not given."""
    if not name or not str(name).strip():
        raise click.ClickException("A database name is required.")
    name = _sanitize_db_name_chars(name)
    if name == "auto":
        # ``auto`` is rejected so legacy/hand-written configs can be told
        # apart from real database names when resolving.
        raise click.ClickException("'auto' is a reserved database name.")
    return name


def _sanitize_db_name_chars(name):
    """Normalize *name* to a safe database-name shape, without validation."""
    name = str(name).strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]+", name):
        name = re.sub(r"[^a-z0-9_.]+", "-", name)
    name = name.strip("-")
    name = name.replace("..", "._")
    if name == ".":
        name = "._"
    return name or "db"


def load_osh_config(base):
    """Load or create an Osh project configuration."""
    return _config.load_project_config(base)


def save_osh_config(base, cfg):
    """Write the Osh project configuration file."""
    _config.save_project_config(base, cfg)


def get_project_config(base, section, option, fallback=None):
    """Return a value from ``.osh/config``, or *fallback* if it is missing."""
    return _config.get_project_config(base, section, option, fallback)


def set_project_config(
    base,
    section,
    option=None,
    value=None,
    *,
    values=None,
):
    """Set one or more values in ``.osh/config``, creating the section if absent."""
    _config.set_project_config(base, section, option, value, values=values)


def unset_project_config(base, section, option):
    """Remove *option* from *section* in ``.osh/config`` if it exists."""
    _config.unset_project_config(base, section, option)


def get_current_branch(base):
    """Return the current git branch, or None if it cannot be determined.

    When the project root is not a git repository itself, the repositories
    discovered below it are considered: the branch name is returned when
    every repository is on the same branch, and ``None`` when they disagree
    or no repository is found. A worktree checkout reads its own branch —
    a linked worktree is always on a branch of its own.
    """
    branches = {
        branch
        for repo in find_project_repos(base)
        if (branch := git_current_branch(repo))
    }
    return branches.pop() if len(branches) == 1 else None


def resolve_branch(base, branch):
    """Return *branch*, or the current git branch, or ``default``.

    Git-less projects — no repository root and no repositories found below
    it, or repositories on diverging branches — resolve to ``default``.
    """
    if branch is not None:
        return branch
    return get_current_branch(base) or "default"


def get_pg_env(base):
    """Return PostgreSQL connection variables from the Odoo config as a dict.

    Reads ``.osh/odoo.conf`` if it exists, otherwise falls back to ``.odoorc``.
    Maps ``db_host``, ``db_port``, ``db_user`` and ``db_password`` to the
    standard ``PGHOST``, ``PGPORT``, ``PGUSER`` and ``PGPASSWORD`` environment
    variables so tools like ``psql`` and ``pg_restore`` connect automatically
    to the same database Odoo uses.
    """
    options = next(_iter_conf_options(base), None)
    env = {}
    if options is None:
        return env

    mapping = {
        "db_host": "PGHOST",
        "db_port": "PGPORT",
        "db_user": "PGUSER",
        "db_password": "PGPASSWORD",
    }
    for key, var in mapping.items():
        value = options.get(key)
        if value:
            env[var] = value
    return env


def get_active_runtime_name(base, default="host"):
    """Return the project's active runtime name (``run.runtime``)."""
    return get_project_config(base, "run", "runtime", fallback=default)


def set_active_runtime_name(base, name):
    """Record *name* as the project's active runtime (``run.runtime``)."""
    set_project_config(base, "run", "runtime", name)


def deactivate_runtime(base):
    """Record ``host`` as the active runtime; return the previous name.

    Returns ``None`` when no managed runtime was active. ``osh init
    host`` is the user-facing spelling; this helper keeps the
    ``run.runtime`` bookkeeping in one place for callers that need it.
    """
    previous = get_active_runtime_name(base, default=None)
    if not previous or previous == "host":
        return None
    set_active_runtime_name(base, "host")
    return previous


def resolve_runtime(base, default="host"):
    """Instantiate the runtime configured for *base*.

    The active runtime is the ``run.runtime`` recorded in the project
    config by ``osh init <name>``, falling back to *default*. This is the
    supported way for commands and plugins to obtain the active runtime
    instance.
    """
    from .utils.plugin_loader import get_runtime_class

    target = get_active_runtime_name(base, default=default)
    runtime_cls = get_runtime_class(target)
    if runtime_cls is None:
        raise click.ClickException(f"Unknown runtime: {target}")
    return runtime_cls()


def dump_database(ctx, base, db_name, output, *, dump_format="plain"):
    """Write a checked pg_dump to a caller-owned path.

    Use the active project runtime, or host libpq settings if *base* is
    None. The caller is responsible for staging and publishing *output*.
    """
    if dump_format not in ("plain", "custom"):
        raise ValueError(f"Unsupported pg_dump format: {dump_format}")
    argv = ["pg_dump", "--no-owner", "--format", dump_format, "-d", db_name]
    with open(output, "wb") as stream:
        if base is None:
            code, _, stderr = run_subprocess(
                argv, env=merged_env(), stdout=stream, text=False
            )
        else:
            code, _, stderr = run_in_runtime(ctx, base, argv, stdout=stream, text=False)
    if code is None:
        raise click.ClickException(
            "Could not locate `pg_dump`. Is PostgreSQL installed?"
        )
    if code != 0:
        raise click.ClickException(f"pg_dump failed: {decode_stderr(stderr)}")


def run_in_runtime(
    ctx,
    base,
    argv,
    env=None,
    dry_run=False,
    *,
    capture=True,
    input=None,
    stdin=None,
    stdout=None,
    text=True,
):
    """Run *argv* inside the active runtime's environment.

    PostgreSQL connection variables from the project Odoo config are merged
    into the command environment, so ``psql``/``createdb``/... connect the
    same way Odoo itself does, in the same execution context Odoo runs in.
    These helpers deliberately know nothing about which runtime is active.

    This is the supported public API for plugins that need to run commands
    in the project's execution context (e.g. database tooling).

    With ``capture=True`` (the default) returns ``(returncode, stdout,
    stderr)``; a missing executable reports ``returncode=None``. With
    ``capture=False`` the command's output is streamed and a non-zero exit
    raises ``click.ClickException``.
    """
    from .runtimes import EnvSpec

    runtime = resolve_runtime(base)
    merged = {**get_pg_env(base), **(env or {})}
    env_spec = EnvSpec(
        argv=[str(a) for a in argv], env=merged, input=input, stdin=stdin
    )
    result = runtime.env(
        ctx,
        base,
        env_spec,
        dry_run=dry_run,
        wait=True,
        capture=capture,
        stdout=stdout,
        text=text,
    )
    # ``None`` comes back from dry-run and streamed (capture=False) runs; a
    # streamed failure already raised inside the runtime.
    if result is None:
        return 0, "", ""
    return result


def install_filestore(ctx, base, src_dir, db_name):
    """Install the contents of *src_dir* as the filestore of *db_name*.

    The directory contents are streamed as a tar through stdin, so this works
    identically on host and container runtimes — the destination may live in
    a container volume unreachable from the host.
    """
    dest_path = filestore_path(base, db_name)
    if dest_path is None:
        echo.warning("could not determine Odoo data_dir; filestore not installed.")
        return
    dest = shlex.quote(dest_path)
    script = f"rm -rf {dest} && mkdir -p {dest} && tar -xf - -C {dest}"
    with tempfile.NamedTemporaryFile(suffix=".tar") as tar_file:
        with tarfile.open(fileobj=tar_file, mode="w") as tar:
            for item in sorted(Path(src_dir).rglob("*")):
                tar.add(item, arcname=item.relative_to(src_dir).as_posix())
        tar_file.flush()
        tar_file.seek(0)
        returncode, _, stderr = run_in_runtime(
            ctx, base, ["sh", "-c", script], stdin=tar_file
        )
    if returncode is None:
        raise RuntimeError("Could not locate `sh`/`tar` in the runtime environment.")
    if returncode != 0:
        raise RuntimeError(f"Failed to install filestore for '{db_name}': {stderr}")
    echo.success(f"Installed filestore for '{db_name}' at {dest_path}", err=True)


def export_filestore(ctx, base, db_name, dest_dir):
    """Export the filestore of *db_name* into host directory *dest_dir*.

    Streams a tar out of the runtime environment, so the source may live in a
    container volume unreachable from the host. Returns False when the data
    dir or the database filestore cannot be found.
    """
    src = filestore_path(base, db_name)
    if src is None:
        return False
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".tar") as tar_file:
        returncode, _, _ = run_in_runtime(
            ctx,
            base,
            ["tar", "-c", "-C", src, "."],
            stdout=tar_file,
            text=False,
        )
        if returncode != 0:
            return False
        tar_file.flush()
        tar_file.seek(0)
        with tarfile.open(fileobj=tar_file) as tar:
            for member in tar.getmembers():
                member_path = Path(member.name)
                if member_path.is_absolute() or ".." in member_path.parts:
                    continue
                if member.name in ("", "."):
                    continue
                # Only plain files and directories are extracted — link
                # members (symlink/hardlink) could redirect a later member
                # outside dest_dir.
                if not (member.isfile() or member.isdir()):
                    continue
                tar.extract(member, dest_dir)
    return True


def link_filestore(ctx, base, src_db, dst_db):
    """Symlink *dst_db*'s filestore onto *src_db*'s inside the runtime.

    Best effort for database copies: warns when the data dir cannot be
    determined or the link fails, and skips silently when the source has
    no filestore. A relative target keeps the link valid on host and
    container runtimes alike — the two directories always sit side by
    side in the same filestore root. An existing *dst_db* filestore
    (dangling when its database is missing) is replaced, matching
    ``copy_db``'s replace-the-target semantics.

    Outside a project (*base* ``None``) there is no project filestore —
    the link is skipped with an info note.
    """
    if base is None:
        echo.info(
            "No Osh project — skipping filestore link " f"('{src_db}' -> '{dst_db}').",
            err=True,
        )
        return
    src, dst = filestore_path(base, src_db), filestore_path(base, dst_db)
    if src is None:
        echo.warning("could not determine Odoo data_dir; filestore not linked.")
        return
    returncode, _, _ = run_in_runtime(ctx, base, ["test", "-d", src])
    if returncode != 0:
        return
    quoted_dst = shlex.quote(dst)
    script = f"rm -rf {quoted_dst} && ln -s {shlex.quote(src_db)} {quoted_dst}"
    returncode, _, stderr = run_in_runtime(ctx, base, ["sh", "-c", script])
    if returncode != 0:
        echo.warning(f"could not link filestore for '{dst_db}': {stderr}")


def copy_filestore(ctx, base, src_db, dst_db):
    """Copy *src_db*'s filestore onto *dst_db*'s inside the runtime.

    Best effort like ``link_filestore``: warns when the data dir cannot
    be determined or the copy fails, and skips silently when the source
    has no filestore. Unlike the link, the target gets its own
    independent copy — slower and larger, but isolated from the source.

    Outside a project (*base* ``None``) there is no project filestore —
    the copy is skipped with an info note.
    """
    if base is None:
        echo.info(
            "No Osh project — skipping filestore copy " f"('{src_db}' -> '{dst_db}').",
            err=True,
        )
        return
    src, dst = filestore_path(base, src_db), filestore_path(base, dst_db)
    if src is None:
        echo.warning("could not determine Odoo data_dir; filestore not copied.")
        return
    returncode, _, _ = run_in_runtime(ctx, base, ["test", "-d", src])
    if returncode != 0:
        return
    script = (
        f"rm -rf {shlex.quote(dst)} && cp -Rp {shlex.quote(src)} {shlex.quote(dst)}"
    )
    returncode, _, stderr = run_in_runtime(ctx, base, ["sh", "-c", script])
    if returncode != 0:
        echo.warning(f"could not copy filestore for '{dst_db}': {stderr}")


def move_filestore(ctx, base, src, dst):
    """Move the filestore *src* to *dst* inside the runtime.

    Returns True when the move happened and False when *src* does not
    exist — ``-e``/``-L`` together also match dangling symlinks, so an
    orphaned filestore link still moves. *dst* is never overwritten: an
    existing destination (file, directory or symlink) is an error, as is
    any other failure. Nothing is ever deleted.
    """
    returncode, _, stderr = run_in_runtime(
        ctx,
        base,
        [
            "sh",
            "-c",
            'if [ ! -e "$1" ] && [ ! -L "$1" ]; then exit 10; fi; '
            'if [ -e "$2" ] || [ -L "$2" ]; then exit 11; fi; '
            'mv -- "$1" "$2"',
            "sh",
            src,
            dst,
        ],
    )
    if returncode is None:
        raise click.ClickException(
            f"Could not move filestore '{src}' to '{dst}': command not found"
        )
    if returncode == 10:
        return False
    if returncode == 11:
        raise click.ClickException(
            f"Cannot move filestore '{src}' to '{dst}': destination exists."
        )
    if returncode != 0:
        raise click.ClickException(
            f"Could not move filestore '{src}' to '{dst}': {stderr.strip()}"
        )
    return True


def db_exists(base, db_name, ctx=None, *, dry_run=False):
    """Return True if the PostgreSQL database exists.

    In *dry_run* mode the probe still runs where it is side-effect free
    (host runtime); runtimes where probing would start a container report
    "does not exist" unless the stack is already up.
    """
    returncode, _, _ = run_in_runtime(
        ctx, base, ["psql", "-d", db_name, "-c", "SELECT 1"], dry_run=dry_run
    )
    # A failed connection means the database does not exist (or psql is
    # missing); in either case the database is not usable here.
    return returncode == 0


def database_exists(base, db_name, ctx=None, *, dry_run=False):
    """Return whether *db_name* exists: True, False, or None when unknown.

    The check queries the PostgreSQL catalog from a maintenance database
    (``postgres``, then ``template1``) — it answers whether the database
    exists, separately from whether the current role may connect to it.
    Only a clean ``t``/``f`` answer counts; connection failures, missing
    tools and runtimes that cannot be probed without side effects report
    ``None`` (unknown), never a guessed answer.
    """
    for maintenance in ("postgres", "template1"):
        try:
            returncode, stdout, _ = run_in_runtime(
                ctx,
                base,
                [
                    "psql",
                    "-X",
                    "-w",
                    "-tA",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-v",
                    f"database_name={db_name}",
                    "-d",
                    maintenance,
                ],
                input=(
                    "SELECT EXISTS (SELECT FROM pg_catalog.pg_database "
                    "WHERE datname::text = :'database_name');"
                ),
                dry_run=dry_run,
            )
        except click.ClickException:
            # The runtime itself is unavailable (e.g. a stopped Docker
            # stack in dry-run) — the probe could not run, which is
            # "unknown", not "absent".
            return None
        if returncode == 0 and stdout.strip() in ("t", "f"):
            return stdout.strip() == "t"
    return None


def require_database_status(base, db_name, ctx=None):
    """Return True/False for *db_name*'s existence, failing closed.

    Names over PostgreSQL's 63-byte identifier limit are rejected, and
    an unreachable probe is an error: copy, drop and restore must never
    treat "unknown" as "absent" and destroy a database they cannot see.
    """
    if len(str(db_name).encode("utf-8")) > 63:
        raise click.ClickException(
            f"Database name '{db_name}' exceeds PostgreSQL's 63-byte limit."
        )
    status = database_exists(base, db_name, ctx=ctx)
    if status is None:
        raise click.ClickException(
            f"Could not determine whether database '{db_name}' exists; "
            "check the PostgreSQL connection."
        )
    return status


def drop_db(base, db_name, ctx=None):
    """Drop a PostgreSQL database if it exists."""
    # `dropdb` is expected to fail when the database does not exist; the
    # result is ignored so callers can call this defensively.
    run_in_runtime(ctx, base, ["dropdb", db_name])


def create_db(base, db_name, ctx=None):
    """Create a fresh PostgreSQL database."""
    returncode, _, stderr = run_in_runtime(ctx, base, ["createdb", db_name], text=False)
    if returncode is None:
        raise RuntimeError("Could not locate `createdb`. Is PostgreSQL installed?")
    if returncode != 0:
        raise RuntimeError(
            f"Could not create database '{db_name}': {decode_stderr(stderr)}"
        )


def copy_db(base, from_db, to_db, ctx=None, *, filestore="link", replace=True):
    """Copy *from_db* to *to_db*, replacing the target if it exists.

    ``CREATE DATABASE ... TEMPLATE`` — a fast filesystem-level clone — is
    used when nothing else is connected to *from_db*. Open connections
    prompt on a TTY: either close them for the clone, or take the slower
    ``pg_dump``/``pg_restore`` path — which streams through a host temp
    file so both halves show progress, and works on a live database.

    *filestore* controls what happens to the target's filestore:
    ``"link"`` (default) symlinks it onto the source's so copied
    attachments resolve immediately; ``"copy"`` gives the target its own
    independent copy; ``"none"`` leaves it untouched.

    *replace* gates the pre-copy ``dropdb``: callers that only verified
    the target was absent pass ``False`` so a database appearing in the
    meantime fails the copy instead of being silently destroyed.
    """
    if from_db == to_db:
        raise click.ClickException("Source and target database are the same.")
    started = time.monotonic()
    maintenance = _maintenance_db(base, ctx=ctx)
    fast_clone = maintenance is not None and _ensure_source_idle(
        base, maintenance, from_db, ctx=ctx
    )
    if replace:
        drop_db(base, to_db, ctx=ctx)
    if not fast_clone or not _template_copy(base, maintenance, from_db, to_db, ctx=ctx):
        _dump_restore_copy(base, from_db, to_db, ctx=ctx)
    if filestore == "link":
        link_filestore(ctx, base, from_db, to_db)
    elif filestore == "copy":
        copy_filestore(ctx, base, from_db, to_db)
    echo.success(
        f"Copied database '{from_db}' to '{to_db}' "
        f"in {human_duration(time.monotonic() - started)}",
        err=True,
    )


def list_db_names(base, ctx=None):
    """Return this project's database names, like ``osh db list``.

    Runs ``psql -l`` inside the runtime and keeps only names under the
    generated ``<project>-`` prefix, matching ``osh db list`` without
    ``--all``. Outside a project (*base* ``None``) there is no prefix —
    every database name is returned. Returns an empty list when the
    listing fails.
    """
    returncode, stdout, _ = run_in_runtime(ctx, base, ["psql", "-l"])
    if returncode != 0:
        return []
    prefix = project_db_prefix(base) if base is not None else ""
    return [
        name for name in _list_db_names(stdout) if not prefix or name.startswith(prefix)
    ]


def _psql_table_split(output):
    """Split ``psql -l`` output at the ``---+---`` separator line.

    Returns ``(lines, sep_index)``; *sep_index* is None when the output
    does not look like a ``psql -l`` table.
    """
    lines = output.splitlines()
    sep = next(
        (
            i
            for i, line in enumerate(lines)
            if line.strip() and set(line.strip()) <= {"-", "+"}
        ),
        None,
    )
    return lines, sep


def _list_db_names(output):
    """Return the database names listed in ``psql -l`` output."""
    lines, sep = _psql_table_split(output)
    if sep is None:
        return []
    return [line.split("|", 1)[0].strip() for line in lines[sep + 1 :] if "|" in line]


def _maintenance_db(base, ctx=None, *, exclude=()):
    """Return a database name usable for maintenance queries, or None.

    *exclude* names are skipped — a maintenance connection must never be
    one of the databases a caller is about to rename, since an open
    session blocks ``ALTER DATABASE ... RENAME``.
    """
    excluded = set(exclude)
    for name in ("postgres", "template1"):
        if name in excluded:
            continue
        returncode, _, _ = psql(base, name, "SELECT 1", ctx=ctx)
        if returncode == 0:
            return name
    return None


def _ensure_source_idle(base, maintenance, from_db, ctx=None):
    """Ensure no client session holds *from_db* open for a TEMPLATE clone.

    Returns True when the source has no connections, or — on a TTY — when
    the user picks ``[c]`` and closing them succeeds. Returns False to
    take the pg_dump/pg_restore path, also the non-interactive default.
    """
    returncode, stdout, _ = psql(
        base,
        maintenance,
        "SELECT count(*) FROM pg_stat_activity WHERE datname = :'db'",
        variables={"db": from_db},
        ctx=ctx,
    )
    if returncode != 0:
        return False
    try:
        connections = int(stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return False
    if not connections:
        return True
    if not sys.stdin.isatty():
        echo.info(
            f"Database '{from_db}' is in use by {connections} connection(s); "
            "using pg_dump/pg_restore.",
            err=True,
        )
        return False
    choice = choose(
        f"Database '{from_db}' is in use by {connections} connection(s).",
        [
            ("c", f"Close them and clone '{from_db}' (fast)"),
            ("s", "Keep them and copy with pg_dump/pg_restore (slower)"),
            ("a", "Abort"),
        ],
        default="s",
        prompt="Choice",
        case_sensitive=False,
    )
    if choice == "a":
        raise click.Abort()
    if choice != "c":
        return False
    returncode, _, _ = psql(
        base,
        maintenance,
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
        " WHERE datname = :'db' AND pid <> pg_backend_pid()",
        variables={"db": from_db},
        ctx=ctx,
    )
    return returncode == 0


def _template_copy(base, maintenance, from_db, to_db, ctx=None):
    """Clone *from_db* into *to_db* via ``CREATE DATABASE ... TEMPLATE``."""
    returncode, _, stderr = psql(
        base,
        maintenance,
        'CREATE DATABASE :"to" TEMPLATE :"from"',
        variables={"to": to_db, "from": from_db},
        ctx=ctx,
    )
    if returncode != 0:
        echo.warning(
            f"Could not clone '{from_db}' ({stderr.strip()})"
            " — falling back to pg_dump/pg_restore.",
            err=True,
        )
        return False
    return True


def _dump_restore_copy(base, from_db, to_db, ctx=None):
    """Copy via ``pg_dump`` into a temp file restored by ``pg_restore``."""
    create_db(base, to_db, ctx=ctx)
    with tempfile.NamedTemporaryFile(prefix="osh-dump-", suffix=".dump") as dump:
        dump_path = Path(dump.name)
        with file_progress(dump_path, f"Dumping '{from_db}'"):
            returncode, _, stderr = run_in_runtime(
                ctx,
                base,
                ["pg_dump", "-Fc", from_db],
                stdout=dump,
            )
        if returncode is None:
            raise RuntimeError("Could not locate `pg_dump`. Is PostgreSQL installed?")
        if returncode != 0:
            raise RuntimeError(f"Could not dump database '{from_db}': {stderr}")
        dump.seek(0)
        with stdin_progress(dump, dump_path, f"Restoring '{to_db}'"):
            returncode, _, stderr = run_in_runtime(
                ctx,
                base,
                ["pg_restore", "--no-owner", "-d", to_db],
                stdin=dump,
            )
        if returncode is None:
            raise RuntimeError(
                "Could not locate `pg_restore`. Is PostgreSQL installed?"
            )
        if returncode != 0:
            raise RuntimeError(
                f"Could not copy database '{from_db}' to '{to_db}': {stderr}"
            )


def run_psql_script(base, db_name, script_path, ctx=None):
    """Execute a SQL script against *db_name* using psql."""
    returncode, _, stderr = run_in_runtime(
        ctx,
        base,
        ["psql", "-d", db_name],
        input=script_path.read_text(encoding="utf-8"),
    )
    if returncode is None:
        raise RuntimeError("Could not locate `psql`. Is PostgreSQL installed?")
    if returncode != 0:
        raise RuntimeError(
            f"Failed to run SQL script on '{db_name}': {decode_stderr(stderr)}"
        )


def psql(
    base, db_name, sql, *, field_separator=None, variables=None, env=None, ctx=None
):
    """Run *sql* via psql and return ``(returncode, stdout, stderr)``.

    The SQL is piped through stdin rather than ``-c`` so large statements
    cannot hit the per-argument size limit. It must also go through stdin
    for ``:'key'`` references to work at all: psql interpolates variables
    only into input read from stdin or a file, never into ``-c``.

    *variables* are passed as ``psql -v key=value`` assignments so the
    statement can reference them as ``:'key'`` — psql quotes them as SQL
    literals using the server connection's escaping rules, so no value
    ever needs manual escaping.

    Trade-off: ``-v`` values land in the ``psql`` argv, which is
    world-readable via ``/proc/<pid>/cmdline`` while the query runs. If a
    value ever is sensitive, use ``\\getenv`` (psql 14+) with
    ``run_in_runtime(env=...)`` instead.

    ``run_in_runtime`` supplies the ``PG*`` connection variables from the
    project Odoo config; *env* merges extra variables into the psql
    process environment, so ``\\getenv`` can pick them up inside scripts
    (psql 14+).
    """
    # ON_ERROR_STOP makes psql exit non-zero on SQL errors, like -c does.
    args = ["psql", "-d", db_name, "-t", "-A", "-v", "ON_ERROR_STOP=1"]
    for key, value in (variables or {}).items():
        args += ["-v", f"{key}={value}"]
    if field_separator:
        args += ["-F", field_separator]
    returncode, stdout, stderr = run_in_runtime(ctx, base, args, input=sql, env=env)
    if returncode is None:
        raise click.ClickException("Could not locate `psql`. Is PostgreSQL installed?")
    return returncode, stdout, stderr


def psql_rows(base, db_name, sql, **kwargs):
    """Run *sql* like :func:`psql`, returning ``(returncode, rows, stderr)``.

    *rows* is a list of field lists split on the effective field separator
    (``field_separator`` if given, else psql's default ``|``).
    """
    returncode, stdout, stderr = psql(base, db_name, sql, **kwargs)
    sep = kwargs.get("field_separator") or "|"
    rows = [line.split(sep) for line in stdout.splitlines()]
    return returncode, rows, stderr


def filestore_path(base, db_name):
    """Return the filestore path for *db_name* inside the runtime, or None."""
    data_dir = resolve_runtime(base).odoo_data_dir(base)
    if data_dir is None:
        return None
    return f"{data_dir}/filestore/{db_name}"


def find_filestore_links(ctx, base, path, *, dry_run=False):
    """Return sorted names of sibling symlinks that directly name a runtime filestore."""
    target = PurePosixPath(path)
    script = PATH_PARENT_PROBE + (
        'path_parent_accessible "$1" || exit 12; '
        'if [ ! -e "$1" ] && [ ! -L "$1" ]; then exit 0; fi; '
        '[ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ] || exit 12; '
        'cd -P "$1" || exit 12; root=$(pwd -P) || exit 12; '
        "for link in ./* ./.[!.]* ./..?*; do "
        '[ -L "$link" ] && [ "${link#./}" != "$2" ] || continue; '
        'dest=$(readlink -- "$link") || exit 12; '
        'while :; do case "$dest" in */) dest=${dest%/};; '
        "*/.) dest=${dest%/.};; *) break;; esac; done; "
        'case "$dest" in /*) ;; *) dest="$root/$dest";; esac; '
        '[ "${dest##*/}" = "$2" ] || continue; '
        "parent=${dest%/*}; "
        'dir=$(cd -P "${parent:-/}" 2>/dev/null && pwd -P) || continue; '
        'if [ "$dir" = "$root" ]; then printf "%s\\000" "${link#./}" || exit 12; fi; '
        "done; exit 0"
    )
    status, stdout, stderr = run_in_runtime(
        ctx,
        base,
        ["sh", "-c", script, "sh", str(target.parent), target.name],
        dry_run=dry_run,
    )
    if status != 0:
        raise click.ClickException(
            f"Could not inspect filestore links for '{target.name}': {stderr}"
        )
    return tuple(sorted(stdout[:-1].split("\0"))) if stdout else ()


def resolve_db_name(base, verbose=False, branch=None):
    """Resolve the database name for the current context.

    Returns the configured database for the current branch, a database matching
    a glob pattern, the configured default, or a generated ``<project>-<branch>``
    name. There is no global "last used" fallback.

    *base* ``None`` means "no project": there is no branch→database mapping
    and no project name to generate one from, so ``None`` is returned.
    """
    if base is None:
        return None
    branch = resolve_branch(base, branch)
    db_name = _resolve_config_db_name(base, branch)
    if db_name is None:
        db_name = _branch_db_name(base, branch)
    if verbose:
        echo.info(f"Using database: {db_name}", err=True)
    return db_name


def get_last_db(base):
    """Return the last used database name recorded for the project, or None."""
    return get_project_config(base, "db", "last_db")


def set_last_db(base, db_name):
    """Record *db_name* as the most recently used database.

    A no-op outside a project (*base* ``None``) — there is no project
    config to record it in.
    """
    if base is None or not db_name:
        return
    cfg = load_osh_config(base)
    cfg.set("db", "last_db", db_name)
    save_osh_config(base, cfg)


def resolve_db_name_for_run(base, verbose=False, ctx=None, dry_run=False):
    """Resolve the database name for the current context, prompting if missing.

    If the branch's resolved database does not exist, prompt in an interactive
    terminal to reuse the last used database, create it, or copy the last
    used one onto it. In non-interactive mode raise a
    ``click.ClickException`` with instructions. In *dry_run* mode the
    existence probe only runs where it is side-effect free.
    """
    branch = resolve_branch(base, None)
    db_name = resolve_db_name(base, verbose=False, branch=branch)
    if db_exists(base, db_name, ctx=ctx, dry_run=dry_run):
        if verbose:
            echo.info(f"Using database: {db_name}", err=True)
        return db_name

    last_db = get_last_db(base)
    if last_db == db_name:
        last_db = None

    if sys.stdin.isatty():
        action, name = _prompt_for_missing_db(base, branch, db_name, last_db, ctx=ctx)
        if action == "create":
            create_db(base, name, ctx=ctx)
        return name
    _raise_missing_db_error(base, branch, db_name, last_db)


def _prompt_for_missing_db(base, branch, db_name, last_db, ctx=None):
    """Prompt the user when the branch's database is missing.

    Returns ``("use", last_db)`` when a database is picked — the branch is
    re-mapped to it — ``("create", db_name)`` for a new empty
    database, or ``("copy", db_name)`` after copying the last used database
    onto *db_name* — with its filestore linked (``[c]``) or fully copied
    (``[f]``). The "create" database itself is left for the caller (or
    Odoo) to create. ``[a] Abort`` raises ``click.Abort``.
    """
    last_db_exists = bool(last_db) and db_exists(base, last_db, ctx=ctx)
    db_names = list_db_names(base, ctx=ctx)
    options = []
    if last_db_exists:
        options.append(("u", f"Use the last used database '{last_db}'"))
    options.append(("n", f"New database '{db_name}'"))
    if last_db_exists:
        options.append(("c", f"Copy database '{db_name}' from '{last_db}'"))
        options.append(
            (
                "f",
                f"Full copy '{db_name}' from '{last_db}' "
                "(database + filestore copy)",
            )
        )
    if db_names:
        options.append(("s", "Select an existing database"))
    options.append(("a", "Abort"))

    echo.warning(f"Database '{db_name}' does not exist.")
    choice = choose(
        None,
        options,
        default=options[0][0],
        prompt="Choice",
        case_sensitive=False,
    )

    if choice == "a":
        raise click.Abort()
    if choice == "u":
        set_project_config(base, "db", branch, last_db)
        return "use", last_db
    if choice in ("c", "f"):
        copy_db(
            base,
            last_db,
            db_name,
            ctx=ctx,
            filestore="copy" if choice == "f" else "link",
            # The target was probed absent moments ago — a database that
            # appears since must fail the copy, never be dropped.
            replace=False,
        )
        set_last_db(base, db_name)
        return "copy", db_name
    if choice == "s":
        selected = choose_db_name(base, ctx=ctx, names=db_names)
        set_project_config(base, "db", branch, selected)
        return "use", selected
    return "create", db_name


def choose_db_name(base, ctx=None, *, names=None):
    """Interactively pick an existing database and return its name.

    *names* may carry an already-fetched ``list_db_names`` result to avoid
    listing twice.
    """
    if names is None:
        names = list_db_names(base, ctx=ctx)
    if not names:
        raise click.ClickException("No databases found.")
    return choose(
        "Select a database:",
        [(name, name) for name in names],
        prompt="Database",
        case_sensitive=False,
    )


def _raise_missing_db_error(base, branch, db_name, last_db):
    """Raise a clear error when the branch's database is missing in non-TTY."""
    lines = [
        f"Database '{db_name}' does not exist.",
        "Use one of:",
        f"  osh db set <db> --branch {branch}",
        f"  osh db copy {last_db or '<from>'} {db_name}",
        "  osh db restore <backup>",
        "  osh odoo -d <db>",
    ]
    raise click.ClickException("\n".join(lines))


def _resolve_config_db_name(base, branch):
    """Return the configured database for *branch*, or None if unconfigured.

    Values are sanitized to keep the resolved name safe for PostgreSQL
    and Odoo's ``--db-filter``.
    """
    cfg = load_osh_config(base)
    if not cfg.has_section("db"):
        return None

    entry = _find_db_entry(cfg, branch)
    if entry is None:
        return None

    key, value = entry
    if not isinstance(value, str) or not value.strip():
        raise click.ClickException(
            f"Invalid database name for '{key}' in the [db] section of "
            f".osh/config.toml: {value!r}. Use a database name."
        )
    if value.strip().lower() == "auto":
        raise click.ClickException(
            f"The 'auto' marker for '{key}' in the [db] section of "
            ".osh/config.toml is no longer supported — an unmapped branch "
            f"already falls back to the generated name. Remove it with: "
            f"osh db unset --branch {key}"
        )
    return sanitize_db_name(value)


def _find_db_entry(cfg, branch):
    """Return the ``(key, value)`` mapping in ``[db]`` that applies to *branch*.

    Priority: exact branch name, then the longest matching glob pattern, then
    the ``default`` key. Returns None when nothing matches.
    """
    if cfg.has_option("db", branch):
        return branch, cfg.get("db", branch)

    matches = [
        (key, value)
        for key, value in cfg.items("db")
        if key != "default" and fnmatch.fnmatchcase(branch, key)
    ]
    if matches:
        return max(matches, key=lambda item: len(item[0]))

    if cfg.has_option("db", "default"):
        return "default", cfg.get("db", "default")

    return None


def project_db_prefix(base):
    """Return the ``<project>-`` prefix shared by generated database names.

    ``osh db list`` filters on this prefix and generated names start with
    it, so a very long project name keeps a stable truncated prefix.
    Hashed names keep only a 38-character stem before the
    ``_osh_<digest><suffix>`` marker (up to 25 bytes for ``_oshtest``
    test names), so the slug is shortened past 37 chars — prefix plus
    dash then never exceeds the 38 characters that always survive —
    and ``db list`` still finds every generated name.
    """
    slug = _sanitize_db_name_chars(env_root(base).name)
    if len(slug) > 37:
        slug = slug[:32]
    return f"{slug}-"


def _branch_db_name(base, branch):
    """Return the auto-generated database name for a git branch."""
    return _generated_db_name(base, branch)


def resolve_test_db_name(base, current_db, test_db):
    """Return the test database name to use.

    If *test_db* is provided, it wins. If *current_db* is True, the current
    branch's configured database is used. Otherwise the default
    ``<project>-<branch>_oshtest`` name is returned.
    """
    if test_db:
        return sanitize_db_name(test_db)
    if current_db:
        current = resolve_db_name(base, verbose=False)
        if current:
            return current
    branch = resolve_branch(base, None)
    return _generated_db_name(base, branch, suffix=_TEST_DB_SUFFIX)


def _generated_db_name(base, branch, suffix=""):
    """Return the deterministic generated database name for *branch*.

    Simple ``<project>-<branch>`` names are preserved verbatim, and a
    ``/`` encodes as a readable ``--``: ``fix/portal-count`` becomes
    ``<project>-fix--portal-count``, still distinct from the plain
    ``fix-portal-count`` branch's name. A literal ``--`` in the branch,
    or a slash adjacent to a hyphen that would produce ``---``, cannot
    be told apart from that encoding. Like names needing other
    sanitizing, names over PostgreSQL's 63-byte limit, and names
    containing the ``_osh_`` digest delimiter, they get a deterministic
    ``_osh_<sha256[:12]>`` suffix so distinct branches can never
    silently share a database. The ``--`` form only disambiguates
    *generated* names; explicit ``osh db set`` mappings are verbatim.

    A plain branch whose readable name would end in ``_oshtest``
    (``main_oshtest``) is hashed too: that suffix is reserved for the
    *test* database of the matching branch (``main`` ->
    ``<project>-main_oshtest``), so a generated name can never be
    mistaken for — or dropped as — a sibling's test database. Legacy
    ``-test``-suffixed databases are left alone; reattach an existing
    database by mapping the branch to its actual name.
    """
    project = env_root(base).name
    encoded_branch = branch.replace("/", "--")
    raw = f"{project}-{encoded_branch}{suffix}"
    candidate = project_db_prefix(base) + _sanitize_db_name_chars(
        f"{encoded_branch}{suffix}"
    )
    if (
        candidate == raw
        and "--" not in branch
        and "---" not in encoded_branch
        and len(candidate) <= 63
        and "_osh_" not in candidate
        and (suffix or not candidate.endswith(_TEST_DB_SUFFIX))
    ):
        return candidate
    digest = hashlib.sha256(f"{project}\0{branch}\0{suffix}".encode()).hexdigest()[:12]
    marker = f"_osh_{digest}{suffix}"
    stem = candidate.removesuffix(suffix)
    return f"{stem[: 63 - len(marker)]}{marker}"


def get_database_version(base, db_name, ctx=None):
    """Return the installed Odoo version of *db_name* as a (major, minor) tuple.

    This reads the ``latest_version`` of the ``base`` module, which tracks the
    Odoo version used when the database was installed/last updated.
    """
    returncode, stdout, _ = run_in_runtime(
        ctx,
        base,
        [
            "psql",
            "-d",
            db_name,
            "-t",
            "-A",
            "-c",
            "SELECT latest_version FROM ir_module_module WHERE name = 'base'",
        ],
    )
    if returncode != 0 or not stdout:
        return None
    match = re.search(r"(\d+)\.(\d+)", stdout.strip().splitlines()[0])
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))

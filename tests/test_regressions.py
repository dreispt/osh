"""Regression tests — each case names the bug it protects against."""

import re
import subprocess
import sys

from click.testing import CliRunner

from osh.cli import main
from osh.db import get_project_config, set_project_config

from .helpers import git, make_bare_repo


def test_bare_init_binds_runtime_init_options(tmp_path, monkeypatch, user_config):
    """A bare ``osh init`` must bind the merged runtime init options.

    ``osh init`` with no arguments dispatches through the group callback,
    which invoked the default command via ``ctx.invoke(command)`` — a path
    that fills defaults from the command's static params only and never
    runs ``parse_args``. The runtime options merged dynamically by
    ``get_params`` (e.g. venv's ``--odoo-source``) were never bound, so a
    stored ``init.runtime`` default crashed init with
    ``AttributeError: 'Init' object has no attribute 'odoo_source'``.
    """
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

    result = CliRunner().invoke(main, ["init"])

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

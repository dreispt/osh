"""Acceptance tests for the ``osh env`` command surface and its shortcuts.

``osh env`` is the canonical home of the project environment lifecycle:
``init``, ``info``, ``update``, ``add``/``remove``/``list`` for extra addon
directories, and ``stop``. ``osh init`` and ``osh stop`` stay as permanent
shortcuts that print a ``Running osh env ...`` informational line instead
of a deprecation warning.
"""

import inspect
import json
import subprocess

import pytest
from click.testing import CliRunner

from osh.cli import main
from osh.config import get_project_config, set_project_config
from osh.sources import _install_source_plan
from osh.utils.odoo_layout import build_addons_paths

from .helpers import git, make_bare_repo


def _runner():
    """A ``CliRunner`` that keeps stderr separate on Click < 8.2."""
    options = (
        {"mix_stderr": False}
        if "mix_stderr" in inspect.signature(CliRunner).parameters
        else {}
    )
    return CliRunner(**options)


def _osh(*args):
    return _runner().invoke(main, list(args))


def _err(result):
    """stderr when separated, else the mixed output."""
    return result.stderr or result.output


def _rev_parse(repo, rev="HEAD"):
    """Return the sha *rev* resolves to in *repo*."""
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", rev],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_addons_dir(path, module="some_module"):
    """Create an addons directory holding one module at *path*."""
    mod = path / module
    mod.mkdir(parents=True)
    (mod / "__manifest__.py").write_text("{'name': 'Some Module'}\n")
    return path


def _install_odoo_source(tmp_path, tmp_project, name="odoo"):
    """Install a managed source clone tracking a bare upstream repo."""
    bare = make_bare_repo(tmp_path, name)
    link = _install_source_plan(
        name, "master", "cache", f"file://{bare}", tmp_project / ".osh"
    )
    return bare, link


class TestEnvCommandTree:
    """The ``osh env`` group exposes the full environment lifecycle."""

    def test_env_group_lists_lifecycle_commands(self):
        commands = main.commands["env"].commands
        for name in ("init", "info", "update", "add", "remove", "list", "stop"):
            assert name in commands, f"osh env {name} is missing"

    def test_no_addons_group(self):
        assert "addons" not in main.commands

    def test_env_overview_mentions_new_commands(self):
        result = _osh("env")
        assert result.exit_code == 0, result.output
        for word in ("update", "add", "remove", "list"):
            assert word in result.output


class TestEnvAddRemoveList:
    """``osh env add/remove/list`` manage extra addon directories."""

    def test_add_registers_local_dir(self, in_project, tmp_path):
        dep = _make_addons_dir(tmp_path / "payroll")

        result = _osh("env", "add", str(dep))

        assert result.exit_code == 0, result.output
        assert get_project_config(in_project, "addons", "paths") == [str(dep)]
        assert dep in build_addons_paths(in_project)

    def test_add_module_dir_registers_parent(self, in_project, tmp_path):
        dep = _make_addons_dir(tmp_path / "payroll")

        result = _osh("env", "add", str(dep / "some_module"))

        assert result.exit_code == 0, result.output
        assert get_project_config(in_project, "addons", "paths") == [str(dep)]

    def test_list_shows_registered_dirs(self, in_project, tmp_path):
        dep = _make_addons_dir(tmp_path / "payroll")
        set_project_config(in_project, "addons", "paths", [str(dep)])

        result = _osh("env", "list")

        assert result.exit_code == 0, result.output
        assert str(dep) in result.output

    def test_remove_unregisters_dir(self, in_project, tmp_path):
        dep = _make_addons_dir(tmp_path / "payroll")
        set_project_config(in_project, "addons", "paths", [str(dep)])

        result = _osh("env", "remove", str(dep))

        assert result.exit_code == 0, result.output
        assert get_project_config(in_project, "addons", "paths") == []
        assert dep not in build_addons_paths(in_project)


class TestShortcutInfoLine:
    """Shortcuts print ``Running osh env ...`` to stderr, not a warning."""

    def test_stop_shortcut_prints_running_line(self, in_project):
        result = _osh("stop")
        assert "Running osh env stop" in result.stderr
        assert "Running" not in result.stdout
        assert "deprecat" not in result.stderr.lower()

    def test_env_stop_prints_no_running_line(self, in_project):
        result = _osh("env", "stop")
        assert "Running" not in result.stderr
        assert "Running" not in result.output

    def test_init_info_shortcut_prints_running_line(self, in_project):
        result = _osh("init", "info")
        assert "Running osh env info" in result.stderr

    def test_init_extra_addons_add_prints_running_line(self, in_project, tmp_path):
        dep = _make_addons_dir(tmp_path / "payroll")
        result = _osh("init", "extra-addons", "add", str(dep))
        assert "Running osh env add" in result.stderr
        assert get_project_config(in_project, "addons", "paths") == [str(dep)]

    def test_init_extra_addons_list_prints_running_line(self, in_project):
        result = _osh("init", "extra-addons", "list")
        assert "Running osh env list" in result.stderr

    def test_init_extra_addons_remove_prints_running_line(self, in_project, tmp_path):
        dep = _make_addons_dir(tmp_path / "payroll")
        set_project_config(in_project, "addons", "paths", [str(dep)])
        result = _osh("init", "extra-addons", "remove", str(dep))
        assert "Running osh env remove" in result.stderr
        assert get_project_config(in_project, "addons", "paths") == []

    def test_silent_suppresses_running_line(self, in_project):
        result = _osh("--silent", "stop")
        assert "Running" not in result.stderr
        assert "Running" not in result.output

    def test_json_suppresses_running_line(self, in_project):
        result = _osh("init", "info", "--json")
        assert result.exit_code == 0, result.output
        json.loads(result.stdout)
        assert "Running" not in result.stderr

    def test_help_prints_no_running_line(self, in_project):
        for args in (
            ["stop", "--help"],
            ["init", "--help"],
            ["init", "info", "--help"],
        ):
            result = _osh(*args)
            assert result.exit_code == 0, result.output
            assert "Running" not in result.stderr
            assert "Running" not in result.output


class TestRemovedInitOptions:
    """Source-refresh flags on init are usage errors pointing at env update."""

    @pytest.mark.parametrize(
        "args",
        [
            ["env", "init", "--update-sources"],
            ["env", "init", "--ref", "odoo=19.0"],
            ["env", "init", "--date", "2026-10-15"],
            ["env", "init", "--force"],
            ["init", "--update-sources"],
            ["init", "--ref", "odoo=19.0"],
            ["init", "--date", "odoo=2026-10-15"],
            ["init", "--force"],
        ],
    )
    def test_removed_options_exit_2_and_point_to_env_update(self, in_project, args):
        result = _osh(*args)
        assert result.exit_code == 2, (args, result.output)
        assert "osh env update" in _err(result)


class TestEnvUpdate:
    """``osh env update [SOURCE...]`` refreshes managed sources."""

    def test_updates_all_project_sources(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        bare = make_bare_repo(tmp_path, "odoo")
        link = _install_source_plan(
            "odoo", "master", "cache", f"file://{bare}", tmp_project / ".osh"
        )
        set_project_config(tmp_project, "init", "version", "master")
        marker = tmp_path / "odoo" / "new-commit"
        marker.write_text("x")
        git(tmp_path / "odoo", "add", "-A")
        git(tmp_path / "odoo", "commit", "-m", "new")
        git(tmp_path / "odoo", "push", str(bare), "HEAD:master")
        pushed = _rev_parse(tmp_path / "odoo")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update")

        assert result.exit_code == 0, result.output
        assert _rev_parse(link) == pushed

    def test_selects_named_source_only(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        """Only the named source moves; the other keeps its old commit."""
        for name in ("odoo", "enterprise"):
            bare = make_bare_repo(tmp_path, name)
            link = _install_source_plan(
                name, "master", "cache", f"file://{bare}", tmp_project / ".osh"
            )
            if name == "odoo":
                odoo_old = _rev_parse(link)
            work = tmp_path / name
            (work / "new-commit").write_text("x")
            git(work, "add", "-A")
            git(work, "commit", "-m", "new")
            git(work, "push", str(bare), "HEAD:master")
        set_project_config(tmp_project, "init", "version", "master")
        set_project_config(tmp_project, "init", "edition", "ee")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "enterprise")

        assert result.exit_code == 0, result.output
        assert _rev_parse(tmp_project / ".osh" / "enterprise") == _rev_parse(
            tmp_path / "enterprise"
        )
        assert _rev_parse(tmp_project / ".osh" / "odoo") == odoo_old

    def test_unknown_source_is_usage_error(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        _install_odoo_source(tmp_path, tmp_project)
        set_project_config(tmp_project, "init", "version", "master")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "bogus")

        assert result.exit_code == 2
        assert "bogus" in _err(result)

    def test_source_outside_edition_is_usage_error(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        _install_odoo_source(tmp_path, tmp_project)
        set_project_config(tmp_project, "init", "version", "master")
        set_project_config(tmp_project, "init", "edition", "ce")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "enterprise")

        assert result.exit_code == 2
        assert "enterprise" in _err(result)

    def test_named_pin_for_unselected_source_is_usage_error(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        for name in ("odoo", "enterprise"):
            _install_odoo_source(tmp_path, tmp_project, name)
        set_project_config(tmp_project, "init", "version", "master")
        set_project_config(tmp_project, "init", "edition", "ee")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "odoo", "--ref", "enterprise=abc1234")

        assert result.exit_code == 2
        assert "enterprise" in _err(result)

    def test_ref_pin_updates_selected_source(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        bare = make_bare_repo(tmp_path, "odoo")
        link = _install_source_plan(
            "odoo", "master", "cache", f"file://{bare}", tmp_project / ".osh"
        )
        set_project_config(tmp_project, "init", "version", "master")
        work = tmp_path / "odoo"
        (work / "pinned").write_text("x")
        git(work, "add", "-A")
        git(work, "commit", "-m", "pinned")
        pinned = _rev_parse(work)
        (work / "newer").write_text("x")
        git(work, "add", "-A")
        git(work, "commit", "-m", "newer")
        git(work, "push", str(bare), "HEAD:master")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "odoo", "--ref", f"odoo={pinned}")

        assert result.exit_code == 0, result.output
        assert _rev_parse(link) == pinned


class TestShortShaPins:
    """``--ref`` accepts abbreviated shas of 7-39 hex characters."""

    def test_short_sha_resolves(self, tmp_path, tmp_project, patch_cache, monkeypatch):
        bare = make_bare_repo(tmp_path, "odoo")
        link = _install_source_plan(
            "odoo", "master", "cache", f"file://{bare}", tmp_project / ".osh"
        )
        set_project_config(tmp_project, "init", "version", "master")
        work = tmp_path / "odoo"
        (work / "pinned").write_text("x")
        git(work, "add", "-A")
        git(work, "commit", "-m", "pinned")
        pinned = _rev_parse(work)
        (work / "newer").write_text("x")
        git(work, "add", "-A")
        git(work, "commit", "-m", "newer")
        git(work, "push", str(bare), "HEAD:master")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "odoo", "--ref", f"odoo={pinned[:8]}")

        assert result.exit_code == 0, result.output
        assert _rev_parse(link) == pinned

    def test_branch_name_wins_over_short_sha(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        """A branch whose name looks like a short sha is used as a branch."""
        bare = make_bare_repo(tmp_path, "odoo")
        link = _install_source_plan(
            "odoo", "master", "cache", f"file://{bare}", tmp_project / ".osh"
        )
        set_project_config(tmp_project, "init", "version", "master")
        work = tmp_path / "odoo"
        (work / "branchfile").write_text("x")
        git(work, "add", "-A")
        git(work, "commit", "-m", "branch commit")
        git(work, "branch", "deadbeef")
        git(work, "push", str(bare), "HEAD:master", "deadbeef:deadbeef")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "odoo", "--ref", "odoo=deadbeef")

        assert result.exit_code == 0, result.output
        assert _rev_parse(link) == _rev_parse(work, "deadbeef")

    def test_ambiguous_short_sha_lists_matches(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        """Two commits sharing the abbreviated prefix fail with both listed."""
        bare = make_bare_repo(tmp_path, "odoo")
        _install_source_plan(
            "odoo", "master", "cache", f"file://{bare}", tmp_project / ".osh"
        )
        set_project_config(tmp_project, "init", "version", "master")
        work = tmp_path / "odoo"
        # Two commits sharing a 7-char sha prefix: hash candidate commit
        # objects in Python until a prefix collides (birthday bound makes
        # this fast), then materialize only those two via plumbing.
        import hashlib

        head = _rev_parse(work)
        tree = _rev_parse(work, "HEAD^{tree}")
        body = (
            f"tree {tree}\nparent {head}\n"
            "author Test <test@test.com> 1760000000 +0000\n"
            "committer Test <test@test.com> 1760000000 +0000\n\n"
        )
        prefix = None
        seen = {}
        for i in range(2_000_000):
            content = f"{body}collision-{i}\n".encode()
            sha = hashlib.sha1(b"commit %d\0" % len(content) + content).hexdigest()
            key = sha[:7]
            if key in seen:
                prefix, (first_content, first_sha) = key, seen[key]
                second_content, second_sha = content, sha
                break
            seen[key] = (content, sha)
        assert prefix is not None

        def _write_commit(content):
            return (
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(work),
                        "hash-object",
                        "-t",
                        "commit",
                        "-w",
                        "--stdin",
                    ],
                    input=content,
                    check=True,
                    capture_output=True,
                )
                .stdout.decode()
                .strip()
            )

        first = _write_commit(first_content)
        second = _write_commit(second_content)
        assert (first, second) == (first_sha, second_sha)
        # A merge commit keeps both colliding commits on the tracked branch.
        merge = subprocess.run(
            [
                "git",
                "-C",
                str(work),
                "commit-tree",
                tree,
                "-p",
                first,
                "-p",
                second,
                "-m",
                "merge",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        git(work, "update-ref", "refs/heads/master", merge)
        git(work, "reset", "--hard", "master")
        git(work, "push", str(bare), "master:master")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "odoo", "--ref", f"odoo={prefix}")

        assert result.exit_code != 0
        for sha in (first, second):
            assert sha[:7] in _err(result) or sha[:10] in _err(result)

    def test_unreachable_short_sha_fails(
        self, tmp_path, tmp_project, patch_cache, monkeypatch
    ):
        bare = make_bare_repo(tmp_path, "odoo")
        _install_source_plan(
            "odoo", "master", "cache", f"file://{bare}", tmp_project / ".osh"
        )
        set_project_config(tmp_project, "init", "version", "master")
        monkeypatch.chdir(tmp_project)

        result = _osh("env", "update", "odoo", "--ref", "odoo=0000000")

        assert result.exit_code == 1
        assert "full sha" in _err(result).lower() or "0000000" in _err(result)

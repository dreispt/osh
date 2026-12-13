"""Tests for init discovery and explicit setup."""

import inspect

import pytest
from click.testing import CliRunner

from osh.cli import main
from osh.db import set_project_config


def test_runtime_setup_hint_preserves_the_project_version(in_project):
    """After base setup, the runtime suggestion keeps the chosen Odoo series."""
    result = CliRunner().invoke(main, ["init", "19.0", "--edition", "ce", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Set up the runtime with: osh init venv 19.0" in result.output


@pytest.mark.parametrize("initialized", [False, True])
def test_bare_init_is_an_overview(tmp_path, initialized, monkeypatch):
    """Bare init guides users without inspecting or configuring a runtime."""
    if initialized:
        set_project_config(tmp_path, "run", "runtime", "missing-runtime")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OSH_INIT_VERSION", "20.0")
    before = set(tmp_path.rglob("*"))
    result = CliRunner().invoke(main, ["--no-input", "init"])
    assert result.exit_code == 0, result.output
    assert "osh init info" in result.output
    assert "osh init venv 20.0" in result.output
    assert "osh stop --list" in result.output
    assert "osh init --help" in result.output
    assert "missing-runtime" not in result.output
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    "result_value, flags, expect_hint",
    [
        (True, [], True),
        (False, [], False),
        (True, ["--dry-run"], False),
        (True, ["--fingerprint"], False),
        (True, ["--silent"], False),
    ],
)
def test_runtime_init_only_suggests_running_odoo_when_ready(
    in_project, monkeypatch, result_value, flags, expect_hint
):
    """Only a successful real setup suggests starting Odoo, on stderr."""
    from osh import echo
    from osh.utils.plugin_loader import get_runtime_class

    monkeypatch.setattr(
        get_runtime_class("host"), "init", lambda *args, **kwargs: result_value
    )
    runner_options = (
        {"mix_stderr": False}
        if "mix_stderr" in inspect.signature(CliRunner).parameters
        else {}
    )
    # ``--silent`` is a root option; ``--dry-run`` belongs to ``init``.
    pre_flags = [flag for flag in flags if flag == "--silent"]
    init_flags = [flag for flag in flags if flag != "--silent"]
    try:
        result = CliRunner(**runner_options).invoke(
            main,
            [
                *pre_flags,
                "init",
                "host",
                "20.0",
                "--edition",
                "ce",
                "--yes",
                *init_flags,
            ],
        )
    finally:
        echo.reset_cache()
    assert result.exit_code == 0, result.output
    assert (
        "Start Odoo with" in result.stderr and "osh odoo" in result.stderr
    ) is expect_hint
    assert "Start Odoo with" not in result.stdout


def test_status_outside_project_still_initialises(tmp_path, monkeypatch):
    """An explicit version outside a project still selects setup."""
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(main, ["init", "19.0", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Would create" in result.output


def test_version_argument_reinitialises(in_project, monkeypatch):
    """``osh init 19.0`` is setup, not status: the version is recorded."""
    result = CliRunner().invoke(main, ["init", "19.0", "--edition", "ce", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Initialised" in result.output
    from osh.db import get_project_config

    assert get_project_config(in_project, "init", "version") == "19.0"


def test_status_not_shown_when_setup_options_given(in_project):
    """Setup options like ``--edition`` switch ``osh init`` back to setup."""
    set_project_config(in_project, "init", "version", "19.0")

    result = CliRunner().invoke(main, ["init", "--edition", "ee", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Active runtime" not in result.output
    from osh.db import get_project_config

    assert get_project_config(in_project, "init", "edition") == "ee"


def test_old_runtime_commands_are_gone(in_project):
    """The retired command groups fail with an unknown-command error."""
    runner = CliRunner()
    for argv in (
        ["runtime", "status"],
        ["backend", "status"],
        ["venv", "init"],
        ["docker", "init"],
    ):
        result = runner.invoke(main, argv)
        assert result.exit_code != 0, argv
        assert "No such command" in result.output, argv

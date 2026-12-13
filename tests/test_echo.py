"""Tests for terminal output formatting."""

from click.testing import CliRunner

from osh.cli import main


def test_cli_echo_output_colored_in_terminal(tmp_project, monkeypatch):
    """A real ``osh`` command prints styled categories to a terminal."""
    monkeypatch.chdir(tmp_project)
    monkeypatch.setattr(
        "osh.commands.db_cmd.database_exists",
        lambda *args, **kwargs: None,
    )

    result = CliRunner().invoke(main, ["db", "show"], color=True)

    assert "\x1b[" in result.output
    assert "Exists:" in result.output

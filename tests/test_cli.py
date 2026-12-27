"""Tests for the ``osh`` root group: --version and global flags."""

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from osh.cli import main
from osh.utils.plugin_registry import PluginSpec, plugin_registry


@pytest.mark.parametrize(
    "args, example, pointer",
    [
        ([], "osh init venv 20.0", "osh --help"),
        (["db"], "osh db copy <source-db> --to-current", "osh db --help"),
    ],
)
def test_bare_group_shows_short_discovery(
    tmp_path, monkeypatch, args, example, pointer
):
    """Discovery works outside a project and leaves detailed flags to help."""
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    runner = CliRunner()
    summary = runner.invoke(main, ["--no-input", "-C", str(target), *args])
    assert summary.exit_code == 0, summary.output
    assert Path.cwd() == target
    assert example in summary.output
    assert pointer in summary.output
    assert "Options:" not in summary.output
    assert not list(target.iterdir())
    detailed = runner.invoke(main, [*args, "--help"])
    assert detailed.exit_code == 0, detailed.output
    assert "Options:" in detailed.output
    if args:
        assert "drop" in detailed.output
        assert "osh db drop" not in summary.output


def test_env_is_a_read_only_lifecycle_overview(tmp_path, monkeypatch):
    """An uninitialized checkout can discover lifecycle commands safely."""
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    overview = runner.invoke(main, ["env", "--no-input"])
    assert overview.exit_code == 0, overview.output
    assert "osh env init venv 20.0" in overview.output
    assert "osh env info" in overview.output
    assert "osh env --help" in overview.output
    assert "Options:" not in overview.output
    assert overview.output.index("osh env stop --list") < overview.output.rindex(
        "osh env stop"
    )
    assert not list(tmp_path.iterdir())
    details = runner.invoke(main, ["env", "-h"])
    assert details.exit_code == 0, details.output
    assert "Options:" in details.output and "Commands:" in details.output
    for name in ("init", "info", "stop"):
        assert re.search(rf"^  {name}\s", details.output, re.MULTILINE)
    root = runner.invoke(main, [])
    assert root.exit_code == 0, root.output
    assert "osh env" in root.output


def test_env_lifecycle_reuses_setup_and_inspection(in_project, monkeypatch):
    """The new paths preserve explicit init and the inspection JSON schema."""
    runner = CliRunner()
    setup = [
        "init",
        "host",
        "20.0",
        "--edition",
        "ce",
        "--dry-run",
        "--odoo-command",
        "custom-odoo",
    ]
    shortcut = runner.invoke(main, setup)
    alias = runner.invoke(main, ["env", *setup])
    assert shortcut.exit_code == alias.exit_code == 0, alias.output
    # The shortcut output is the canonical output plus its Running line.
    assert shortcut.output == "Running osh env init\n" + alias.output
    assert "Dry run" in alias.output

    monkeypatch.setattr(
        "osh.commands.init_info_cmd.database_exists",
        lambda *a, **kw: None,
    )
    shortcut = runner.invoke(main, ["init", "info", "--json"])
    alias = runner.invoke(main, ["env", "info", "--json"])
    assert shortcut.exit_code == alias.exit_code == 0, alias.output
    facts = json.loads(alias.output)
    assert facts == json.loads(shortcut.output)
    assert facts["project"] == str(in_project)


def test_discovery_uses_registered_metadata_without_loading_runtime_or_plugin(
    tmp_path, monkeypatch
):
    """A discovery view never loads unavailable or lazy implementations."""
    from osh.cli_utils import LazyCommand

    monkeypatch.chdir(tmp_path)

    def fail(*args, **kwargs):
        pytest.fail("Discovery loaded an implementation")

    monkeypatch.setattr(
        "osh.commands.init_cmd.runtime_meta",
        lambda: {"host": "Host", "custom": "Custom runtime"},
    )
    monkeypatch.setattr("osh.commands.init_cmd.get_runtime_class", fail)
    backup = main.commands["db"].commands.get("backup")
    if isinstance(backup, LazyCommand):
        monkeypatch.setattr(backup, "load", fail)
    runner = CliRunner()
    for args in (["init"], ["init", "--help"], ["db"], ["db", "--help"]):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        if args == ["init", "--help"]:
            assert "custom" in result.output
    monkeypatch.delitem(main.commands["db"].commands, "backup", raising=False)
    result = runner.invoke(main, ["db"])
    assert result.exit_code == 0, result.output
    assert "osh db backup " not in result.output


def test_version_flag_prints_version():
    """``osh --version`` prints the installed version."""
    result = CliRunner().invoke(main, ["--version"])

    assert result.exit_code == 0, result.output
    assert re.search(r"osh, version \d+\.\d+", result.output)


def test_version_flag_includes_git_hash_in_checkout():
    """Inside a git checkout, ``osh --version`` appends the commit hash."""
    osh_repo = Path(__file__).resolve().parent.parent

    result = CliRunner().invoke(main, ["--version"])

    assert result.exit_code == 0, result.output
    if (osh_repo / ".git").exists():
        assert re.search(r"\+g?[0-9a-f]{7,}", result.output)


def test_version_flag_hides_builtin_plugins():
    """``osh --version`` does not list the bundled plugins."""
    result = CliRunner().invoke(main, ["--version"])

    assert result.exit_code == 0, result.output
    assert "plugins:" not in result.output
    assert "osh-backup" not in result.output


def test_version_flag_lists_installed_plugins():
    """``osh --version`` lists pip-installed plugins with package and version."""
    spec = PluginSpec(
        name="demo",
        target_ref="osh_demo.cli",
        kind="entry_point",
        version="0.4.0",
        package="osh-demo",
    )
    plugin_registry().specs["demo"] = spec
    try:
        result = CliRunner().invoke(main, ["--version"])
    finally:
        del plugin_registry().specs["demo"]

    assert result.exit_code == 0, result.output
    assert "Installed plugins:" in result.output
    assert "demo" in result.output
    assert "0.4.0" in result.output
    assert "osh-demo" in result.output


def test_version_subcommand_removed():
    """There is no separate ``osh version`` command."""
    result = CliRunner().invoke(main, ["version"])

    assert result.exit_code != 0
    assert "No such command" in result.output


def test_skill_prints_the_bundled_skill():
    """``osh skill`` prints the agent skill shipped in the package."""
    result = CliRunner().invoke(main, ["skill"])

    assert result.exit_code == 0, result.output
    assert "name: osh" in result.output
    assert "Git worktrees share one environment" in result.output


def test_skill_path_prints_the_skill_location():
    """``osh skill --path`` prints the skill file's absolute path."""
    result = CliRunner().invoke(main, ["skill", "--path"])

    assert result.exit_code == 0, result.output
    path = Path(result.output.strip())
    assert path.name == "SKILL.md"
    assert path.is_file()


def test_skill_install_devin_writes_project_skill(in_project):
    """``osh skill install devin --project`` drops a SKILL.md into .devin/skills."""
    result = CliRunner().invoke(main, ["skill", "install", "devin", "--project"])

    assert result.exit_code == 0, result.output
    skill = in_project / ".devin" / "skills" / "osh" / "SKILL.md"
    assert skill.is_file()
    assert "name: osh" in skill.read_text()


def test_skill_install_defaults_to_the_user_home(in_project, tmp_path, monkeypatch):
    """Without ``--project`` the skill lands in the user-level skills dir."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    result = CliRunner().invoke(main, ["skill", "install", "devin"])

    assert result.exit_code == 0, result.output
    skill = home / ".config" / "devin" / "skills" / "osh" / "SKILL.md"
    assert skill.is_file()
    assert "name: osh" in skill.read_text()
    assert not (in_project / ".devin").exists()


def test_skill_install_codex_uses_agents_skills_dir(in_project):
    """``osh skill install codex --project`` writes .agents/skills — the
    portable skills directory Codex and other agents scan."""
    result = CliRunner().invoke(main, ["skill", "install", "codex", "--project"])

    assert result.exit_code == 0, result.output
    skill = in_project / ".agents" / "skills" / "osh" / "SKILL.md"
    assert skill.is_file()
    assert "name: osh" in skill.read_text()


def test_skill_install_opencode_writes_skills_dir(in_project):
    """``osh skill install opencode --project`` drops a SKILL.md into
    .opencode/skills — no context-file edits needed."""
    result = CliRunner().invoke(main, ["skill", "install", "opencode", "--project"])

    assert result.exit_code == 0, result.output
    skill = in_project / ".opencode" / "skills" / "osh" / "SKILL.md"
    assert skill.is_file()
    assert "name: osh" in skill.read_text()
    assert not (in_project / "AGENTS.md").exists()


def test_skill_install_without_agent_and_no_detection_is_usage_error(
    in_project, monkeypatch
):
    """``osh skill install`` with nothing detected asks for an agent name."""
    monkeypatch.setattr("osh.commands.skill_cmd._detected_agents", lambda: [])
    result = CliRunner().invoke(main, ["skill", "install"])

    assert result.exit_code == 2
    assert "No agent detected" in result.output


def test_skill_install_detects_a_single_agent(in_project, monkeypatch):
    """One detected agent installs without being named."""
    monkeypatch.setattr("osh.commands.skill_cmd._detected_agents", lambda: ["claude"])
    result = CliRunner().invoke(main, ["skill", "install", "--project"])

    assert result.exit_code == 0, result.output
    skill = in_project / ".claude" / "skills" / "osh" / "SKILL.md"
    assert skill.is_file()


def test_skill_install_offers_a_picker_for_several_agents(in_project, monkeypatch):
    """Several detected agents open a picker; the choice installs."""
    monkeypatch.setattr(
        "osh.commands.skill_cmd._detected_agents",
        lambda: ["devin", "claude"],
    )
    result = CliRunner().invoke(main, ["skill", "install", "--project"], input="2\n")

    assert result.exit_code == 0, result.output
    assert not (in_project / ".devin").exists()
    assert (in_project / ".claude" / "skills" / "osh" / "SKILL.md").is_file()


def test_skill_install_all_installs_every_detected_agent(in_project, monkeypatch):
    """``--all`` wires the skill for every detected agent at once."""
    monkeypatch.setattr(
        "osh.commands.skill_cmd._detected_agents",
        lambda: ["devin", "claude"],
    )
    result = CliRunner().invoke(main, ["skill", "install", "--all", "--project"])

    assert result.exit_code == 0, result.output
    assert (in_project / ".devin" / "skills" / "osh" / "SKILL.md").is_file()
    assert (in_project / ".claude" / "skills" / "osh" / "SKILL.md").is_file()


def test_skill_install_all_with_no_detection_errors(in_project, monkeypatch):
    """``--all`` with nothing detected is an error, not a silent no-op."""
    monkeypatch.setattr("osh.commands.skill_cmd._detected_agents", lambda: [])
    result = CliRunner().invoke(main, ["skill", "install", "--all"])

    assert result.exit_code == 1
    assert "No supported agents detected" in result.output


def test_skill_install_agent_and_all_are_mutually_exclusive(in_project):
    """AGENT and ``--all`` cannot be combined."""
    result = CliRunner().invoke(main, ["skill", "install", "devin", "--all"])

    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_skill_install_rejects_an_unknown_agent(in_project):
    """``osh skill install`` only accepts known agent names."""
    result = CliRunner().invoke(main, ["skill", "install", "emacs"])

    assert result.exit_code == 2
    assert "Invalid value" in result.output


def test_global_flags_are_mutually_exclusive():
    """Passing any two of --silent/--verbose/--debug is a usage error."""
    runner = CliRunner()
    for flags in (
        ["--silent", "--verbose"],
        ["--verbose", "--debug"],
        ["--silent", "--debug"],
        ["--silent", "--verbose", "--debug"],
    ):
        result = runner.invoke(main, flags + ["db"])
        assert result.exit_code != 0, flags
        assert "mutually exclusive" in result.output


def test_silent_and_verbose_map_to_levels(monkeypatch):
    """Global flags map onto the internal verbosity levels."""
    seen = []

    def _capture(verbosity=None, base=None):
        seen.append(verbosity)

    monkeypatch.setattr("osh.cli.echo.set_config", _capture)

    runner = CliRunner()
    runner.invoke(main, ["--silent", "db"])
    runner.invoke(main, ["--verbose", "db"])
    runner.invoke(main, ["--debug", "db"])
    runner.invoke(main, ["db"])

    assert seen == ["silent", "verbose", "debug", None]


def test_no_input_flag_exits_3_when_a_prompt_is_needed(tmp_path):
    """``osh --no-input`` turns a would-be prompt into exit code 3.

    ``osh init`` on a non-git directory asks "Continue anyway?" — with
    input disabled the command must fail with the dedicated exit code
    instead of blocking on (or silently answering) the prompt.
    """
    target = tmp_path / "plain"
    target.mkdir()

    result = CliRunner().invoke(
        main, ["--no-input", "init", "19.0", "--edition", "ce", str(target)]
    )

    assert result.exit_code == 3
    assert "interactive input" in result.output
    assert not (target / ".osh").exists()


def test_osh_no_input_env_var_exits_3(monkeypatch, tmp_path):
    """``OSH_NO_INPUT`` disables prompts without the CLI flag."""
    monkeypatch.setenv("OSH_NO_INPUT", "1")
    target = tmp_path / "plain"
    target.mkdir()

    result = CliRunner().invoke(main, ["init", "19.0", "--edition", "ce", str(target)])

    assert result.exit_code == 3
    assert "interactive input" in result.output


def test_no_input_still_runs_commands_that_do_not_prompt():
    """``--no-input`` only blocks prompts — quiet commands still work."""
    result = CliRunner().invoke(main, ["--no-input", "skill"])

    assert result.exit_code == 0


def test_no_input_flag_works_after_the_subcommand():
    """Click consumes root options interspersed, so ``--no-input`` may
    trail the subcommand like any other global flag."""
    result = CliRunner().invoke(main, ["skill", "--no-input"])

    assert result.exit_code == 0


def test_plugin_group_help_prefers_runtime_description(monkeypatch):
    """A group named after a runtime gets the runtime's description."""
    from osh import cli

    monkeypatch.setattr(cli, "declared_meta", lambda key: {"docker": "Docker runtime."})

    assert cli._plugin_group_help("docker", [("p", None)]) == "Docker runtime."


def test_plugin_group_help_uses_group_help_declaration(monkeypatch):
    """An explicit ``group_help`` entry beats the plugin description."""
    from osh import cli

    def meta(key):
        return {
            "runtimes": {},
            "group_help": {"apps": "Manage Odoo modules."},
        }.get(key, {})

    monkeypatch.setattr(cli, "declared_meta", meta)
    spec = PluginSpec(name="upd", target_ref="x", help_text="Update modules.")
    monkeypatch.setattr(
        cli, "plugin_registry", lambda: type("R", (), {"specs": {"upd": spec}})()
    )

    entries = [("upd", None), ("uninst", None)]
    assert cli._plugin_group_help("apps", entries) == "Manage Odoo modules."


def test_plugin_group_help_falls_back_to_single_plugin_description(monkeypatch):
    """A group provided by one plugin gets that plugin's description."""
    from osh import cli

    monkeypatch.setattr(cli, "declared_meta", lambda key: {})
    spec = PluginSpec(
        name="osh-backup",
        target_ref="x",
        help_text="Download, cache and restore backups.",
    )
    monkeypatch.setattr(
        cli, "plugin_registry", lambda: type("R", (), {"specs": {"osh-backup": spec}})()
    )

    assert (
        cli._plugin_group_help("backup", [("osh-backup", None)])
        == "Download, cache and restore backups."
    )


def test_plugin_group_help_is_empty_for_multi_plugin_group(monkeypatch):
    """A group shared by several plugins gets no guessed description."""
    from osh import cli

    monkeypatch.setattr(cli, "declared_meta", lambda key: {})
    specs = {
        "a": PluginSpec(name="a", target_ref="x", help_text="Does A."),
        "b": PluginSpec(name="b", target_ref="x", help_text="Does B."),
    }
    monkeypatch.setattr(
        cli, "plugin_registry", lambda: type("R", (), {"specs": specs})()
    )

    assert cli._plugin_group_help("apps", [("a", None), ("b", None)]) is None


def test_deprecated_option_warns_only_when_used_on_the_command_line():
    """``deprecated_option`` flags warn when passed, stay silent otherwise."""
    import click
    from click.testing import CliRunner

    from osh.cli_utils import deprecated_option, handler_command
    from osh.handlers import CommandHandler

    class Demo(CommandHandler):
        """Demo."""

        _cli_name = "demo"
        value = None
        flag = False

        @deprecated_option("--old", remove_in="3.0", instead="use --flag")
        @click.option("--old", "value", help="Old flag.")
        @click.option("--flag", is_flag=True, help="New flag.")
        def run(self):
            click.echo(f"value={self.value} flag={self.flag}")

    demo = handler_command("demo", Demo)
    runner = CliRunner()

    result = runner.invoke(demo, ["--old", "x"])
    assert result.exit_code == 0, result.output
    assert (
        "--old is deprecated; use --flag — will be removed in osh 3.0." in result.output
    )
    assert "value=x" in result.output

    result = runner.invoke(demo, ["--flag"])
    assert result.exit_code == 0, result.output
    assert "deprecated" not in result.output
    assert "flag=True" in result.output

    result = runner.invoke(demo, [])
    assert result.exit_code == 0, result.output
    assert "deprecated" not in result.output

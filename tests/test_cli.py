"""Tests for the ``osh`` root group: --version, global flags, and updates."""

import io
import json
import re
import runpy
import subprocess
import sys
import time
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

try:
    import tomllib
except ImportError:  # pragma: no cover (<3.11)
    import tomli as tomllib

import pytest
from click.testing import CliRunner

import osh
from osh.cli import main
from osh.commands import update_cmd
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
    canonical = runner.invoke(main, setup)
    alias = runner.invoke(main, ["env", *setup])
    assert canonical.exit_code == alias.exit_code == 0, alias.output
    assert alias.output == canonical.output
    assert "Dry run" in alias.output

    monkeypatch.setattr(
        "osh.commands.init_info_cmd.database_exists",
        lambda *a, **kw: None,
    )
    canonical = runner.invoke(main, ["init", "info", "--json"])
    alias = runner.invoke(main, ["env", "info", "--json"])
    assert canonical.exit_code == alias.exit_code == 0, alias.output
    facts = json.loads(alias.output)
    assert facts == json.loads(canonical.output)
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


def _fake_urlopen(payload, calls):
    """Serve *payload* as a JSON response and record each request."""

    def fake(req, timeout=None):
        calls.append(req)
        return io.BytesIO(json.dumps(payload).encode())

    return fake


def _request_url(req):
    """Return the URL string from a ``urllib.request.Request`` or plain str."""
    return getattr(req, "full_url", req)


def _github_release(tag):
    """Build a minimal GitHub latest-release payload for *tag*."""
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "html_url": f"https://github.com/dreispt/osh/releases/tag/{tag}",
    }


def _plugin_dist_info(site_dir, name, version, plugins=(), direct_url=None):
    """Write a minimal ``.dist-info`` for *name* that metadata scans see."""
    info = site_dir / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    )
    if plugins:
        entries = "\n".join(
            f"{plugin} = unreachable_{plugin.replace('-', '_')}" for plugin in plugins
        )
        (info / "entry_points.txt").write_text(f"[osh.plugins]\n{entries}\n")
    if direct_url is not None:
        (info / "direct_url.json").write_text(json.dumps(direct_url))
    return info


def _plugin_site(tmp_path, monkeypatch, contrib_vcs=None):
    """Put fake plugin distributions on ``sys.path`` for inventory tests."""
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    vcs = {"vcs": "git", "commit_id": "a" * 40}
    if contrib_vcs:
        vcs.update(contrib_vcs)
    _plugin_dist_info(
        site,
        "osh-contrib",
        "1.2.3",
        plugins=["fake-update-a", "fake-update-b"],
        direct_url={
            "url": "https://github.com/dreispt/osh-contrib.git",
            "vcs_info": vcs,
        },
    )
    _plugin_dist_info(
        site,
        "other-tool",
        "0.1",
        plugins=["other-plugin"],
        direct_url={"url": "https://fake-secret@example.invalid/x"},
    )
    return site


def test_osh_update_check_json_reports_available_release(monkeypatch):
    """`osh update --check --json` reports a newer stable release."""
    calls = []
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(_github_release("v999.10.0"), calls),
    )

    result = CliRunner().invoke(main, ["update", "--check", "--json"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert _request_url(calls[0]).endswith("/repos/dreispt/osh/releases/latest")
    report = json.loads(result.output)
    assert report["installed"].split("+")[0] == osh.__version__.split("+")[0]
    assert report["latest"] == "999.10.0"
    assert (
        report["release_url"] == "https://github.com/dreispt/osh/releases/tag/v999.10.0"
    )
    assert report["status"] == "available"
    assert report["error"] is None


def test_osh_update_check_json_reports_ahead_of_older_release(monkeypatch):
    """A latest release older than the install reports ``ahead``."""
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(_github_release("v0.99.0"), []),
    )

    result = CliRunner().invoke(main, ["update", "--check", "--json"])

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["latest"] == "0.99.0"
    assert report["status"] == "ahead"
    assert report["error"] is None


def test_osh_update_check_json_reports_current_release(monkeypatch):
    """A latest tag matching the installed base version reports ``current``."""
    base = osh.__version__.split("+")[0]
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(_github_release(f"v{base}"), []),
    )

    result = CliRunner().invoke(main, ["update", "--check", "--json"])

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["latest"] == base
    assert report["status"] == "current"
    assert report["error"] is None


def test_osh_update_check_json_reports_unknown_on_timeout(monkeypatch):
    """A network failure reports ``unknown`` — never ``current`` — exit 1."""

    def timeout(req, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", timeout)

    result = CliRunner().invoke(main, ["update", "--check", "--json"])

    assert result.exit_code == 1, result.output
    report = json.loads(result.output)
    assert report["status"] == "unknown"
    assert report["error"]


def test_osh_update_check_json_reports_unknown_on_malformed_release(monkeypatch):
    """An unparseable release tag reports ``unknown`` and exits 1."""
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen({"tag_name": "junk", "draft": False, "prerelease": False}, []),
    )

    result = CliRunner().invoke(main, ["update", "--check", "--json"])

    assert result.exit_code == 1, result.output
    report = json.loads(result.output)
    assert report["status"] == "unknown"
    assert report["error"]


@pytest.mark.parametrize("flag", ["--dry-run", "--yes"])
def test_osh_update_cannot_upgrade_outside_pipx(monkeypatch, tmp_path, flag):
    """Without a pipx installation, update refuses with pipx guidance."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(_github_release("v999.10.0"), []),
    )

    result = CliRunner().invoke(main, ["update", flag])

    assert result.exit_code != 0, result.output
    assert "pipx" in result.output


@pytest.fixture
def osh_pipx_install(tmp_path, monkeypatch):
    """An official Osh install with on-disk provenance and a fake installer."""
    venvs = tmp_path / "venvs"
    prefix = venvs / "osh"
    prefix.mkdir(parents=True)
    site = tmp_path / "site"
    site.mkdir()
    (site / "osh").symlink_to(Path(osh.__file__).parent, target_is_directory=True)
    info = _plugin_dist_info(
        site,
        "osh",
        "2.1.1",
        direct_url={
            "url": "https://github.com/dreispt/osh",
            "vcs_info": {
                "vcs": "git",
                "requested_revision": "latest",
                "commit_id": "a" * 40,
            },
        },
    )
    monkeypatch.syspath_prepend(str(site))
    pipx = tmp_path / "pipx"
    pipx.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(update_cmd, "__version__", "2.1.1")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(
        update_cmd,
        "sys",
        SimpleNamespace(prefix=str(prefix), executable=str(prefix / "bin/python")),
    )
    package = dict(
        package="osh",
        package_or_url="git+https://github.com/dreispt/osh@latest",
        pip_args=[],
        pinned=False,
    )
    saved = prefix / "pipx_metadata.json"
    saved.write_text(json.dumps({"main_package": package}))
    installer = SimpleNamespace(
        commands=[],
        returncode=0,
        version="999.10.0",
        package=package,
        saved=saved,
        info=info,
    )

    def run(argv, **kwargs):
        installer.commands.append(argv[1:])
        if argv[1:] == ["environment", "--value", "PIPX_LOCAL_VENVS"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{venvs}\n")
        if argv[1:] == ["upgrade", "osh"]:
            if installer.returncode:
                raise subprocess.CalledProcessError(installer.returncode, argv)
            return subprocess.CompletedProcess(argv, 0)
        if argv[0] == str(prefix / "bin/python") and argv[1:3] == ["-I", "-c"]:
            return subprocess.CompletedProcess(argv, 0, stdout=installer.version)
        pytest.fail(f"Unexpected installer command: {argv}")

    monkeypatch.setattr(
        update_cmd,
        "subprocess",
        SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError),
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(_github_release("v999.10.0"), []),
    )
    return installer


def test_osh_update_dry_run_previews_without_upgrading(osh_pipx_install):
    """`update --dry-run` shows the pipx command but never runs it."""
    installer = osh_pipx_install

    result = CliRunner().invoke(main, ["update", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Would run:" in result.output
    assert result.output.rstrip().endswith("upgrade osh")
    assert installer.commands == [["environment", "--value", "PIPX_LOCAL_VENVS"]]

    denied = CliRunner().invoke(main, ["--no-input", "update"])

    assert denied.exit_code == 3, denied.output
    assert installer.commands == [["environment", "--value", "PIPX_LOCAL_VENVS"]] * 2


def test_osh_update_yes_upgrades_and_verifies(osh_pipx_install):
    """`update --yes` runs pipx upgrade and confirms the new version."""
    installer = osh_pipx_install

    result = CliRunner().invoke(main, ["--no-input", "update", "--yes"])

    assert result.exit_code == 0, result.output
    assert installer.commands[1] == ["upgrade", "osh"]
    assert installer.commands[2][:2] == ["-I", "-c"]
    assert "importlib.metadata" in installer.commands[2][2]
    assert "Osh updated to 999.10.0" in result.output


@pytest.mark.parametrize("failure", ["installer", "version"])
def test_osh_update_reports_installer_failures(osh_pipx_install, failure):
    """A failed upgrade or stale version is an error, never a success."""
    installer = osh_pipx_install
    if failure == "installer":
        installer.returncode = 1
    else:
        installer.version = "2.1.1"

    result = CliRunner().invoke(main, ["--no-input", "update", "--yes"])

    assert result.exit_code == 1, result.output
    assert "Osh updated to" not in result.output


@pytest.mark.parametrize("pin", ["saved", "direct_url"])
def test_osh_update_refuses_pinned_installs(osh_pipx_install, pin):
    """A recorded pin or pinned direct URL blocks the automatic upgrade."""
    installer = osh_pipx_install
    if pin == "saved":
        installer.package["pinned"] = True
        installer.saved.write_text(json.dumps({"main_package": installer.package}))
    else:
        data = json.loads((installer.info / "direct_url.json").read_text())
        data["vcs_info"]["requested_revision"] = "v2.1.1"
        (installer.info / "direct_url.json").write_text(json.dumps(data))

    result = CliRunner().invoke(main, ["update", "--yes"])

    assert result.exit_code == 1, result.output
    assert "pipx" in result.output
    assert ["upgrade", "osh"] not in installer.commands


def test_osh_plug_overview_is_offline_and_points_to_help(tmp_path, monkeypatch):
    """Bare `osh plug` teaches the group without network or writes."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *args, **kwargs: pytest.fail("plug overview used the network"),
    )

    result = CliRunner().invoke(main, ["plug"])

    assert result.exit_code == 0, result.output
    assert "osh plug list" in result.output
    assert "osh plug check" in result.output
    assert "pipx inject osh git+https://github.com/dreispt/osh-contrib" in result.output
    assert "osh plug --help" in result.output
    assert not list(tmp_path.iterdir())

    details = CliRunner().invoke(main, ["plug", "--help"])
    assert details.exit_code == 0, details.output
    for name in ("list", "check"):
        assert re.search(rf"^  {name}\s", details.output, re.MULTILINE)
    assert not re.search(r"^  install\s", details.output, re.MULTILINE)


def test_osh_plug_list_json_reports_each_distribution_once(tmp_path, monkeypatch):
    """`osh plug list --json` inventories plugin dists fully offline."""
    _plugin_site(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *args, **kwargs: pytest.fail("plug list used the network"),
    )

    result = CliRunner().invoke(main, ["plug", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert "fake-secret" not in result.output
    dists = json.loads(result.output)
    bundles = [d for d in dists if d["package"] == "osh-contrib"]
    assert len(bundles) == 1
    bundle = bundles[0]
    assert bundle["version"] == "1.2.3"
    assert sorted(bundle["plugins"]) == ["fake-update-a", "fake-update-b"]
    assert bundle["source"]["commit"] == "a" * 40


def test_osh_plug_check_json_reports_contrib_commit_difference(tmp_path, monkeypatch):
    """`plug check` compares the tracked Contrib commit to upstream HEAD."""
    _plugin_site(tmp_path, monkeypatch)
    calls = []

    def fake(req, timeout=None):
        calls.append(req)
        return io.BytesIO(json.dumps([{"sha": "b" * 40}]).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake)

    result = CliRunner().invoke(main, ["plug", "check", "--json"])

    assert result.exit_code == 0, result.output
    assert "fake-secret" not in result.output
    assert len(calls) == 1
    url = _request_url(calls[0])
    assert "/repos/dreispt/osh-contrib/commits" in url
    assert "per_page=1" in url
    dists = {d["package"]: d for d in json.loads(result.output)}
    bundle = dists["osh-contrib"]
    assert bundle["status"] == "different"
    assert bundle["upstream_commit"] == "b" * 40
    assert dists["other-tool"]["status"] == "unchecked"


def test_osh_plug_check_json_marks_a_pinned_install_without_network(
    tmp_path, monkeypatch
):
    """A SHA ``requested_revision`` is pinned — no remote check runs."""
    _plugin_site(tmp_path, monkeypatch, contrib_vcs={"requested_revision": "a" * 40})
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *args, **kwargs: pytest.fail("pinned check used the network"),
    )

    result = CliRunner().invoke(main, ["plug", "check", "--json"])

    assert result.exit_code == 0, result.output
    dists = {d["package"]: d for d in json.loads(result.output)}
    assert dists["osh-contrib"]["status"] == "pinned"


def test_osh_plug_check_json_marks_short_commit_pin(tmp_path, monkeypatch):
    """An abbreviated commit pin falls back to ``pinned`` when no named ref exists."""
    full_sha = "fee2bd50ccfc5016a5007a6365e278323c8b4aed"
    _plugin_site(
        tmp_path,
        monkeypatch,
        contrib_vcs={"commit_id": full_sha, "requested_revision": "fee2bd5"},
    )
    calls = []

    def fake(req, timeout=None):
        calls.append(req)
        raise HTTPError(req.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr("urllib.request.urlopen", fake)

    result = CliRunner().invoke(main, ["plug", "check", "--json"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 2
    dists = {d["package"]: d for d in json.loads(result.output)}
    bundle = dists["osh-contrib"]
    assert bundle["status"] == "pinned"
    assert bundle["upstream_commit"] is None
    assert bundle["error"] is None


def test_osh_plug_check_json_follows_hex_named_branch(tmp_path, monkeypatch):
    """A branch whose name looks like a short hex SHA still resolves as a branch."""
    full_sha = "fee2bd50ccfc5016a5007a6365e278323c8b4aed"
    _plugin_site(
        tmp_path,
        monkeypatch,
        contrib_vcs={"commit_id": full_sha, "requested_revision": "fee2bd5"},
    )

    def fake(req, timeout=None):
        url = _request_url(req)
        if url.endswith("/git/ref/tags/fee2bd5"):
            raise HTTPError(req.full_url, 404, "Not Found", None, None)
        if url.endswith("/git/ref/heads/fee2bd5"):
            return io.BytesIO(
                json.dumps(
                    {
                        "ref": "refs/heads/fee2bd5",
                        "object": {"sha": "b" * 40},
                    }
                ).encode()
            )
        pytest.fail(f"Unexpected request: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake)

    result = CliRunner().invoke(main, ["plug", "check", "--json"])

    assert result.exit_code == 0, result.output
    dists = {d["package"]: d for d in json.loads(result.output)}
    bundle = dists["osh-contrib"]
    assert bundle["status"] == "different"
    assert bundle["upstream_commit"] == "b" * 40


def test_osh_plug_check_json_follows_a_contrib_branch(tmp_path, monkeypatch):
    """A branch ``requested_revision`` probes tags, then heads, on GitHub."""
    _plugin_site(tmp_path, monkeypatch, contrib_vcs={"requested_revision": "topic/fix"})
    calls = []

    def fake(req, timeout=None):
        calls.append(req)
        url = _request_url(req)
        if url.endswith("/git/ref/tags/topic%2Ffix"):
            raise HTTPError(req.full_url, 404, "Not Found", None, None)
        if url.endswith("/git/ref/heads/topic%2Ffix"):
            return io.BytesIO(
                json.dumps(
                    {
                        "ref": "refs/heads/topic/fix",
                        "object": {"sha": "a" * 40},
                    }
                ).encode()
            )
        pytest.fail(f"Unexpected request: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake)

    result = CliRunner().invoke(main, ["plug", "check", "--json"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 2
    dists = {d["package"]: d for d in json.loads(result.output)}
    bundle = dists["osh-contrib"]
    assert bundle["status"] == "current"
    assert bundle["upstream_commit"] == "a" * 40


def test_osh_plug_check_json_reports_unknown_when_contrib_is_unreachable(
    tmp_path, monkeypatch
):
    """A failed Contrib lookup marks the bundle unknown, others unchecked."""
    _plugin_site(tmp_path, monkeypatch)

    def offline(req, timeout=None):
        raise TimeoutError("offline")

    monkeypatch.setattr("urllib.request.urlopen", offline)

    result = CliRunner().invoke(main, ["plug", "check", "--json"])

    assert result.exit_code == 1, result.output
    dists = {d["package"]: d for d in json.loads(result.output)}
    bundle = dists["osh-contrib"]
    assert bundle["status"] == "unknown"
    assert bundle["error"]
    assert dists["other-tool"]["status"] == "unchecked"


@pytest.fixture
def osh_auto_check_env(tmp_project, osh_pipx_install, tmp_path, monkeypatch):
    """An opted-in-able install with a real HOME and a fake update worker.

    The pipx provenance fixture makes the install eligible for recurring
    checks; ``exec`` never reaches a real shell because ``ShellRun.execute``
    is stubbed, and detached ``osh.update_check`` workers are recorded
    instead of spawned.
    """
    pytest.importorskip("fcntl")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_project)
    monkeypatch.setattr("osh.__version__", "2.1.1")
    monkeypatch.setattr("osh.cli_utils.stdin_is_tty", lambda: True)
    monkeypatch.setattr(
        "click.get_text_stream",
        lambda *args, **kwargs: SimpleNamespace(isatty=lambda: True),
    )
    monkeypatch.setattr("osh.commands.shell_cmd.ShellRun.execute", lambda self: None)

    launches = []
    real_popen = subprocess.Popen

    def popen(argv, *args, **kwargs):
        args_list = [str(arg) for arg in argv]
        worker = ["-I", "-m", "osh.update_check"]
        if any(args_list[i : i + 3] == worker for i in range(len(args_list) - 2)):
            launches.append(args_list)
            return SimpleNamespace()
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return SimpleNamespace(
        home=home,
        launches=launches,
        cache=home / ".cache" / "osh" / "update-check.json",
    )


def _opt_into_auto_check():
    result = CliRunner().invoke(main, ["update", "--auto-check", "on"])
    assert result.exit_code == 0, result.output


def _separate_stderr_runner():
    if "mix_stderr" in signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def test_osh_auto_check_is_opt_in_for_shells(osh_auto_check_env):
    """Recurring checks stay off until `update --auto-check on` opts in."""
    env = osh_auto_check_env
    runner = CliRunner()

    first = runner.invoke(main, ["exec"])
    assert first.exit_code == 0, first.output
    assert env.launches == []
    assert not env.cache.exists()

    _opt_into_auto_check()
    config = env.home / ".config" / "osh" / "config.toml"
    assert "auto_check = true" in config.read_text()

    second = runner.invoke(main, ["exec"])
    assert second.exit_code == 0, second.output
    assert len(env.launches) == 1

    off = runner.invoke(main, ["update", "--auto-check", "off"])
    assert off.exit_code == 0, off.output
    third = runner.invoke(main, ["exec"])
    assert third.exit_code == 0, third.output
    assert len(env.launches) == 1


def test_osh_auto_check_uses_the_five_day_cooldown(osh_auto_check_env):
    """A recent attempt suppresses the worker; a stale one launches it."""
    env = osh_auto_check_env
    runner = CliRunner()
    _opt_into_auto_check()

    env.cache.parent.mkdir(parents=True, exist_ok=True)
    env.cache.write_text(json.dumps({"last_attempt": time.time() - 4 * 86400}))
    recent = runner.invoke(main, ["exec"])
    assert recent.exit_code == 0, recent.output
    assert env.launches == []

    env.cache.write_text(json.dumps({"last_attempt": time.time() - 6 * 86400}))
    due = runner.invoke(main, ["exec"])
    assert due.exit_code == 0, due.output
    assert len(env.launches) == 1


def test_osh_auto_check_shows_cached_release_once(osh_auto_check_env):
    """A cached newer release is announced on stderr exactly once."""
    env = osh_auto_check_env
    runner = _separate_stderr_runner()
    _opt_into_auto_check()

    env.cache.parent.mkdir(parents=True, exist_ok=True)
    env.cache.write_text(
        json.dumps({"last_attempt": time.time(), "latest": "999.10.0"})
    )

    first = runner.invoke(main, ["exec"])
    assert first.exit_code == 0, first.output
    assert "Osh 999.10.0 is available" in first.stderr
    assert "Osh 999.10.0 is available" not in first.stdout
    assert env.launches == []

    second = runner.invoke(main, ["exec"])
    assert second.exit_code == 0, second.output
    assert "999.10.0" not in second.stderr
    assert "999.10.0" not in second.stdout
    data = json.loads(env.cache.read_text())
    assert data["notified"] == "999.10.0"
    assert env.launches == []


def test_osh_auto_check_skips_preview_help_forwarding_and_automation(
    osh_auto_check_env, monkeypatch
):
    """Dry runs, help, forwarded args, quiet and non-interactive runs skip checks."""
    env = osh_auto_check_env
    runner = CliRunner()
    _opt_into_auto_check()

    for args in (
        ["exec", "--dry-run"],
        ["exec", "--help"],
        ["exec", "true", "--json"],
        ["--no-input", "exec"],
        ["--silent", "exec"],
        ["plug", "list", "--json"],
        ["--version"],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, (args, result.output)

    with monkeypatch.context() as m:
        m.setenv("OSH_NO_INPUT", "1")
        result = runner.invoke(main, ["exec"])
        assert result.exit_code == 0, result.output

    assert env.launches == []
    assert not env.cache.exists()


def test_osh_auto_check_backs_off_after_manual_offline_check(
    osh_auto_check_env, monkeypatch
):
    """A failed manual check refreshes the attempt time but keeps old news."""
    env = osh_auto_check_env
    runner = _separate_stderr_runner()
    _opt_into_auto_check()

    env.cache.parent.mkdir(parents=True, exist_ok=True)
    env.cache.write_text(
        json.dumps({"last_attempt": time.time() - 6 * 86400, "latest": "999.10.0"})
    )

    def offline(req, timeout=None):
        raise TimeoutError("offline")

    monkeypatch.setattr("urllib.request.urlopen", offline)

    check = runner.invoke(main, ["update", "--check", "--json"])
    assert check.exit_code == 1, check.output
    data = json.loads(env.cache.read_text())
    assert data["last_attempt"] > time.time() - 120
    assert data["latest"] == "999.10.0"

    notice = runner.invoke(main, ["exec"])
    assert notice.exit_code == 0, notice.output
    assert "Osh 999.10.0 is available" in notice.stderr
    assert env.launches == []


def test_osh_auto_check_does_not_start_while_another_check_owns_cache(
    osh_auto_check_env,
):
    """A held cache lock suppresses both the worker and any notice."""
    fcntl = pytest.importorskip("fcntl")
    env = osh_auto_check_env
    runner = CliRunner()
    _opt_into_auto_check()

    env.cache.parent.mkdir(parents=True, exist_ok=True)
    with open(env.cache.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = runner.invoke(main, ["exec"])

    assert result.exit_code == 0, result.output
    assert env.launches == []
    assert "is available" not in result.output


def test_osh_auto_check_ignores_unverified_sources(
    osh_auto_check_env, osh_pipx_install
):
    """A pinned or unverifiable install never triggers recurring checks."""
    env = osh_auto_check_env
    installer = osh_pipx_install
    runner = CliRunner()
    _opt_into_auto_check()

    data = json.loads((installer.info / "direct_url.json").read_text())
    data["vcs_info"]["requested_revision"] = "v2.1.1"
    (installer.info / "direct_url.json").write_text(json.dumps(data))

    result = runner.invoke(main, ["exec"])
    assert result.exit_code == 0, result.output
    assert env.launches == []
    assert not env.cache.exists()


def test_osh_auto_check_worker_caches_a_release_for_the_next_launch(
    osh_auto_check_env, monkeypatch
):
    """The one-shot worker refresh writes the cache the next launch reads."""
    env = osh_auto_check_env
    runner = CliRunner()
    _opt_into_auto_check()
    calls = []
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(_github_release("v999.10.0"), calls),
    )

    first = runner.invoke(main, ["exec"])
    assert first.exit_code == 0, first.output
    assert "is available" not in first.output
    assert calls == []
    assert len(env.launches) == 1

    with pytest.warns(RuntimeWarning, match="found in sys.modules"):
        runpy.run_module("osh.update_check", run_name="__main__")

    data = json.loads(env.cache.read_text())
    assert data["latest"] == "999.10.0"
    assert data["last_attempt"] > time.time() - 120
    assert len(calls) == 1

    second = runner.invoke(main, ["exec"])
    assert second.exit_code == 0, second.output
    assert second.output.count("Osh 999.10.0 is available") == 1
    assert len(env.launches) == 1


def test_osh_update_auto_check_preserves_annotated_config(user_config):
    """Toggling `--auto-check` updates an annotated `[update]` table without duplicating it."""
    user_config.parent.mkdir(parents=True)
    user_config.write_text(
        "[update] # Release notices\n"
        "auto_check = true\n"
        "\n"
        "[user] # User defaults\n"
        "verbosity = 2\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(main, ["update", "--auto-check", "off"])
    assert result.exit_code == 0, result.output

    parsed = tomllib.loads(user_config.read_text(encoding="utf-8"))
    assert parsed["update"]["auto_check"] is False
    assert parsed["user"]["verbosity"] == 2

    # Also verify inserting into an existing annotated section with no key yet.
    user_config.write_text(
        "[update] # Release notices\n\n[user] # User defaults\nverbosity = 2\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(main, ["update", "--auto-check", "on"])
    assert result.exit_code == 0, result.output

    parsed = tomllib.loads(user_config.read_text(encoding="utf-8"))
    assert parsed["update"]["auto_check"] is True
    assert parsed["user"]["verbosity"] == 2


def test_osh_auto_check_skips_pipx_pinned_install(osh_auto_check_env, osh_pipx_install):
    """A pipx pin suppresses both cached notices and background workers."""
    env = osh_auto_check_env
    installer = osh_pipx_install
    runner = _separate_stderr_runner()
    _opt_into_auto_check()

    env.cache.parent.mkdir(parents=True, exist_ok=True)
    env.cache.write_text(
        json.dumps({"last_attempt": time.time() - 6 * 86400, "latest": "999.10.0"})
    )

    installer.package["pinned"] = True
    installer.saved.write_text(json.dumps({"main_package": installer.package}))

    result = runner.invoke(main, ["exec"])
    assert result.exit_code == 0, result.output
    assert "is available" not in result.stderr
    assert "is available" not in result.stdout
    assert env.launches == []

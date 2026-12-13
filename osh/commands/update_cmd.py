"""`osh update` — check for a release or upgrade a supported pipx install."""

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import click
from packaging.version import InvalidVersion, Version

from .. import __version__, echo
from ..cli_utils import emit_json, require_input, stdin_is_tty
from ..config import save_user_preference
from ..update_sources import (
    is_stable_pipx_source,
    release_report,
    tracks_stable_release,
)


@click.command()
@click.option(
    "--check",
    is_flag=True,
    help="Check for a newer stable release without installing it.",
)
@click.option("--json", "as_json", is_flag=True, help="Report a check as JSON.")
@click.option(
    "--dry-run", is_flag=True, help="Check and preview the upgrade without running it."
)
@click.option(
    "--auto-check",
    type=click.Choice(["on", "off"]),
    help="Set whether interactive launches check for new releases every five days.",
)
@click.option("--yes", is_flag=True, help="Approve the upgrade without prompting.")
@click.pass_context
def update(ctx, check, as_json, dry_run, yes, auto_check):
    """Check for a stable Osh release or upgrade a supported pipx install."""
    if auto_check is not None:
        if check or as_json or dry_run or yes:
            raise click.UsageError(
                "--auto-check cannot be combined with other update options."
            )
        save_user_preference("auto_check", auto_check == "on", section="update")
        echo.info(f"Automatic Osh release checks: {auto_check}.")
        return
    if as_json and not check:
        raise click.UsageError("--json requires --check.")
    if check and (dry_run or yes) or dry_run and yes:
        raise click.UsageError("Use only one of --check, --dry-run, or --yes.")
    result = release_report(__version__)
    if check:
        from ..update_check import record_explicit_check

        record_explicit_check(result)
    if as_json:
        emit_json(result)
    elif result["error"]:
        raise click.ClickException(result["error"])
    else:
        echo.info(
            f"Installed: {result['installed']} ({result['status']}). Latest: {result['latest']}."
        )
        echo.info(f"Release notes: {result['release_url']}")
    if result["error"]:
        ctx.exit(1)
    if check or result["status"] != "available":
        return
    command = _upgrade_command()
    if dry_run:
        click.echo(f"Would run: {shlex.join(command)}")
        return
    if not yes:
        require_input("Osh upgrade (use --yes to approve)")
        if not stdin_is_tty():
            raise click.ClickException(
                "Use a terminal to confirm the upgrade or pass --yes."
            )
        click.confirm(
            f"Upgrade Osh to {result['latest']} with pipx?", default=False, abort=True
        )
    _upgrade(command, result["latest"])


def _upgrade_command():
    pipx = shutil.which("pipx")
    if pipx is None or not tracks_stable_release(__version__):
        raise click.ClickException(
            "Automatic updates require Osh installed with pipx from the official GitHub @latest source. Update this installation with its original installer or Git checkout."
        )
    try:
        response = subprocess.run(
            [pipx, "environment", "--value", "PIPX_LOCAL_VENVS"],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        venvs = Path(response.stdout.strip())
        prefix = Path(sys.prefix).resolve()
        if not venvs.is_absolute() or (venvs / "osh").resolve() != prefix:
            raise ValueError
        saved = json.loads((prefix / "pipx_metadata.json").read_text(encoding="utf-8"))[
            "main_package"
        ]
        if (
            saved["package"] != "osh"
            or not is_stable_pipx_source(saved["package_or_url"])
            or saved.get("pip_args") != []
            or saved.get("pinned", False) is not False
            or saved.get("suffix", "")
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise click.ClickException(
            "Could not verify an unpinned pipx install of Osh from the official GitHub @latest source. Use the original installer and keep your existing source or pin."
        ) from None
    return [pipx, "upgrade", "osh"]


def _upgrade(command, expected):
    try:
        subprocess.run(command, check=True)
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                'from importlib.metadata import version; print(version("osh"))',
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        actual = Version(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, InvalidVersion) as exc:
        raise click.ClickException(
            f"Could not complete or verify the Osh upgrade: {exc}"
        ) from exc
    if actual < Version(expected):
        raise click.ClickException(
            f"pipx still reports Osh {actual}; expected {expected} or newer. Check that the GitHub latest tag has moved, then retry."
        )
    echo.success(f"Osh updated to {actual}.")

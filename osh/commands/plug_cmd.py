"""`osh plug` — inventory installed plugin packages and check their sources."""

import re
from importlib import metadata
from urllib.parse import quote

import click
from packaging.utils import canonicalize_name

from ..cli_utils import NaturalOrderGroup, emit_json, show_overview
from ..update_sources import (
    CONTRIB_REPOSITORY,
    ReleaseLookupError,
    direct_url,
    github_json,
)

_CONTRIB_URL = f"https://github.com/{CONTRIB_REPOSITORY}"
_SHA = re.compile(r"[a-fA-F0-9]{40}")
_SHORT_SHA = re.compile(r"[a-fA-F0-9]{4,39}")
_GUIDE = "https://github.com/dreispt/osh/blob/master/docs/PLUGINS.md#installing-and-managing-plugins"


@click.group(cls=NaturalOrderGroup, invoke_without_command=True, no_args_is_help=False)
@click.pass_context
def plug(ctx):
    """List and check installed Osh plugins. See the overview for install help."""
    if ctx.invoked_subcommand is None:
        show_overview(
            ctx,
            "osh plug",
            "Inspect installed Osh plugins.",
            [
                ("list", "List installed plugin packages offline."),
                ("check", "Check known plugin sources for changes."),
            ],
        )
        click.echo(f"Install Contrib with pipx: pipx inject osh git+{_CONTRIB_URL}")
        click.echo(
            f"In the virtualenv running Osh: python -m pip install git+{_CONTRIB_URL}"
        )
        click.echo(f"Individual plugins and pins: {_GUIDE}")


@plug.command("list")
@click.option(
    "--json", "as_json", is_flag=True, help="Print the package inventory as JSON."
)
def list_plugins(as_json):
    """List installed plugin packages and their entry points offline."""
    _print_plugins(_installed_plugins(), as_json)


@plug.command()
@click.option("--json", "as_json", is_flag=True, help="Print check results as JSON.")
@click.pass_context
def check(ctx, as_json):
    """Check installed Contrib refs without updating any packages."""
    rows = _installed_plugins()
    refs = {}
    for row in rows:
        row.update(status="unchecked", upstream_commit=None, error=None)
        if source := row["source"]:
            ref = source["ref"]
            short_commit = (
                source["commit"]
                if _is_short_commit_ref(ref, source["commit"])
                else None
            )
            cache_key = (ref, short_commit)
            if cache_key not in refs:
                try:
                    refs[cache_key] = _contrib_head(ref, short_commit)
                except ReleaseLookupError as exc:
                    refs[cache_key] = str(exc)
            outcome = refs[cache_key]
            if isinstance(outcome, str):
                row.update(status="unknown", error=outcome)
            else:
                pinned, commit = outcome
                row.update(
                    status=(
                        "pinned"
                        if pinned
                        else "current" if commit == source["commit"] else "different"
                    ),
                    upstream_commit=commit,
                )
    _print_plugins(rows, as_json)
    if any(row["error"] for row in rows):
        ctx.exit(1)


def _installed_plugins():
    packages = {}
    for entry in metadata.entry_points().select(group="osh.plugins"):
        dist = entry.dist
        package = dist.metadata.get("Name") if dist is not None else None
        if not package:
            continue
        key = canonicalize_name(package)
        if key not in packages:
            packages[key] = dict(
                package=package,
                version=dist.version,
                plugins=set(),
                source=_contrib_source(dist),
            )
        packages[key]["plugins"].add(entry.name)
    return [
        {**row, "plugins": sorted(row["plugins"])}
        for _, row in sorted(packages.items())
    ]


def _print_plugins(rows, as_json):
    if as_json:
        emit_json(rows)
        return
    if not rows:
        click.echo("No external Osh plugins installed. Built-in plugins ship with Osh.")
    for row in rows:
        click.echo(f"{row['package']} {row['version']}: {', '.join(row['plugins'])}")
        if source := row["source"]:
            ref = source["ref"] or "default branch"
            subdirectory = (
                f" ({source['subdirectory']})" if source["subdirectory"] else ""
            )
            click.echo(
                f"  {source['repository']}{subdirectory}: {ref} at {source['commit'][:12]}"
            )
        if "status" in row:
            detail = f": {row['error']}" if row["error"] else ""
            click.echo(f"  {row['status']}{detail}")


def _contrib_source(dist):
    provenance = direct_url(dist)
    if provenance.get("url") not in (_CONTRIB_URL, _CONTRIB_URL + ".git"):
        return None
    vcs = provenance.get("vcs_info")
    if not isinstance(vcs, dict) or vcs.get("vcs") != "git":
        return None
    commit = vcs.get("commit_id")
    ref = vcs.get("requested_revision")
    subdirectory = provenance.get("subdirectory")
    if not isinstance(commit, str) or not _SHA.fullmatch(commit):
        return None
    if ref is not None and (
        not isinstance(ref, str)
        or not re.fullmatch(r"[A-Za-z0-9_./-]{1,255}", ref)
        or ".." in ref
        or any(part in ("", ".") for part in ref.split("/"))
    ):
        return None
    if subdirectory is not None and (
        not isinstance(subdirectory, str)
        or not re.fullmatch(r"[A-Za-z0-9_./-]{1,255}", subdirectory)
    ):
        subdirectory = None
    return dict(
        repository=_CONTRIB_URL,
        ref=ref,
        commit=commit.lower(),
        subdirectory=subdirectory,
    )


def _is_short_commit_ref(ref, installed_commit):
    return (
        ref is not None
        and installed_commit is not None
        and not ref.startswith("refs/heads/")
        and bool(_SHORT_SHA.fullmatch(ref))
        and installed_commit.startswith(ref.lower())
    )


def _contrib_head(ref, installed_commit=None):
    if ref is not None and _SHA.fullmatch(ref):
        return True, None
    if ref is not None:
        if ref.startswith("refs/tags/"):
            return True, None
        if not ref.startswith("refs/heads/"):
            tag = github_json(
                CONTRIB_REPOSITORY,
                f'git/ref/tags/{quote(ref, safe="")}',
                missing_ok=True,
            )
            if isinstance(tag, dict) and tag.get("ref") == f"refs/tags/{ref}":
                return True, None
            if tag is not None:
                raise ReleaseLookupError(
                    "GitHub returned an invalid Contrib tag response."
                )
        branch = ref.removeprefix("refs/heads/")
        short_pin = _is_short_commit_ref(ref, installed_commit)
        branch_result = github_json(
            CONTRIB_REPOSITORY,
            f'git/ref/heads/{quote(branch, safe="")}',
            missing_ok=short_pin,
        )
        if branch_result is None and short_pin:
            return True, None
        obj = (
            branch_result.get("object")
            if isinstance(branch_result, dict)
            and branch_result.get("ref") == f"refs/heads/{branch}"
            else None
        )
        sha = obj.get("sha") if isinstance(obj, dict) else None
    else:
        commits = github_json(CONTRIB_REPOSITORY, "commits?per_page=1")
        sha = (
            commits[0].get("sha")
            if isinstance(commits, list) and commits and isinstance(commits[0], dict)
            else None
        )
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ReleaseLookupError("GitHub returned an invalid Contrib commit.")
    return False, sha.lower()

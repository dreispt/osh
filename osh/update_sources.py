"""Bounded read-only access to public GitHub metadata for Osh."""

import json
import sys
from http.client import HTTPException
from importlib import metadata
from pathlib import Path
from urllib import error, request
from urllib.parse import quote

from packaging.version import InvalidVersion, Version

OSH_REPOSITORY = "dreispt/osh"
CONTRIB_REPOSITORY = "dreispt/osh-contrib"
_OFFICIAL_ORIGINS = {
    f"https://github.com/{OSH_REPOSITORY}{suffix}" for suffix in ("", ".git")
}


class ReleaseLookupError(Exception):
    """A public GitHub ref or release could not be checked."""


def is_stable_pipx_source(source):
    """Return True for the official GitHub ``@latest`` pipx spec."""
    return isinstance(source, str) and source in {
        f"git+{url}@latest" for url in _OFFICIAL_ORIGINS
    }


def release_report(installed_version):
    """Compare *installed_version* with the latest stable GitHub release."""
    result = dict(
        installed=installed_version,
        latest=None,
        release_url=None,
        status="unknown",
        error=None,
    )
    try:
        release = github_json(OSH_REPOSITORY, "releases/latest")
        if (
            not isinstance(release, dict)
            or release.get("draft") is not False
            or release.get("prerelease") is not False
        ):
            raise ReleaseLookupError("GitHub did not return a stable Osh release.")
        tag = release.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith("v"):
            raise ReleaseLookupError("GitHub returned an invalid Osh release tag.")
        latest = Version(tag[1:])
        if latest.is_prerelease or latest.is_devrelease or latest.local is not None:
            raise ReleaseLookupError("GitHub did not return a stable Osh release tag.")
        installed = Version(installed_version.split("+", 1)[0])
    except (ReleaseLookupError, InvalidVersion) as exc:
        result["error"] = f"Could not check for an Osh update: {exc}"
    else:
        result.update(
            latest=str(latest),
            release_url=f'https://github.com/{OSH_REPOSITORY}/releases/tag/{quote(tag, safe="")}',
            status=(
                "available"
                if latest > installed
                else "ahead" if installed > latest else "current"
            ),
        )
    return result


def pipx_main_package(prefix=None):
    """Return ``main_package`` from *prefix*'s ``pipx_metadata.json``, or None."""
    metadata_path = Path(prefix or sys.prefix).resolve() / "pipx_metadata.json"
    if not metadata_path.exists():
        return None
    saved = json.loads(metadata_path.read_text(encoding="utf-8"))["main_package"]
    if not isinstance(saved, dict):
        raise ValueError("Invalid pipx_metadata.json")
    return saved


def is_pipx_pinned(saved):
    """Return True when a pipx ``main_package`` record marks the package pinned."""
    return saved.get("pinned", False) is not False


def tracks_stable_release(installed_version):
    """Check that the running package tracks the official GitHub latest ref."""
    try:
        version = Version(installed_version)
        if version.local is not None or version.is_prerelease or version.is_devrelease:
            return False
        dist = metadata.distribution("osh")
        provenance = direct_url(dist)
        vcs = provenance.get("vcs_info")
        if not (
            isinstance(vcs, dict)
            and vcs.get("vcs") == "git"
            and vcs.get("requested_revision") == "latest"
            and provenance.get("url") in _OFFICIAL_ORIGINS
            and "dir_info" not in provenance
            and not provenance.get("subdirectory")
            and dist.locate_file("osh/__init__.py").resolve()
            == Path(__file__).with_name("__init__.py").resolve()
        ):
            return False
        saved = pipx_main_package()
        return saved is None or not is_pipx_pinned(saved)
    except (OSError, ValueError, KeyError, TypeError, metadata.PackageNotFoundError):
        return False


def github_json(repository, endpoint, *, missing_ok=False):
    """Read bounded JSON from an Osh-owned public GitHub repository."""
    url = f"https://api.github.com/repos/{repository}/{endpoint}"
    req = request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "osh-update"},
    )
    try:
        with request.urlopen(req, timeout=3) as response:
            data = response.read(1_048_577)
        if len(data) > 1_048_576:
            raise ReleaseLookupError("GitHub response is too large.")
        return json.loads(data)
    except error.HTTPError as exc:
        if exc.code == 404 and missing_ok:
            return None
        raise ReleaseLookupError(f"GitHub returned HTTP {exc.code}.") from exc
    except (HTTPException, OSError, RecursionError, ValueError) as exc:
        raise ReleaseLookupError(
            "Could not read a valid response from GitHub."
        ) from exc


def direct_url(dist):
    """Read PEP 610 metadata without exposing raw URLs in the CLI."""
    try:
        data = json.loads(dist.read_text("direct_url.json") or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}

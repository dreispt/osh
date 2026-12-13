"""Opt-in update notices for interactive launches."""

import json
import signal
import site
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import click
from packaging.version import InvalidVersion, Version

import osh

from . import cli_utils, echo
from .config import get_user_preference
from .update_sources import release_report, tracks_stable_release

try:
    import fcntl
except ImportError:
    fcntl = None

_INTERVAL = 5 * 24 * 60 * 60


def maybe_check():
    """Print cached news and launch a refresh without waiting for the network."""
    if (
        cli_utils.no_input()
        or not cli_utils.stdin_is_tty()
        or not all(
            click.get_text_stream(name).isatty() for name in ("stdout", "stderr")
        )
        or echo.is_silent()
        or not _can_refresh()
    ):
        return
    try:
        with _locked_cache() as path:
            cache = _read_cache(path)
            latest = _new_notice(cache, osh.__version__)
            if latest:
                cache["notified"] = latest
                _write_cache(path, cache)
                click.echo(
                    f"Osh {latest} is available. Run osh update --check for details.",
                    err=True,
                )
            due = _is_due(cache)
        if due:
            subprocess.Popen(
                [sys.executable, "-I", "-m", "osh.update_check"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError:
        pass


def record_explicit_check(report):
    """Reuse a manual check for opted-in users, without waiting on a worker."""
    if not _enabled():
        return
    try:
        with _locked_cache() as path:
            cache = _read_cache(path)
            cache["last_attempt"] = time.time()
            if report["latest"] is not None:
                cache["latest"] = report["latest"]
            _write_cache(path, cache)
    except OSError:
        pass


def refresh():
    """One-shot worker; acquire the lock and recheck the cooldown."""
    if not _can_refresh():
        return
    try:
        with _locked_cache() as path:
            cache = _read_cache(path)
            if not _is_due(cache):
                return
            cache["last_attempt"] = time.time()
            _write_cache(path, cache)
            # Bound total worker network time, including DNS and redirects.
            signal.alarm(8)
            try:
                result = release_report(osh.__version__)
            finally:
                signal.alarm(0)
            if result["latest"] is not None:
                cache["latest"] = result["latest"]
                _write_cache(path, cache)
    except OSError:
        pass


def _enabled():
    try:
        return (
            fcntl is not None
            and get_user_preference("auto_check", section="update") is True
        )
    except (OSError, ValueError):
        return False


def _can_refresh():
    return (
        _enabled()
        and tracks_stable_release(osh.__version__)
        and not Path(__file__).resolve().is_relative_to(site.getusersitepackages())
    )


@contextmanager
def _locked_cache():
    path = Path.home() / ".cache" / "osh" / "update-check.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield path


def _read_cache(path):
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError, FileNotFoundError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _write_cache(path, cache):
    stream = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(cache, stream)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _is_due(cache):
    value = cache.get("last_attempt")
    now = time.time()
    return not isinstance(value, int | float) or not now - _INTERVAL < value <= now


def _new_notice(cache, installed):
    try:
        latest = Version(cache.get("latest", ""))
        notified = Version(cache.get("notified") or "0")
        if (
            latest > max(Version(installed), notified)
            and not latest.is_prerelease
            and not latest.is_devrelease
            and latest.local is None
        ):
            return str(latest)
    except (InvalidVersion, TypeError):
        pass
    return None


if __name__ == "__main__":
    refresh()

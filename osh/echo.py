"""Echo/output helper for Osh commands.

This module provides a logging-style API for output that adapts to user
experience level and preferences, supporting multiple verbosity levels.
"""

import threading

import click

from .config import load_user_init_config, read_project_config

# Cached Echo instance - created once and reused
_cached_echo = None
_cache_lock = threading.Lock()


def _get_cached_echo():
    """Get cached Echo instance, creating it once if not set."""
    global _cached_echo
    with _cache_lock:
        if _cached_echo is None:
            from .common import find_project_root

            base = find_project_root(required=False)
            verbosity = _detect_verbosity(base)
            _cached_echo = Echo(level=verbosity)
    return _cached_echo


def set_config(verbosity=None, base=None):
    """Override the cached verbosity (used by CLI context)."""
    global _cached_echo
    with _cache_lock:
        if base is None:
            from .common import find_project_root

            base = find_project_root(required=False)

        current_verbosity = (
            verbosity if verbosity is not None else _detect_verbosity(base)
        )
        _cached_echo = Echo(level=current_verbosity)


def reset_cache():
    """Reset the cached configuration (useful for tests)."""
    global _cached_echo
    _cached_echo = None


def is_silent():
    """Return whether the active output level suppresses notices."""
    return _get_cached_echo().level == "silent"


# Top-level convenience functions that use cached Echo instance
def error(message, err=True):
    """Log an error message."""
    _get_cached_echo().error(message, err=err)


def warning(message, err=False):
    """Log a warning message."""
    _get_cached_echo().warning(message, err=err)


def info(message, err=False):
    """Log an info message."""
    _get_cached_echo().info(message, err=err)


def success(message, err=False):
    """Log a success message."""
    _get_cached_echo().success(message, err=err)


def friendly(message, err=False):
    """Log a friendly message (shown at friendly level and above)."""
    _get_cached_echo().friendly(message, err=err)


def internal(message, err=False):
    """Log internal debugging information (shown at verbose level)."""
    _get_cached_echo().internal(message, err=err)


def debug(message, err=False):
    """Log diagnostics (subprocess exit codes, timing) — debug level only."""
    _get_cached_echo().debug(message, err=err)


def output(message, err=False):
    """Print command output verbatim — unstyled, shown at info level."""
    _get_cached_echo().output(message, err=err)


_EMOJI_PREFIXES = {
    "error": "❌ ",
    "warning": "⚠️ ",
    "info": "",
    "success": "✅ ",
    "friendly": "🧭 ",
    "internal": "",
    "debug": "",
}

_CATEGORY_COLORS = {
    "error": "red",
    "warning": "yellow",
    "info": "cyan",
    "success": "green",
    "friendly": "magenta",
    "internal": "bright_black",
    "debug": "bright_black",
}


class Echo:
    """Output helper for consistent categorized echo behavior across Osh commands.

    This helper implements the verbosity level system that balances friendly
    onboarding for new users with pragmatic output for seasoned developers.

    ``friendly`` is an internal nuance of ``normal`` — it is auto-detected
    for new users, never user-selectable. ``debug`` is a superset of
    ``verbose``.
    """

    LEVELS = ["silent", "normal", "friendly", "verbose", "debug"]
    _ALIASES = {"quiet": "silent"}  # level name used before the flag rename
    # Message categories shown at each verbosity level.
    _RULES = {
        "silent": ["error"],
        "normal": ["error", "warning", "info", "success"],
        "friendly": ["error", "warning", "info", "success", "friendly"],
        "verbose": ["error", "warning", "info", "success", "internal"],
        "debug": [
            "error",
            "warning",
            "info",
            "success",
            "internal",
            "debug",
        ],
    }

    def __init__(self, level="normal"):
        """Initialize echo helper with the given verbosity level.

        Args:
            level: One of "silent", "normal", "verbose", "debug"
            ("friendly" is internal; "quiet" is accepted as an alias for
            "silent" for previously stored configuration values)
        """
        level = self._ALIASES.get(level, level)
        self.level = level if level in self.LEVELS else "normal"

    def should_show(self, category):
        """Return True if message category should be shown at current level.

        Args:
            category: Message category (error, warning, info, friendly,
            internal, debug)

        Returns:
            True if the category should be displayed at current verbosity level
        """
        return category in self._RULES.get(self.level, [])

    def format_message(self, category, message):
        """Format message based on category and current level.

        Args:
            category: Message category for appropriate prefix and color
            message: The message content

        Returns:
            Formatted message with prefix; ANSI-colored for the category.
            ``click.echo`` strips the codes when the output is not a TTY.
        """
        formatted = f"{_EMOJI_PREFIXES.get(category, '')}{message}"
        fg = _CATEGORY_COLORS.get(category)
        return click.style(formatted, fg=fg) if fg else formatted

    def _echo(self, category, message, err=False):
        """Internal echo method that handles category checking and formatting.

        Args:
            category: Message category
            message: The message content
            err: Whether to output to stderr
        """
        if not self.should_show(category):
            return
        formatted = self.format_message(category, message)
        if formatted:
            click.echo(formatted, err=err)

    # Convenience methods matching logging API
    def error(self, message, err=True):
        """Log an error message."""
        self._echo("error", message, err=err)

    def warning(self, message, err=False):
        """Log a warning message."""
        self._echo("warning", message, err=err)

    def info(self, message, err=False):
        """Log an info message."""
        self._echo("info", message, err=err)

    def success(self, message, err=False):
        """Log a success message."""
        self._echo("success", message, err=err)

    def friendly(self, message, err=False):
        """Log a friendly message (shown at friendly level and above)."""
        self._echo("friendly", message, err=err)

    def internal(self, message, err=False):
        """Log internal debugging information (shown at verbose level)."""
        self._echo("internal", message, err=err)

    def debug(self, message, err=False):
        """Log diagnostics (shown at debug level only)."""
        self._echo("debug", message, err=err)

    def output(self, message, err=False):
        """Print command output verbatim — unstyled, shown at info level."""
        if self.should_show("info"):
            click.echo(message, err=err)


def confirm(message, default=True, abort=False):
    """Ask the user for confirmation.

    Args:
        message: The confirmation message
        default: Default value if user doesn't respond (default: True)
        abort: If True, abort on negative response (default: False)

    Returns:
        True if user confirms, False otherwise
    """
    import sys

    from .cli_utils import InputRequired, no_input

    if no_input():
        raise InputRequired(
            f"Confirmation '{message}' requires interactive input, "
            "but input is disabled (--no-input / OSH_NO_INPUT)."
        )
    if not sys.stdin.isatty():
        # Non-interactive mode, return default
        return default

    return click.confirm(message, default=default, abort=abort)


def _detect_verbosity(base):
    """Detect appropriate verbosity level based on user experience and project state.

    Args:
        base: Project root directory, or None if no project found

    Returns:
        Appropriate verbosity level for the current context
    """
    # Check project config first (highest priority after CLI)
    if base is not None and (base / ".osh").exists():
        verbosity = _normalize_level(read_project_config(base, "verbosity"))
        if verbosity and verbosity in Echo.LEVELS:
            return verbosity

    # Fall back to global user config
    user_cfg = load_user_init_config()
    if "verbosity" in user_cfg:
        verbosity = _normalize_level(user_cfg["verbosity"])
        if verbosity in Echo.LEVELS:
            return verbosity

    # No project or no explicit setting - determine based on context
    if base is None or not (base / ".osh").exists():
        return "friendly"  # New user, no project yet

    # If config exists but no explicit setting, assume normal (experienced user)
    return "normal"


def _normalize_level(level):
    """Map legacy level names (e.g. ``quiet``) to the current vocabulary."""
    if not isinstance(level, str):
        return level
    return Echo._ALIASES.get(level, level)

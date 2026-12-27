"""Permanent top-level shortcuts that delegate to ``osh env`` commands.

``osh init`` and ``osh stop`` stay as familiar spellings. A shortcut runs
exactly the canonical command — same arguments, options, output, JSON and
exit codes — and announces it first with a ``Running osh env ...`` line on
stderr. The line is informational, not a deprecation warning: it is
suppressed by ``--silent`` (through the echo level), by JSON output, and
on ``--help`` (help parsing exits before the shortcut's invoke runs).
"""

import click

from .. import echo
from ..cli_utils import NaturalOrderGroup


def _announce(display, ctx):
    """Print ``Running <display>`` unless JSON output mode is active."""
    if ctx.params.get("as_json") or ctx.params.get("json"):
        return
    echo.info(f"Running {display}", err=True)


class ShortcutCommand(click.Command):
    """A command announcing its canonical ``osh env`` name, then delegating.

    Params, help and the callback are the canonical command's own, so the
    shortcut cannot drift from it. ``--help`` exits during parsing, before
    :meth:`invoke` runs, so help never prints the announcement.
    """

    def __init__(self, canonical, display, **kwargs):
        self.canonical = canonical
        self.display = display
        super().__init__(
            name=canonical.name,
            callback=None,
            params=[],
            help=canonical.help,
            short_help=canonical.short_help,
            context_settings=canonical.context_settings,
            **kwargs,
        )

    def get_params(self, ctx):
        # Delegating keeps merged runtime/plugin options identical.
        return self.canonical.get_params(ctx)

    def format_help(self, ctx, formatter):
        self.canonical.format_help(ctx, formatter)

    def invoke(self, ctx):
        _announce(self.display, ctx)
        return self.canonical.invoke(ctx)


class ShortcutGroup(NaturalOrderGroup):
    """A group delegating resolution to a canonical command group.

    ``osh init`` delegates to ``osh env init`` and announces it; members
    named in *member_displays* map to their own ``osh env ...`` line —
    ``osh init info`` announces ``osh env info`` — and a member that is
    itself a group (``extra-addons``) can carry a nested display map so
    ``osh init extra-addons add`` announces ``osh env add``.

    ``self.commands`` is shared with the canonical group so plugin
    commands registered on either spelling are visible under both.
    """

    def __init__(self, canonical, display, member_displays=None, **kwargs):
        super().__init__(
            name=canonical.name,
            callback=canonical.callback,
            help=canonical.help,
            short_help=canonical.short_help,
            context_settings=canonical.context_settings,
            **kwargs,
        )
        self.canonical = canonical
        self.display = display
        self.member_displays = member_displays or {}
        self.commands = canonical.commands
        self.invoke_without_command = canonical.invoke_without_command
        self.no_args_is_help = canonical.no_args_is_help

    def _display_for(self, name):
        """Return ``(display, nested_member_displays)`` for member *name*."""
        spec = self.member_displays.get(name, self.display)
        return spec if isinstance(spec, tuple) else (spec, {})

    def _wrap(self, name, cmd):
        display, nested = self._display_for(name)
        if isinstance(cmd, click.Group):
            return ShortcutGroup(cmd, display, member_displays=nested)
        return ShortcutCommand(cmd, display)

    def get_command(self, ctx, name):
        cmd = self.canonical.get_command(ctx, name)
        return None if cmd is None else self._wrap(name, cmd)

    def list_commands(self, ctx):
        return self.canonical.list_commands(ctx)

    def resolve_command(self, ctx, args):
        cmd_name, cmd, rest = self.canonical.resolve_command(ctx, args)
        if cmd is not None:
            cmd = self._wrap(cmd_name, cmd)
        return cmd_name, cmd, rest

    def format_help(self, ctx, formatter):
        self.canonical.format_help(ctx, formatter)

    def invoke(self, ctx):
        # Bare ``osh init``: announce, then run the group callback (the
        # overview) exactly like the canonical group. Subcommand dispatch
        # announces inside each wrapped command's invoke — after its
        # argument context parses, so ``--help`` never triggers it.
        if not ctx.protected_args:
            _announce(self.display, ctx)
        return super().invoke(ctx)

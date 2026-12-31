"""Lifecycle command group for an Osh environment."""

import click

from ..cli_utils import NaturalOrderGroup, show_overview
from .env_update_cmd import update
from .extra_addons_cmd import extra_addons
from .init_cmd import init, init_setup_example
from .init_info_cmd import info
from .stop_cmd import stop


@click.group(cls=NaturalOrderGroup, invoke_without_command=True, no_args_is_help=False)
@click.pass_context
def env(ctx):
    """Set up, inspect, update, or stop an Osh environment."""
    if ctx.invoked_subcommand is None:
        show_overview(
            ctx,
            "osh env",
            "Manage an Osh environment from setup to shutdown.",
            [
                (f"init {init_setup_example()}", "Set up a project and runtime."),
                ("info", "Inspect the current project and runtime."),
                ("update", "Refresh managed Odoo sources and the runtime."),
                ("add <dir>", "Register an extra addons directory."),
                ("remove <name>", "Unregister an extra addons directory."),
                ("list", "List the registered extra addons directories."),
                ("stop --list", "Preview what the runtime would stop."),
                ("stop", "Stop resources managed by the runtime."),
            ],
        )


env.add_command(init)
env.add_command(info)
env.add_command(update)
for _name in ("add", "remove", "list"):
    env.add_command(extra_addons.commands[_name])
env.add_command(stop)

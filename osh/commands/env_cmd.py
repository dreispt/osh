"""Lifecycle command group for an Osh environment."""

import click

from ..cli_utils import NaturalOrderGroup, show_overview
from .init_cmd import init, init_setup_example
from .init_info_cmd import info
from .stop_cmd import stop


@click.group(cls=NaturalOrderGroup, invoke_without_command=True, no_args_is_help=False)
@click.pass_context
def env(ctx):
    """Set up, inspect, or stop an Osh environment."""
    if ctx.invoked_subcommand is None:
        show_overview(
            ctx,
            "osh env",
            "Manage an Osh environment from setup to shutdown.",
            [
                (f"init {init_setup_example()}", "Set up a project and runtime."),
                ("info", "Inspect the current project and runtime."),
                ("stop --list", "Preview what the runtime would stop."),
                ("stop", "Stop resources managed by the runtime."),
            ],
        )


env.add_command(init)
env.add_command(info)
env.add_command(stop)

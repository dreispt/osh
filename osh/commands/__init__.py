"""Osh CLI sub-commands packaged as individual modules.

Importing this package provides the list `COMMANDS` that can be registered
with the root click group in `cli.py`.
"""

from . import (
    config_cmd,
    db_cmd,
    env_cmd,
    init_cmd,
    odoo_cmd,
    plug_cmd,
    shell_cmd,
    skill_cmd,
    stop_cmd,
    update_cmd,
)

COMMANDS = [
    init_cmd.init,
    env_cmd.env,
    stop_cmd.stop,
    odoo_cmd.odoo,
    shell_cmd.exec_cmd,
    db_cmd.db,
    config_cmd.config,
    update_cmd.update,
    plug_cmd.plug,
    skill_cmd.skill,
]

__all__ = ["COMMANDS"]

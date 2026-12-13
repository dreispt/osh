"""`osh exec` command implementation.

``osh exec`` enters the project's runtime environment (local virtualenv or
Docker container) with ``ODOO_RC`` and PostgreSQL connection variables already
set for the active branch/database. Other commands, such as ``osh odoo``, build
on top of it. ``osh shell`` remains registered as a hidden alias.
"""

import configparser
import re

import click

from .. import db as db_module
from .. import echo
from ..cli_utils import handler_command
from ..common import (
    env_root,
    find_project_root,
    get_odoo_config_path,
    get_osh_odoo_config_path,
    has_arg,
)
from ..handlers import CommandHandler
from ..runtimes import EnvSpec
from .helpers import check_run_diagnostics


def build_dynamic_odoo_config(
    base,
    db_name,
    runtime,
    *,
    conf_path=None,
    no_db_filter=False,
    extra_args=(),
):
    """Build a branch/database-specific Odoo config file in ``.osh/cache/env``.

    The generated config starts from ``.osh/odoo.conf`` (or ``.odoorc``) and
    adds the discovered addons path, ``db_name`` and ``dbfilter`` so that
    ``odoo-bin`` and ``psql`` work inside the environment without extra flags.

    The *runtime* parameter is used to build runtime-specific addons paths
    (e.g., container paths for Docker runtimes).
    """
    if conf_path is None:
        cache_dir = env_root(base) / ".osh" / "cache" / "env"
        cache_dir.mkdir(parents=True, exist_ok=True)
        branch = db_module.sanitize_db_name(db_module.resolve_branch(base, None))
        safe_db = db_module.sanitize_db_name(db_name) if db_name else "none"
        conf_path = cache_dir / f"{branch}-{safe_db}.conf"
    else:
        conf_path.parent.mkdir(parents=True, exist_ok=True)

    source = get_osh_odoo_config_path(base)
    if not source.exists():
        source = get_odoo_config_path(base)

    cfg = configparser.ConfigParser()
    sources = []
    base_conf = runtime.base_odoo_conf(base)
    if base_conf is not None and base_conf.is_file():
        # The BYO base config (``--odoo-conf``) seeds the generated config;
        # the project's own config overrides it.
        sources.append(base_conf)
    if source.exists():
        sources.append(source)
    cfg.read([str(path) for path in sources], encoding="utf-8")
    if not cfg.has_section("options"):
        cfg.add_section("options")

    if not has_arg(extra_args, "--addons-path"):
        addons_paths = runtime.build_addons_paths(base, include_themes=True)
        if addons_paths:
            cfg.set("options", "addons_path", ",".join(str(p) for p in addons_paths))

    if not cfg.has_option("options", "data_dir"):
        data_dir = runtime.odoo_data_dir(base)
        if data_dir:
            cfg.set("options", "data_dir", str(data_dir))

    if db_name:
        cfg.set("options", "db_name", db_name)
        if not no_db_filter:
            cfg.set("options", "dbfilter", f"^{re.escape(db_name)}$")

    with conf_path.open("w", encoding="utf-8") as f:
        cfg.write(f)

    return conf_path


def prepare_env_context(
    base,
    runtime,
    *,
    ctx=None,
    db_name=None,
    no_db_filter=False,
    extra_args=(),
    dry_run=False,
):
    """Build the dynamic Odoo config and environment variables for a runtime.

    Returns ``(config_path, env_vars, db_name)``. ``config_path`` is ``None``
    when the user passed an explicit ``--config`` argument. ``env_vars``
    contains ``ODOO_RC`` and PostgreSQL connection variables when available.

    The database name is resolved without probing or prompting — commands
    that need an existing database resolve it beforehand and pass it in.

    *base* ``None`` (no project — only reachable via ``db exec``) skips
    the generated config and db-name resolution entirely: there is no
    ``.osh`` to write the config into and no branch→database mapping, so
    only an explicit ``-d``/``--database`` produces ``PGDATABASE``.
    """
    explicit_config = has_arg(extra_args, "--config", short="-c")
    no_db_filter = no_db_filter or has_arg(extra_args, "--db-filter")
    if not db_name and not explicit_config and base is not None:
        db_name = db_module.resolve_db_name(base)

    conf_path = None
    if base is not None and not explicit_config:
        conf_path = build_dynamic_odoo_config(
            base,
            db_name,
            runtime,
            no_db_filter=no_db_filter,
            extra_args=extra_args,
        )

    env_vars = {}
    if conf_path:
        env_vars["ODOO_RC"] = str(conf_path)
    env_vars.update(db_module.get_pg_env(base))
    if db_name:
        env_vars["PGDATABASE"] = db_name

    return conf_path, env_vars, db_name


class ShellRun(CommandHandler):
    """Enter the project's runtime environment or run a command in it.

    Without arguments this opens an interactive shell in the active target
    (local host, virtualenv, or Docker container) with ``ODOO_RC`` and PostgreSQL
    connection variables (``PGHOST``, ``PGUSER``, ...) already configured for
    the current branch and database. Any arguments are passed through as a
    command to run inside the environment.

    Passing an explicit ``--config``/``-c`` or ``--db-filter`` argument
    suppresses the generated config and dbfilter, exactly as when calling
    ``odoo-bin`` directly.

    Examples:

    \b
      osh exec
      osh exec odoo --version
      osh exec psql
      osh exec odoo -i base
    """

    # Extension surface: parsed params (``dry_run``, ``compose_file``,
    # ``extra_args``) plus ``base``, ``runtime``, ``args``, ``db_name`` and
    # ``env_spec`` as ``run()`` fills them in; ``execute()`` dispatches on
    # ``use_db_env`` — set by ``db exec`` to enter the database
    # environment instead of the project one.
    _cli_name = "exec"
    _cli_context_settings = dict(ignore_unknown_options=True)

    dry_run = False
    compose_file = None
    extra_args = ()
    use_db_env = False

    @click.option(
        "--dry-run",
        is_flag=True,
        help="Print the assembled command without executing it.",
    )
    @click.option(
        "--compose-file",
        default=None,
        envvar="OSH_COMPOSE_FILE",
        help="Docker Compose file to use (e.g. devel.yaml for Doodba). "
        "Defaults to $OSH_COMPOSE_FILE.",
    )
    @click.argument("extra_args", nargs=-1, type=click.UNPROCESSED)
    def run(self):
        # ``db exec`` (``use_db_env``) is the one entry point allowed
        # outside a project — it resolves to the host runtime with the
        # ambient libpq environment. Plain ``osh exec`` still requires
        # a project.
        self.base = find_project_root(required=not self.use_db_env)
        if (
            not self.use_db_env
            and not self.dry_run
            and not self.extra_args
            and self.ctx.info_name == "exec"
        ):
            from ..update_check import maybe_check

            maybe_check()
        self.runtime = db_module.resolve_runtime(self.base)
        if self.base is not None:
            check_run_diagnostics(
                self.base, self.runtime, self.ctx, compose_file=self.compose_file
            )
        self.args = list(self.extra_args)
        if self.args and self.args[0] == "--":
            self.args.pop(0)
        self.env_spec = self.build_env_spec()
        self.execute()

    def build_env_spec(self):
        """Assemble the ``EnvSpec`` passed to ``runtime.env()``."""
        conf_path, env_vars, resolved_db = prepare_env_context(
            self.base,
            self.runtime,
            ctx=self.ctx,
            db_name=parse_explicit_db(self.args),
            extra_args=self.args,
            dry_run=self.dry_run,
        )
        if conf_path:
            echo.info(f"Using config: {conf_path}")
        if resolved_db:
            echo.info(f"Using database: {resolved_db}")
        self.db_name = resolved_db
        return EnvSpec(
            argv=self.args,
            env=env_vars,
            db_name=resolved_db,
            config_path=str(conf_path) if conf_path else None,
        )

    def execute(self):
        """Enter the environment with the prepared ``EnvSpec``.

        ``use_db_env`` selects the environment where the database runs —
        the Compose ``db`` service on Docker projects — over the project
        environment.
        """
        env_fn = self.runtime.db_env if self.use_db_env else self.runtime.env
        env_fn(self.ctx, self.base, self.env_spec, dry_run=self.dry_run)


exec_cmd = handler_command("exec", ShellRun)


def parse_explicit_db(extra_args):
    """Return the database name explicitly passed via -d/--database, if any."""
    for i, arg in enumerate(extra_args):
        if arg in ("-d", "--database"):
            value = extra_args[i + 1] if i + 1 < len(extra_args) else ""
            return value if value and not value.startswith("-") else None
        if arg.startswith("-d") and len(arg) > 2:
            return arg[2:]
        if arg.startswith("--database="):
            return arg.split("=", 1)[1]
    return None

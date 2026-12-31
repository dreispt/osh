"""``osh env update`` — refresh managed Odoo sources, then the runtime.

``osh env update`` is the only source-refresh path: ``osh init`` sets the
environment up and no longer accepts ``--update-sources``/``--ref``/
``--date``/``--force``. Bare ``osh env update`` refreshes every managed
source of the project's edition; ``SOURCE`` arguments restrict the
refresh. The active runtime is re-initialised afterwards so changed
environment inputs (requirements, generated stack) apply.
"""

import click

from .. import echo
from ..cli_utils import confirm_or_force, handler_command
from ..common import env_root, find_project_root
from ..config import get_project_config
from ..db import get_active_runtime_name
from ..handlers import CommandHandler
from ..sources import SOURCE_NAMES, parse_source_pins, update_osh_sources


class EnvUpdate(CommandHandler):
    """Refresh the environment's managed Odoo sources, then the runtime.

    With no SOURCE the update covers every source of the project's
    edition — odoo, enterprise, design-themes. Naming sources restricts
    the refresh: ``osh env update enterprise``. A source outside the
    project's edition, or an unknown name, is a usage error.

    ``--ref`` pins a source to a branch, tag or commit sha — full or
    abbreviated. ``--date`` pins at the newest upstream commit on or
    before a date or timestamp, the way Odoo.sh pins a deploy. A bare
    pin value applies to the selected sources; ``NAME=`` scopes it.

    Examples:

    \b
      osh env update                                # all managed sources
      osh env update enterprise                     # only enterprise
      osh env update --ref odoo=abc1234             # pin one source to a commit
      osh env update odoo --date '2026-10-15 14:30' # pin at a timestamp
    """

    _cli_name = "env.update"

    @click.argument("sources", nargs=-1, metavar="[SOURCE...]")
    @click.option(
        "--ref",
        "refs",
        multiple=True,
        metavar="[NAME=]VALUE",
        help="Pin sources to a branch, tag or commit sha — full or "
        "abbreviated (7+ hex). A bare VALUE applies to the selected "
        "sources, NAME= scopes it to odoo, enterprise or design-themes.",
    )
    @click.option(
        "--date",
        "dates",
        multiple=True,
        metavar="[NAME=]VALUE",
        help="Pin sources at the newest upstream commit on or before the "
        "date or timestamp (git approxidate, e.g. '2026-10-15' or "
        "'2026-10-15 14:30'), the way Odoo.sh pins a deploy. Same NAME= "
        "scoping as --ref.",
    )
    @click.option(
        "--force",
        "force",
        is_flag=True,
        help="Discard uncommitted changes in managed source clones without asking.",
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        help="Show what would be updated without modifying anything.",
    )
    def run(self):
        base = find_project_root(required=False)
        if base is None:
            if self.sources or self.refs or self.dates:
                raise click.UsageError(
                    "SOURCE selection and --ref/--date need a project — "
                    "run 'osh env update' inside an Osh project."
                )
            update_osh_sources(None, dry_run=self.dry_run)
            return
        env_dir = env_root(base)
        allowed = _edition_sources(env_dir)
        selected = self._select_sources(allowed)
        pins = parse_source_pins(self.refs, self.dates, source_names=selected)
        update_osh_sources(
            env_dir,
            version=get_project_config(env_dir, "init", "version"),
            pins=pins,
            dry_run=self.dry_run,
            force=self.force,
            confirm_discard=(None if self.dry_run else _confirm_source_discard),
            sources=selected,
        )
        self._refresh_runtime(env_dir)

    def _select_sources(self, allowed):
        """Validate SOURCE arguments against the project's edition."""
        for name in self.sources:
            if name not in SOURCE_NAMES:
                raise click.UsageError(
                    f"Unknown source '{name}'. "
                    f"Expected one of: {', '.join(SOURCE_NAMES)}."
                )
            if name not in allowed:
                raise click.UsageError(
                    f"Source '{name}' is not part of this project's "
                    f"edition (sources: {', '.join(allowed)})."
                )
        return list(dict.fromkeys(self.sources)) or allowed

    def _refresh_runtime(self, env_dir):
        """Re-run init for the active runtime so new sources take effect."""
        runtime_name = get_active_runtime_name(env_dir, default=None)
        if not runtime_name or runtime_name == "host":
            return
        if self.dry_run:
            echo.info(
                f"Would re-run 'osh env init {runtime_name}' to refresh "
                "the runtime.",
                err=True,
            )
            return
        echo.info(f"Refreshing the '{runtime_name}' runtime…", err=True)
        from .init_cmd import Init

        Init(self.ctx, runtime_name=runtime_name).run()


def _edition_sources(base):
    """Return the managed source names valid for the project's edition.

    The edition's sources plus any managed clones already installed —
    a clone added through an explicit source flag stays managed even
    when the recorded edition does not include it.
    """
    edition = (get_project_config(base, "init", "edition") or "ce").lower()
    names = {"odoo"}
    if edition in ("ee", "sh"):
        names.add("enterprise")
    if edition == "sh":
        names.add("design-themes")
    osh_dir = base / ".osh"
    for name in SOURCE_NAMES:
        link = osh_dir / name
        if link.exists() or link.is_symlink():
            names.add(name)
    return [name for name in SOURCE_NAMES if name in names]


def _confirm_source_discard(name, checkout):
    """Ask whether a dirty managed source checkout may be reset."""
    return confirm_or_force(
        f"Discard uncommitted changes in {checkout} and update {name}?",
        force=False,
        non_interactive_error=(
            f"{name}: uncommitted changes in {checkout}. "
            "Use --force to discard them."
        ),
        abort=False,
    )


update = handler_command("update", EnvUpdate)

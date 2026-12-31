# Osh Roadmap

This roadmap separates work in progress, open proposals, and recently
shipped changes. See the [changelog](CHANGELOG.md) for release history.

## In Progress

- **Database restore and filestore safety (unreleased).** Extend the
  staged replacement shipped in 2.2.0 with filestore visibility in
  `osh db show`, approval before replacing a shared filestore, and
  cleanup of failed or abandoned staging. See the
  [database safety spec](specs/db-target-safety.md).

## Open Proposals

### Command surface reorganization

Make `osh env` the canonical home of the project environment's
lifecycle. `osh env update [SOURCE...]` replaces
`osh init --update-sources`, and `osh env add`/`remove`/`list` replace
`osh init extra-addons`. `osh init` and `osh stop` stay as permanent
shortcuts that print the `osh env` command they run. `osh apps`,
`osh exec`, and `osh db` are unchanged. See the
[reorg spec](specs/ux-surface-reorg.md).

### `osh setup`: managing the osh installation (on hold)

Group self-management under `osh setup`: `update`, `plugins`, and
`skill`. `feature/osh-updates` implements release checks,
installer-backed upgrades, opt-in update notices, and plugin inventory
as top-level `osh update` and `osh plug`. That branch is held until it
moves under `osh setup`, so it never ships commands that are deprecated
right away. See the [`osh setup` spec](specs/osh-setup.md) for placement
and naming, and the [Osh updates spec](specs/osh-updates.md) for
behavior.

### Agent-friendly surface

Automation already has [scripting support](docs/SCRIPTING.md): JSON
reports, `osh env info` for environment inspection, and `--no-input` to
avoid prompts. `osh db copy`, `osh db drop`, and `osh db restore` already
have scoped `--force` options. `osh db unset` changes a mapping without a
prompt; it does not drop the database. A global `--yes` remains out of scope.

- **Cross-project stop previews.** Consider JSON output for
  `osh env stop --all --list`. The all-project preview currently has text
  output; `osh env stop --list --json` is per-project.
- **`osh test` automation.** Document non-interactive module and test
  selection, argument forwarding, and exit behavior before deciding
  whether a structured test report is needed.

### Plugin API improvements

- Document the exact keys passed in `**options` for each lifecycle method, or replace `**options` with named keyword arguments.
- Graduate the built-in `osh_backup` plugin (`osh db backup`, `osh db restore`, bundled source schemes) into a separately distributed repository once the plugin boundary has proven stable.

### Plugin test discovery

Built-in plugin tests already live in their plugin directories
(`osh/plugins/<plugin>/tests/`) and run under the same `pytest`
invocation as the top-level suite. What remains is discovering and
running tests shipped by third-party entry-point plugins — similar to
what is already implemented in `dreispt/osh-contrib`.

### Multiple Odoo versions per environment

Let one project carry several Odoo versions side by side and switch between them: `osh init -v 19.0` initialises a new version's environment, and `osh init -v 18.0` initialises or switches to another — each version keeps its own environment under a versioned `.osh/` subdir (`.osh/19.0`, `.osh/18.0`), with the venv moving inside it (`.osh/19.0/.venv`) instead of the project root. The recorded project version becomes per-branch state: a git branch maps to a database _and_ to an Odoo version, so `osh odoo` and `osh exec` resolve the binaries for the branch's target version. Existing projects need detection of the old flat `.osh/` layout versus the new versioned one, plus a migration path offered to the user (e.g. move `.venv` and friends under `.osh/<current-version>/` on the next `osh init`). Other open points: what else is per-version (`odoo.conf`, `docker.toml`, the active runtime, neutralize scripts) versus project-wide.

### uv fallback for unsupported source distributions

`uv pip install` rejects a few very old source distributions (e.g.
`pypdf2==1.26.0`, tarballs without `ustar` headers) that `pip` handles
fine. Today the docs suggest `--installer pip`; consider automatically
retrying the requirements install with pip when uv fails on an sdist.

### Switch ports on Docker

- Consider what `osh odoo -p <port>` should do in Docker environments regarding the build-image state: the port override already forces a stack recreate, but the stale-input check and fingerprint handling apply independently of it.

### `osh doctor` redesign

The `osh doctor` command was removed; the diagnostics machinery behind it stays and is still used by `osh init`/`osh odoo`/`osh exec` pre-flight (`Runtime.diagnose`, `Diagnostics`, `collect_diagnostics`, `check_run_diagnostics` in `osh/commands/helpers.py`). Design notes for bringing it back:

- Add JSON output from the start. Unlike `osh env info`, which reports
  resolved configuration, `osh doctor` would run live checks such as
  PostgreSQL reachability and runtime readiness.
- Reintroduce `osh doctor` as a `CommandHandler` (`_cli_name = "doctor"`) so plugins extend it by subclassing — e.g. a plugin adds its own check sections via `extends = ["doctor"]`.
- Per-runtime detail can fold into the core command by delegating to the active runtime's `diagnose(phase="doctor")` — the `"doctor"` phase convention and `diagnose_sections_for_phase` are still in place.
- The removed helpers to restore: `Diagnostics.report()` and `report_diagnostics()` (topic-sectioned output), and the doctor-phase project-layout diagnostics (`_add_nesting_diagnostics`) which reported enclosing/nested `.osh` environments — init still guards nesting via `_check_nesting` in `init_cmd.py`, and the `init.parent` record it writes is still there to acknowledge intentional nesting.
- `Diagnostics` keeps collecting `info` entries during `init`/`run` phases (e.g. `osh odoo` reads `info["<runtime>"]["odoo_executable"]`), so a revived doctor can render what runtimes already collect.

## Shipped in 2.2.0

- **CLI discovery and environment navigation.** Short, read-only command
  overviews and the `osh env` lifecycle group shipped in 2.2.0. The
  original lifecycle commands still work. See the
  [CLI discovery spec](specs/cli-discovery.md).
- **Shared backup helpers.** The runtime-aware database dump and Odoo ZIP
  helpers are available to plugins. See the
  [shared backup helpers spec](specs/shared-backup-helpers.md).

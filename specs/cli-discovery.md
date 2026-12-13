# CLI discovery and environment navigation

**Status:** Implemented (not yet shipped)
**Date:** 2026-12-13
**Scope:** Osh command-line help, environment navigation, and next-step hints
**Related:** `specs/db-target-safety.md`, `docs/SCRIPTING.md`, `DEVELOP.md`

## Context

Before this change, bare `osh` printed full help and exited with code 2.
Bare `osh db` printed full help and exited with code 0.
Bare `osh init` reported status in an initialized project and could
attempt setup elsewhere. Environment inspection and teardown are
discoverable in separate command branches (`osh init info` and `osh stop`).

## Contract

- Bare `osh`, `osh init`, `osh db`, and `osh env` print a short intro, a
  curated set of commands with an action for each, and the matching
  `--help` pointer. These are successful invocations (exit 0), not usage
  errors. They work without an initialized project and do not prompt,
  write state, start a runtime, or contact a database. `-C` still selects
  the directory and invalid input still gets the normal usage error.
- Explicit `--help` or `-h` remains the reference: flags, examples, and
  complete visible command listings, including registered plugin commands
  and applicable runtime names. Short views only recommend commands that
  are available. Do not load runtime implementations just for discovery.
- The root overview teaches the common path: set up with an explicit
  runtime (`osh init venv 20.0` when available), start Odoo (`osh odoo`),
  run a command or open a shell (`osh exec`), find the branch database
  (`osh db`), and find environment lifecycle commands (`osh env`).
- The init overview points to explicit setup, `osh init info` for status,
  and `osh stop --list` to preview teardown. A zero-argument init never
  sets up a project, even when a version default is available. Explicit
  setup arguments and options keep their behavior (including `--ask`,
  `--yes`, and `--update-sources`). Document that scripts relying on bare
  init must pass a setup argument or option; use `osh init info` for status.
- The database overview explains that the current Git branch selects the
  default database. Highlight `osh db show`, `osh db list`, and
  `osh db copy <source-db> --to-current`. Include backup and restore
  discovery when available; point to `osh db restore --help` rather than
  suggesting a restore against an unspecified target. Keep destructive
  operations out of the quick overview, not out of full help.
- `osh env` is a lifecycle group, not a second spelling for the init
  parser. `osh env init`, `osh env info`, and `osh env stop` use the same
  commands as `osh init`, `osh init info`, and `osh stop`. Keep both
  paths, including options, JSON, exit codes, plugin extensions, and
  init subcommands contributed by plugins. Help and usage can show the
  invoked path. Bare `osh env init` still shows setup guidance rather
  than running setup. The overview lists `osh env stop --list` before
  the stopping action. An installed top-level command named `env`
  follows the existing plugin-prefix collision rule.
- Bare `osh odoo` still runs Odoo and bare `osh exec` still opens the
  runtime shell. Keep their own help and argument forwarding unchanged.
- Keep follow-up hints small: after successful setup, point to `osh odoo`
  when the runtime is ready, or to explicit runtime setup if none was
  selected. Do not suggest running Odoo after a dry run, a fingerprint-only
  run, or an unsuccessful runtime setup.
  `osh db show` suggests `osh db copy` only when the branch database is
  confirmed absent. Hints go to stderr and are omitted in JSON mode and
  silent operational output. Discovery stays available with `--no-input`
  and never depends on a terminal.

## Alternatives considered

- Do not make `osh env` a flat alias of `osh init`. The noun should describe
  a place to manage an environment, not imply setup on entry.
- Do not introduce `osh run`: it could mean either run Odoo or execute
  any runtime command. Keep `osh odoo` distinct from `osh exec`.
- Defer `osh odoo-bin`. It is a recognizable migration alias, but no need
  to add a second spelling yet. Explain what `osh odoo` wraps in full help.
- Do not put live diagnostics in the short views. Keep them fast and
  usable before setup. Explicit inspection commands own live status.
- 2026-12-13: Ship short overviews and hints first. Defer `osh env` until
  there is a reason to add another path to the existing lifecycle commands.
- 2026-12-13: Add `osh env` as requested. Register the existing commands
  under it rather than forwarding argv or duplicating option definitions.

## Tasks

- [x] Pin the CLI contract in acceptance tests before implementation:
      exercise discovery inside and outside a project, with no prompts or
      writes; compare full help with the short views; check plugin discovery
      without eager loading; preserve explicit setup and Odoo/exec dispatch.
- [x] Add the short views for `osh`, `osh init`, and `osh db` and update
      documentation for the bare-init change and exit codes.
- [x] Add `osh env` and cover parity with the existing lifecycle commands,
      including `--list --json` and plugin extension behavior. Check that an
      installed command with the same name follows the existing collision rule.
- [x] Add the two workflow hints and verify JSON and silent output stay
      unchanged. Update the command reference and bundled skill when shipped.

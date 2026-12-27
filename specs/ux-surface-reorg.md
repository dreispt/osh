# UX surface reorganization

**Status:** Draft
**Date:** 2026-12-20
**Scope:** The osh command tree: top-level nouns, shortcuts, plugin placement rules
**Related:** `specs/osh-setup.md` (the `osh setup` group), `specs/cli-discovery.md`, `specs/osh-updates.md`, `docs/SCRIPTING.md`, `docs/PLUGINS.md`

## Context

The command tree grew organically and shows structural strain:

- `osh init` is overloaded: setup wizard, runtime picker, environment
  inspection (`info`), and addon-path management (`extra-addons`).
- Lifecycle is triplicated: `osh init`/`osh env init`,
  `osh stop`/`osh env stop`, `osh init info`/`osh env info`.
- `osh init extra-addons` manages addon paths, which is not initialization.
- Module operations live in a plugin-owned `osh apps` group with no link
  to the `addons` vocabulary that Odoo users know.
- Self-management is arriving flat: the update spec proposes top-level
  `osh update` and `osh plug`, and `osh skill` is already top-level.
- Plugin commands land inconsistently: some nest under `db`, some own
  top-level groups.

The reorg is a clean-slate rethink around five nouns: **setup, env, exec,
db, addons**. Backward compatibility is required: old spellings keep
working with deprecation warnings through the 2.x series and may be
removed in 3.0.

_2026-12-24 — revised: the nouns are **env, exec, db**, plus `setup` on
hold in `specs/osh-setup.md`. `addons` is dropped: `osh apps` stays as it
is. Old spellings are not deprecated: `osh init` and `osh stop` stay as
permanent shortcuts (see "Shortcuts")._

## The nouns

The split that resolves the `init` overload: **setup is osh-the-installation;
env is the project environment**, and project initialization is an action
on the environment, not a separate noun.

### `osh setup` — the osh installation itself

Self-management of the CLI installation. Rarely used, never project-scoped.
It groups `update`, `plugins`, and `skill`.

_2026-12-24 — the group's design moved to its own spec,
`specs/osh-setup.md`, and is on hold there. This reorg proceeds with the
other nouns._

### `osh env` — the project environment, full lifecycle

The environment as a place: create it, inspect it, stop it.

- `osh env init [runtime] [version]` — project setup, unchanged from today.
  This is the canonical project-setup path; `osh init` is its shortcut.
- `osh env info` — resolved environment, `--json` readiness check.
- `osh env stop` — teardown.
- `osh env add` / `remove` / `list` — manage extra addon directories
  (today `osh init extra-addons add` / `remove` / `list`). They change
  the environment's generated `addons_path`, so they are environment
  composition, not module operations. Addon directories are the thing
  you add to an environment, so the verbs need no `extra-addons`
  qualifier.
- `osh env update [SOURCE...]` — refresh the environment: Odoo sources and
  the runtime. Takes over `osh init --update-sources` with its `--ref`,
  `--date` and `--force` options. Stale-environment warnings point here
  instead of telling the user to re-run init.
  - `osh env init` drops `--update-sources`, `--ref`, `--date`, and
    `--force`. Init sets up; `osh env update` is the only way to refresh
    sources. Passing one of these options to `osh env init` (or its
    `osh init` shortcut) is a usage error (exit 2) whose message names
    `osh env update` with the same options. Nothing runs.
  - Today's combined `osh init venv --update-sources` (update, then
    re-run init) needs no replacement: `osh env update` already refreshes
    the runtime after the sources.
  - Bare `osh env update` refreshes every managed source of the project's
    edition, then the runtime.
  - Optional `SOURCE` arguments limit the refresh to those sources:
    `osh env update enterprise`. Names are the ones `--ref NAME=` already
    uses: `odoo`, `enterprise`, `design-themes`.
  - A source outside the project's edition (e.g. `enterprise` on `ce`)
    or an unknown name is a usage error (exit 2), and nothing is updated.
  - Pinning carries over unchanged from today's `osh init` options
    (implemented in `osh/sources.py`, `parse_source_pins`):
    - `--ref [NAME=]VALUE` pins to a branch, a tag, or a full 40-char sha.
    - `--date [NAME=]VALUE` pins to the newest upstream commit on or
      before a git approxidate — a date (`2026-10-15`) or a timestamp
      (`'2026-10-15 14:30'`), the way Odoo.sh pins a deploy.
    - Both options repeat. Conflicting pins for one source and unknown
      `NAME=` values are errors.
    - Linked (symlinked) sources are skipped with a "pin ignored" warning.
  - New with source selection: a bare `--ref VALUE` or `--date VALUE`
    applies to the selected sources only. `--ref NAME=VALUE` for a source
    that was not selected is a usage error, not a silent extra update.
  - New: `--ref` accepts abbreviated shas (`--ref odoo=abc1234`).
    - A hex value of 7 to 39 characters is an abbreviated sha candidate.
      Full 40-char shas keep today's direct fetch.
    - A branch or tag with that exact name wins over the sha reading.
    - Servers do not fetch by abbreviation, so osh deepens the tracked
      branch's history until the abbreviation resolves to one commit,
      reusing the deepening already used for full shas and dates.
    - Only commits reachable from the tracked branch resolve. Otherwise
      the error asks for the full sha.
    - An ambiguous abbreviation is an error that lists the matching
      commits. osh never picks one.
    - `--dry-run` reports "would resolve abbreviated commit `<value>`" and
      fetches nothing.
  - `--date` help shows both a date and a timestamp example
    (`'2026-10-15 14:30'`). Timestamps already work: the value is passed
    to `git rev-list --before`, but nothing documents it today.
  - Invalid input exits 2 (usage error), matching the scripting contract.
    This covers unknown or out-of-edition `SOURCE` names and pin
    validation: unknown `NAME=`, empty values, conflicting pins, and
    pins for unselected sources. Today pin errors raise a
    `ClickException` and exit 1. Failures that need the network (a ref,
    sha, or date that does not resolve) stay exit 1.
  - The runtime refresh still runs after a selective source update.
  - Extra addon directories are plain paths and are not `SOURCE` names.
- Bare `osh env` keeps the static curated discovery view. No live status —
  explicit inspection commands own live state.
- Future home of the multi-version proposal: version switching is
  lifecycle (`osh env use 18.0`), not setup.

### `osh exec` — run inside the environment

Unchanged: shell, arbitrary commands, forwarding.

### `osh db` — databases

Unchanged. Mapping (`show`/`set`/`unset`), lifecycle (`copy`/`drop`),
data movement (`backup`/`restore`/`remote`/`backups`), maintenance
(`stats`/`vacuum`/`sanitize`/`dump-convert`) all nest here legitimately —
every one is db-scoped.

### `osh addons` — the addon code layer

New group for module operations and addon code tooling:

- `osh addons install` / `update` / `list` / `uninstall` / `fingerprint` —
  module operations in a database (today `osh apps *`).
- Natural home for migration-script tooling (`collect-migrations`).

_2026-12-24 — dropped: `osh apps` stays unchanged, and `collect-migrations`
stays where it is. No `osh addons` group is added._

### Outside the nouns

- `osh odoo` — kept as the hot-path exception. Nouns organize management,
  but `odoo` is typed dozens of times a day and is smarter than
  `exec odoo` (missing-database assistant, runtime preflight). It is the
  one flat verb in the surface.
- `osh apps` — unchanged, plugin-owned.
- `osh config` — unchanged.
- `osh test` — stays a top-level plugin-owned group; testing is a hot path.
- Plugins may continue to own top-level groups.

## Shortcuts

`osh init` and `osh stop` are permanent shortcuts for `osh env`
commands. They are not deprecated and are not removed in 3.0.

- A shortcut runs exactly the canonical command: same arguments, options,
  output, JSON, exit codes, and plugin extensions.
- Before running, a shortcut prints one info line naming the canonical
  command: `Running osh env init`. Arguments are not repeated.
- The line goes to stderr. It is omitted with `--silent` and in JSON
  mode, like the cli-discovery hints. It is not a warning.
- `--help` on a shortcut shows the canonical command's help, with no
  info line.

| Shortcut                                    | Runs                          |
| ------------------------------------------- | ----------------------------- |
| `osh init …`                                | `osh env init …`              |
| `osh init info`                             | `osh env info`                |
| `osh init extra-addons add`/`remove`/`list` | `osh env add`/`remove`/`list` |
| `osh stop …`                                | `osh env stop …`              |

## Deprecation mapping

| Old spelling                                    | New spelling                      | Notes                                                                |
| ----------------------------------------------- | --------------------------------- | -------------------------------------------------------------------- |
| `osh init …`                                    | `osh env init …`                  | Already exists; top-level becomes alias with warning, removed in 3.0 |
| `osh init info`                                 | `osh env info`                    | Already exists                                                       |
| `osh stop`                                      | `osh env stop`                    | Already exists                                                       |
| `osh init extra-addons add` / `remove` / `list` | `osh env add` / `remove` / `list` | Qualifier dropped                                                    |
| `osh init --update-sources`                     | `osh env update [SOURCE...]`      | Same `--ref`, `--date`, `--force` options; `SOURCE` selection is new |
| `osh apps *`                                    | `osh addons *`                    | Plugin rename, old group aliases                                     |
| `osh backup` (top-level)                        | `osh db backup`                   | Already deprecated                                                   |

`osh env` stops being "a second spelling" and becomes the single lifecycle
path; the deprecation direction reverses the 2.2.0 speculation that both
paths coexist permanently.

_2026-12-24 — superseded by "Shortcuts": `osh init` and `osh stop` are
kept, and `osh apps` is not renamed. The top-level `osh backup` alias was
deprecated before this reorg and is unaffected._

## Alternatives considered

- `osh setup` as project setup: rejected — project initialization is an
  action on the environment, so it belongs to the `env` noun. `setup`
  names the osh installation itself.
- Live status in bare `osh env`: rejected — bare views stay static
  discovery; explicit inspection owns live state (consistent with the
  cli-discovery spec).
- `osh test` under `addons` or `exec`: rejected — test is a hot path and
  plugins may own top-level groups.
- Folding `osh config` into `setup` or `env`: rejected — no changes to
  config in this reorg.
- `osh addons dirs` for extra addon directories: proposed 2026-12-20.
  _2026-12-24 — superseded: now `osh env extra-addons`. Extra addon
  directories change the environment's `addons_path`; they are not module
  operations in a database. Keeping the name avoids a rename._
- `osh env extra-addons add` / `remove` / `list`: proposed 2026-12-24.
  _2026-12-24 — superseded: now flat `osh env add` / `remove` / `list`.
  The qualifier is redundant: addon directories are what gets added to an
  environment. Accepted cost: the verbs are taken if `env` ever needs to
  add something else._
- `osh env update` pulling only extra addon sources: rejected — users
  read "update the env" as refreshing the whole environment, and today's
  extra addon directories are plain paths with nothing to pull.
- Folding the addon directory listing into `osh env info`: rejected in
  favor of `osh env list`, which mirrors `add` / `remove`. `osh env info`
  still reports the resolved `addons_path`.
- Avoiding a third `update` verb: considered. `osh setup update` (osh
  itself), `osh env update` (the environment) and `osh addons update`
  (modules in a database) share a verb. Accepted: the noun scopes the
  meaning, and each discovery view says what its `update` touches.
  _2026-12-24 — `osh addons update` is now `osh apps update`, unchanged._
- Abbreviated sha winning over a same-named branch or tag: rejected —
  names are exact and advertised by the server, while an abbreviation is
  a guess. Git's minimum of 4 hex characters: rejected for 7, git's
  default abbreviation, so ordinary short words are less likely to be
  read as shas.
- Deprecating `osh init` and `osh stop` with warnings and removing them
  in 3.0: proposed 2026-12-20. _2026-12-24 — rejected: they are short,
  familiar, and widely used in scripts and docs. They stay as shortcuts
  that name the canonical command instead of warning._
- Renaming `osh apps` to `osh addons`: proposed 2026-12-20.
  _2026-12-24 — rejected: `osh apps` stays as it is._
- Silent shortcuts with no info line: rejected — the line teaches the
  canonical `osh env` path without nagging.

## Open questions

- Interaction with `specs/osh-updates.md`: revise `osh update`/`osh plug`
  into `osh setup` subcommands before that work ships.
  _2026-12-24 — moved to `specs/osh-setup.md`._
- Deprecation timetable: which 2.x release introduces warnings, and does
  3.0 remove the old spellings?
  _2026-12-24 — resolved: no deprecations; shortcuts are permanent._
- Does `osh env init` keep `--update-sources`, or does only
  `osh env update` refresh sources? The `osh init --update-sources`
  shortcut runs `osh env update` either way.
  _2026-12-24 — resolved: `osh env init` drops `--update-sources` and the
  pin options; only `osh env update` refreshes sources. The shortcut row
  mapping `osh init --update-sources` to `osh env update` is removed:
  the flag is gone from both spellings, and the usage error points to
  `osh env update`. This is the one break in the reorg; existing scripts
  get an actionable error instead of silent different behavior._

## Tasks

- [x] Resolve the noun semantics and the contested placements (2026-12-20).
- [x] Place extra addon directories under `osh env` as flat
      `add` / `remove` / `list`, and add `osh env update` (2026-12-24).
- [x] Move the `osh setup` group and its tasks to `specs/osh-setup.md`
      (2026-12-24).
- [x] Keep `osh apps`, and make `osh init` / `osh stop` permanent
      shortcuts with a "Running" info line (2026-12-24).
- [x] Pin the target tree in acceptance tests (discovery output, shortcut
      info line, exit codes) before implementation (2026-12-26 —
      `tests/test_env_cmd.py`, written failing first).
- [x] Add `osh env add` / `remove` / `list` and `osh env update`
      (2026-12-26 — `env_cmd.py`, `env_update_cmd.py`; runtime refresh
      re-runs init for the active runtime).
- [x] Remove `--update-sources`, `--ref`, `--date`, and `--force` from
      `osh env init`, with a usage error that points to `osh env update`
      (2026-12-26 — `_RemovedInitOption` parses then errors, hidden from
      help, merged into runtime subcommands too).
- [x] Support abbreviated shas in `--ref` (branch/tag names win,
      ambiguity is an error, dry run fetches nothing) (2026-12-26 —
      `_resolve_short_sha` deepens the tracked branch via
      `_rev_list_prefix` on FETCH_HEAD).
- [x] Add a timestamp example to the `--date` help (2026-12-26).
- [x] Make pin and `SOURCE` validation errors exit 2 (2026-12-26 —
      `UsageError` in `_add_source_pin` and `EnvUpdate._select_sources`;
      resolution/network failures stay `ClickException` exit 1).
- [x] Make `osh init` and `osh stop` shortcuts that print
      `Running osh env …` before running the canonical command
      (2026-12-26 — `commands/shortcuts.py`; suppressed by `--silent`,
      JSON output, and `--help`; stderr only).
- [x] Update the bundled agent skill, `osh --help` discovery, and docs
      (2026-12-26 — `SKILL.md`, `cli.py` epilog, `INIT.md`,
      `GETTING-STARTED.md`, `VENV.md`, `SCRIPTING.md`, `README.md`,
      stale-environment hint in `runtimes.py`).

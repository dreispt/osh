# Scripting and automation

`osh` is designed to be driven by scripts and AI agents, not only typed
interactively. This page documents the contract those callers rely on.

## Exit codes

| Code | Meaning                                                       |
| ---- | ------------------------------------------------------------- |
| 0    | Success                                                       |
| 1    | Error or abort — the operation failed or the user answered no |
| 2    | Usage error — bad flags, missing arguments, invalid input     |
| 3    | Interactive input required — see `--no-input` below           |

Bare `osh`, `osh init`, `osh db`, and `osh env` print short overviews and
exit 0.
Scripts must use explicit setup (for example, `osh init venv 20.0
--yes`) or `osh init info --json` for status.

Code 3 is only produced on the no-input path: when `--no-input` or
`OSH_NO_INPUT` is set, a command that would prompt exits with 3 instead
of blocking — **no default is substituted**. The error message names
what input was needed, so the caller can re-issue the command with the
relevant flags (e.g. `--yes`, `--force`, an explicit database name,
`--filestore`).

```sh
osh --no-input db copy prod-dump --to-current   # may exit 3 if the
                                              # source is busy and a
                                              # choice is required
OSH_NO_INPUT=1 osh init 19.0                    # same, via environment
```

`--no-input` is a root option but Click consumes it in any position —
`osh db drop --no-input` works the same as `osh --no-input db drop`.
Everything after a literal `--` is passed through untouched.

## Machine-readable output

Read-only commands accept `--json` and print a stable JSON document on
stdout; diagnostics stay on stderr, so `osh ... --json 2>/dev/null`
parses cleanly:

- `osh db show --json` — branch → database resolution and existence,
  plus the runtime filestore's `path`, `type`, and symlink `target`
  under `filestore` (inside a project). Its `linked_by` field lists
  sibling symlinks that point at the filestore, or is `null` if the
  links cannot be inspected. `exists` is `null` when the
  database cannot be probed — e.g. the runtime is down — never a
  guessed `false`
- `osh db list --json` — project databases (plus plugin extras such as
  dangling filestores)
- `osh config show --json` — the project's `.osh/config.toml` sections
- `osh db backups --json` — cached backups; each entry's `path` is the
  file to pass to `osh db restore`, while `id`/`filename` remain the
  deprecated `cache:<filename>` restore reference
- `osh db remote list --json` — named backup sources
- `osh stop --list --json` (`osh env stop --list --json`) — what
  `osh stop` would tear down
- `osh init info [--json]` (`osh env info --json`) — the resolved
  environment (roots, runtime, Odoo version/edition, database, config
  paths, interpreter) in one call
- `osh init extra-addons list --json` — registered addon paths
- `osh update --check --json` — installed/latest versions, release URL,
  and `status` (`available`, `current`, `ahead`, `unknown`); the command
  exits 1 when the check itself fails
- `osh plug list --json` / `osh plug check --json` — installed plugin
  packages; `check` adds `status`, `upstream_commit`, and `error` per
  package and exits 1 if any remote check fails

`osh -C DIR` (repeatable, like `git -C`) runs any command as if invoked
from another directory — useful when the caller knows the project path
but is not inside it.

Recurring release notices (`osh update --auto-check on`) are strictly
interactive: only bare `osh odoo` and `osh exec` launches on a TTY check
for a newer stable release, at most once every five days, announced on
stderr. `--json`, `--silent`, `--no-input`/`OSH_NO_INPUT`, `--dry-run`,
`--help`, `--version`, and any forwarded command arguments skip the
check entirely — scripted output never gains notices or delays.

## Interactive prompts

Commands prompt for confirmations, missing-database choices and
runtime selection when a TTY is present. Non-interactive invocations
(pipes, `OSH_NO_INPUT`) either use documented defaults or exit 3 —
never block. Destructive operations still require an explicit opt-in
flag or confirmation; `--no-input` does not bypass them, it makes the
requirement fail fast instead.

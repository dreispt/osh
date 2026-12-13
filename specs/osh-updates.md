# Osh update checks and upgrades

**Status:** Implemented
**Date:** 2026-12-13
**Scope:** The Osh CLI installation and optional plugin checks, not Odoo,
PostgreSQL, or project sources
**Related:** `DEVELOP.md`, `docs/SCRIPTING.md`, `.github/workflows/release.yml`

## Context

Osh publishes stable releases on GitHub. The release workflow moves the
`latest` Git tag, which the documented pipx installation tracks. Users
currently have to discover releases themselves and run `pipx upgrade osh`.
`osh init --update-sources` already means something different: refresh the
Odoo sources used by a project.

## Proposed contract

- `osh update --check` is read-only. Report the installed version, the
  latest stable release, and the release notes URL. Add `--json` for
  scripts. Check successfully with exit 0 whether or not an update is
  available. On an unavailable or invalid release response, say why the
  check failed and exit 1. Report failures as `unknown`, never `current`.
- Use the public `dreispt/osh` GitHub latest-release endpoint with a short
  timeout. Do not send credentials or project information. Compare versions
  numerically using PEP 440 rules, not as text. Preserve the displayed
  checkout SHA but do not treat it as a newer release. Distinguish
  `available`, `current`, `ahead`, and `unknown`. An explicit check uses the
  network; unrelated commands, including `--version` and `--help`, stay
  offline.
- `osh update` checks first, then delegates to `pipx upgrade osh` only
  for the active pipx installation of the official GitHub `@latest`
  source. Verify both the environment and the recorded source before
  suggesting that command or running it. Do not infer ownership from
  having `pipx` on `PATH`. Never replace an editable checkout, a deliberately
  pinned install, or an installation managed by another tool.
- `osh update --dry-run` shows the decision and planned command without
  invoking an upgrade. A real upgrade requires confirmation, or `--yes`
  for automation. Respect the existing `--no-input` contract. Do not
  upgrade already-current or ahead installations. If the installer fails
  or the expected version is not installed afterwards, say so instead of
  reporting success. Do not explicitly upgrade injected plugins.
- If automatic upgrade is unsupported, leave the installation untouched
  and report the detected source when known. Give source-specific manual
  guidance rather than suggesting `pip install -U osh`; the documented
  distribution is installed from GitHub.
- JSON for `osh update --check` has `installed`, `latest`, `release_url`,
  `status`, and `error` fields. `--json` is check-only. Limit automatic
  upgrades initially to normal, unpinned, per-user pipx environments.
  Other pipx scopes and non-default installer arguments use manual
  upgrades. A checkout never qualifies for a self-upgrade.

## Optional recurring checks

- `osh update --auto-check on|off` sets a global user preference, off by
  default. In this first version, only interactive `osh odoo` and
  `osh exec` launches without forwarded arguments can trigger a check.
  Require TTY stdin, stdout, and stderr. Check only verified installs
  tracking the official GitHub `@latest` ref, not checkouts or pins.
- On the first eligible invocation, or five days (120 hours) after the
  last attempt, start a one-shot background refresh. The initial
  implementation uses POSIX file locking; on platforms without it the
  explicit check remains available. Do not install a scheduler, keep
  a daemon running, or check while Osh is idle.
- Start a bounded background refresh when the cache is due. Never wait
  for it on the command's critical path. Record the last attempt and the
  last successful result separately so an offline machine does not retry
  on every invocation or lose the last known release. Allow only one
  concurrent refresh per user. Explicit `osh update --check` still fetches
  immediately and resets the interval for users who opted in. It may
  update only their local check cache, not the installation or project.
  If a background refresh already holds the cache lock, it records the
  attempt; the manual check does not wait for it. Store cache data in
  `~/.cache/osh/update-check.json` and tolerate cache errors silently.
- On a later eligible invocation, show one short notice per newer stable
  release on stderr. Only notify users on the stable release channel.
  Never install an update from a recurring check. Keep help, version,
  completion, JSON, dry runs, quiet output, and non-interactive runs
  free of background checks and notices.
- For clock-based checks even when Osh is idle, document scheduling
  `osh update --check --json` with the user's own scheduler. Osh does not
  alter scheduler configuration.

## Plugin commands

- Built-in plugins ship with Osh. They follow the core release and do not
  need separate checks.
- Keep recurring checks and `osh update` core-only. Put plugin discovery
  behind a separate `osh plug` group. Bare `osh plug` shows an offline
  overview and points to `--help`, like `osh env`. Show how to install
  the Contrib bundle: `pipx inject osh git+https://github.com/dreispt/osh-contrib`
  for pipx users. For a regular virtualenv, tell users to run
  `python -m pip install` with the same URL in the environment that
  runs Osh. Link to the plugin installation guide for individual
  plugins and pinned versions. The overview never invokes an
  installer or contacts the network.
- `osh plug list` inventories installed packages and their plugin
  entries offline; the existing `osh --version` output remains supported.
- `osh plug check` explicitly checks known plugin sources. Both `list`
  and `check` offer `--json` and read installed distribution metadata
  without importing plugin implementations for the report. Report each
  distribution once: the `osh-contrib` bundle exposes several plugins
  from a single install.
- Start with the documented public `dreispt/osh-contrib` source. A Contrib
  tag names the Osh release it was tested against, not the plugin's
  package version. Distinguish a pinned install from one tracking a
  branch. For a tracked branch, use the installed VCS commit and the
  corresponding upstream ref, not the wheel version. If the commits
  differ but their ancestry is unknown, report that the ref differs,
  not that an upgrade is available. Never suggest switching a pin to
  another release automatically.
- Show installed versions for other distributions, but report their
  remote status as unchecked. Do not probe arbitrary plugin-declared
  URLs or guess the original package index. Plugin checks never install
  anything.
- Plugin JSON is an array of distributions with `package`, `version`,
  `plugins` (entry point names), and a sanitized `source` with only
  the recognized public Contrib repository, `ref`, `commit`, and
  `subdirectory` when applicable. `check` adds `status` (`unchecked`,
  `pinned`, `current`, `different`, or `unknown`), `upstream_commit`,
  and `error`. A remote failure on one package does not hide other
  results; the command exits 1 if any remote check fails. A Git SHA or
  verified tag is pinned; no requested ref means the current default
  branch. An explicit ref that is both a tag and branch is treated as
  pinned. Do not expose private source URLs in reports.

## Alternatives considered

- Do not run a network check on every CLI invocation. This adds latency
  and surprises scripts. Consider an opt-in, cached, terminal-only
  notification separately after the explicit check is useful.
- Do not make Osh rewrite its own environment or replace the package
  manager. Start with the documented pipx path and expand only with a
  reliable way to identify other installation methods.
- Prefer `osh plug check` over the earlier `osh update --check --plugins`
  proposal. Keep package checks and installer choices separate from
  checking or updating the Osh executable. Do not build a separate
  plugin installer or infer sources from short names. Defer plugin
  upgrade and removal commands.
- 2026-12-13: Considered a thin `pipx inject` wrapper with `gh:`
  shorthand, then named source/ref/subdirectory options. Do not add
  `osh plug install`: show copyable commands for the original installers
  instead of introducing new syntax or managing plugin installations.

## Tasks

- [x] Implement check-only mode and document its text, JSON, and exit
      codes. Test version ordering, checkout suffixes, and network and
      malformed-response failures without live GitHub.
- [x] Test pipx provenance detection with install metadata fixtures.
      Cover verified pipx ownership, pins, and missing pipx.
- [x] Add preview and confirmed upgrades. Test the exact command,
      no-input handling, and installer and version-verification errors
      without changing a real installation.
- [x] Document the new commands in the README, scripting guide, and
      bundled skill.
- [x] Implement opt-in recurring checks. Test opt-in behavior, the
      five-day limit, offline backoff, concurrent invocations, and clean
      scripting output before enabling notices.
- [x] Design and test the `osh plug` overview, offline inventory, and
      explicit checks with bundle, pinned, and branch-tracking metadata.

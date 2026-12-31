# `osh setup` — managing the osh installation

**Status:** Draft — on hold
**Date:** 2026-12-24
**Scope:** Command placement and naming for osh self-management: updates,
plugins, and the agent skill
**Related:** `specs/ux-surface-reorg.md` (the noun model this group belongs
to), `specs/osh-updates.md` (update and plugin check behavior, on
`feature/osh-updates`), `specs/cli-discovery.md` (overview rules)

## Context

- Self-management commands are arriving as flat top-level commands:
  - `osh skill` shipped in 2.x.
  - `feature/osh-updates` implements `osh update` and `osh plug`. The
    branch is not merged or released.
- The reorg spec assigns these to one noun: `osh setup` is the osh
  installation itself, while `osh env` is the project environment.
- Merging the branch as-is would ship two top-level commands that the
  reorg then deprecates. This spec holds that merge until placement is
  decided.
- This spec owns _where the commands live and what they are called_.
  What they do — release checks, pipx provenance, upgrade safety,
  recurring checks, plugin inventory — stays in `specs/osh-updates.md`.

## Spec

### The `osh setup` group

```
osh setup
├── update      check for or install an osh release
├── plugins     inventory and check installed plugins
└── skill       print or install the bundled agent skill
```

- Bare `osh setup` prints a static overview, following the cli-discovery
  rules: exit 0, no prompts, no writes, no network.
- The overview first redirects project setup: "Setting up a project? Use
  `osh env init`." Newcomers will type `osh setup` expecting project
  setup.
- Nothing under `osh setup` is project-scoped. Every subcommand works
  outside a project.

### `osh setup update`

- Same options and behavior as the branch's `osh update`: `--check`,
  `--json`, `--dry-run`, `--yes`, `--auto-check on|off`.
- Only the path changes. The behavior contract stays in
  `specs/osh-updates.md`.
- Every message that names the command uses the new path: recurring
  update notices, manual-upgrade guidance, and `--help` text.

### `osh setup plugins`

- Replaces the branch's `osh plug`. Same subcommands: `list` and `check`,
  both with `--json`.
- Bare `osh setup plugins` keeps the branch's offline overview with the
  Contrib install commands.
- `plugins` over `plug`: a full word matches the other command names
  (`apps`, `config`) and needs no explanation.

### `osh setup skill`

- Replaces top-level `osh skill`. Same behavior: print the skill,
  `--path`, and `install <agent>`.

### Compatibility

- `osh skill` shipped, so it stays as a deprecated alias with a warning,
  on the reorg's deprecation timetable.
- `osh update` and `osh plug` never shipped. Rename them on the branch
  before it merges, and ship no aliases.
- The bundled agent skill teaches `osh skill` today. It switches to
  `osh setup skill` in the same release, and the alias keeps old copies
  of the skill working.

## Alternatives considered

- Merge `feature/osh-updates` as-is, then deprecate `osh update` and
  `osh plug`: rejected — it ships commands just to deprecate them.
- Keep `osh update` top-level as a shortcut next to `osh setup update`:
  rejected for now — two spellings of one command is the duplication the
  reorg removes.
- `osh self` instead of `osh setup`: considered on 2026-12-20, kept
  `setup`. Prior art for `self` exists (`uv self update`,
  `poetry self`, `rustup self update`), but `setup` was chosen to name
  the installation. The newcomer collision is mitigated by the overview
  redirect.
- `osh plug` as the plugin noun: rejected for `plugins`, see above.

## Open questions

- When to resume: before the reorg's other pieces, or as part of one
  reorg release?
- Does `osh setup update` stay core-only, as the updates spec says, or
  does it later grow plugin upgrades? The updates spec defers plugin
  upgrades; this spec keeps that.

## Tasks

- [ ] Resume: confirm the group and names against the reorg spec.
- [ ] On `feature/osh-updates`, move `osh update` and `osh plug` under
      `osh setup` and rename `plug` to `plugins`. Update the notice text,
      help, README, scripting guide, and bundled skill there.
- [ ] Amend `specs/osh-updates.md` on the branch: command paths change,
      behavior does not. Add a dated note that cites this spec.
- [ ] Move `osh skill` under `osh setup` and keep `osh skill` as a
      deprecated alias.
- [ ] Add the `osh setup` overview, with the project-setup redirect.
- [ ] Test the overview contract (exit 0, offline, no writes), the
      alias warning, and that the old `osh update`/`osh plug` names do
      not exist.

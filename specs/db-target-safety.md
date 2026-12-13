# Database target safety

**Status:** Implemented (not yet shipped)
**Date:** 2026-12-13

## Contract

- A preview must not ask permission to overwrite, change the database or filestore, or start stopped runtime services. Show the resolved backup and target. Report an unavailable target probe as unknown, not absent.
- A maintenance connection determines whether a PostgreSQL database exists, separately from whether the current role can connect to that database. Unknown is `null` in informational JSON. Copy, drop, and restore fail closed on unknown, even with `--force`. A copy approved only as a new database must not drop a target that appears later.
- `cache:<filename>` selects a specific entry in the project's backup cache. Reordering, limiting, or adding entries never changes a reference. Reject old numeric references with instructions to list backups again instead of silently choosing a backup. A relative file path with a directory component is an explicit path, not a cache basename.
- Preserve simple generated project/branch names. Lossy or overlong names get a deterministic hash suffix and fit PostgreSQL's 63-byte limit. Reserve the generated suffix delimiter to avoid collisions with literal branches. Keep explicit mappings unchanged. Document how to reattach an existing database rather than guessing its owner or automatically renaming it.
- Restore preflights the file/format and requires `dump.sql` in a ZIP. Imports stop on SQL errors and report decompression failures. Restore and neutralize into a staging database and separate filestore when replacing an existing database. Only promote after both steps succeed. Rename the original database and filestore to a reported recovery name rather than deleting them. Refuse promotion if PostgreSQL cannot rename either database; preserve recovery assets and give actionable names if promotion is interrupted or cannot be rolled back.
- Existing-target restore still requires explicit confirmation or `--force`. The confirmation names both the file and target. An explicitly new restore is not permitted to replace a concurrent database.
- For a known filestore location, serialize replacement cutovers for the same target in the runtime's data directory. A concurrent cutover fails before moving files or renaming databases. Hold the lock through rename and rollback. Leave the lock in place after an interruption, uncertain outcome, or incomplete rollback; report its path so the operator can inspect recovery before clearing it.
- Refuse a cutover before moving files if a sibling filestore symlink directly names the target, even if dangling. This also protects copies linked through that sibling. Stop Odoo and avoid concurrent copy, drop, or external changes to the target during promotion.
- List file paths even when a file has no valid compatibility selector. In JSON, `id` is the filename only if `cache:<filename>` can select it; otherwise it is `null`. Explicit restore paths and deprecated selector warnings remain supported.

## Decisions

- Keep the existing command groups. Make the onboarding example name a runtime and point users to `osh init info` and `osh db show`.
- Do not reuse legacy positional backup IDs or silently map a lossy branch to its legacy database. Both can select the wrong data.
- Do not automatically delete failed staging assets or the original after promotion. They are useful for diagnosis and recovery. Explicit cleanup is a separate user action.
- 2026-12-13: A slash in a simple branch name encodes as `--`: `fix/portal-count` becomes `myproject-fix--portal-count`. This supersedes hashing all slash branches. Literal `--`, slash/hyphen combinations that would produce adjacent separators, other lossy names, and overlong names still use `_osh_<hash>`. Explicit database arguments preserve `--`, so generated names round-trip through `osh db set`, `copy`, and `drop`.
- 2026-12-13: Generated test database names end in `_oshtest`, including hashed names. This replaces `-test` and leaves existing databases with that old suffix alone. Ordinary branches retain `-test` names but are hashed if a readable name would end in `_oshtest`. A generated name alone does not prove ownership of an existing database: `osh test --dropdb` requires an explicit `--db NAME` before dropping an existing target, and refuses to drop anything when the catalog status is unknown. For a confirmed absent target, install fresh without calling `dropdb`. Preview never drops a database.
- File-first migration, phase one: document `osh db backup SOURCE` as producing a file and `osh db restore PATH` as consuming it. Keep the default output directory, backup files, `db backups`, JSON schema, and all existing restore selector precedence unchanged for this phase. On successful resolution by no argument, `cache:<filename>`, a remote/URL, or a cache-only basename lookup, warn on stderr (including dry runs) and show a shell-quoted `osh db restore PATH` using the selected file. Explicit paths do not warn. `db backups` shows file paths for copying into commands. Named remotes remain supported for `db backup`. Removing selectors is a later release decision, not part of this phase.
- Backup publication: fetch to a private temporary location on the destination filesystem. Publish the completed backup without replacing an existing file, including when format detection changes the final extension or another writer creates the destination. An occupied path is an error; choose another path. Failed fetches remove only temporary files. Dry runs do not create directories or write metadata.
- Restore implementation: run one restore-and-neutralize sequence in preview, fresh, and staged flows. Pass the preflight format through the CLI and retain validation for direct calls. Use one PostgreSQL SQL-import path for plain SQL, gzip, and ZIP. Preserve confirmation, promotion, recovery, and legacy selector behavior.

## Tasks

- [x] Cover the user-visible regressions with isolated fixture tests.
- [x] Implement target probing, stable selectors, and generated-name disambiguation.
- [x] Stage replacement restores and document cutover and recovery behavior.

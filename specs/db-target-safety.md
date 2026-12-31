# Database target safety

**Status:** Implemented (not yet shipped)
**Date:** 2026-12-13

## Contract

- A preview must not ask permission to overwrite, change the database or filestore, or start stopped runtime services. Show the resolved backup and target. Report an unavailable target probe as unknown, not absent.
- A maintenance connection determines whether a PostgreSQL database exists, separately from whether the current role can connect to that database. Unknown is `null` in informational JSON. Copy, drop, and restore fail closed on unknown, even with `--force`. A copy approved only as a new database must not drop a target that appears later.
- `osh db show` reports the resolved database's filestore path as seen by the runtime, independently of PostgreSQL availability. Its in-project JSON adds `filestore` with `path`, `type`, and `target`. The type is `directory`, `symlink` (even when dangling), `missing`, `other`, or `null` when the probe cannot answer. The target is the link's stored value, not a host-resolved path, or `null` when unavailable or not a symlink. A stopped runtime is not started to inspect its filestore. Outside a project the output is unchanged.
- In a project, `osh db show` displays `Linked filestores for '<db>': ...` when sibling filestore symlinks directly name its filestore, including links to a missing target. Detection matches restore's runtime-local link check. JSON exposes sorted sibling entry names in `filestore.linked_by`: an empty list if none, or `null` if the runtime cannot answer. The existing outgoing symlink `target` remains separate. Outside a project the output is unchanged.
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

## Shared Filestore Restore

**Date:** 2026-12-16

This supersedes the unconditional refusal for shared filestores. Sharing is a
supported way to save disk space.

- Without `--allow-linked-filestore`, an existing target with incoming links
  fails before confirmation or import. `--force` does not override this check.
- Check again under the cutover lock before moving any files.
- With `--allow-linked-filestore`, warn with the incoming link names and leave
  the links unchanged. They will resolve to the replacement after cutover;
  attachments absent from the backup may no longer be available to linked
  databases. Stop Odoo for the linked databases as well as the target.
- If incoming links exist, only allow the cutover when staging has a real
  filestore directory. Do not turn working links into permanently dangling
  links for a database-only dump. Inspection failures are not overridable.
- Normal replacement confirmation, dry-run behavior, and recovery are unchanged.

- [x] Cover default refusal, explicit opt-in, missing replacement, and a link
      created after preflight.
- [x] Implement the opt-in and document its trade-off.

### Interactive Approval (2026-12-16)

This supersedes the unconditional early refusal without the flag.

- On a terminal with input enabled, ask once before importing. The confirmation
  names the backup, target and detected links, and warns that missing attachments
  may become unavailable. Answering no aborts before staging. `--force` does not
  bypass this approval.
- With no terminal or input disabled, require `--allow-linked-filestore` as
  before. Dry runs never ask.
- Interactive approval covers only the links shown. If an unapproved link is
  detected at cutover, refuse without prompting under the lock. The explicit
  flag applies to all links. The replacement directory is still required.

- [x] Cover interactive approval, refusal, disabled input, and a new link after approval.

### Database-only Refresh (2026-12-28)

For `.dump`, `.sql`, and `.sql.gz` replacements, this supersedes filestore
rotation and the requirement for a replacement directory. ZIP restore
safety rules stay unchanged.

- Warn before import: the incoming database will use the existing filestore
  as-is, so some attachment references may not resolve. Existing filestore
  links stay intact, and the recovery database gets no separate filestore.
- Use the normal default-no database replacement confirmation. `--force`
  authorizes non-interactive replacement but does not suppress the warning.
  Declining leaves the database untouched and creates no staging database.
- Dry runs describe the same behavior without asking or importing.
- Keep the existing cutover lock and transactional database rename. Do not
  move either filestore path or require `--allow-linked-filestore`, even if
  another database links to the target.

### Restore Staging Cleanup (2026-12-16)

**Status:** Implemented (not yet shipped)

This supersedes the decision to keep all failed staging assets. The
previous live database is still preserved as recovery.

- If a replacement restore fails or is interrupted during import or
  neutralization, remove only the staging database created by that invocation
  and its matching filestore. A failed database create does not authorize
  removal. Refuse to start staging if its filestore path already exists.
- `osh db restore --keep-staging` preserves failed staging for diagnosis.
  Cleanup failure reports the staging name without hiding the original error.
  Never remove the filestore if the database could not be dropped.
- Once promotion starts, do not automatically delete staging on error.
  Report the staging, target, and recovery names so the operator can inspect
  the database and filestore before retrying. A hard kill cannot run cleanup.
- `osh db restore-cleanup` previews database and filestore candidates matching
  the exact generated `osh-restore-<32 lowercase hex characters>` format on
  the configured server and in the runtime data directory. Matches are
  candidates, not proof that a restore is abandoned.
- `osh db restore-cleanup NAME` requires an interactive, default-no
  confirmation for that exact name after the operator verifies no restore
  is running. There is no bulk or non-interactive deletion. Reject recovery
  names, the current target, incoming filestore links, and a present cutover
  lock. Do not force-disconnect any clients or start a stopped runtime just
  to preview candidates.

- [x] Cover the replacement failure, interrupt, keep, and promotion cases.
- [x] Cover preview and single-candidate confirmation and refusal.
- [x] Implement and document the restore cleanup contract.

### Review Follow-up (2026-12-16)

- Refuse a ZIP restore before creating the target database if PostgreSQL
  reports it absent but other filestores link to its path. The direct
  restore path has no recovery cutover, so neither `--force` nor
  `--allow-linked-filestore` can authorize replacing those files.
- An incoming link can name the same filestore with a trailing `/.`.
  Report it in `db show` and apply the same restore and cleanup guards.
- An inaccessible parent directory is not evidence that a cutover lock,
  filestore, or incoming links are absent. Refuse destructive operations
  when the runtime cannot inspect the relevant paths.

### Attributable Staging Artifacts (2026-12-16)

Staging and recovery names are bare UUIDs today. On a shared PostgreSQL
server `osh db restore-cleanup` cannot say which project a candidate
belongs to.

- Generated staging and recovery names embed the project slug:
  `osh-restore-<slug>-<hex>` and `osh-recovery-<slug>-<hex>`. The slug is
  the project database prefix without its trailing dash, truncated to 17
  characters so names always fit the 63-byte limit with the full 32 hex
  characters. Outside a project there is no slug: the legacy bare
  `osh-<kind>-<hex>` format is kept.
- `osh db restore-cleanup` accepts both formats. A bare-hex name is a
  candidate only with exactly 32 lowercase hex characters (legacy).
  A slugged name is a candidate when it ends in exactly 32 lowercase hex
  characters after the slug.
- When staging is created, set a database comment recording the target
  database, the project path, and the creation time. Use `COMMENT ON
DATABASE`; failure to comment does not fail the restore.
- The cleanup preview shows each database candidate's comment when one is
  present. A missing or unreadable comment never fails the preview.
- Recovery databases are renamed, not created; their attribution is the
  project slug in the name. No comment is set for them.

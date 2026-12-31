# osh_backup — database backup fetch & restore

Provides the `osh db` commands: `backup`, `restore`, `backups`,
`restore-cleanup` and `remote`.

All database work is runtime-agnostic: `pg_dump`/`pg_restore`/`psql` run
through the active runtime's execution context (the same one `osh exec`
uses), so `docker` projects dump and restore inside the Compose stack and
`local`/`venv` projects use host tools. Backup contents and `.zip`
filestores are streamed through the runtime's stdin/stdout (`tar` archives
for filestores), so no host file path needs to be reachable inside the
runtime environment — this also works when the project root is not mounted
in the container at all.

## `osh db backup <source> [<output>]`

Saves a backup file and prints its path. In a project, the default
destination is `.osh/backups/`. The download is staged to a temporary
file and published without replacing — an existing destination is an
error, so choose another name; failed downloads leave nothing behind,
and `--dry-run` creates no directories or metadata. Supported sources:

- `db://<name>` — dump a live database reachable from the active runtime.
- `http(s)://...` — download a dump archive (e.g. a nightly export URL).
- `odoosh://...` — download from an Odoo.sh project.
- `ssh://...` — fetch over SSH.
- A remote name (see below) resolves to the source configured for it.

## `osh db restore <path>`

Restores a backup file into the project database — pass the path `osh db
backup` printed or the Path column of `osh db backups`. Legacy cache
selectors still work but print a deprecation warning with the selected
path. These include no argument, `cache:<filename>`, a cached basename,
a remote name, and a backup source URL. Detects the dump format
(custom/tar/plain SQL/directory), restores with `pg_restore` or `psql`
accordingly, then runs the Odoo restore pipeline: installs a neutralized
database (`neutralize`), so filestore-less or production dumps are safe to
use locally.

Replacing an existing database is staged, never in-place: the backup is
restored and neutralized into an `osh-restore-*` database, then promoted —
the live database is renamed to a reported `osh-recovery-*` name inside
the same transaction (kept, never dropped). For `.zip` backups the
filestore directories rotate with the rename; `.dump`, `.sql` and
`.sql.gz` backups carry no filestore, so the existing filestore and its
links stay in place and the recovery database gets no separate store —
osh warns before confirmation that attachment references may not match.
Stop Odoo connections to the target before promoting.

If the restore into staging fails or is interrupted before promotion, osh
tries to remove the staging database and filestore that run created —
`--keep-staging` preserves them for inspection instead, and a failed
cleanup reports the staging name without hiding the original error. Once
promotion starts nothing is deleted automatically: an uncertain outcome
keeps every artifact and reports the target, staging, and recovery names.
Staging left behind by `--keep-staging` or a hard kill is removed
interactively with `osh db restore-cleanup` (below).

Osh locks the cutover in the runtime's data directory. For `.zip`
backups, if other filestores link to the target, interactive restores
ask for approval before importing; non-interactive restores require
`--allow-linked-filestore`. `--force` does not bypass this approval.
ZIP cutover requires a replacement filestore. The links stay in place
and use the restored files, so attachments not in the backup may become
unavailable. Stop Odoo for the target and linked databases, and do not
copy, drop, or modify the target concurrently. If the target database is
absent but other filestores still link to it, a ZIP restore to that name
is refused even with `--allow-linked-filestore`.

If a cutover is interrupted or its outcome is uncertain, inspect the
reported databases and filestores before removing the reported lock
directory.

Afterwards every resolved `*.sql` script runs in sorted order, so a project
can extend neutralization without patching osh. Scripts are merged from
three layers — bundled defaults, `~/.config/osh/neutralize/` (central, all
projects), then `.osh/neutralize/` (this project) — with a same-named file
in a later layer overriding; nothing is copied, so centrally maintained
script fixes reach every project immediately. `900_clear_assets.sql` drops
the generated asset bundles the dump carries, whose filestore files are
missing locally, so Odoo rebuilds the CSS/JS on the next page load. To
override a bundled default, place a same-named script in either directory.

## `osh db restore-cleanup [NAME]`

Manages abandoned `osh-restore-*` staging left behind by `--keep-staging`
or an interrupted restore. Staging created inside a project is named
`osh-restore-<project>-<id>` so the owning project is visible in any
database listing, and its database comment records the restore target,
the project path, and the creation time. With no NAME it previews
candidates — databases and filestore directories matching either the
project-slugged or the legacy bare-id staging format on the configured
server and in the runtime data directory, with their comments — read-only,
without starting a stopped runtime. A match is a candidate, not proof the
restore is abandoned.

`osh db restore-cleanup NAME` interactively confirms (default no) removal
of that exact staging database and its matching filestore. Before
removing a candidate, stop any running restores and check that none is
active, and reconcile an interrupted cutover — including its reported
lock directory — first. Recovery names, the current branch database,
incoming filestore links, and a present cutover lock are refused; there
is no bulk or non-interactive deletion.

## `osh db backups`

Lists the backups in the project cache, newest first. `--limit N` caps the
number of entries shown (default 20) and `--reverse` lists oldest first. The
Path column shows the file to pass to `osh db restore`; the filename remains
the deprecated `cache:<filename>` selector and never changes when the
listing is reordered or new backups arrive. Entries a `cache:<filename>`
reference cannot select — numeric names or links escaping the cache — are
path-only: `--json` reports their `id` as `null`. Legacy numeric
`cache:<n>` references are rejected with instructions to list the backups
again.

## `osh db remote`

- `osh db remote add <name> <source>` — store a named source in the
  project's `.osh/config.toml` under the `[remote]` section
  (`<name> = <source>`), next to the `[db]` database mapping.
- `osh db remote list` — list configured remotes.

Once a remote exists, `osh db backup <name>` fetches from it; `osh db
restore <name>` still resolves the newest cached entry fetched from that
remote as a deprecated selector — it prints a warning, so prefer the
backup path.

## Extending sources

Third-party plugins register additional source schemes by subclassing
`osh.backup_sources.BackupSource` — any subclass defined at a plugin
module's top level is discovered automatically. See `docs/PLUGINS.md` for the
source contract.

## Extending restore

`osh db restore` is a regular handler (`db.restore`), so plugins extend
it by subclassing — override `post_restore()` and call `super()` to act
on the freshly restored database, e.g. to record module fingerprints.
The handler state carries `self.ctx`, `self.base` and `self.db_name`:

```python
from osh.handlers import resolve


class MyRestoreStep(resolve("db.restore")):
    def post_restore(self):
        super().post_restore()
        # act on self.db_name
```

`post_restore` is skipped under `--dry-run` (no database exists to
touch), and a failing extension is reported as a warning without failing
the restore — run `osh --verbose backup restore` for its traceback.

# Shared backup helpers

**Status:** Implemented, not yet shipped

## Contract

- `osh.db.dump_database(ctx, base, db_name, output, *, dump_format="plain")`
  writes a plain or custom-format dump to a caller-owned path. It uses
  the active project runtime, or the host with libpq settings when
  `base` is `None`. It omits ownership and raises a Click error if
  `pg_dump` is missing or exits unsuccessfully.
- `osh.backup_archive.write_odoo_zip(output, dump_sql, *, manifest=None,
filestore=None)` writes plain SQL as `dump.sql`, an optional manifest
  object as `manifest.json`, and optional attachment files under
  `filestore/`. Callers create the staging path and decide whether and
  how to publish it. The helper does not validate, restore, or convert SQL.
- Main Osh backup sources use the shared helpers. Preserve source-specific
  behavior: a missing local filestore still warns, and an Odoo.sh backup
  does not synthesize a manifest.

## Adoption

- `osh-contrib` keeps its compatibility implementation until its minimum
  supported Osh release provides both public imports.

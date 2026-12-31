# Getting started with osh

**This is a walkthrough of a full day with osh: install it, initialise a
project, run Odoo, pull in real data, do the daily work, and stop
everything at the end.** Along the way you'll see the two things that
make it click — your database follows your git branch, and every command
runs in the right environment without you managing it. For the reference
details, each section links out to the topic guides.

## Install

`osh` needs Python ≥ 3.10 and `git` (plus Docker for the `docker`
runtime, and `psql`/`createdb` for database commands). Install it with
[pipx](https://pipx.pypa.io/) — `@latest` gets the most recent release:

```bash
pipx install git+https://github.com/dreispt/osh@latest
```

`osh` is not on PyPI (`osh` there is an unrelated package), so it installs
from the repo. The community plugin bundle installs the same way, into
the `osh` environment:

```bash
pipx inject osh git+https://github.com/dreispt/osh-contrib
```

To pick up a new release, upgrade the app and the injected plugins
together — each is re-fetched from the git spec it was installed with:

```bash
pipx upgrade osh --include-injected
```

Tracking unreleased commits (a bare `pipx install` without `@latest`)
needs a forced reinstall instead — pip skips a git spec whose version
hasn't changed, and `--force` keeps the injected packages:

```bash
pipx install --force git+https://github.com/dreispt/osh
pipx inject osh --force git+https://github.com/dreispt/osh-contrib
```

## Initialise a project

Go to your project directory and run init with the Odoo version and a
runtime — `venv` here; use `docker` for the containerized stack:

```bash
cd my-odoo-project
osh init venv 19.0
```

Init shows you a plan before it writes anything: it creates `.osh/`,
detects or asks the Odoo version and edition, asks which _runtime_ to use
(a menu, remembered for future projects), and sets that runtime up. Then
`osh odoo` just works:

```bash
osh init info       # what did osh resolve for this project?
osh db show         # which database does this branch map to?
osh odoo
```

The full story — options, editions, the host runtime, and
`osh env add`/`remove`/`list` — is in [INIT.md](INIT.md), with a guide per
runtime: [venv](VENV.md), [docker](DOCKER.md), [doodba](DOODBA.md).

## Your database follows your branch

The first time `osh odoo` runs you'll notice you never named a database.
`osh` derives one from the project directory and current git branch —
`my-odoo-project-feature-x` — and injects it as both the `-d` argument
and the `--db-filter`. If the database doesn't exist yet, you're asked
what to do: reuse the last one, create a new one, copy the last one —
with its filestore linked for speed or fully copied for isolation — or
pick any other database the project owns.

Switch branches and the database name follows: `main` never touches
`feature-x`'s data, and `feature-x` never boots against `main`'s stale
schema. When a branch needs a specific database — a shared staging copy,
say — pin it:

```bash
osh db set myproject-staging --branch staging
osh db show            # what does this branch resolve to?
osh db unset --branch staging
```

Behind the scenes the mapping lives in `.osh/config.toml`: exact branch
names win over glob patterns (`feature/*`), then a `default` key, then
the generated `<project>-<branch>` name, with `/` encoded as `--`:
`feature/foo` becomes `<project>-feature--foo` while `feature-foo`
stays `<project>-feature-foo`. Ambiguous names (such as a literal
`feature--foo`), names ending in `_oshtest`, and names that would exceed
PostgreSQL's 63-byte limit get a deterministic `_osh_<hash>` suffix.
Use `osh db show` to see the resolved name. To keep using a database
from an older naming scheme, verify it belongs to the branch, then
pin it with `osh db set <name> --branch <branch>`. Osh does not
automatically rename or reattach existing databases.
`osh db list` shows the databases that exist for the project — and
filestore leftovers that `osh db drop` removes. The project root doesn't even need to be a git
repo: without one, osh reads the branch the repositories below it share
(and falls back to `default` when they disagree).

Git worktrees plug straight into this: run any `osh` command from a
linked worktree and it reuses the repository's `.osh` environment —
venv, Odoo sources, branch mappings — while the worktree's own branch
names the database (`<project>-<worktree-branch>`). A submodule left
uninitialized in the worktree still contributes its addons from the
source checkout, so the worktree runs complete out of the box.

## Pull in real data

A fresh empty database is rarely what you want. `osh db backup` and
`osh db restore` move database copies between machines in two steps —
fetch, then restore:

```bash
osh db backup 'https://myserver.odoo.com?db=prod&format=zip' ./prod.zip
osh db restore ./prod.zip --dry-run   # preview the restore
osh db restore ./prod.zip             # apply it to this branch's db
```

`osh db backup` fetches from anywhere — odoo.sh, a live server, an Odoo
database manager URL, a file — into the cache and prints the path it
saved (pass an explicit output path to choose the location);
`osh db restore` takes that file, detects the format, and shows a
progress bar. `osh db backups` lists the cache with each entry's path —
pass it straight to `osh db restore`. The legacy selectors still work —
no argument (the newest cached backup), `cache:<filename>`, a remote
name, or a source URL — but print a deprecation warning naming the
file-first command; existing cache files are left untouched. Restoring
into an existing database asks for confirmation first — naming both
the backup and the target — and `--force` is the explicit
non-interactive replacement; `--dry-run` previews without asking or
writing anything.

A replacement never destroys the live database in place: the backup is
restored into a staging database, then promoted — the old database is
renamed to a reported `osh-recovery-*` name (kept, never dropped) inside
the same transaction that installs the staging database under the target
name. `.zip` backups rotate the filestore directories with the rename;
`.dump`, `.sql` and `.sql.gz` backups carry no filestore, so the
existing filestore and links to it stay in place and the recovery
database gets no separate store. Stop Odoo and other connections to the
target before restoring over it; an open session blocks the rename. If a promotion is
interrupted, the staging and recovery names are logged — look for
`osh-restore-*`/`osh-recovery-*` databases and matching filestore
directories before retrying. If the restore into staging fails before
promotion, osh tries to remove the staging database and filestore it
created; `--keep-staging` preserves them for inspection, and
`osh db restore-cleanup NAME` removes abandoned staging after an
interactive confirmation. Staging databases carry the project slug in
their name and a comment recording the restore target and origin, so
the plain `osh db restore-cleanup` preview can attribute candidates on
a shared PostgreSQL server.

If other databases link to the target filestore of a `.zip` restore, an
interactive restore asks for approval before importing. Non-interactive
restores need `--allow-linked-filestore`. The links stay in place and
use the restored attachment files. The backup must supply a replacement
filestore; attachments missing from it may no longer be available to
linked databases. Stop Odoo for the linked databases as well as the
target before cutover. `--force` does not bypass this approval.

For a database-only restore, osh warns that attachment references may
not match and asks for the usual database replacement confirmation.
There is no separate approval for linked filestores.

If the target database is absent but other filestores still link to it,
restore the ZIP to a different database or make the linked copies
independent first.

Give a frequent source a short name and skip the URL:

```bash
osh db remote add prod https://myserver.odoo.com/web/database/manager
osh db backup prod ./prod.zip
osh db restore ./prod.zip
```

## Do the daily work

`osh odoo` mirrors `odoo-bin` — anything you'd pass to it works:

```bash
osh odoo -u mymodule              # update a module
osh odoo shell                    # the Odoo shell
osh odoo scaffold my_module .
```

Two defaults worth knowing: dev mode (`--dev=all`) is injected unless you
pass `--dev` yourself or say `--no-dev` — change the default with
`osh config odoo dev off` — and databases created on a dev-mode run get
demo data (`--without-demo` opts out). An explicit `-c`/`--config` or
`--db-filter` overrides what osh injects, same as calling `odoo-bin`
directly.

When you need the environment without Odoo itself, `osh exec` drops you
in it — and `osh db exec` drops you where the database runs, with the
`PG*` variables pointed at the current branch's database:

```bash
osh exec                          # shell in the project environment
osh db exec psql                  # psql against the branch database
osh db exec pg_dump -Fc myproject-main > backup.dump
```

`osh test` runs Odoo tests for the project's modules, chaining install
and test runs. `osh db copy from_db to_db` clones a database when you
want to experiment on a copy — `--to-current` targets the current
branch's database and `--from-current` snapshots it, so neither side
needs its generated name typed out. An existing target is only replaced
with `--force` (or after confirmation) — never silently. The copy's
filestore is linked onto the source's by default so attachments resolve
right away (`--filestore copy` for an independent copy,
`--filestore none` to leave it alone).

## Where the addons come from

`osh` scans the project for directories containing `__manifest__.py` and
puts their parents on the generated `addons_path` — nested duplicates are
skipped. Repositories outside the project's scope (an OCA checkout, a
customer repo) are registered once with
[`osh env add`](INIT.md#osh-env-add--remove--list) and appended.

The generated Odoo config lives at `.osh/odoo.conf` — hackable, and
regenerated; an `.odoorc` at the project root seeds it during init.

## Stop everything

Runtimes leave things running on purpose — Compose stacks stay up so
back-to-back commands are fast, and an Odoo process can outlive its
terminal. `osh stop` tears them down:

```bash
osh stop                 # this project's resources
osh stop --list          # show what would stop — and who holds port 8069
osh stop <name>          # another project's leftover stack
osh stop --all           # everything osh manages on this machine
osh stop --volumes       # including the project volumes (docker/doodba)
```

## Leave no trace

Everything osh creates lives under `.osh/` — project settings, generated
config, source checkouts, backup cache, runtime files. To uninstall from
a project:

```bash
rm -rf .osh
```

Your code, `.venv/`, and existing Odoo checkouts are untouched.

## Where to next

- [INIT.md](INIT.md) — `osh init` options, editions, `osh env add`/`remove`/`list`, the
  `host` runtime
- [VENV.md](VENV.md) · [DOCKER.md](DOCKER.md) · [DOODBA.md](DOODBA.md) —
  the runtime guides
- [odoo-sh-backup-howto.md](odoo-sh-backup-howto.md) — pulling backups
  from odoo.sh
- `osh <command> --help` — every command's full option list

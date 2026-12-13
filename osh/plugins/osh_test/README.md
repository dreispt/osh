# osh_test — `osh test`

Provides the `osh test` command: run Odoo module tests through the active
runtime.

## How it works

`osh test` is a thin wrapper around `osh odoo` that chains two invocations:

1. Install/update the requested modules **without** `--test-enable`
   (`-i`/`-u` as appropriate).
2. Run a second Odoo pass **with** `--test-enable` so tests execute on the
   already-installed modules.

This two-phase split avoids Odoo's known pitfall of running tests on
modules that failed to install in the same pass.

## Usage

```bash
osh test my_module            # test one module
osh test mod_a mod_b          # several modules
osh test --all                # all project modules
osh test --db my_test_db --dropdb my_module  # recreate this test database
osh test --current-db         # test on the branch database instead
osh test --tags /mod:Cls.m    # Odoo test tags
osh test --http               # keep the HTTP server running during tests
```

By default tests target a separate database named `<project>-<branch>_oshtest`.
`--dropdb` recreates the test database first — a generated name alone
is not proof of ownership, so dropping an _existing_ target requires an
explicit `--db NAME`; a confirmed-absent target installs fresh without
any drop, and an undeterminable one fails closed.
`--no-stop-after-init` keeps the server running after the test pass.

`osh test` runs on the project's active runtime (`osh init <name>`
selects it). `--compose-file` is forwarded, and `--dry-run` prints the
exact Odoo commands that would run.

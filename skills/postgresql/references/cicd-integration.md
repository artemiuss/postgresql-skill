# Database Changes in CI/CD

How to test and ship schema changes automatically. Writing the migrations
themselves: [migrations.md](migrations.md) (tracking table, checksums,
repeatable files) and [schema-change-safety.md](schema-change-safety.md)
(lock-safe DDL). Database tests: [testing-patterns.md](testing-patterns.md).

## Pipeline Rules

1. **Every migration runs against a real PostgreSQL in CI**, on each major
   version you support in production, from an empty database up to the
   latest version. Parsing or linting alone misses most errors.
2. **psql must stop on the first error**: `psql -v ON_ERROR_STOP=1`.
   Without it psql reports the error, carries on, and exits with status 0,
   so a broken migration passes the pipeline.
3. **One file, one transaction**: run versioned migrations with
   `--single-transaction` (or `BEGIN`/`COMMIT` inside them) so a failure
   leaves nothing half-applied. Statements that refuse transaction blocks
   (`CREATE INDEX CONCURRENTLY`, `REINDEX CONCURRENTLY`, `VACUUM`) go into
   files of their own that the runner executes without a wrapping
   transaction.
4. **Applied migrations are immutable**: the runner compares checksums and
   fails if a file that already ran has changed.
5. **Deploys are serialized** with an advisory lock held by the session that
   runs the migrations.
6. **Timeouts per statement kind, set in the migration file**: a short
   `SET LOCAL lock_timeout` (a few seconds, with retries by the runner) before
   DDL that takes `ACCESS EXCLUSIVE`; no `lock_timeout` and no
   `statement_timeout` for `CREATE INDEX CONCURRENTLY`, `VALIDATE CONSTRAINT`
   and batched backfills, which legitimately wait and run long. A blanket
   timeout for the whole deploy gets one of the two wrong.
7. **Roll forward**: fix a bad migration with a new one. Down scripts are
   rarely tested and cannot restore dropped data.
8. **Run the same artifact everywhere**: CI, staging and production apply
   the same files with the same runner; only connection settings differ.

## CI Job

A GitHub Actions job that builds the schema from scratch on two major
versions, runs pgTAP tests, and lints the new files. The runner script
`db/apply.sh` is shown in the next section.

```yaml
name: db
on:
  pull_request:
    paths: ['db/**']
jobs:
  migrate-and-test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        pg: [15, 18]
    services:
      pg:
        image: postgres:${{ matrix.pg }}
        env: { POSTGRES_PASSWORD: ci }
        ports: ['5432:5432']
        options: --health-cmd=pg_isready --health-interval=5s --health-retries=20
    env: { PGHOST: localhost, PGUSER: postgres, PGPASSWORD: ci, PGDATABASE: postgres }
    steps:
      - uses: actions/checkout@v7
      - name: Client tools and pg_prove on the runner
        run: |
          sudo apt-get update
          sudo apt-get install -y --no-install-recommends postgresql-client libtap-parser-sourcehandler-pgtap-perl
      - name: pgTAP inside the service container (the stock image lacks it)
        run: |
          docker exec ${{ job.services.pg.id }} bash -c \
            "apt-get update -qq && apt-get install -y -qq postgresql-${{ matrix.pg }}-pgtap"
      - run: db/apply.sh                     # empty database -> latest schema
      - run: db/apply.sh                     # second run must be a no-op
      - run: psql -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION IF NOT EXISTS pgtap'
      - run: pg_prove --recurse db/tests/
```

The official `postgres` images include the PGDG apt repository, so the
`postgresql-<major>-pgtap` package installs into the running service
container; a prebuilt image with pgTAP saves that step. The runner's
`psql` comes from Ubuntu's client package, which is fine for any server
version it can connect to. Running the migration runner twice catches
migrations that are not recorded properly and repeatable files that are not
idempotent.

Worth adding as separate jobs:

- **Upgrade path**: restore a sanitized production schema dump
  (`pg_dump --schema-only`), then apply only the new migrations. Catches
  migrations that work on an empty database but not on real history.
- **Linting** new files for risky DDL, with a linter such as squawk or a
  simple pattern check (see the next section). The rules to enforce are in
  [schema-change-safety.md](schema-change-safety.md).
- **Drift check** after deploys (see [Detecting Drift](#detecting-drift)).

## A Migration Runner Script

The essentials of a runner, whatever tool you use (Flyway, Sqitch,
Liquibase, or the PL/pgSQL bookkeeping in [migrations.md](migrations.md)):

- All work happens in **one psql session**, because a session-level advisory
  lock is released when its session ends. Taking the lock in one `psql -c`
  call and running migrations in later calls protects nothing.
- Timeouts are not set globally: each migration file sets what its
  statements need (rule 6). A wrapping transaction makes `SET LOCAL` end
  with the file.
- The runner records each file after it succeeds, in the same transaction.
  The sketch below keeps its own minimal table in the `app_migration` schema;
  with the PL/pgSQL runner from [migrations.md](migrations.md), call
  `app_migration.execute_migration()` instead and do not keep both.

```bash
#!/usr/bin/env bash
# db/apply.sh: apply pending versioned migrations in one session.
# Files must not contain their own BEGIN/COMMIT: the runner wraps each one.
set -euo pipefail
cd "$(dirname "$0")"

applied=$(psql -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT version FROM app_migration.migration_history" 2>/dev/null || true)

{
  echo "SELECT pg_advisory_lock(hashtext('schema-migrations'));"
  echo "CREATE SCHEMA IF NOT EXISTS app_migration;"
  echo "CREATE TABLE IF NOT EXISTS app_migration.migration_history (version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now());"
  for f in migrations/V*__*.sql; do
    v=$(basename "$f" | sed -E 's/^V([0-9]+)__.*/\1/')
    grep -qx "$v" <<<"$applied" && continue
    sum=$(sha256sum "$f" | cut -c1-64)
    echo "BEGIN;"
    echo "\\i $f"
    echo "INSERT INTO app_migration.migration_history (version, checksum) VALUES ('$v', '$sum');"
    echo "COMMIT;"
  done
  echo "SELECT pg_advisory_unlock(hashtext('schema-migrations'));"
} | psql -X -q -v ON_ERROR_STOP=1 --echo-errors
```

A production runner also re-reads the applied list *after* taking the lock
(another deploy may have finished meanwhile), verifies checksums of applied
files, handles files that must run outside a transaction, and retries a
file when it fails with `lock_not_available` (SQLSTATE `55P03`).

## Checks Before and After Deploying

A pattern check is crude but catches the common mistakes before review:

```bash
# Flag DDL that blocks writes or rewrites tables in newly added migrations,
# unless it is CONCURRENTLY / NOT VALID or the line ends with "-- reviewed: <why>"
files=$(git diff --name-only --diff-filter=A origin/main -- 'db/migrations/*.sql')
[ -z "$files" ] && exit 0
risky=$(grep -nHiE 'CREATE (UNIQUE )?INDEX |ALTER COLUMN .* TYPE |SET NOT NULL|ADD CONSTRAINT|VACUUM FULL|CLUSTER ' $files \
        | grep -viE 'CONCURRENTLY|NOT VALID|-- reviewed:' || true)
if [ -n "$risky" ]; then
  printf '%s\n' "$risky"; echo "risky DDL: see schema-change-safety.md"; exit 1
fi
```

After a deploy, check what a failed or interrupted migration may have left
behind. These queries run against the target database:

```sql
-- Indexes left invalid by a failed CREATE INDEX CONCURRENTLY
SELECT indexrelid::regclass AS index_name, indrelid::regclass AS table_name
FROM pg_index
WHERE NOT indisvalid;

-- Constraints added NOT VALID and never validated
SELECT conrelid::regclass AS table_name, conname
FROM pg_constraint
WHERE NOT convalidated;

-- SECURITY DEFINER routines without a fixed search_path
SELECT p.oid::regprocedure
FROM pg_proc p
WHERE p.prosecdef
  AND NOT EXISTS (SELECT 1 FROM unnest(p.proconfig) AS c WHERE c LIKE 'search_path=%');
```

Each result should be empty. Run them as the last CI step too.

## Detecting Drift

Production can diverge from the migrations (hotfixes, manual indexes).
Compare a schema-only dump of production with one of a database built by the
pipeline:

```bash
dump() {
  pg_dump --schema-only --no-owner --no-privileges --restrict-key=schemadiff "$1" \
    | grep -vE '^(--|SET |SELECT pg_catalog.set_config)' | sed '/^$/d'
}
diff <(dump "$PROD_URL") <(dump "$CI_URL") && echo "no drift"
```

Since the August 2025 minor releases (17.6, 16.10, 15.14 and later),
plain-format `pg_dump` writes `\restrict` lines with a random key; fix the
key with `--restrict-key` or every comparison shows a difference. Use the
same `pg_dump` major version for both sides: output format changes between
versions.

## Releasing Schema and Application Together

- **Expand, migrate, contract.** Ship additive changes first (new column,
  new table, new API routine), deploy application code that uses them, and
  remove old structures in a later release. Every intermediate state must
  work with both the old and the new application version, because rolling
  deploys run both at once.
- **API schema versions.** With the layout in
  [schema-architecture.md](schema-architecture.md), a breaking API change
  goes into a new schema (`api_v2`) next to the old one. Services switch by
  changing their role's `search_path`, which takes effect for **new**
  connections only: recycle the pool after the change.
- **Feature switches** belong in the application or a settings table, not
  in routines that pick an implementation at random.

```sql
CREATE SCHEMA api_v2;
CREATE ROLE billing_svc NOLOGIN;
-- ... create the new routines in api_v2 and grant them ...
ALTER ROLE billing_svc SET search_path = api_v2, pg_temp;   -- new sessions only
```

## Rolling Back

- If a migration failed, its transaction rolled back; fix the file (it was
  never recorded) and deploy again.
- If a deployed migration is wrong, write a new migration that corrects it.
- Destructive steps (`DROP COLUMN`, `DROP TABLE`) happen only in a contract
  release after the data is confirmed unused, ideally after a backup that has
  been test-restored ([backup-recovery.md](backup-recovery.md)).
- Application rollbacks must work with the current schema; that is what the
  expand/contract sequence guarantees.

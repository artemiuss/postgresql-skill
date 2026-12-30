# Schema Migrations in Plain SQL (`app_migration`)

A small migration runner that lives inside the database: a changelog table,
an advisory lock so only one deployment runs at a time, checksums that catch
edited migrations, repeatable scripts for views and functions, and optional
rollback scripts. Use it when deployments are plain `psql`; if the project
already uses Flyway, Liquibase, Sqitch or a framework's migrator, keep that
tool and borrow only the rules below.

How each DDL statement locks, and the online recipes for big tables, are in
[schema-change-safety.md](schema-change-safety.md). Running migrations from CI
is in [cicd-integration.md](cicd-integration.md).

## Rules

- A versioned migration runs once, in version order, and is never edited
  after it has been applied anywhere shared. Fix mistakes with a new version.
- Each versioned migration and its changelog row commit together. PostgreSQL
  DDL is transactional, so a failing migration leaves no trace; statements that
  cannot run in a transaction block (`CREATE INDEX CONCURRENTLY`, `VACUUM`,
  `ALTER SYSTEM`, ...) are run as separate steps (see below).
- Repeatable migrations hold objects that can be recreated from scratch
  (views, functions, grants); they run again whenever their text changes, after
  all versioned ones.
- One runner at a time. The lock is a session-level advisory lock: every step
  must run in the same database session. Separate `psql -c` invocations, or a
  pooler in transaction mode, lose it between steps.
- Version strings compare as text: zero-pad them (`001`, `002`, ... or
  timestamps such as `20261229_1015`) so that text order is numeric order.
- Production problems are fixed forward. Rollback scripts are for development
  and for the first minutes after a bad deploy, before new data depends on the change.
- Changes that must not block traffic are split across releases (expand,
  migrate, contract); see [below](#changes-that-span-releases).

## Installing the Runner

<a id="full-migration-system-setup-script"></a>
The SQL blocks of this section, in order, are the installation script: save
them as one file (for example `db/bootstrap/migration_runner.sql`) and run it
once per database with the deployment role. Other references call these
names: `acquire_lock()`, `release_lock()`, `is_locked()`,
`execute_migration(in_version, in_description, in_type, in_filename, in_sql)`,
`register_rollback()`, `rollback_version()`, the view `lock_holder`, and the
tables `changelog` and `rollback_scripts`. Its own errors use the SQLSTATE
class `U8` (`U8001` checksum mismatch, `U8002` version not applied, `U8003` no
rollback script); a migration lock held elsewhere is `55P03`
(`lock_not_available`), which a runner can retry.

### Bookkeeping tables

```sql
CREATE SCHEMA IF NOT EXISTS app_migration;
COMMENT ON SCHEMA app_migration IS 'Migration bookkeeping; only the deployment role uses it';

CREATE TABLE app_migration.changelog (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version      text NOT NULL,            -- '001', '20261229_1015'; 'R' for repeatable scripts
    description  text NOT NULL,
    type         text NOT NULL CHECK (type IN ('versioned', 'repeatable', 'baseline')),
    filename     text NOT NULL,
    checksum     text NOT NULL,
    execution_ms integer,
    executed_at  timestamptz NOT NULL DEFAULT now(),
    executed_by  text NOT NULL DEFAULT current_user,
    success      boolean NOT NULL DEFAULT true  -- false once rolled back
);

-- A version is applied at most once at a time; a rolled-back version can run again
CREATE UNIQUE INDEX changelog_applied_version_uk
    ON app_migration.changelog (version)
    WHERE type IN ('versioned', 'baseline') AND success;

CREATE INDEX changelog_filename_idx ON app_migration.changelog (filename, executed_at);

CREATE TABLE app_migration.rollback_scripts (
    version       text PRIMARY KEY,
    rollback_sql  text NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT now(),
    registered_by text NOT NULL DEFAULT current_user
);

CREATE TABLE app_migration.rollback_log (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    changelog_id   bigint NOT NULL REFERENCES app_migration.changelog,
    version        text NOT NULL,
    rollback_sql   text NOT NULL,
    rolled_back_at timestamptz NOT NULL DEFAULT now(),
    rolled_back_by text NOT NULL DEFAULT current_user
);
```

### The deployment lock

Advisory locks are scoped to the current database and identified by a number
the application chooses. A session-level advisory lock is held until it is
explicitly released or the session ends, and it is re-entrant: a second
`pg_try_advisory_lock()` in the same session succeeds again and needs a second
unlock. `acquire_lock()` therefore checks whether this session already holds
it.

`pg_locks` shows a `bigint` advisory key split into two halves: the high 32
bits in `classid`, the low 32 bits in `objid`, with `objsubid = 1`.

```sql
-- Any constant that no other advisory-lock user in this database uses
CREATE FUNCTION app_migration.lock_key()
RETURNS bigint
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT 7349018562::bigint $$;

-- Sessions holding the lock (normally zero or one row)
CREATE VIEW app_migration.lock_holder AS
SELECT a.pid, a.usename, a.application_name, a.client_addr, a.backend_start,
       a.state, a.state_change, left(a.query, 120) AS last_query
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.locktype = 'advisory'
  AND l.granted
  AND l.database = (SELECT d.oid FROM pg_database d WHERE d.datname = current_database())
  AND l.classid = (app_migration.lock_key() >> 32)::oid
  AND l.objid = (app_migration.lock_key() & 4294967295)::oid
  AND l.objsubid = 1;

CREATE FUNCTION app_migration.is_locked()
RETURNS boolean
LANGUAGE sql STABLE
AS $$ SELECT EXISTS (SELECT 1 FROM app_migration.lock_holder) $$;

CREATE FUNCTION app_migration.holds_lock()
RETURNS boolean
LANGUAGE sql STABLE
AS $$ SELECT EXISTS (SELECT 1 FROM app_migration.lock_holder h WHERE h.pid = pg_backend_pid()) $$;

-- Returns true, or raises lock_not_available (55P03) if another session keeps
-- the lock longer than in_wait. Callers can ignore the result.
CREATE FUNCTION app_migration.acquire_lock(in_wait interval DEFAULT interval '0 seconds')
RETURNS boolean
LANGUAGE plpgsql
AS $$
<<acquire_lock>>
DECLARE
    l_old_timeout text := current_setting('lock_timeout');
BEGIN
    IF app_migration.holds_lock() OR pg_try_advisory_lock(app_migration.lock_key()) THEN
        RETURN true;
    END IF;

    IF in_wait > interval '0 seconds' THEN
        -- Advisory lock waits obey lock_timeout; restore the caller's value afterwards
        PERFORM set_config('lock_timeout', (extract(epoch FROM in_wait) * 1000)::bigint::text, true);
        PERFORM pg_advisory_lock(app_migration.lock_key());
        PERFORM set_config('lock_timeout', l_old_timeout, true);
        RETURN true;
    END IF;

    RAISE EXCEPTION 'another session holds the migration lock'
        USING ERRCODE = 'lock_not_available',
              HINT = 'SELECT * FROM app_migration.lock_holder';
END acquire_lock;
$$;

CREATE FUNCTION app_migration.release_lock()
RETURNS boolean
LANGUAGE sql
AS $$ SELECT pg_advisory_unlock(app_migration.lock_key()) $$;
```

### Checksums

The checksum ignores line-ending style and trailing whitespace, so a checkout
with CRLF line endings does not look like an edited migration. Anything else,
including comments, counts as a change.

```sql
CREATE FUNCTION app_migration.checksum(in_sql text)
RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT md5(rtrim(replace(in_sql, E'\r\n', E'\n'), E' \t\n')) $$;
```

### Running a migration

`execute_migration()` has no exception handler on purpose: if the migration
fails, the error aborts the caller's transaction, and the half-applied DDL and
the changelog row disappear together. A "failed" changelog row written here
would be rolled back by that same error, so failures are recorded by the
deployment tool's log, not in the table.

`execute_migration()` and `rollback_version()` never run unprotected: if the
session does not hold the deployment lock, they take it for the current
transaction (`pg_try_advisory_xact_lock`) and fail when another session is
deploying. That covers a one-off `psql -c "CALL ..."`; a deployment with
several steps should still hold the session lock from start to end.

```sql
CREATE PROCEDURE app_migration.execute_migration(
    in_version     text,
    in_description text,
    in_type        text,
    in_filename    text,
    in_sql         text
)
LANGUAGE plpgsql
AS $$
<<execute_migration>>
DECLARE
    l_checksum text := app_migration.checksum(in_sql);
    l_previous text;
    l_baseline text;
    l_started  timestamptz;
BEGIN
    -- Without the deployment lock, take it for this transaction only (a
    -- single-call deployment); fail if another session is deploying
    IF NOT app_migration.holds_lock()
       AND NOT pg_try_advisory_xact_lock(app_migration.lock_key()) THEN
        RAISE EXCEPTION 'another session holds the migration lock'
            USING ERRCODE = 'lock_not_available',
                  HINT = 'SELECT * FROM app_migration.lock_holder';
    END IF;

    IF in_type = 'versioned' THEN
        SELECT c.checksum INTO l_previous
        FROM app_migration.changelog c
        WHERE c.version = in_version AND c.type = 'versioned' AND c.success;

        IF FOUND THEN
            IF l_previous <> l_checksum THEN
                RAISE EXCEPTION 'checksum mismatch for version % (%): the file changed after it was applied',
                    in_version, in_filename
                    USING ERRCODE = 'U8001',
                          HINT = 'Restore the original file and put the change in a new version';
            END IF;
            RAISE NOTICE 'version % already applied', in_version;
            RETURN;
        END IF;

        SELECT max(c.version) INTO l_baseline
        FROM app_migration.changelog c
        WHERE c.type = 'baseline' AND c.success;

        IF in_version <= l_baseline THEN
            RAISE NOTICE 'version % is covered by baseline %', in_version, l_baseline;
            RETURN;
        END IF;
    ELSIF in_type = 'repeatable' THEN
        SELECT c.checksum INTO l_previous
        FROM app_migration.changelog c
        WHERE c.filename = in_filename AND c.type = 'repeatable' AND c.success
        ORDER BY c.executed_at DESC, c.id DESC
        LIMIT 1;

        IF l_previous = l_checksum THEN
            RAISE NOTICE '% unchanged', in_filename;
            RETURN;
        END IF;
    ELSE
        RAISE EXCEPTION 'unknown migration type %', in_type
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    l_started := clock_timestamp();
    EXECUTE in_sql;

    INSERT INTO app_migration.changelog (version, description, type, filename, checksum, execution_ms)
    VALUES (in_version, in_description, in_type, in_filename, l_checksum,
            (extract(epoch FROM clock_timestamp() - l_started) * 1000)::integer);

    RAISE NOTICE 'applied % %', in_type, in_filename;
END execute_migration;
$$;

-- An existing database that predates the runner: mark everything up to
-- in_version as applied without running it
CREATE PROCEDURE app_migration.set_baseline(in_version text, in_description text DEFAULT 'baseline')
LANGUAGE sql
AS $$
    INSERT INTO app_migration.changelog (version, description, type, filename, checksum)
    VALUES (in_version, in_description, 'baseline', '<baseline>', app_migration.checksum(''));
$$;
```

`EXECUTE` runs a string containing several statements as long as it has no
`USING` parameters and no `INTO`, so a migration file can be passed whole.
Durations use `extract(epoch FROM ...)`: the `milliseconds` field of an
interval covers only its seconds part.

### Rollback scripts

```sql
CREATE PROCEDURE app_migration.register_rollback(in_version text, in_rollback_sql text)
LANGUAGE sql
AS $$
    INSERT INTO app_migration.rollback_scripts (version, rollback_sql)
    VALUES (in_version, in_rollback_sql)
    ON CONFLICT (version) DO UPDATE
        SET rollback_sql = EXCLUDED.rollback_sql,
            registered_at = now(),
            registered_by = current_user;
$$;

-- Undo the most recent application of a version; the changelog row stays
-- (success = false) and the rollback is logged
CREATE PROCEDURE app_migration.rollback_version(in_version text)
LANGUAGE plpgsql
AS $$
<<rollback_version>>
DECLARE
    l_changelog_id bigint;
    l_sql          text;
BEGIN
    IF NOT app_migration.holds_lock()
       AND NOT pg_try_advisory_xact_lock(app_migration.lock_key()) THEN
        RAISE EXCEPTION 'another session holds the migration lock'
            USING ERRCODE = 'lock_not_available',
                  HINT = 'SELECT * FROM app_migration.lock_holder';
    END IF;

    SELECT c.id INTO l_changelog_id
    FROM app_migration.changelog c
    WHERE c.version = in_version AND c.type = 'versioned' AND c.success;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'version % is not applied', in_version
            USING ERRCODE = 'U8002';
    END IF;

    SELECT r.rollback_sql INTO l_sql
    FROM app_migration.rollback_scripts r
    WHERE r.version = in_version;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no rollback script registered for version %', in_version
            USING ERRCODE = 'U8003';
    END IF;

    EXECUTE l_sql;     -- on error, nothing below happens and nothing is logged

    INSERT INTO app_migration.rollback_log (changelog_id, version, rollback_sql)
    VALUES (l_changelog_id, in_version, l_sql);

    UPDATE app_migration.changelog SET success = false WHERE id = l_changelog_id;
    RAISE NOTICE 'rolled back version %', in_version;
END rollback_version;
$$;
```

### Status

```sql
-- Highest applied version (versioned or baseline)
CREATE FUNCTION app_migration.current_version()
RETURNS text
LANGUAGE sql STABLE
AS $$
    SELECT max(c.version) FROM app_migration.changelog c
    WHERE c.type IN ('versioned', 'baseline') AND c.success;
$$;

-- Which of the versions found in the repository still have to run
CREATE FUNCTION app_migration.pending(in_versions text[])
RETURNS SETOF text
LANGUAGE sql STABLE
AS $$
    SELECT v.version
    FROM unnest(in_versions) AS v(version)
    WHERE v.version > coalesce((SELECT max(c.version) FROM app_migration.changelog c
                                WHERE c.type = 'baseline' AND c.success), '')
      AND NOT EXISTS (SELECT 1 FROM app_migration.changelog c
                      WHERE c.version = v.version AND c.type = 'versioned' AND c.success)
    ORDER BY v.version;
$$;

CREATE VIEW app_migration.history AS
SELECT c.version, c.type, c.filename, c.description, c.executed_at, c.executed_by,
       c.execution_ms,
       CASE WHEN c.success THEN 'applied' ELSE 'rolled back' END AS state,
       r.version IS NOT NULL AS has_rollback_script
FROM app_migration.changelog c
LEFT JOIN app_migration.rollback_scripts r ON r.version = c.version AND c.type = 'versioned'
ORDER BY c.executed_at, c.id;
```

The deployment role owns this schema. Application roles get nothing on it.

## Migration Files

| Kind | File name | Runs | Typical content |
|---|---|---|---|
| Versioned | `V{version}__{description}.sql`, e.g. `V003__add_clinic_rooms.sql` | Once, in version order | `CREATE TABLE`, `ALTER TABLE`, data fixes |
| Repeatable | `R__{description}.sql`, e.g. `R__api_views.sql` | After the versioned ones, whenever the text changed | `CREATE OR REPLACE VIEW/FUNCTION`, `GRANT` |
| Rollback (optional) | `U{version}__{description}.sql` next to the versioned file | Only on request | The inverse of the versioned file |

Repeatable scripts must be safe to run on top of their previous version:
`CREATE OR REPLACE` for views and functions (it cannot drop view columns or
change a function's result type; drop and recreate in that case), and grants,
which are idempotent.

## A Deployment, Step by Step

All steps run in one session. Versioned migrations are wrapped in a
transaction together with their rollback script, so either both are recorded
or neither.

```sql
SELECT app_migration.acquire_lock(interval '30 seconds');

BEGIN;
CALL app_migration.execute_migration(
    in_version     => '001',
    in_description => 'clinics and appointments',
    in_type        => 'versioned',
    in_filename    => 'V001__clinics_and_appointments.sql',
    in_sql         => $mig$
        CREATE SCHEMA IF NOT EXISTS data;
        CREATE TABLE data.clinics (
            id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name      text NOT NULL,
            time_zone text NOT NULL DEFAULT 'Europe/Berlin'
        );
        CREATE TABLE data.appointments (
            id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            clinic_id  bigint NOT NULL REFERENCES data.clinics,
            patient    text NOT NULL,
            starts_at  timestamp NOT NULL,      -- local clinic time (fixed in V003)
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX appointments_clinic_id_idx ON data.appointments (clinic_id);
    $mig$);
CALL app_migration.register_rollback('001',
    'DROP TABLE data.appointments; DROP TABLE data.clinics;');
COMMIT;

CALL app_migration.execute_migration(
    in_version     => 'R',
    in_description => 'API views',
    in_type        => 'repeatable',
    in_filename    => 'R__api_views.sql',
    in_sql         => $mig$
        CREATE SCHEMA IF NOT EXISTS api;
        CREATE OR REPLACE VIEW api.upcoming_appointments AS
        SELECT a.id, c.name AS clinic, a.patient, a.starts_at
        FROM data.appointments a
        JOIN data.clinics c ON c.id = a.clinic_id;
    $mig$);
```

Calling `execute_migration()` again for an applied version with the same text
does nothing. With different text the runner refuses:

```sql
SELECT app_migration.acquire_lock();
CALL app_migration.execute_migration('001', 'clinics and appointments', 'versioned',
    'V001__clinics_and_appointments.sql', 'CREATE TABLE data.oops (id int);');
```

The lock is released at the end of the deployment, or when its session ends:

```sql
SELECT app_migration.acquire_lock();

BEGIN;
CALL app_migration.execute_migration('002', 'clinic phone numbers', 'versioned',
    'V002__clinic_phone.sql', 'ALTER TABLE data.clinics ADD COLUMN phone text;');
CALL app_migration.register_rollback('002', 'ALTER TABLE data.clinics DROP COLUMN phone;');
COMMIT;

SELECT app_migration.current_version();
SELECT * FROM app_migration.pending(ARRAY['001', '002', '003']);

-- Development only: undo 002 (the changelog keeps the row, marked rolled back)
CALL app_migration.rollback_version('002');
SELECT version, type, filename, state, has_rollback_script FROM app_migration.history;

SELECT app_migration.release_lock();
```

### Driving it from a script

The runner needs each file's text as a parameter. `psql` can read a file into
a variable with a backtick command and pass it as a quoted literal with
`:'var'`; generate one such script per deployment and run it with a single
`psql -v ON_ERROR_STOP=1 -f deploy.psql` so every step shares the session and
the lock:

```psql
SELECT app_migration.acquire_lock(interval '60 seconds');

\set mig `cat db/migrations/V007__clinic_rooms.sql`
BEGIN;
CALL app_migration.execute_migration('007', 'clinic rooms', 'versioned',
                                     'V007__clinic_rooms.sql', :'mig');
\set undo `cat db/migrations/U007__clinic_rooms.sql`
CALL app_migration.register_rollback('007', :'undo');
COMMIT;

\set mig `cat db/migrations/R__api_views.sql`
CALL app_migration.execute_migration('R', 'API views', 'repeatable', 'R__api_views.sql', :'mig');

SELECT app_migration.release_lock();
```

Connect directly to PostgreSQL (or through a session-mode pool) for
deployments. Through a transaction-mode pooler the lock may be taken on one
server connection and released on another.

## Writing Migration Scripts

### Re-runnable DDL

Most `CREATE` and `DROP` commands accept `IF NOT EXISTS` / `IF EXISTS`, and
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` exists too. Use them in scripts that
may be retried by hand. `ADD CONSTRAINT` has no such option; test the catalog
first, and match the table as well as the name, because constraint names are
only unique per table:

```sql
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'data.appointments'::regclass
          AND conname = 'appointments_patient_ck'
    ) THEN
        ALTER TABLE data.appointments
            ADD CONSTRAINT appointments_patient_ck CHECK (btrim(patient) <> '') NOT VALID;
    END IF;
END
$$;

-- What a table has: p = primary key, f = foreign key, u = unique, c = check,
-- x = exclusion, n = NOT NULL (catalogued as constraints since PostgreSQL 18)
SELECT conname, contype, convalidated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid = 'data.appointments'::regclass
ORDER BY contype, conname;
```

### Statements that cannot run inside the migration's transaction

`CREATE INDEX CONCURRENTLY`, `DROP INDEX CONCURRENTLY`, `REINDEX ...
CONCURRENTLY`, `VACUUM`, `ALTER SYSTEM` and `CREATE DATABASE` refuse to run in
a transaction block, so they cannot go through `execute_migration()`. Run them
as their own step in the deployment script, then record a versioned migration
whose body only *verifies* the result. Do not set `lock_timeout` for a
concurrent build (it waits for old transactions by design, and a cancelled
build leaves an INVALID index behind), and do not write `IF NOT EXISTS`, which
would accept such a leftover INVALID index as done.

```sql
-- Deployment step, outside any transaction:
CREATE INDEX CONCURRENTLY appointments_starts_at_idx ON data.appointments (starts_at);

-- Versioned migration 004: fail unless the index exists and is valid
SELECT app_migration.acquire_lock();
CALL app_migration.execute_migration('004', 'verify appointments_starts_at_idx', 'versioned',
    'V004__verify_starts_at_idx.sql', $mig$
    DO $chk$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_index i
                       WHERE i.indexrelid = to_regclass('data.appointments_starts_at_idx')
                         AND i.indisvalid) THEN
            RAISE EXCEPTION 'appointments_starts_at_idx is missing or invalid: drop it and build it again';
        END IF;
    END
    $chk$;
$mig$);
SELECT app_migration.release_lock();
```

`ALTER TYPE ... ADD VALUE` may run in a transaction block (since PostgreSQL
12), but the new enum value cannot be used until that transaction commits: put
the statements that use it in the next migration.

## Changes That Span Releases

A change that old and new application versions must both survive is split
into an expand migration, a data migration, and a contract migration shipped
in a later release:

| Step | Migration does | Application |
|---|---|---|
| Expand | Add the new column/table, nullable; sync trigger between old and new | Old version still running |
| Migrate | Backfill old rows in batches | New version reads new, writes both (or relies on the trigger) |
| Contract | Constraints on the new column; drop trigger and old column | Only the new version runs |

Lock levels and the constraint, index and default recipes used in these
steps are in [schema-change-safety.md](schema-change-safety.md).

### Renaming a column

Clinics rename `patient` to `patient_name`. During the transition the old
release writes `patient`, the new one writes `patient_name`. The trigger must
fill whichever column the writer left out on `INSERT` (it runs before the
`NOT NULL` check, so `patient` can keep its constraint), and on `UPDATE` copy
the column that actually changed; copying unconditionally from one side would
overwrite the other writer's change, or store NULL in both.

```sql
SELECT app_migration.acquire_lock();
BEGIN;
CALL app_migration.execute_migration('005', 'rename patient (expand)', 'versioned',
    'V005__appointments_patient_name.sql', $mig$
    CREATE SCHEMA IF NOT EXISTS private;
    ALTER TABLE data.appointments ADD COLUMN patient_name text;

    CREATE FUNCTION private.appointments_sync_patient()
    RETURNS trigger
    LANGUAGE plpgsql
    AS $fn$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            NEW.patient_name := coalesce(NEW.patient_name, NEW.patient);
            NEW.patient      := coalesce(NEW.patient, NEW.patient_name);
        ELSIF NEW.patient_name IS DISTINCT FROM OLD.patient_name THEN
            NEW.patient := NEW.patient_name;
        ELSIF NEW.patient IS DISTINCT FROM OLD.patient THEN
            NEW.patient_name := NEW.patient;
        END IF;
        RETURN NEW;
    END
    $fn$;

    CREATE TRIGGER appointments_biu_trg
        BEFORE INSERT OR UPDATE ON data.appointments
        FOR EACH ROW EXECUTE FUNCTION private.appointments_sync_patient();
$mig$);
COMMIT;
SELECT app_migration.release_lock();

-- Both releases write; both columns stay equal
INSERT INTO data.clinics (name) VALUES ('Mitte');
INSERT INTO data.appointments (clinic_id, patient, starts_at)      -- old release
VALUES (1, 'R. Weber', '2027-01-04 09:30');
INSERT INTO data.appointments (clinic_id, patient_name, starts_at) -- new release
VALUES (1, 'K. Braun', '2027-01-04 10:00');
UPDATE data.appointments SET patient_name = 'Karin Braun' WHERE patient = 'K. Braun';
UPDATE data.appointments SET patient = 'Ralf Weber' WHERE patient_name = 'R. Weber';

SELECT id, patient, patient_name FROM data.appointments ORDER BY id;
```

The backfill (`UPDATE ... SET patient_name = patient WHERE patient_name IS
NULL`, in batches) covers rows written before the trigger existed. The
contract release adds `NOT NULL` to `patient_name` (via a `CHECK ... NOT VALID`
and `VALIDATE` on large tables) and drops the trigger, the function and
`patient`.

<a id="changing-column-type"></a>
### Changing a column type: `timestamp` to `timestamptz`

`starts_at` was created as `timestamp` holding local clinic time. Converting
in place (`ALTER COLUMN ... TYPE timestamptz USING ...`) rewrites the table
under an ACCESS EXCLUSIVE lock. The online path adds `starts_at_tz`, keeps it in
sync with a trigger that converts using each clinic's time zone, backfills in
batches, and swaps readers over before the old column is dropped.

```sql
SELECT app_migration.acquire_lock();
BEGIN;
CALL app_migration.execute_migration('006', 'starts_at as timestamptz (expand)', 'versioned',
    'V006__appointments_starts_at_tz.sql', $mig$
    ALTER TABLE data.appointments ADD COLUMN starts_at_tz timestamptz;

    CREATE FUNCTION private.appointments_sync_starts_at()
    RETURNS trigger
    LANGUAGE plpgsql
    AS $fn$
    DECLARE
        l_zone text;
    BEGIN
        SELECT c.time_zone INTO STRICT l_zone FROM data.clinics c WHERE c.id = NEW.clinic_id;

        IF TG_OP = 'INSERT' THEN
            NEW.starts_at_tz := coalesce(NEW.starts_at_tz, NEW.starts_at AT TIME ZONE l_zone);
            NEW.starts_at    := coalesce(NEW.starts_at, NEW.starts_at_tz AT TIME ZONE l_zone);
        ELSIF NEW.starts_at_tz IS DISTINCT FROM OLD.starts_at_tz THEN
            NEW.starts_at := NEW.starts_at_tz AT TIME ZONE l_zone;
        ELSIF NEW.starts_at IS DISTINCT FROM OLD.starts_at
           OR NEW.clinic_id IS DISTINCT FROM OLD.clinic_id THEN
            NEW.starts_at_tz := NEW.starts_at AT TIME ZONE l_zone;
        END IF;
        RETURN NEW;
    END
    $fn$;

    CREATE TRIGGER appointments_biu_starts_trg
        BEFORE INSERT OR UPDATE ON data.appointments
        FOR EACH ROW EXECUTE FUNCTION private.appointments_sync_starts_at();
$mig$);
COMMIT;
SELECT app_migration.release_lock();
```

`timestamp AT TIME ZONE zone` reads the local time in that zone and returns a
`timestamptz`; `timestamptz AT TIME ZONE zone` goes the other way.

The backfill runs as a separate deployment step, not inside
`execute_migration()`: it commits after every batch so that locks stay short
and autovacuum can keep up, and a procedure that commits must be called
outside a transaction block. The `UPDATE` also fires the sync trigger, which
fills the new column.

```sql
CREATE PROCEDURE private.backfill_appointments_starts_at_tz(in_batch_size integer DEFAULT 5000)
LANGUAGE plpgsql
AS $$
DECLARE
    l_rows bigint;
BEGIN
    LOOP
        UPDATE data.appointments a
           SET starts_at_tz = a.starts_at AT TIME ZONE c.time_zone
          FROM data.clinics c
         WHERE c.id = a.clinic_id
           AND a.id IN (SELECT x.id FROM data.appointments x
                        WHERE x.starts_at_tz IS NULL AND x.starts_at IS NOT NULL
                        ORDER BY x.id
                        LIMIT in_batch_size);
        GET DIAGNOSTICS l_rows = ROW_COUNT;
        EXIT WHEN l_rows = 0;
        COMMIT;
    END LOOP;
END
$$;

-- Fills starts_at_tz for the rows written before migration 006
CALL private.backfill_appointments_starts_at_tz(in_batch_size => 1000);

-- New-release write and old-release update, both kept in sync
INSERT INTO data.appointments (clinic_id, patient_name, starts_at_tz)
VALUES (1, 'M. Vogel', '2027-01-05 13:00+00');
UPDATE data.appointments SET starts_at = '2027-01-04 11:00' WHERE patient_name = 'Ralf Weber';

SELECT id, patient_name, starts_at, starts_at_tz FROM data.appointments ORDER BY id;
```

The contract release, once nothing reads `starts_at`: make `starts_at_tz`
`NOT NULL` without a long lock (`CHECK (starts_at_tz IS NOT NULL) NOT VALID`,
`VALIDATE CONSTRAINT`, then `SET NOT NULL`, which skips the table scan when a
valid check constraint already proves it, then drop the check), drop the
trigger and function, drop `starts_at`, and optionally rename `starts_at_tz`
to `starts_at` in the same release as the code that uses the new name.

## When Something Goes Wrong

| Symptom | Cause | Action |
|---|---|---|
| `another session holds the migration lock` | A deployment is running, or its session is still open | `SELECT * FROM app_migration.lock_holder;` if that session is stuck, `pg_terminate_backend(pid)` |
| `checksum mismatch for version ...` | An applied versioned file was edited | Restore the file from version control; put the change in a new version. In a throwaway development database, delete that version's changelog row instead |
| Migration failed half way | Error inside `in_sql` | Nothing was recorded or kept; fix the file (it was never applied) and deploy again |
| `cannot run inside a transaction block` | A `CONCURRENTLY` or similar statement inside a migration | Move it to its own deployment step (see above) |
| Deployment waits forever on DDL | DDL queued behind a long transaction | Set `lock_timeout` in the migration and retry; see [schema-change-safety.md](schema-change-safety.md) |

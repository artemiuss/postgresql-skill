# Checklists and Troubleshooting

Short checklists for reviewing new work against this skill's conventions, and
the usual causes of the errors those conventions produce. Patterns to copy are
in [quick-reference.md](quick-reference.md); mistakes to avoid in general are
in [anti-patterns.md](anti-patterns.md).

## Review Checklists

### Database and project setup

- [ ] Schemas `data` (tables), `private` (helpers, trigger functions), `api`
      (what the application calls), `app_audit`, `app_migration`.
- [ ] Nobody but the owner can create objects in `public`: databases created
      by PostgreSQL 15+ already revoke `CREATE` from `PUBLIC` there; databases
      upgraded from older versions need `REVOKE CREATE ON SCHEMA public FROM PUBLIC`.
      Keep `USAGE`, because extensions usually live in `public`.
- [ ] Roles: a non-login owner role for all objects, a deployment login, an
      application login that only gets `USAGE` on `api` and `EXECUTE` on its routines.
- [ ] A migration runner is installed ([migrations.md](migrations.md)) or the
      project's existing tool is used.

### A new table

- [ ] Lives in `data`, plural `snake_case` name.
- [ ] Primary key `id bigint GENERATED ALWAYS AS IDENTITY`. Use a UUID
      (`uuidv7()` on PostgreSQL 18+, `gen_random_uuid()` before) only when ids
      are generated outside the database, several independent writers create
      rows, or the id is exposed publicly.
- [ ] `timestamptz` for points in time, `text` for strings, `numeric` for money.
- [ ] `created_at timestamptz NOT NULL DEFAULT now()`; `updated_at` maintained
      by a `BEFORE UPDATE` trigger if the table needs it.
- [ ] Every foreign key column has an index (PostgreSQL does not create one;
      without it, deletes on the parent scan the child).
- [ ] Constraints carry names (`{table}_{column}_ck`, ...) and `NOT NULL` is
      the default for columns that always have a value.
- [ ] Access goes through `api` routines; no grants on the table itself.

### A new `api` function or procedure

- [ ] `SECURITY DEFINER`, owned by the non-login owner role.
- [ ] `SET search_path = data, private, pg_temp` (plus the extensions' schema
      before `pg_temp` if it uses extension objects).
- [ ] `REVOKE EXECUTE ... FROM PUBLIC`, then `GRANT EXECUTE` to the application role.
- [ ] Result columns listed explicitly (`RETURNS TABLE (...)` or a narrow
      composite type); never `SETOF data.some_table`, which hands every current
      and future column to the caller, secrets included.
- [ ] Parameters `in_`, `out_`, `io_`; variables `l_`, constants `co_`
      ([coding-standards-trivadis.md](coding-standards-trivadis.md)).
- [ ] Volatility declared: `STABLE` for read-only functions, `VOLATILE`
      (default) for writes, `IMMUTABLE` only for pure computations.
- [ ] `COMMENT ON FUNCTION` describes what it returns and which errors it raises.

### A migration

- [ ] New version file; applied files are never edited.
- [ ] `SET lock_timeout` before DDL on busy tables, with a retry in the runner
      ([schema-change-safety.md](schema-change-safety.md)); no `lock_timeout`
      before `CREATE INDEX CONCURRENTLY`.
- [ ] Old and new application releases both work against the schema between
      deployments (expand now, contract later).
- [ ] A rollback script exists, or the change is explicitly forward-only.

### Security review

- [ ] The application role has no privileges on `data` or `private`.
- [ ] Every `SECURITY DEFINER` routine pins `search_path` and is not
      executable by `PUBLIC`.
- [ ] Dynamic SQL quotes identifiers with `%I`/`quote_ident` and passes values
      with `USING`.
- [ ] No routine returns password hashes, tokens or other secrets.

```sql
-- SECURITY DEFINER routines without a pinned search_path
SELECT p.oid::regprocedure AS routine
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND NOT EXISTS (SELECT 1 FROM unnest(p.proconfig) AS c(setting)
                  WHERE c.setting LIKE 'search_path=%');

-- Routines in api or private that PUBLIC may still execute
SELECT p.oid::regprocedure AS routine
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname IN ('api', 'private')
  AND has_function_privilege('public', p.oid, 'EXECUTE');

-- Foreign keys whose referencing columns have no index starting with them
SELECT c.conrelid::regclass AS child_table, c.conname, pg_get_constraintdef(c.oid) AS fk
FROM pg_constraint c
WHERE c.contype = 'f'
  AND NOT EXISTS (
      SELECT 1 FROM pg_index i
      WHERE i.indrelid = c.conrelid
        AND (i.indkey::smallint[])[0:cardinality(c.conkey) - 1] @> c.conkey
        AND (i.indkey::smallint[])[0:cardinality(c.conkey) - 1] <@ c.conkey);
```

## Troubleshooting

### `permission denied for table ...` or `... for schema data`

The caller reached a table directly, or through a routine that runs with the
caller's rights.

- Application code must call `api` routines, not query `data`.
- If an `api` routine raises it: the routine is missing `SECURITY DEFINER`, or
  its owner lacks the privilege (check `pg_proc.proowner`).
- `permission denied for function ...`: the application role lacks `EXECUTE`
  on the routine or `USAGE` on the `api` schema.

### `relation "..." does not exist` inside a routine

The table exists, but the routine's `search_path` does not include its schema
(a pinned `SET search_path = data, private, pg_temp` is applied every time the
routine runs). Schema-qualify the name or add the schema to the routine's
`search_path`. The same applies to extension functions and operators
(`similarity()`, `<->`): add the extension's schema.

### `another session holds the migration lock`

A deployment is running, or a previous one is stuck with its session still
open. The lock is session-level, so it disappears when that session ends.

```sql
SELECT app_migration.is_locked();
SELECT * FROM app_migration.lock_holder;
-- If the holder is a dead deployment:
-- SELECT pg_terminate_backend(<pid>);
```

### `checksum mismatch for version ...`

An applied versioned migration file was edited. Restore it from version
control and put the change into a new version. Only in a disposable
development database: delete that version's row from
`app_migration.changelog` and let it run again.

### A trigger does not fire

```sql
SELECT t.tgname,
       t.tgenabled,            -- O = enabled, D = disabled, R = replica only, A = always
       pg_get_triggerdef(t.oid) AS definition
FROM pg_trigger t
WHERE t.tgrelid = 'data.visits'::regclass
  AND NOT t.tgisinternal;

ALTER TABLE data.visits ENABLE TRIGGER visits_bu_trg;
```

Other causes:

- `session_replication_role = replica` (set by some sync and restore tools)
  silences triggers whose state is `O`.
- `UPDATE OF col` triggers fire only when `col` is named in the `SET` list,
  and a `WHEN (...)` condition can exclude the row.
- A `BEFORE` row trigger that returns `NULL` skips the row and the triggers
  after it; an `AFTER` trigger's return value is ignored.
- `TRUNCATE` fires only `ON TRUNCATE` triggers, and `COPY` fires insert
  triggers like `INSERT` does.

### A function returns too many or the wrong columns

It was declared `RETURNS SETOF data.some_table` (or `RETURNS data.some_table`),
so it returns whatever the table has, including columns added later. Declare
the result: `RETURNS TABLE (id bigint, name text, ...)`. Changing the result
type needs `DROP FUNCTION` and `CREATE`, then the grants again;
`CREATE OR REPLACE` cannot change it.

### A query is slow

1. `EXPLAIN (ANALYZE, BUFFERS)` the exact query with realistic parameters.
2. Large gap between estimated and actual rows: `ANALYZE` the table, raise the
   column's statistics target, or add extended statistics.
3. Sequential scan on a selective filter or on a foreign key column: missing
   index (see the query above).
4. Waiting rather than working (`wait_event` in `pg_stat_activity`): a lock or
   I/O problem, not a plan problem.

Details: [performance-tuning.md](performance-tuning.md),
[monitoring-observability.md](monitoring-observability.md).

### Identity or UUID?

| Situation | Key |
|---|---|
| Rows are created by this database, ids stay internal | `bigint GENERATED ALWAYS AS IDENTITY` (8 bytes, ordered, compact indexes) |
| Ids are generated by clients or other services before insert | UUID: `uuidv7()` (18+, time-ordered, good index locality) or `gen_random_uuid()` |
| Several databases or regions create rows independently | UUID |
| Id appears in URLs or public APIs and must not reveal volume | UUID, or keep the identity internal and add a separate public UUID column |

`uuidv7()` embeds its creation time, which anyone holding the id can read; use
`gen_random_uuid()` for public ids where that matters.

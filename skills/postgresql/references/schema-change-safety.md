# Schema Change Safety

How to change tables that are in use without blocking the application: lock levels of common DDL, the lock queue, `lock_timeout` with retries, and step-by-step recipes. Applies to PostgreSQL 15-19; version-specific steps are marked.

## Table of Contents

1. [Agent Rules](#agent-rules)
2. [Why "Instant" DDL Causes Outages](#why-instant-ddl-causes-outages)
3. [Lock Timeout and Retry](#lock-timeout-and-retry)
4. [What Each Operation Locks](#what-each-operation-locks)
5. [Recipes](#recipes)
6. [Before You Run It](#before-you-run-it)

## Agent Rules

- DDL that takes an ACCESS EXCLUSIVE or SHARE ROW EXCLUSIVE lock on a live table (most `ALTER TABLE` forms, `ADD FOREIGN KEY`, `CREATE TRIGGER`, `DROP`, `RENAME`) runs with a short `lock_timeout` (2-5 s) and is retried, never with an unbounded wait.
- `CONCURRENTLY` operations are the exception: run `CREATE INDEX`, `DROP INDEX`, `REINDEX` and `DETACH PARTITION ... CONCURRENTLY` with `lock_timeout = 0` (or minutes) and no `statement_timeout`. They wait for every older transaction by design without blocking normal reads and writes, and a timeout cancels them halfway: the index is left INVALID (or a `*_ccnew` copy is left behind) and must be dropped before a retry.
- Never write `CREATE INDEX CONCURRENTLY IF NOT EXISTS`: after a failed build the invalid index exists, so the rerun is skipped and the migration continues without a working index. Check `pg_index.indisvalid` instead.
- Ask before anything that rewrites or scans a large table under ACCESS EXCLUSIVE (column type changes, volatile defaults, `VACUUM FULL`, `CLUSTER`, `REPACK` without `CONCURRENTLY`), and before renaming or dropping objects that deployed code may still use.
- One risky change per transaction. Do not combine a quick metadata change with a slow step (backfill, validation, index build) in one transaction: the quick step's ACCESS EXCLUSIVE lock is held until commit.
- Use expand/contract for anything clients depend on (columns, types, names): add the new form, deploy code that handles both, backfill, switch, remove the old form in a later release.
- Try the migration on a copy with production-like size first and time each step.

## Why "Instant" DDL Causes Outages

Most `ALTER TABLE` forms need an ACCESS EXCLUSIVE lock, which conflicts with every other lock, including the ACCESS SHARE lock that plain `SELECT`s take. Lock requests are queued in order: while the `ALTER TABLE` waits for a long-running transaction that has touched the table, every later query on that table queues behind the `ALTER TABLE`, even though they would not conflict with the long transaction. A metadata-only change that takes milliseconds can therefore stop all traffic to the table for as long as the oldest transaction stays open.

`lock_timeout` bounds the wait: the DDL gives up, the queue drains, and you retry later.

## Lock Timeout and Retry

```sql
-- Give up on the lock after 3 s instead of queueing. SET LOCAL keeps both
-- timeouts inside this transaction, so they cannot cancel later steps of the
-- migration (backfills, VALIDATE CONSTRAINT, concurrent index builds).
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
ALTER TABLE data.orders ADD COLUMN note text;
COMMIT;
-- On "canceling statement due to lock timeout" (SQLSTATE 55P03): wait, retry
```

A session-level `SET statement_timeout` stays in force for everything the migration runs afterwards; a 30 s limit aborts a backfill batch or a `VALIDATE CONSTRAINT` on a large table halfway. Scope it with `SET LOCAL`, or `RESET` it before the slow steps.

Retry inside the database when the change is a single statement (each attempt is rolled back to the block's savepoint):

```sql
DO $$
DECLARE
    l_attempt integer := 0;
BEGIN
    LOOP
        BEGIN
            SET LOCAL lock_timeout = '2s';
            ALTER TABLE data.orders ADD COLUMN IF NOT EXISTS source text;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN
            l_attempt := l_attempt + 1;
            IF l_attempt >= 10 THEN
                RAISE;  -- give up and report
            END IF;
            PERFORM pg_sleep(random() * least(30, 2 ^ l_attempt));  -- backoff with jitter
        END;
    END LOOP;
END;
$$;
```

Migration tools can do the same per statement; whatever retries, it must not hold earlier locks while it waits.

## What Each Operation Locks

| Operation | Lock | Cost | Safer way |
|---|---|---|---|
| `ADD COLUMN` without default, or with a constant (non-volatile) default | ACCESS EXCLUSIVE | Metadata only | Fine with `lock_timeout` |
| `ADD COLUMN` with a volatile default (`clock_timestamp()`, `gen_random_uuid()`), a stored generated column, an identity column, or a domain with constraints | ACCESS EXCLUSIVE | Rewrites table and indexes | Add a nullable column, set the default for new rows, backfill in batches. Virtual generated columns (18+) never rewrite |
| `DROP COLUMN` | ACCESS EXCLUSIVE | Metadata only (space is reused after later updates or rewrites) | Stop using it in code first |
| `ALTER COLUMN TYPE` | ACCESS EXCLUSIVE | Rewrite and index rebuild, except binary-coercible changes such as `varchar(n)` to `text` or a larger `n`. `timestamp` to `timestamptz` keeps the table when the session `TimeZone` is `UTC`, but still rebuilds indexes on the column | New column, dual writes, backfill, swap |
| `SET NOT NULL` | ACCESS EXCLUSIVE | Full scan, unless a valid `CHECK (col IS NOT NULL)` exists (12+) | [Recipe below](#not-null-on-a-large-table) |
| `ADD CONSTRAINT ... CHECK` | ACCESS EXCLUSIVE | Full scan | `NOT VALID`, then `VALIDATE CONSTRAINT` (SHARE UPDATE EXCLUSIVE) |
| `ADD CONSTRAINT ... FOREIGN KEY` | SHARE ROW EXCLUSIVE on both tables | Full scan | `NOT VALID`, then `VALIDATE` (SHARE UPDATE EXCLUSIVE, ROW SHARE on the referenced table). On a partitioned referencing table `NOT VALID` needs 18+ |
| `ADD PRIMARY KEY` / `UNIQUE` | ACCESS EXCLUSIVE | Builds the index under the lock | `CREATE UNIQUE INDEX CONCURRENTLY`, then `ADD CONSTRAINT ... USING INDEX` |
| `CREATE INDEX` | SHARE (blocks writes) | Full build | `CREATE INDEX CONCURRENTLY` (SHARE UPDATE EXCLUSIVE); on a partitioned table see [the recipe](#index-on-a-partitioned-table) |
| `DROP INDEX` | ACCESS EXCLUSIVE | Quick | `DROP INDEX CONCURRENTLY` |
| `REINDEX` | Blocks writes; ACCESS EXCLUSIVE on the index | Full build | `REINDEX ... CONCURRENTLY` |
| `RENAME` table or column | ACCESS EXCLUSIVE | Metadata only, but breaks deployed code | Expand/contract, or a view with the old name during the transition |
| `CREATE TRIGGER` | SHARE ROW EXCLUSIVE | Quick | Fine with `lock_timeout` |
| `ALTER TABLE ... SET (fillfactor, autovacuum_...)` | SHARE UPDATE EXCLUSIVE | Quick | Fine |
| `ATTACH PARTITION` | SHARE UPDATE EXCLUSIVE on the parent; ACCESS EXCLUSIVE on the new partition and the default partition | Scans the new partition (and the default one) | Add a `CHECK` that matches the bounds first; [partitioning.md](partitioning.md) |
| `DETACH PARTITION` | ACCESS EXCLUSIVE on parent and partition | Quick | `DETACH PARTITION ... CONCURRENTLY` (14+, not in a transaction block) |
| `VACUUM FULL`, `CLUSTER`, `REPACK` | ACCESS EXCLUSIVE | Rewrites the table | `REPACK (CONCURRENTLY)` (19+) or pg_repack; [vacuum-maintenance.md](vacuum-maintenance.md) |

Lock conflict rules: [transaction-patterns.md](transaction-patterns.md#table-level-locks).

## Recipes

### Column with a Default for Existing Rows

```sql
-- Constant default: metadata only since PostgreSQL 11, existing rows read it
SET lock_timeout = '3s';
ALTER TABLE data.orders ADD COLUMN currency text NOT NULL DEFAULT 'EUR';

-- Volatile value per row: add nullable, default for new rows, backfill in batches
ALTER TABLE data.orders ADD COLUMN public_id uuid;
ALTER TABLE data.orders ALTER COLUMN public_id SET DEFAULT gen_random_uuid();
```

```sql
-- Backfill in batches: each statement is its own short transaction.
-- Repeat until it reports UPDATE 0 (from the deploy tool or a procedure with COMMIT)
UPDATE data.orders
SET public_id = gen_random_uuid()
WHERE id IN (
    SELECT id FROM data.orders
    WHERE public_id IS NULL
    LIMIT 5000
    FOR UPDATE SKIP LOCKED
);
```

### NOT NULL on a Large Table

```sql
SET lock_timeout = '3s';

-- 1. Brief ACCESS EXCLUSIVE, no scan; new rows are checked from now on
ALTER TABLE data.orders
    ADD CONSTRAINT orders_public_id_nn_ck CHECK (public_id IS NOT NULL) NOT VALID;

-- 2. Scan without blocking reads or writes (SHARE UPDATE EXCLUSIVE)
ALTER TABLE data.orders VALIDATE CONSTRAINT orders_public_id_nn_ck;

-- 3. 12+: the valid CHECK lets SET NOT NULL skip its scan; then drop the CHECK
ALTER TABLE data.orders ALTER COLUMN public_id SET NOT NULL;
ALTER TABLE data.orders DROP CONSTRAINT orders_public_id_nn_ck;

-- PostgreSQL 18+ alternative: NOT NULL itself can be NOT VALID
-- ALTER TABLE data.orders ADD CONSTRAINT orders_public_id_not_null NOT NULL public_id NOT VALID;
-- ALTER TABLE data.orders VALIDATE CONSTRAINT orders_public_id_not_null;
```

### Foreign Key

```sql
-- 1. Index the referencing column. A concurrent build waits for every older
--    transaction, so no lock timeout; not inside a transaction block.
SET lock_timeout = 0;
CREATE INDEX CONCURRENTLY orders_customer_id_idx ON data.orders (customer_id);

-- 2. Brief SHARE ROW EXCLUSIVE on both tables, no scan
SET lock_timeout = '3s';
ALTER TABLE data.orders
    ADD CONSTRAINT orders_customer_id_fkey
    FOREIGN KEY (customer_id) REFERENCES data.customers (id) NOT VALID;

-- 3. Scan without blocking writes
ALTER TABLE data.orders VALIDATE CONSTRAINT orders_customer_id_fkey;
```

`NOT VALID` foreign keys on a partitioned referencing table need PostgreSQL 18; before 18 the command fails, so add the constraint to each partition (`NOT VALID`, then `VALIDATE`) and then to the parent, which can use the validated partition constraints.

### Retrying a Failed Concurrent Build

A concurrent build that is cancelled (lock or statement timeout, `pg_cancel_backend`, a duplicate key in a unique build, a deadlock) leaves an INVALID index behind: queries ignore it, writes still maintain it, and `CREATE INDEX ... IF NOT EXISTS` skips it. Drop it concurrently and build again. In psql, the same steps as an idempotent script:

```sql
SET lock_timeout = 0;

-- Drop the index only if it exists and is invalid ...
SELECT format('DROP INDEX CONCURRENTLY %s', i.indexrelid::regclass)
FROM pg_index AS i
WHERE i.indexrelid = to_regclass('data.orders_customer_id_idx')
  AND NOT i.indisvalid
\gexec

-- ... and build it only if it does not exist (now)
SELECT 'CREATE INDEX CONCURRENTLY orders_customer_id_idx ON data.orders (customer_id)'
WHERE to_regclass('data.orders_customer_id_idx') IS NULL
\gexec
```

A failed `REINDEX ... CONCURRENTLY` leaves an invalid copy named `<index>_ccnew` (drop it); see [vacuum-maintenance.md](vacuum-maintenance.md#index-audits).

### Unique Constraint or Primary Key

```sql
SET lock_timeout = 0;
CREATE UNIQUE INDEX CONCURRENTLY orders_public_id_key ON data.orders (public_id);

-- A failed build (for example a duplicate) leaves an INVALID index behind:
-- check, drop, retry as above
SELECT indexrelid::regclass AS index_name
FROM pg_index
WHERE NOT indisvalid AND indrelid = 'data.orders'::regclass;

SET lock_timeout = '3s';
ALTER TABLE data.orders
    ADD CONSTRAINT orders_public_id_key UNIQUE USING INDEX orders_public_id_key;
-- For PRIMARY KEY ... USING INDEX the columns must already be NOT NULL,
-- otherwise the command scans the table to set it
```

### Index on a Partitioned Table

`CREATE INDEX CONCURRENTLY` fails on a partitioned table. Create the parent index with `ON ONLY` (it stays invalid and holds no data), build each partition's index concurrently, then attach it; the parent index becomes valid when every partition has one attached.

```sql
-- Brief SHARE lock on the parent only; no partition is scanned
SET lock_timeout = '3s';
CREATE INDEX events_created_at_idx ON ONLY data.events (created_at);

-- One concurrent build per partition
SET lock_timeout = 0;
CREATE INDEX CONCURRENTLY events_2025_created_at_idx ON data.events_2025 (created_at);
CREATE INDEX CONCURRENTLY events_2026_created_at_idx ON data.events_2026 (created_at);

SET lock_timeout = '3s';
ALTER INDEX data.events_created_at_idx ATTACH PARTITION data.events_2025_created_at_idx;
ALTER INDEX data.events_created_at_idx ATTACH PARTITION data.events_2026_created_at_idx;

SELECT indisvalid FROM pg_index WHERE indexrelid = 'data.events_created_at_idx'::regclass;
```

### Changing a Column Type

Binary-coercible changes (`varchar(n)` to `text`, a larger `varchar(n)`, `text` to `varchar` without a limit) need no rewrite. `timestamp` to `timestamptz` keeps the table only when the session `TimeZone` is `UTC` (indexes on the column are still rebuilt); in any other time zone it rewrites. Anything else (`integer` to `bigint`, `text` to `jsonb`) rewrites the table and its indexes under ACCESS EXCLUSIVE. Expand/contract instead:

1. Add the new column (`ADD COLUMN total_cents bigint`).
2. Keep it in sync for new writes: dual writes in the application, or a `BEFORE INSERT OR UPDATE` trigger.
3. Backfill old rows in batches.
4. Add constraints with `NOT VALID` + `VALIDATE`, and indexes `CONCURRENTLY`.
5. Switch reads, then writes, to the new column; deploy.
6. Drop the trigger and the old column in a later release.

Worked example with a sync trigger: [migrations.md](migrations.md#changing-column-type).

## Before You Run It

```sql
-- Long transactions and sessions that would make the DDL wait
SELECT pid, state, now() - xact_start AS xact_age, wait_event_type, left(query, 80) AS query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
  AND backend_type = 'client backend'
  AND pid <> pg_backend_pid()
ORDER BY xact_start
LIMIT 10;

-- Size of what a rewrite or scan would touch
SELECT pg_size_pretty(pg_total_relation_size('data.orders')) AS table_with_indexes;

-- Locks currently held on the table
SELECT l.pid, l.mode, l.granted, a.state, left(a.query, 60) AS query
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.relation = 'data.orders'::regclass;
```

- Run DDL when traffic is lowest, and watch `pg_stat_activity` for queued sessions (`wait_event_type = 'Lock'`) while it runs.
- Changes that need ACCESS EXCLUSIVE on a partitioned table lock every partition.
- After a rewrite or a type change, run `ANALYZE` on the table: the column statistics are gone.
- Logical replication does not replicate DDL: apply schema changes on subscribers first when adding columns, on the publisher first when dropping them.

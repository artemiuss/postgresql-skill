# Transactions, Isolation and Locking

How to keep concurrent writers correct: which isolation level to run at, when
to lock rows and how, what blocks what at the table level, how to avoid and
survive deadlocks and serialization failures, and how to keep transactions
short. How MVCC works underneath: [mvcc-transactions.md](mvcc-transactions.md).

The examples come from a warehouse: `data.stock` holds the quantity per item
and location, `data.transfers` records moves between locations.

Related: [queue-patterns.md](queue-patterns.md) (`SKIP LOCKED` workers),
[schema-change-safety.md](schema-change-safety.md) (DDL locks),
[monitoring-observability.md](monitoring-observability.md) (lock waits),
[connection-pooling.md](connection-pooling.md).

## Decisions in Brief

| Situation | Approach |
|---|---|
| Simple reads and single-statement writes | Default `READ COMMITTED`; write changes as one statement (`SET qty = qty - 3`) |
| Read, decide in application code, then write the same row | `SELECT ... FOR UPDATE`, or an optimistic version check |
| Several statements must see one consistent snapshot (reports, exports) | `REPEATABLE READ`, read-only if possible |
| Invariants across rows that no constraint can express | `SERIALIZABLE` with retries |
| One worker per job, many workers | `FOR UPDATE SKIP LOCKED` |
| Mutual exclusion for something that is not a row (a supplier's import) | Advisory lock |
| Any write path that can hit `40001` or `40P01` | Retry the whole transaction in the application |

Every transaction should be short: no user think-time, HTTP calls or message
publishing between `BEGIN` and `COMMIT`.

```sql
CREATE TABLE data.stock (
    item_sku     text    NOT NULL,
    location_id  integer NOT NULL,
    qty          integer NOT NULL CHECK (qty >= 0),
    version      integer NOT NULL DEFAULT 1,
    PRIMARY KEY (item_sku, location_id)
);

CREATE TABLE data.transfers (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_sku       text        NOT NULL,
    from_location  integer     NOT NULL,
    to_location    integer     NOT NULL,
    qty            integer     NOT NULL CHECK (qty > 0),
    created_at     timestamptz NOT NULL DEFAULT now()
);

INSERT INTO data.stock (item_sku, location_id, qty)
VALUES ('BOLT-M8', 1, 500), ('BOLT-M8', 2, 40), ('NUT-M8', 1, 800);
```

## Isolation Levels

PostgreSQL implements three levels. `READ UNCOMMITTED` is accepted and behaves
as `READ COMMITTED`; dirty reads never happen.

| Level | Snapshot | Anomalies still possible | On a conflicting update |
|---|---|---|---|
| `READ COMMITTED` (default) | New one per statement | Non-repeatable reads, phantoms, lost updates in read-modify-write code | Waits, then re-evaluates the row's new version |
| `REPEATABLE READ` | One per transaction, taken at its first statement (not at `BEGIN`) | Write skew (serialization anomalies) | Fails with `40001` if the row changed after the snapshot |
| `SERIALIZABLE` | Like repeatable read, plus dependency tracking | None: the result equals some serial order | Fails with `40001`, at any statement or at `COMMIT` |

The SQL standard permits phantoms at repeatable read; PostgreSQL's snapshot
prevents them.

```sql
-- For one transaction
BEGIN ISOLATION LEVEL REPEATABLE READ, READ ONLY;
SELECT sum(qty) FROM data.stock WHERE item_sku = 'BOLT-M8';
SELECT location_id, qty FROM data.stock WHERE item_sku = 'BOLT-M8';   -- same snapshot
COMMIT;

-- Default for a role (or a database); per session: SET default_transaction_isolation
ALTER ROLE app_user SET default_transaction_isolation = 'read committed';
```

**Read committed in practice.** Because each statement sees fresh data, a
single `UPDATE ... SET qty = qty - 3 WHERE ... AND qty >= 3` is safe: if
another transaction changed the row meanwhile, the update waits for it and then
re-checks the `WHERE` clause against the new version. Reading a value into the
application and writing back a computed one is not safe: two sessions read 40,
both write 37, and one decrement is lost.

**Serializable in practice.** It catches write skew, for example two sessions
that each check "the item is still stocked somewhere" and each remove the last
units from a different location. Costs: predicate-lock tracking (bounded by
`max_pred_locks_per_transaction`), more `40001` failures under contention, and
it is not available on hot standbys. Declare long read-only transactions
`SERIALIZABLE READ ONLY DEFERRABLE`: they wait once for a safe snapshot and then
cannot fail with a serialization error. Under serializable, unique (`23505`)
and exclusion (`23P01`) violations can also come from a race and are worth
retrying.

## Row Locks

Row locks are taken by `UPDATE` and `DELETE` and by `SELECT ... FOR <mode>`.
They last until the transaction ends; outside an explicit transaction that is
the end of the statement.

| Mode | Taken by | Conflicts with |
|---|---|---|
| `FOR UPDATE` | `DELETE`, `UPDATE` of a column in a unique index or primary key | All four modes |
| `FOR NO KEY UPDATE` | Other `UPDATE`s | `FOR SHARE`, `FOR NO KEY UPDATE`, `FOR UPDATE` |
| `FOR SHARE` | Explicit only | `FOR NO KEY UPDATE`, `FOR UPDATE` |
| `FOR KEY SHARE` | Foreign key checks on the referenced row | `FOR UPDATE` only |

So an ordinary `UPDATE` of a parent row does not block inserts of child rows
that reference it, but deleting the parent or changing its key does.

**Pessimistic: lock, decide, write.** For read-modify-write logic that cannot
be one statement:

```sql
BEGIN;
SET LOCAL lock_timeout = '2s';

SELECT qty FROM data.stock
WHERE item_sku = 'BOLT-M8' AND location_id = 2
FOR NO KEY UPDATE;          -- enough when the key does not change; FOR UPDATE also works

-- the application checks the quantity, then:
UPDATE data.stock SET qty = qty - 5
WHERE item_sku = 'BOLT-M8' AND location_id = 2;
COMMIT;
```

**Optimistic: no lock while the user thinks.** Read the row with its version,
let the user edit for minutes, then write only if nobody else changed it:

```sql
PREPARE save_stock_count(text, integer, integer, integer) AS
UPDATE data.stock
SET    qty = $3, version = version + 1
WHERE  item_sku = $1 AND location_id = $2
  AND  version = $4                  -- the version the user started from
RETURNING version;

EXECUTE save_stock_count('NUT-M8', 1, 790, 1);   -- returns 2
EXECUTE save_stock_count('NUT-M8', 1, 780, 1);   -- returns no row: someone saved first
```

**Do not wait at all:**

- `FOR UPDATE NOWAIT` raises `55P03` (lock_not_available) at once if the row is
  locked; use it where waiting is pointless, such as a second click on the same
  button.
- `FOR UPDATE SKIP LOCKED` silently leaves locked rows out. It is meant for work
  queues, where any free row will do, not for reading consistent data.

## Table-Level Locks

Every statement takes a table-level lock; most conflict only with schema
changes. A lock request waits behind every earlier conflicting request in the
queue, so one `ALTER TABLE` waiting behind a long `SELECT` blocks all later
queries on that table, even plain reads. Set `lock_timeout` for DDL and retry
([schema-change-safety.md](schema-change-safety.md)).

| Mode | Typical statements | Conflicts with |
|---|---|---|
| `ACCESS SHARE` | `SELECT` | `ACCESS EXCLUSIVE` |
| `ROW SHARE` | `SELECT ... FOR UPDATE/SHARE` | `EXCLUSIVE`, `ACCESS EXCLUSIVE` |
| `ROW EXCLUSIVE` | `INSERT`, `UPDATE`, `DELETE`, `MERGE` | `SHARE` and stronger |
| `SHARE UPDATE EXCLUSIVE` | `VACUUM`, `ANALYZE`, `CREATE INDEX CONCURRENTLY`, `VALIDATE CONSTRAINT` | Itself, `SHARE` and stronger |
| `SHARE` | `CREATE INDEX` | `ROW EXCLUSIVE`, `SHARE UPDATE EXCLUSIVE`, `SHARE ROW EXCLUSIVE` and stronger |
| `SHARE ROW EXCLUSIVE` | `CREATE TRIGGER`, adding a foreign key | Everything except `ACCESS SHARE` and `ROW SHARE` |
| `EXCLUSIVE` | `REFRESH MATERIALIZED VIEW CONCURRENTLY` | Everything except `ACCESS SHARE` |
| `ACCESS EXCLUSIVE` | Most `ALTER TABLE`, `DROP`, `TRUNCATE`, `VACUUM FULL`, `CLUSTER`, non-concurrent `REINDEX` | Everything |

`LOCK TABLE` takes one explicitly and works only inside a transaction block.
It is rarely needed; one use is `SHARE` mode, which stops writers but not
readers until commit, for example while a stocktake is recorded:

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
LOCK TABLE data.stock IN SHARE MODE;          -- writers wait, readers continue
SELECT item_sku, sum(qty) AS on_hand
FROM data.stock
GROUP BY item_sku;                            -- cannot change before COMMIT
COMMIT;
```

## Deadlocks

Two transactions that each hold a lock the other needs would wait forever.
After `deadlock_timeout` (default 1s) PostgreSQL checks for a cycle and aborts
one of them with `40P01` (deadlock_detected); the server log names both
statements. Prevention:

1. **Lock in a consistent order.** A transfer touches two stock rows; lock
   them sorted by key, whatever the direction of the transfer.
2. **Lock up front** with one `SELECT ... FOR UPDATE` before the updates,
   instead of acquiring locks one by one as the logic proceeds.
3. **Keep transactions short** so the window for a cycle is small.
4. **Retry `40P01`** like a serialization failure.

```sql
CREATE PROCEDURE api.transfer_stock(in_sku text, in_from integer, in_to integer, in_qty integer)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
BEGIN
    -- Both rows, always in location order: two opposite transfers cannot deadlock
    PERFORM 1 FROM data.stock
    WHERE item_sku = in_sku AND location_id IN (in_from, in_to)
    ORDER BY location_id
    FOR NO KEY UPDATE;

    UPDATE data.stock SET qty = qty - in_qty
    WHERE item_sku = in_sku AND location_id = in_from;      -- CHECK (qty >= 0) rejects overdraws
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no stock of % at location %', in_sku, in_from
            USING ERRCODE = 'U6001';             -- own class, not P0002 (no_data_found)
    END IF;

    INSERT INTO data.stock AS s (item_sku, location_id, qty)
    VALUES (in_sku, in_to, in_qty)
    ON CONFLICT (item_sku, location_id) DO UPDATE SET qty = s.qty + EXCLUDED.qty;

    INSERT INTO data.transfers (item_sku, from_location, to_location, qty)
    VALUES (in_sku, in_from, in_to, in_qty);
END;
$$;

REVOKE EXECUTE ON PROCEDURE api.transfer_stock(text, integer, integer, integer) FROM PUBLIC;
GRANT EXECUTE ON PROCEDURE api.transfer_stock(text, integer, integer, integer) TO app_user;

CALL api.transfer_stock('BOLT-M8', 1, 2, 25);
CALL api.transfer_stock('NUT-M8', 1, 3, 100);   -- creates the stock row at location 3
CALL api.transfer_stock('NUT-M8', 9, 1, 5);     -- ERROR U6001: no stock of NUT-M8 at location 9
```

The locking `SELECT` locks only rows that exist; a destination that has no
stock row yet is created by the upsert, which waits on the unique index if
another transaction inserts it at the same time.

## Retrying Failed Transactions

Retry the whole transaction, including the reads and the application logic
that decided what to write, when it fails with:

- `40001` serialization_failure (repeatable read, serializable),
- `40P01` deadlock_detected,
- under serializable, also `23505`/`23P01` when the conflict comes from a race.

A retry inside the same transaction (for example in a PL/pgSQL exception
handler) cannot work: the transaction keeps its snapshot and the conflict
repeats. Use a small attempt limit with exponential backoff and jitter:

```python
import random, time
from psycopg import errors

RETRY = (errors.SerializationFailure, errors.DeadlockDetected)

def in_transaction(conn, work, attempts=5):
    # conn in autocommit mode, so conn.transaction() issues BEGIN and COMMIT
    for n in range(attempts):
        try:
            with conn.transaction():
                return work(conn)
        except RETRY:
            if n == attempts - 1:
                raise
            time.sleep(random.uniform(0, 0.02 * 2 ** n))
```

Make the work idempotent or keep side effects (e-mails, API calls) out of the
retried block, for example by writing an outbox row in the same transaction
([queue-patterns.md](queue-patterns.md)).

## Advisory Locks

Locks on application-defined numbers, for resources that are not one row:
"only one import per supplier at a time", "one scheduler instance".

| Function | Released |
|---|---|
| `pg_advisory_xact_lock(key)` | At the end of the transaction (preferred) |
| `pg_try_advisory_xact_lock(key)` | Same, but returns `false` instead of waiting |
| `pg_advisory_lock(key)` / `pg_advisory_unlock(key)` | Explicitly, or when the session ends |

Keys are one `bigint` or two `integer`s and are shared by the whole database.
Derive them from a namespaced string with `hashtextextended()`, which returns
64 bits, so collisions are unlikely:

```sql
BEGIN;
SELECT pg_try_advisory_xact_lock(hashtextextended('stock-import:supplier:4711', 0)) AS got_lock;
-- got_lock = false: another import for this supplier is running; skip or retry later
COMMIT;
```

Session-level advisory locks outlive the transaction and belong to the
connection. Behind a transaction-mode pooler (PgBouncer) the next transaction
may run on another server connection, so the unlock reaches the wrong session
and the lock leaks. Use the `_xact_` variants there. Held advisory locks
appear in `pg_locks` with `locktype = 'advisory'`.

## Errors Inside a Transaction and Savepoints

After any error the transaction is aborted: every further statement fails
with `25P02` until `ROLLBACK`. A savepoint marks a point to roll back to
without losing the earlier work:

```sql
BEGIN;
INSERT INTO data.transfers (item_sku, from_location, to_location, qty)
VALUES ('NUT-M8', 1, 2, 10);

SAVEPOINT optional_adjustment;
UPDATE data.stock SET qty = qty - 10000                 -- violates CHECK (qty >= 0)
WHERE item_sku = 'NUT-M8' AND location_id = 1;
ROLLBACK TO SAVEPOINT optional_adjustment;              -- the transfer row survives

COMMIT;
```

psql's `\set ON_ERROR_ROLLBACK interactive` wraps each statement in a savepoint
in interactive sessions. In PL/pgSQL, `SAVEPOINT` is not allowed; a
`BEGIN ... EXCEPTION ... END` block plays its role: when the handler runs, the
block's changes are undone.

```sql
CREATE FUNCTION private.apply_counts(in_counts jsonb)
RETURNS integer
LANGUAGE plpgsql
AS $$
DECLARE
    r_count   record;
    l_failed  integer := 0;
BEGIN
    FOR r_count IN
        SELECT * FROM jsonb_to_recordset(in_counts) AS x(sku text, loc integer, qty integer)
    LOOP
        BEGIN                                   -- subtransaction per item
            UPDATE data.stock SET qty = r_count.qty, version = version + 1
            WHERE item_sku = r_count.sku AND location_id = r_count.loc;
        EXCEPTION WHEN check_violation THEN
            l_failed := l_failed + 1;           -- this item is undone, the rest continue
        END;
    END LOOP;
    RETURN l_failed;
END;
$$;

SELECT private.apply_counts('[{"sku": "BOLT-M8", "loc": 1, "qty": 480},
                              {"sku": "NUT-M8",  "loc": 1, "qty": -5}]');   -- returns 1
```

Each exception block that writes uses a subtransaction ID. Past 64
subtransactions in one transaction the per-backend cache overflows, and other
sessions (and standbys) must look up `pg_subtrans` to check visibility, which
can slow the whole server. Validate input before the loop where possible and
keep batches moderate.

## Long Transactions

An open transaction, even an idle one, holds its locks and keeps its snapshot
alive: vacuum cannot remove rows that died after it started, in any table of
the database, so tables and indexes bloat. Guard rails:

```sql
ALTER ROLE app_user SET idle_in_transaction_session_timeout = '2min';
ALTER ROLE app_user SET statement_timeout = '30s';
-- 17+: cap the whole transaction, including the time between statements
-- ALTER ROLE app_user SET transaction_timeout = '10min';
```

Large data changes run as a procedure that commits per batch. Transaction
control works only when the procedure is `CALL`ed outside an explicit
transaction block:

```sql
CREATE PROCEDURE private.purge_old_transfers(in_before timestamptz, in_batch integer DEFAULT 5000)
LANGUAGE plpgsql
AS $$
DECLARE
    l_rows integer;
BEGIN
    LOOP
        DELETE FROM data.transfers
        WHERE id IN (SELECT id FROM data.transfers
                     WHERE created_at < in_before
                     ORDER BY id
                     LIMIT in_batch);
        GET DIAGNOSTICS l_rows = ROW_COUNT;
        EXIT WHEN l_rows = 0;
        COMMIT;                     -- releases locks and lets vacuum proceed
    END LOOP;
END;
$$;

CALL private.purge_old_transfers(now() - interval '2 years');
```

Find long and idle transactions in `pg_stat_activity` (`xact_start`, `state`)
as shown in [monitoring-observability.md](monitoring-observability.md).
`pg_cancel_backend(pid)` cancels only the running statement; an `idle in
transaction` session needs `pg_terminate_backend(pid)`, which rolls its work
back (ask first).

## Two-Phase Commit

`PREPARE TRANSACTION 'id'` persists a transaction so that a coordinator can
later `COMMIT PREPARED` or `ROLLBACK PREPARED` it, even after a restart. It
needs `max_prepared_transactions > 0` (default 0; changing it requires a
restart). A prepared transaction that nobody finishes keeps its locks and
holds back vacuum indefinitely: monitor `pg_prepared_xacts`. Most applications
are better served by an outbox table and idempotent consumers than by 2PC.

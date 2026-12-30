# Bulk Loading, Upserts and Batched Changes

Moving many rows in or out, or changing many rows, without long locks,
huge transactions or replication lag. Related: [schema-change-safety.md](schema-change-safety.md)
(backfills during migrations), [vacuum-maintenance.md](vacuum-maintenance.md)
(the dead rows big updates leave), [transaction-patterns.md](transaction-patterns.md),
[queue-patterns.md](queue-patterns.md) (`SKIP LOCKED` workers).

## Choosing a Method

| Task | Use | Avoid |
|---|---|---|
| Load a file or stream | `COPY ... FROM STDIN` (driver) or psql `\copy` | Row-by-row `INSERT` in autocommit |
| Insert a batch from application code | One `INSERT ... SELECT FROM unnest($1::t[], $2::t[], ...)` | Building SQL text with values; thousands of single-row statements |
| Insert or update by a unique key | `INSERT ... ON CONFLICT` | Check-then-insert (races) |
| Sync a table with a source (insert, update, delete) | Staging table + `MERGE` (15+) | Deleting everything and reloading in place |
| Change or delete millions of rows | Batches of a few thousand rows, committed one by one | One giant `UPDATE`/`DELETE` |
| Empty a table | `TRUNCATE` | `DELETE` without `WHERE` |

## COPY

`COPY` is the fastest way in and out. Where the data lives decides the form:

- `COPY t FROM STDIN` / `COPY t TO STDOUT`: data travels over the client
  connection. Every driver supports it (psycopg `cursor.copy()`, JDBC
  `CopyManager`, node-pg-copy-streams). psql's `\copy` wraps it for local files.
- `COPY t FROM '/path'`: the **server** process reads a file on the database
  host. Needs superuser or `pg_read_server_files` (`pg_write_server_files`
  for `TO`, `pg_execute_server_program` for `PROGRAM`).

```sql
CREATE TABLE data.catalog_items (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    gtin         text NOT NULL UNIQUE,
    title        text NOT NULL,
    unit_price   numeric(10,2) NOT NULL CHECK (unit_price >= 0),
    discontinued boolean NOT NULL DEFAULT false,
    refreshed_at timestamptz NOT NULL DEFAULT now()
);

COPY data.catalog_items (gtin, title, unit_price) FROM STDIN WITH (FORMAT csv, HEADER true);
gtin,title,unit_price
04012345000017,Rye bread 500 g,2.49
04012345000024,Oat drink 1 l,1.89
\.
```

Useful options:

| Option | Since | Effect |
|---|---|---|
| `HEADER MATCH` | 15 | Fail unless the header names match the column list |
| `FORCE_NULL (col)`, `FORCE_NOT_NULL (col)` | | CSV: treat quoted empty strings as `NULL`, or never as `NULL` |
| `WHERE condition` | 12 | Load only matching rows |
| `DEFAULT 'marker'` | 16 | Input equal to the marker gets the column default |
| `ON_ERROR ignore` | 17 | Skip rows with malformed values for a column's type instead of failing |
| `LOG_VERBOSITY verbose` | 17 | Report each skipped row |
| `REJECT_LIMIT n` | 18 | With `ON_ERROR ignore`: fail once more than n rows are skipped |
| `FREEZE` | | Load rows already frozen; table must be created or truncated in the same transaction |

`ON_ERROR ignore` only covers conversion errors; constraint violations
(unique, check, foreign key) still abort the whole `COPY`. For dirty input,
load into an all-`text` staging table, then validate with SQL.

```sql
-- PostgreSQL 17+: skip rows whose price is not a number
COPY data.catalog_items (gtin, title, unit_price) FROM STDIN
    WITH (FORMAT csv, ON_ERROR ignore, LOG_VERBOSITY verbose);
04012345000031,Sea salt 250 g,0.99
04012345000048,Espresso beans 1 kg,n/a
\.
```

### Making Large Loads Faster

- Load into a table without secondary indexes, then build them
  (`maintenance_work_mem` per session helps); for an existing table, measure
  first: rebuilding indexes on a large table can cost more than it saves.
- Foreign keys are checked per row; a load into a new table can add them
  afterwards with `NOT VALID` then `VALIDATE CONSTRAINT`.
- A table created or truncated in the same transaction as the `COPY` skips
  WAL when `wal_level = minimal` (no replication) and allows `FREEZE`.
- `UNLOGGED` tables skip WAL entirely, are emptied after a crash and are not
  replicated. Good for scratch data; `ALTER TABLE ... SET LOGGED` later
  rewrites the table and writes all of it to WAL.
- Run `ANALYZE` afterwards; autovacuum gets there eventually, but the first
  queries after a load otherwise plan with empty statistics.

## Batch Inserts from Application Code

Send arrays, one per column, as parameters. The statement text stays the same
for any batch size (one prepared plan), and there is no limit like the 65535
bind parameters of a multi-row `VALUES` list.

```sql
-- $1 text[], $2 text[], $3 numeric[]; shown with literals
INSERT INTO data.catalog_items (gtin, title, unit_price)
SELECT *
FROM unnest(ARRAY['04012345000055', '04012345000062'],
            ARRAY['Lentils 500 g', 'Tomato passata'],
            ARRAY[1.29, 0.79]::numeric[]);

-- Rows as a JSON array, for clients that find arrays awkward
INSERT INTO data.catalog_items (gtin, title, unit_price)
SELECT r.gtin, r.title, r.unit_price
FROM jsonb_to_recordset('[{"gtin": "04012345000079", "title": "Rice 1 kg", "unit_price": 2.10}]')
     AS r(gtin text, title text, unit_price numeric);
```

Commit every few thousand to tens of thousands of rows rather than one row
or one million at a time: per-commit overhead dominates the first, lock
duration, WAL bursts and replica lag the second.

## Upserts with ON CONFLICT

```sql
-- Insert, or update the existing row with the same gtin; skip rows that
-- would not change, so they create no new row version and no WAL
INSERT INTO data.catalog_items AS c (gtin, title, unit_price)
SELECT * FROM unnest(ARRAY['04012345000017', '04012345000086'],
                     ARRAY['Rye bread 500 g', 'Buckwheat 1 kg'],
                     ARRAY[2.59, 3.40]::numeric[])
ON CONFLICT (gtin) DO UPDATE
    SET title = excluded.title,
        unit_price = excluded.unit_price,
        refreshed_at = now()
    WHERE (c.title, c.unit_price) IS DISTINCT FROM (excluded.title, excluded.unit_price);

-- Only add new keys
INSERT INTO data.catalog_items (gtin, title, unit_price)
VALUES ('04012345000017', 'ignored', 0)
ON CONFLICT (gtin) DO NOTHING;
```

Rules:

- The conflict target needs a unique index or constraint matching it
  exactly (for a partial unique index, repeat its `WHERE` after the column list).
- One statement cannot touch the same row twice: duplicate keys within the
  input raise `ON CONFLICT DO UPDATE command cannot affect row a second
  time`. Deduplicate first (`SELECT DISTINCT ON (gtin) ... ORDER BY gtin, <newest first>`).
- `ON CONFLICT` is safe under concurrency: it never fails with a unique
  violation on its own target and never loses an update.
- Identity and sequence values are consumed even for rows that end up as
  updates; expect gaps.
- To tell inserted from updated rows, PostgreSQL 18 lets `RETURNING` read
  `old` and `new`: `old` is all `NULL` for an insert. Before 18, the common
  trick `RETURNING (xmax = 0) AS inserted` relies on an implementation
  detail.

```sql
-- PostgreSQL 18+
INSERT INTO data.catalog_items AS c (gtin, title, unit_price)
VALUES ('04012345000086', 'Buckwheat 1 kg', 3.25), ('04012345000093', 'Millet 500 g', 1.75)
ON CONFLICT (gtin) DO UPDATE SET unit_price = excluded.unit_price
RETURNING new.gtin, old.unit_price AS old_price, new.unit_price AS new_price,
          old.id IS NULL AS inserted;
```

## Syncing from a Staging Table with MERGE

`MERGE` (15+) can insert, update and delete in one statement, driven by a
join. Since 17 it also supports `RETURNING` (with `merge_action()`) and
`WHEN NOT MATCHED BY SOURCE` for rows missing from the source.

```sql
-- Staging data can be regenerated from the feed: UNLOGGED skips WAL
CREATE UNLOGGED TABLE data.supplier_feed (gtin text PRIMARY KEY, title text, unit_price numeric(10,2));
INSERT INTO data.supplier_feed VALUES
    ('04012345000017', 'Rye bread 500 g', 2.59),
    ('04012345000099', 'Chickpeas 400 g', 0.95);

MERGE INTO data.catalog_items AS c
USING data.supplier_feed AS f ON c.gtin = f.gtin
WHEN MATCHED AND (c.title, c.unit_price) IS DISTINCT FROM (f.title, f.unit_price) THEN
    UPDATE SET title = f.title, unit_price = f.unit_price, refreshed_at = now()
WHEN NOT MATCHED THEN
    INSERT (gtin, title, unit_price) VALUES (f.gtin, f.title, f.unit_price);
```

```sql
-- PostgreSQL 17+: also retire items the feed no longer lists, and report
MERGE INTO data.catalog_items AS c
USING data.supplier_feed AS f ON c.gtin = f.gtin
WHEN MATCHED THEN
    UPDATE SET unit_price = f.unit_price, discontinued = false
WHEN NOT MATCHED BY SOURCE AND NOT c.discontinued THEN
    UPDATE SET discontinued = true
WHEN NOT MATCHED THEN
    INSERT (gtin, title, unit_price) VALUES (f.gtin, f.title, f.unit_price)
RETURNING merge_action(), c.gtin, c.discontinued;
```

Unlike `ON CONFLICT`, `MERGE` does not handle concurrent inserts of the same
key: two sessions can both take the `NOT MATCHED` branch, and one fails with a
unique violation. Use it for batch jobs that own the table, or retry.

## Updating and Deleting Many Rows

A single statement over millions of rows holds its row locks until commit,
writes a burst of WAL that replicas must replay, and leaves all dead rows for
vacuum at once. Split it:

- Work in key order, a few thousand rows per batch, and commit each batch.
  A procedure can `COMMIT` between batches (11+) when it is called outside an
  explicit transaction block.
- Pick each batch by key range or with `LIMIT` in a subquery; `UPDATE` and
  `DELETE` have no `LIMIT` of their own.
- Add `FOR UPDATE SKIP LOCKED` to the batch query if application traffic
  updates the same rows, so the job never waits on them.
- Pause between batches if replicas lag, and make the job restartable: the
  `WHERE` clause should exclude rows already done.

```sql
CREATE TABLE data.page_clicks (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    page_path  text NOT NULL,
    clicked_at timestamptz NOT NULL
);
CREATE TABLE data.page_clicks_archive (LIKE data.page_clicks);
INSERT INTO data.page_clicks (page_path, clicked_at)
SELECT '/p/' || g % 50, now() - g * interval '1 hour' FROM generate_series(1, 20000) g;

CREATE PROCEDURE private.archive_clicks_before(in_cutoff timestamptz, in_batch integer DEFAULT 5000)
LANGUAGE plpgsql
AS $$
DECLARE
    l_moved integer;
BEGIN
    LOOP
        WITH batch AS (
            SELECT id FROM data.page_clicks
            WHERE clicked_at < in_cutoff
            ORDER BY id
            LIMIT in_batch
            FOR UPDATE SKIP LOCKED
        ), gone AS (
            DELETE FROM data.page_clicks p
            USING batch
            WHERE p.id = batch.id
            RETURNING p.*
        )
        INSERT INTO data.page_clicks_archive SELECT * FROM gone;

        GET DIAGNOSTICS l_moved = ROW_COUNT;
        EXIT WHEN l_moved = 0;
        COMMIT;
        -- PERFORM pg_sleep(0.1);   -- breathing room for replicas and vacuum
    END LOOP;
END;
$$;

CALL private.archive_clicks_before(now() - interval '400 days');
```

`DELETE ... RETURNING` feeding an `INSERT` moves rows atomically: a batch is
either archived and deleted, or neither. For time-ordered data that is
removed by age, partition by time and drop partitions instead
([time-series.md](time-series.md)).

**Updating from another table.** In `UPDATE t ... FROM s`, if several `s`
rows match one `t` row, one of them is used, unpredictably. Make the join
unique (aggregate or `DISTINCT ON` first).

## TRUNCATE

- Removes all rows at once without scanning, and returns the space
  immediately.
- Takes an `ACCESS EXCLUSIVE` lock: it waits for and then blocks every reader
  and writer of the table until the transaction ends.
- It is transactional: inside a transaction block, `ROLLBACK` restores the
  table. It is not MVCC-safe, though: transactions with an older snapshot see
  the table as empty afterwards.
- `RESTART IDENTITY` resets owned sequences; `CASCADE` also truncates tables
  that reference it with foreign keys. Without `CASCADE`, a referenced table
  cannot be truncated alone. Row-level `DELETE` triggers do not fire.

## Reading Large Results

Do not `SELECT` millions of rows into application memory at once; most
drivers buffer the full result by default.

- Paginate by key (`WHERE id > $last ORDER BY id LIMIT 10000`); each page
  is a fast index range scan and needs no open transaction.
- Or use a cursor (`DECLARE ... CURSOR`, then `FETCH 10000`), which keeps one
  snapshot for the whole read but holds a transaction open, delaying vacuum.
  Drivers expose this as server-side or named cursors.
- For exports, `COPY (SELECT ...) TO STDOUT` streams fastest.

```sql
BEGIN;
DECLARE recent_clicks CURSOR FOR
    SELECT id, page_path, clicked_at FROM data.page_clicks ORDER BY id;
FETCH 1000 FROM recent_clicks;
FETCH 1000 FROM recent_clicks;
CLOSE recent_clicks;
COMMIT;
```

## Errors in Row-by-Row Processing

When every row must be attempted and failures recorded, a PL/pgSQL
`BEGIN ... EXCEPTION` block per row isolates each failure: when the handler
runs, that block's changes are already rolled back, and the outer transaction
continues. Each such block is a subtransaction, which costs time and, at
high counts per transaction, shared-memory pressure; prefer validating in
SQL first and processing only rows that pass.

```sql
CREATE TABLE data.price_imports (gtin text, new_price text, failed_reason text);
INSERT INTO data.price_imports (gtin, new_price) VALUES
    ('04012345000017', '2.79'), ('04012345000024', 'free'), ('04012345000062', '-1');

DO $$
DECLARE
    r_import record;
BEGIN
    FOR r_import IN SELECT ctid AS row_ref, gtin, new_price FROM data.price_imports WHERE failed_reason IS NULL LOOP
        BEGIN
            UPDATE data.catalog_items SET unit_price = r_import.new_price::numeric WHERE gtin = r_import.gtin;
        EXCEPTION WHEN invalid_text_representation OR check_violation THEN
            UPDATE data.price_imports SET failed_reason = SQLERRM WHERE ctid = r_import.row_ref;
        END;
    END LOOP;
END;
$$;

SELECT gtin, new_price, failed_reason FROM data.price_imports;
```

## One Job at a Time

Use an advisory lock so overlapping schedules cannot run the same batch job
twice. The transaction-level form releases itself on commit or error; use the
session-level form (`pg_try_advisory_lock` / `pg_advisory_unlock`) only when
the job commits in between, and unlock in every exit path.

```sql
SELECT pg_try_advisory_xact_lock(hashtext('archive_clicks')) AS got_lock;
```

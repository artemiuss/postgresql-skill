# Partitioning

Declarative partitioning splits one logical table into child tables by a key.
It is a data-management tool first (drop a month in milliseconds instead of
deleting a billion rows) and a performance tool second (queries that filter
on the key skip partitions). Time-series specifics:
[time-series.md](time-series.md); lock-safe DDL in general:
[schema-change-safety.md](schema-change-safety.md).

## Should You Partition?

Partition when at least one of these is true:

- **Data is removed by age or by owner** in bulk (retention, tenant offboarding):
  `DROP`/`DETACH` of a partition replaces a huge `DELETE` and the vacuum work
  after it.
- **Most queries filter on one column** with a natural split (time, tenant,
  region) and the table is large enough that indexes no longer fit in memory.
- **Maintenance must stay bounded:** vacuum, index rebuilds and backups of
  cold partitions can be skipped or done once.

Do not partition because a table is "big" in the abstract. A well-indexed
table of a few hundred million rows is often faster unpartitioned, and
partitioning adds costs:

- Queries that do not filter on the key visit every partition: planning time,
  locks and memory grow with the partition count. Keep it in the hundreds to
  low thousands.
- Primary keys and unique constraints must include the partition key.
- Some DDL on the parent locks all partitions.

## Choosing the Method and Key

| Method | Rows go by | Fits | Pruning works for |
|---|---|---|---|
| `RANGE` | Ordered intervals `FROM (a) TO (b)`, upper bound exclusive | Time, sequential ids | `=`, `<`, `>`, `BETWEEN` on the key |
| `LIST` | Explicit values `IN (...)` | Regions, tenants, a small set of categories | `=`, `IN` |
| `HASH` | `hash(key) % MODULUS = REMAINDER` | Spreading write and vacuum load when no natural split exists | `=` only |

- The key should appear in the `WHERE` of most queries and in the rule for
  removing data.
- Avoid keys that change: an `UPDATE` of the key moves the row to another
  partition (a delete plus an insert).
- The key can be several columns or an expression, but queries must use the
  same expression to be pruned.
- Aim for partitions of similar size; a partition per day for a table that
  gets 1,000 rows a day is too fine.

## Range Partitioning by Time

```sql
CREATE TABLE data.meter_readings (
    meter_id bigint NOT NULL,
    read_at  timestamptz NOT NULL,
    kwh      numeric(10,3) NOT NULL,
    PRIMARY KEY (meter_id, read_at)          -- must include read_at
) PARTITION BY RANGE (read_at);

-- timestamptz bounds are interpreted in the session TimeZone when the
-- partition is created: give the offset explicitly
CREATE TABLE data.meter_readings_2025_01 PARTITION OF data.meter_readings
    FOR VALUES FROM ('2025-01-01 00:00+00') TO ('2025-02-01 00:00+00');
CREATE TABLE data.meter_readings_2025_02 PARTITION OF data.meter_readings
    FOR VALUES FROM ('2025-02-01 00:00+00') TO ('2025-03-01 00:00+00');
CREATE TABLE data.meter_readings_2025_03 PARTITION OF data.meter_readings
    FOR VALUES FROM ('2025-03-01 00:00+00') TO ('2025-04-01 00:00+00');

-- Defined on the parent: created on every partition, now and later
CREATE INDEX meter_readings_read_at_idx ON data.meter_readings (read_at);

INSERT INTO data.meter_readings (meter_id, read_at, kwh)
SELECT 1 + g % 50, timestamptz '2025-01-01 00:00+00' + g * interval '15 minutes', (g % 97) / 10.0
FROM generate_series(0, 8000) AS g;

ANALYZE data.meter_readings;
```

An insert with no matching partition fails (`no partition of relation ...
found for row`) unless a `DEFAULT` partition exists; see
[Default Partitions](#default-partitions) for why that is a mixed blessing.

## List and Hash

```sql
CREATE TABLE data.invoices (
    id           bigint GENERATED ALWAYS AS IDENTITY,
    country_code text NOT NULL,
    issued_on    date NOT NULL,
    amount       numeric(12,2) NOT NULL,
    -- issued_on too: some country partitions are split by date below, and
    -- a key must contain the partition keys of every level
    PRIMARY KEY (id, country_code, issued_on)
) PARTITION BY LIST (country_code);

CREATE TABLE data.invoices_nordic PARTITION OF data.invoices FOR VALUES IN ('NO', 'SE', 'DK', 'FI');
CREATE TABLE data.invoices_dach   PARTITION OF data.invoices FOR VALUES IN ('DE', 'AT', 'CH');
CREATE TABLE data.invoices_other  PARTITION OF data.invoices DEFAULT;

INSERT INTO data.invoices (country_code, issued_on, amount)
VALUES ('NO', '2025-02-03', 120.00), ('DE', '2025-02-04', 80.50), ('PT', '2025-02-05', 42.00);

-- Hash: eight partitions by conversation. The modulus cannot be changed in
-- place later, so start with enough partitions
CREATE TABLE data.chat_messages (
    conversation_id bigint NOT NULL,
    id              bigint GENERATED ALWAYS AS IDENTITY,
    sent_at         timestamptz NOT NULL DEFAULT now(),
    body            text NOT NULL,
    PRIMARY KEY (conversation_id, id)
) PARTITION BY HASH (conversation_id);

DO $$
BEGIN
    FOR i IN 0..7 LOOP
        EXECUTE format(
            'CREATE TABLE data.%I PARTITION OF data.chat_messages
                 FOR VALUES WITH (MODULUS 8, REMAINDER %s)',
            'chat_messages_p' || i, i);
    END LOOP;
END;
$$;
```

Identity columns: define them on the parent. Since 17 a table that has its own
identity column cannot be attached as a partition; drop the identity on the
table first (sequence defaults are fine).

### Two Levels

A partition can itself be partitioned, for example by country, then by year
for the large countries only:

```sql
CREATE TABLE data.invoices_uk PARTITION OF data.invoices
    FOR VALUES IN ('GB')
    PARTITION BY RANGE (issued_on);

CREATE TABLE data.invoices_uk_2025 PARTITION OF data.invoices_uk
    FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');

-- The DEFAULT partition must not hold GB rows at this point, or creating
-- invoices_uk fails
SELECT relid, parentrelid, isleaf, level
FROM pg_partition_tree('data.invoices');
```

## Locks of Partition DDL

| Operation | Lock on the parent | Lock on the partition | Notes |
|---|---|---|---|
| `CREATE TABLE ... PARTITION OF` | `ACCESS EXCLUSIVE` | (new table) | Blocks all queries on the parent briefly; also scans the default partition if one exists |
| `ATTACH PARTITION` | `SHARE UPDATE EXCLUSIVE` (12+) | `ACCESS EXCLUSIVE` on the attached table and on the default partition | Scans the table to check the bounds unless a `CHECK` constraint already proves them |
| `DETACH PARTITION` | `ACCESS EXCLUSIVE` | `ACCESS EXCLUSIVE` | |
| `DETACH PARTITION ... CONCURRENTLY` (14+) | `SHARE UPDATE EXCLUSIVE` | `SHARE UPDATE EXCLUSIVE`, then `ACCESS EXCLUSIVE` in the second phase, after waiting for all transactions using the parent | Runs as two transactions, so not in a transaction block; not allowed while a `DEFAULT` partition exists; if interrupted, finish with `... FINALIZE` |
| `DROP TABLE partition` | `ACCESS EXCLUSIVE` | `ACCESS EXCLUSIVE` | |
| `CREATE INDEX` on the parent | `SHARE` | `SHARE` on every partition | No `CONCURRENTLY` on a partitioned table; see below |

So the lock-friendly way to add a partition to a busy table is to create a
plain table, give it a `CHECK` constraint matching the bounds, and attach it.
Set `lock_timeout` for all of these, as in
[schema-change-safety.md](schema-change-safety.md).

```sql
-- Prepare April without touching the parent's lock queue
CREATE TABLE data.meter_readings_2025_04
    (LIKE data.meter_readings INCLUDING DEFAULTS INCLUDING CONSTRAINTS);
ALTER TABLE data.meter_readings_2025_04
    ADD CONSTRAINT meter_readings_2025_04_bounds_ck
    CHECK (read_at IS NOT NULL
           AND read_at >= '2025-04-01 00:00+00' AND read_at < '2025-05-01 00:00+00');

SET lock_timeout = '3s';
ALTER TABLE data.meter_readings ATTACH PARTITION data.meter_readings_2025_04
    FOR VALUES FROM ('2025-04-01 00:00+00') TO ('2025-05-01 00:00+00');
RESET lock_timeout;

-- The bound now implies the CHECK; it can go
ALTER TABLE data.meter_readings_2025_04 DROP CONSTRAINT meter_readings_2025_04_bounds_ck;
```

### Indexes Without a Long Lock

`CREATE INDEX` on the parent takes a `SHARE` lock on every partition, which
blocks writes for the whole build. Build per partition instead:

```sql
-- 1. An invalid index on the parent only (fast)
CREATE INDEX meter_readings_kwh_idx ON ONLY data.meter_readings (kwh);

-- 2. Each partition concurrently, then attach it to the parent index
CREATE INDEX CONCURRENTLY meter_readings_2025_01_kwh_idx ON data.meter_readings_2025_01 (kwh);
ALTER INDEX data.meter_readings_kwh_idx ATTACH PARTITION data.meter_readings_2025_01_kwh_idx;
CREATE INDEX CONCURRENTLY meter_readings_2025_02_kwh_idx ON data.meter_readings_2025_02 (kwh);
ALTER INDEX data.meter_readings_kwh_idx ATTACH PARTITION data.meter_readings_2025_02_kwh_idx;
CREATE INDEX CONCURRENTLY meter_readings_2025_03_kwh_idx ON data.meter_readings_2025_03 (kwh);
ALTER INDEX data.meter_readings_kwh_idx ATTACH PARTITION data.meter_readings_2025_03_kwh_idx;
CREATE INDEX CONCURRENTLY meter_readings_2025_04_kwh_idx ON data.meter_readings_2025_04 (kwh);
ALTER INDEX data.meter_readings_kwh_idx ATTACH PARTITION data.meter_readings_2025_04_kwh_idx;

-- 3. The parent index becomes valid once every partition has one attached
SELECT indisvalid FROM pg_index WHERE indexrelid = 'data.meter_readings_kwh_idx'::regclass;
```

An index created on one partition only (not attached to a parent index) is
legal too: a partial or special index for the hot partition.

## Keeping Partitions Ahead and Old Ones Gone

Create partitions well before they are needed (a missing partition means
failed inserts, or rows piling up in the default partition), and remove old
ones by detaching and dropping. Run both from a scheduler: pg_cron
(`cron.schedule_in_database(...)` when the jobs live in another database than
`cron.database_name`), an external cron, or the `pg_partman` extension, which
does all of this declaratively.

```sql
CREATE FUNCTION private.ensure_monthly_partitions(
    in_parent      regclass,
    in_months_ahead integer DEFAULT 3
)
RETURNS integer
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    l_schema  text;
    l_table   text;
    l_month   timestamp;      -- month start, UTC wall time
    l_name    text;
    l_created integer := 0;
BEGIN
    SELECT n.nspname, c.relname INTO l_schema, l_table
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = in_parent;

    FOR m IN 0..in_months_ahead LOOP
        l_month := date_trunc('month', now() AT TIME ZONE 'UTC') + make_interval(months => m);
        l_name  := l_table || to_char(l_month, '_YYYY_MM');
        IF to_regclass(format('%I.%I', l_schema, l_name)) IS NULL THEN
            EXECUTE format('CREATE TABLE %I.%I PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
                           l_schema, l_name, in_parent,
                           l_month AT TIME ZONE 'UTC',
                           (l_month + interval '1 month') AT TIME ZONE 'UTC');
            l_created := l_created + 1;
        END IF;
    END LOOP;
    RETURN l_created;
END;
$$;

SELECT private.ensure_monthly_partitions('data.meter_readings');
```

Retention by partition bounds, not by name:

```sql
CREATE FUNCTION private.drop_partitions_before(in_parent regclass, in_cutoff timestamptz)
RETURNS SETOF text
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT c.oid::regclass::text AS part,     -- name captured before the drop
               pg_get_expr(c.relpartbound, c.oid) AS bound
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = in_parent
    LOOP
        -- FOR VALUES FROM ('...') TO ('...'): drop when the upper bound is <= cutoff
        IF r.bound LIKE 'FOR VALUES FROM%'
           AND substring(r.bound FROM $re$TO \('([^']+)'\)$re$)::timestamptz <= in_cutoff THEN
            EXECUTE format('ALTER TABLE %s DETACH PARTITION %s', in_parent, r.part);
            EXECUTE format('DROP TABLE %s', r.part);
            RETURN NEXT r.part;
        END IF;
    END LOOP;
END;
$$;

SET lock_timeout = '3s';
SELECT * FROM private.drop_partitions_before('data.meter_readings', '2025-02-01 00:00+00');
RESET lock_timeout;
```

`DETACH ... CONCURRENTLY` avoids the `ACCESS EXCLUSIVE` lock on the parent but
cannot run inside a function (it needs to be outside a transaction block).
For archiving instead of dropping: detach, then `pg_dump -t` the table or move
it to cheaper storage (`ALTER TABLE ... SET TABLESPACE` rewrites it under an
`ACCESS EXCLUSIVE` lock).

## Default Partitions

A `DEFAULT` partition catches rows that fit no other partition. It turns a
failed insert into a silent problem:

- Creating or attaching a partition whose range already has rows in the
  default partition fails (`updated partition constraint for default
  partition ... would be violated`). Rows are not moved for you.
- Every new partition scans the default partition (under lock) to check this.
- `DETACH PARTITION ... CONCURRENTLY` is not allowed while it exists.

Use one only where unexpected keys are normal (the `LIST` example above), keep
it small, and alert when it holds rows. To split rows out of it:

```sql
INSERT INTO data.invoices (country_code, issued_on, amount)
VALUES ('ES', '2025-03-01', 99.00), ('PT', '2025-03-02', 12.00);

BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE data.invoices DETACH PARTITION data.invoices_other;

CREATE TABLE data.invoices_iberia PARTITION OF data.invoices FOR VALUES IN ('ES', 'PT');

WITH moved AS (
    DELETE FROM data.invoices_other
    WHERE country_code IN ('ES', 'PT')
    RETURNING id, country_code, issued_on, amount
)
INSERT INTO data.invoices (id, country_code, issued_on, amount)
OVERRIDING SYSTEM VALUE
SELECT id, country_code, issued_on, amount FROM moved;

ALTER TABLE data.invoices ATTACH PARTITION data.invoices_other DEFAULT;
COMMIT;
```

## Constraints and Keys

- **Primary keys and unique constraints** must contain all partition key
  columns, of every level when partitions are partitioned again: uniqueness
  is enforced per partition. A global "email is unique"
  rule on a table partitioned by something else needs a separate
  unpartitioned lookup table.
- **Foreign keys from** a partitioned table work as usual.
- **Foreign keys to** a partitioned table are supported from 12; the
  referenced columns must be a unique key of the parent, so they include the
  partition key, and every referencing table has to carry those columns.
- **Exclusion constraints** on partitioned tables (17+) must also include the
  partition key.

```sql
CREATE TABLE data.invoice_payments (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    invoice_id        bigint NOT NULL,
    country_code      text NOT NULL,
    invoice_issued_on date NOT NULL,
    paid_at           timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (invoice_id, country_code, invoice_issued_on)
        REFERENCES data.invoices (id, country_code, issued_on)
);
CREATE INDEX invoice_payments_invoice_idx
    ON data.invoice_payments (invoice_id, country_code, invoice_issued_on);
```

## Querying

- **Pruning at plan time** needs the key compared with constants or stable
  expressions in `WHERE`; the plan lists only the surviving partitions.
- **Pruning at run time** (11+) handles parameters of generic plans and the
  inner side of nested loops; `EXPLAIN ANALYZE` shows `Subplans Removed: N`.
- **No pruning** when the key is wrapped in a function or cast
  (`date(read_at) = ...`), or compared with a volatile expression.
- **Partition-wise join and aggregate** (`enable_partitionwise_join`,
  `enable_partitionwise_aggregate`) are off by default because they raise
  planning cost and memory. Turn them on for analytic sessions where both join
  sides are partitioned identically or the `GROUP BY` contains the key.

```sql
-- Plan-time pruning: only February is scanned
EXPLAIN (COSTS OFF)
SELECT meter_id, sum(kwh)
FROM data.meter_readings
WHERE read_at >= '2025-02-10 00:00+00' AND read_at < '2025-02-17 00:00+00'
GROUP BY meter_id;

-- Run-time pruning: the generic plan keeps all partitions, execution skips them
PREPARE readings_since (timestamptz) AS
    SELECT count(*) FROM data.meter_readings WHERE read_at >= $1;
SET plan_cache_mode = force_generic_plan;
EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) EXECUTE readings_since('2025-03-20 00:00+00');
RESET plan_cache_mode;
DEALLOCATE readings_since;
```

## Inspecting

```sql
-- Partitions with their bounds and sizes, leaves only
SELECT t.relid AS partition,
       pg_get_expr(c.relpartbound, c.oid)            AS bound,
       pg_size_pretty(pg_total_relation_size(t.relid)) AS size,
       c.reltuples::bigint                             AS approx_rows
FROM pg_partition_tree('data.meter_readings') t
JOIN pg_class c ON c.oid = t.relid
WHERE t.isleaf
ORDER BY bound;

-- Which partition holds a row
SELECT tableoid::regclass, count(*) FROM data.invoices GROUP BY 1 ORDER BY 1;
```

`pg_partition_tree`, `pg_partition_root` and `pg_partition_ancestors` exist
since 12.

## Converting an Existing Table

Two routes, both needing a primary key that includes the partition key:

**Attach the existing table as the first partition** (no data copy). Its rows
must all fall into one range. Foreign keys in other tables that reference
its current primary key must be dropped first: the key changes to include
the partition key. Prepare with non-blocking steps, then attach:

```sql
CREATE TABLE data.app_logs (
    id        bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    logged_at timestamptz NOT NULL,
    message   text NOT NULL
);
INSERT INTO data.app_logs (logged_at, message)
SELECT timestamptz '2024-06-01 00:00+00' + g * interval '1 hour', 'event ' || g
FROM generate_series(1, 500) AS g;

-- 1. Since 17 an identity column on the table blocks ATTACH: drop it here
--    and define it on the parent, starting above the current maximum id
ALTER TABLE data.app_logs ALTER COLUMN id DROP IDENTITY;

-- 2. Primary key including the partition key, built without a long lock
CREATE UNIQUE INDEX CONCURRENTLY app_logs_id_logged_at_key ON data.app_logs (id, logged_at);
ALTER TABLE data.app_logs DROP CONSTRAINT app_logs_pkey,
    ADD CONSTRAINT app_logs_pkey PRIMARY KEY USING INDEX app_logs_id_logged_at_key;

-- 3. A validated CHECK that proves the bounds lets ATTACH skip its scan. It
--    must exclude NULLs too (here the column is NOT NULL; otherwise add
--    "logged_at IS NOT NULL")
ALTER TABLE data.app_logs ADD CONSTRAINT app_logs_bounds_ck
    CHECK (logged_at >= '2024-01-01 00:00+00' AND logged_at < '2025-01-01 00:00+00') NOT VALID;
ALTER TABLE data.app_logs VALIDATE CONSTRAINT app_logs_bounds_ck;

-- 4. New parent, swap names, attach
CREATE TABLE data.app_logs_parted (
    id        bigint GENERATED BY DEFAULT AS IDENTITY (START WITH 100000),
    logged_at timestamptz NOT NULL,
    message   text NOT NULL,
    PRIMARY KEY (id, logged_at)
) PARTITION BY RANGE (logged_at);

BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE data.app_logs RENAME TO app_logs_2024;
ALTER TABLE data.app_logs_parted RENAME TO app_logs;
ALTER TABLE data.app_logs ATTACH PARTITION data.app_logs_2024
    FOR VALUES FROM ('2024-01-01 00:00+00') TO ('2025-01-01 00:00+00');
CREATE TABLE data.app_logs_2025 PARTITION OF data.app_logs
    FOR VALUES FROM ('2025-01-01 00:00+00') TO ('2026-01-01 00:00+00');
COMMIT;

ALTER TABLE data.app_logs_2024 DROP CONSTRAINT app_logs_bounds_ck;
```

**Copy into a new partitioned table** when the data must be spread over many
partitions: create the partitioned table, have a trigger on the old table
write every change to the new one (inserts and updates as insert-or-update,
so rows not yet copied are not lost; deletes, and updates that change the
partition key, also delete the old copy), backfill in primary-key batches with `ON CONFLICT DO NOTHING`,
compare counts, then rename both tables in one short transaction with
`lock_timeout`. Views and functions keep pointing at the old table (they bind
to its OID), so recreate them before dropping it.

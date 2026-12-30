# Indexes and Constraints

Indexes make reads fast and cost every write; constraints make bad data
impossible and are the cheapest validation there is. This file covers which
index to build for which query, how to order and trim it, and how to declare
keys, uniqueness, checks, exclusions and foreign keys. Changing either on a
live table without blocking traffic is covered in
[schema-change-safety.md](schema-change-safety.md).

The examples model a car-sharing fleet: `data.vehicles`, `data.drivers`,
`data.rentals` and a `data.telemetry` stream.

Related: [performance-tuning.md](performance-tuning.md) (plans),
[vacuum-maintenance.md](vacuum-maintenance.md) (bloat, unused indexes),
[full-text-search.md](full-text-search.md), [jsonb-patterns.md](jsonb-patterns.md),
[partitioning.md](partitioning.md).

## Rules of Thumb

- **Index for the queries you have**, measured in `pg_stat_statements` and
  `EXPLAIN`, not for every column that might be filtered one day.
- **Index every foreign key's referencing columns** unless the child table is
  tiny. PostgreSQL does not do it for you.
- **One composite index beats several single-column ones** when queries
  combine the same columns; the order of its columns matters more than its
  existence.
- **Prefer constraints to application checks**: `NOT NULL`, `CHECK`, `UNIQUE`,
  foreign keys and exclusion constraints hold for every writer, including
  migrations and ad hoc fixes.
- **Name constraints and indexes** following the project convention (here
  `{table}_{columns}_idx`, `_key`, `_fk`, `_ck`): error messages and migrations
  refer to the names.
- **On a live table**, build indexes `CONCURRENTLY` and add constraints
  `NOT VALID`, then validate.

## Choosing an Index Type

| Access pattern | Index |
|---|---|
| `=`, `<`, `>`, `BETWEEN`, `IN`, `ORDER BY`, `IS NULL`, uniqueness | B-tree (default) |
| `LIKE 'abc%'` under a non-C collation | B-tree with `text_pattern_ops` |
| Only `=` on long values (URLs, hashes), no sorting | Hash: can be smaller; no uniqueness, multi-column or index-only scans |
| `jsonb` containment and key tests, arrays (`@>`, `&&`), full-text `@@`, trigram `LIKE '%x%'` | GIN |
| Ranges and overlaps (`&&`), geometry, nearest neighbor (`<->`), exclusion constraints | GiST |
| Partitioned search spaces: `inet`, points in quadrants, text prefixes | SP-GiST |
| Huge append-mostly table filtered by a column that follows physical order (timestamps, serial IDs) | BRIN |
| Vectors (pgvector) | HNSW or IVFFlat: [vector-search.md](vector-search.md) |

Under the `C` collation a plain B-tree also serves `LIKE 'abc%'`; most
databases use a linguistic collation such as `en_US.UTF-8`, where it cannot:

```sql
CREATE TABLE data.vehicles (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plate        text   NOT NULL,
    vin          text   NOT NULL,
    model        text   NOT NULL,
    home_zone    text   NOT NULL,
    is_active    boolean NOT NULL DEFAULT true,
    retired_at   timestamptz,
    specs        jsonb  NOT NULL DEFAULT '{}'
);

CREATE INDEX vehicles_plate_pattern_idx ON data.vehicles (plate text_pattern_ops);
-- serves: WHERE plate LIKE 'B-KX%'   (not ORDER BY plate, not < / > comparisons
-- in the database collation: add a plain index if those are needed too)

CREATE INDEX vehicles_specs_idx ON data.vehicles USING gin (specs jsonb_path_ops);
-- serves: WHERE specs @> '{"seats": 7}'   (jsonb_path_ops: smaller, @> and
-- jsonpath matches only; the default jsonb_ops also serves ?, ?| and ?&)
```

BRIN stores the minimum and maximum (or, with `*_minmax_multi_ops` since 14,
several ranges) per block range, so it is tiny but only useful when the
column's values correlate with their physical position:

```sql
CREATE TABLE data.telemetry (
    vehicle_id   bigint      NOT NULL,
    recorded_at  timestamptz NOT NULL,
    speed_kmh    numeric(5,1),
    fuel_pct     smallint
);
CREATE INDEX telemetry_recorded_at_brin_idx
    ON data.telemetry USING brin (recorded_at) WITH (pages_per_range = 64);
```

Check `pg_stats.correlation` for the column: near 1 or -1, BRIN works; near 0
it reads most of the table anyway.

## Designing B-tree Indexes

### Column order

A multi-column B-tree is sorted by the first column, then the second within
it, and so on. A query can use it efficiently when it constrains a leading
prefix of the columns:

1. Columns compared with `=` first,
2. then the one column used for a range or for `ORDER BY`,
3. columns after a range condition only help as filters inside the index.

```sql
CREATE TABLE data.rentals (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vehicle_id   bigint      NOT NULL,
    driver_id    bigint      NOT NULL,
    status       text        NOT NULL DEFAULT 'booked'
                 CHECK (status IN ('booked', 'active', 'returned', 'cancelled')),
    starts_at    timestamptz NOT NULL,
    ends_at      timestamptz,
    distance_km  numeric(8,1),
    price        numeric(10,2)
);

-- "Rentals of driver X, newest first": equality, then the sort column
CREATE INDEX rentals_driver_id_starts_at_idx ON data.rentals (driver_id, starts_at DESC);
```

The same index serves `WHERE driver_id = $1` alone, but not `WHERE starts_at >
$1` alone: that needs its own index, or PostgreSQL 18's **skip scan**, which
jumps through the distinct values of a leading column. Skip scan pays off only
when the skipped column has few distinct values (a status, a region), not
thousands of drivers.

Mixed sort directions need a matching index: `ORDER BY driver_id, starts_at
DESC` uses the index above, and so does `ORDER BY driver_id DESC, starts_at`
(scanned backwards); `ORDER BY driver_id, starts_at` does not.

### Partial indexes

Index only the rows queries look for. Smaller, cheaper to maintain, and the
condition doubles as a uniqueness scope:

```sql
-- Dispatch screen: open rentals only (a few percent of the table)
CREATE INDEX rentals_open_starts_at_idx
    ON data.rentals (starts_at)
    WHERE status IN ('booked', 'active');

-- A vehicle can be in at most one active rental
CREATE UNIQUE INDEX rentals_vehicle_id_active_key
    ON data.rentals (vehicle_id)
    WHERE status = 'active';
```

The planner uses a partial index only when the query's `WHERE` clause implies
the index predicate with the values visible at planning time. A parameterized
`status = $1` does not imply `status = 'active'` under a generic plan.

### Expression indexes

Index the expression the query uses, written identically, and only with
`IMMUTABLE` functions:

```sql
CREATE INDEX vehicles_lower_vin_idx ON data.vehicles (lower(vin));
-- serves: WHERE lower(vin) = lower($1)

-- extract() and ::date on timestamptz depend on the TimeZone setting, so they
-- are not IMMUTABLE and cannot be indexed. Pin the zone:
CREATE INDEX rentals_start_day_idx
    ON data.rentals (((starts_at AT TIME ZONE 'UTC')::date));
-- serves: WHERE (starts_at AT TIME ZONE 'UTC')::date = '2025-06-01'
```

Often a range on a plain index is simpler: `WHERE starts_at >= '2025-06-01' AND
starts_at < '2025-06-02'`. Run `ANALYZE` after creating an expression index:
statistics for the expression are collected only then.

### Covering indexes and index-only scans

An index-only scan answers from the index alone when every referenced column
is in it and the visibility map marks the pages all-visible (kept up by
vacuum). `INCLUDE` adds payload columns to the leaf entries without making
them part of the key:

```sql
CREATE INDEX rentals_vehicle_id_starts_at_idx
    ON data.rentals (vehicle_id, starts_at)
    INCLUDE (status, distance_km);

-- A unique key that also returns other columns; only vin is unique
CREATE UNIQUE INDEX vehicles_vin_key ON data.vehicles (vin) INCLUDE (plate);
```

Included columns are stored in every leaf entry and count toward the B-tree
entry limit of about 2.7 kB: do not include long text. Check the plan for
`Index Only Scan` with a low `Heap Fetches` count; many heap fetches mean
vacuum has not caught up.

## Keys and Uniqueness

**Primary keys**: `bigint GENERATED ALWAYS AS IDENTITY` by default. Use `uuid`
(`uuidv7()` on 18+, `gen_random_uuid()` before) when IDs are generated outside
the database, by several writers, or exposed publicly; v7 is time-ordered and
keeps inserts at the right edge of the index. Natural keys (VIN, plate) get a
unique constraint, not the primary key, because they change and are long.

**Unique constraints** create a unique B-tree index. NULLs are distinct by
default, so any number of rows may have a NULL in a unique column; from 15,
`NULLS NOT DISTINCT` allows only one:

```sql
CREATE TABLE data.drivers (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email           text NOT NULL,
    license_number  text,
    deleted_at      timestamptz,
    CONSTRAINT drivers_license_number_key UNIQUE NULLS NOT DISTINCT (license_number)
);

-- Unique among live rows only (soft delete): a partial unique index
CREATE UNIQUE INDEX drivers_email_live_key
    ON data.drivers (lower(email))
    WHERE deleted_at IS NULL;
```

A partial or expression index enforces uniqueness but is not a constraint:
`ON CONFLICT` must repeat its expression and predicate
(`ON CONFLICT (lower(email)) WHERE deleted_at IS NULL`), and a foreign key
cannot reference it.

## Checks and NOT NULL

`CHECK` constraints see only the row being written. They cannot query other
tables (a function that does so is not rechecked when those tables change);
use foreign keys, triggers or exclusion constraints for cross-row rules.

```sql
ALTER TABLE data.rentals
    ADD CONSTRAINT rentals_period_ck CHECK (ends_at IS NULL OR ends_at > starts_at),
    ADD CONSTRAINT rentals_distance_ck CHECK (distance_km >= 0);
```

A `CHECK` passes when the expression is NULL, so `CHECK (distance_km >= 0)`
accepts NULL: add `NOT NULL` if the value is required.

On large tables, add checks as `NOT VALID` (only new rows are checked) and
`VALIDATE CONSTRAINT` later under a weaker lock. `SET NOT NULL` scans the
table under `ACCESS EXCLUSIVE` unless a validated `CHECK (col IS NOT NULL)`
already proves it; PostgreSQL 18 can add the `NOT NULL` constraint itself as
`NOT VALID`:

```sql
-- 18+: existing rows are checked when the constraint is validated
ALTER TABLE data.rentals
    ADD CONSTRAINT rentals_price_nn NOT NULL price NOT VALID;
ALTER TABLE data.rentals VALIDATE CONSTRAINT rentals_price_nn;
```

Sequences and lock levels for each variant:
[schema-change-safety.md](schema-change-safety.md).

## Exclusion Constraints

An exclusion constraint generalizes uniqueness to any operator: no two rows
may have all listed comparisons true. The classic case is overlapping time
ranges. GiST has no `=` for plain scalar types without `btree_gist`:

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE data.vehicle_maintenance (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vehicle_id  bigint    NOT NULL,
    period      tstzrange NOT NULL,
    reason      text      NOT NULL,
    CONSTRAINT vehicle_maintenance_no_overlap
        EXCLUDE USING gist (vehicle_id WITH =, period WITH &&)
);

INSERT INTO data.vehicle_maintenance (vehicle_id, period, reason)
VALUES (1, '[2025-06-01 08:00+00, 2025-06-01 12:00+00)', 'tyres');

-- Fails with 23P01 (exclusion_violation): overlaps 10:00-12:00
INSERT INTO data.vehicle_maintenance (vehicle_id, period, reason)
VALUES (1, '[2025-06-01 10:00+00, 2025-06-01 14:00+00)', 'inspection');
```

Use half-open ranges (`[start, end)`) so that back-to-back periods do not
overlap. Exclusion constraints cannot be added `NOT VALID`.

**Temporal keys (18+)** express the same rule as a primary key and let
foreign keys require that a referenced row exists for the whole period:

```sql
CREATE TABLE data.vehicle_insurance (
    vehicle_id  bigint    NOT NULL,
    covered     tstzrange NOT NULL,
    policy_no   text      NOT NULL,
    PRIMARY KEY (vehicle_id, covered WITHOUT OVERLAPS)
);

CREATE TABLE data.insured_trips (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vehicle_id  bigint    NOT NULL,
    trip        tstzrange NOT NULL,
    FOREIGN KEY (vehicle_id, PERIOD trip)
        REFERENCES data.vehicle_insurance (vehicle_id, PERIOD covered)
);
```

## Foreign Keys

```sql
ALTER TABLE data.rentals
    ADD CONSTRAINT rentals_vehicles_fk FOREIGN KEY (vehicle_id)
        REFERENCES data.vehicles (id),
    ADD CONSTRAINT rentals_drivers_fk FOREIGN KEY (driver_id)
        REFERENCES data.drivers (id) ON DELETE RESTRICT;

-- No new index needed: vehicle_id leads rentals_vehicle_id_starts_at_idx and
-- driver_id leads rentals_driver_id_starts_at_idx, both created above
```

Without an index on the referencing columns, every delete of a vehicle (or
update of its key) scans `rentals` while holding locks.

| `ON DELETE` / `ON UPDATE` | Effect | Use for |
|---|---|---|
| `NO ACTION` (default) | Error if referencing rows remain when the check runs: end of statement, or commit if deferred | Most relationships |
| `RESTRICT` | Like `NO ACTION`, but checked immediately and never deferrable | Making the intent explicit |
| `CASCADE` | Delete or update the referencing rows too | Parts owned by the parent (lines of an invoice) |
| `SET NULL` / `SET DEFAULT` | Set the referencing columns; from 15, `SET NULL (col, ...)` sets only some | Optional links that may outlive the parent |

Cascades run as part of the parent's statement, under its locks, and fire the
children's triggers: a cascade over millions of rows is one huge transaction.
Prefer soft deletes or batched deletes for large hierarchies.

**Deferrable constraints** are checked at commit instead of after each
statement, which allows cycles and reordering inside a transaction. `UNIQUE`,
`PRIMARY KEY`, foreign keys and exclusion constraints can be deferrable;
`CHECK` and `NOT NULL` cannot.

```sql
ALTER TABLE data.drivers
    ADD COLUMN mentor_id bigint,
    ADD CONSTRAINT drivers_mentor_fk FOREIGN KEY (mentor_id)
        REFERENCES data.drivers (id) DEFERRABLE INITIALLY DEFERRED;

BEGIN;
INSERT INTO data.drivers (id, email, license_number, mentor_id)
    OVERRIDING SYSTEM VALUE VALUES (9001, 'a@example.org', 'L-9001', 9002);
INSERT INTO data.drivers (id, email, license_number, mentor_id)
    OVERRIDING SYSTEM VALUE VALUES (9002, 'b@example.org', 'L-9002', 9001);
COMMIT;   -- both references are checked here
```

A deferrable unique constraint cannot be used as an `ON CONFLICT` arbiter and
is slower to check; make constraints deferrable only where needed.

## Building and Maintaining Indexes

- `CREATE INDEX` blocks writes to the table for the whole build.
  `CREATE INDEX CONCURRENTLY` allows them, scans the table twice, cannot run
  inside a transaction block, and on failure leaves an `INVALID` index that
  still slows writes. Find those with `SELECT indexrelid::regclass FROM
  pg_index WHERE NOT indisvalid;`, then drop and recreate them, or rebuild one
  with `REINDEX INDEX CONCURRENTLY` (the `TABLE` and `SCHEMA` forms skip invalid
  indexes with a warning).
- Speed up builds with `maintenance_work_mem` and
  `max_parallel_maintenance_workers` (B-tree; BRIN from 17; GIN from 18).
- A new primary key on a large table: build the unique index concurrently,
  then `ALTER TABLE ... ADD CONSTRAINT ... PRIMARY KEY USING INDEX ...`.
- Run `ANALYZE` after bulk loads and after creating expression indexes.
  Autovacuum analyzes eventually, but queries in between plan with stale or
  missing statistics.

Unused indexes, never scanned since the statistics were reset, excluding those
that back a constraint:

```sql
SELECT s.relid::regclass      AS table_name,
       s.indexrelid::regclass AS index_name,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS size
FROM pg_stat_user_indexes AS s
JOIN pg_index AS i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0
  AND NOT i.indisunique
  AND NOT EXISTS (SELECT 1 FROM pg_constraint AS c WHERE c.conindid = s.indexrelid)
ORDER BY pg_relation_size(s.indexrelid) DESC;
```

Counters are per server: an index idle on the primary may serve a replica.
Duplicate indexes (same columns in the same order, or one a prefix of
another with the same type) are also candidates. Bloat measurement and
`REINDEX` scheduling: [vacuum-maintenance.md](vacuum-maintenance.md).

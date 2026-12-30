# Data Warehousing in PostgreSQL: Bronze, Silver, Gold

How to build a layered ("medallion") warehouse inside one PostgreSQL database:
raw landing tables, a cleaned and historized middle layer, a star schema for
reporting, and the bookkeeping that makes loads repeatable. The running example
is a parcel carrier: depots send a daily CSV, the carrier's scanning API
returns JSON events, and dashboards report deliveries per depot and day.

Query patterns for the finished star schema are in
[analytical-queries.md](analytical-queries.md); partition maintenance is in
[partitioning.md](partitioning.md), bulk loading in
[bulk-operations.md](bulk-operations.md).

## Decisions First

| Question | Default | Change it when |
|---|---|---|
| Where does raw data go? | `bronze`, append-only, columns as `text` or `jsonb` | Never update bronze; reload a batch instead |
| How is a load identified? | One row in `etl.load_runs`; its `run_id` is stamped on every row it writes | — |
| How are changes in reference data kept? | SCD type 2 (versions with `valid_from`/`valid_to`) for attributes reports group by | Type 1 (overwrite) for corrections and attributes nobody reports history on |
| How are new rows picked up? | Watermark on the bronze landing time, re-reading an overlap window, idempotent writes | The source has a reliable change log (CDC) |
| How is a gold table refreshed? | Delete and re-insert the affected day(s) in one transaction | A whole-table rebuild of a small table: a materialized view |
| Who runs the loads? | A login role that is a member of the warehouse owner role | — |
| Where does orchestration live? | A procedure that commits between steps, started by a scheduler | An external orchestrator already exists: call the same step procedures from it |

Rules that follow from PostgreSQL's behaviour:

- A procedure that runs `COMMIT` or `ROLLBACK` must be `CALL`ed outside an
  explicit transaction block, must not be `SECURITY DEFINER`, and cannot commit
  inside a `BEGIN ... EXCEPTION` block. Keep the step procedures commit-free and
  let only the top-level procedure commit.
- `VACUUM` cannot run inside a function, procedure or transaction block.
  `ANALYZE` can.
- Autovacuum never analyzes temporary tables or the parent of a partitioned
  table. Run `ANALYZE` on large staging temp tables before joining them, and on
  partitioned parents after big loads.
- `TRUNCATE` takes an ACCESS EXCLUSIVE lock (it waits for and then blocks every
  reader) and is not MVCC-safe. Use `DELETE` for tables that BI queries read
  while the load runs.

## Layer Contract

| Layer | Schema | Holds | Written by | Read by |
|---|---|---|---|---|
| Landing | `bronze` | Source rows as received, plus `load_id`, `landed_at`, source name | Ingestion steps only (INSERT) | Silver loads, debugging |
| Conformed | `silver` | Typed, validated, one row per business key (or per version) | Silver loads (INSERT, UPDATE, MERGE) | Gold loads, data engineers |
| Reporting | `gold` | Dimensions, facts, aggregates, materialized views | Gold loads | BI tools, analysts |
| Control | `etl` | Load procedures, run log, watermarks, quality rules | The loader role | Operators |

Each layer can be rebuilt from the one below it, so a bug in a transformation
is fixed by correcting the procedure and replaying the affected batches.

## Schemas and Roles

```sql
CREATE ROLE dwh_owner NOLOGIN;      -- owns every warehouse object
CREATE ROLE etl_loader LOGIN IN ROLE dwh_owner;  -- what the scheduler logs in as
CREATE ROLE bi_reader NOLOGIN;      -- granted to dashboard and analyst logins

CREATE SCHEMA bronze AUTHORIZATION dwh_owner;
CREATE SCHEMA silver AUTHORIZATION dwh_owner;
CREATE SCHEMA gold   AUTHORIZATION dwh_owner;
CREATE SCHEMA etl    AUTHORIZATION dwh_owner;

-- BI sees gold only. GRANT ... ON ALL TABLES covers existing tables; the default
-- privilege covers tables that dwh_owner creates later (objects created by any
-- other role are not covered: run migrations as dwh_owner).
GRANT USAGE ON SCHEMA gold TO bi_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA gold TO bi_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE dwh_owner IN SCHEMA gold
    GRANT SELECT ON TABLES TO bi_reader;
```

New schemas grant nothing to `PUBLIC`, so no `REVOKE` is needed. Because the
loader inherits `dwh_owner`, it can also `REFRESH MATERIALIZED VIEW`, which
requires ownership before PostgreSQL 17; on 17+ the `MAINTAIN` privilege is
enough (`GRANT MAINTAIN ON gold.some_view TO some_role`).

The loader works on tables directly rather than through `SECURITY DEFINER` API
functions as the OLTP side of this skill does: it is a trusted batch job, and
the orchestration procedure has to commit, which `SECURITY DEFINER` procedures
cannot do.

## Run Log and Load Accounting

Create the control tables first; every later step writes to them.

```sql
CREATE TABLE etl.load_runs (
    run_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pipeline     text NOT NULL,
    business_day date NOT NULL,
    started_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at  timestamptz,
    status       text NOT NULL DEFAULT 'running'
                 CHECK (status IN ('running', 'succeeded', 'failed')),
    error_text   text
);

-- One row per (run, source, target): row counts, and the edges of the lineage graph
CREATE TABLE etl.table_loads (
    run_id     bigint NOT NULL REFERENCES etl.load_runs,
    source_rel text NOT NULL,
    target_rel text NOT NULL,
    rows_read  bigint NOT NULL,
    rows_written bigint NOT NULL,
    logged_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, source_rel, target_rel)
);

CREATE PROCEDURE etl.log_load(in_run_id bigint, in_source text, in_target text,
                              in_read bigint, in_written bigint)
LANGUAGE sql
AS $$
    INSERT INTO etl.table_loads (run_id, source_rel, target_rel, rows_read, rows_written)
    VALUES (in_run_id, in_source, in_target, in_read, in_written)
    ON CONFLICT (run_id, source_rel, target_rel)
    DO UPDATE SET rows_read = EXCLUDED.rows_read,
                  rows_written = EXCLUDED.rows_written,
                  logged_at = EXCLUDED.logged_at;
$$;
```

Timestamps in logs use `clock_timestamp()`: `now()` is frozen at the start of
the transaction, so every step of a long transaction would get the same time.
Durations are `finished_at - started_at`; to get milliseconds use
`extract(epoch FROM ...) * 1000` (the `milliseconds` field of an interval only
covers its seconds part).

## Bronze: Land Data Unchanged

Bronze rows record what arrived, when, and in which load. Columns are `text`
(CSV) or `jsonb` (APIs) so that a malformed value is stored instead of failing
the load; typing happens in silver.

```sql
-- Depot master data: one CSV per day, full snapshot
CREATE TABLE bronze.depot_feed (
    load_id       bigint NOT NULL,
    line_no       integer NOT NULL,
    source_file   text NOT NULL,
    landed_at     timestamptz NOT NULL DEFAULT now(),
    depot_code    text,
    depot_name    text,
    region        text,
    sort_capacity text,
    opened_on     text,
    PRIMARY KEY (load_id, line_no)
);

-- Scan events from the carrier API: one jsonb document per event.
-- Range partitions by landing time make archiving a DETACH, not a DELETE.
CREATE TABLE bronze.scan_events (
    load_id   bigint NOT NULL,
    landed_at timestamptz NOT NULL DEFAULT now(),
    payload   jsonb NOT NULL
) PARTITION BY RANGE (landed_at);

CREATE TABLE bronze.scan_events_2026_12 PARTITION OF bronze.scan_events
    FOR VALUES FROM ('2026-12-01') TO ('2027-01-01');
CREATE TABLE bronze.scan_events_default PARTITION OF bronze.scan_events DEFAULT;

-- Landing time grows with the physical order of the rows: BRIN stays tiny
CREATE INDEX scan_events_landed_brin ON bronze.scan_events USING brin (landed_at);
```

Keep the default partition empty in normal operation: attaching or creating a
new range partition scans the default partition for rows that belong to it.

### Loading a file

`COPY ... FROM 'path'` reads a file on the database server and needs superuser
or `pg_read_server_files`; loaders normally stream the file from the client
(`psql \copy`, or `COPY ... FROM STDIN` in the driver). Copy into a temporary
table first so bronze gets the load metadata and line numbers:

```sql
BEGIN;
INSERT INTO etl.load_runs (pipeline, business_day) VALUES ('depot_feed', DATE '2026-12-27');

CREATE TEMP TABLE depot_csv (
    line_no integer GENERATED ALWAYS AS IDENTITY,   -- numbered in file order
    depot_code text, depot_name text, region text, sort_capacity text, opened_on text
) ON COMMIT DROP;

COPY depot_csv (depot_code, depot_name, region, sort_capacity, opened_on)
FROM STDIN WITH (FORMAT csv, HEADER true);
depot_code,depot_name,region,sort_capacity,opened_on
LDS1,Leeds Hub,North,18000,2018-03-12
BRS2,Bristol East,South West,9500,2021-09-01
MAN1,Manchester Central,North,n/a,2016-05-20
,Unknown depot,North,1000,2020-01-01
\.

INSERT INTO bronze.depot_feed (load_id, line_no, source_file, depot_code, depot_name,
                               region, sort_capacity, opened_on)
SELECT currval(pg_get_serial_sequence('etl.load_runs', 'run_id')), c.line_no,
       'depots_2026-12-27.csv', c.depot_code, c.depot_name, c.region, c.sort_capacity, c.opened_on
FROM depot_csv c;

UPDATE etl.load_runs SET status = 'succeeded', finished_at = clock_timestamp()
WHERE run_id = currval(pg_get_serial_sequence('etl.load_runs', 'run_id'));
COMMIT;
```

With all-text columns a COPY cannot fail on conversion. When copying straight
into typed columns instead, newer servers can tolerate bad input:

| Option | Since | Effect |
|---|---|---|
| `ON_ERROR ignore` | 17 | Skips rows with a value that does not convert (text and CSV formats) |
| `REJECT_LIMIT n` | 18 | With `ON_ERROR ignore`: fail anyway after more than *n* skipped rows |
| `ON_ERROR set_null` | 19 | Stores NULL in the field that does not convert and keeps the row |

Skipped rows are only counted in a NOTICE, so a pipeline that must report them
still needs the text landing table.

### Landing JSON from an API

```sql
WITH run AS (
    INSERT INTO etl.load_runs (pipeline, business_day)
    VALUES ('carrier_scans', DATE '2026-12-28')
    RETURNING run_id
)
INSERT INTO bronze.scan_events (load_id, payload)
SELECT run.run_id, ev
FROM run
CROSS JOIN LATERAL jsonb_array_elements($page$[
  {"parcel":"PX-1001","event":"collected","at":"2026-12-27T16:05:00Z","depot":"LDS1","shipper":"SH-ACME","service":"next_day","weight_g":1200},
  {"parcel":"PX-1001","event":"delivered","at":"2026-12-28T10:40:00Z","depot":"LDS1","shipper":"SH-ACME","service":"next_day","weight_g":1200},
  {"parcel":"PX-1002","event":"collected","at":"2026-12-26T09:00:00Z","depot":"BRS2","shipper":"SH-NOVA","service":"economy","weight_g":5300},
  {"parcel":"PX-1002","event":"attempt_failed","at":"2026-12-27T13:20:00Z","depot":"BRS2","shipper":"SH-NOVA","service":"economy","weight_g":5300},
  {"parcel":"PX-1002","event":"delivered","at":"2026-12-28T11:15:00Z","depot":"BRS2","shipper":"SH-NOVA","service":"economy","weight_g":5300},
  {"parcel":"PX-1003","event":"collected","at":"2026-12-28T08:30:00Z","depot":"LDS1","shipper":"SH-ACME","service":"next_day","weight_g":"heavy"}
]$page$::jsonb) AS ev;
```

## Silver: Typed, Deduplicated, Historized

Silver turns bronze text into typed columns, rejects what cannot be typed, keeps
one row per business key (or per version of it), and is safe to re-run for the
same batch.

### Casting without aborting the load

One bad value in a set-based `INSERT ... SELECT x::integer` aborts the whole
statement. Filter first. On PostgreSQL 16+ `pg_input_is_valid()` tests a value
against any type without raising:

```sql
SELECT pg_input_is_valid('n/a', 'integer')            AS capacity_ok,
       pg_input_is_valid('2026-02-30', 'date')         AS date_ok,
       (pg_input_error_info('n/a', 'integer')).message AS why;
```

On 15, wrap the cast in a function with an exception handler. Each call that
catches an error costs a subtransaction, so use these on narrow columns, not
on millions of wide rows:

```sql
CREATE FUNCTION etl.try_int(in_value text) RETURNS integer
LANGUAGE plpgsql IMMUTABLE
AS $$
BEGIN
    RETURN btrim(in_value)::integer;
EXCEPTION
    WHEN invalid_text_representation OR numeric_value_out_of_range THEN
        RETURN NULL;
END;
$$;

-- STABLE, not IMMUTABLE: text-to-date/timestamptz casts depend on DateStyle and TimeZone
CREATE FUNCTION etl.try_date(in_value text) RETURNS date
LANGUAGE plpgsql STABLE
AS $$
BEGIN
    RETURN btrim(in_value)::date;
EXCEPTION
    WHEN invalid_datetime_format OR datetime_field_overflow THEN
        RETURN NULL;
END;
$$;

CREATE FUNCTION etl.try_tstz(in_value text) RETURNS timestamptz
LANGUAGE plpgsql STABLE
AS $$
BEGIN
    RETURN btrim(in_value)::timestamptz;
EXCEPTION
    WHEN invalid_datetime_format OR datetime_field_overflow THEN
        RETURN NULL;
END;
$$;

-- Rows that silver refused, with the reason
CREATE TABLE silver.rejects (
    load_id    bigint NOT NULL,
    source_rel text NOT NULL,
    source_row jsonb NOT NULL,
    reason     text NOT NULL,
    rejected_at timestamptz NOT NULL DEFAULT now()
);

-- Replaying a load must not record the same reject twice
CREATE UNIQUE INDEX rejects_source_row_uk ON silver.rejects (source_rel, md5(source_row::text));
```

### Versioned reference data (SCD type 2)

Each change to a depot closes the current version and opens a new one. Facts
then join the version that was valid when the event happened.

```sql
CREATE TABLE silver.depots (
    depot_sk      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,  -- surrogate key, one per version
    depot_code    text NOT NULL,                                    -- business key
    depot_name    text NOT NULL,
    region        text NOT NULL,
    sort_capacity integer NOT NULL CHECK (sort_capacity > 0),
    opened_on     date,
    valid_from    timestamptz NOT NULL,
    valid_to      timestamptz,                                      -- NULL: current version
    load_id       bigint NOT NULL,
    CHECK (valid_to IS NULL OR valid_to > valid_from)
);

-- At most one current version per depot
CREATE UNIQUE INDEX depots_current_uk ON silver.depots (depot_code) WHERE valid_to IS NULL;
```

The partial unique index allows only one open version per depot, but it does
not stop two closed versions from overlapping. An exclusion constraint does
(`btree_gist` ships with PostgreSQL's contrib modules):

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;

ALTER TABLE silver.depots ADD CONSTRAINT depots_versions_no_overlap
    EXCLUDE USING gist (depot_code WITH =, tstzrange(valid_from, valid_to) WITH &&);
```

PostgreSQL 18 adds temporal keys, which say the same thing declaratively on a
range column:

```sql
CREATE TABLE silver.depot_capacity_history (
    depot_code    text NOT NULL,
    sort_capacity integer NOT NULL,
    valid_during  tstzrange NOT NULL,
    PRIMARY KEY (depot_code, valid_during WITHOUT OVERLAPS)
);
```

The load: validate, keep the last line per depot, close changed versions,
insert new ones. The table lock serializes two loads of the same table (a
concurrent second run would otherwise trip over `depots_current_uk`) while
letting readers continue.

```sql
CREATE PROCEDURE etl.load_silver_depots(in_load_id bigint, in_effective_at timestamptz)
LANGUAGE plpgsql
AS $$
DECLARE
    l_read    bigint;
    l_closed  bigint;
    l_opened  bigint;
BEGIN
    LOCK TABLE silver.depots IN SHARE ROW EXCLUSIVE MODE;

    CREATE TEMP TABLE stg_depot AS
    SELECT upper(btrim(f.depot_code))   AS depot_code,
           btrim(f.depot_name)          AS depot_name,
           initcap(btrim(f.region))     AS region,
           etl.try_int(f.sort_capacity) AS sort_capacity,
           etl.try_date(f.opened_on)    AS opened_on,
           f.line_no,
           to_jsonb(f)                  AS source_row
    FROM bronze.depot_feed f
    WHERE f.load_id = in_load_id;
    GET DIAGNOSTICS l_read = ROW_COUNT;

    INSERT INTO silver.rejects (load_id, source_rel, source_row, reason)
    SELECT in_load_id, 'bronze.depot_feed', s.source_row,
           CASE WHEN coalesce(s.depot_code, '') = '' THEN 'missing depot_code'
                WHEN coalesce(s.depot_name, '') = '' THEN 'missing depot_name'
                WHEN s.sort_capacity IS NULL OR s.sort_capacity <= 0 THEN 'bad sort_capacity'
                ELSE 'bad opened_on' END
    FROM stg_depot s
    WHERE coalesce(s.depot_code, '') = '' OR coalesce(s.depot_name, '') = ''
       OR s.sort_capacity IS NULL OR s.sort_capacity <= 0
       OR (s.opened_on IS NULL AND (s.source_row->>'opened_on') IS NOT NULL)
    ON CONFLICT DO NOTHING;

    DELETE FROM stg_depot s
    WHERE coalesce(s.depot_code, '') = '' OR coalesce(s.depot_name, '') = ''
       OR s.sort_capacity IS NULL OR s.sort_capacity <= 0
       OR (s.opened_on IS NULL AND (s.source_row->>'opened_on') IS NOT NULL);

    -- A file may list a depot twice: the last line wins
    DELETE FROM stg_depot s
    USING stg_depot later
    WHERE later.depot_code = s.depot_code AND later.line_no > s.line_no;

    -- Close versions whose attributes changed. Row comparison with
    -- IS DISTINCT FROM treats NULL = NULL as "same", unlike = or a hash of
    -- concatenated strings (one NULL makes the whole concatenation NULL)
    UPDATE silver.depots d
       SET valid_to = in_effective_at
      FROM stg_depot s
     WHERE d.depot_code = s.depot_code
       AND d.valid_to IS NULL
       AND (d.depot_name, d.region, d.sort_capacity, d.opened_on)
           IS DISTINCT FROM (s.depot_name, s.region, s.sort_capacity, s.opened_on);
    GET DIAGNOSTICS l_closed = ROW_COUNT;

    -- Open a version for every depot that now has none. A depot seen for the
    -- first time is valid from -infinity, so facts older than its first load
    -- still find it.
    INSERT INTO silver.depots (depot_code, depot_name, region, sort_capacity, opened_on,
                               valid_from, load_id)
    SELECT s.depot_code, s.depot_name, s.region, s.sort_capacity, s.opened_on,
           CASE WHEN EXISTS (SELECT 1 FROM silver.depots h WHERE h.depot_code = s.depot_code)
                THEN in_effective_at ELSE '-infinity' END,
           in_load_id
    FROM stg_depot s
    WHERE NOT EXISTS (SELECT 1 FROM silver.depots d
                      WHERE d.depot_code = s.depot_code AND d.valid_to IS NULL);
    GET DIAGNOSTICS l_opened = ROW_COUNT;

    DROP TABLE stg_depot;   -- lets the procedure run twice in one transaction
    CALL etl.log_load(in_load_id, 'bronze.depot_feed', 'silver.depots', l_read, l_closed + l_opened);
END;
$$;

CALL etl.load_silver_depots(1, timestamptz '2026-12-27 06:00+00');
```

The feed is a full snapshot, so a depot missing from it has closed; if that
matters, also set `valid_to` on current versions whose code is absent from
`stg_depot`. Next day's file changes Leeds' capacity; replaying the procedure
for a load adds a version only where something changed:

```sql
INSERT INTO etl.load_runs (pipeline, business_day) VALUES ('depot_feed', DATE '2026-12-28');
INSERT INTO bronze.depot_feed (load_id, line_no, source_file, depot_code, depot_name,
                               region, sort_capacity, opened_on)
VALUES (3, 1, 'depots_2026-12-28.csv', 'LDS1', 'Leeds Hub', 'North', '21000', '2018-03-12'),
       (3, 2, 'depots_2026-12-28.csv', 'BRS2', 'Bristol East', 'South West', '9500', '2021-09-01');

CALL etl.load_silver_depots(3, timestamptz '2026-12-28 06:00+00');
CALL etl.load_silver_depots(3, timestamptz '2026-12-28 06:00+00');   -- replay: no new versions

SELECT depot_code, sort_capacity, valid_from, valid_to
FROM silver.depots ORDER BY depot_code, valid_from;
```

Type 1 vs type 2 per attribute:

| Attribute changes because... | Treatment |
|---|---|
| The real-world thing changed (depot moved region, capacity grew) | Type 2: new version, old facts keep the old value |
| The old value was wrong (typo in the name) | Type 1: update every version in place |
| Nobody filters or groups by it | Type 1, or leave it out of the dimension |

### Incremental loads with a watermark

`bronze.scan_events` only grows. Each run reads the rows that landed since the
previous run, using the landing time as a watermark.

A watermark on `now()` or a sequence value is not exact: both are taken before
the row's transaction commits, so a slow ingestion transaction can commit rows
stamped *earlier* than a watermark that a faster run has already stored. Read
back an overlap window and make the write idempotent (primary key plus
`ON CONFLICT DO NOTHING`, or `MERGE`), so rows that are seen twice change
nothing.

```sql
CREATE TABLE etl.watermarks (
    source_rel text PRIMARY KEY,
    high_water timestamptz NOT NULL
);

-- Every event once, typed
CREATE TABLE silver.scan_events (
    parcel_ref   text NOT NULL,
    event_type   text NOT NULL CHECK (event_type IN ('collected', 'attempt_failed', 'delivered')),
    event_at     timestamptz NOT NULL,
    depot_code   text NOT NULL,
    shipper_code text NOT NULL,
    service_code text NOT NULL,
    weight_g     integer,
    load_id      bigint NOT NULL,
    PRIMARY KEY (parcel_ref, event_type, event_at)
);

-- Current state per parcel, rebuilt from its events
CREATE TABLE silver.parcels (
    parcel_ref      text PRIMARY KEY,
    shipper_code    text NOT NULL,
    service_code    text NOT NULL,
    weight_g        integer,
    collected_at    timestamptz,
    delivered_at    timestamptz,
    delivery_depot  text,
    failed_attempts integer NOT NULL,
    load_id         bigint NOT NULL
);

CREATE PROCEDURE etl.load_silver_scans(in_run_id bigint)
LANGUAGE plpgsql
AS $$
DECLARE
    co_overlap constant interval := interval '1 hour';
    l_from     timestamptz;
    l_to       timestamptz;
    l_read     bigint;
    l_new      bigint;
    l_merged   bigint;
BEGIN
    SELECT w.high_water - co_overlap INTO l_from
    FROM etl.watermarks w WHERE w.source_rel = 'bronze.scan_events'
    FOR UPDATE;                                -- one incremental run at a time
    l_from := coalesce(l_from, '-infinity');

    SELECT max(b.landed_at), count(*) INTO l_to, l_read
    FROM bronze.scan_events b WHERE b.landed_at >= l_from;
    IF l_to IS NULL THEN
        RETURN;                                -- nothing landed
    END IF;

    INSERT INTO silver.rejects (load_id, source_rel, source_row, reason)
    SELECT in_run_id, 'bronze.scan_events', b.payload, 'missing or malformed field'
    FROM bronze.scan_events b
    WHERE b.landed_at >= l_from AND b.landed_at <= l_to
      AND NOT (b.payload ?& array['parcel', 'event', 'at', 'depot', 'shipper', 'service']
               AND b.payload->>'event' IN ('collected', 'attempt_failed', 'delivered')
               AND etl.try_tstz(b.payload->>'at') IS NOT NULL
               AND (b.payload->'weight_g' IS NULL OR (b.payload->>'weight_g') ~ '^[0-9]{1,9}$'))
    ON CONFLICT DO NOTHING;

    INSERT INTO silver.scan_events (parcel_ref, event_type, event_at, depot_code,
                                    shipper_code, service_code, weight_g, load_id)
    SELECT b.payload->>'parcel', b.payload->>'event', (b.payload->>'at')::timestamptz,
           b.payload->>'depot', b.payload->>'shipper', b.payload->>'service',
           (b.payload->>'weight_g')::integer, in_run_id
    FROM bronze.scan_events b
    WHERE b.landed_at >= l_from AND b.landed_at <= l_to
      AND b.payload ?& array['parcel', 'event', 'at', 'depot', 'shipper', 'service']
      AND b.payload->>'event' IN ('collected', 'attempt_failed', 'delivered')
      AND etl.try_tstz(b.payload->>'at') IS NOT NULL
      AND (b.payload->'weight_g' IS NULL OR (b.payload->>'weight_g') ~ '^[0-9]{1,9}$')
    ON CONFLICT (parcel_ref, event_type, event_at) DO NOTHING;
    GET DIAGNOSTICS l_new = ROW_COUNT;

    -- Recompute only the parcels that received new events
    MERGE INTO silver.parcels AS p
    USING (
        SELECT e.parcel_ref,
               min(e.shipper_code) AS shipper_code,
               min(e.service_code) AS service_code,
               max(e.weight_g)     AS weight_g,
               min(e.event_at) FILTER (WHERE e.event_type = 'collected') AS collected_at,
               max(e.event_at) FILTER (WHERE e.event_type = 'delivered') AS delivered_at,
               (array_agg(e.depot_code ORDER BY e.event_at DESC)
                    FILTER (WHERE e.event_type = 'delivered'))[1]         AS delivery_depot,
               count(*) FILTER (WHERE e.event_type = 'attempt_failed')     AS failed_attempts
        FROM silver.scan_events e
        WHERE e.parcel_ref IN (SELECT n.parcel_ref FROM silver.scan_events n
                               WHERE n.load_id = in_run_id)
        GROUP BY e.parcel_ref
    ) AS s
    ON p.parcel_ref = s.parcel_ref
    WHEN MATCHED AND (p.shipper_code, p.service_code, p.weight_g, p.collected_at,
                      p.delivered_at, p.delivery_depot, p.failed_attempts)
         IS DISTINCT FROM (s.shipper_code, s.service_code, s.weight_g, s.collected_at,
                           s.delivered_at, s.delivery_depot, s.failed_attempts) THEN
        UPDATE SET shipper_code = s.shipper_code, service_code = s.service_code,
                   weight_g = s.weight_g, collected_at = s.collected_at,
                   delivered_at = s.delivered_at, delivery_depot = s.delivery_depot,
                   failed_attempts = s.failed_attempts, load_id = in_run_id
    WHEN NOT MATCHED THEN
        INSERT (parcel_ref, shipper_code, service_code, weight_g, collected_at,
                delivered_at, delivery_depot, failed_attempts, load_id)
        VALUES (s.parcel_ref, s.shipper_code, s.service_code, s.weight_g, s.collected_at,
                s.delivered_at, s.delivery_depot, s.failed_attempts, in_run_id);
    GET DIAGNOSTICS l_merged = ROW_COUNT;

    INSERT INTO etl.watermarks (source_rel, high_water)
    VALUES ('bronze.scan_events', l_to)
    ON CONFLICT (source_rel) DO UPDATE
        SET high_water = greatest(etl.watermarks.high_water, EXCLUDED.high_water);

    CALL etl.log_load(in_run_id, 'bronze.scan_events', 'silver.scan_events', l_read, l_new);
    CALL etl.log_load(in_run_id, 'silver.scan_events', 'silver.parcels', l_new, l_merged);
END;
$$;
```

`MERGE` (PostgreSQL 15+) is convenient for batch upserts that also need a
conditional update, but it is not a concurrency-safe upsert: two sessions
inserting the same new key can both take the `NOT MATCHED` branch and one fails
with a unique violation. Serialize loads of a table (the `FOR UPDATE` on the
watermark row does that here) or use `INSERT ... ON CONFLICT` when concurrent
writers are possible. PostgreSQL 17 added `RETURNING` with `merge_action()` and
`WHEN NOT MATCHED BY SOURCE` (act on target rows missing from the source).

## Gold: Star Schema

Gold is shaped for the questions people ask: facts at a stated grain, keyed to
small dimensions.

```sql
-- Calendar: generated, never loaded from a source
CREATE TABLE gold.dim_calendar (
    date_key     integer PRIMARY KEY,               -- 20261228
    cal_date     date NOT NULL UNIQUE,
    iso_year     smallint NOT NULL,                 -- pairs with iso_week, not with cal_year
    iso_week     smallint NOT NULL,
    cal_year     smallint NOT NULL,
    cal_month    smallint NOT NULL,
    month_name   text NOT NULL,
    weekday_name text NOT NULL,
    is_weekend   boolean NOT NULL,
    fiscal_year  smallint NOT NULL                  -- starts 1 April, named after the year it ends in
);

INSERT INTO gold.dim_calendar
SELECT to_char(d, 'YYYYMMDD')::integer,
       d,
       extract(isoyear FROM d),
       extract(week FROM d),
       extract(year FROM d),
       extract(month FROM d),
       to_char(d, 'FMMonth'),      -- FM: no padding to 9 characters
       to_char(d, 'FMDay'),
       extract(isodow FROM d) IN (6, 7),
       extract(year FROM d + interval '9 months')
FROM generate_series(date '2025-01-01', date '2027-12-31', interval '1 day') AS g(ts),
     LATERAL (SELECT g.ts::date AS d) AS x
ON CONFLICT (date_key) DO NOTHING;

CREATE TABLE gold.dim_service (
    service_code text PRIMARY KEY,
    service_name text NOT NULL,
    sla_hours    integer NOT NULL
);
INSERT INTO gold.dim_service VALUES
    ('next_day', 'Next day', 30),
    ('economy',  'Economy',  96);

-- The depot dimension is the SCD2 table; a view keeps BI out of silver
CREATE VIEW gold.dim_depot AS
SELECT depot_sk, depot_code, depot_name, region, sort_capacity,
       valid_from, valid_to, valid_to IS NULL AS is_current
FROM silver.depots;
```

`iso_week` belongs with `iso_year`: 1 January can fall in week 52 or 53 of
the previous ISO year. "Same week" comparisons are simplest as
`date_trunc('week', a) = date_trunc('week', b)`.

A view over silver is enough while silver and gold live in the same database;
materialize the dimension when it needs its own indexes or attributes derived
from several sources.

### Fact table

Grain: one row per delivered parcel. The fact stores the surrogate key of the
depot version valid at delivery time, so reports by region stay correct after a
depot moves.

```sql
CREATE TABLE gold.fact_delivery (
    delivered_date_key integer NOT NULL,      -- dim_calendar
    depot_sk           bigint NOT NULL,       -- dim_depot (version at delivery time)
    service_code       text NOT NULL,         -- dim_service
    shipper_code       text NOT NULL,         -- degenerate: no shipper dimension yet
    parcel_ref         text NOT NULL,
    weight_g           integer,
    attempts           smallint NOT NULL,
    transit_hours      numeric(7,1) NOT NULL,
    on_time            boolean NOT NULL,
    load_id            bigint NOT NULL,
    PRIMARY KEY (parcel_ref, delivered_date_key)
) PARTITION BY RANGE (delivered_date_key);

CREATE TABLE gold.fact_delivery_2026_12 PARTITION OF gold.fact_delivery
    FOR VALUES FROM (20261201) TO (20270101);
CREATE TABLE gold.fact_delivery_2027_01 PARTITION OF gold.fact_delivery
    FOR VALUES FROM (20270101) TO (20270201);

CREATE INDEX fact_delivery_depot_idx ON gold.fact_delivery (depot_sk);
```

Foreign keys from facts to dimensions are optional in a warehouse: they cost
load time and the load already resolves the keys. If you leave them out, add
an orphan check to the quality gate (below).

The fact load replaces one business day. The day boundary is a decision, not a
session setting: convert with an explicit reporting time zone.

```sql
CREATE PROCEDURE etl.load_fact_delivery(in_run_id bigint, in_day date)
LANGUAGE plpgsql
AS $$
DECLARE
    co_report_tz constant text := 'Europe/London';
    l_key     integer := to_char(in_day, 'YYYYMMDD')::integer;
    l_from    timestamptz := in_day::timestamp AT TIME ZONE co_report_tz;
    l_to      timestamptz := (in_day + 1)::timestamp AT TIME ZONE co_report_tz;
    l_written bigint;
BEGIN
    DELETE FROM gold.fact_delivery WHERE delivered_date_key = l_key;

    INSERT INTO gold.fact_delivery (delivered_date_key, depot_sk, service_code, shipper_code,
                                    parcel_ref, weight_g, attempts, transit_hours, on_time, load_id)
    SELECT l_key, d.depot_sk, p.service_code, p.shipper_code, p.parcel_ref, p.weight_g,
           p.failed_attempts + 1,
           round(extract(epoch FROM p.delivered_at - p.collected_at) / 3600, 1),
           p.delivered_at <= p.collected_at + make_interval(hours => s.sla_hours),
           in_run_id
    FROM silver.parcels p
    JOIN gold.dim_service s ON s.service_code = p.service_code
    JOIN silver.depots d
      ON d.depot_code = p.delivery_depot
     AND p.delivered_at >= d.valid_from
     AND (d.valid_to IS NULL OR p.delivered_at < d.valid_to)
    WHERE p.delivered_at >= l_from AND p.delivered_at < l_to
      AND p.collected_at IS NOT NULL;
    GET DIAGNOSTICS l_written = ROW_COUNT;

    CALL etl.log_load(in_run_id, 'silver.parcels', 'gold.fact_delivery', l_written, l_written);
END;
$$;
```

Inner joins silently drop facts whose dimension member is missing. Either
guarantee the member exists (here: first versions start at `-infinity`), or
left-join and map misses to an "unknown" member row, and count both cases in
the quality gate.

### Aggregates and materialized views

Store sums and counts in aggregate tables, not averages: an average of daily
averages is not the monthly average. Compute ratios at query time.

```sql
CREATE TABLE gold.agg_depot_day (
    date_key          integer NOT NULL,
    depot_code        text NOT NULL,
    region            text NOT NULL,
    parcels           bigint NOT NULL,
    late_parcels      bigint NOT NULL,
    transit_hours_sum numeric NOT NULL,
    weight_kg_sum     numeric NOT NULL,
    PRIMARY KEY (date_key, depot_code)
);

CREATE PROCEDURE etl.refresh_agg_depot_day(in_run_id bigint, in_day date)
LANGUAGE plpgsql
AS $$
DECLARE
    l_key     integer := to_char(in_day, 'YYYYMMDD')::integer;
    l_written bigint;
BEGIN
    -- DELETE, not TRUNCATE: dashboards keep reading the old rows until commit
    DELETE FROM gold.agg_depot_day WHERE date_key = l_key;

    INSERT INTO gold.agg_depot_day
    SELECT f.delivered_date_key, d.depot_code, d.region,
           count(*), count(*) FILTER (WHERE NOT f.on_time),
           sum(f.transit_hours), coalesce(sum(f.weight_g), 0) / 1000.0
    FROM gold.fact_delivery f
    JOIN silver.depots d ON d.depot_sk = f.depot_sk
    WHERE f.delivered_date_key = l_key
    GROUP BY f.delivered_date_key, d.depot_code, d.region;
    GET DIAGNOSTICS l_written = ROW_COUNT;

    CALL etl.log_load(in_run_id, 'gold.fact_delivery', 'gold.agg_depot_day', l_written, l_written);
END;
$$;
```

A materialized view fits a whole-table summary that is cheap enough to
recompute. `REFRESH ... CONCURRENTLY` lets queries keep reading during the
refresh (it takes an EXCLUSIVE lock instead of ACCESS EXCLUSIVE) but needs a
populated view and a unique index on plain columns, without `WHERE`, covering
all rows; it is slower than a plain refresh when much of the view changes.

```sql
CREATE MATERIALIZED VIEW gold.mv_shipper_month AS
SELECT f.shipper_code,
       c.cal_year,
       c.cal_month,
       count(*)                          AS parcels,
       count(*) FILTER (WHERE NOT f.on_time) AS late_parcels
FROM gold.fact_delivery f
JOIN gold.dim_calendar c ON c.date_key = f.delivered_date_key
GROUP BY f.shipper_code, c.cal_year, c.cal_month;

CREATE UNIQUE INDEX mv_shipper_month_uk ON gold.mv_shipper_month (shipper_code, cal_year, cal_month);
```

| Need | Materialized view | Table maintained by the load |
|---|---|---|
| Refresh only the changed day | No, always the whole view | Yes |
| Keep history the source no longer has | No | Yes |
| Per-row lineage (`load_id`) | No | Yes |
| Least code | Yes | No |

## Quality Gates

Rules live in a table so new checks need no code change. Each rule is a query
that returns the offending rows; the gate counts them, records the result, and
fails the run if an `error` rule found anything. Only the warehouse owner may
write this table: its SQL runs with the loader's privileges.

```sql
CREATE TABLE etl.quality_rules (
    rule_name  text PRIMARY KEY,
    target_rel text NOT NULL,
    severity   text NOT NULL CHECK (severity IN ('error', 'warn')),
    bad_rows   text NOT NULL            -- SELECT returning the rows that break the rule
);

CREATE TABLE etl.quality_results (
    run_id     bigint NOT NULL REFERENCES etl.load_runs,
    rule_name  text NOT NULL REFERENCES etl.quality_rules,
    bad_count  bigint NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, rule_name)
);

INSERT INTO etl.quality_rules VALUES
    ('fact_delivery_orphan_depot', 'gold.fact_delivery', 'error',
     'SELECT 1 FROM gold.fact_delivery f WHERE NOT EXISTS
        (SELECT 1 FROM silver.depots d WHERE d.depot_sk = f.depot_sk)'),
    ('fact_delivery_negative_transit', 'gold.fact_delivery', 'error',
     'SELECT 1 FROM gold.fact_delivery WHERE transit_hours < 0'),
    ('parcels_delivered_not_collected', 'silver.parcels', 'warn',
     'SELECT 1 FROM silver.parcels WHERE delivered_at IS NOT NULL AND collected_at IS NULL');

CREATE PROCEDURE etl.check_quality(in_run_id bigint, in_target text)
LANGUAGE plpgsql
AS $$
DECLARE
    r_rule   etl.quality_rules%ROWTYPE;
    l_bad    bigint;
    t_failed text[] := '{}';
BEGIN
    FOR r_rule IN
        SELECT * FROM etl.quality_rules WHERE target_rel = in_target ORDER BY rule_name
    LOOP
        EXECUTE format('SELECT count(*) FROM (%s) AS bad', r_rule.bad_rows) INTO l_bad;

        INSERT INTO etl.quality_results (run_id, rule_name, bad_count)
        VALUES (in_run_id, r_rule.rule_name, l_bad)
        ON CONFLICT (run_id, rule_name) DO UPDATE SET bad_count = EXCLUDED.bad_count,
                                                      checked_at = EXCLUDED.checked_at;

        IF l_bad > 0 AND r_rule.severity = 'error' THEN
            t_failed := t_failed || format('%s (%s rows)', r_rule.rule_name, l_bad);
        ELSIF l_bad > 0 THEN
            RAISE WARNING 'quality rule % found % rows', r_rule.rule_name, l_bad;
        END IF;
    END LOOP;

    IF cardinality(t_failed) > 0 THEN
        RAISE EXCEPTION 'quality gate failed for %: %', in_target, array_to_string(t_failed, ', ');
    END IF;
END;
$$;
```

`cardinality()` is 0 for an empty array, whereas `array_length(arr, 1)` returns
NULL, which makes `array_length(...) = 0` never true.

## Orchestrating a Daily Run

The top-level procedure commits the "running" row first, so a failed run
leaves a trace. Its steps run in a block with an exception handler, where
`COMMIT` is not allowed; the handler only records the error, and the
procedure logs and commits the failure after the block before re-raising.

```sql
CREATE PROCEDURE etl.run_daily(in_day date)
LANGUAGE plpgsql
AS $$
DECLARE
    l_run_id bigint;
    l_error  text;
    l_step   text;
BEGIN
    INSERT INTO etl.load_runs (pipeline, business_day)
    VALUES ('daily_delivery', in_day)
    RETURNING run_id INTO l_run_id;
    COMMIT;

    BEGIN
        l_step := 'silver scans';
        CALL etl.load_silver_scans(l_run_id);
        CALL etl.check_quality(l_run_id, 'silver.parcels');

        l_step := 'fact_delivery';
        CALL etl.load_fact_delivery(l_run_id, in_day);
        CALL etl.check_quality(l_run_id, 'gold.fact_delivery');

        l_step := 'aggregates';
        CALL etl.refresh_agg_depot_day(l_run_id, in_day);
        REFRESH MATERIALIZED VIEW CONCURRENTLY gold.mv_shipper_month;
        ANALYZE gold.fact_delivery;            -- autovacuum never analyzes the partitioned parent
    EXCEPTION
        WHEN OTHERS THEN
            l_error := format('%s: %s', l_step, SQLERRM);
    END;

    UPDATE etl.load_runs
       SET finished_at = clock_timestamp(),
           status = CASE WHEN l_error IS NULL THEN 'succeeded' ELSE 'failed' END,
           error_text = l_error
     WHERE run_id = l_run_id;
    COMMIT;

    IF l_error IS NOT NULL THEN
        RAISE EXCEPTION 'run % failed at %', l_run_id, l_error;
    END IF;
END;
$$;

CALL etl.run_daily(DATE '2026-12-28');

SELECT run_id, pipeline, status, error_text, finished_at - started_at AS took
FROM etl.load_runs ORDER BY run_id;
```

The exception handler rolls back everything the block did, so a failed run
leaves silver and gold as they were before it, and the next run repeats the
whole day. A scheduler (`pg_cron`, cron with `psql`, or an orchestrator) issues
the `CALL` as a top-level statement, not inside `BEGIN ... COMMIT`.
`REFRESH MATERIALIZED VIEW CONCURRENTLY` is allowed here because it is a plain
statement inside the procedure's transaction; `VACUUM` is not and must be
scheduled separately.

## Lineage Queries

`etl.table_loads` records which relation fed which in every run. That is
enough for impact analysis ("what breaks if I change this table?") and for
tracing a gold row back to its batch:

```sql
-- Everything upstream of a gold table, with distance
WITH RECURSIVE edges AS (
    SELECT DISTINCT source_rel, target_rel FROM etl.table_loads
),
upstream AS (
    SELECT e.source_rel, e.target_rel, 1 AS hops
    FROM edges e WHERE e.target_rel = 'gold.agg_depot_day'
    UNION
    SELECT e.source_rel, e.target_rel, u.hops + 1
    FROM edges e JOIN upstream u ON e.target_rel = u.source_rel
    WHERE u.hops < 10                       -- guard against cycles
)
SELECT source_rel, target_rel, min(hops) AS hops
FROM upstream GROUP BY source_rel, target_rel ORDER BY hops, source_rel;

-- Which run produced a fact row, and what it read
SELECT f.parcel_ref, r.run_id, r.business_day, r.status, t.source_rel, t.rows_read
FROM gold.fact_delivery f
JOIN etl.load_runs r ON r.run_id = f.load_id
JOIN etl.table_loads t ON t.run_id = r.run_id AND t.target_rel = 'gold.fact_delivery'
WHERE f.parcel_ref = 'PX-1002';
```

Column-level lineage is rarely worth maintaining by hand; if you need it,
derive it from the procedure source in CI rather than from runtime logging.

## Physical Design

| Topic | Guidance |
|---|---|
| Partitioning | Range-partition bronze by landing time and large facts by date key. Partition pruning needs the partition key in the `WHERE` clause; archive with `DETACH PARTITION ... CONCURRENTLY` (14+; not inside a transaction block, and not while the table has a default partition). |
| Identity on partitioned tables | Before PostgreSQL 17 a partition does not use its parent's identity column: insert through the parent, or `INSERT` into a partition fails on the NULL key. |
| Bronze indexes | BRIN on the landing timestamp; no B-trees unless a load filters on another column. |
| Fact indexes | One B-tree per dimension key that queries filter on. Indexes sharing a leading column largely duplicate each other, and every index slows the load. |
| Large initial loads | Load, then create indexes and constraints, then `ANALYZE`. |
| Staging tables | Temporary tables (session-private, never autovacuumed: `ANALYZE` them if large) or `UNLOGGED` tables (not crash-safe, not replicated, emptied after a crash). |
| Append-only tables | The default `fillfactor` (100) is right; lower it only on tables updated in place. |
| Statistics | `ANALYZE` changed tables at the end of each load; add extended statistics (`CREATE STATISTICS`) for correlated dimension columns. |

```sql
-- Statistics for a correlated pair the planner otherwise treats as independent
CREATE STATISTICS depots_region_code_stats (dependencies, ndistinct)
    ON region, depot_code FROM silver.depots;
ANALYZE silver.depots;

-- What the last runs did, slowest steps first
SELECT r.run_id, t.target_rel, t.rows_read, t.rows_written,
       t.logged_at - lag(t.logged_at, 1, r.started_at)
           OVER (PARTITION BY r.run_id ORDER BY t.logged_at) AS step_time
FROM etl.load_runs r
JOIN etl.table_loads t ON t.run_id = r.run_id
ORDER BY step_time DESC NULLS LAST
LIMIT 20;
```

## Pipeline Review Checklist

- [ ] Every bronze row carries `load_id` and `landed_at`; bronze is never updated.
- [ ] Silver loads cast through validation and send failures to `silver.rejects`.
- [ ] Re-running any step for the same batch or day changes nothing.
- [ ] Watermarked reads use an overlap window and idempotent writes.
- [ ] SCD2 tables have one current version per key (partial unique index) and no
      overlapping versions (exclusion constraint, or `WITHOUT OVERLAPS` on 18+).
- [ ] Facts store the dimension version valid at event time; day boundaries use
      an explicit time zone.
- [ ] Aggregates store sums and counts, not averages.
- [ ] Gold refreshes use `DELETE` + `INSERT` (or `REFRESH ... CONCURRENTLY`), not
      `TRUNCATE`, while BI reads.
- [ ] The orchestration procedure is not `SECURITY DEFINER` and is called at top level.
- [ ] Partitioned parents and large temp tables are analyzed after loads.

# Time-Series Data in PostgreSQL

Patterns for append-mostly, time-stamped data (sensor readings, metrics,
logs, prices) using core PostgreSQL only. Extensions can automate parts of
this: pg_partman creates and retires partitions, TimescaleDB adds hypertables,
compression and continuous aggregates. Related:
[partitioning.md](partitioning.md) (partitioning in general),
[window-functions.md](window-functions.md), [bulk-operations.md](bulk-operations.md)
(loading), [vacuum-maintenance.md](vacuum-maintenance.md).

## Rules of Thumb

| Decision | Default | Why |
|---|---|---|
| Key | `(series_id, ts)` as the primary key, no surrogate | Readings are identified by source and instant; a surrogate only adds an index |
| Time column | `timestamptz NOT NULL` | Absolute instants; DST and zone changes do not break ordering |
| Large tables | Range-partition on the time column | Retention becomes `DROP TABLE`; queries prune to a few partitions |
| Partition size | One partition per day, week or month, sized so its hot indexes fit in memory | Thousands of partitions slow planning and locking |
| Time index | BRIN when rows arrive roughly in time order | Tiny index; good for range scans over large spans |
| Per-series lookups | B-tree on `(series_id, ts)` | Latest value, short windows for one source |
| Retention | Drop or detach whole partitions | `DELETE` of old rows leaves bloat and costs WAL |
| Dashboards over long spans | Pre-aggregated rollup tables | Raw scans of months of data are slow at any index |
| Timestamps in ranges | Half-open: `ts >= a AND ts < b` | No double counting at bucket edges |

If readings get an ID outside the database (devices, multiple ingest
services) and that ID must be kept, store it as `uuid`; UUIDv7 (`uuidv7()`
on 18+) keeps inserts in time order. Otherwise do not add one.

## Table Shape

Two layouts, chosen by how stable the set of measured quantities is:

- **Wide**: one row per source and instant, one column per quantity. Smallest
  storage, simplest queries, typed columns. Use when quantities are known in
  advance; `NULL` costs one bit in the null bitmap.
- **Narrow**: one row per source, quantity and instant. Use when sources
  report different or changing quantity sets. Costs about 24 bytes of row
  header per value, so it is several times larger.

Column order affects alignment padding, not compression: PostgreSQL stores
whole rows. Put 8-byte types (`timestamptz`, `bigint`, `double precision`)
first, then 4- and 2-byte types, then variable-length columns.

```sql
CREATE TABLE data.weather_stations (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code        text NOT NULL UNIQUE,
    elevation_m integer
);

-- Wide layout, partitioned by month
CREATE TABLE data.observations (
    observed_at  timestamptz NOT NULL,
    station_id   bigint NOT NULL REFERENCES data.weather_stations (id),
    air_temp_c   double precision,
    pressure_hpa double precision,
    wind_ms      real,
    humidity_pct smallint CHECK (humidity_pct BETWEEN 0 AND 100),
    PRIMARY KEY (station_id, observed_at)
) PARTITION BY RANGE (observed_at);

-- Narrow layout for irregular quantities
CREATE TABLE data.station_readings (
    observed_at timestamptz NOT NULL,
    station_id  bigint NOT NULL,
    quantity    text NOT NULL,
    reading     double precision NOT NULL,
    PRIMARY KEY (station_id, quantity, observed_at)
);
```

A unique constraint or primary key on a partitioned table must include the
partition key columns, which `(station_id, observed_at)` does. Foreign keys
*from* a partitioned table work on all supported versions.

## Creating Partitions

```sql
CREATE TABLE data.observations_2025_06 PARTITION OF data.observations
    FOR VALUES FROM ('2025-06-01') TO ('2025-07-01');
CREATE TABLE data.observations_2025_07 PARTITION OF data.observations
    FOR VALUES FROM ('2025-07-01') TO ('2025-08-01');
```

Create partitions ahead of time from a scheduled job; an insert with no
matching partition fails. The function below creates the partition for each
of the next `in_ahead` months and skips months that already have one. It
checks the catalog, not the name, so it also copes with partitions someone
created by hand.

```sql
CREATE FUNCTION private.add_month_partitions(in_parent regclass, in_ahead integer)
RETURNS integer
LANGUAGE plpgsql
AS $$
DECLARE
    l_from    date;
    l_created integer := 0;
BEGIN
    FOR l_offset IN 0..in_ahead LOOP
        l_from := date_trunc('month', current_date)::date + make_interval(months => l_offset);
        CONTINUE WHEN EXISTS (
            SELECT 1
            FROM pg_inherits h
            WHERE h.inhparent = in_parent
              AND pg_get_expr((SELECT relpartbound FROM pg_class WHERE oid = h.inhrelid), h.inhrelid)
                  LIKE format('FOR VALUES FROM (%L)%%', l_from::timestamptz)
        );
        EXECUTE format(
            'CREATE TABLE %s PARTITION OF %s FOR VALUES FROM (%L) TO (%L)',
            in_parent::text || '_' || to_char(l_from, 'YYYY_MM'),
            in_parent, l_from, l_from + interval '1 month');
        l_created := l_created + 1;
    END LOOP;
    RETURN l_created;
END;
$$;

SELECT private.add_month_partitions('data.observations', 2);
```

Lock levels matter because partition maintenance runs next to live traffic
(checked on 15, 18 and 19):

| Operation | Lock on the partitioned parent |
|---|---|
| `CREATE TABLE ... PARTITION OF` | `ACCESS EXCLUSIVE` |
| `ALTER TABLE ... ATTACH PARTITION` | `SHARE UPDATE EXCLUSIVE` (the attached table gets `ACCESS EXCLUSIVE`) |
| `ALTER TABLE ... DETACH PARTITION` | `ACCESS EXCLUSIVE` |
| `DETACH PARTITION ... CONCURRENTLY` (14+) | `SHARE UPDATE EXCLUSIVE`; not in a transaction block, not with a default partition |
| `DROP TABLE <partition>` | `ACCESS EXCLUSIVE` |

`ACCESS EXCLUSIVE` waits behind every running query on the table and blocks
everything queued after it, so run these with a short `lock_timeout` and
retry. For busy tables prefer creating the table standalone, adding a
`CHECK` constraint that matches the bounds (so attach can skip its
validation scan), then `ATTACH PARTITION`.

**Default partition.** It catches rows that match no partition, but every
new partition then has to scan the default partition for rows that belong
to it, under an `ACCESS EXCLUSIVE` lock on the default partition, and
`DETACH ... CONCURRENTLY` is refused. Prefer creating partitions ahead and
alerting on insert failures; if you keep a default partition, keep it empty.

**Identity columns.** If a partitioned table has an identity column, before
PostgreSQL 17 only inserts through the parent get a value; inserting directly
into a partition fails with a `NOT NULL` violation. From 17, partitions share
the parent's sequence.

## Indexes

```sql
-- BRIN: one summary per range of pages; tiny, and effective when physical
-- order follows time (correlation near 1)
CREATE INDEX observations_observed_at_idx
    ON data.observations USING brin (observed_at) WITH (pages_per_range = 64);

SELECT tablename, correlation
FROM pg_stats
WHERE schemaname = 'data' AND attname = 'observed_at';
```

- BRIN only helps if rows arrive in roughly time order. Late or backfilled
  data lowers correlation; `minmax_multi` operator classes (14+, for example
  `timestamptz_minmax_multi_ops`) tolerate some outliers.
- New page ranges are summarized by vacuum, or immediately on insert with
  `WITH (autosummarize = on)`; an unsummarized range is always scanned.
- The primary key `(station_id, observed_at)` already serves "one station,
  recent window" queries, in either scan direction. Add `INCLUDE` columns
  only if index-only scans are measured to help.

An index on a partitioned table is created on every partition, and
`CREATE INDEX CONCURRENTLY` on the parent is rejected. To add one without
blocking writes, create it on the parent only, build each partition's index
concurrently, then attach them; the parent index becomes valid when every
partition has one. Run these as separate statements from a client (not in a
function or transaction):

```sql
CREATE INDEX observations_wind_idx ON ONLY data.observations (wind_ms);

CREATE INDEX CONCURRENTLY observations_2025_06_wind_idx ON data.observations_2025_06 (wind_ms);
ALTER INDEX data.observations_wind_idx ATTACH PARTITION data.observations_2025_06_wind_idx;
-- repeat for each partition
```

A partial index with a moving cut-off (`WHERE observed_at > now() - ...`) is
not possible: index predicates must be immutable. With time partitions,
pruning already limits work to recent data.

## Querying

Partition pruning needs a comparison on the partition key itself. Constants
are pruned at planning; `now()`, parameters and other stable expressions are
pruned when execution starts. Wrapping the column (`date(observed_at) = ...`,
`observed_at::date`) disables pruning and index use.

```sql
-- One station, last 6 hours
SELECT observed_at, air_temp_c
FROM data.observations
WHERE station_id = 42
  AND observed_at >= now() - interval '6 hours'
ORDER BY observed_at DESC;

-- Latest reading per station: one index probe per station
SELECT s.code, o.observed_at, o.air_temp_c
FROM data.weather_stations s
CROSS JOIN LATERAL (
    SELECT observed_at, air_temp_c
    FROM data.observations
    WHERE station_id = s.id
      AND observed_at >= now() - interval '1 day'
    ORDER BY observed_at DESC
    LIMIT 1
) o;
```

`SELECT DISTINCT ON (station_id) ... ORDER BY station_id, observed_at DESC`
returns the same result and is fine when it scans a small window anyway; the
`LATERAL` form wins when there are few series with many readings each. The
time bound in both lets old partitions be pruned.

### Buckets and Gaps

`date_trunc` gives calendar buckets (hour, day, month; with a time zone
argument for local days). `date_bin` (14+) gives fixed-width buckets aligned
to an origin, for example 10 minutes.

```sql
-- 10-minute buckets for one day, including empty ones
WITH buckets AS (
    SELECT b
    FROM generate_series(timestamptz '2025-06-14 00:00+00',
                         timestamptz '2025-06-14 23:50+00',
                         interval '10 minutes') AS b
), agg AS (
    SELECT date_bin('10 minutes', observed_at, timestamptz '2000-01-01 00:00+00') AS b,
           avg(air_temp_c) AS avg_temp,
           count(*)        AS samples
    FROM data.observations
    WHERE station_id = 42
      AND observed_at >= '2025-06-14 00:00+00'
      AND observed_at <  '2025-06-15 00:00+00'
    GROUP BY 1
)
SELECT buckets.b AS bucket_start, agg.avg_temp, coalesce(agg.samples, 0) AS samples
FROM buckets
LEFT JOIN agg USING (b)
ORDER BY bucket_start;

-- Local calendar days: the third argument truncates in that time zone
SELECT date_trunc('day', observed_at, 'Europe/Berlin') AS local_day,
       max(wind_ms) AS max_wind
FROM data.observations
WHERE observed_at >= '2025-06-01' AND observed_at < '2025-07-01'
GROUP BY 1;
```

```sql
-- Outages: pauses longer than 15 minutes between consecutive readings
SELECT station_id, prev_at AS silent_from, observed_at AS silent_until,
       observed_at - prev_at AS silence
FROM (
    SELECT station_id, observed_at,
           lag(observed_at) OVER (PARTITION BY station_id ORDER BY observed_at) AS prev_at
    FROM data.observations
    WHERE observed_at >= now() - interval '7 days'
) t
WHERE observed_at - prev_at > interval '15 minutes';

-- Smoothing: average over the preceding 30 minutes of time, not N rows,
-- so irregular sampling does not distort it
SELECT observed_at, pressure_hpa,
       avg(pressure_hpa) OVER (
           ORDER BY observed_at
           RANGE BETWEEN interval '30 minutes' PRECEDING AND CURRENT ROW
       ) AS pressure_30m
FROM data.observations
WHERE station_id = 42 AND observed_at >= now() - interval '1 day';
```

## Rollups

Store aggregates per closed bucket and recompute a bucket completely
instead of merging partial results: rerunning a job is then idempotent, and
late rows are picked up by recomputing their bucket. Keep sums and counts,
not averages, so coarser levels can be derived from finer ones.

```sql
CREATE TABLE data.observations_hourly (
    bucket       timestamptz NOT NULL,
    station_id   bigint NOT NULL,
    samples      integer NOT NULL,
    temp_sum     double precision,
    temp_min     double precision,
    temp_max     double precision,
    PRIMARY KEY (station_id, bucket)
);

CREATE PROCEDURE private.rollup_hour(in_hour timestamptz)
LANGUAGE sql
AS $$
    INSERT INTO data.observations_hourly AS h
           (bucket, station_id, samples, temp_sum, temp_min, temp_max)
    SELECT date_trunc('hour', in_hour), station_id,
           count(*), sum(air_temp_c), min(air_temp_c), max(air_temp_c)
    FROM data.observations
    WHERE observed_at >= date_trunc('hour', in_hour)
      AND observed_at <  date_trunc('hour', in_hour) + interval '1 hour'
    GROUP BY station_id
    ON CONFLICT (station_id, bucket) DO UPDATE
       SET samples  = excluded.samples,
           temp_sum = excluded.temp_sum,
           temp_min = excluded.temp_min,
           temp_max = excluded.temp_max;
$$;

-- Sample readings for the last full hour, then roll it up (twice: the
-- second run recomputes the same bucket)
INSERT INTO data.weather_stations (code, elevation_m) VALUES ('TXL-01', 36);
INSERT INTO data.observations (observed_at, station_id, air_temp_c)
SELECT date_trunc('hour', now()) - interval '1 hour' + g * interval '10 minutes',
       (SELECT id FROM data.weather_stations WHERE code = 'TXL-01'), 4.0 + g
FROM generate_series(0, 5) AS g;

CALL private.rollup_hour(now() - interval '1 hour');
CALL private.rollup_hour(now() - interval '1 hour');
SELECT bucket, samples, temp_sum / samples AS avg_temp, temp_min, temp_max
FROM data.observations_hourly;

-- Daily view derived from hourly rows: weighted correctly because it uses sums
SELECT date_trunc('day', bucket) AS day, station_id,
       sum(temp_sum) / nullif(sum(samples), 0) AS avg_temp
FROM data.observations_hourly
GROUP BY 1, 2;
```

A materialized view is simpler but always recomputes everything. If you use
one, give it a unique index on plain columns covering all rows, which
`REFRESH MATERIALIZED VIEW CONCURRENTLY` requires (concurrent refresh lets
readers continue but takes longer).

Schedule jobs with pg_cron or an external scheduler. pg_cron jobs are
created in the database named by `cron.database_name`; use
`cron.schedule_in_database` to run a job in another one.

```sql
SELECT cron.schedule('rollup-observations', '7 * * * *',
                     $$CALL private.rollup_hour(now() - interval '1 hour')$$);
```

## Retention

Remove old data by partition. The function reads each partition's upper bound
from the catalog, so it does not depend on naming. Dropping a partition takes
`ACCESS EXCLUSIVE` on the parent (see the lock table above), so give the job
a `lock_timeout`.

```sql
CREATE FUNCTION private.drop_partitions_before(in_parent regclass, in_cutoff timestamptz)
RETURNS SETOF text
LANGUAGE plpgsql
AS $$
DECLARE
    r_part record;
BEGIN
    FOR r_part IN
        SELECT h.inhrelid::regclass::text AS part,     -- name, kept after the drop
               substring(pg_get_expr(c.relpartbound, c.oid) FROM 'TO \(''([^'']+)''\)')::timestamptz AS upper_bound
        FROM pg_inherits h
        JOIN pg_class c ON c.oid = h.inhrelid
        WHERE h.inhparent = in_parent
          AND pg_get_expr(c.relpartbound, c.oid) <> 'DEFAULT'
    LOOP
        -- NULL: bound is MAXVALUE or not a single timestamp; never drop those
        CONTINUE WHEN r_part.upper_bound IS NULL OR r_part.upper_bound > in_cutoff;
        EXECUTE format('DROP TABLE %s', r_part.part);
        RETURN NEXT r_part.part;
    END LOOP;
END;
$$;

SELECT * FROM private.drop_partitions_before('data.observations', now() - interval '13 months');
```

To keep data before dropping it, detach the partition and archive it with
`pg_dump -t data.observations_2024_05` or a client-side `\copy ... TO`.
Server-side `COPY ... TO 'file'` writes on the database server and needs
superuser or the `pg_write_server_files` role. Deleting rows instead of
dropping partitions is only reasonable for small tables; see
[vacuum-maintenance.md](vacuum-maintenance.md) for the bloat it leaves.

## Ingest and Maintenance

- Load with `COPY` or multi-row `INSERT` in batches, not one transaction per
  reading; details in [bulk-operations.md](bulk-operations.md).
- Insert-only tables are vacuumed after inserts since 13
  (`autovacuum_vacuum_insert_threshold` 1000 and
  `autovacuum_vacuum_insert_scale_factor` 0.2). That keeps the visibility map
  current for index-only scans and freezes rows early. Lower the scale factor
  for large tables or partitions.
- Autovacuum never analyzes the partitioned parent itself, only its
  partitions. Run `ANALYZE` on the parent after large loads and periodically,
  otherwise queries that are planned against the whole hierarchy use stale
  statistics.
- Settings worth reviewing for heavy ingest: `max_wal_size` (fewer forced
  checkpoints), `checkpoint_completion_target` (0.9 is the default since 14),
  `effective_io_concurrency` (default 1 before 18, 16 from 18; raise on SSDs
  for bitmap heap scans such as BRIN). Raise `work_mem` per reporting role,
  not globally; it applies per sort or hash node.

```sql
ALTER TABLE data.station_readings
    SET (autovacuum_vacuum_insert_scale_factor = 0.05);

ANALYZE data.observations;

ALTER ROLE weather_reporting SET work_mem = '128MB';
```

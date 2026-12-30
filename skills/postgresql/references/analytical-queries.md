# Analytical Queries on a Star Schema

Reporting SQL for PostgreSQL warehouses: subtotals, pivots, distributions,
time series, rankings, cohorts, snapshot measures, and how to keep such queries
fast. Window function syntax and frames are covered in
[window-functions.md](window-functions.md); loading the tables is covered in
[data-warehousing-medallion.md](data-warehousing-medallion.md).

## Example Schema

The queries run against a parcel carrier's `gold` schema:

| Table | Grain | Useful columns |
|---|---|---|
| `fact_delivery` | One delivered parcel; range-partitioned by `delivered_on` (one partition per year) | `delivered_on`, `delivered_date_key`, `depot_sk`, `shipper_sk`, `service_code`, `charge`, `transit_hours`, `attempts`, `on_time` |
| `fact_depot_stock` | Parcels on hand per depot at the end of a day | `snapshot_date_key`, `depot_sk`, `parcels_on_hand` |
| `dim_calendar` | One day | `date_key`, `cal_date`, `cal_year`, `cal_quarter`, `cal_month`, `iso_year`, `iso_week`, `is_month_end` |
| `dim_depot` → `dim_region` | Depot, snowflaked to its region | `depot_code`, `region_code`, `region_name` |
| `dim_shipper` | Customer that sends parcels | `shipper_code`, `segment`, `signed_up_on` |

## Rules of Thumb

- One scan, many totals: use `GROUPING SETS`/`ROLLUP`/`CUBE` and
  `FILTER (WHERE ...)` instead of `UNION ALL` of several `GROUP BY` queries.
- Ratios come from sums: `sum(late) / sum(total)`, never the average of
  per-group percentages. Guard denominators with `NULLIF(x, 0)`.
- Filter on the column the fact is partitioned by, written as a plain range
  (`delivered_on >= ... AND delivered_on < ...`), so the planner can prune.
- A `WHERE` clause runs before window functions: to filter on a window result,
  or to keep rows that `lag()` must still see, filter in an outer query.
- Make window `ORDER BY` unique (add a key as tie-breaker) when the result
  depends on row order: running totals, `row_number()`, "first" rows.
- Money stays `numeric`. `percentile_cont`, `percent_rank` and `cume_dist`
  return `double precision`, and `round(x, n)` exists only for `numeric`: cast
  before rounding.
- Read plans with `EXPLAIN (ANALYZE, BUFFERS)` before adding indexes or memory.

## Subtotals in One Pass

```sql
-- Revenue by region and service, per-region subtotals, and a grand total.
-- grouping() returns 1 for a column rolled up in that row, which tells a
-- subtotal apart from a group whose value really is NULL.
SELECT CASE WHEN grouping(r.region_name) = 1 THEN 'All regions' ELSE r.region_name END AS region,
       CASE WHEN grouping(f.service_code) = 1 THEN 'All services' ELSE f.service_code END AS service,
       count(*)      AS parcels,
       sum(f.charge) AS revenue
FROM gold.fact_delivery f
JOIN gold.dim_depot d  ON d.depot_sk = f.depot_sk
JOIN gold.dim_region r ON r.region_code = d.region_code
WHERE f.delivered_on >= date '2026-01-01' AND f.delivered_on < date '2027-01-01'
GROUP BY ROLLUP (r.region_name, f.service_code)
ORDER BY grouping(r.region_name), r.region_name, grouping(f.service_code), f.service_code;
```

| Clause | Produces |
|---|---|
| `ROLLUP (a, b, c)` | `(a,b,c)`, `(a,b)`, `(a)`, `()`: hierarchies such as year → quarter → month |
| `CUBE (a, b)` | Every combination: `(a,b)`, `(a)`, `(b)`, `()` (2ⁿ sets) |
| `GROUPING SETS ((a), (b), ())` | Exactly the listed sets |

Sets can be combined: `GROUP BY c.cal_year, ROLLUP (c.cal_quarter, c.cal_month)`
keeps the year on every row and adds quarter and year subtotals.

```sql
-- Only the totals that a dashboard tile needs: per segment, per service, overall
SELECT s.segment, f.service_code, count(*) AS parcels,
       round(avg(f.transit_hours), 1) AS avg_transit_hours
FROM gold.fact_delivery f
JOIN gold.dim_shipper s ON s.shipper_sk = f.shipper_sk
WHERE f.delivered_on >= date '2026-10-01' AND f.delivered_on < date '2027-01-01'
GROUP BY GROUPING SETS ((s.segment), (f.service_code), ())
ORDER BY s.segment NULLS LAST, f.service_code NULLS LAST;
```

## Pivots with FILTER

Conditional aggregates turn rows into columns without a `CASE` inside every
aggregate:

```sql
SELECT d.depot_code,
       count(*) FILTER (WHERE f.service_code = 'same_day') AS same_day,
       count(*) FILTER (WHERE f.service_code = 'next_day') AS next_day,
       count(*) FILTER (WHERE f.service_code = 'economy')  AS economy,
       round(100.0 * count(*) FILTER (WHERE NOT f.on_time) / NULLIF(count(*), 0), 1) AS late_pct,
       count(*) FILTER (WHERE f.attempts > 1)              AS needed_redelivery
FROM gold.fact_delivery f
JOIN gold.dim_depot d ON d.depot_sk = f.depot_sk
WHERE f.delivered_on >= date '2026-12-01' AND f.delivered_on < date '2027-01-01'
GROUP BY d.depot_code
ORDER BY d.depot_code;
```

The column list must be known when the query is written. For columns that
depend on the data, either generate the SQL in the application or use
`crosstab()` from the `tablefunc` extension, whose output columns are still
declared in the call.

## Distributions

```sql
-- Median and tail transit times per service. Ordered-set aggregates sort
-- their input; percentile_cont interpolates, percentile_disc returns a real value.
SELECT f.service_code,
       round((percentile_cont(0.5)  WITHIN GROUP (ORDER BY f.transit_hours))::numeric, 1) AS p50_hours,
       round((percentile_cont(0.9)  WITHIN GROUP (ORDER BY f.transit_hours))::numeric, 1) AS p90_hours,
       percentile_disc(0.99) WITHIN GROUP (ORDER BY f.transit_hours)                     AS p99_hours,
       mode() WITHIN GROUP (ORDER BY f.attempts)                                         AS usual_attempts
FROM gold.fact_delivery f
WHERE f.delivered_on >= date '2026-01-01' AND f.delivered_on < date '2027-01-01'
GROUP BY f.service_code;

-- Several percentiles in one sort: pass an array of fractions
SELECT percentile_cont(ARRAY[0.25, 0.5, 0.75]) WITHIN GROUP (ORDER BY f.charge::float8) AS charge_quartiles
FROM gold.fact_delivery f
WHERE f.delivered_on >= date '2026-01-01' AND f.delivered_on < date '2027-01-01';

-- Histogram: width_bucket(value, low, high, n) gives 1..n inside the range,
-- 0 below it and n + 1 at or above high
SELECT width_bucket(f.weight_g, 0, 10000, 5) AS bucket,
       (width_bucket(f.weight_g, 0, 10000, 5) - 1) * 2000 AS from_g,
       count(*) AS parcels
FROM gold.fact_delivery f
GROUP BY bucket
ORDER BY bucket;
```

## Time Series

### Calendar spine for missing days

Grouping by day returns nothing for days without rows. Drive the query from
the calendar (or `generate_series`) and left-join the facts, so charts get
zeros instead of gaps:

```sql
SELECT c.cal_date,
       count(f.delivery_id)          AS parcels,      -- count(column) ignores the NULLs of missing days
       coalesce(sum(f.charge), 0)    AS revenue
FROM gold.dim_calendar c
LEFT JOIN gold.fact_delivery f
       ON f.delivered_on = c.cal_date
      AND f.depot_sk = (SELECT depot_sk FROM gold.dim_depot WHERE depot_code = 'EXE1')
WHERE c.cal_date >= date '2026-11-01' AND c.cal_date < date '2026-11-15'
GROUP BY c.cal_date
ORDER BY c.cal_date;
```

The filter on the fact side goes into the `ON` clause: in `WHERE` it would turn
the outer join back into an inner join.

### Rolling windows

`ROWS BETWEEN 6 PRECEDING` means "six earlier rows", which spans more than a
week when days are missing. `RANGE` with an interval offset counts calendar
time instead:

```sql
WITH daily AS (
    SELECT f.delivered_on AS day, sum(f.charge) AS revenue
    FROM gold.fact_delivery f
    WHERE f.depot_sk = 4
      AND f.delivered_on >= date '2026-09-01' AND f.delivered_on < date '2026-11-01'
    GROUP BY f.delivered_on
)
SELECT day,
       revenue,
       round(avg(revenue) OVER (ORDER BY day ROWS BETWEEN 6 PRECEDING AND CURRENT ROW), 2)
           AS avg_last_7_rows,
       round(avg(revenue) OVER (ORDER BY day RANGE BETWEEN interval '6 days' PRECEDING AND CURRENT ROW), 2)
           AS avg_last_7_days,
       count(*) OVER (ORDER BY day RANGE BETWEEN interval '6 days' PRECEDING AND CURRENT ROW)
           AS days_with_data
FROM daily
ORDER BY day;
```

Depot 4 (EXE1) has no weekend deliveries, so the two averages differ. To
treat missing days as zero rather than as absent, build the series on the
calendar spine first.

### Period over period

Join each period to the one it is compared with by key. `lag(x, 12)` assumes
exactly one row per month with none missing, and a `WHERE` placed next to it
would hide last year's rows from the window.

```sql
WITH monthly AS (
    SELECT date_trunc('month', f.delivered_on)::date AS month_start,
           sum(f.charge) AS revenue,
           count(*)      AS parcels
    FROM gold.fact_delivery f
    GROUP BY 1
)
SELECT cur.month_start,
       cur.revenue,
       prev.revenue AS revenue_year_before,
       round(100 * (cur.revenue - prev.revenue) / NULLIF(prev.revenue, 0), 1) AS yoy_pct,
       round(100 * (cur.revenue - prior.revenue) / NULLIF(prior.revenue, 0), 1) AS mom_pct
FROM monthly cur
LEFT JOIN monthly prev  ON prev.month_start  = cur.month_start - interval '1 year'
LEFT JOIN monthly prior ON prior.month_start = cur.month_start - interval '1 month'
WHERE cur.month_start >= date '2026-01-01'
ORDER BY cur.month_start;
```

Weekly comparisons use ISO weeks: group by `(iso_year, iso_week)` from the
calendar, never by `(cal_year, iso_week)`.

### Gaps and islands

Consecutive days collapse into one group when the day minus its position in
the sequence is constant. Number *distinct* days: numbering the fact rows would
give each delivery its own number.

```sql
-- Streaks of consecutive delivery days at depot 4, longest first
WITH days AS (
    SELECT DISTINCT f.delivered_on AS day
    FROM gold.fact_delivery f
    WHERE f.depot_sk = 4 AND f.delivered_on >= date '2026-01-01'
),
grouped AS (
    SELECT day, day - row_number() OVER (ORDER BY day)::integer AS streak_id
    FROM days
)
SELECT min(day) AS first_day, max(day) AS last_day, count(*) AS days
FROM grouped
GROUP BY streak_id
ORDER BY days DESC, first_day
LIMIT 5;

-- The gaps themselves: days on the calendar with no delivery at that depot.
-- NOT EXISTS, not NOT IN: a single NULL in a NOT IN list makes it match nothing.
SELECT c.cal_date
FROM gold.dim_calendar c
WHERE c.cal_date BETWEEN date '2026-03-01' AND date '2026-03-31'
  AND NOT EXISTS (SELECT 1 FROM gold.fact_delivery f
                  WHERE f.depot_sk = 4 AND f.delivered_on = c.cal_date)
ORDER BY c.cal_date;
```

## Rankings and Top-N

```sql
-- Top 5 shippers by 2026 revenue; WITH TIES (13+) also returns rows equal to the 5th
SELECT s.shipper_code, sum(f.charge) AS revenue
FROM gold.fact_delivery f
JOIN gold.dim_shipper s ON s.shipper_sk = f.shipper_sk
WHERE f.delivered_on >= date '2026-01-01' AND f.delivered_on < date '2027-01-01'
GROUP BY s.shipper_code
ORDER BY revenue DESC
FETCH FIRST 5 ROWS WITH TIES;

-- Top 3 shippers per region: rank inside each partition, filter outside
SELECT region_name, shipper_code, revenue, pos
FROM (
    SELECT r.region_name, s.shipper_code, sum(f.charge) AS revenue,
           row_number() OVER (PARTITION BY r.region_name
                              ORDER BY sum(f.charge) DESC, s.shipper_code) AS pos
    FROM gold.fact_delivery f
    JOIN gold.dim_shipper s ON s.shipper_sk = f.shipper_sk
    JOIN gold.dim_depot d   ON d.depot_sk = f.depot_sk
    JOIN gold.dim_region r  ON r.region_code = d.region_code
    WHERE f.delivered_on >= date '2026-01-01' AND f.delivered_on < date '2027-01-01'
    GROUP BY r.region_name, s.shipper_code
) ranked
WHERE pos <= 3
ORDER BY region_name, pos;
```

Use `row_number()` for exactly *n* per group, `rank()` to keep ties (and skip
positions after them), `dense_rank()` for "the top *n* distinct values". When
the groups are few and each has an index on the ranking column, a
`LATERAL (... ORDER BY ... LIMIT n)` per group can read far fewer rows than
ranking everything.

### Concentration (Pareto)

Which shippers make up 80% of revenue? Include the shipper that crosses the
line: compare the running total *before* the current row with the threshold.

```sql
WITH per_shipper AS (
    SELECT f.shipper_sk, sum(f.charge) AS revenue
    FROM gold.fact_delivery f
    WHERE f.delivered_on >= date '2026-01-01' AND f.delivered_on < date '2027-01-01'
    GROUP BY f.shipper_sk
),
running AS (
    SELECT shipper_sk, revenue,
           sum(revenue) OVER (ORDER BY revenue DESC, shipper_sk) AS cum_revenue,
           sum(revenue) OVER ()                                  AS all_revenue
    FROM per_shipper
)
SELECT count(*)                                         AS shippers_for_80_pct,
       (SELECT count(*) FROM per_shipper)               AS shippers_total,
       round(100 * max(cum_revenue) / max(all_revenue), 1) AS share_covered_pct
FROM running
WHERE cum_revenue - revenue < 0.8 * all_revenue;
```

## Cohorts and Retention

Assign each shipper to the month of its first delivery, then count how many are
still active *n* months later.

```sql
WITH first_month AS (
    SELECT f.shipper_sk, min(date_trunc('month', f.delivered_on))::date AS cohort
    FROM gold.fact_delivery f
    GROUP BY f.shipper_sk
),
activity AS (
    SELECT DISTINCT f.shipper_sk, date_trunc('month', f.delivered_on)::date AS active_month
    FROM gold.fact_delivery f
),
offsets AS (
    SELECT fm.cohort, a.shipper_sk,
           (extract(year FROM age(a.active_month, fm.cohort)) * 12
            + extract(month FROM age(a.active_month, fm.cohort)))::integer AS month_no
    FROM first_month fm
    JOIN activity a ON a.shipper_sk = fm.shipper_sk
)
SELECT cohort,
       count(DISTINCT shipper_sk) FILTER (WHERE month_no = 0) AS size,
       round(100.0 * count(DISTINCT shipper_sk) FILTER (WHERE month_no = 1)
             / count(DISTINCT shipper_sk) FILTER (WHERE month_no = 0), 0) AS m1_pct,
       round(100.0 * count(DISTINCT shipper_sk) FILTER (WHERE month_no = 3)
             / count(DISTINCT shipper_sk) FILTER (WHERE month_no = 0), 0) AS m3_pct,
       round(100.0 * count(DISTINCT shipper_sk) FILTER (WHERE month_no = 6)
             / count(DISTINCT shipper_sk) FILTER (WHERE month_no = 0), 0) AS m6_pct
FROM offsets
WHERE cohort >= date '2025-06-01' AND cohort < date '2026-01-01'
GROUP BY cohort
ORDER BY cohort;
```

Recent cohorts have not had six months yet; their late columns read 0 rather
than "unknown". Blank them with a `CASE` on
`cohort + interval 'n months' <= current month` when that matters.

Per-customer value works the same way: aggregate per shipper first (revenue,
first and last delivery, active months), then summarize per cohort or segment.
Do not compute "average order value" as `avg(charge)` over joined rows when
one order can have several fact rows; divide `sum(charge)` by
`count(DISTINCT order_key)`.

## Snapshot Measures (Semi-Additive)

Stock levels can be summed across depots on one day, but not across days: 300
parcels on hand on Monday and 300 on Tuesday are not 600. Pick one snapshot per
period (last, or average) and sum only across the other dimensions.

```sql
-- Parcels on hand at month end, per region: last snapshot of each month
SELECT c.cal_year, c.cal_month, r.region_name, sum(s.parcels_on_hand) AS on_hand_at_month_end
FROM gold.fact_depot_stock s
JOIN gold.dim_calendar c ON c.date_key = s.snapshot_date_key
JOIN gold.dim_depot d    ON d.depot_sk = s.depot_sk
JOIN gold.dim_region r   ON r.region_code = d.region_code
WHERE c.is_month_end
  AND c.cal_date >= date '2026-01-01'
GROUP BY c.cal_year, c.cal_month, r.region_name
ORDER BY c.cal_year, c.cal_month, r.region_name;

-- Average daily stock per depot and month (averages across time, sums nothing)
SELECT d.depot_code, c.cal_month, round(avg(s.parcels_on_hand)) AS avg_on_hand
FROM gold.fact_depot_stock s
JOIN gold.dim_calendar c ON c.date_key = s.snapshot_date_key
JOIN gold.dim_depot d    ON d.depot_sk = s.depot_sk
WHERE c.cal_year = 2026 AND c.cal_quarter = 2
GROUP BY d.depot_code, c.cal_month
ORDER BY d.depot_code, c.cal_month;
```

`is_month_end` assumes a snapshot exists on the last calendar day. If snapshots
can be missing, take the latest one per month and depot with
`DISTINCT ON (month, depot_sk) ... ORDER BY month, depot_sk, snapshot_date_key DESC`.

## Star and Snowflake Joins

PostgreSQL has no special star-join operator: it hash-joins the filtered
dimensions to the fact. What helps:

- Put selective filters on dimension columns; the planner applies them before
  the join and, with a nested loop or bitmap plan, can use an index on the fact's
  foreign key column.
- Snowflaked dimensions (`dim_depot` → `dim_region`) add a join to every
  query. Flatten them in a view (or in the dimension table itself) so reports
  write one join:

```sql
CREATE VIEW gold.v_depot AS
SELECT d.depot_sk, d.depot_code, d.depot_name, d.is_current,
       r.region_code, r.region_name, r.country
FROM gold.dim_depot d
JOIN gold.dim_region r ON r.region_code = d.region_code;

SELECT v.region_name, count(*) AS late_parcels
FROM gold.fact_delivery f
JOIN gold.v_depot v ON v.depot_sk = f.depot_sk
WHERE NOT f.on_time
  AND f.delivered_on >= date '2026-12-01' AND f.delivered_on < date '2027-01-01'
GROUP BY v.region_name;
```

- `count(DISTINCT ...)` sorts every value and cannot be split into parallel
  partial aggregates; on big facts, pre-aggregate the distinct set per day and combine,
  or count distinct only on the filtered subset.
- Where a filter sits relative to a `GROUP BY` subquery usually does not matter:
  the planner pushes conditions on grouping columns into the subquery. It
  cannot push them through window functions, `LIMIT`/`OFFSET`, `DISTINCT ON`,
  or volatile functions, and conditions on aggregates belong in `HAVING`.

## Pre-Aggregation

Queries that dashboards run every few minutes should read a summary, not the
fact table. Summaries built by the load (delete and re-insert the changed
days) and materialized views are compared in
[data-warehousing-medallion.md](data-warehousing-medallion.md#aggregates-and-materialized-views).
Build coarse summaries from finer ones:

```sql
CREATE MATERIALIZED VIEW gold.mv_depot_day AS
SELECT f.delivered_on, f.depot_sk,
       count(*)                          AS parcels,
       count(*) FILTER (WHERE NOT f.on_time) AS late,
       sum(f.charge)                     AS revenue,
       sum(f.transit_hours)              AS transit_hours_sum
FROM gold.fact_delivery f
GROUP BY f.delivered_on, f.depot_sk;

CREATE UNIQUE INDEX mv_depot_day_uk ON gold.mv_depot_day (delivered_on, depot_sk);

-- Monthly figures from the daily summary; averages recomputed from sums
CREATE MATERIALIZED VIEW gold.mv_depot_month AS
SELECT date_trunc('month', delivered_on)::date AS month_start, depot_sk,
       sum(parcels) AS parcels, sum(late) AS late, sum(revenue) AS revenue,
       round(sum(transit_hours_sum) / NULLIF(sum(parcels), 0), 1) AS avg_transit_hours
FROM gold.mv_depot_day
GROUP BY 1, 2;

CREATE UNIQUE INDEX mv_depot_month_uk ON gold.mv_depot_month (month_start, depot_sk);

-- Refresh bottom-up. CONCURRENTLY keeps readers running and needs the unique index.
REFRESH MATERIALIZED VIEW CONCURRENTLY gold.mv_depot_day;
REFRESH MATERIALIZED VIEW CONCURRENTLY gold.mv_depot_month;
```

PostgreSQL does not record when a materialized view was last refreshed; log it
from the job that refreshes it.

## Making Analytical Queries Fast

### Memory for sorts and hashes

`work_mem` (default 4MB) is the budget of *each* sort or hash node, per
worker process, so one query can use several multiples of it. Hash aggregates
and hash joins may use `work_mem × hash_mem_multiplier` (default 2.0 since
PostgreSQL 15). Raise them for one transaction rather than globally:

```sql
BEGIN;
SET LOCAL work_mem = '256MB';
SET LOCAL hash_mem_multiplier = 4.0;
EXPLAIN (ANALYZE, BUFFERS)
SELECT f.shipper_sk, f.service_code, count(*), sum(f.charge)
FROM gold.fact_delivery f
GROUP BY f.shipper_sk, f.service_code;
COMMIT;
```

In the plan, look for `Sort Method: external merge` or `Batches:` greater
than 1 on hash nodes (spilled to disk), and for estimated vs actual row counts
that differ by orders of magnitude (stale or missing statistics).

### Parallel query

| Setting | Default | Meaning |
|---|---|---|
| `max_parallel_workers_per_gather` | 2 | Workers one Gather node may use (0 disables parallel query) |
| `max_parallel_workers` | 8 | Workers for parallel queries across the server, taken from `max_worker_processes` |
| `min_parallel_table_scan_size` | 8MB | Smaller tables are not scanned in parallel |
| `parallel_setup_cost`, `parallel_tuple_cost` | 1000, 0.1 | Planner costs that make parallel plans win only for big inputs |

A parallel plan shows `Gather` or `Gather Merge` with `Partial Aggregate` and
`Finalize Aggregate`. No parallel plan is used for queries that write data or
lock rows (commands that create and fill a table from a query are the
exception: `CREATE TABLE AS`, `SELECT INTO`, `CREATE`/`REFRESH MATERIALIZED
VIEW`), for cursors and PL/pgSQL `FOR` loops over a query, or when the query
calls a function marked `PARALLEL UNSAFE` (the default for user functions).

```sql
-- Compare plans with and without workers (session only)
SET max_parallel_workers_per_gather = 4;
EXPLAIN SELECT f.service_code, sum(f.charge) FROM gold.fact_delivery f GROUP BY f.service_code;
SET max_parallel_workers_per_gather = 0;
EXPLAIN SELECT f.service_code, sum(f.charge) FROM gold.fact_delivery f GROUP BY f.service_code;
RESET max_parallel_workers_per_gather;
```

`debug_parallel_query` (named `force_parallel_mode` before PostgreSQL 16) is a
testing aid, not a performance setting.

### Indexes for analytical access

```sql
-- Facts appended in date order: a BRIN index is tiny and prunes block ranges
CREATE INDEX fact_delivery_on_brin ON gold.fact_delivery USING brin (delivered_on);

-- Selective filters on a dimension key: plain B-tree per key; the planner
-- combines several with BitmapAnd
CREATE INDEX fact_delivery_shipper_idx ON gold.fact_delivery (shipper_sk);

-- A recurring narrow question: partial index
CREATE INDEX fact_delivery_late_idx ON gold.fact_delivery (delivered_on) WHERE NOT on_time;

-- Index-only scans for a frequent aggregate
CREATE INDEX fact_delivery_depot_day_idx ON gold.fact_delivery (depot_sk, delivered_on) INCLUDE (charge);
```

- Full scans are normal for queries that touch a large share of the fact; an
  index only pays off for selective filters.
- An expression index must use `IMMUTABLE` expressions:
  `extract(year FROM some_date)` works on a `date`, but on `timestamptz` the
  result depends on the session time zone; use `(ts AT TIME ZONE 'UTC')` inside
  the expression. Better still, rewrite `WHERE extract(year FROM d) = 2026` as
  a range on `d`, which needs no extra index and allows partition pruning.
- The `bloom` contrib index answers equality on any subset of its columns but
  ships operator classes for `int4` and `text` only.

### Statistics

```sql
-- More detailed histograms for a skewed column used in filters and GROUP BY
ALTER TABLE gold.fact_delivery ALTER COLUMN shipper_sk SET STATISTICS 1000;

-- Columns whose values depend on each other (multi-column estimates)
CREATE STATISTICS fact_delivery_depot_service (ndistinct, dependencies)
    ON depot_sk, service_code FROM gold.fact_delivery;

-- Autovacuum does not analyze partitioned parents: do it after big loads
ANALYZE gold.fact_delivery;

SELECT attname, n_distinct, null_frac
FROM pg_stats
WHERE schemaname = 'gold' AND tablename = 'fact_delivery_2026'
ORDER BY attname;
```

### Partition pruning

```sql
-- Pruned to one partition: a plain range on the partition key
EXPLAIN SELECT sum(charge) FROM gold.fact_delivery
WHERE delivered_on >= date '2026-03-01' AND delivered_on < date '2026-04-01';

-- Not pruned: the key is wrapped in a function
EXPLAIN SELECT sum(charge) FROM gold.fact_delivery
WHERE extract(month FROM delivered_on) = 3 AND extract(year FROM delivered_on) = 2026;
```

Filters on `delivered_date_key` or on calendar attributes (`c.cal_month = 3`)
do not prune either, because this fact is partitioned by `delivered_on` (the
loading example in data-warehousing-medallion.md partitions by the integer
date key instead; prune on whichever column the table is partitioned by). Join
to the calendar for labels, but filter on the partition key.

## Quick Fixes

| Symptom | Cause | Fix |
|---|---|---|
| Subtotal rows look like NULL groups | Rolled-up columns are NULL | Label them with `grouping()` |
| Monthly average differs from the dashboard | Averages of averages | Store and sum numerators and denominators |
| YoY figures shifted | `lag(x, 12)` over months with gaps | Join to the same period by key |
| Rolling average spans 9 days | `ROWS` frame over missing days | `RANGE ... interval` frame or a calendar spine |
| Gap query returns nothing | `NOT IN` with a NULL in the list | `NOT EXISTS` |
| Duplicate-looking totals with `SELECT DISTINCT` | Joins multiplied rows before aggregation | Aggregate before joining, or fix the join grain |
| `UNION` slow | Removes duplicates with a sort or hash | `UNION ALL` when the branches cannot overlap |
| Correlated subquery in the `SELECT` list | Shows as a SubPlan executed once per outer row | Join to a pre-aggregated subquery |
| All partitions scanned | Function on the partition key, or filter on another column | Plain range on the partition key |
| Query spills to disk | `work_mem` too low for the sort or hash | `SET LOCAL work_mem` for that query |

# Window Functions

A window function computes a value for each row from a set of related rows
(its window) without collapsing them the way `GROUP BY` does. Reporting
queries built on them: [analytical-queries.md](analytical-queries.md);
time-bucketed data: [time-series.md](time-series.md).

## How a Window Is Defined

```text
function(args) [FILTER (WHERE ...)] OVER (
    [PARTITION BY expr, ...]      -- independent groups; omitted = one group
    [ORDER BY expr, ...]          -- order inside each group
    [frame]                       -- which rows around the current one count
)
```

Rules that explain most surprises:

1. Window functions run after `WHERE`, `GROUP BY` and `HAVING`, and before
   `DISTINCT`, `ORDER BY` and `LIMIT`. They cannot appear in `WHERE`; filter
   on them in an outer query.
2. With `ORDER BY` and no explicit frame, the frame is `RANGE BETWEEN
   UNBOUNDED PRECEDING AND CURRENT ROW`: it ends at the last **peer** of the
   current row (rows with equal sort keys), not at the current row. Running
   totals over non-unique keys therefore jump in steps. Add a unique
   tiebreaker or use `ROWS`.
3. Without `ORDER BY`, the frame is the whole partition.
4. Ranking and value functions (`row_number`, `lag`, ...) ignore the frame,
   except `first_value`, `last_value` and `nth_value`, which use it.
5. Aggregates can be windowed (`sum(...) OVER`), with `FILTER`, but not with
   `DISTINCT`. Ordered-set aggregates such as `percentile_cont` cannot be
   windowed at all.
6. Window results do not order the output. Add an outer `ORDER BY`.

## Sample Data

The examples use a bike-sharing schema.

```sql
CREATE TABLE data.rides (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rider_id    bigint NOT NULL,
    station_id  integer NOT NULL,
    started_at  timestamptz NOT NULL,
    minutes     integer NOT NULL,
    fare        numeric(8,2) NOT NULL
);

INSERT INTO data.rides (rider_id, station_id, started_at, minutes, fare)
SELECT 1 + g % 40,
       1 + (g * 7) % 12,
       timestamptz '2025-05-01 06:00+00' + g * interval '17 minutes' + (g % 5) * interval '3 hours',
       5 + (g * 13) % 50,
       round((1.5 + ((g * 13) % 50) * 0.12)::numeric, 2)
FROM generate_series(1, 4000) AS g;

CREATE TABLE data.station_days (
    day        date NOT NULL,
    station_id integer NOT NULL,
    rentals    integer,               -- NULL: counter offline that day
    PRIMARY KEY (station_id, day)
);

INSERT INTO data.station_days
SELECT d::date, s, CASE WHEN (s + extract(day FROM d)::int) % 11 = 0 THEN NULL
                        ELSE 20 + (s * 3 + extract(day FROM d)::int * 5) % 37 END
FROM generate_series(date '2025-05-01', date '2025-06-30', interval '1 day') AS d,
     generate_series(1, 12) AS s;

CREATE INDEX rides_rider_started_idx ON data.rides (rider_id, started_at);
```

## Ranking

| Function | Ties | Example for values 10, 20, 20, 30 |
|---|---|---|
| `row_number()` | Arbitrary but distinct | 1, 2, 3, 4 |
| `rank()` | Same rank, then a gap | 1, 2, 2, 4 |
| `dense_rank()` | Same rank, no gap | 1, 2, 2, 3 |
| `percent_rank()` | `(rank - 1) / (rows - 1)` | 0, 0.33, 0.33, 1 |
| `cume_dist()` | Share of rows ≤ current | 0.25, 0.75, 0.75, 1 |
| `ntile(n)` | Splits into n near-equal buckets by position | |

`row_number()` with ties is nondeterministic: add columns to `ORDER BY` until
the order is unique if results must be repeatable.

```sql
-- Top 3 longest rides per station
SELECT station_id, id, minutes
FROM (
    SELECT station_id, id, minutes,
           row_number() OVER (PARTITION BY station_id ORDER BY minutes DESC, id) AS rn
    FROM data.rides
) r
WHERE rn <= 3
ORDER BY station_id, rn;
```

Since PostgreSQL 15 the planner stops computing `row_number()`, `rank()`,
`dense_rank()` and `count()` for a partition once an outer filter such as
`rn <= 3` can no longer match ("run condition" in `EXPLAIN`). For a few
groups with an index on `(group, sort key)`, a `LATERAL ... LIMIT n` join
reads only n index entries per group and is faster still.

```sql
-- Riders split into spending quartiles
SELECT rider_id, total_fare,
       ntile(4) OVER (ORDER BY total_fare DESC)          AS quartile,
       round(cume_dist() OVER (ORDER BY total_fare)::numeric, 2) AS share_at_or_below
FROM (SELECT rider_id, sum(fare) AS total_fare FROM data.rides GROUP BY rider_id) t
ORDER BY total_fare DESC;
```

## Running and Moving Aggregates

```sql
SELECT id, rider_id, started_at, fare,
       -- running total per rider; id breaks ties between equal timestamps
       sum(fare) OVER (PARTITION BY rider_id ORDER BY started_at, id)  AS rider_spend_to_date,
       -- share of the rider's total: no ORDER BY, so the frame is the whole partition
       round(100 * fare / sum(fare) OVER (PARTITION BY rider_id), 1)  AS pct_of_rider_total,
       -- rides this rider started in the preceding hour, including this one
       count(*) OVER (PARTITION BY rider_id ORDER BY started_at
                      RANGE BETWEEN interval '1 hour' PRECEDING AND CURRENT ROW) AS rides_last_hour
FROM data.rides
WHERE rider_id = 7
ORDER BY started_at;
```

Aggregates within a partition can be combined with `FILTER`:

```sql
SELECT day, station_id, rentals,
       count(*) FILTER (WHERE rentals IS NULL)
           OVER (PARTITION BY station_id ORDER BY day ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)
           AS offline_days_in_week
FROM data.station_days
WHERE station_id = 3;
```

### Frames

| Mode | Offsets count | Use for |
|---|---|---|
| `ROWS` | Physical rows | "Last 7 rows", strict running totals |
| `RANGE` | Distance in the sort key; one `ORDER BY` column of a numeric or date/time type | "Last 7 days" with gaps or several rows per day |
| `GROUPS` | Groups of peers | "This and the previous 2 distinct dates" |

`EXCLUDE CURRENT ROW | GROUP | TIES` removes rows from the frame, for
example to compare a row with the average of its neighbours only.

```sql
-- 7-day moving average by calendar distance, and the same over 7 rows.
-- They differ when days are missing; avg() skips NULLs in both
SELECT day, rentals,
       round(avg(rentals) OVER (ORDER BY day RANGE BETWEEN interval '6 days' PRECEDING AND CURRENT ROW), 1) AS avg_7_days,
       round(avg(rentals) OVER (ORDER BY day ROWS BETWEEN 6 PRECEDING AND CURRENT ROW), 1)                AS avg_7_rows,
       -- difference from the neighbours, current day excluded
       rentals - round(avg(rentals) OVER (ORDER BY day ROWS BETWEEN 3 PRECEDING AND 3 FOLLOWING
                                          EXCLUDE CURRENT ROW), 1) AS vs_neighbours
FROM data.station_days
WHERE station_id = 5
ORDER BY day;
```

### Recursive Smoothing with a Custom Aggregate

An exponential moving average depends on its own previous value, which no
frame expresses. A small aggregate does it in one pass: used with `OVER
(ORDER BY ...)`, it returns the running state at each row.

```sql
CREATE FUNCTION private.ema_step(in_state numeric, in_value numeric, in_alpha numeric)
RETURNS numeric
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT CASE
        WHEN in_value IS NULL THEN in_state                   -- keep state across gaps
        WHEN in_state IS NULL THEN in_value                   -- first value seeds it
        ELSE in_alpha * in_value + (1 - in_alpha) * in_state
    END;
$$;

CREATE AGGREGATE private.ema(numeric, numeric) (
    sfunc = private.ema_step,
    stype = numeric
);

SELECT day, rentals,
       round(private.ema(rentals, 0.25) OVER (ORDER BY day ROWS UNBOUNDED PRECEDING), 1) AS ema
FROM data.station_days
WHERE station_id = 5
ORDER BY day;
```

The `sfunc` is not `STRICT`, so it sees `NULL` inputs and can decide how to
treat them.

## Values from Other Rows

```sql
SELECT rider_id, id, started_at,
       started_at - lag(started_at) OVER w                       AS since_previous_ride,
       lead(station_id) OVER w                                   AS next_start_station,
       first_value(station_id) OVER w                            AS first_station,
       -- last_value needs a frame that reaches the end of the partition
       last_value(station_id) OVER (w ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS last_station,
       nth_value(minutes, 2) OVER (w ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)  AS second_ride_minutes
FROM data.rides
WHERE rider_id IN (3, 4)
WINDOW w AS (PARTITION BY rider_id ORDER BY started_at, id)
ORDER BY rider_id, started_at;
```

- `lag(x, n, default)` / `lead(x, n, default)`: `n` rows back or ahead;
  `default` replaces the `NULL` returned beyond the partition edge.
- Offsets count rows, not time: if a month has no row, `lag(x, 12)` compares
  with the wrong month. Fill the calendar first (`generate_series` plus a
  `LEFT JOIN`).
- `WINDOW w AS (...)` names a definition once; `OVER (w ROWS ...)` extends
  it with a frame (allowed when `w` has no frame of its own).

PostgreSQL 19 adds `IGNORE NULLS` to `lag`, `lead`, `first_value`,
`last_value` and `nth_value`, for example to carry the last known reading
forward:

```sql
-- PostgreSQL 19+
SELECT day, rentals,
       last_value(rentals) IGNORE NULLS OVER (ORDER BY day) AS last_known
FROM data.station_days
WHERE station_id = 9
ORDER BY day;
```

Before 19, carry values forward by counting non-null values into a group
number and taking the group's maximum:

```sql
SELECT day, rentals, max(rentals) OVER (PARTITION BY grp) AS last_known
FROM (
    SELECT day, rentals, count(rentals) OVER (ORDER BY day) AS grp
    FROM data.station_days
    WHERE station_id = 9
) t
ORDER BY day;
```

## Recurring Patterns

### Islands: Runs of Consecutive Days

Rows in an unbroken sequence keep a constant difference between their value
and their row number; that difference identifies the run.

```sql
-- Streaks of consecutive days with at least 45 rentals, per station
SELECT station_id, min(day) AS streak_start, max(day) AS streak_end, count(*) AS days
FROM (
    SELECT station_id, day,
           day - (row_number() OVER (PARTITION BY station_id ORDER BY day))::integer AS run_key
    FROM data.station_days
    WHERE rentals >= 45
) t
GROUP BY station_id, run_key
HAVING count(*) >= 2
ORDER BY days DESC, station_id
LIMIT 10;
```

### Sessions: Splitting Activity at Idle Gaps

Mark each row that starts a new session (gap above a threshold), then a
running sum of the marks numbers the sessions.

```sql
SELECT rider_id, session_no,
       min(started_at) AS session_start, count(*) AS rides, sum(fare) AS spent
FROM (
    SELECT rider_id, started_at, fare,
           sum(new_session) OVER (PARTITION BY rider_id ORDER BY started_at, id) AS session_no
    FROM (
        SELECT id, rider_id, started_at, fare,
               CASE WHEN started_at - lag(started_at) OVER (PARTITION BY rider_id ORDER BY started_at, id)
                         <= interval '2 hours'
                    THEN 0 ELSE 1 END AS new_session
        FROM data.rides
    ) marked
) numbered
GROUP BY rider_id, session_no
ORDER BY rider_id, session_no
LIMIT 20;
```

### Period-over-Period Change

```sql
WITH monthly AS (
    SELECT date_trunc('month', day)::date AS month, station_id, sum(rentals) AS rentals
    FROM data.station_days
    GROUP BY 1, 2
)
SELECT month, station_id, rentals,
       rentals - lag(rentals) OVER (PARTITION BY station_id ORDER BY month) AS change,
       round(100.0 * rentals / sum(rentals) OVER (PARTITION BY month), 1) AS share_of_month_pct
FROM monthly
ORDER BY station_id, month;
```

## Performance

- Each distinct `PARTITION BY` + `ORDER BY` combination needs its own sort.
  Windows that share a definition (or one is a prefix of another) are
  computed from one sort; give them the same `WINDOW` clause.
- An index on `(partition columns, order columns)` lets the planner read rows
  already sorted, as `rides_rider_started_idx` does for
  `PARTITION BY rider_id ORDER BY started_at`. Check `EXPLAIN` for a `Sort`
  node under `WindowAgg`.
- Sorts beyond `work_mem` spill to disk (`Sort Method: external merge`).
  Raise `work_mem` for the reporting session or transaction (`SET LOCAL`),
  not globally.
- Filter before windowing where the result allows it: a `WHERE` in the inner
  query shrinks the sort, while filters on window results must stay outside.
- Frames that move (`ROWS BETWEEN 6 PRECEDING AND CURRENT ROW`) are computed
  incrementally for aggregates that support an inverse transition (`sum`,
  `count`, `avg`); `min`/`max` and custom aggregates without one recompute
  the frame per row.

```sql
EXPLAIN (COSTS OFF)
SELECT rider_id, started_at,
       sum(fare) OVER w, count(*) OVER w
FROM data.rides
WINDOW w AS (PARTITION BY rider_id ORDER BY started_at);
```

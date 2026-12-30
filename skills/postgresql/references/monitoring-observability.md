# Monitoring and Observability

How to see what a PostgreSQL server is doing: which statements cost the most,
who holds or waits for locks, whether vacuum, checkpoints and replicas keep up,
and what to alert on. Everything here reads the built-in statistics views or
the server log; no extension is needed except `pg_stat_statements`.

Related: [performance-tuning.md](performance-tuning.md) (reading plans),
[vacuum-maintenance.md](vacuum-maintenance.md) (bloat, wraparound),
[connection-pooling.md](connection-pooling.md),
[replication-ha.md](replication-ha.md), [wal-operations.md](wal-operations.md).

## Ground Rules

- **Statistics are cumulative counters.** Rates and trends come from the
  difference between two samples, not from one reading. Each view has a
  `stats_reset` column (or `pg_stat_statements_info.stats_reset`): know how long
  a counter has been running before concluding that something is "never used".
- **Counters are per server.** A standby keeps its own `pg_stat_*` numbers; an
  index unused on the primary may serve read traffic on a replica.
- **Collect outside, alert outside.** Scrape the views with an external agent
  (postgres_exporter, a cloud provider's monitoring, Datadog and similar). A
  database that is down or overloaded cannot report on itself. Keep in-database
  history tables for ad hoc analysis only.
- **Filter `pg_stat_activity` on `backend_type = 'client backend'`** when you
  mean application sessions. Autovacuum workers, WAL senders, parallel workers
  and background processes are listed there too.
- **Monitoring users do not need superuser.** Grant `pg_monitor` (which includes
  `pg_read_all_stats` and `pg_read_all_settings`); without it, other users'
  query texts show as `<insufficient privilege>`.

```sql
CREATE ROLE metrics_reader LOGIN;
GRANT pg_monitor TO metrics_reader;
```

## What to Watch

| Signal | Source | Worry when |
|---|---|---|
| Connection usage | `pg_stat_activity` vs `max_connections` | Above ~80% of the usable slots |
| Long transactions, `idle in transaction` | `pg_stat_activity.xact_start`, `state` | Minutes old; they hold locks and stop vacuum from removing dead rows |
| Lock waits | `wait_event_type = 'Lock'`, `pg_blocking_pids()` | Any wait longer than a few seconds |
| Expensive statements | `pg_stat_statements` | A change in the top entries or their mean time |
| Dead rows, vacuum lag | `pg_stat_user_tables` | `n_dead_tup` growing while `last_autovacuum` stays old |
| Transaction ID age | `age(datfrozenxid)` in `pg_database` | Far above `autovacuum_freeze_max_age` (default 200 million) |
| Checkpoints | `pg_stat_checkpointer` (17+), `pg_stat_bgwriter` (before 17) | Requested checkpoints outnumber timed ones |
| Replication | `pg_stat_replication`, `pg_replication_slots` | Growing lag; a slot that is inactive and keeps WAL |
| Temporary files | `pg_stat_database.temp_bytes`, `log_temp_files` | Sorts and hashes spill to disk regularly |
| Disk | Host metrics, `pg_database_size()` | Before it fills: a full WAL disk stops the server |

## Statement Statistics: pg_stat_statements

The extension aggregates every statement by its normalized text (constants
replaced by `$1`, `$2`, ...) and keeps calls, time, rows and buffer counts per
`(userid, dbid, queryid, toplevel)`.

**Enable it:** add it to `shared_preload_libraries` (needs a restart), then run
`CREATE EXTENSION pg_stat_statements;` in each database you query it from. The
statistics are server-wide either way; the view filters by privilege only.

| Setting | Default | Note |
|---|---|---|
| `pg_stat_statements.max` | 5000 | Distinct statements kept; the least used are evicted. Check `pg_stat_statements_info.dealloc` |
| `pg_stat_statements.track` | `top` | `all` also counts statements run inside functions |
| `pg_stat_statements.track_planning` | `off` | Fills the `*_plan_time` columns; small overhead |
| `track_io_timing` | `off` | Fills the block read/write time columns (`blk_read_time` until 16, `shared_blk_read_time` from 17); measure the timer cost with `pg_test_timing` first |

Where the server's time goes, as a share of all statements:

```sql
SELECT queryid,
       calls,
       round(total_exec_time::numeric / 1000, 1)                         AS exec_s,
       round(mean_exec_time::numeric, 2)                                 AS mean_ms,
       round((100 * total_exec_time / sum(total_exec_time) OVER ())::numeric, 1) AS pct_of_total,
       rows / NULLIF(calls, 0)                                           AS rows_per_call,
       left(query, 120)                                                  AS query
FROM pg_stat_statements
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY total_exec_time DESC
LIMIT 15;
```

Change `ORDER BY` for other questions:

- `shared_blks_read DESC`: statements that read the most from outside shared
  buffers (cold data, missing indexes).
- `temp_blks_written DESC`: statements whose sorts or hashes spill to disk
  (raise `work_mem` for them, or fix the query).
- `stddev_exec_time DESC` with `calls > 50`: unstable timing, often a plan that
  flips or a lock wait.
- `wal_bytes DESC`: statements that write the most WAL (bulk updates, index-heavy
  tables).

**Reset or diff?** `pg_stat_statements_reset()` (superuser, or a role granted
`EXECUTE` on it) clears the history for everyone. To measure an interval, store
two snapshots and subtract instead:

```sql
CREATE TABLE app_audit.statement_samples (
    sampled_at      timestamptz NOT NULL DEFAULT now(),
    userid          oid         NOT NULL,
    dbid            oid         NOT NULL,
    queryid         bigint      NOT NULL,
    calls           bigint      NOT NULL,
    total_exec_ms   double precision NOT NULL,
    shared_blks_read bigint     NOT NULL,
    PRIMARY KEY (queryid, userid, dbid, sampled_at)
);

INSERT INTO app_audit.statement_samples
       (userid, dbid, queryid, calls, total_exec_ms, shared_blks_read)
SELECT userid, dbid, queryid,
       sum(calls), sum(total_exec_time), sum(shared_blks_read)
FROM pg_stat_statements
WHERE queryid IS NOT NULL
GROUP BY userid, dbid, queryid;   -- folds top-level and nested entries together

-- Per-statement cost between consecutive samples; a negative delta means the
-- counters were reset or the entry was evicted in between, so drop it
SELECT queryid, sampled_at, d_calls, round(d_ms::numeric, 1) AS d_ms
FROM (
    SELECT queryid, sampled_at,
           calls - lag(calls) OVER w                 AS d_calls,
           total_exec_ms - lag(total_exec_ms) OVER w AS d_ms
    FROM app_audit.statement_samples
    WINDOW w AS (PARTITION BY queryid, userid, dbid ORDER BY sampled_at)
) AS deltas
WHERE d_calls > 0
ORDER BY d_ms DESC
LIMIT 20;
```

Take samples on a schedule from the collector, or with pg_cron. pg_cron jobs
run in the database named by `cron.database_name`; use
`cron.schedule_in_database()` to run one elsewhere.

## Server Log

Statistics tell you what is expensive on average; the log keeps the individual
slow executions, lock waits and spills with their text.

| Setting | Suggested | Default and notes |
|---|---|---|
| `log_min_duration_statement` | `500ms` to `2s` | `-1` (off). Logs each statement slower than this, with its text and duration |
| `log_lock_waits` | `on` | Default `on` from 19, `off` before. Logs a wait once it exceeds `deadlock_timeout` (1s) |
| `log_temp_files` | `0` or a size such as `10MB` | `-1` (off). `0` logs every temporary file |
| `log_autovacuum_min_duration` | `1s` to `10min` | `10min` since 15. Autovacuum runs slower than this are logged with their statistics |
| `log_checkpoints` | `on` | `on` since 15 |
| `log_line_prefix` | `'%m [%p] %q%u@%d app=%a client=%h '` | Default `'%m [%p] '`. `%q` drops the rest for non-session processes. Used by `stderr` and `syslog` output only |
| `log_destination` | `jsonlog` (15+) or `csvlog` | Both need `logging_collector = on` and have fixed fields, so they parse without a prefix |
| `log_statement` | `ddl` | `all` floods the log; prefer `log_min_duration_statement` |

Avoid `log_duration = on`: it logs the duration of *every* statement (without
its text). `log_min_duration_statement` already covers slow statements.

For plans of slow statements, load `auto_explain` (`session_preload_libraries`
or `shared_preload_libraries`) and set `auto_explain.log_min_duration`. Its
`log_analyze` option times every node of every statement, so keep it off or
sample with `auto_explain.sample_rate`.

A slow-statement entry reads `duration: 1834.112 ms  statement: <text>`
(simple protocol) or `duration: ... ms  execute <name>: <text>` (prepared
statements). In `csvlog` and `jsonlog` that line is in the message field. A log
analyzer such as pgBadger summarizes these; to query them in SQL after loading
the log into a table:

```sql
SELECT (m[1])::numeric AS duration_ms, m[2] AS statement
FROM (VALUES
        ('duration: 1834.112 ms  statement: SELECT * FROM data.shipments WHERE carrier_code = ''DHL'''),
        ('duration: 912.004 ms  execute <unnamed>: UPDATE data.shipments SET status = $1 WHERE id = $2'),
        ('connection authorized: user=app database=logistics')
     ) AS log(message)
CROSS JOIN LATERAL regexp_match(message,
        '^duration: ([0-9.]+) ms  (?:statement|execute [^:]*): (.*)$') AS m
ORDER BY duration_ms DESC;
```

## Sessions and Connections

Every connection, to any database, counts against `max_connections`.
`superuser_reserved_connections` (default 3) and, from 16,
`reserved_connections` (default 0, for members of `pg_use_reserved_connections`)
are held back from ordinary roles.

```sql
CREATE OR REPLACE FUNCTION api.get_connection_pool_status()
RETURNS TABLE (state text, sessions bigint, oldest_xact_age interval,
               usable_slots int, used_pct numeric)
LANGUAGE sql STABLE
AS $$
    WITH limits AS (
        SELECT current_setting('max_connections')::int
             - current_setting('superuser_reserved_connections')::int AS usable
    ), client AS (
        SELECT coalesce(state, 'unknown') AS state, xact_start
        FROM pg_stat_activity
        WHERE backend_type = 'client backend'
    )
    SELECT c.state,
           count(*),
           max(now() - c.xact_start),
           l.usable,
           round(100.0 * sum(count(*)) OVER () / l.usable, 1)
    FROM client c CROSS JOIN limits l
    GROUP BY c.state, l.usable
    ORDER BY count(*) DESC;
$$;

SELECT * FROM api.get_connection_pool_status();
```

Sessions that are slow to finish, longest first. `idle in transaction`
sessions are usually the worst: they hold their locks and their snapshot while
doing nothing.

```sql
SELECT pid,
       usename,
       application_name,
       state,
       now() - xact_start   AS in_transaction_for,
       now() - state_change AS in_state_for,
       wait_event_type,
       wait_event,
       left(query, 100)     AS last_query
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND xact_start IS NOT NULL
  AND pid <> pg_backend_pid()
ORDER BY xact_start
LIMIT 20;
```

Bound them on the server instead of hunting them by hand:
`idle_in_transaction_session_timeout` for abandoned transactions,
`statement_timeout` per role or per application, and `idle_session_timeout`
only when no pooler keeps idle connections open on purpose. To end one session,
`pg_cancel_backend(pid)` stops its current statement and
`pg_terminate_backend(pid)` closes the connection; ask first on shared systems.
Pool sizing: [connection-pooling.md](connection-pooling.md).

## Locks and Blocking

`pg_blocking_pids(pid)` returns every session that blocks `pid`, including
sessions that only wait ahead of it in the lock queue. A self-join on
`pg_locks` misses those.

```sql
SELECT waiting.pid                        AS waiting_pid,
       now() - waiting.state_change       AS waiting_for,
       left(waiting.query, 80)            AS waiting_query,
       holder.pid                         AS blocking_pid,
       holder.state                       AS blocking_state,
       now() - holder.xact_start          AS blocking_xact_age,
       left(holder.query, 80)             AS blocking_query
FROM pg_stat_activity AS waiting
CROSS JOIN LATERAL unnest(pg_blocking_pids(waiting.pid)) AS b(pid)
JOIN pg_stat_activity AS holder ON holder.pid = b.pid
WHERE waiting.wait_event_type = 'Lock'
ORDER BY waiting_for DESC;
```

A blocker with state `idle in transaction` is an application that opened a
transaction and stopped; terminating it releases the queue. Which lock modes
conflict, and how to keep DDL from queuing behind long reads:
[transaction-patterns.md](transaction-patterns.md),
[schema-change-safety.md](schema-change-safety.md). From 19, `pg_stat_lock`
also keeps cumulative wait counts and wait time per lock type.

## Tables, Indexes and Vacuum

Tables that are mostly read by sequential scans although they are large are
candidates for an index (or for a query fix):

```sql
SELECT relid::regclass                          AS table_name,
       pg_size_pretty(pg_relation_size(relid))  AS heap_size,
       seq_scan,
       seq_tup_read / NULLIF(seq_scan, 0)       AS rows_per_seq_scan,
       idx_scan
FROM pg_stat_user_tables
WHERE pg_relation_size(relid) > 10 * 1024 * 1024
ORDER BY seq_tup_read DESC
LIMIT 15;
```

Indexes with no scans since the counters started. Leave out unique indexes:
they enforce a constraint even when no query reads them. Check every replica
before dropping one; `last_idx_scan` (16+) shows when an index was last used.

```sql
SELECT s.relid::regclass                             AS table_name,
       s.indexrelid::regclass                        AS index_name,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS index_size,
       s.idx_scan
FROM pg_stat_user_indexes AS s
JOIN pg_index AS i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0
  AND NOT i.indisunique
ORDER BY pg_relation_size(s.indexrelid) DESC;
```

Vacuum progress and transaction ID age:

```sql
-- Dead rows waiting for vacuum, and when autovacuum last got to the table
SELECT relid::regclass AS table_name, n_live_tup, n_dead_tup,
       round(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 1) AS dead_pct,
       last_autovacuum, last_autoanalyze
FROM pg_stat_user_tables
WHERE n_dead_tup > 1000
ORDER BY n_dead_tup DESC;

-- Distance to transaction ID wraparound, per database
SELECT datname,
       age(datfrozenxid)                                         AS xid_age,
       round(100.0 * age(datfrozenxid) / 2147483648, 1)          AS pct_of_wraparound
FROM pg_database
ORDER BY xid_age DESC;
```

`pg_stat_progress_vacuum` shows running vacuums phase by phase. To measure
actual bloat, `pgstattuple_approx()` from the `pgstattuple` contrib extension
reads every page that is not all-visible: run it on demand, not from a
dashboard. Causes and fixes: [vacuum-maintenance.md](vacuum-maintenance.md).

## Checkpoints and I/O

Checkpoints should mostly be triggered by `checkpoint_timeout`. Many requested
checkpoints mean `max_wal_size` is too small for the write rate.

```sql
-- PostgreSQL 17 and later; before 17 the same counters are
-- checkpoints_timed and checkpoints_req in pg_stat_bgwriter
SELECT num_timed, num_requested,
       round(100.0 * num_requested / NULLIF(num_timed + num_requested, 0), 1) AS requested_pct,
       stats_reset
FROM pg_stat_checkpointer;
```

`pg_stat_io` (16+) breaks reads, writes, extends and buffer hits down by
process type and context. A high `writes` count for `client backend` means
sessions write dirty buffers themselves because the background writer and
checkpointer do not keep up.

```sql
SELECT backend_type, object, context, reads, writes, hits, evictions
FROM pg_stat_io
WHERE coalesce(reads, 0) + coalesce(writes, 0) > 0
ORDER BY coalesce(writes, 0) DESC;
```

## Replication

On the primary, one row per connected standby or logical subscriber:

```sql
SELECT application_name, client_addr, state, sync_state,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)) AS replay_gap,
       write_lag, flush_lag, replay_lag
FROM pg_stat_replication;

-- Slots keep WAL until their consumer confirms it. An inactive slot can fill
-- the disk; wal_status 'lost' means the consumer can no longer catch up
SELECT slot_name, slot_type, active, wal_status,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal,
       pg_size_pretty(safe_wal_size) AS safe_wal_size
FROM pg_replication_slots
ORDER BY pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) DESC NULLS LAST;
```

On a standby, `now() - pg_last_xact_replay_timestamp()` approximates the
delay, but it also grows when the primary simply has no writes; compare
`pg_last_wal_receive_lsn()` with `pg_last_wal_replay_lsn()` as well. Set
`max_slot_wal_keep_size` so a forgotten slot cannot fill the disk. More:
[replication-ha.md](replication-ha.md).

## Health Checks

Keep the probes cheap and separate:

- **Liveness**: can a connection run `SELECT 1`? Nothing else; a liveness probe
  that fails under load gets a healthy but busy server restarted.
- **Readiness for writes**: `SELECT NOT pg_is_in_recovery()`. After a failover
  the old primary may come back as a standby.
- **Detailed status** for dashboards and on-call, not for load balancers:

```sql
CREATE OR REPLACE FUNCTION api.get_db_status()
RETURNS jsonb
LANGUAGE sql STABLE
AS $$
    SELECT jsonb_build_object(
        'role',            CASE WHEN pg_is_in_recovery() THEN 'standby' ELSE 'primary' END,
        'connections_pct', (SELECT round(100.0 * count(*)
                                         / current_setting('max_connections')::int, 1)
                            FROM pg_stat_activity
                            WHERE backend_type = 'client backend'),
        'oldest_xact_s',   (SELECT round(extract(epoch FROM max(now() - xact_start)))
                            FROM pg_stat_activity
                            WHERE backend_type = 'client backend'),
        'lock_waiters',    (SELECT count(*) FROM pg_stat_activity
                            WHERE wait_event_type = 'Lock'),
        'max_xid_age',     (SELECT max(age(datfrozenxid)) FROM pg_database),
        'replay_delay_s',  round(extract(epoch FROM now() - pg_last_xact_replay_timestamp())),
        'checked_at',      now()
    );
$$;

SELECT api.get_db_status();
```

`replay_delay_s` is null on a primary. Grant `pg_monitor` to the role that
calls this, or other sessions' rows are hidden from `pg_stat_activity`.

## Alert Thresholds

Starting points; tune them to the workload's normal range.

| Alert | Warning | Critical |
|---|---|---|
| Connections used (of usable slots) | 80% | 95% |
| Oldest transaction or `idle in transaction` | 5 min | 30 min |
| Session waiting on a lock | 30 s | 5 min |
| `age(datfrozenxid)` | 500 million | 1 billion (forced anti-wraparound vacuum is already running well before) |
| Replication replay lag | 30 s or 1 GB | 5 min or 10 GB, or a slot with `wal_status = 'lost'` |
| Inactive replication slot | 1 h | Retained WAL approaching free disk space |
| Requested checkpoints | 20% of all | 50% of all |
| Mean time of a top-10 statement | +50% against last week | +200% |
| Free disk on the data or WAL volume | 20% | 10% |

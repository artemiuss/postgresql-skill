# Vacuum, Bloat, Wraparound and Index Maintenance

How autovacuum decides what to process, what stops it from cleaning up, and how to measure and fix bloat, wraparound risk and wasted indexes on PostgreSQL 15–19.

## Table of Contents

1. [Agent Rules](#agent-rules)
2. [How Autovacuum Decides](#how-autovacuum-decides)
3. [Tuning Autovacuum](#tuning-autovacuum)
4. [The xmin Horizon](#the-xmin-horizon)
5. [Wraparound](#wraparound)
6. [Bloat](#bloat)
7. [HOT Updates and Fillfactor](#hot-updates-and-fillfactor)
8. [Index Audits](#index-audits)
9. [References](#references)

## Agent Rules

- Run the read-only diagnostics in this file first and show their output before proposing changes.
- Ask a human before terminating sessions, dropping replication slots, finishing prepared transactions, dropping indexes, or running anything that holds an ACCESS EXCLUSIVE lock for the whole run (`VACUUM FULL`, `CLUSTER`, `REPACK` without `CONCURRENTLY`).
- Never switch autovacuum off (globally or with `autovacuum_enabled = false`) as a fix: anti-wraparound vacuums still run, later and uncancellable.
- `ALTER TABLE ... SET (...)` for autovacuum and fillfactor parameters takes a SHARE UPDATE EXCLUSIVE lock; use a short `lock_timeout`. `REINDEX`/`DROP INDEX ... CONCURRENTLY` are the opposite: they wait for older transactions by design, so run them with `lock_timeout = 0` ([Index Audits](#index-audits)).
- Global settings belong in `postgresql.conf`/`ALTER SYSTEM` on self-managed servers and in the provider's parameter mechanism on managed services (parameter groups or flags; some settings are fixed there).

## How Autovacuum Decides

The launcher wakes every `autovacuum_naptime` (60 s) and starts a worker for each database in turn; at most `autovacuum_max_workers` (3) run at once. A worker processes a table when one of these conditions holds. Counters come from `pg_stat_all_tables`, row counts from `pg_class.reltuples` (a never-vacuumed table counts as 0 rows).

| Trigger | Fires when | Defaults (15–19) |
|---|---|---|
| Dead rows | `n_dead_tup` > `autovacuum_vacuum_threshold` + `autovacuum_vacuum_scale_factor` × `reltuples`, capped by `autovacuum_vacuum_max_threshold` (18+) | 50 + 0.2 × rows; cap 100,000,000 |
| Inserts | `n_ins_since_vacuum` > `autovacuum_vacuum_insert_threshold` + `autovacuum_vacuum_insert_scale_factor` × `reltuples` (18+: × the fraction of pages not all-frozen) | 1000 + 0.2 × rows; `-1` disables |
| Analyze | `n_mod_since_analyze` > `autovacuum_analyze_threshold` + `autovacuum_analyze_scale_factor` × `reltuples` | 50 + 0.1 × rows |
| Wraparound | `age(relfrozenxid)` > `autovacuum_freeze_max_age` or `mxid_age(relminmxid)` > `autovacuum_multixact_freeze_max_age` | 200 M / 400 M; runs even with `autovacuum = off` |

- **Throttling:** after spending `autovacuum_vacuum_cost_limit` credits (`-1` means `vacuum_cost_limit`, 200) a worker sleeps `autovacuum_vacuum_cost_delay` (2 ms since PostgreSQL 12; 20 ms in older guides). The limit is shared by all running workers, so adding workers without raising it makes each one slower. Manual `VACUUM` is unthrottled (`vacuum_cost_delay` = 0).
- **Workers:** changing `autovacuum_max_workers` needs a restart up to 17; from 18 it is reloadable up to `autovacuum_worker_slots` (16, restart to change).
- **Blind spots:** partitioned parents are never auto-analyzed (run `ANALYZE` on the parent after large loads), temporary tables are never processed, and a conflicting lock request cancels a running autovacuum unless it is an anti-wraparound run (`(to prevent wraparound)` in `pg_stat_activity.query`). Frequent DDL or manual `ANALYZE` on a table can starve it.
- **PostgreSQL 19:** workers order tables by a score: the largest of the XID-age, MultiXact-age, dead-row, insert and analyze components, each a ratio to its threshold multiplied by `autovacuum_*_score_weight` (default 1.0; set all five to 0 for the pre-19 order). Autovacuum can vacuum indexes with parallel workers via `autovacuum_max_parallel_workers` (default 0 = off) and the per-table `autovacuum_parallel_workers`; parallel workers now share their leader's cost limit.
- **Logging:** `log_autovacuum_min_duration` is 10 min by default (15+). In 19 it covers vacuum only; analyze has `log_autoanalyze_min_duration`.

```sql
-- Dead rows against each table's vacuum threshold, honoring per-table overrides.
-- Runs on 15+: the 18+ cap is read with current_setting(..., true), NULL before 18.
WITH g AS (
    SELECT current_setting('autovacuum_vacuum_threshold')::float8 AS base,
           current_setting('autovacuum_vacuum_scale_factor')::float8 AS scale,
           coalesce(current_setting('autovacuum_vacuum_max_threshold', true), '-1')::float8 AS cap
)
SELECT s.schemaname, s.relname, s.n_dead_tup, s.n_ins_since_vacuum,
       round(t.threshold) AS vacuum_threshold,
       round((100 * s.n_dead_tup / t.threshold)::numeric, 1) AS pct_of_threshold,
       s.last_autovacuum, s.last_autoanalyze
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
CROSS JOIN g
CROSS JOIN LATERAL (
    SELECT coalesce((max(option_value) FILTER (WHERE option_name = 'autovacuum_vacuum_threshold'))::float8, g.base) AS base,
           coalesce((max(option_value) FILTER (WHERE option_name = 'autovacuum_vacuum_scale_factor'))::float8, g.scale) AS scale,
           coalesce((max(option_value) FILTER (WHERE option_name = 'autovacuum_vacuum_max_threshold'))::float8, g.cap) AS cap
    FROM pg_options_to_table(c.reloptions)
) o
CROSS JOIN LATERAL (
    SELECT greatest(CASE WHEN o.cap >= 0
                         THEN least(o.cap, o.base + o.scale * greatest(c.reltuples, 0))
                         ELSE o.base + o.scale * greatest(c.reltuples, 0) END, 1) AS threshold
) t
ORDER BY pct_of_threshold DESC
LIMIT 20;
```

```sql
-- PostgreSQL 19+: autovacuum's own ranking of what is due
SELECT schemaname, relname, round(score::numeric, 2) AS score,
       round(vacuum_score::numeric, 2) AS vacuum_score,
       round(analyze_score::numeric, 2) AS analyze_score,
       round(xid_score::numeric, 2) AS xid_score,
       do_vacuum, do_analyze, for_wraparound
FROM pg_stat_autovacuum_scores
ORDER BY score DESC
LIMIT 10;
```

```sql
-- Vacuums running right now (autovacuum workers included)
SELECT p.pid, p.datname, p.relid::regclass AS table_name, p.phase,
       p.heap_blks_scanned, p.heap_blks_total, p.index_vacuum_count,
       now() - a.xact_start AS running_for, a.query
FROM pg_stat_progress_vacuum p
JOIN pg_stat_activity a USING (pid);
```

## Tuning Autovacuum

Tune the few large, busy tables per table rather than lowering the global scale factors.

```sql
SET lock_timeout = '5s';

-- Large, frequently updated table: vacuum at ~1% dead rows instead of 20%
ALTER TABLE data.orders SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 1000,
    autovacuum_analyze_scale_factor = 0.02
);

-- Insert-heavy table: vacuum (set visibility bits, freeze) inserted pages sooner
ALTER TABLE data.orders SET (autovacuum_vacuum_insert_scale_factor = 0.05);

-- Review overrides, and undo one
SELECT oid::regclass AS table_name, reloptions
FROM pg_class
WHERE reloptions IS NOT NULL AND relkind IN ('r', 'm', 'p');

ALTER TABLE data.orders RESET (autovacuum_vacuum_insert_scale_factor);
```

- If autovacuum runs all the time yet `n_dead_tup` keeps growing, raise `autovacuum_vacuum_cost_limit` before adding workers, and check `index_vacuum_count` in the progress view: more than one index pass per run means `autovacuum_work_mem`/`maintenance_work_mem` is too small (before 17 vacuum could not use more than 1 GB for dead-row tracking whatever the setting).
- Repeated `canceling autovacuum task` log lines mean something keeps taking conflicting locks on that table; find and reschedule it.
- If cleanup does not happen even though vacuum runs, the cause is almost always the xmin horizon (next section), not autovacuum settings.

## The xmin Horizon

VACUUM can only remove row versions that no snapshot can still see. The oldest snapshot or XID that anything still needs is the horizon; one stale holder blocks cleanup no matter how often vacuum runs (VACUUM VERBOSE reports the rows as "dead but not yet removable"). Measured on 17: an open transaction blocks cleanup in its own database only, while a logical slot's `catalog_xmin` blocks system-catalog cleanup in every database of the cluster.

| Holder | Shows up in | Remedy (each step needs human approval) |
|---|---|---|
| Long or `idle in transaction` session | `pg_stat_activity.backend_xmin` / `backend_xid` | Commit/roll back in the application; else `SELECT pg_terminate_backend(<pid>)` (cancelling the query does not end the transaction) |
| Replication slot | `pg_replication_slots.xmin` (physical slot of a standby with `hot_standby_feedback`), `catalog_xmin` (logical) | Fix or catch up the consumer; if it is gone for good, `SELECT pg_drop_replication_slot('<slot>')` (that standby or subscriber must then be rebuilt) |
| Prepared transaction | `pg_prepared_xacts` | In its database, `COMMIT PREPARED '<gid>'` or `ROLLBACK PREPARED '<gid>'` after checking with the transaction manager's owner |
| Standby feedback without a slot | `pg_stat_replication.backend_xmin` | Cancel the long query on the standby, or limit query duration there |

```sql
-- 1. Sessions holding a snapshot or an XID
SELECT pid, datname, usename, application_name, state,
       age(backend_xmin) AS xmin_age, age(backend_xid) AS xid_age,
       now() - xact_start AS xact_age, left(query, 60) AS last_query
FROM pg_stat_activity
WHERE backend_xmin IS NOT NULL OR backend_xid IS NOT NULL
ORDER BY greatest(age(backend_xmin), age(backend_xid)) DESC
LIMIT 10;

-- 2. Replication slots (run on the primary)
SELECT slot_name, slot_type, database, active,
       age(xmin) AS xmin_age, age(catalog_xmin) AS catalog_xmin_age,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS wal_retained
FROM pg_replication_slots
ORDER BY greatest(age(xmin), age(catalog_xmin)) DESC NULLS LAST;

-- 3. Forgotten two-phase-commit transactions
SELECT gid, database, owner, prepared, age(transaction) AS xid_age
FROM pg_prepared_xacts
ORDER BY prepared;

-- 4. Standbys reporting hot_standby_feedback without a slot
SELECT application_name, client_addr, state, age(backend_xmin) AS xmin_age
FROM pg_stat_replication
WHERE backend_xmin IS NOT NULL
ORDER BY age(backend_xmin) DESC;
```

Prevention: `idle_in_transaction_session_timeout`, `transaction_timeout` (17+) and `statement_timeout` per role or application; `max_prepared_transactions = 0` unless two-phase commit is used; slot monitoring plus `max_slot_wal_keep_size` (caps retained WAL) and `idle_replication_slot_timeout` (18+, invalidates idle slots; default 0 = off). On a standby, `hot_standby_feedback = on` trades query cancellations there for bloat on the primary.

## Wraparound

XIDs and MultiXact IDs are 32-bit counters; freezing old rows keeps every table within about 2.1 billion of the current value. Ages, defaults identical on 15–19:

| Age | What happens |
|---|---|
| `vacuum_freeze_table_age` (150 M) | the next VACUUM of the table is aggressive (scans every page that is not all-frozen) |
| `autovacuum_freeze_max_age` (200 M) | anti-wraparound autovacuum is forced, even with autovacuum off, and is not cancelled by lock conflicts |
| `vacuum_failsafe_age` (1.6 B) | VACUUM stops throttling and skips index vacuuming to finish freezing quickly |
| limit − 100 M (19), limit − 40 M (15–18) | `WARNING: database "…" must be vacuumed within … transactions` to clients and the log |
| limit − 3 M | no new XIDs: only read-only transactions start until VACUUM advances `datfrozenxid` |

MultiXacts (row locks shared by several transactions: foreign-key checks, `SELECT ... FOR SHARE`) follow the same pattern with `autovacuum_multixact_freeze_max_age` (400 M), `vacuum_multixact_freeze_table_age` (150 M) and `vacuum_multixact_failsafe_age` (1.6 B). Replication slots do not hold back MultiXact cleanup.

```sql
-- Per database: a healthy cluster hovers around autovacuum_freeze_max_age
SELECT datname,
       age(datfrozenxid) AS xid_age,
       mxid_age(datminmxid) AS mxid_age,
       round(100.0 * age(datfrozenxid) / 2147483647, 1) AS pct_of_xid_space
FROM pg_database
ORDER BY xid_age DESC;

-- Per table in the current database: the oldest tables hold datfrozenxid back
SELECT c.oid::regclass AS table_name,
       greatest(age(c.relfrozenxid), age(t.relfrozenxid)) AS xid_age,
       mxid_age(c.relminmxid) AS mxid_age,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
       s.last_autovacuum
FROM pg_class c
LEFT JOIN pg_class t ON t.oid = c.reltoastrelid
LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid
WHERE c.relkind IN ('r', 'm')
ORDER BY xid_age DESC
LIMIT 20;
```

```sql
-- PostgreSQL 19+: MultiXact consumption and member storage
SELECT num_mxids, num_members, pg_size_pretty(members_size) AS members_size, oldest_multixact
FROM pg_get_multixact_stats();
```

Alerting rule of thumb (not from the docs): warn when the oldest age keeps rising past about twice `autovacuum_freeze_max_age`, page well before the failsafe (for example at 1 B).

**Proactive (age climbing, no warnings yet):** clear the horizon holders first (freezing cannot pass the oldest snapshot), then vacuum the oldest tables from the query above at low traffic. A plain `VACUUM (VERBOSE)` is already aggressive once the table is older than `vacuum_freeze_table_age`; `FREEZE` freezes everything it can now, at the price of more I/O and WAL. Run as a superuser, or on 17+ as a member of `pg_maintain`, so that system catalogs are processed too; other roles skip them with a warning and `datfrozenxid` cannot advance.

```sql
VACUUM (FREEZE, VERBOSE) data.orders;
```

```bash
# Only tables older than 1 billion XIDs, in every database, four connections
vacuumdb --all --min-xid-age=1000000000 --jobs=4 --verbose
```

**Emergency (writes fail with "database is not accepting commands that assign new transaction IDs"):** keep the server up; single-user mode is not required on any supported version and disables the wraparound safeguards. In order, with human approval: resolve old prepared transactions, end long transactions, drop stale slots, then run a plain `VACUUM` in the affected database (database-wide, or oldest tables first). Not `VACUUM FULL` (it needs a new XID) and not `FREEZE` (more work than needed to get writes back). Afterwards fix whatever kept autovacuum from keeping up.

## Bloat

Bloat is space in a table or index that holds neither live rows nor deliberate fillfactor headroom. Plain VACUUM makes dead-row space reusable but rarely shrinks files, so steady free space of 10–30% on an update-heavy table is normal and helps HOT updates. Bloat matters when it inflates sequential scans, cache footprint or backups, or when the space will never be reused (after a one-off mass delete).

Measure before acting. `n_dead_tup` and catalog-statistics "bloat estimate" queries are approximations: use them only to pick candidates. `pgstattuple` (contrib; `CREATE EXTENSION` needs a superuser, the functions are limited to `pg_stat_scan_tables` members by default) gives real numbers.

```sql
CREATE EXTENSION IF NOT EXISTS pgstattuple;

-- Cheaper: skips all-visible pages via the visibility map; dead-row figures are exact
SELECT pg_size_pretty(table_len) AS table_size, scanned_percent,
       dead_tuple_percent, approx_free_percent
FROM pgstattuple_approx('data.orders'::regclass);

-- Exact, but reads every page: off-peak only on large tables
SELECT pg_size_pretty(table_len) AS table_size, tuple_percent, dead_tuple_percent, free_percent
FROM pgstattuple('data.orders'::regclass);
```

Remedies, in order of preference:

| Remedy | Lock | Returns space to the OS | Use |
|---|---|---|---|
| Clear horizon holders, tune autovacuum | none | no, stops the growth | always first |
| `VACUUM` | SHARE UPDATE EXCLUSIVE (reads and writes continue) | only empty pages at the end of the table (brief ACCESS EXCLUSIVE; `vacuum_truncate`) | routine |
| `REINDEX INDEX CONCURRENTLY` (12+) | SHARE UPDATE EXCLUSIVE | index only | bloated indexes ([Index Audits](#index-audits)) |
| `REPACK (CONCURRENTLY)` (19+), pg_repack, pg_squeeze | ACCESS EXCLUSIVE only briefly | yes | online table rewrite |
| `VACUUM FULL`, `CLUSTER`, `REPACK` (19+) | ACCESS EXCLUSIVE for the whole run, blocks reads | yes | maintenance window only |

Every rewrite needs free disk roughly equal to the table plus its indexes and runs as one long transaction that holds back the horizon of its database.

- **pg_repack** (third-party extension, server package plus `CREATE EXTENSION pg_repack`): needs a primary key or a unique index on NOT NULL columns; takes ACCESS EXCLUSIVE briefly at the start and the end. After `--wait-timeout` (60 s) it cancels conflicting queries and later terminates their sessions unless `--no-kill-backend` is given.
- **pg_squeeze** (third-party): needs `shared_preload_libraries`, `wal_level = logical` and a replica identity index; `squeeze.max_xlock_time` bounds the final exclusive lock.
- Neither is installed by default or available on every managed service; check before recommending them.

```bash
# pg_repack: dry run first; give up instead of killing other sessions
pg_repack --dbname=appdb --table=data.orders --no-kill-backend --wait-timeout=30 --dry-run
```

```sql
-- PostgreSQL 19+: online rewrite. Needs a primary key or replica identity index;
-- not for partitioned or unlogged tables; cannot run inside a transaction block.
REPACK (CONCURRENTLY, VERBOSE) data.orders;
```

`REPACK (CONCURRENTLY)` is not MVCC-safe (a transaction whose snapshot predates it sees the table as empty afterwards), fails if other sessions run DDL on the table meanwhile, uses a replication slot (`max_repack_replication_slots`, default 5), and reports progress in `pg_stat_progress_repack`. Plain `REPACK` replaces `VACUUM FULL` and `CLUSTER` in 19; the 19 docs call `VACUUM FULL` deprecated, though it still works.

## HOT Updates and Fillfactor

An UPDATE is HOT (heap-only tuple) when it changes no indexed column (16+: columns covered only by BRIN indexes do not count) and the new version fits on the same page. HOT updates add no index entries, and their old versions are pruned without waiting for VACUUM.

```sql
SELECT relname, n_tup_upd, n_tup_hot_upd,
       round(100.0 * n_tup_hot_upd / nullif(n_tup_upd, 0), 1) AS hot_pct,
       n_live_tup, n_dead_tup
FROM pg_stat_user_tables
WHERE n_tup_upd > 0
ORDER BY n_tup_upd DESC
LIMIT 20;
```

A low `hot_pct` on a heavily updated table has two causes: an index on a frequently updated column (such as `updated_at`; drop it if nothing needs it), or full pages. For the latter lower the fillfactor; 16+ counts updates that had to move to another page in `n_tup_newpage_upd`.

```sql
SET lock_timeout = '5s';
ALTER TABLE data.orders SET (fillfactor = 85);  -- applies to pages written from now on
```

Existing pages keep no headroom until the table is rewritten (online with pg_repack or `REPACK (CONCURRENTLY)`).

## Index Audits

Every index slows writes and costs vacuum time, but statistics can make a needed index look useless. Before reporting any index as removable:

- **Per server:** usage counters are local, so an index idle on the primary may serve reads on a replica. Run the audit on every replica.
- **Window:** counters start over after a crash or immediate shutdown, a restore from a base backup or PITR, `pg_stat_reset()`, and a `pg_upgrade` (cumulative statistics are not migrated). Check the reset time below; 19+ also has `stats_reset` per table and index. Monthly or yearly jobs need a long window.
- **Hidden users:** primary-key, unique and exclusion indexes enforce constraints without counting scans; an index on foreign-key columns is scanned only when parent rows are deleted or their keys updated, and without it each of those scans the child table.

```sql
-- How long have the counters been accumulating in this database?
SELECT stats_reset, now() - stats_reset AS window
FROM pg_stat_database
WHERE datname = current_database();

-- Indexes never scanned since then, excluding indexes that back constraints
SELECT s.schemaname, s.relname AS table_name, s.indexrelname AS index_name,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS index_size,
       i.indexprs IS NOT NULL AS is_expression,
       i.indpred IS NOT NULL AS is_partial,
       EXISTS (SELECT 1 FROM pg_constraint fk
               WHERE fk.contype = 'f' AND fk.conrelid = i.indrelid
                 AND fk.conkey[1] = i.indkey[0]) AS leads_with_fk_column
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0
  AND i.indisvalid
  AND NOT i.indisunique                     -- primary keys and unique indexes
  AND NOT EXISTS (SELECT 1 FROM pg_constraint c
                  WHERE c.conindid = s.indexrelid)  -- exclusion and other constraints
ORDER BY pg_relation_size(s.indexrelid) DESC;
```

```sql
-- PostgreSQL 16+: when each index was last used (NULL = not since the reset)
SELECT schemaname, relname AS table_name, indexrelname AS index_name, idx_scan, last_idx_scan
FROM pg_stat_user_indexes
ORDER BY last_idx_scan NULLS FIRST
LIMIT 20;
```

```sql
-- B-tree indexes whose key columns are a leading prefix of another index on the
-- same table (same operator classes, collations and sort order). Indexes with
-- expressions, predicates or INCLUDE columns are left out as candidates.
WITH idx AS (
    SELECT i.indexrelid, i.indrelid, i.indisunique,
           (string_to_array(i.indkey::text, ' '))[1:i.indnkeyatts] AS keys,
           string_to_array(i.indclass::text, ' ') AS opclasses,
           string_to_array(i.indcollation::text, ' ') AS collations,
           string_to_array(i.indoption::text, ' ') AS options,
           i.indnatts > i.indnkeyatts AS has_include,
           i.indexprs IS NOT NULL OR i.indpred IS NOT NULL AS expr_or_partial
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_am am ON am.oid = c.relam AND am.amname = 'btree'
    WHERE i.indisvalid
      AND c.relnamespace NOT IN ('pg_catalog'::regnamespace, 'information_schema'::regnamespace)
)
SELECT a.indrelid::regclass AS table_name,
       a.indexrelid::regclass AS redundant_candidate,
       string_agg(b.indexrelid::regclass::text, ', ') AS covered_by,
       pg_size_pretty(pg_relation_size(a.indexrelid)) AS candidate_size
FROM idx a
JOIN idx b ON b.indrelid = a.indrelid AND b.indexrelid <> a.indexrelid
WHERE NOT a.indisunique AND NOT a.has_include
  AND NOT a.expr_or_partial AND NOT b.expr_or_partial
  AND cardinality(a.keys) <= cardinality(b.keys)
  AND a.keys = b.keys[1:cardinality(a.keys)]
  AND a.opclasses = b.opclasses[1:cardinality(a.keys)]
  AND a.collations = b.collations[1:cardinality(a.keys)]
  AND a.options = b.options[1:cardinality(a.keys)]
  AND (cardinality(a.keys) < cardinality(b.keys) OR b.indisunique OR b.has_include
       OR a.indexrelid > b.indexrelid)       -- report only one of two identical indexes
  AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = a.indexrelid)
GROUP BY a.indrelid, a.indexrelid
ORDER BY pg_relation_size(a.indexrelid) DESC;
```

```sql
-- Invalid indexes: failed CREATE INDEX CONCURRENTLY / REINDEX CONCURRENTLY leftovers
SELECT n.nspname AS schema_name, c.relname AS index_name, i.indrelid::regclass AS table_name,
       i.indisvalid, i.indisready, pg_size_pretty(pg_relation_size(c.oid)) AS index_size
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT i.indisvalid OR NOT i.indisready;
```

An invalid index is never used by queries but is still maintained on every write, and if the failure happened late in a unique build it keeps enforcing uniqueness. Before proposing a fix, rule out a build that is still running (`pg_stat_progress_create_index`) and a partitioned parent index that is invalid only because some partitions lack an attached index. A leftover named `*_ccnew` comes from a failed `REINDEX CONCURRENTLY` (drop it, then retry); `*_ccold` is the original index that could not be dropped (drop it). Otherwise drop and recreate the index concurrently, or rebuild it with `REINDEX INDEX CONCURRENTLY` (only the `INDEX` form rebuilds an invalid index concurrently).

```sql
-- B-tree bloat: a fresh index sits near 90% leaf density (default fillfactor 90).
-- pgstatindex reads the whole index; use it on suspects, not in a loop.
SELECT pg_size_pretty(index_size) AS index_size, avg_leaf_density, leaf_fragmentation, deleted_pages
FROM pgstatindex('data.orders_customer_id_idx'::regclass);

-- Rebuild without blocking writes (12+). Not inside a transaction block, one
-- concurrent build per table, and not for exclusion-constraint indexes.
-- It waits for every older transaction: a lock_timeout or statement_timeout
-- cancels it and leaves an invalid *_ccnew copy, so turn the timeouts off.
SET lock_timeout = 0;
SET statement_timeout = 0;
REINDEX INDEX CONCURRENTLY data.orders_customer_id_idx;
```

Removing an index needs human confirmation every time. Record the definition first (`SELECT pg_get_indexdef('<index>'::regclass)`) so it can be recreated, then use `DROP INDEX CONCURRENTLY <index>` (outside a transaction block and with `lock_timeout = 0`, since it also waits for older transactions; indexes that back constraints are removed with `ALTER TABLE ... DROP CONSTRAINT` instead).

## References

- Routine vacuuming, wraparound, autovacuum daemon: https://www.postgresql.org/docs/current/routine-vacuuming.html
- Vacuum settings: https://www.postgresql.org/docs/current/runtime-config-vacuum.html
- VACUUM: https://www.postgresql.org/docs/current/sql-vacuum.html
- REPACK (19): https://www.postgresql.org/docs/current/sql-repack.html
- REINDEX: https://www.postgresql.org/docs/current/sql-reindex.html
- CREATE INDEX (concurrent builds, invalid indexes): https://www.postgresql.org/docs/current/sql-createindex.html
- Cumulative statistics views: https://www.postgresql.org/docs/current/monitoring-stats.html
- pg_replication_slots: https://www.postgresql.org/docs/current/view-pg-replication-slots.html
- pgstattuple: https://www.postgresql.org/docs/current/pgstattuple.html
- Release notes 19.0 / 18.0: https://www.postgresql.org/docs/release/19.0/ , https://www.postgresql.org/docs/release/18.0/
- pg_repack: https://reorg.github.io/pg_repack/ ; pg_squeeze: https://github.com/cybertec-postgresql/pg_squeeze

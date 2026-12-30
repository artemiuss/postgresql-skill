---
name: postgresql
description: Provides production PostgreSQL guidance for versions 15-19 - schema and data type design, indexes and constraints, PL/pgSQL functions, procedures and triggers, migrations and lock-safe schema changes, query tuning with EXPLAIN and pg_stat_statements, row-level security, JSONB, full-text and vector search, PostGIS, partitioning, queues, audit logging, connection pooling, vacuum and bloat, WAL, replication, backup and Oracle-to-PostgreSQL migration. Use when writing or reviewing SQL, PL/pgSQL or migrations for PostgreSQL, designing tables, or diagnosing slow queries, locks, connection limits, memory, vacuum, WAL or replication problems, including when the user does not name PostgreSQL but the project uses it.
---

# PostgreSQL Skill

Guidance for designing, writing, reviewing and operating PostgreSQL databases.
Examples run on PostgreSQL 15 and later unless marked with a version; see
[Version Notes](#version-notes). This file holds the working rules, the defaults
for new code and an index. Open only the reference files the task needs.

## Working Rules

1. **Know the server version.** Check `SHOW server_version_num;` (or ask) before
   using version-gated syntax, views or defaults.
2. **Follow the project.** In an existing codebase keep its conventions: schemas,
   naming, key types, migration tool. The defaults below are for new code.
3. **Read settings instead of assuming them** (`SHOW name;`, `pg_settings`).
   Several defaults changed in 18 and 19. Managed services (Amazon RDS, Cloud SQL,
   Azure Database for PostgreSQL, ...) restrict superuser, `ALTER SYSTEM` and
   configuration files; use the provider's parameter settings instead.
4. **Ask before destructive or blocking actions** on shared or production
   databases: `DROP`, `TRUNCATE`, untested `UPDATE`/`DELETE`, table rewrites,
   `VACUUM FULL`/`CLUSTER`/`REPACK`, `pg_terminate_backend()`, dropping indexes or
   replication slots, `ALTER SYSTEM`, resetting statistics.
5. **Change live schemas lock-safely:** DDL that takes ACCESS EXCLUSIVE or
   SHARE ROW EXCLUSIVE (most `ALTER TABLE`, foreign keys, triggers) runs with a
   short `lock_timeout` and is retried; add constraints `NOT VALID` and validate
   them later. Build, drop and rebuild indexes `CONCURRENTLY` with
   `lock_timeout = 0` and no `statement_timeout`: they wait for older
   transactions by design, and a timeout leaves an invalid index. Never use
   `IF NOT EXISTS` with `CREATE INDEX CONCURRENTLY`; check `pg_index.indisvalid`
   ([schema-change-safety.md](references/schema-change-safety.md)).
6. **`EXPLAIN ANALYZE` executes the statement.** Wrap `INSERT`, `UPDATE`,
   `DELETE` and `MERGE` in `BEGIN; ... ROLLBACK;`.
7. **Test new SQL when you can.** If a disposable database of the target
   version is available, run the SQL there before recommending it and say which
   version it was checked on; otherwise say that it is unverified.

## Reference Index

| Task or symptom | Read |
|---|---|
| Design tables, choose types and keys | [data-types.md](references/data-types.md), [schema-naming.md](references/schema-naming.md), [indexes-constraints.md](references/indexes-constraints.md) |
| Schema layout, API layer, privileges | [schema-architecture.md](references/schema-architecture.md), [plpgsql-table-api.md](references/plpgsql-table-api.md) |
| Write or review PL/pgSQL | [coding-standards-trivadis.md](references/coding-standards-trivadis.md), [plpgsql-table-api.md](references/plpgsql-table-api.md) |
| Review a change for common mistakes | [anti-patterns.md](references/anti-patterns.md), [checklists-troubleshooting.md](references/checklists-troubleshooting.md) |
| Copy a template or cheat sheet | [quick-reference.md](references/quick-reference.md) |
| Migrations and deployment | [migrations.md](references/migrations.md), [schema-change-safety.md](references/schema-change-safety.md), [cicd-integration.md](references/cicd-integration.md) |
| Database tests (pgTAP) | [testing-patterns.md](references/testing-patterns.md) |
| Slow query, plans, indexing | [performance-tuning.md](references/performance-tuning.md), [indexes-constraints.md](references/indexes-constraints.md) |
| Metrics, pg_stat_statements, alerts | [monitoring-observability.md](references/monitoring-observability.md) |
| Lock waits, deadlocks, isolation, retries | [transaction-patterns.md](references/transaction-patterns.md), [mvcc-transactions.md](references/mvcc-transactions.md) |
| Too many connections, poolers | [connection-pooling.md](references/connection-pooling.md), [process-architecture.md](references/process-architecture.md), [session-management.md](references/session-management.md) |
| Memory pressure, OOM, `work_mem` | [memory-management-ops.md](references/memory-management-ops.md) |
| Bloat, autovacuum, wraparound, unused indexes | [vacuum-maintenance.md](references/vacuum-maintenance.md), [mvcc-transactions.md](references/mvcc-transactions.md) |
| WAL growth, checkpoints, crash recovery | [wal-operations.md](references/wal-operations.md) |
| Disk layout, TOAST, fillfactor, tablespaces | [storage-layout.md](references/storage-layout.md) |
| Replication, failover, logical replication | [replication-ha.md](references/replication-ha.md) |
| Backups and point-in-time recovery | [backup-recovery.md](references/backup-recovery.md) |
| Major version upgrade | [Version Notes](#version-notes) below, [replication-ha.md](references/replication-ha.md) (logical replication) |
| Row-level security, multi-tenancy | [row-level-security.md](references/row-level-security.md) |
| Audit trails, change history | [audit-logging.md](references/audit-logging.md) |
| Encryption, TLS, passwords | [encryption.md](references/encryption.md) |
| JSONB documents | [jsonb-patterns.md](references/jsonb-patterns.md) |
| Text search | [full-text-search.md](references/full-text-search.md) |
| Embeddings, similarity search (pgvector) | [vector-search.md](references/vector-search.md) |
| Spatial data (PostGIS) | [postgis-patterns.md](references/postgis-patterns.md) |
| Large tables, partitioning | [partitioning.md](references/partitioning.md) |
| Time series | [time-series.md](references/time-series.md) |
| Bulk loads, upserts, batch updates | [bulk-operations.md](references/bulk-operations.md) |
| Job queues, LISTEN/NOTIFY | [queue-patterns.md](references/queue-patterns.md) |
| Event store, CQRS | [event-sourcing.md](references/event-sourcing.md) |
| Window functions, analytics | [window-functions.md](references/window-functions.md), [analytical-queries.md](references/analytical-queries.md) |
| Data warehouse, ETL, lineage | [data-warehousing-medallion.md](references/data-warehousing-medallion.md) |
| Oracle to PostgreSQL | [oracle-migration-guide.md](references/oracle-migration-guide.md) |

## Defaults for New Code

These are conventions, not PostgreSQL requirements. Apply them to new projects
or when asked; otherwise match the existing code.

### Schema Separation and Table API

| Schema | Contains | Granted to the application role |
|---|---|---|
| `data` | Tables, indexes | Nothing |
| `private` | Trigger functions, helpers | Nothing |
| `api` | Functions and procedures the application calls | `USAGE` on the schema, `EXECUTE` on its routines |
| `app_audit` | Audit tables | Nothing (administrators only) |
| `app_migration` | Migration bookkeeping | Nothing (deployment role only) |

`api` routines are `SECURITY DEFINER`, owned by a non-login role, and pin
`search_path` with `pg_temp` last. Functions are executable by `PUBLIC` by
default, so revoke that and grant `EXECUTE` to the application role only.
To change that default for future routines, always name the (non-superuser)
role that creates them: `ALTER DEFAULT PRIVILEGES FOR ROLE api_owner REVOKE
EXECUTE ON ROUTINES FROM PUBLIC`. Default privileges apply per database and per
creating role; without `FOR ROLE` they apply to the role running the command,
and if that role (or a superuser) later installs extensions, their functions
(pgcrypto `digest()`, the pgvector `<->` operator, pg_trgm, citext) become
unusable for every other role. Functions that run with the caller's privileges
from RLS policies, column `DEFAULT`s, `CHECK` constraints or views then need an
explicit `GRANT EXECUTE` to the roles that use those objects.
If a routine uses extension types, functions or operators (pgvector, PostGIS,
pgcrypto, ltree, pg_trgm), list the schema the extension is installed in
(usually `public`) before `pg_temp`, and make sure untrusted roles cannot
create objects there: `CREATE` on `public` is revoked from `PUBLIC` in
databases created by 15+, but not in databases upgraded from older versions.

```sql
CREATE FUNCTION api.get_customer(in_customer_id uuid)
RETURNS TABLE (id uuid, email text, name text)
LANGUAGE sql STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    SELECT c.id, c.email, c.name FROM data.customers c WHERE c.id = in_customer_id;
$$;

REVOKE EXECUTE ON FUNCTION api.get_customer(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.get_customer(uuid) TO app_user;
```

Details: [schema-architecture.md](references/schema-architecture.md),
[plpgsql-table-api.md](references/plpgsql-table-api.md). Templates for tables, triggers,
functions and procedures: [quick-reference.md](references/quick-reference.md). Migration
bookkeeping in PL/pgSQL: [migrations.md](references/migrations.md).

### Naming

| Object | Pattern | Example |
|---|---|---|
| Table | `snake_case`, plural | `orders`, `order_items` |
| Column | `snake_case` | `customer_id`, `created_at` |
| Primary key column | `id` | `id` |
| Foreign key column | `{referenced_table_singular}_id` | `customer_id` |
| Index | `{table}_{columns}_idx` | `orders_customer_id_idx` |
| Unique index | `{table}_{columns}_key` | `users_email_key` |
| Named constraint | `{table}_pk`, `{table}_{ref}_fk`, `{table}_{cols}_uk`, `{table}_{col}_ck` | `orders_customers_fk` |
| Function, procedure | `{action}_{entity}` | `get_customer`, `insert_order` |
| Trigger | `{table}_{timing}{event}_trg` | `orders_bu_trg` |

PL/pgSQL prefixes (Trivadis style): `l_` local, `g_` session-level, `co_`
constant, `in_` IN parameter, `out_` OUT parameter, `io_` INOUT parameter, `c_`
cursor, `r_` record, `t_` array, `e_` exception. Procedures accept IN, INOUT
and (since PostgreSQL 14) OUT parameters. Details:
[coding-standards-trivadis.md](references/coding-standards-trivadis.md),
[schema-naming.md](references/schema-naming.md).

### Data Types

| Use | Instead of | Why |
|---|---|---|
| `text` (with a `CHECK` if a limit is a business rule) | `char(n)`, arbitrary `varchar(n)` | Same storage and speed; `char(n)` pads with spaces |
| `numeric(p,s)` for money and exact quantities | `money`, `float` | `money` depends on `lc_monetary`; floats are inexact |
| `timestamptz` | `timestamp` | Stores an absolute instant; displays in the session time zone |
| `bigint GENERATED ALWAYS AS IDENTITY` | `serial`, `bigserial` | SQL-standard; no separate sequence permissions to manage |
| `uuid`: `uuidv7()` on 18+, `gen_random_uuid()` before | `uuid_generate_v4()` (extension) | Use UUIDs when IDs are created outside the database or exposed; time-ordered v7 keeps B-tree inserts local |
| `boolean` | integer flags | Self-describing |
| `jsonb` | `json`, EAV tables | Indexable, binary; keep relational data in columns |

Details: [data-types.md](references/data-types.md).

### Review Checklist

1. Applications get `EXECUTE` on `api` routines, not table privileges.
2. Every `SECURITY DEFINER` routine sets `search_path` (with `pg_temp` last) and
   has `EXECUTE` revoked from `PUBLIC`.
3. `RETURNS TABLE (...)` with explicit columns instead of `RETURNS SETOF table`
   for API routines, so new columns are not exposed by accident.
4. `NOT EXISTS` instead of `NOT IN (subquery)`: one `NULL` makes `NOT IN` return
   no rows.
5. Half-open ranges (`>= start AND < end`) instead of `BETWEEN` for timestamps.
6. Index foreign key columns that are joined on or whose parent rows are deleted
   or updated; PostgreSQL does not create these indexes.
7. `timestamptz`, `text`, identity columns, as in the table above.
8. Bound lock waits with `lock_timeout` (or `NOWAIT`), except for `CONCURRENTLY`
   operations (rule 5); use `SKIP LOCKED` only for queue-style work where
   skipping rows is acceptable.
9. Large backfills and deletes run in batches, not one statement.
10. pg_cron jobs that call application functions are scheduled with
    `cron.schedule_in_database(job, schedule, command, database)`:
    `cron.schedule()` runs the command in the `cron.database_name` database,
    where pg_cron is installed (usually `postgres`).

More: [anti-patterns.md](references/anti-patterns.md).

## Version Notes

| Feature | Version |
|---|---|
| `MERGE`; `UNIQUE NULLS NOT DISTINCT`; `security_invoker` views; `CREATE` on schema `public` no longer granted to `PUBLIC` | 15+ |
| `pg_stat_io`; SQL/JSON constructors and `IS JSON`; `any_value()` | 16+ |
| `JSON_TABLE()`; `MERGE ... RETURNING`; `COPY ... ON_ERROR ignore`; `transaction_timeout`; `pg_stat_checkpointer` replaces checkpoint columns of `pg_stat_bgwriter`; incremental base backups | 17+ |
| `uuidv7()`; virtual generated columns, the default kind when neither `VIRTUAL` nor `STORED` is given; `RETURNING old.*, new.*`; temporal keys `PRIMARY KEY (id, valid_at WITHOUT OVERLAPS)` (needs `btree_gist` for scalar key parts); `NOT NULL ... NOT VALID`; `NOT ENFORCED` constraints; B-tree skip scan; `EXPLAIN ANALYZE` shows buffers by default; asynchronous I/O; `pg_upgrade` keeps planner statistics | 18+ |
| `REPACK` (`VACUUM FULL`/`CLUSTER` replacement, with `CONCURRENTLY`); `INSERT ... ON CONFLICT DO SELECT`; `IGNORE NULLS` in `lag`/`lead`/`first_value`/`last_value`/`nth_value`; `COPY ... ON_ERROR set_null`; JIT off by default; `lz4` default TOAST compression; `max_locks_per_transaction` default 128 | 19 |

Upgrading between major versions: read the "Migration to Version N" section of
the release notes for every version skipped. After `pg_upgrade` from a server
older than 18, or for extended statistics, run
`vacuumdb --all --analyze-in-stages` (18+: add `--missing-stats-only`) before
production traffic; plans are poor until statistics exist. Logical replication
allows an upgrade with a short switchover instead of downtime.

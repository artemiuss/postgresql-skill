# Connection Pooling

Why PostgreSQL needs a pooler, how to size it, and which session features break in transaction pooling. Examples use PgBouncer (1.21+); the same rules apply to other transaction-mode poolers (Odyssey, PgCat, Supavisor and similar). Two common proxies behave differently:

- **Pgpool-II** pools per session, not per transaction: each child process caches backend connections, a client keeps its child until it disconnects, and `reset_query_list` (default `ABORT; DISCARD ALL`) resets the connection when the session ends. Session state is safe; it saves connection setup cost, not server connections.
- **Amazon RDS Proxy** multiplexes transactions but *pins* a client to its server connection for the rest of the session when it sees session state: `SET` (not `SET LOCAL` inside `BEGIN ... COMMIT`), `set_config()` even with `is_local = true`, SQL `PREPARE`, temporary tables, `LISTEN`, session advisory locks, cursors, `nextval`/`setval`. State does not leak, but pinned sessions stop sharing connections; watch the `DatabaseConnectionsCurrentlySessionPinned` metric.

## Table of Contents

1. [Agent Rules](#agent-rules)
2. [Why Pool](#why-pool)
3. [Sizing](#sizing)
4. [Pool Modes](#pool-modes)
5. [What Breaks in Transaction Mode](#what-breaks-in-transaction-mode)
6. [PgBouncer Configuration](#pgbouncer-configuration)
7. [Monitoring](#monitoring)
8. [Timeouts](#timeouts)

## Agent Rules

- Before raising `max_connections`, check whether a pooler is in front of the database and how many connections are actually busy (`state = 'active'`).
- When the application connects through a transaction-mode pooler, do not suggest session state: `SET`, `set_config(..., false)`, session advisory locks, `LISTEN`, temporary tables that outlive a transaction, SQL `PREPARE`, `WITH HOLD` cursors. Use the transaction-scoped forms below.
- Migrations, `LISTEN` consumers and other session-bound tools connect directly to PostgreSQL (or through a session-mode pool), not through the transaction pool.

## Why Pool

Each connection is a separate server process with its own memory (catalog caches, `work_mem` for every sort or hash it runs). Hundreds of mostly idle connections cost memory, make snapshots more expensive to take, and increase lock and CPU contention when they all become busy at once. Throughput usually peaks with far fewer active connections than clients. A pooler lets many client connections share a small number of server connections.

```sql
-- Connections by state (client backends only)
SELECT state, count(*)
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY state
ORDER BY count(*) DESC;

-- Headroom: max_connections minus the slots reserved for superusers
-- (superuser_reserved_connections) and, since 16, for pg_use_reserved_connections members
SELECT current_setting('max_connections')::int AS max_connections,
       current_setting('superuser_reserved_connections')::int AS superuser_reserved,
       (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS in_use;
```

Changing `max_connections` needs a restart. Many idle connections in `pg_stat_activity` with few active ones mean the application pools are too large or not shared.

## Sizing

- Start the server-side pool near `2 × CPU cores` of the database server (the PostgreSQL wiki's starting formula adds the number of effectively busy disks), then measure: raise it only while throughput grows and latency does not.
- The pool size applies per database/user pair in PgBouncer (`default_pool_size`); several pairs add up. Keep the total below `max_connections` minus what migrations, replicas, monitoring and administrators need.
- Application-side pools (HikariCP, SQLAlchemy, node-postgres, ...) times the number of application instances is the number of client connections the pooler must accept (`max_client_conn`), not the number of server connections.
- Long transactions hold a server connection for their whole duration in transaction mode; they, not the pool size, are usually what starves the pool.

## Pool Modes

| Mode | Server connection is held | Use for |
|---|---|---|
| `session` | Until the client disconnects | Tools that need session state; no multiplexing benefit for long-lived clients |
| `transaction` | Until the transaction ends | Web and API applications; the usual choice |
| `statement` | Until the statement ends; multi-statement transactions are refused | Autocommit-only workloads |

## What Breaks in Transaction Mode

Consecutive transactions of one client may run on different server connections, and PgBouncer does not reset the connection between clients in this mode (`server_reset_query` is used only in session mode).

| Feature | In transaction mode | Use instead |
|---|---|---|
| `SET` / `RESET` (parameters PgBouncer does not track, see below) | Leaks to other clients, or is lost | `SET LOCAL` inside the transaction, or role/database defaults (`ALTER ROLE ... SET`) |
| `set_config(name, value, false)` | Same as `SET` | `set_config(name, value, true)` in each transaction |
| Session advisory locks (`pg_advisory_lock`) | Lock stays on a connection another client gets | `pg_advisory_xact_lock` |
| `LISTEN` | Notifications go to whichever client holds the connection | A direct connection for listeners (`NOTIFY` itself works) |
| SQL `PREPARE` / `EXECUTE` / `DEALLOCATE` | Statement missing on the next connection | Protocol-level prepared statements with `max_prepared_statements` > 0 (1.21+) |
| Temporary tables kept across transactions | Visible to the next client, or missing | `ON COMMIT DROP` temporary tables, or regular tables |
| `WITH HOLD` cursors | Not supported | Keyset pagination |
| `LOAD` | Not supported | `session_preload_libraries` |

PgBouncer tracks parameters that the server reports to the client (`ParameterStatus`) and restores them per client, whether they come from the startup packet or a `SET`: `application_name`, `client_encoding`, `DateStyle`, `TimeZone`, `standard_conforming_strings` always, and `IntervalStyle` since 1.20. Since 1.26 it tracks every reported parameter by default, which adds `session_authorization`, `default_transaction_read_only` (reported since PostgreSQL 14) and `search_path` (reported since 18); with 1.20-1.25 list them in `track_extra_parameters`. Everything else (`statement_timeout`, `work_mem`, `role`, custom `app.*` settings) is not tracked. See [track_extra_parameters](https://www.pgbouncer.org/config.html#track_extra_parameters).

```sql
-- Transaction-scoped context that is safe behind a transaction pooler
BEGIN;
SELECT set_config('app.current_tenant_id', '6f1c2a9e-8b1d-4c3e-9a7f-2d5e8b4c1a01', true);
SET LOCAL statement_timeout = '5s';
SELECT current_setting('app.current_tenant_id');
COMMIT;
```

## PgBouncer Configuration

```ini
[databases]
; clients connect to "myapp"; PgBouncer connects to the real database
myapp = host=127.0.0.1 port=5432 dbname=myapp

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 6432
auth_type = scram-sha-256
auth_file = /etc/pgbouncer/userlist.txt
pool_mode = transaction
; client connections accepted (default 100)
max_client_conn = 2000
; server connections per database/user pair (default 20)
default_pool_size = 20
; extra connections after reserve_pool_timeout seconds of waiting (default 0)
reserve_pool_size = 5
; protocol-level prepared statements in transaction mode
; (1.21+; default 200 since 1.24, 0 before)
max_prepared_statements = 200
; disconnect clients whose query waited this long for a server connection (default 120)
query_wait_timeout = 30
```

Comments in `pgbouncer.ini` must be on their own line: `;` or `#` later in a line becomes part of the value.

## Monitoring

```text
-- PgBouncer admin console: psql -p 6432 -U <admin user> pgbouncer
SHOW POOLS;   -- cl_waiting > 0 for long, or a growing maxwait: the pool is exhausted
SHOW STATS;   -- per-database transaction and query rates, average times
SHOW CLIENTS; -- which clients are connected and waiting
```

On the server, sessions that hold a pooled connection without working:

```sql
SELECT pid, usename, application_name, state, now() - xact_start AS xact_age, left(query, 60) AS query
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND state IN ('idle in transaction', 'idle in transaction (aborted)')
ORDER BY xact_start;
```

## Timeouts

```sql
-- Defaults for the application role (apply to new sessions)
ALTER ROLE app_user SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE app_user SET statement_timeout = '15s';
-- 17+: limit the whole transaction
-- ALTER ROLE app_user SET transaction_timeout = '60s';
```

- `idle_session_timeout` (14+) closes idle sessions; do not set it for connections that a pooler keeps open on purpose.
- Set timeouts per role or database rather than globally, so migrations and maintenance jobs can run longer under their own role.

Related: [session-management.md](session-management.md) (session variables and context), [process-architecture.md](process-architecture.md) (process model, memory per connection), [row-level-security.md](row-level-security.md) (tenant context with pooling).

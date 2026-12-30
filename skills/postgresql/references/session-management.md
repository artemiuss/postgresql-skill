# Sessions, Request Context and Connection Settings

What a database session carries, how to pass per-request context (user,
tenant, request ID) safely, and which per-session limits and timeouts to set.
Pooler setup and sizing: [connection-pooling.md](connection-pooling.md).
Memory and processes per connection: [process-architecture.md](process-architecture.md).
Using the context in policies: [row-level-security.md](row-level-security.md);
in change logs: [audit-logging.md](audit-logging.md).

## What Lives in a Session

Every connection is a server process with its own state. With a pooler in
transaction mode, consecutive transactions of one client may run on different
server connections, and one server connection serves many clients, so only
transaction-scoped state is safe there.

| State | Scope | Safe with transaction pooling? |
|---|---|---|
| `SET LOCAL x = ...`, `set_config(x, ..., true)` | Transaction | Yes |
| `SET x = ...`, `set_config(x, ..., false)` | Session | No: leaks to other clients |
| `SET LOCAL ROLE` | Transaction | Yes |
| `SET ROLE`, `SET SESSION AUTHORIZATION` | Session | No |
| Temporary tables | Session (or `ON COMMIT DROP`) | Only `ON COMMIT DROP` |
| `pg_advisory_xact_lock` | Transaction | Yes |
| `pg_advisory_lock` | Session | No |
| `LISTEN` | Session | No |
| SQL `PREPARE` | Session | No (protocol-level prepared statements: PgBouncer 1.21+ can track them) |

`DISCARD ALL` resets all of it; session-mode poolers run it between clients.

## Custom Settings as Context Variables

Any two-part name (`prefix.name`) can be set without declaring it. Values are
always `text`. Rules that avoid the usual bugs:

- Read with `current_setting(name, true)`: the second argument returns `NULL`
  instead of raising when the variable was never set in this session.
- After a transaction-local value ends, the variable still exists in that
  session with the value `''`, not `NULL`. Treat `''` as "not set"
  (`nullif(..., '')`), especially on pooled connections.
- Cast on read (`::bigint`, `::uuid`), inside a helper, so a malformed value
  fails in one place.
- Use one prefix per application (`shop.`), not names that look like core
  settings.

```sql
-- Session scope vs transaction scope
SELECT set_config('shop.locale', 'de-AT', false);    -- until the session ends
BEGIN;
SELECT set_config('shop.actor_id', '1187', true);    -- until COMMIT/ROLLBACK
SELECT current_setting('shop.actor_id');
COMMIT;
SELECT current_setting('shop.actor_id', true) AS after_commit;   -- '' (empty), not NULL

-- Never set in this session: NULL with missing_ok, an error without it
SELECT current_setting('shop.never_set', true);
```

### A Request-Context Helper

Set everything the request needs once at the start of each transaction, and
read it through small functions. When a policy or a filter over many rows
calls one, write it as a scalar subquery, `(SELECT private.actor_id())`: the
planner then evaluates it once per query as an InitPlan instead of once per
row. That matters most for PL/pgSQL or `SECURITY DEFINER` helpers such as
`private.require_actor()`, which cannot be inlined (see
[row-level-security.md](row-level-security.md)).

```sql
CREATE FUNCTION api.begin_request(in_actor_id bigint, in_shop_id bigint, in_request_id text)
RETURNS void
LANGUAGE sql
AS $$
    SELECT set_config('shop.actor_id',   in_actor_id::text, true),
           set_config('shop.shop_id',    in_shop_id::text,  true),
           set_config('shop.request_id', in_request_id,     true);
$$;

CREATE FUNCTION private.actor_id()
RETURNS bigint
LANGUAGE sql
STABLE
AS $$
    SELECT nullif(current_setting('shop.actor_id', true), '')::bigint;
$$;

CREATE FUNCTION private.require_actor()
RETURNS bigint
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    l_actor bigint := private.actor_id();
BEGIN
    IF l_actor IS NULL THEN
        RAISE EXCEPTION 'no request context: call api.begin_request() first'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN l_actor;
END;
$$;

CREATE TABLE data.shop_staff (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shop_id     bigint NOT NULL,
    display_name text NOT NULL
);
INSERT INTO data.shop_staff (shop_id, display_name) VALUES (7, 'Ines');

CREATE FUNCTION api.my_staff_profile()
RETURNS TABLE (id bigint, shop_id bigint, display_name text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    SELECT s.id, s.shop_id, s.display_name
    FROM data.shop_staff s
    WHERE s.id = (SELECT private.require_actor());
$$;

-- One request = one transaction
BEGIN;
SELECT api.begin_request(1, 7, 'req-77f0');
SELECT * FROM api.my_staff_profile();
COMMIT;
```

**Trust.** Any SQL the client sends can call `set_config`, so these values
are claims by the application, not authenticated facts. That is fine when
only your application code talks to the database. If clients can run
arbitrary SQL (SQL injection, a shared reporting login), derive the context
inside a `SECURITY DEFINER` function from something the client cannot forge
(for example, a verified token passed as an argument), or use separate
database roles.

## Switching Roles per Request

A pooler can log in as one low-privilege role and switch to the end user's
database role per transaction. The login role is created `NOINHERIT` and is
a member of each role it may switch to:

```sql
CREATE ROLE web_gateway LOGIN NOINHERIT;
CREATE ROLE shop_clerk NOLOGIN;
CREATE ROLE shop_manager NOLOGIN;
GRANT shop_clerk, shop_manager TO web_gateway;

-- Per request, inside the transaction:
-- BEGIN; SET LOCAL ROLE shop_clerk; ...; COMMIT;
```

`SET ROLE` is not a barrier against the client: whoever controls the SQL can
run `RESET ROLE` or `SET ROLE` to any role the login role belongs to. In 16+
the `SET` option of a grant (`GRANT shop_manager TO web_gateway WITH SET
TRUE`) controls whether `SET ROLE` to that role is allowed at all.

## Per-Role and Per-Database Defaults

Settings attached to roles and databases apply when a session starts, so
every connection gets them without application code:

```sql
CREATE ROLE shop_api NOLOGIN;
ALTER ROLE shop_api SET statement_timeout = '15s';
ALTER ROLE shop_api SET lock_timeout = '3s';
ALTER ROLE shop_api SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE shop_api SET search_path = api, pg_temp;

CREATE ROLE shop_reports NOLOGIN;
ALTER ROLE shop_reports SET statement_timeout = '10min';
ALTER ROLE shop_reports SET work_mem = '64MB';
ALTER ROLE shop_reports SET default_transaction_read_only = on;

-- Where each default comes from (setdatabase/setrole 0 = any)
SELECT coalesce(d.datname, '*') AS database, coalesce(r.rolname, '*') AS role, s.setconfig
FROM pg_db_role_setting s
LEFT JOIN pg_database d ON d.oid = s.setdatabase
LEFT JOIN pg_roles r ON r.oid = s.setrole;
```

Precedence, highest first: `SET` in the session, then
`ALTER ROLE ... IN DATABASE ... SET`, `ALTER ROLE ... SET`,
`ALTER DATABASE ... SET`, then the server configuration. `SHOW` or
`pg_settings.source` tells which one won. Role defaults are the role the
session *logged in* as; `SET ROLE` does not load the target role's defaults.

## Timeouts

| Setting | Ends | Default | Typical value |
|---|---|---|---|
| `statement_timeout` | Any statement running longer | 0 (off) | Seconds for OLTP roles, minutes for reports |
| `lock_timeout` | A statement waiting for a lock longer | 0 | 1–5 s; always set before DDL on busy tables |
| `idle_in_transaction_session_timeout` | Session idle inside an open transaction | 0 | 30–60 s |
| `idle_session_timeout` (14+) | Session idle outside a transaction | 0 | Off behind a pooler (it would kill pooled server connections); minutes for direct clients |
| `transaction_timeout` (17+) | Any transaction running longer, idle or not | 0 | Above the longest legitimate transaction |
| `client_connection_check_interval` (14+) | Query whose client has disconnected | 0 | A few seconds for long queries from flaky clients |

Set them per role or per transaction rather than globally where workloads
differ. A canceled statement aborts the transaction; the client must roll
back. `idle_in_transaction_session_timeout` and `transaction_timeout`
terminate the session, not only the transaction.

## Connection Limits

- `max_connections` (default 100) is a hard limit and needs a restart.
  Each connection is a process with its own memory; with hundreds of active
  clients, put a pooler in front instead of raising it
  ([connection-pooling.md](connection-pooling.md)).
- `superuser_reserved_connections` (default 3) keeps slots for superusers.
  Since 16, `reserved_connections` (default 0) keeps further slots for
  members of `pg_use_reserved_connections`, such as a monitoring role.
- Per role and per database limits stop one client from using every slot:

```sql
ALTER ROLE shop_reports CONNECTION LIMIT 8;

SELECT rolname, rolconnlimit FROM pg_roles WHERE rolconnlimit >= 0;
```

## Inspecting and Ending Sessions

Set `application_name` in every connection string (`application_name=checkout-svc`)
so `pg_stat_activity` and the log (`%a` in `log_line_prefix`) show which
service a session belongs to.

```sql
-- Sessions by service and state
SELECT application_name, state, count(*) AS sessions,
       max(now() - state_change) AS longest_in_state
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY 1, 2
ORDER BY sessions DESC;

-- Open transactions doing nothing: they hold locks and block vacuum
SELECT pid, usename, application_name, now() - xact_start AS xact_age,
       left(query, 60) AS last_statement
FROM pg_stat_activity
WHERE state LIKE 'idle in transaction%'
  AND xact_start < now() - interval '1 minute'
ORDER BY xact_start;
```

`pg_cancel_backend(pid)` cancels the running statement;
`pg_terminate_backend(pid)` ends the session and rolls back its transaction.
Non-superusers can signal sessions of their own role, or any non-superuser
session if they are members of `pg_signal_backend`. Prefer the timeouts above
to periodic kill jobs.

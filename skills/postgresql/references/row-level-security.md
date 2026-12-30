# Row-Level Security

Row-level security (RLS) adds a per-row filter to every query on a table,
on top of the table privileges. It is the usual way to keep tenants apart
in a shared schema and to express "only the author or an admin may change
this" once, in the database, instead of in every query.

In this skill's layout the application calls `SECURITY DEFINER` routines in
`api` that run as the owner of the tables (see
[plpgsql-table-api.md](plpgsql-table-api.md)). The owner skips RLS unless the
table has `FORCE ROW LEVEL SECURITY`, so that flag is part of the pattern, not
an extra.

## Who Is Filtered

| Querying role | Policies applied? |
|---|---|
| Superuser | Never |
| Role with `BYPASSRLS` | Never (the attribute is not inherited through role membership) |
| Owner of the table | Only if the table has `FORCE ROW LEVEL SECURITY` |
| Any other role, RLS enabled | Yes; with no policy for the command, no rows (default deny) |
| Any role, RLS not enabled | No; policies exist but are ignored |

Other paths around the policies:

- **Views** read their tables as the view owner, so the owner's RLS status
  counts, not the caller's. On 15+ create the view `WITH (security_invoker = true)`
  to check the caller instead.
- **`SECURITY DEFINER` functions** run as their owner; inside them
  `current_user` is the owner.
- **Constraints** are checked against all rows: foreign key checks and unique
  indexes see rows the caller cannot, and a unique violation tells the caller
  that a hidden row exists.
- **`TRUNCATE`** is not subject to RLS.
- **`row_security = off`** does not bypass anything: a query that policies
  would filter fails with an error instead. `pg_dump` sets it so a dump is
  never silently incomplete.

## How Policies Combine

| Command | Existing rows must pass | New rows must pass |
|---|---|---|
| `SELECT` | `USING` of `SELECT`/`ALL` policies | |
| `INSERT` | | `WITH CHECK` of `INSERT`/`ALL` policies |
| `UPDATE` | `USING` of `UPDATE`/`ALL` policies (and of `SELECT` policies if the statement reads columns, e.g. in `WHERE` or `RETURNING`) | `WITH CHECK` of `UPDATE`/`ALL` policies (and `SELECT` policies' `USING` if the statement reads columns) |
| `DELETE` | `USING` of `DELETE`/`ALL` policies (and `SELECT` policies if it reads columns) | |
| `INSERT ... ON CONFLICT DO UPDATE` | `UPDATE` and `SELECT` rules for the conflicting row | `INSERT` and `UPDATE` checks |

- **Permissive** policies (the default) are OR-ed; **restrictive** ones are
  AND-ed on top. A table with only restrictive policies returns nothing: at
  least one permissive policy must allow the row.
- An `UPDATE` or `ALL` policy without `WITH CHECK` uses its `USING` expression
  for the new row too. An `INSERT` policy takes only `WITH CHECK`.
- Rows that fail `USING` are silently skipped; rows that fail `WITH CHECK`
  raise `new row violates row-level security policy`.
- Defaults: `AS PERMISSIVE`, `FOR ALL`, `TO PUBLIC`.

A good shape for multi-tenant tables: one **restrictive** policy that fences
the tenant, plus **permissive** per-command policies that say who may do what
inside it. A forgotten tenant condition in a permissive policy then cannot
open the fence.

## Request Context

Policies need to know who is asking. With a connection pool the database role
is the same for everyone, so the application puts the identity into
transaction-scoped settings:

- `set_config('app.member_id', '42', true)`: the third argument `true` ends
  the value with the transaction. A session-level value stays on the server
  connection, and a transaction-mode pooler hands it to the next client.
- Any role can set any `app.*` setting, so the identity in it is whatever
  the client claims. The context is a security boundary only if clients
  cannot run their own SQL (the application server is the only client), or
  if a `SECURITY DEFINER` routine derives it from something they cannot
  forge (a verified token, the login role). Every policy and routine below
  that reads `app.member_id` inherits this assumption.
- Read it with `current_setting(name, true)`: the `true` returns `NULL`
  instead of an error when the setting is missing, so policies deny rather
  than fail.

## Example: Workspace Isolation

A task tracker where each workspace is a tenant. Members see public tasks
of their workspace plus private ones they created, are assigned to or watch.

```sql
CREATE ROLE tracker_owner NOLOGIN;   -- owns tables and api routines
CREATE ROLE tracker_app   NOLOGIN;   -- what the application connects as
CREATE ROLE tracker_bi    NOLOGIN;   -- reporting, reads tables directly

CREATE TABLE data.workspaces (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL
);

CREATE TABLE data.members (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id bigint NOT NULL REFERENCES data.workspaces (id),
    email        text NOT NULL,
    is_admin     boolean NOT NULL DEFAULT false
);

CREATE TABLE data.tasks (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id bigint NOT NULL REFERENCES data.workspaces (id),
    created_by   bigint NOT NULL REFERENCES data.members (id),
    assignee_id  bigint REFERENCES data.members (id),
    title        text NOT NULL,
    is_private   boolean NOT NULL DEFAULT false
);
CREATE INDEX tasks_workspace_id_idx ON data.tasks (workspace_id);
CREATE INDEX tasks_created_by_idx   ON data.tasks (created_by);
CREATE INDEX tasks_assignee_id_idx  ON data.tasks (assignee_id);

CREATE TABLE data.task_watchers (
    task_id   bigint NOT NULL REFERENCES data.tasks (id) ON DELETE CASCADE,
    member_id bigint NOT NULL REFERENCES data.members (id),
    PRIMARY KEY (task_id, member_id)
);
CREATE INDEX task_watchers_member_id_idx ON data.task_watchers (member_id);

INSERT INTO data.workspaces (name) VALUES ('Acme'), ('Globex');
INSERT INTO data.members (workspace_id, email, is_admin)
VALUES (1, 'ada@acme.test', true), (1, 'bo@acme.test', false), (2, 'cy@globex.test', false);
INSERT INTO data.tasks (workspace_id, created_by, assignee_id, title, is_private)
VALUES (1, 1, 2,    'Plan Q3 roadmap', false),
       (1, 1, NULL, 'Salary review',   true),
       (1, 2, NULL, 'Fix login bug',   true),
       (2, 3, NULL, 'Globex onboarding', false);

ALTER TABLE data.workspaces    OWNER TO tracker_owner;
ALTER TABLE data.members       OWNER TO tracker_owner;
ALTER TABLE data.tasks         OWNER TO tracker_owner;
ALTER TABLE data.task_watchers OWNER TO tracker_owner;
GRANT USAGE ON SCHEMA data, private TO tracker_owner, tracker_bi;
GRANT SELECT ON data.tasks TO tracker_bi;   -- not task_watchers: it has no RLS
```

Context helpers. They are plain SQL functions over `current_setting()`, so the
planner inlines them:

```sql
CREATE FUNCTION private.ctx_workspace_id()
RETURNS bigint
LANGUAGE sql
STABLE
AS $$ SELECT nullif(current_setting('app.workspace_id', true), '')::bigint $$;

CREATE FUNCTION private.ctx_member_id()
RETURNS bigint
LANGUAGE sql
STABLE
AS $$ SELECT nullif(current_setting('app.member_id', true), '')::bigint $$;
```

Membership lookups read another table, so they cannot be inlined. Make them
`SECURITY DEFINER` (they then read `task_watchers` as its owner) and call them
uncorrelated, so they run once per statement:

```sql
CREATE FUNCTION private.ctx_watched_task_ids()
RETURNS SETOF bigint
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    SELECT w.task_id FROM data.task_watchers w
    WHERE w.member_id = private.ctx_member_id();
$$;

CREATE FUNCTION private.ctx_is_admin()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    -- Admin of the workspace in the context, not of any workspace
    SELECT coalesce((SELECT m.is_admin FROM data.members m
                     WHERE m.id = private.ctx_member_id()
                       AND m.workspace_id = private.ctx_workspace_id()), false);
$$;

ALTER FUNCTION private.ctx_watched_task_ids() OWNER TO tracker_owner;
ALTER FUNCTION private.ctx_is_admin() OWNER TO tracker_owner;

-- Policies run their functions as the querying role: every role the
-- policies apply to needs EXECUTE (the owner has it already)
REVOKE EXECUTE ON FUNCTION private.ctx_watched_task_ids(), private.ctx_is_admin() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION private.ctx_watched_task_ids(), private.ctx_is_admin() TO tracker_bi;
```

The policies: a restrictive fence, then what each command may touch inside it.

```sql
ALTER TABLE data.tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE data.tasks FORCE ROW LEVEL SECURITY;   -- api routines run as the owner

CREATE POLICY tasks_workspace_fence ON data.tasks
    AS RESTRICTIVE
    FOR ALL
    USING      (workspace_id = (SELECT private.ctx_workspace_id()))
    WITH CHECK (workspace_id = (SELECT private.ctx_workspace_id()));

CREATE POLICY tasks_read ON data.tasks
    FOR SELECT
    USING (NOT is_private
           OR created_by  = (SELECT private.ctx_member_id())
           OR assignee_id = (SELECT private.ctx_member_id())
           OR id IN (SELECT private.ctx_watched_task_ids()));

CREATE POLICY tasks_create ON data.tasks
    FOR INSERT
    WITH CHECK (created_by = (SELECT private.ctx_member_id()));

-- Author or assignee may edit; the new row must keep an author or assignee
-- of the editor, or the editor could hand the task away and lose it
CREATE POLICY tasks_edit ON data.tasks
    FOR UPDATE
    USING      (created_by = (SELECT private.ctx_member_id())
                OR assignee_id = (SELECT private.ctx_member_id()))
    WITH CHECK (created_by = (SELECT private.ctx_member_id())
                OR assignee_id = (SELECT private.ctx_member_id())
                OR (SELECT private.ctx_is_admin()));

CREATE POLICY tasks_remove ON data.tasks
    FOR DELETE
    USING (created_by = (SELECT private.ctx_member_id())
           OR (SELECT private.ctx_is_admin()));
```

The reporting role reads the table directly; the same policies apply to it:

```sql
BEGIN;
SET LOCAL ROLE tracker_bi;
SELECT set_config('app.workspace_id', '1', true),
       set_config('app.member_id',    '2', true);   -- bo@acme.test
SELECT id, title FROM data.tasks ORDER BY id;        -- 1 and 3: not "Salary review", nothing from Globex
ROLLBACK;

BEGIN;
SET LOCAL ROLE tracker_bi;
SELECT count(*) FROM data.tasks;                     -- no context: 0 rows, no error
ROLLBACK;
```

## Through the API Layer

`api` routines are `SECURITY DEFINER` and owned by the table owner. With
`FORCE ROW LEVEL SECURITY` the policies apply inside them, so a routine that
forgets a `WHERE workspace_id = ...` still cannot leak another tenant's rows.

```sql
CREATE FUNCTION api.list_tasks()
RETURNS TABLE (id bigint, title text, is_private boolean)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    SELECT t.id, t.title, t.is_private FROM data.tasks t ORDER BY t.id;
$$;

CREATE FUNCTION api.reassign_task(in_task_id bigint, in_assignee_id bigint)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
BEGIN
    UPDATE data.tasks SET assignee_id = in_assignee_id WHERE id = in_task_id;
    RETURN FOUND;      -- false: no such task, or not editable by this member
END;
$$;

ALTER FUNCTION api.list_tasks() OWNER TO tracker_owner;
ALTER FUNCTION api.reassign_task(bigint, bigint) OWNER TO tracker_owner;
REVOKE EXECUTE ON FUNCTION api.list_tasks(), api.reassign_task(bigint, bigint) FROM PUBLIC;
GRANT USAGE ON SCHEMA api TO tracker_app;
GRANT EXECUTE ON FUNCTION api.list_tasks(), api.reassign_task(bigint, bigint) TO tracker_app;

BEGIN;
SET LOCAL ROLE tracker_app;
SELECT set_config('app.workspace_id', '1', true), set_config('app.member_id', '2', true);
SELECT * FROM api.list_tasks();
SELECT api.reassign_task(2, 2);   -- "Salary review" is not bo's: false
ROLLBACK;
```

Rules for this layer:

- **Never use `current_user` or `session_user` in policies** that `api`
  routines rely on: inside a `SECURITY DEFINER` routine `current_user` is the
  owner. Use the request context.
- **Cross-tenant routines** (support tools, billing jobs) need an owner that
  is not filtered: a separate `NOLOGIN BYPASSRLS` role owning just those
  routines. A `SET ROLE` clause on the function does not work (`cannot set
  parameter "role" within security-definer function`). Creating a
  `BYPASSRLS` role needs a superuser, or on 16+ a `CREATEROLE` role that has
  `BYPASSRLS` itself. Such routines must check the caller's rights themselves,
  including **which tenant** the caller may act for, and filter explicitly
  (example below).
- **Setting the context inside a routine** (`set_config(..., true)` from a
  parameter) is acceptable only when the caller is trusted to choose the
  tenant. It guards against forgotten filters, not against a hostile caller.

A support routine that reads one workspace past the policies. Checking only
"is an admin" would let an admin of one workspace read every other one, so it
checks admin rights in the requested workspace:

```sql
CREATE ROLE tracker_support NOLOGIN BYPASSRLS;     -- owns cross-tenant routines only
GRANT USAGE ON SCHEMA data, private TO tracker_support;
GRANT SELECT ON data.tasks, data.members TO tracker_support;

CREATE FUNCTION api.admin_list_tasks(in_workspace_id bigint)
RETURNS TABLE (id bigint, title text, is_private boolean)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM data.members m
                   WHERE m.id = private.ctx_member_id()
                     AND m.workspace_id = in_workspace_id
                     AND m.is_admin) THEN
        RAISE EXCEPTION 'member % is not an admin of workspace %',
                        private.ctx_member_id(), in_workspace_id
            USING ERRCODE = '42501';
    END IF;

    RETURN QUERY
    SELECT t.id, t.title, t.is_private
    FROM data.tasks t
    WHERE t.workspace_id = in_workspace_id      -- RLS is bypassed: filter explicitly
    ORDER BY t.id;
END;
$$;

ALTER FUNCTION api.admin_list_tasks(bigint) OWNER TO tracker_support;
REVOKE EXECUTE ON FUNCTION api.admin_list_tasks(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.admin_list_tasks(bigint) TO tracker_app;

BEGIN;
SET LOCAL ROLE tracker_app;
SELECT set_config('app.member_id', '1', true);     -- ada, admin of Acme
SELECT * FROM api.admin_list_tasks(1);             -- all Acme tasks, private ones included
ROLLBACK;
```

The same admin asking for Globex is refused:

```sql
BEGIN;
SET LOCAL ROLE tracker_app;
SELECT set_config('app.member_id', '1', true);
SELECT * FROM api.admin_list_tasks(2);
ROLLBACK;
```

## Performance

- **Index every column that policies compare**, with the tenant column first
  in composite indexes that serve tenant-scoped queries.
- **Wrap argument-free function calls in a scalar subquery:**
  `(SELECT private.ctx_member_id())` becomes an InitPlan evaluated once per
  statement. Without it, a function that cannot be inlined (PL/pgSQL,
  `SECURITY DEFINER`, or SQL that reads tables) is called for every row.
  Passing a column into the wrapped call (`(SELECT f(t.owner_id))`) makes it
  correlated, and it runs per row again.
- **Return sets once, compare per row:** `id IN (SELECT f())` with an
  uncorrelated set-returning function is hashed once per statement.
- **Leakproofness:** a condition the user writes is evaluated before the
  policy filter only if its functions and operators are `LEAKPROOF`. The
  built-in equality and ordering operators of common types are; `LIKE`
  (`textlike`) and most user functions are not, so such conditions run after the policy and may not use an index
  as expected. Check the plan as the real role.
- **Precompute expensive rules** (transitive team access, org hierarchies)
  into a table keyed by member, maintained by triggers or a job, and make the
  policy a simple lookup.

Look at plans as a role the policies apply to, not as a superuser:

```sql
BEGIN;
SET LOCAL ROLE tracker_bi;
SELECT set_config('app.workspace_id', '1', true), set_config('app.member_id', '1', true);
EXPLAIN (COSTS OFF) SELECT title FROM data.tasks WHERE assignee_id = 2;
ROLLBACK;
```

`InitPlan` lines are evaluated once; a `SubPlan` inside a `Filter` runs per
row.

## Testing

- Run tests as the role the application uses (`SET LOCAL ROLE` inside a
  transaction that is rolled back). A test run as superuser or owner
  passes no matter what the policies say.
- For each table test: another tenant's rows are invisible; inserts into
  another tenant fail; updates that move a row out of the caller's reach fail;
  no context means no rows.
- pgTAP assertions and fixtures: [testing-patterns.md](testing-patterns.md).

```sql
DO $$
DECLARE
    l_seen bigint;
BEGIN
    SET LOCAL ROLE tracker_bi;
    PERFORM set_config('app.workspace_id', '2', true);
    PERFORM set_config('app.member_id', '3', true);

    SELECT count(*) INTO l_seen FROM data.tasks WHERE workspace_id = 1;
    IF l_seen <> 0 THEN
        RAISE EXCEPTION 'RLS leak: % Acme tasks visible to a Globex member', l_seen;
    END IF;
    RESET ROLE;
END;
$$;
```

Inserting into a foreign workspace is rejected by the restrictive fence:

```sql
BEGIN;
SET LOCAL ROLE tracker_owner;   -- the role api routines run as
SELECT set_config('app.workspace_id', '2', true), set_config('app.member_id', '3', true);
INSERT INTO data.tasks (workspace_id, created_by, title) VALUES (1, 3, 'sneaky');
ROLLBACK;
```

## Audit

```sql
-- Tables in data: RLS enabled, forced, and how many policies
SELECT c.oid::regclass             AS table_name,
       c.relrowsecurity            AS enabled,
       c.relforcerowsecurity       AS forced,
       count(p.polname)            AS policies
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_policy p ON p.polrelid = c.oid
WHERE n.nspname = 'data' AND c.relkind IN ('r', 'p')
GROUP BY c.oid, c.relrowsecurity, c.relforcerowsecurity
ORDER BY enabled, table_name;

-- Policy text, as the planner sees it
SELECT tablename, policyname, permissive, cmd, roles, qual, with_check
FROM pg_policies
WHERE schemaname = 'data'
ORDER BY tablename, policyname;
```

## Pitfalls

- **RLS enabled, no policy:** the application sees nothing; the owner (without
  `FORCE`) sees everything, so tests run as owner do not notice.
- **A permissive `USING (false)` "deny" policy** does nothing; deny with a
  restrictive policy.
- **A `SELECT` policy alone** does not allow `UPDATE` or `DELETE`; each command
  needs its own permissive policy (or one `FOR ALL`).
- **Soft-delete filters as restrictive `SELECT` policies** break the
  soft delete itself: `UPDATE ... SET deleted_at = now() WHERE id = $1` reads
  columns, so the new row must still pass the `SELECT` policies and fails.
  Scope such a policy to read-only roles (`TO reporting_role`), never the
  default `TO PUBLIC`, or filter in the `api` routines.
- **Policies on partitioned tables** apply to queries through the parent;
  querying a partition directly uses the partition's own RLS settings.
- **Session-level context with a pooler** leaks one client's identity to the
  next; always pass `true` to `set_config`.
- **Client address checks** (`inet_client_addr()`) see the pooler or proxy,
  and return `NULL` over a Unix socket.

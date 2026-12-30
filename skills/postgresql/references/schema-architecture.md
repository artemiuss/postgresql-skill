# Schema Layout and Privileges

How this skill splits a database into schemas, which roles own and use them,
and how applications reach data only through an API layer of routines and
views. Routine templates: [plpgsql-table-api.md](plpgsql-table-api.md);
naming: [schema-naming.md](schema-naming.md); migration bookkeeping:
[migrations.md](migrations.md); per-row access rules:
[row-level-security.md](row-level-security.md).

## The Layout

| Schema | Holds | Who can use it |
|---|---|---|
| `data` | Tables, sequences, indexes, constraints | Owner only |
| `private` | Trigger functions, helpers, internal routines | Owner only |
| `api` | Functions, procedures and views the application calls | Application roles: `USAGE` + `EXECUTE`/`SELECT` |
| `api_v2`, ... | A new, incompatible API version beside the old one | As `api` |
| `app_audit` | Change logs ([audit-logging.md](audit-logging.md)) | Written by triggers, read by auditors |
| `app_migration` | Migration bookkeeping ([migrations.md](migrations.md)) | Deployment role only |
| `public` | Extensions (pgcrypto, PostGIS, pgvector, ...) | Read-only for everyone; nobody else creates objects there |

Why bother: the application cannot run arbitrary SQL against tables, so the
API routines are the only write path and can enforce rules; tables can be
refactored behind a stable API; and privileges are granted on a handful of
schemas and routines instead of on every table.

When a framework or ORM must query tables directly, keep the layering for
ownership (tables owned by a non-login role, app roles granted only what they
need) and skip the routine layer: the privilege rules below still apply.

## Roles

- **Owner** (`NOLOGIN`): owns all schemas and objects. Migrations run as this
  role (`SET ROLE` from a deploy login), so every new object gets the same
  owner and the default privileges below apply to it.
- **Application login roles**: no ownership, `USAGE` on `api` only, `EXECUTE`
  on the routines they need. One role per service makes `pg_stat_activity`,
  connection limits and grants easier to manage.
- **Read-only roles** for reporting: `SELECT` on `api` views or on specific
  tables, `default_transaction_read_only = on`.
- Group roles (`NOLOGIN`) carry the grants; login roles are members.

## Setup Script

```sql
CREATE ROLE gym_owner NOLOGIN;
CREATE ROLE gym_app_rw NOLOGIN;            -- group: what the services may do
CREATE ROLE gym_checkin_svc LOGIN IN ROLE gym_app_rw;   -- password set separately

CREATE SCHEMA data    AUTHORIZATION gym_owner;
CREATE SCHEMA private AUTHORIZATION gym_owner;
CREATE SCHEMA api     AUTHORIZATION gym_owner;

-- Nobody but the database owner creates objects in public. This is the
-- default for databases created by PostgreSQL 15+, not for older databases
-- that were upgraded
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

GRANT USAGE ON SCHEMA api TO gym_app_rw;

-- New functions and procedures are executable by PUBLIC unless revoked.
-- The default-privilege REVOKE must be global (no IN SCHEMA): the built-in
-- PUBLIC grant is not a per-schema default, so a per-schema REVOKE does nothing
ALTER DEFAULT PRIVILEGES FOR ROLE gym_owner REVOKE EXECUTE ON ROUTINES FROM PUBLIC;

-- Application sessions resolve unqualified names in api only
ALTER ROLE gym_checkin_svc SET search_path = api, pg_temp;
```

Notes:

- `ALTER DEFAULT PRIVILEGES ... ON FUNCTIONS` and `ON ROUTINES` both cover
  procedures; there is no way to give defaults to procedures only. Grant
  `EXECUTE` on each new routine explicitly in the migration that creates it;
  it documents intent and avoids exposing internal routines by accident.
- Default privileges apply only to objects created by the named role
  (`FOR ROLE`), which is why migrations must run as the owner. Always name a
  non-superuser owner there; never run the global revoke for a role that
  installs extensions for others.
- Side effects of the revoke: every routine `gym_owner` creates is executable
  only by roles granted `EXECUTE`. That includes functions the database calls
  *as the querying user*: those used in row-level security policies, column
  `DEFAULT` expressions, `CHECK` constraints and index expressions evaluated
  for that user's writes. Grant them to the application roles explicitly, or
  writes fail with `permission denied for function`. Functions of extensions
  that `gym_owner` creates later are also affected; install extensions as
  another role (or grant their functions).
- `GRANT ... ON ALL TABLES/ROUTINES IN SCHEMA` affects existing objects only.

## API Routines

Each routine in `api`:

1. Is `SECURITY DEFINER`, so it runs with the owner's rights and the caller
   needs no table privileges.
2. Pins `search_path` with `SET search_path = ..., pg_temp`; `pg_temp` last,
   so the caller's temporary objects cannot shadow the routine's tables or
   functions. Schema-qualify extension functions, or list the extension
   schema before `pg_temp`.
3. Has `EXECUTE` revoked from `PUBLIC` and granted to specific roles.
4. Returns explicit columns (`RETURNS TABLE (...)`), so a new table column is
   not exposed by accident.
5. Declares volatility correctly: anything that writes, or calls a volatile
   function such as `gen_salt()` or `random()`, stays `VOLATILE`.

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;    -- installs into public

CREATE TABLE data.members (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    card_number   text NOT NULL UNIQUE,
    full_name     text NOT NULL,
    pin_hash      text NOT NULL,
    joined_on     date NOT NULL DEFAULT current_date,
    active        boolean NOT NULL DEFAULT true
);
ALTER TABLE data.members OWNER TO gym_owner;

-- VOLATILE (the default) on purpose: gen_salt() must run once per call
CREATE FUNCTION private.hash_pin(in_pin text)
RETURNS text
LANGUAGE sql
SET search_path = pg_temp
AS $$
    SELECT public.crypt(in_pin, public.gen_salt('bf', 10));
$$;

CREATE FUNCTION api.register_member(in_card_number text, in_full_name text, in_pin text)
RETURNS bigint
LANGUAGE sql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    INSERT INTO data.members (card_number, full_name, pin_hash)
    VALUES (in_card_number, in_full_name, private.hash_pin(in_pin))
    RETURNING id;
$$;

CREATE FUNCTION api.check_in(in_card_number text, in_pin text)
RETURNS TABLE (member_id bigint, full_name text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    SELECT m.id, m.full_name
    FROM data.members m
    WHERE m.card_number = in_card_number
      AND m.active
      AND m.pin_hash = public.crypt(in_pin, m.pin_hash);
$$;

ALTER FUNCTION private.hash_pin(text) OWNER TO gym_owner;
ALTER FUNCTION api.register_member(text, text, text) OWNER TO gym_owner;
ALTER FUNCTION api.check_in(text, text) OWNER TO gym_owner;

REVOKE EXECUTE ON FUNCTION private.hash_pin(text),
                          api.register_member(text, text, text),
                          api.check_in(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.register_member(text, text, text),
                          api.check_in(text, text) TO gym_app_rw;
```

The `REVOKE` above is needed because these objects were created by the test
superuser and then handed to `gym_owner`; routines created by `gym_owner`
itself get no `PUBLIC` grant thanks to the default privileges.

## Views in the API

A view in `api` can expose a read model without a function. By default a
view accesses its tables with the **view owner's** privileges, so granting
`SELECT` on the view is enough. With `security_invoker = true` (15+) the
caller's privileges and row-level security policies apply instead; use that
when the underlying tables have RLS that must see the real caller.

```sql
CREATE VIEW api.active_members AS
SELECT id, card_number, full_name, joined_on
FROM data.members
WHERE active;

ALTER VIEW api.active_members OWNER TO gym_owner;
GRANT SELECT ON api.active_members TO gym_app_rw;
```

If a view filters rows for security reasons, also set
`security_barrier = true`; otherwise a caller-supplied function in `WHERE`
can be evaluated before the view's filter and see hidden rows.

## Checking the Rules

```sql
-- SECURITY DEFINER routines without a pinned search_path
SELECT p.oid::regprocedure AS routine
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND NOT EXISTS (SELECT 1 FROM unnest(p.proconfig) c WHERE c LIKE 'search_path=%');

-- Routines in api or private that PUBLIC can still execute
SELECT p.oid::regprocedure AS routine
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname IN ('api', 'private')
  AND has_function_privilege('public', p.oid, 'EXECUTE');

-- What an application role can actually do
SELECT has_schema_privilege('gym_checkin_svc', 'data', 'USAGE')            AS sees_data,
       has_function_privilege('gym_checkin_svc', 'api.check_in(text, text)', 'EXECUTE') AS can_check_in,
       has_table_privilege('gym_checkin_svc', 'data.members', 'SELECT')    AS reads_members;
```

## Versioning the API

For a breaking change, create `api_v2` next to `api`, implement the new
signatures there, and re-implement the old routines as thin wrappers that
call the new ones, so there is one code path. Grant `USAGE` on both schemas,
move services over one at a time (their `search_path` decides which version
they see), and drop the old schema once `pg_stat_user_functions` (with
`track_functions = pl` or `all`) shows no more calls.

Additive changes (a new routine, a new optional parameter with a default) do
not need a new version. Changing a function's return type or argument list
requires `DROP FUNCTION` and `CREATE FUNCTION`, which drops its grants too;
re-grant in the same migration.

## Migration Files

Keep each schema's objects together and separate run-once changes from
re-runnable definitions:

- Versioned migrations: schemas, roles, tables, data changes, in order.
- Re-runnable files (`CREATE OR REPLACE`): routines and views, applied after
  the versioned ones on every deploy.
- Each file sets the role first (`SET ROLE gym_owner;`) so ownership is
  consistent.

Locking and rollout rules for changes to live tables:
[schema-change-safety.md](schema-change-safety.md).

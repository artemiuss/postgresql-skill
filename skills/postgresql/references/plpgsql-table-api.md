# Table API in PL/pgSQL

The application does not touch tables. It calls routines in an `api` schema;
those routines run as the owner of the tables, enforce the rules, and return
only the columns the caller is meant to see. This file shows how to build
such routines. The schema layout and privileges in general are in
[schema-architecture.md](schema-architecture.md); naming and PL/pgSQL style
in [schema-naming.md](schema-naming.md) and
[coding-standards-trivadis.md](coding-standards-trivadis.md); copy-ready
templates in [quick-reference.md](quick-reference.md).

## Why and When

What the API layer buys:

- **One privilege to manage:** the application role gets `EXECUTE` on `api`
  routines and nothing on tables, so a compromised or buggy client cannot run
  arbitrary `DELETE`s or read columns it should not.
- **Stable contract:** tables can be split, renamed or denormalized while the
  routine signatures stay the same.
- **Rules next to the data:** state transitions, validation and multi-row
  changes run in one round trip and one transaction.

What it costs: more code to version and test, and ORMs that expect tables
need adapters. For internal reporting, a read-only role on views is often
simpler.

## Layout

| Schema | Holds | Application role gets |
|---|---|---|
| `data` | Tables, indexes, sequences | Nothing |
| `private` | Trigger functions, helpers, validation | Nothing |
| `api` | Routines the application calls | `USAGE` on the schema, `EXECUTE` on chosen routines |

```sql
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;
CREATE EXTENSION IF NOT EXISTS pgcrypto;          -- installs into public

CREATE ROLE clinic_owner NOLOGIN;   -- owns tables and routines; not a superuser
CREATE ROLE clinic_app   NOLOGIN;   -- the application's login role is granted this
GRANT USAGE, CREATE ON SCHEMA data, private, api TO clinic_owner;
GRANT USAGE ON SCHEMA api TO clinic_app;

-- Functions are executable by PUBLIC by default. Stop that for routines that
-- clinic_owner creates from now on; grant EXECUTE per routine instead
ALTER DEFAULT PRIVILEGES FOR ROLE clinic_owner REVOKE EXECUTE ON ROUTINES FROM PUBLIC;
```

How `ALTER DEFAULT PRIVILEGES` scopes:

- It applies to objects created later **by one role** (the one named in
  `FOR ROLE`, or the current role without it), **in the current database**,
  **in every schema**. Always name `FOR ROLE` with the non-superuser owner
  of the API routines, and do not install extensions as that role: extension
  functions it creates (pgcrypto's `digest`, pg_trgm's `similarity`, the
  operators of pgvector or citext) would lose PUBLIC's `EXECUTE`, and other
  roles get `permission denied`.
- Do not add `IN SCHEMA api` to the `REVOKE`: per-schema defaults can only add
  to the global ones, so a per-schema `REVOKE` of PUBLIC's `EXECUTE` does
  nothing.
- Functions of that owner that other roles evaluate need an explicit
  `GRANT EXECUTE`: those used in RLS policies, column `DEFAULT`s, `CHECK`
  constraints, generated columns and views queried by other roles.
- Routines that already exist need
  `REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA api FROM PUBLIC`.
- psql's `\ddp` lists the default privileges in effect.

The blocks below run as `clinic_owner`, as a migration would, and switch to
`clinic_app` to call the API.

The tables used below:

```sql
SET ROLE clinic_owner;
CREATE TABLE data.clinicians (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    full_name text NOT NULL,
    specialty text NOT NULL
);

CREATE TABLE data.patients (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email          text NOT NULL,
    full_name      text NOT NULL,
    birth_date     date,
    phone          text,
    pin_hash       text,                          -- never returned by the API
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    archived_at    timestamptz
);
CREATE UNIQUE INDEX patients_email_key ON data.patients (lower(email));

CREATE TABLE data.appointments (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id   bigint NOT NULL REFERENCES data.patients (id),
    clinician_id bigint NOT NULL REFERENCES data.clinicians (id),
    starts_at    timestamptz NOT NULL,
    status       text NOT NULL DEFAULT 'booked',
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX appointments_patient_id_idx   ON data.appointments (patient_id);
CREATE INDEX appointments_clinician_id_idx ON data.appointments (clinician_id, starts_at);

INSERT INTO data.clinicians (full_name, specialty)
VALUES ('Dr. Ines Moreau', 'dermatology'), ('Dr. Tomas Berg', 'general practice');
```

## Shape of an API Routine

Every `api` routine carries the same header. Each line has a reason:

```sql
SET ROLE clinic_owner;
CREATE FUNCTION api.get_patient(in_patient_id bigint)
RETURNS TABLE (id bigint, email text, full_name text, birth_date date, phone text)
LANGUAGE sql
STABLE                                       -- reads only
SECURITY DEFINER                             -- runs as the table owner
SET search_path = data, private, pg_temp     -- callers cannot shadow names
AS $$
    SELECT p.id, p.email, p.full_name, p.birth_date, p.phone
    FROM data.patients p
    WHERE p.id = in_patient_id
      AND p.archived_at IS NULL;
$$;

COMMENT ON FUNCTION api.get_patient(bigint) IS 'Active patient by id, without credentials';
REVOKE EXECUTE ON FUNCTION api.get_patient(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.get_patient(bigint) TO clinic_app;
```

| Clause | Why |
|---|---|
| `RETURNS TABLE (...)` with listed columns | A column added to the table later is not exposed by accident. Avoid `RETURNS data.patients` and `RETURNS SETOF data.patients` |
| `SECURITY DEFINER` | The caller has no table privileges; the routine uses its owner's. Own `api` routines by a `NOLOGIN` role |
| `SET search_path = ..., pg_temp` | Without it the routine resolves unqualified names through the caller's `search_path`, which the caller controls. `pg_temp` last, or a temporary object could shadow a table or function |
| Volatility | Says what the planner may assume; see [Attributes](#attributes) |
| `REVOKE ... FROM PUBLIC` | Functions and procedures are executable by everyone unless revoked |
| Qualified names in the body | Belt and braces next to the pinned `search_path` |

If a routine uses an extension (pgcrypto, PostGIS, pgvector), put the
extension's schema, usually `public`, before `pg_temp` in `search_path`, or
qualify the calls (`public.crypt(...)`), and make sure untrusted roles cannot
create objects in that schema.

## Functions or Procedures

| Use | When |
|---|---|
| Function | The caller needs a value or rows back, or wants to use the result inside SQL (`SELECT ... FROM api.f()`) |
| Procedure | A command: it changes data and returns at most a few values through `INOUT`/`OUT` parameters (`OUT` since 14) |
| Procedure with `COMMIT` inside | Batch jobs that commit in chunks. Only when invoked by `CALL` outside an explicit transaction block, and only if the procedure has neither `SECURITY DEFINER` nor a `SET` clause, otherwise `invalid transaction termination`. So `api` procedures never commit; the caller's transaction does |

Functions can modify data too (then mark them `VOLATILE`, the default). This
skill uses functions for reads and procedures for writes, but the rule is a
convention.

`LANGUAGE sql` suits single statements. A simple SQL function can be inlined
into the calling query, which lets the planner optimize across it, but not
when it is `SECURITY DEFINER` or has a `SET` clause, which all `api` routines
have. `LANGUAGE plpgsql` is needed for control flow, variables and exception
handling, and caches its statement plans per session.

## Parameters

- **Prefix parameters with `in_`, `out_`, `io_`.** A parameter named like a
  column is ambiguous: PL/pgSQL raises `column reference ... is ambiguous`
  (with the default `plpgsql.variable_conflict = error`); a SQL function
  silently uses the column.
- **Defaults for optional arguments**, and named notation at the call site
  (`in_limit => 20`). `=>` is the standard; `:=` is still accepted.
- **`DEFAULT NULL` as "not given" cannot also mean "set to NULL".** A
  `coalesce(in_phone, phone)` update cannot clear the phone. Use a separate
  routine or an explicit flag when clearing must be possible.
- **Overloads** must differ in input argument types. `DROP`, `GRANT` and
  `COMMENT` then need the argument list.

```sql
SET ROLE clinic_owner;
CREATE PROCEDURE api.register_patient(
    in_email      text,
    in_full_name  text,
    in_birth_date date DEFAULT NULL,
    in_pin        text DEFAULT NULL,
    INOUT io_patient_id bigint DEFAULT NULL
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, public, pg_temp
AS $$
BEGIN
    INSERT INTO data.patients (email, full_name, birth_date, pin_hash)
    VALUES (lower(trim(in_email)), trim(in_full_name), in_birth_date,
            CASE WHEN in_pin IS NOT NULL THEN crypt(in_pin, gen_salt('bf', 10)) END)
    RETURNING id INTO io_patient_id;
END;
$$;

REVOKE EXECUTE ON PROCEDURE api.register_patient(text, text, date, text, bigint) FROM PUBLIC;
GRANT EXECUTE ON PROCEDURE api.register_patient(text, text, date, text, bigint) TO clinic_app;

SET ROLE clinic_app;
CALL api.register_patient(in_email => 'Lea.Hansen@example.net', in_full_name => 'Lea Hansen',
                          in_birth_date => '1988-04-12', in_pin => '4711');
CALL api.register_patient('omar@example.net', 'Omar Haddad');
SELECT * FROM api.get_patient(1);      -- no pin_hash in the result
```

`CALL` returns the `INOUT` values as a result row, so the application reads
the new id like a query result.

## Reads: Lists and Search

Keyset pagination with an opaque "after" key; an `ORDER BY` on a unique
column so pages never overlap:

```sql
SET ROLE clinic_owner;
CREATE FUNCTION api.find_patients(
    in_name_part text   DEFAULT NULL,
    in_after_id  bigint DEFAULT 0,
    in_limit     integer DEFAULT 50
)
RETURNS TABLE (id bigint, full_name text, email text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    SELECT p.id, p.full_name, p.email
    FROM data.patients p
    WHERE p.archived_at IS NULL
      AND p.id > in_after_id
      AND (in_name_part IS NULL OR p.full_name ILIKE '%' || in_name_part || '%')
    ORDER BY p.id
    LIMIT least(in_limit, 500);
$$;

REVOKE EXECUTE ON FUNCTION api.find_patients(text, bigint, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.find_patients(text, bigint, integer) TO clinic_app;

SET ROLE clinic_app;
SELECT * FROM api.find_patients(in_name_part => 'han');
```

Cap `in_limit` inside the routine: a client asking for a million rows is a
denial of service. `ILIKE '%...%'` needs a trigram index on large tables (see
[full-text-search.md](full-text-search.md)).

## Writes and Errors

Rules for write routines:

- **Check that the target row exists.** An `UPDATE` or `DELETE` matching no
  row succeeds silently; test `FOUND` (or `GET DIAGNOSTICS ... ROW_COUNT`)
  and raise.
- **Lock before deciding.** Read the row `FOR UPDATE` when the decision
  depends on its current state, so it cannot change before your `UPDATE`.
- **Lock several rows in a fixed order** (by primary key) so two concurrent
  calls cannot deadlock.
- **Raise with a SQLSTATE the application can branch on**: a standard code
  where its meaning fits exactly (`22023` invalid parameter value, `23514`
  check violation), and codes from your own class (here `U2`) for "not found"
  and business rules. Never reuse `P0001`-`P0004`: a bare `RAISE EXCEPTION`,
  `INTO STRICT` and `ASSERT` produce them, so callers could not tell your
  error from those ([coding-standards-trivadis.md](coding-standards-trivadis.md#error-handling)).
  Add `HINT` and `DETAIL` for humans.
- **Do not swallow errors.** A `WHEN OTHERS` handler that re-raises must keep
  the SQLSTATE (`RAISE;` does), or callers lose the ability to retry
  serialization failures (`40001`) and deadlocks (`40P01`). Every
  `EXCEPTION` block also starts a subtransaction, which costs time and
  transaction IDs; use one only where you handle something.

```sql
SET ROLE clinic_owner;
CREATE PROCEDURE api.update_patient_contact(
    in_patient_id bigint,
    in_phone      text DEFAULT NULL,
    in_full_name  text DEFAULT NULL
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
BEGIN
    IF in_phone IS NOT NULL AND in_phone !~ '^\+?[0-9 ]{6,20}$' THEN
        RAISE EXCEPTION 'Invalid phone number: %', in_phone
            USING ERRCODE = '22023', HINT = 'Digits and spaces, optional leading +';
    END IF;

    UPDATE data.patients
    SET phone      = coalesce(in_phone, phone),
        full_name  = coalesce(trim(in_full_name), full_name)
    WHERE id = in_patient_id
      AND archived_at IS NULL;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Patient % not found', in_patient_id USING ERRCODE = 'U2001';
    END IF;
END;
$$;

-- Swap the slots of two appointments: both rows locked in id order
CREATE PROCEDURE api.swap_appointment_slots(in_first_id bigint, in_second_id bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
DECLARE
    l_locked integer;
BEGIN
    PERFORM 1 FROM data.appointments
    WHERE id IN (in_first_id, in_second_id)
    ORDER BY id
    FOR UPDATE;
    GET DIAGNOSTICS l_locked = ROW_COUNT;

    IF l_locked <> 2 THEN
        RAISE EXCEPTION 'Both appointments must exist' USING ERRCODE = 'U2002';
    END IF;

    UPDATE data.appointments a
    SET starts_at = o.starts_at
    FROM data.appointments o
    WHERE (a.id, o.id) IN ((in_first_id, in_second_id), (in_second_id, in_first_id));
END;
$$;

REVOKE EXECUTE ON PROCEDURE api.update_patient_contact(bigint, text, text),
                            api.swap_appointment_slots(bigint, bigint) FROM PUBLIC;
GRANT EXECUTE ON PROCEDURE api.update_patient_contact(bigint, text, text),
                           api.swap_appointment_slots(bigint, bigint) TO clinic_app;

SET ROLE clinic_app;
CALL api.update_patient_contact(1, in_phone => '+47 912 34 567');
```

The `UPDATE ... FROM` in the swap reads `o.starts_at` from the snapshot taken
at the start of the statement, so both rows get the other's old value.

## Triggers

Trigger functions live in `private`; the triggers themselves belong to the
tables in `data`. Name them `{table}_{timing}{event}_trg` (`b`/`a` for
before/after, `i`/`u`/`d` for the events).

- **`BEFORE` row triggers** change `NEW` (defaults, normalization,
  timestamps) or reject the row. Return `NEW` to continue, `NULL` to skip
  the row silently.
- **`AFTER` triggers** see the final row; use them for audit rows and
  derived tables. Their return value is ignored.
- **`UPDATE OF column`** fires only when the column is in the `SET` list, even
  if the value does not change; compare `OLD` and `NEW` inside.
- Triggers fire in alphabetical order of their names per timing and event.

```sql
SET ROLE clinic_owner;
CREATE FUNCTION private.touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER patients_bu_trg
    BEFORE UPDATE ON data.patients
    FOR EACH ROW EXECUTE FUNCTION private.touch_updated_at();

-- Allowed status changes, as data the trigger reads
CREATE FUNCTION private.check_appointment_status()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    co_next CONSTANT jsonb := '{
        "booked":     ["checked_in", "cancelled", "no_show"],
        "checked_in": ["completed"],
        "completed":  [],
        "cancelled":  [],
        "no_show":    []
    }';
BEGIN
    NEW.updated_at := now();
    IF NEW.status IS DISTINCT FROM OLD.status
       -- coalesce: an unknown old status makes the test NULL, IF treats NULL
       -- as false, and the change would get through
       AND NOT coalesce((co_next -> OLD.status) ? NEW.status, false) THEN
        RAISE EXCEPTION 'Appointment %: % -> % is not allowed', OLD.id, OLD.status, NEW.status
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER appointments_bu_trg
    BEFORE UPDATE ON data.appointments
    FOR EACH ROW EXECUTE FUNCTION private.check_appointment_status();
```

Audit triggers that write to a protected schema are `SECURITY DEFINER`; inside
them `current_user` is the trigger function's owner, so record
`session_user` or the request context instead. Full patterns:
[audit-logging.md](audit-logging.md).

## Attributes

| Attribute | Meaning | Use for |
|---|---|---|
| `IMMUTABLE` | Same arguments, same result, forever; no table access | Pure calculations; required for index expressions and generated columns. A wrong label gives wrong results from indexes |
| `STABLE` | Same result within one statement; may read tables | Lookups and reads, including all read-only `api` functions |
| `VOLATILE` (default) | Anything | Writes, `random()`, `clock_timestamp()`, `nextval()` |
| `PARALLEL SAFE` / `RESTRICTED` / `UNSAFE` (default) | Whether parallel workers may run it | Mark pure and read-only functions `SAFE`; anything writing or using temporary tables stays `UNSAFE` |
| `STRICT` (`RETURNS NULL ON NULL INPUT`) | Not called if any argument is `NULL`; the result is `NULL` | Pure functions where `NULL` in means `NULL` out |
| `COST n` | Execution cost in units of `cpu_operator_cost` (default 100 for PL/pgSQL and SQL) | Raise for expensive functions so the planner evaluates them last |
| `LEAKPROOF` | No side effects and no information about arguments except via the result (not even errors). Superuser only | Rarely; it lets the planner run the function before RLS filters, so a wrong label leaks rows |

```sql
SET ROLE clinic_owner;
CREATE FUNCTION private.age_on(in_birth_date date, in_day date)
RETURNS integer
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
STRICT
AS $$
    SELECT extract(year FROM age(in_day, in_birth_date))::integer;
$$;

SELECT full_name, private.age_on(birth_date, date '2025-06-01') AS age
FROM data.patients
WHERE birth_date IS NOT NULL;
```

## A Complete Command

Booking with validation, a conflict check under a lock, and a typed result:

```sql
SET ROLE clinic_owner;
CREATE FUNCTION api.book_appointment(
    in_patient_id   bigint,
    in_clinician_id bigint,
    in_starts_at    timestamptz
)
RETURNS TABLE (appointment_id bigint, starts_at timestamptz, clinician text)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
DECLARE
    co_slot CONSTANT interval := interval '30 minutes';
    l_clinician text;
BEGIN
    IF in_starts_at <= now() THEN
        RAISE EXCEPTION 'Appointment must be in the future' USING ERRCODE = '22023';
    END IF;

    -- Lock the clinician row: concurrent bookings for the same clinician
    -- queue here, so the overlap check below cannot race
    SELECT c.full_name INTO l_clinician
    FROM data.clinicians c WHERE c.id = in_clinician_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Clinician % not found', in_clinician_id USING ERRCODE = 'U2003';
    END IF;

    IF EXISTS (SELECT 1 FROM data.appointments a
               WHERE a.clinician_id = in_clinician_id
                 AND a.status IN ('booked', 'checked_in')
                 AND a.starts_at > in_starts_at - co_slot
                 AND a.starts_at < in_starts_at + co_slot) THEN
        RAISE EXCEPTION 'Slot taken' USING ERRCODE = 'U2004',
              DETAIL = format('clinician %s at %s', in_clinician_id, in_starts_at);
    END IF;

    RETURN QUERY
    INSERT INTO data.appointments AS a (patient_id, clinician_id, starts_at)
    VALUES (in_patient_id, in_clinician_id, in_starts_at)
    RETURNING a.id, a.starts_at, l_clinician;
END;
$$;

REVOKE EXECUTE ON FUNCTION api.book_appointment(bigint, bigint, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.book_appointment(bigint, bigint, timestamptz) TO clinic_app;

SET ROLE clinic_app;
SELECT * FROM api.book_appointment(1, 2, date_trunc('hour', now()) + interval '2 days');
SELECT * FROM api.book_appointment(2, 2, date_trunc('hour', now()) + interval '2 days 1 hour');
CALL api.swap_appointment_slots(1, 2);

RESET ROLE;                 -- staff tooling, not the application
SET ROLE clinic_owner;
UPDATE data.appointments SET status = 'checked_in' WHERE id = 1;
```

A database-enforced alternative to the overlap check is an exclusion
constraint on a `tstzrange` (needs `btree_gist` for the clinician column);
see [indexes-constraints.md](indexes-constraints.md).

An illegal transition is rejected by the trigger:

```sql
SET ROLE clinic_owner;
UPDATE data.appointments SET status = 'booked' WHERE id = 1;
```

## Returning Before and After Values (18+)

`RETURNING` can name `old` and `new` from 18, so a routine reports what it
changed without a separate read:

```sql
SET ROLE clinic_owner;
CREATE FUNCTION api.reschedule_appointment(in_appointment_id bigint, in_starts_at timestamptz)
RETURNS TABLE (appointment_id bigint, was_at timestamptz, now_at timestamptz)
LANGUAGE sql
VOLATILE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
    UPDATE data.appointments
    SET starts_at = in_starts_at
    WHERE id = in_appointment_id AND status = 'booked'
    RETURNING id, old.starts_at, new.starts_at;
$$;

REVOKE EXECUTE ON FUNCTION api.reschedule_appointment(bigint, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.reschedule_appointment(bigint, timestamptz) TO clinic_app;

SET ROLE clinic_app;
SELECT * FROM api.reschedule_appointment(2, date_trunc('hour', now()) + interval '3 days');
```

Before 18, read the old value in the same statement with a CTE that selects
the row `FOR UPDATE`, or return only the new values.

## Checklist

- Every `api` routine: explicit `RETURNS TABLE` columns, `SECURITY DEFINER`,
  `SET search_path` ending in `pg_temp`, `EXECUTE` revoked from `PUBLIC` and
  granted to the application role.
- Owner is a `NOLOGIN` role that owns the tables; with RLS, the tables have
  `FORCE ROW LEVEL SECURITY` ([row-level-security.md](row-level-security.md)).
- Write routines check `FOUND`, lock before deciding, lock in key order, and
  raise with meaningful SQLSTATEs.
- No `COMMIT` in `api` procedures.
- Volatility and parallel labels are accurate, not optimistic.
- The application role's `search_path` can be set to `api` so calls need no
  schema prefix: `ALTER ROLE clinic_app SET search_path = api, pg_temp`.

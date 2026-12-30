# Oracle to PostgreSQL: Porting Notes

For converting Oracle schemas, SQL and PL/SQL to PostgreSQL. The hard part is
not syntax that fails to compile: the parser finds that for you. The hard part
is code that compiles and quietly returns something else. This file is ordered
by that risk: silent differences first, then loud ones, then constructs with no
counterpart, then the mechanical mappings.

Related: [coding-standards-trivadis.md](coding-standards-trivadis.md) for
PL/pgSQL style, [plpgsql-table-api.md](plpgsql-table-api.md) for the
`api`/`private`/`data` layout that replaces packages,
[data-types.md](data-types.md) for type choices.

## Porting Rules

1. **Rewrite row-by-row code as set-based SQL.** Cursor loops with `FORALL`
   become one `UPDATE ... FROM` or `INSERT ... SELECT`.
2. **Lowercase every identifier and never quote it.** Tools that keep Oracle's
   uppercase names produce `"PARCELS"`, which must then be quoted forever.
3. **Decide `''` versus `NULL` per column** before loading data: Oracle stores
   an empty string as `NULL`, PostgreSQL keeps them apart.
4. **Audit every `SELECT ... INTO`** (add `STRICT` where Oracle relied on
   `NO_DATA_FOUND`/`TOO_MANY_ROWS`) and every string concatenation with a
   nullable operand.
5. **Wrap multi-statement units in `BEGIN ... COMMIT`.** Clients autocommit
   each statement, and an error aborts the whole transaction, not just the
   failing statement.
6. **Test with real data on the target version.** Run the converted code next
   to the Oracle original and compare results, not just "no errors".

## Same Code, Different Result

None of these raise an error. Each needs a decision during conversion.

| Construct | Oracle | PostgreSQL | Fix |
|---|---|---|---|
| Empty string | `''` is `NULL` | `''` is a value; `'' IS NULL` is false | Pick one representation; a `CHECK (col <> '')` stops new empty strings |
| `a \|\| b` with `b` NULL | Returns `a` | Returns `NULL` | `concat(a, b)` or `coalesce(b, '')` |
| `SELECT ... INTO v` | No row: `NO_DATA_FOUND`; several: `TOO_MANY_ROWS` | No row: `v` is NULL and `FOUND` is false; several: the first row is taken | `SELECT ... INTO STRICT v` raises both exceptions |
| `DECODE(x, NULL, ...)` | Matches a NULL `x` | `CASE x WHEN NULL` never matches | Separate `WHEN x IS NULL` branch |
| `REGEXP_REPLACE(s, p, r)` | Replaces every match | Replaces the first match | Pass the `'g'` flag |
| `SUBSTR(s, 0, n)` | Start 0 counts as 1: `n` chars | Position 0 is before the string: `n - 1` chars | Start at 1 |
| `SUBSTR(s, -k, n)` | Counts from the end | Negative start is before the string: often `''` | `right(s, k)` or `substr(s, length(s) - k + 1, n)` |
| `ADD_MONTHS(d, 1)` on the last day of a month | Stays on the last day (Feb 29 → Mar 31) | `d + interval '1 month'` keeps the day number (Feb 29 → Mar 29) | Compute month ends explicitly where it matters |
| `SYSDATE`, `SYSTIMESTAMP` | Wall clock at each call | `now()`/`CURRENT_TIMESTAMP` stay fixed for the whole transaction | `clock_timestamp()` when you need the clock |
| `DATE` column compared with a date literal | `DATE` carries a time part | Ported to `timestamp(0)`, `= '2025-03-01'` matches only midnight | Half-open range `>= day AND < day + 1` |
| Unquoted identifiers | Folded to upper case | Folded to lower case | Never quote; quoted `"Parcels"` is a different name |
| Error inside a transaction | Only the failing statement is undone | Transaction is aborted; every later statement fails until `ROLLBACK` | `SAVEPOINT`, or an `EXCEPTION` block (it runs as a subtransaction) |
| Statement outside `BEGIN` | Part of an open transaction until `COMMIT` | Committed at once (autocommit) | Explicit `BEGIN`; psql `\set AUTOCOMMIT off` mimics Oracle |
| DDL | Commits implicitly | Transactional, can be rolled back | Use it: run migrations in one transaction |

The examples below use a parcel-delivery schema.

```sql
CREATE TABLE data.depots (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name      text NOT NULL,
    parent_id bigint REFERENCES data.depots (id)
);
CREATE INDEX depots_parent_id_idx ON data.depots (parent_id);

CREATE TABLE data.parcels (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tracking_no  text NOT NULL UNIQUE,
    depot_id     bigint NOT NULL REFERENCES data.depots (id),
    recipient    text NOT NULL,
    note         text,
    weight_kg    numeric(8,3) NOT NULL,
    state        text NOT NULL DEFAULT 'registered',
    received_at  timestamp(0) NOT NULL,      -- was Oracle DATE
    delivered_at timestamptz
);
CREATE INDEX parcels_depot_id_idx ON data.parcels (depot_id);

INSERT INTO data.depots (name, parent_id) VALUES ('Hub North', NULL);
INSERT INTO data.depots (name, parent_id) VALUES ('Leeds', 1), ('York', 1);
INSERT INTO data.parcels (tracking_no, depot_id, recipient, note, weight_kg, received_at)
VALUES ('TRK-001', 2, 'M. Okafor', NULL, 1.250, '2025-03-01 08:15'),
       ('TRK-002', 2, 'J. Lind',   '',   0.400, '2025-03-01 17:40'),
       ('TRK-003', 3, 'A. Rossi',  'fragile', 12.000, '2025-03-02 09:05');

-- '' and NULL are different values: one row each
SELECT tracking_no, note IS NULL AS is_null, note = '' AS is_empty
FROM data.parcels WHERE tracking_no IN ('TRK-001', 'TRK-002');

-- NULL swallows || but not concat()
SELECT tracking_no, 'Note: ' || note AS piped, concat('Note: ', note) AS concatenated
FROM data.parcels;

-- A day's parcels: half-open range, not equality with a date
SELECT tracking_no FROM data.parcels
WHERE received_at >= date '2025-03-01'
  AND received_at <  date '2025-03-01' + 1;

-- String and date edge cases
SELECT substr('ABCDEF', 0, 3)               AS from_zero,   -- 'AB', Oracle 'ABC'
       right('ABCDEF', 2)                   AS last_two,    -- Oracle SUBSTR(s, -2)
       regexp_replace('a-b-c', '-', '+')      AS first_only,
       regexp_replace('a-b-c', '-', '+', 'g') AS every_match,
       date '2024-02-29' + interval '1 month' AS plus_month; -- 2024-03-29
```

## Errors You Will See

These fail at once, which makes them cheap. The usual fix:

| Oracle habit | PostgreSQL error | Fix |
|---|---|---|
| `SELECT ... FROM dual` | `relation "dual" does not exist` | Drop `FROM dual` (or create a one-row view while porting) |
| `WHERE a.id = b.id(+)` | Syntax error | `LEFT JOIN ... ON` |
| `CONNECT BY PRIOR` | Syntax error | `WITH RECURSIVE` |
| `seq.NEXTVAL` | `missing FROM-clause entry` | `nextval('seq')`, or an identity column |
| Comparing a `text` value with a number | `operator does not exist: text = integer` | Cast explicitly; an untyped literal (`'42'`) is still converted |
| `MERGE ... UPDATE SET t.col = ...` | `column "t" of relation ... does not exist` | Unqualified target: `SET col = ...` |
| `TRUNC(some_date)` | `function trunc(timestamp without time zone) does not exist` | `date_trunc('day', ts)` or `ts::date` |
| `NVL`, `NVL2`, `DECODE` | `function ... does not exist` | `coalesce`, `CASE` (or the orafce extension during the transition) |
| `RAISE_APPLICATION_ERROR` | Syntax error in PL/pgSQL | `RAISE EXCEPTION ... USING ERRCODE` |
| `/` line after a block | Syntax error | Remove it; `$$ ... $$;` ends the definition |

The implicit-conversion case in practice: a parameter typed `text` meets a
`bigint` column.

```sql
SELECT id FROM data.parcels WHERE id = '2';          -- untyped literal: works
SELECT id FROM data.parcels WHERE id = '2'::bigint;  -- explicit: works
SELECT id FROM data.parcels WHERE id = '2'::text;    -- text = bigint: fails
```

## No Direct Counterpart

| Oracle | Closest PostgreSQL approach |
|---|---|
| `PRAGMA AUTONOMOUS_TRANSACTION` | A second connection: the `dblink` extension or `pg_background` (third-party). For audit rows that must survive a rollback, also consider logging outside the database |
| Package state (`g_` variables in a package body) | Transaction-scoped custom settings (`set_config(..., true)`), a temporary table, or state kept in the application |
| Package as a unit of grants and hiding | A schema per area: callable routines in `api`, helpers in `private`, `EXECUTE` granted per routine |
| `MONTHS_BETWEEN` (fractional) | Whole months from `age()`: `extract(year from age(a, b)) * 12 + extract(month from age(a, b))` |
| `BULK COLLECT` / `FORALL` | Set-based SQL; where a loop is unavoidable, `array_agg` into an array and `= ANY(array)` |
| `SELECT ... FOR UPDATE WAIT n` | `SET LOCAL lock_timeout = 'ns'` before `FOR UPDATE` |
| Synonyms | `search_path`, or a view in the caller's schema |
| `ROWID` | `ctid` exists but changes on every update and on `VACUUM FULL`; use the primary key |
| Hints (`/*+ INDEX */`) | None in core; fix statistics, indexes or the query (the `pg_hint_plan` extension exists) |

Package state, scoped to one transaction so a pooled connection does not carry
it to the next client (see [connection-pooling.md](connection-pooling.md)):

```sql
CREATE FUNCTION private.current_depot_id()
RETURNS bigint
LANGUAGE sql
STABLE
AS $$
    SELECT nullif(current_setting('parcels.depot_id', true), '')::bigint;
$$;

BEGIN;
SELECT set_config('parcels.depot_id', '2', true);   -- true: until transaction end
SELECT count(*) FROM data.parcels WHERE depot_id = private.current_depot_id();
COMMIT;
```

## Type Mapping

**Numbers**

| Oracle | PostgreSQL | Watch out |
|---|---|---|
| `NUMBER(p)`, p ≤ 9 | `integer` | Exact range check before narrowing |
| `NUMBER(p)`, 10 ≤ p ≤ 18 | `bigint` | |
| `NUMBER(p)`, p > 18; `NUMBER` without precision | `numeric(p)` / `numeric` | Slower than integers; use only when the range needs it |
| `NUMBER(p,s)` | `numeric(p,s)` | Same semantics |
| `INTEGER`, `INT` | `bigint` or `numeric(38)` | In Oracle this is `NUMBER(38)`, not a 32-bit integer |
| `FLOAT`, `FLOAT(b)` | `numeric` or `double precision` | Oracle `FLOAT` is a decimal `NUMBER` subtype; `double precision` is binary IEEE 754 and inexact |
| `BINARY_FLOAT` / `BINARY_DOUBLE` | `real` / `double precision` | |

**Text**

| Oracle | PostgreSQL | Watch out |
|---|---|---|
| `VARCHAR2(n)`, `NVARCHAR2(n)` | `text` (`varchar(n)` only if the limit is a rule) | No speed difference; national types need a UTF8 database, which is chosen per database |
| `CHAR(n)` | `text` | `char(n)` pads with spaces |
| `CLOB`, `LONG` | `text` | 1 GB per value |

**Date and time**

| Oracle | PostgreSQL | Watch out |
|---|---|---|
| `DATE` | `timestamp(0)` | It has a time part. Use `date` only if every value is midnight. If the values are instants in a known zone, `timestamptz` (the project default) is better, but then the conversion must state that zone |
| `TIMESTAMP(n)` | `timestamp(n)` | At most 6 fractional digits (Oracle allows 9) |
| `TIMESTAMP WITH TIME ZONE` | `timestamptz` | Stores the instant, not the original zone: keep the zone name in its own column if you need it |
| `TIMESTAMP WITH LOCAL TIME ZONE` | `timestamptz` | Same behaviour: shown in the session zone |
| `INTERVAL YEAR TO MONTH`, `INTERVAL DAY TO SECOND` | `interval` | One type covers both |

**Binary and other**

| Oracle | PostgreSQL | Watch out |
|---|---|---|
| `BLOB`, `RAW(n)`, `LONG RAW` | `bytea` | 1 GB per value; larger objects need the large-object API |
| `BOOLEAN` (SQL, 23ai+), `NUMBER(1)` / `CHAR(1)` flags | `boolean` | Convert `1/0` and `'Y'/'N'` during the load |
| `JSON` | `jsonb` | See [jsonb-patterns.md](jsonb-patterns.md) |
| `XMLType` | `xml` | |
| `SYS_REFCURSOR` | `refcursor` | A `RETURNS TABLE` function is usually simpler for callers |

## Converting PL/SQL

| PL/SQL | PL/pgSQL |
|---|---|
| `CREATE PROCEDURE p (a IN NUMBER) AS ... END; /` | `CREATE PROCEDURE p (in_a numeric) LANGUAGE plpgsql AS $$ ... $$;` |
| `IN` / `OUT` / `IN OUT` parameter | default mode / `OUT` / `INOUT`; procedures accept `OUT` since 14 |
| Function `RETURN type` | `RETURNS type`; `RETURNS TABLE (...)` for row sets |
| Declarations between `AS` and `BEGIN` | A `DECLARE` section |
| `%TYPE`, `%ROWTYPE` | Same |
| `DBMS_OUTPUT.PUT_LINE(x)` | `RAISE NOTICE '%', x;` |
| `RAISE_APPLICATION_ERROR(-20001, msg)` | `RAISE EXCEPTION '%', msg USING ERRCODE = 'U5001';` |
| `SQL%ROWCOUNT` | `GET DIAGNOSTICS l_count = ROW_COUNT;` |
| `SQL%NOTFOUND` after a query | `NOT FOUND` |
| `EXECUTE IMMEDIATE s USING x` | `EXECUTE s USING x;` build identifiers with `format('%I', name)` |
| `COMMIT` inside a procedure | Allowed (11+) when the procedure is invoked by `CALL` outside an explicit transaction block; not in functions, `SECURITY DEFINER` procedures or procedures with a `SET` clause |

PL/SQL source of a typical routine:

```plsql
CREATE OR REPLACE PROCEDURE mark_delivered (p_tracking IN VARCHAR2) AS
BEGIN
    UPDATE parcels SET state = 'DELIVERED', delivered_at = SYSTIMESTAMP
    WHERE tracking_no = p_tracking;
    IF SQL%ROWCOUNT = 0 THEN
        RAISE_APPLICATION_ERROR(-20010, 'Unknown parcel ' || p_tracking);
    END IF;
END;
/
```

The PostgreSQL version, in the `api` schema with a pinned `search_path`:

```sql
CREATE PROCEDURE api.mark_delivered(in_tracking_no text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
DECLARE
    l_rows bigint;
BEGIN
    UPDATE data.parcels
    SET state = 'delivered', delivered_at = clock_timestamp()
    WHERE tracking_no = in_tracking_no;

    GET DIAGNOSTICS l_rows = ROW_COUNT;
    IF l_rows = 0 THEN
        RAISE EXCEPTION 'Unknown parcel %', in_tracking_no
            USING ERRCODE = 'U5010', HINT = 'Check the tracking number';
    END IF;
END;
$$;

REVOKE EXECUTE ON PROCEDURE api.mark_delivered(text) FROM PUBLIC;

CALL api.mark_delivered('TRK-001');
```

A missing parcel surfaces as SQLSTATE `U5010`:

```sql
CALL api.mark_delivered('TRK-999');
```

### Lookups and Loops

`SELECT ... INTO STRICT` restores Oracle's exceptions. Explicit cursors still
work, but a `FOR` loop over a query opens, fetches and closes for you, and
most loops should not exist at all:

```sql
CREATE FUNCTION api.parcel_weight(in_tracking_no text)
RETURNS numeric
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
DECLARE
    l_weight data.parcels.weight_kg%TYPE;
BEGIN
    SELECT weight_kg INTO STRICT l_weight
    FROM data.parcels WHERE tracking_no = in_tracking_no;
    RETURN l_weight;
EXCEPTION
    WHEN no_data_found THEN
        RETURN NULL;
END;
$$;

REVOKE EXECUTE ON FUNCTION api.parcel_weight(text) FROM PUBLIC;

SELECT api.parcel_weight('TRK-003'), api.parcel_weight('nope');

-- Loop form, for work that really is per row (here: just a notice)
DO $$
DECLARE
    r_parcel record;
BEGIN
    FOR r_parcel IN
        SELECT tracking_no, weight_kg FROM data.parcels WHERE weight_kg > 10
    LOOP
        RAISE NOTICE 'heavy parcel % (% kg)', r_parcel.tracking_no, r_parcel.weight_kg;
    END LOOP;
END;
$$;

-- BULK COLLECT + FORALL replaced by one statement
UPDATE data.parcels p
SET state = 'at_hub'
FROM data.depots d
WHERE d.id = p.depot_id
  AND d.parent_id IS NOT NULL
  AND p.state = 'registered';
```

### Exception Names

| Oracle | PostgreSQL condition |
|---|---|
| `NO_DATA_FOUND` | `no_data_found` (from `INTO STRICT`; otherwise test `FOUND`) |
| `TOO_MANY_ROWS` | `too_many_rows` (from `INTO STRICT`) |
| `VALUE_ERROR` | A class 22 condition such as `string_data_right_truncation`, or `data_exception` for the whole class |
| `INVALID_NUMBER` | `invalid_text_representation` |
| `DUP_VAL_ON_INDEX` | `unique_violation` |
| `ZERO_DIVIDE` | `division_by_zero` |
| `-20000` … `-20999` user errors | Codes from a class of your own, e.g. `U5010` (`WHEN SQLSTATE 'U5010'`). Not `P0001`-`P0004`: a bare `RAISE EXCEPTION`, `INTO STRICT` and `ASSERT` produce those. Codes ending in `000` name a whole class |
| `WHEN OTHERS` + `SQLERRM` | `WHEN OTHERS` + `SQLERRM`, `SQLSTATE`; `GET STACKED DIAGNOSTICS` for detail |

## Packages

A package bundles a namespace, a public interface, private helpers and state.
PostgreSQL has no package object; split it:

- the **namespace and interface** become routines in an `api` schema (one
  schema for the application, or one per former package if names collide);
- **private helpers** go to `private`, with no `EXECUTE` for the application;
- **constants** become `IMMUTABLE` SQL functions or a small settings table;
- **state** becomes a transaction-scoped setting (see above) or moves to the
  application.

Overloading works as in Oracle: routines with the same name and different
argument types coexist, so `REVOKE`/`GRANT` and `DROP` must name the argument
types.

```sql
CREATE FUNCTION private.max_parcel_kg()
RETURNS numeric
LANGUAGE sql
IMMUTABLE
AS $$ SELECT 30.0 $$;

CREATE FUNCTION api.register_parcel(in_tracking_no text, in_depot_id bigint,
                                    in_recipient text, in_weight_kg numeric)
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
DECLARE
    l_id bigint;
BEGIN
    IF in_weight_kg > private.max_parcel_kg() THEN
        RAISE EXCEPTION 'Parcel too heavy: % kg', in_weight_kg USING ERRCODE = 'U5011';
    END IF;

    INSERT INTO data.parcels (tracking_no, depot_id, recipient, weight_kg, received_at)
    VALUES (in_tracking_no, in_depot_id, in_recipient, in_weight_kg, localtimestamp(0))
    RETURNING id INTO l_id;
    RETURN l_id;
END;
$$;

REVOKE EXECUTE ON FUNCTION api.register_parcel(text, bigint, text, numeric) FROM PUBLIC;

SELECT api.register_parcel('TRK-004', 3, 'K. Tanaka', 2.5);
```

## Sequences and Identity

- An Oracle `DEFAULT seq.NEXTVAL` column or a trigger that fills the key
  becomes `bigint GENERATED ALWAYS AS IDENTITY`.
- Loading existing keys needs `OVERRIDING SYSTEM VALUE`; afterwards move the
  sequence past the loaded maximum, or the next insert collides.
- A standalone sequence remains a sequence: `nextval('name')`,
  `currval('name')`. Neither engine guarantees gap-free numbers.
- Choose `uuid` keys only where IDs are created outside the database, by
  several writers, or published; then use `uuidv7()` on 18+ (time-ordered),
  `gen_random_uuid()` before.

```sql
CREATE TABLE data.couriers (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL
);

-- Keep the Oracle keys during the load
INSERT INTO data.couriers (id, name) OVERRIDING SYSTEM VALUE
VALUES (500, 'Fast Lane'), (501, 'Pedal Post');

SELECT setval(pg_get_serial_sequence('data.couriers', 'id'), max(id))
FROM data.couriers;

INSERT INTO data.couriers (name) VALUES ('New Courier') RETURNING id;   -- 502
```

## Query Rewrites

| Oracle | PostgreSQL |
|---|---|
| `WHERE ROWNUM <= 10` | `ORDER BY ... LIMIT 10`, or `FETCH FIRST 10 ROWS ONLY` (`WITH TIES` 13+). `ROWNUM` is assigned before `ORDER BY`, so Oracle code that filters and sorts in one level was often wrong already |
| `CONNECT BY` with `LEVEL`, `ORDER SIBLINGS BY`, `NOCYCLE` | `WITH RECURSIVE` with a depth column; `SEARCH DEPTH FIRST BY` and `CYCLE` clauses (14+) |
| `MERGE` | `MERGE` (15+); `INSERT ... ON CONFLICT` for concurrent upserts, because `MERGE` can still hit a unique violation when two sessions insert the same key |
| `LISTAGG(x, ',') WITHIN GROUP (ORDER BY y)` | `string_agg(x, ',' ORDER BY y)` |
| `REGEXP_LIKE`, `REGEXP_COUNT`, `REGEXP_INSTR`, `REGEXP_SUBSTR` | Same names in 15+; before 15 `~` and `substring(s from pattern)` |
| `INSTR(s, sub)` | `strpos(s, sub)` or `position(sub in s)` |
| `TO_CHAR`, `TO_DATE`, `TO_NUMBER` | Same names and mostly the same format codes; test each format string. For ISO input a cast (`'2025-03-01'::date`) is simpler |
| `LAST_DAY(d)` | `(date_trunc('month', d) + interval '1 month - 1 day')::date` |
| `TRUNC(d)` | `date_trunc('day', d)` or `d::date` |
| `NVL(a, b)` / `NVL2(a, b, c)` | `coalesce(a, b)` / `CASE WHEN a IS NOT NULL THEN b ELSE c END` |

Depot tree with depth, sibling order and cycle protection:

```sql
WITH RECURSIVE tree AS (
    SELECT id, name, parent_id, 1 AS depth
    FROM data.depots
    WHERE parent_id IS NULL
    UNION ALL
    SELECT d.id, d.name, d.parent_id, t.depth + 1
    FROM data.depots d
    JOIN tree t ON d.parent_id = t.id
) SEARCH DEPTH FIRST BY name SET visit_order
  CYCLE id SET is_cycle USING path
SELECT repeat('  ', depth - 1) || name AS depot, depth
FROM tree
ORDER BY visit_order;
```

Upsert of a nightly courier feed; the target column in `SET` is not
qualified:

```sql
CREATE TEMP TABLE courier_feed (id bigint, name text);
INSERT INTO courier_feed VALUES (500, 'Fast Lane Ltd'), (777, 'Night Owl');

MERGE INTO data.couriers c
USING courier_feed f ON c.id = f.id
WHEN MATCHED THEN UPDATE SET name = f.name
WHEN NOT MATCHED THEN INSERT (id, name) OVERRIDING SYSTEM VALUE VALUES (f.id, f.name);
```

## Transactions and Locking

- PostgreSQL clients autocommit. `COMMIT` without `BEGIN` only warns that no
  transaction is in progress.
- After an error, the transaction accepts nothing but `ROLLBACK` (or
  `ROLLBACK TO SAVEPOINT`). Oracle-style "log the error and continue" needs a
  savepoint per step, which PL/pgSQL creates for each block with an
  `EXCEPTION` clause; such blocks cost more, so do not wrap every statement.
- `FOR UPDATE NOWAIT` and `FOR UPDATE SKIP LOCKED` behave as in Oracle.
- Readers never block writers in either engine; the default isolation level in
  both is Read Committed.

```sql
BEGIN;
SET LOCAL lock_timeout = '3s';            -- Oracle: FOR UPDATE WAIT 3
SELECT id, state FROM data.parcels WHERE tracking_no = 'TRK-003' FOR UPDATE;
SAVEPOINT before_move;
UPDATE data.parcels SET depot_id = 999 WHERE tracking_no = 'TRK-003';  -- FK violation
ROLLBACK TO SAVEPOINT before_move;        -- the transaction is usable again
UPDATE data.parcels SET state = 'out_for_delivery' WHERE tracking_no = 'TRK-003';
COMMIT;
```

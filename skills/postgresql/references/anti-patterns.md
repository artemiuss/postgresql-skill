# Anti-Patterns to Catch in Review

Mistakes that look harmless in a diff and cost later: wrong results, slow
queries, blocked sessions, security holes. Each entry names the smell, why it
hurts and what to write instead. The examples use a lending library schema
(`data.members`, `data.books`, `data.loans`).

Related: [checklists-troubleshooting.md](checklists-troubleshooting.md),
[data-types.md](data-types.md), [indexes-constraints.md](indexes-constraints.md),
[schema-change-safety.md](schema-change-safety.md),
[coding-standards-trivadis.md](coding-standards-trivadis.md).

## Review Checklist

| Smell in the diff | Replace with | Section |
|---|---|---|
| `char(n)`, `varchar(n)` without a business rule | `text` (+ `CHECK`) | [Column types](#column-types) |
| `money`, `float`/`real` for amounts | `numeric(p,s)` | [Column types](#column-types) |
| `serial`, `bigserial` | `GENERATED ALWAYS AS IDENTITY` | [Column types](#column-types) |
| `timestamp`, `timetz` | `timestamptz` | [Column types](#column-types) |
| `NOT IN (SELECT ...)` | `NOT EXISTS` | [Queries](#queries) |
| `BETWEEN` on timestamps | `>= start AND < end` | [Queries](#queries) |
| `OFFSET 10000` | Keyset pagination | [Queries](#queries) |
| `count(*) > 0` | `EXISTS` | [Queries](#queries) |
| Query per row in an application loop | One query with `= ANY($1)` or a join | [Queries](#queries) |
| `CREATE RULE`, table inheritance for data | Triggers, declarative partitioning | [Schema design](#schema-design) |
| Attribute/value tables, comma lists in a column | Columns, `jsonb`, child tables | [Schema design](#schema-design) |
| Foreign key without an index | Index on the referencing columns | [Schema design](#schema-design) |
| `EXECUTE '...' \|\| variable` | Static SQL, `EXECUTE ... USING`, `format('%I')` | [Functions](#functions-and-triggers) |
| Loop that updates one row per iteration | One set-based statement | [Functions](#functions-and-triggers) |
| `SECURITY DEFINER` without `SET search_path` | Pinned `search_path` with `pg_temp` last | [Access](#access-and-secrets) |
| `trust` in `pg_hba.conf`, passwords in clear text | `scram-sha-256`, hashes | [Access](#access-and-secrets) |
| Lock waits without a limit, long transactions | `lock_timeout`, short transactions | [Locking](#locking-and-transactions) |

## Column Types

**`char(n)`** pads values with spaces to the declared length. Comparisons
between `char` values ignore the padding and a cast to `text` strips it, but
`LIKE` and regular expressions see it, and it takes space.
It is never faster than `text`.

**`varchar(n)` as a habit.** `text` and `varchar` are stored and processed the
same way; the limit only adds a check. If a maximum length is a real rule,
write it as a constraint, which you can later change without touching the
column type:

```sql
CREATE TABLE data.books (
    id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    isbn   text NOT NULL UNIQUE CHECK (isbn ~ '^[0-9]{13}$'),
    title  text NOT NULL CHECK (length(title) <= 500)
);
```

**`money`** formats and parses according to `lc_monetary`, so the same dump
restores differently on a server with another locale, and it holds one
currency. **`real`/`double precision`** cannot represent most decimal
fractions (`0.1 + 0.2 <> 0.3`). Store amounts as `numeric(p,s)` and the currency
in its own column.

**`serial`/`bigserial`** create a separate sequence with its own privileges:
`INSERT` on the table is not enough without `USAGE` on the sequence, and
`CREATE TABLE ... LIKE` copies a default that still draws from the original
table's sequence. Identity columns are standard SQL and
part of the column. Use `GENERATED ALWAYS AS IDENTITY` by default; choose
`uuid` keys (`uuidv7()` on 18+, `gen_random_uuid()` before) when IDs are
created outside the database, come from several writers, or are shown
publicly.

**`timestamp` without time zone** stores a wall-clock reading with no zone.
The same instant written by sessions in different time zones gets different
values, and arithmetic across a daylight-saving change is off by an hour.
`timestamptz` stores an absolute instant and converts on display.

**`timetz`**: a time of day with an offset but no date cannot know whether
daylight saving applies. Use `timestamptz` for instants, or `time` plus a zone
name column (`'Europe/Berlin'`) for recurring local times such as opening
hours.

## Queries

### NOT IN with a subquery

If the subquery returns a single NULL, `x NOT IN (...)` is unknown for every
row and the query returns nothing. Up to PostgreSQL 18 the planner also cannot
turn `NOT IN` into an anti-join: it hashes the subquery result if it fits in
`work_mem`, otherwise it rescans the subquery per outer row. PostgreSQL 19
plans an anti-join, but only when it can prove that neither side yields NULL:
columns declared `NOT NULL`, or a `WHERE ... IS NOT NULL` in the subquery
(still `NOT EXISTS` reads more plainly and works on every version).

```sql
-- Members who never borrowed anything
SELECT m.id, m.full_name
FROM data.members AS m
WHERE NOT EXISTS (SELECT 1 FROM data.loans AS l WHERE l.member_id = m.id);
```

### BETWEEN on timestamps

`BETWEEN` includes both ends: `borrowed_at BETWEEN '2025-03-01' AND
'2025-03-31'` stops at midnight at the start of March 31 and drops that day;
ending at `'2025-04-01'` counts midnight twice in two consecutive reports. Use
a half-open range:

```sql
SELECT count(*)
FROM data.loans
WHERE borrowed_at >= '2025-03-01'
  AND borrowed_at <  '2025-04-01';
```

### SELECT * in application code

It sends columns nobody reads (including large TOASTed ones), prevents
index-only scans, and changes the result when a column is added or reordered.
In a view, `*` is expanded once at `CREATE VIEW`, so the view silently keeps
the old column list. List the columns.

### Comparing a column with a value of another type

The column side gets cast, and an index on the column no longer matches:

```sql
-- data.loans.book_id is bigint; 42.0 is numeric. The plan filters on
-- ((book_id)::numeric = 42.0) and cannot use an index on book_id
SELECT id FROM data.loans WHERE book_id = 42.0;

SELECT id FROM data.loans WHERE book_id = 42;   -- Index Cond: (book_id = 42)
```

Comparisons between unrelated types (`uuid = integer`, `text = integer`) are
not converted silently; they fail with `operator does not exist`. Bind
parameters with the column's type from the driver. The same applies to
functions on the column: `WHERE lower(email) = $1` needs an index on
`lower(email)` (or a `citext`/nondeterministic collation column).

### Deep OFFSET pagination

`OFFSET 50000` reads and discards 50,000 rows on every page request, and rows
inserted meanwhile shift pages. Continue after the last row seen instead,
with a unique tiebreaker and an index in the same order:

```sql
CREATE INDEX loans_borrowed_at_id_idx ON data.loans (borrowed_at, id);

PREPARE next_loans(timestamptz, bigint) AS
SELECT id, member_id, book_id, borrowed_at
FROM data.loans
WHERE (borrowed_at, id) < ($1, $2)          -- values from the last row of the previous page
ORDER BY borrowed_at DESC, id DESC
LIMIT 50;
```

### count(*) to test for existence

`count(*)` finds every matching row; `EXISTS` stops at the first:

```sql
SELECT EXISTS (
    SELECT 1 FROM data.loans WHERE member_id = 7 AND returned_at IS NULL
) AS has_open_loans;
```

### One query per row (N+1)

An ORM with lazy loading reads 50 members, then runs one loans query per
member inside a loop: 51 round trips, each with its own latency. In
`pg_stat_statements` it shows up as a cheap single-row statement with a huge
call count. Fetch the children for all parents at once:

```sql
-- One round trip for all members on the page; $1 is a bigint[] parameter
PREPARE loans_for_members(bigint[]) AS
SELECT member_id, id, book_id, borrowed_at
FROM data.loans
WHERE member_id = ANY ($1)
  AND returned_at IS NULL;
```

When only the latest few children per parent are needed, use a lateral
subquery with `LIMIT` (served by an index on `(member_id, borrowed_at)`):

```sql
SELECT m.id, m.full_name, recent.book_id, recent.borrowed_at
FROM data.members AS m
CROSS JOIN LATERAL (
    SELECT l.book_id, l.borrowed_at
    FROM data.loans AS l
    WHERE l.member_id = m.id
    ORDER BY l.borrowed_at DESC
    LIMIT 3
) AS recent
WHERE m.id IN (1, 2, 3);
```

In the ORM, switch the association to eager loading (Django
`prefetch_related`, SQLAlchemy `selectinload`, Rails `includes`).

### Unbounded result sets

A list endpoint without `LIMIT` works with test data and fetches a million
rows in production. Every query that feeds a list or an export gets a limit
or a cursor; large exports stream with `COPY` or a server-side cursor.

## Schema Design

### Rules for side effects

A rule rewrites the statement instead of reacting to each row. `NEW.id` in a
`DO ALSO` rule re-evaluates the column's default, so with an identity or
`gen_random_uuid()` default the logged ID differs from the stored one:

```sql
CREATE TABLE data.loan_log (loan_id bigint);
CREATE RULE loans_log_insert AS ON INSERT TO data.loans
    DO ALSO INSERT INTO data.loan_log VALUES (NEW.id);

INSERT INTO data.loans (member_id, book_id) VALUES (1, 1);
SELECT (SELECT max(id) FROM data.loans) AS stored,
       (SELECT max(loan_id) FROM data.loan_log) AS logged;   -- logged = stored + 1
```

Use an `AFTER` trigger for auditing and side effects
([audit-logging.md](audit-logging.md)). Rules remain only inside views.

### Inheritance as a data model

With `INHERITS`, primary keys, unique constraints and foreign keys apply to
each table separately: duplicates across parent and children are allowed, and
no foreign key can reference the whole hierarchy. Queries on the parent
include children unless written with `ONLY`. For splitting large tables use
declarative partitioning ([partitioning.md](partitioning.md)); for subtypes use
a shared table with a type column, or one table per subtype with a foreign key
to the common table.

### Application tables in public

`public` is on everyone's default `search_path`, so names collide with
extensions and with objects other roles create. Databases created by 15 or
later no longer give `PUBLIC` the `CREATE` privilege there; databases upgraded
from older versions keep it until you revoke it. Put application objects in
named schemas and leave `public` to extensions:

```sql
REVOKE CREATE ON SCHEMA public FROM PUBLIC;   -- needed only on databases from before 15
CREATE SCHEMA IF NOT EXISTS data;
```

Schema layout: [schema-architecture.md](schema-architecture.md).

### Attribute/value tables

A table `(entity_id, attribute, value text)` gives up types, `NOT NULL`,
foreign keys and statistics; every read becomes a pivot with one join per
attribute. Use real columns for known attributes and one `jsonb` column for
the open-ended rest ([jsonb-patterns.md](jsonb-patterns.md)).

### Lists packed into one column

`'fiction,classics,award'` in a text column cannot be indexed per element,
validated, or referenced by a foreign key, and every query has to split it.
Use a child table when the values are entities (or need foreign keys), and an
array with a GIN index for a plain tag list:

```sql
CREATE TABLE data.book_genres (
    book_id  bigint NOT NULL REFERENCES data.books (id) ON DELETE CASCADE,
    genre    text   NOT NULL,
    PRIMARY KEY (book_id, genre)
);
CREATE INDEX book_genres_genre_idx ON data.book_genres (genre);
```

### Foreign keys without an index on the referencing side

PostgreSQL indexes the referenced key (it must be unique) but not the
referencing columns. Without that index every `DELETE` or key `UPDATE` on the
parent scans the child table, under lock, and joins from parent to children
cannot use an index.

```sql
CREATE INDEX loans_member_id_idx ON data.loans (member_id);
CREATE INDEX loans_book_id_idx   ON data.loans (book_id);
```

A composite index whose leading column is the foreign key covers it too.

### Indexes nobody uses

Each index costs on every insert, on updates of its columns (an updated
column with a B-tree or GIN index also rules out a HOT update), in vacuum time
and in memory. Index for the queries you run, and
remove indexes with no scans on any server over a full business cycle.
Unique indexes enforce constraints even when they are never scanned. Finding
them: [monitoring-observability.md](monitoring-observability.md),
[vacuum-maintenance.md](vacuum-maintenance.md).

## Functions and Triggers

### Building SQL by string concatenation

Concatenating values into `EXECUTE` is an injection hole and forces a new plan
per call. In PL/pgSQL, static SQL already passes variables as parameters. When
the statement really must be dynamic (table name chosen at run time), quote
identifiers with `format('%I')` and pass values with `USING`:

```sql
CREATE FUNCTION private.count_rows_since(in_table text, in_ts_column text, in_since timestamptz)
RETURNS bigint
LANGUAGE plpgsql STABLE
AS $$
DECLARE
    l_count bigint;
BEGIN
    EXECUTE format('SELECT count(*) FROM data.%I WHERE %I >= $1', in_table, in_ts_column)
       INTO l_count
       USING in_since;
    RETURN l_count;
END;
$$;

SELECT private.count_rows_since('loans', 'borrowed_at', now() - interval '7 days');
```

### Processing row by row

A loop that runs one `UPDATE` per fetched row does the work of one statement
in N statements, each with its own executor startup, trigger calls and WAL
records. Express it as one statement; for very large changes, batch by key
ranges ([bulk-operations.md](bulk-operations.md)).

```sql
-- Instead of looping over overdue loans and updating each one:
UPDATE data.loans
SET    fine_cents = (current_date - due_on) * 25
WHERE  returned_at IS NULL
  AND  due_on < current_date;
```

### No volatility declared

Functions default to `VOLATILE`: the planner calls them once per row, cannot
compare an indexed column with their result in an index scan, and does not
inline a set-returning `LANGUAGE sql` function.
Declare `IMMUTABLE` (same result for the same arguments, no table access),
`STABLE` (same result within one statement; may read tables) or leave
`VOLATILE` for functions with side effects. Marking a function `IMMUTABLE`
when it reads tables or depends on settings is worse than the default: indexes
and generated columns built on it go stale. Add `PARALLEL SAFE` when the
function has no side effects and is safe in parallel workers.

### Parameter names that equal column names

```sql
-- PL/pgSQL: the call fails with: column reference "member_id" is ambiguous
-- (plpgsql.variable_conflict = error is the default)
CREATE FUNCTION private.open_loans_bad(member_id bigint)
RETURNS bigint LANGUAGE plpgsql STABLE AS $$
BEGIN
    RETURN (SELECT count(*) FROM data.loans WHERE loans.member_id = member_id);
END;
$$;

SELECT private.open_loans_bad(1);   -- ERROR 42702
```

In a `LANGUAGE sql` function the column wins instead, so `member_id =
member_id` is true for every row and the result is silently wrong. Prefix
parameters (`in_member_id`) and variables (`l_`), as in
[coding-standards-trivadis.md](coding-standards-trivadis.md).

## Access and Secrets

### SECURITY DEFINER without a fixed search_path

A `SECURITY DEFINER` function runs with its owner's privileges but resolves
unqualified names through the caller's `search_path`. A caller who can create
objects in any schema on that path (or a temporary table: for tables `pg_temp`
is searched first unless the path lists it elsewhere) can substitute a function or table
and run code as the owner. Pin the path and put `pg_temp` last:

```sql
CREATE FUNCTION api.count_open_loans(in_member_id bigint)
RETURNS bigint
LANGUAGE sql STABLE
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
    SELECT count(*) FROM data.loans
    WHERE member_id = in_member_id AND returned_at IS NULL;
$$;

REVOKE EXECUTE ON FUNCTION api.count_open_loans(bigint) FROM PUBLIC;

SELECT api.count_open_loans(1);
```

### trust authentication on a network

`trust` in `pg_hba.conf` lets anyone who can reach the port connect as any
role, including superusers. Allow only the networks that need access, require
TLS (`hostssl`) and use `scram-sha-256`:

```text
hostssl  library  app_rw  10.20.0.0/16  scram-sha-256
```

Details: [encryption.md](encryption.md).

### Passwords stored readable

Never store user passwords in clear text or reversibly encrypted. Hash them
in the application with a password hashing function (argon2id, bcrypt) and
store only the hash. Hashing inside the database with pgcrypto's
`crypt(password, gen_salt('bf'))` works, but then the clear password travels to
the server and can appear in logs and `pg_stat_statements`.

## Locking and Transactions

### Waiting for locks without a limit

Waiting for a row or table lock is normal; waiting without a bound is not. A
session that holds a lock (or sits `idle in transaction`) stalls every waiter,
the connection pool runs dry and requests time out in the application.
Deadlocks come from locking rows in different orders, not from `FOR UPDATE`
itself.

```sql
BEGIN;
SET LOCAL lock_timeout = '3s';          -- this transaction only
SELECT id FROM data.loans WHERE id = 1 FOR UPDATE;
UPDATE data.loans SET returned_at = now() WHERE id = 1;
COMMIT;
```

- `NOWAIT` fails at once where waiting is pointless (a user clicking twice).
- `SKIP LOCKED` lets queue workers take the next free row
  ([queue-patterns.md](queue-patterns.md)).
- Lock rows of several tables or several rows in a consistent order (for
  example by primary key) to avoid deadlocks.

### Long or idle transactions

An open transaction keeps its locks, and its snapshot holds back the horizon
up to which vacuum may remove dead rows, so dead rows accumulate in every table
of the database. Never wait for
user input, HTTP calls or message brokers inside a transaction. Set
`idle_in_transaction_session_timeout` as a safety net, and watch transaction
age ([monitoring-observability.md](monitoring-observability.md),
[transaction-patterns.md](transaction-patterns.md)).

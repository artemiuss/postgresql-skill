# PL/pgSQL Coding Standards (adapted from the Trivadis Guidelines)

These rules adapt the *Trivadis PL/SQL & SQL Coding Guidelines* (version 4.4,
Apache License 2.0; now archived at
[github.com/PhilippSalvisberg/plsql-and-sql-coding-guidelines](https://github.com/PhilippSalvisberg/plsql-and-sql-coding-guidelines),
published at [philippsalvisberg.github.io/plsql-and-sql-coding-guidelines](https://philippsalvisberg.github.io/plsql-and-sql-coding-guidelines/v4.4/))
from Oracle PL/SQL to PostgreSQL PL/pgSQL. Rule numbers such as G-3110 point to
the original rule; the wording, the PostgreSQL reasoning and the examples here
are our own. Rules that have no PL/pgSQL counterpart are listed at the end.

The examples build a small library-lending module (`data.members`,
`data.books`, `data.loans`) in the `data` / `private` / `api` schema layout
used throughout this skill.

## Review Checklist

The rules most worth enforcing in review, in order of the bugs they prevent:

1. Name every target column in `INSERT` (G-3110) and never `SELECT *` in code (G-3145).
2. Qualify columns with table aliases whenever a statement has more than one
   source (G-3120); in PL/pgSQL this also stops variables from capturing column names.
3. Use `SELECT ... INTO STRICT` when exactly one row is expected (G-4387).
4. Check `FOUND` or `GET DIAGNOSTICS` immediately after the statement it describes (G-4140).
5. Never use `WHEN OTHERS` as the only handler unless it re-raises (G-5040).
6. Raise application errors with SQLSTATEs from your own catalog, not with
   codes PostgreSQL already uses (G-5030, G-5050).
7. Build dynamic SQL with `format('%I', ...)` for identifiers and `USING` for
   values, into a variable first (G-6010).
8. Declare the right volatility (`IMMUTABLE`/`STABLE`/`VOLATILE`) (G-7460).
9. Use `EXISTS`, not `count(*)`, to test for a row (G-8110); use
   `INSERT ... ON CONFLICT`, not check-then-insert (G-8120).
10. Label blocks and loops, and repeat the label after `END` (G-1010, G-4320, G-7120).

## Naming

### General rules

- Write names in lowercase without double quotes (G-2180). Unquoted names are
  folded to lowercase; a quoted mixed-case name must be quoted forever after.
- Do not start a name with a digit. Choose names that say what a thing is;
  abbreviate only when the full word is very long, keep abbreviations under five
  characters, and keep a glossary of the accepted ones.
- Do not use keywords as names. `SELECT word, catdesc FROM pg_get_keywords()`
  lists PostgreSQL's keywords; reserved ones (`catcode = 'R'`) fail outright,
  others work but confuse readers.
- No redundant decoration: `loans`, not `loans_table` or `tbl_loans`.
- One natural language for all names, and the same name for the same meaning
  everywhere (`member_id` in every table that references a member).
- Avoid names of one or two characters, except loop counters in a few-line loop (G-2185).

### Prefixes for identifiers in PL/pgSQL code

The prefix tells the reader where a value comes from and keeps PL/pgSQL
variables from colliding with column names (`l_status` can never be mistaken
for `loans.status`).

| Kind | Prefix / suffix | Example |
|---|---|---|
| Local variable | `l_` | `l_open_loans` |
| Constant | `co_` | `co_max_open_loans` |
| Session-level value (custom setting) | `g_` | `g_branch_id` |
| `IN` parameter | `in_` | `in_member_id` |
| `OUT` parameter | `out_` | `out_late_days` |
| `INOUT` parameter | `io_` | `io_due_on` |
| Cursor | `c_` | `c_overdue_loans` |
| Cursor parameter | `p_` | `p_cutoff` |
| Record (`%ROWTYPE`, `record`) | `r_` | `r_loan` |
| Array | `t_` | `t_book_ids` |
| Error code constant | `e_` | `e_loan_limit` |
| Composite type, domain | `_type` suffix | `isbn_type` |

Trivadis also defines `o_` for object instances; PL/pgSQL has no object types
beyond composite types, which take `r_` here.

### Database objects

| Object | Pattern | Example |
|---|---|---|
| Table, view | Plural noun | `loans`, `overdue_loans` |
| Column | Singular noun; plural only for arrays | `due_on`, `tags` |
| Primary key | `{table}_pk` | `loans_pk` |
| Foreign key | `{table}_{referenced}_fk` | `loans_members_fk` |
| Unique constraint | `{table}_{columns or role}_uk` | `members_card_no_uk` |
| Check constraint | `{table}_{column or role}_ck` | `books_copies_ck` |
| Index | `{table}_{columns or purpose}_idx` | `loans_open_idx` |
| Sequence (when not owned by an identity column) | `{purpose}_seq` | `card_number_seq` |
| Trigger | `{table}_{timing}{events}_trg` | `loans_bu_trg` |
| Procedure | Verb and noun: what it does | `lend_book`, `close_overdue_loans` |
| Function | What it returns | `open_loan_count`, `member_by_card` |

Trivadis advises against `get_` in function names because every function
returns something. The API layer in this skill uses verb-first names such as
`get_customer`; either style works as long as one codebase uses one.

Add `COMMENT ON` to every table, column, view and routine: the catalog is the
documentation that travels with the database.

## Layout and Comments

The Trivadis formatting rules, mapped to PL/pgSQL:

- Keywords and names in one consistent case. Trivadis 4.x recommends all
  lowercase and accepts uppercase keywords if applied consistently; the
  examples in this skill use uppercase SQL keywords.
- Indent with spaces, never tabs. Trivadis uses three spaces; this file does too.
- One statement per line; `ELSIF`, `ELSE`, `END IF`, `LOOP` and `WHEN` start
  their own line.
- Parentheses where they make precedence obvious, not everywhere.
- Inside a routine body use `--` comments only, so a block comment never has to
  be nested inside another (G-1070).
- Use a formatter and let it decide alignment details.

Where comments are kept matters in PostgreSQL. Comments *inside* the `$$`
body of a PL/pgSQL or SQL-language function are stored and shown by `\sf` and
`pg_get_functiondef()`; comments in the migration file *before*
`CREATE FUNCTION` are lost once the file is applied. Put the summary in
`COMMENT ON FUNCTION` and the details at the top of the body.

## Declarations and Data Types

- Anchor declarations to the column they hold: `l_due loans.due_on%TYPE`,
  `r_member data.members%ROWTYPE` (G-2110). A column type change then needs no
  code change.
- Define shared types in one place (G-2120): domains for constrained scalars
  (Oracle subtypes, G-2130) and composite types, all in one schema.
- Do not initialize variables with `NULL` (G-2140): PL/pgSQL variables start as
  NULL.
- Avoid calling functions in the `DECLARE` section (G-2160). An error raised
  while initializing a variable is *not* caught by the `EXCEPTION` clause of the
  same block; it goes to the enclosing block.
- Remove unused variables, assignments nobody reads, and dead branches
  (G-1030, G-2135, G-1040). Never assign a variable to itself (G-2145).
- Do not reuse a name from an outer block for an inner variable (G-2170).
  `SET plpgsql.extra_warnings = 'shadowed_variables'` reports it at creation time.
- Replace magic literals with named constants (G-1050).
- Compare with `IS NULL` / `IS DISTINCT FROM`, never `= NULL` (G-2150).
- Data types: `numeric(p, s)` with a precision for money and measured
  quantities (G-2210); `integer`/`bigint` for counters and arithmetic on whole
  numbers (the role of `PLS_INTEGER`, G-2220); `text` rather than `char(n)`
  (blank-padded, G-2310), and `varchar(n)` only when the limit is a real
  business rule; `boolean` for two-valued facts (G-2410).
- An empty string is a value in PostgreSQL, not NULL as in Oracle (G-2330). Use
  NULL for "unknown" and do not store `''` as a substitute.
- Never store a row's `ctid` (the counterpart of a ROWID, G-1060, G-2190): it
  changes on every update and on `VACUUM FULL`/`CLUSTER`.

```sql
CREATE DOMAIN data.isbn_type AS text
    CHECK (VALUE ~ '^97[89][0-9]{10}$');

CREATE TABLE data.members (
    id         bigint GENERATED ALWAYS AS IDENTITY,
    card_no    text NOT NULL,
    full_name  text NOT NULL,
    is_blocked boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT members_pk PRIMARY KEY (id),
    CONSTRAINT members_card_no_uk UNIQUE (card_no)
);

CREATE TABLE data.books (
    id           bigint GENERATED ALWAYS AS IDENTITY,
    isbn         data.isbn_type NOT NULL,
    title        text NOT NULL,
    copies_owned integer NOT NULL,
    CONSTRAINT books_pk PRIMARY KEY (id),
    CONSTRAINT books_isbn_uk UNIQUE (isbn),
    CONSTRAINT books_copies_ck CHECK (copies_owned >= 0)
);

CREATE TABLE data.loans (
    id          bigint GENERATED ALWAYS AS IDENTITY,
    member_id   bigint NOT NULL,
    book_id     bigint NOT NULL,
    lent_at     timestamptz NOT NULL DEFAULT now(),
    due_on      date NOT NULL,
    returned_at timestamptz,
    CONSTRAINT loans_pk PRIMARY KEY (id),
    CONSTRAINT loans_members_fk FOREIGN KEY (member_id) REFERENCES data.members (id),
    CONSTRAINT loans_books_fk FOREIGN KEY (book_id) REFERENCES data.books (id)
);

CREATE INDEX loans_member_id_idx ON data.loans (member_id);
CREATE INDEX loans_open_idx ON data.loans (book_id) WHERE returned_at IS NULL;

COMMENT ON TABLE data.loans IS 'One row per book lent to a member; open while returned_at is NULL';
COMMENT ON COLUMN data.loans.due_on IS 'Last day the member may return the book without a fine';

INSERT INTO data.members (card_no, full_name, is_blocked) VALUES
    ('C-1001', 'Ada Byron', false),
    ('C-1002', 'Grace Brewster', false),
    ('C-1003', 'Alan Mathison', true);
INSERT INTO data.books (isbn, title, copies_owned) VALUES
    ('9780262033848', 'Introduction to Algorithms', 2),
    ('9780131103627', 'The C Programming Language', 1);
```

Surrogate keys use identity columns (G-3150). PostgreSQL has no
`DEFAULT ON NULL` (G-3170): a column default applies only when the column is
left out of the `INSERT`, and an explicit NULL into a `NOT NULL` column fails.

## SQL Inside PL/pgSQL

- List target columns in every `INSERT` (G-3110) and the selected columns in
  every query (G-3145): new or reordered columns must not change what code reads.
- Use table aliases and qualify every column when a statement has more than
  one source (G-3120). In PL/pgSQL, an unqualified name that matches both a
  variable and a column raises "column reference is ambiguous" by default
  (`plpgsql.variable_conflict = error`); prefixes plus aliases avoid it.
- Use ANSI joins (G-3130), never `NATURAL JOIN` (G-3190): a column added to
  either table silently changes the join condition.
- Fetch cursor rows into anchored records (G-3140).
- Order and group by names, not positions (G-3180, G-3182). In `GROUP BY`, a
  name that is both an input column and an output alias means the *input
  column*, so give computed output columns names that do not shadow a column
  (G-3183).
- `LIKE` without a wildcard is `=` (G-3195).
- Do not write `SET col = col` (G-3115) or a condition with the same expression
  on both sides (G-1080).

```sql
-- G-3183: the alias "title" shadows the column, so GROUP BY uses the column
SELECT upper(b.title) AS title, count(*) AS copies
FROM (VALUES ('Dune'), ('DUNE'), ('dune')) AS b (title)
GROUP BY title;                  -- three groups, all labelled DUNE

SELECT upper(b.title) AS title_key, count(*) AS copies
FROM (VALUES ('Dune'), ('DUNE'), ('dune')) AS b (title)
GROUP BY title_key;              -- one group
```

### Set-based work and transactions

- Prefer one set-based statement to a loop of single-row statements (the
  intent of G-3210's bulk operations). For many rows from the application, pass
  an array and `unnest()` it.
- PL/pgSQL has no `FORALL ... SAVE EXCEPTIONS` (G-3220). To keep going past bad
  rows, filter them out first or use `ON CONFLICT`; a per-row `BEGIN ...
  EXCEPTION` block works but starts a subtransaction for every row.
- `COMMIT` inside a cursor loop (G-3310) is allowed in a procedure, but
  PostgreSQL then turns the loop's cursor into a holdable cursor, which runs the
  whole query to completion at the first commit. Batch by key ranges instead
  and commit between batches.
- There are no autonomous transactions (G-3330). Anything written in a
  transaction that later fails is rolled back with it, including log rows;
  write diagnostics with `RAISE` (server log) or from the client after the error.

```sql
CREATE OR REPLACE PROCEDURE private.extend_due_dates(in_book_ids bigint[], in_extra_days integer)
LANGUAGE plpgsql
AS $$
<<extend_due_dates>>
BEGIN
   UPDATE data.loans AS l
      SET due_on = l.due_on + in_extra_days
    WHERE l.book_id = ANY (in_book_ids)
      AND l.returned_at IS NULL;
END extend_due_dates;
$$;
```

## Control Flow

- Use `CASE` instead of long `IF ... ELSIF` chains on one value (G-4210), and
  `CASE`/`COALESCE` instead of Oracle's `DECODE`, `NVL`, `NVL2` (G-4220 to G-4240).
  `COALESCE` evaluates only the arguments it needs.
- No branch may repeat another branch's condition (G-4250). Prefer positive
  conditions to `NOT` (G-4260), and test booleans directly: `IF l_is_blocked`,
  not `IF l_is_blocked = true` (G-4270).
- Label every loop and name the label in `EXIT` and `CONTINUE` (G-4320, G-4380);
  do not reuse a label in a nested scope (G-4325).
- Use `EXIT WHEN` rather than `IF ... THEN EXIT` (G-4375), only in a plain
  `LOOP` (G-4370), and never unconditionally (G-4365).
- Iterate a whole query with `FOR r IN SELECT ...` (G-4330) and an array with
  `FOREACH ... IN ARRAY` (G-4340 to G-4360). Arrays need not start at 1; if you
  index them, loop from `array_lower()` to `array_upper()`, never from hard-coded
  bounds (G-4395).
- A query that returns at most one row is not a loop (G-4387): use `SELECT ...
  INTO` (with `STRICT` when exactly one row must exist). To test existence, use
  `EXISTS`, not a loop that exits on the first row (G-4385).
- After a statement, read `FOUND` or `GET DIAGNOSTICS ... ROW_COUNT` before
  running anything else (G-4140); the next statement overwrites them. `FOUND`
  plays the role of `%FOUND`/`%NOTFOUND` (G-4110).
- Close cursors you opened explicitly (G-4130); PostgreSQL closes them at
  transaction end at the latest, and a still-open named cursor blocks reopening
  it in the same transaction.

```sql
CREATE OR REPLACE FUNCTION private.overdue_summary(in_as_of date)
RETURNS text
LANGUAGE plpgsql
STABLE
AS $$
<<overdue_summary>>
DECLARE
   c_overdue CURSOR (p_cutoff date) FOR
      SELECT l.id, l.due_on, m.full_name
        FROM data.loans AS l
        JOIN data.members AS m ON m.id = l.member_id
       WHERE l.returned_at IS NULL
         AND l.due_on < p_cutoff
       ORDER BY l.due_on, l.id;
   co_max_lines constant integer := 20;
   l_lines      text[] := '{}';
BEGIN
   <<overdue_loop>>
   FOR r_loan IN c_overdue(p_cutoff := in_as_of) LOOP
      EXIT overdue_loop WHEN cardinality(l_lines) >= co_max_lines;
      l_lines := l_lines || format('%s: %s days late', r_loan.full_name, in_as_of - r_loan.due_on);
   END LOOP overdue_loop;

   RETURN CASE
             WHEN cardinality(l_lines) = 0 THEN 'no overdue loans'
             ELSE array_to_string(l_lines, E'\n')
          END;
END overdue_summary;
$$;
```

A label on the outermost block is what makes `END overdue_summary` legal:
PL/pgSQL rejects an end label on an unlabeled block. The label also qualifies
variables (`overdue_summary.l_lines`) when a name would otherwise be ambiguous.

## Error Handling

PL/pgSQL has no named user exceptions: you raise and catch SQLSTATE codes.
Treat them as an interface.

- Keep an error catalog with codes PostgreSQL does not use. Do not borrow
  `P0001`-`P0004` for your own errors: they mean `raise_exception`,
  `no_data_found`, `too_many_rows` and `assert_failure`, and a handler written
  for one of those would also catch yours (G-5030, G-5070). PostgreSQL's own classes
  that start with a letter from `I` to `Z` are only `P0` and `XX`, so a class
  such as `U1` (used by this module) does not collide with any built-in code.
- Keep codes and message texts out of the call sites (G-5050): constants with
  the `e_` prefix, or a small raising helper.
- Catch built-in errors by condition name (`WHEN unique_violation`), not by
  number (G-5020); custom codes can only be caught with `WHEN SQLSTATE 'U1003'`.
- Handle an error only where you can do something about it; otherwise let it
  propagate (G-5060). A `WHEN OTHERS` handler must re-raise or turn the error
  into a defined result (G-5040).
- When you do log an error, log its context as well as the message (G-5080):
  `GET STACKED DIAGNOSTICS` gives `MESSAGE_TEXT`, `RETURNED_SQLSTATE`,
  `PG_EXCEPTION_DETAIL`, `PG_EXCEPTION_HINT` and `PG_EXCEPTION_CONTEXT` (the call
  stack).
- A block with an `EXCEPTION` clause starts a subtransaction each time it is
  entered. Keep such blocks out of hot loops.

| SQLSTATE | Constant | Meaning |
|---|---|---|
| `U1001` | `e_book_unavailable` | No free copy of the book |
| `U1002` | `e_member_blocked` | Member may not borrow |
| `U1003` | `e_loan_limit` | Member already has the maximum number of open loans |
| `U1004` | `e_loan_not_found` | No open loan with this id |

```sql
CREATE OR REPLACE FUNCTION private.raise_library_error(in_code text, in_detail text DEFAULT NULL)
RETURNS void
LANGUAGE plpgsql
AS $$
<<raise_library_error>>
BEGIN
   RAISE EXCEPTION USING
      ERRCODE = in_code,
      MESSAGE = CASE in_code
                   WHEN 'U1001' THEN 'book is not available'
                   WHEN 'U1002' THEN 'member is blocked'
                   WHEN 'U1003' THEN 'loan limit reached'
                   WHEN 'U1004' THEN 'loan not found or already returned'
                   ELSE 'unknown library error ' || in_code
                END,
      DETAIL = in_detail;
END raise_library_error;
$$;
```

## Dynamic SQL

- Assemble the statement in a variable before `EXECUTE` (G-6010) so it can be
  logged and inspected.
- Quote identifiers with `format('%I')` or `quote_ident()`, pass values with
  `USING` (never concatenate values), and use `%L` only for literals that cannot
  be parameters (DDL).
- Get generated values back with `RETURNING ... INTO` on the `EXECUTE` (the
  PostgreSQL form of G-6020).

```sql
CREATE OR REPLACE FUNCTION private.count_rows_since(in_table regclass, in_column text, in_since timestamptz)
RETURNS bigint
LANGUAGE plpgsql
STABLE
AS $$
<<count_rows_since>>
DECLARE
   l_sql   text;
   l_count bigint;
BEGIN
   -- regclass prints as a correctly quoted, schema-qualified name
   l_sql := format('SELECT count(*) FROM %s WHERE %I >= $1', in_table, in_column);
   EXECUTE l_sql INTO l_count USING in_since;
   RETURN l_count;
END count_rows_since;
$$;

SELECT private.count_rows_since('data.loans', 'lent_at', now() - interval '30 days');
```

## Functions, Procedures and Triggers

- Pass arguments by name in calls with more than one or two parameters
  (`in_member_id => 7`) (G-7110).
- Repeat the routine's label after the final `END` (G-7120).
- Write `CREATE OR REPLACE` (G-7125), knowing its limits: it keeps owner and
  grants, but cannot change the return type, the names or types of existing
  parameters, or turn a function into a procedure. Those changes need
  `DROP` (re-grant afterwards) or a new name.
- Remove unused parameters (G-7150) and write the mode of each parameter even
  when it is the default `IN` (G-7160). Do not declare `INOUT` for a value that
  only goes in or only comes out (G-7170).
- Procedures: no `RETURN` in the middle (G-7320); assign every `OUT`
  parameter on every path (G-7330). Procedures accept `OUT` parameters since
  PostgreSQL 14; `CALL` passes `NULL` as a placeholder for them.
- Functions: one `RETURN`, as the last statement (G-7420, G-7430). In
  PostgreSQL `OUT` parameters *are* the function's result row, so use them (or
  `RETURNS TABLE`) to return several values, never as side outputs next to
  another return value (G-7440). A `boolean` function returns `true` or
  `false`, never NULL (G-7450).
- Declare volatility honestly (G-7460, Oracle's `DETERMINISTIC`). `IMMUTABLE`
  only for functions of their arguments alone (no table reads, no settings such
  as `TimeZone`); `STABLE` for read-only functions; `VOLATILE` (the default) for
  anything that writes or must run on every call. A falsely `IMMUTABLE`
  function used in an index or a constraint gives wrong results.
- Schemas replace packages (G-7210 to G-7410): `api` holds what callers may
  execute, `private` holds helpers, and `REVOKE EXECUTE ... FROM PUBLIC` keeps
  helpers private. There is no package state; session values go into custom
  settings (`g_` names) read with `current_setting(name, true)`, and with a
  transaction-mode pooler only transaction-local values (`set_config(..., true)`)
  are safe.
- Qualify calls to objects outside the routine's own schemas, and pin
  `search_path` on every `SECURITY DEFINER` routine (the intent of G-7510 and
  G-8210).
- Triggers: no chains of triggers firing triggers (G-7710); one event per
  trigger unless the logic is identical (G-7730, G-7740); list columns in a
  single `UPDATE OF a, b` clause (G-7720).
- Read sequence values and the current time with expressions, not queries
  (G-7810): `l_id := nextval('card_number_seq')`, `l_now := now()`. For identity
  keys use `INSERT ... RETURNING id INTO l_id`.

```sql
CREATE OR REPLACE FUNCTION private.open_loan_count(in in_member_id bigint)
RETURNS integer
LANGUAGE sql
STABLE
AS $$
   SELECT count(*)::integer
     FROM data.loans AS l
    WHERE l.member_id = in_member_id
      AND l.returned_at IS NULL;
$$;

COMMENT ON FUNCTION private.open_loan_count(bigint) IS
   'Number of books the member has not returned yet';
```

## Recurring Patterns

| Task | Do | Instead of |
|---|---|---|
| Does a row exist? (G-8110) | `IF EXISTS (SELECT 1 FROM ...)` | `SELECT count(*) ... ; IF l_count > 0` |
| Create a row unless it exists (G-8120) | `INSERT ... ON CONFLICT DO NOTHING` / `DO UPDATE` | `IF NOT EXISTS (...) THEN INSERT` (races between sessions) |
| Run a job at most once at a time (G-8410) | `pg_try_advisory_lock(key)` / `pg_advisory_xact_lock(key)` | A flag row that a crash leaves set |
| Show what a long job is doing (G-8510) | `PERFORM set_config('application_name', 'nightly fines: step 2', false)`; visible in `pg_stat_activity` | Log tables written inside the job's transaction |
| Reject oversized input (G-8310) | Check lengths explicitly, or a domain/`CHECK` on the column | Relying on truncation; assigning to a `varchar(n)` variable raises an error, it does not truncate |
| Parse dates (G-9010, G-9040) | ISO 8601 literals cast to `date`/`timestamptz`, or `to_date(text, 'YYYY-MM-DD')` with an explicit format | Casts of locale-dependent strings; note that `to_date` accepts some input that does not match the format exactly |
| Parse numbers (G-9020) | `to_number(text, format)` or a cast of a canonical string | Relying on `lc_numeric` |
| Tolerate bad input (G-9030) | `pg_input_is_valid(text, type)` (16+) before casting | Catching every cast error in a loop |

## Worked Module: Lending a Book

The public API is two routines in `api`: a function that lends a book and
returns the loan id, and a procedure that returns it and reports how late it
was.

```sql
CREATE OR REPLACE FUNCTION api.lend_book(
   in in_member_id bigint,
   in in_book_id   bigint,
   in in_days      integer DEFAULT 21
)
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
<<lend_book>>
-- Lends one copy of a book. Raises U1001 (no free copy), U1002 (member
-- blocked), U1003 (loan limit), and no_data_found for unknown ids.
DECLARE
   co_max_open_loans constant integer := 5;
   e_book_unavailable constant text := 'U1001';
   e_member_blocked   constant text := 'U1002';
   e_loan_limit       constant text := 'U1003';
   r_member  data.members%ROWTYPE;
   l_copies  data.books.copies_owned%TYPE;
   l_on_loan integer;
   l_loan_id data.loans.id%TYPE;
BEGIN
   SELECT m.* INTO STRICT r_member
     FROM data.members AS m
    WHERE m.id = in_member_id;

   IF r_member.is_blocked THEN
      PERFORM private.raise_library_error(e_member_blocked, format('card %s', r_member.card_no));
   END IF;

   IF private.open_loan_count(in_member_id => in_member_id) >= co_max_open_loans THEN
      PERFORM private.raise_library_error(e_loan_limit);
   END IF;

   -- Lock the book row so two sessions cannot lend its last copy at once
   SELECT b.copies_owned INTO STRICT l_copies
     FROM data.books AS b
    WHERE b.id = in_book_id
      FOR UPDATE;

   SELECT count(*) INTO l_on_loan
     FROM data.loans AS l
    WHERE l.book_id = in_book_id
      AND l.returned_at IS NULL;

   IF l_on_loan >= l_copies THEN
      PERFORM private.raise_library_error(e_book_unavailable, format('book %s', in_book_id));
   END IF;

   INSERT INTO data.loans (member_id, book_id, due_on)
   VALUES (in_member_id, in_book_id, current_date + in_days)
   RETURNING id INTO l_loan_id;

   RETURN l_loan_id;
END lend_book;
$$;

CREATE OR REPLACE PROCEDURE api.return_book(
   in  in_loan_id    bigint,
   out out_late_days integer
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, private, pg_temp
AS $$
<<return_book>>
DECLARE
   e_loan_not_found constant text := 'U1004';
   l_due_on data.loans.due_on%TYPE;
BEGIN
   UPDATE data.loans AS l
      SET returned_at = now()
    WHERE l.id = in_loan_id
      AND l.returned_at IS NULL
   RETURNING l.due_on INTO l_due_on;

   IF NOT FOUND THEN
      PERFORM private.raise_library_error(e_loan_not_found, format('loan %s', in_loan_id));
   END IF;

   out_late_days := greatest(current_date - l_due_on, 0);
END return_book;
$$;

COMMENT ON FUNCTION api.lend_book(bigint, bigint, integer) IS
   'Lend a book for in_days days; returns the loan id. Errors: U1001, U1002, U1003';
COMMENT ON PROCEDURE api.return_book(bigint, integer) IS
   'Close an open loan; out_late_days is 0 when returned on time. Error: U1004';

CREATE ROLE library_app NOLOGIN;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA api, private FROM PUBLIC;
REVOKE EXECUTE ON ALL PROCEDURES IN SCHEMA api, private FROM PUBLIC;
GRANT USAGE ON SCHEMA api TO library_app;
GRANT EXECUTE ON FUNCTION api.lend_book(bigint, bigint, integer) TO library_app;
GRANT EXECUTE ON PROCEDURE api.return_book(bigint, integer) TO library_app;
```

Calling it, and handling the module's errors where the caller can act on
them:

```sql
DO $$
<<demo>>
DECLARE
   l_loan_id   bigint;
   l_late_days integer;
   l_state     text;
   l_message   text;
   l_context   text;
BEGIN
   l_loan_id := api.lend_book(in_member_id => 1, in_book_id => 2);
   CALL api.return_book(in_loan_id => l_loan_id, out_late_days => l_late_days);
   RAISE NOTICE 'loan % returned, % days late', l_loan_id, l_late_days;

   -- The only copy of book 2 is lent: the second loan fails with U1001
   l_loan_id := api.lend_book(in_member_id => 1, in_book_id => 2);
   BEGIN
      l_loan_id := api.lend_book(in_member_id => 2, in_book_id => 2);
   EXCEPTION
      WHEN SQLSTATE 'U1001' THEN
         GET STACKED DIAGNOSTICS l_state   = RETURNED_SQLSTATE,
                                 l_message = MESSAGE_TEXT,
                                 l_context = PG_EXCEPTION_CONTEXT;
         RAISE NOTICE 'expected: % % (called from: %)', l_state, l_message, split_part(l_context, E'\n', 2);
   END;

   -- Unknown member: a built-in condition, caught by name
   BEGIN
      l_loan_id := api.lend_book(in_member_id => 999, in_book_id => 1);
   EXCEPTION
      WHEN no_data_found THEN
         RAISE NOTICE 'no member 999';
   END;
END demo;
$$;

-- The helpers from earlier sections, called with named arguments
CALL private.extend_due_dates(in_book_ids => ARRAY[2]::bigint[], in_extra_days => 7);
SELECT private.overdue_summary(in_as_of => current_date + 60);
```

## Rules Not Carried Over

| Trivadis rules | Why they do not apply to PL/pgSQL |
|---|---|
| G-2320 `VARCHAR` vs `VARCHAR2` | An Oracle-only distinction; PostgreSQL's `varchar` is a single well-defined type |
| G-2230 `SIMPLE_INTEGER`, G-2340 character semantics, G-2510 `LONG` | No such types or settings; PostgreSQL string lengths always count characters |
| G-2610 weak `REF CURSOR` types | `refcursor` is the only cursor reference type |
| G-3185 `ROWNUM` | Use `LIMIT`/`FETCH FIRST` after `ORDER BY` |
| G-4310 `GOTO` | PL/pgSQL has no `GOTO` |
| G-4120 `%NOTFOUND` after `BULK COLLECT ... LIMIT` | No `BULK COLLECT`; `FETCH` sets `FOUND` |
| G-7130, G-7140, G-7220 local and forward-declared subprograms | PL/pgSQL has no nested routines; use `private` functions |
| G-7230, G-7250 public package variables, package initialization | No packages; see custom settings above |
| G-7910 SQL macros | No counterpart |

## Tooling

- `plpgsql.extra_warnings` / `plpgsql.extra_errors`: `shadowed_variables`,
  `too_many_rows` (a non-`STRICT` `SELECT INTO` that finds several rows), and
  `strict_multi_assignment` (column count does not match the `INTO` targets).
  Turn them on as errors in development and CI.
- `plpgsql_check` (third-party extension) finds unused variables, dead code and
  type mismatches without running the code.
- Unit tests for routines: [testing-patterns.md](testing-patterns.md). Table
  API conventions: [plpgsql-table-api.md](plpgsql-table-api.md). Naming of
  schema objects: [schema-naming.md](schema-naming.md).

```sql
SET plpgsql.extra_errors = 'shadowed_variables, too_many_rows, strict_multi_assignment';

-- Fails at creation time: the inner l_total shadows the outer one
CREATE FUNCTION private.shadow_demo()
RETURNS integer
LANGUAGE plpgsql
AS $$
<<shadow_demo>>
DECLARE
   l_total integer := 1;
BEGIN
   DECLARE
      l_total integer := 2;
   BEGIN
      RETURN l_total;
   END;
END shadow_demo;
$$;
```

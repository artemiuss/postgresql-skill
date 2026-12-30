# Testing Database Code with pgTAP

pgTAP is a PostgreSQL extension of assertion functions that print TAP (Test
Anything Protocol) lines; `pg_prove` runs test files or test functions and
summarizes the results. Tests run inside a transaction and roll back, so they
can create data freely and leave the database as they found it.

The examples test a small ticketing schema: `data.events (id, title,
starts_at, capacity)`, `data.bookings (id, event_id, attendee_email, seats,
created_at, updated_at)` with `UNIQUE (event_id, attendee_email)` and
`CHECK (seats BETWEEN 1 AND 10)`, a `BEFORE UPDATE` trigger that sets
`updated_at`, and `api.book_seats(in_event_id, in_email, in_seats)`, a
`SECURITY DEFINER` function that returns the booking ID, raises `U7001` for an
unknown event and `U7002` (`event … is sold out`) when capacity would be
exceeded (application codes from their own class, as in
[coding-standards-trivadis.md](coding-standards-trivadis.md#error-handling)). The application role `ticket_app` may execute it but has no table
privileges.

Related: [migrations.md](migrations.md), [cicd-integration.md](cicd-integration.md),
[plpgsql-table-api.md](plpgsql-table-api.md),
[row-level-security.md](row-level-security.md).

## What Deserves a Test

In order of payoff:

1. **Functions and procedures with logic**: results for normal input, every
   error they raise (SQLSTATE and message), boundary values.
2. **Constraints that encode business rules**: that invalid rows are rejected
   with the expected error, not only that valid rows insert.
3. **Triggers**: their effect on the row and on other tables.
4. **Privileges and row-level security**: what the application role can and
   cannot do. Mistakes here are silent until they are a breach.
5. **Schema expectations after migrations**: columns, types, indexes on
   foreign keys, function volatility and `SECURITY DEFINER` settings.

Plain CRUD without logic and PostgreSQL's own behavior need no tests.

## Setup

Install pgTAP only in test and development databases (`postgresql-NN-pgtap`
package, or `make install` from source), never in production:

```sql
CREATE EXTENSION IF NOT EXISTS pgtap;
CREATE SCHEMA IF NOT EXISTS test;   -- test helpers and xUnit test functions
```

Keep test files next to the migrations, for example `db/tests/*.sql`, one file
per object or feature, and run them against a database built by the same
migration scripts as production.

## Writing a Test Script

A script plans a number of tests, runs assertions, and finishes. `finish(true)`
raises an error when any test failed, so plain `psql -v ON_ERROR_STOP=1` (or a
CI step) fails too; `pg_prove` reads the TAP output either way.

```sql
BEGIN;
SELECT plan(4);

SELECT has_function('api', 'book_seats', ARRAY['bigint', 'text', 'integer'],
                    'api.book_seats(bigint, text, integer) exists');
SELECT function_returns('api', 'book_seats', ARRAY['bigint', 'text', 'integer'], 'bigint',
                        'book_seats returns the booking id');
SELECT is_definer('api', 'book_seats', ARRAY['bigint', 'text', 'integer'],
                  'book_seats runs with its owner''s privileges');
SELECT col_type_is('data', 'bookings', 'created_at', 'timestamp with time zone',
                   'bookings.created_at is timestamptz');

SELECT * FROM finish(true);
ROLLBACK;
```

Write a description for every assertion: it is the only text you see when a
test fails in CI. Use `no_plan()` while drafting, then fix the count: a plan
catches scripts that stop early.

## Assertions Used Most

| Purpose | Functions |
|---|---|
| Values | `is(got, want, desc)`, `isnt`, `ok(boolean, desc)`, `matches(text, regex, desc)` |
| Query results | `results_eq(sql, sql_or_values)` (order matters), `set_eq` (order and duplicates ignored), `bag_eq` (order ignored), `is_empty(sql)`, `isnt_empty(sql)`, `row_eq(sql, record)` |
| Errors | `throws_ok(sql, sqlstate, message, desc)`, `throws_like(sql, pattern)`, `lives_ok(sql)` |
| Tables and columns | `has_table`, `has_column`, `col_type_is`, `col_not_null`, `col_default_is`, `col_is_pk`, `has_check`, `fk_ok` |
| Indexes, triggers | `has_index`, `is_indexed`, `has_trigger`, `trigger_is` |
| Functions | `has_function`, `function_returns`, `volatility_is`, `is_definer` |
| Privileges, RLS | `table_privs_are`, `function_privs_are`, `policies_are`, `policy_cmd_is`, `policy_roles_are` |

Arguments that take SQL accept either a query string or the name of a
prepared statement; prepared statements keep long queries readable.

## Test Data Builders

Tests should create exactly the rows they need, with defaults for everything
they do not care about. A builder function per table keeps tests short and
keeps working when a column is added:

```sql
CREATE FUNCTION test.make_event(
    in_capacity integer     DEFAULT 100,
    in_starts_at timestamptz DEFAULT now() + interval '30 days',
    in_title    text        DEFAULT 'Test event'
)
RETURNS bigint
LANGUAGE sql
AS $$
    INSERT INTO data.events (title, starts_at, capacity)
    VALUES (in_title, in_starts_at, in_capacity)
    RETURNING id;
$$;
```

Do not assert on generated IDs: sequences and identity columns are not rolled
back, so their values differ from run to run. Compare against the ID the
builder returned instead.

## Testing a Function's Behavior

`\gset` (psql, so also `pg_prove`) stores a result in a variable that later
statements can use:

```sql
BEGIN;
SELECT plan(6);

SELECT test.make_event(in_capacity => 3) AS event_id \gset

SELECT api.book_seats(:event_id, 'Mia@Example.org', 2) AS booking_id \gset

SELECT results_eq(
    format('SELECT event_id, attendee_email, seats FROM data.bookings WHERE id = %s', :booking_id),
    format($$VALUES (%s::bigint, 'mia@example.org'::text, 2)$$, :event_id),
    'booking stores the event, the lower-cased e-mail and the seats');

SELECT throws_ok(
    format($$SELECT api.book_seats(%s, 'MIA@example.org', 1)$$, :event_id),
    '23505', NULL,
    'the same attendee cannot book the same event twice (any letter case)');

SELECT throws_ok(
    format($$SELECT api.book_seats(%s, 'leo@example.org', 2)$$, :event_id),
    'U7002',
    format('event %s is sold out', :event_id),
    'booking beyond capacity is refused');

SELECT lives_ok(
    format($$SELECT api.book_seats(%s, 'leo@example.org', 1)$$, :event_id),
    'the last free seat can still be booked');

SELECT throws_ok(
    'SELECT api.book_seats(-1, ''x@example.org'', 1)',
    'U7001', NULL,
    'an unknown event is reported as U7001');

SELECT is((SELECT sum(seats)::integer FROM data.bookings WHERE event_id = :event_id), 3,
          'all seats are taken');

SELECT * FROM finish(true);
ROLLBACK;
```

Test each error path with its SQLSTATE: messages change wording, codes are the
contract. The `23505` case above shows why a test is cheaper than a review:
the duplicate check works only because the function lower-cases the e-mail
before the unique constraint sees it.

## Testing Constraints and Triggers

```sql
BEGIN;
SELECT plan(4);

SELECT test.make_event() AS event_id \gset

SELECT throws_ok(
    format($$INSERT INTO data.bookings (event_id, attendee_email, seats)
             VALUES (%s, 'ana@example.org', 11)$$, :event_id),
    '23514', NULL, 'more than 10 seats per booking is rejected');

SELECT throws_ok(
    $$INSERT INTO data.bookings (event_id, attendee_email, seats)
      VALUES (-1, 'ana@example.org', 1)$$,
    '23503', NULL, 'a booking needs an existing event');

INSERT INTO data.bookings (event_id, attendee_email, seats)
VALUES (:event_id, 'ana@example.org', 1);

-- now() is fixed for the whole transaction, so compare with the stored value
UPDATE data.bookings SET seats = 2 WHERE attendee_email = 'ana@example.org';
SELECT ok((SELECT updated_at > created_at FROM data.bookings
           WHERE attendee_email = 'ana@example.org'),
          'the update trigger moves updated_at forward');

SELECT trigger_is('data', 'bookings', 'bookings_bu_trg', 'private', 'set_updated_at',
                  'bookings_bu_trg calls private.set_updated_at()');

SELECT * FROM finish(true);
ROLLBACK;
```

`now()` and `current_timestamp` return the transaction start time, which is
the same for every statement in a test. A trigger that uses `now()` would
leave `updated_at = created_at` here; this one uses `clock_timestamp()`. When a
test needs a specific time, pass it in as a parameter rather than depending on
the clock.

## Testing Privileges

Switch to the application role inside the transaction and check what it can
and cannot do. `SET LOCAL ROLE` ends with the transaction.

```sql
BEGIN;
SELECT plan(4);

SELECT test.make_event() AS event_id \gset

SELECT function_privs_are('api', 'book_seats', ARRAY['bigint', 'text', 'integer'],
                          'ticket_app', ARRAY['EXECUTE'],
                          'ticket_app may call book_seats');
SELECT table_privs_are('data', 'bookings', 'ticket_app', ARRAY[]::text[],
                       'ticket_app has no direct privileges on bookings');

SET LOCAL ROLE ticket_app;

SELECT lives_ok(format($$SELECT api.book_seats(%s, 'kim@example.org', 1)$$, :event_id),
                'ticket_app books through the API');
SELECT throws_ok('SELECT count(*) FROM data.bookings', '42501', NULL,
                 'ticket_app cannot read the table directly');

RESET ROLE;
SELECT * FROM finish(true);
ROLLBACK;
```

For row-level security, set the session values the policies read (for example
`SELECT set_config('app.tenant_id', '42', true)`) after switching to a role
that does not own the table and has no `BYPASSRLS`, then assert with
`results_eq` or `is_empty` which rows are visible.

## Checking the Schema After Migrations

Structural tests catch drift between environments and mistakes in migrations
that run without error. Queries over the catalogs make good `is_empty` tests,
for example every foreign key needs an index whose leading columns are the
referencing columns:

```sql
BEGIN;
SELECT plan(3);

SELECT has_table('data', 'bookings', 'data.bookings exists');
SELECT col_not_null('data', 'bookings', 'attendee_email', 'attendee_email is required');

SELECT is_empty($$
    SELECT c.conrelid::regclass, c.conname
    FROM pg_constraint AS c
    WHERE c.contype = 'f'
      AND c.connamespace = 'data'::regnamespace
      AND NOT EXISTS (
          SELECT 1 FROM pg_index AS i
          WHERE i.indrelid = c.conrelid
            AND (i.indkey::int2[])[0:cardinality(c.conkey) - 1] = c.conkey
      )
$$, 'every foreign key in data has an index');

SELECT * FROM finish(true);
ROLLBACK;
```

To test a migration itself, run the migration tool against an empty
database, then the whole test suite. Test down-migrations or repair scripts
the same way on a copy that has the newer schema. Keep a few tests that run
against a copy of production-sized data for statements whose lock or run time
matters ([schema-change-safety.md](schema-change-safety.md)).

## Test Functions and runtests()

Instead of scripts, tests can be functions returning `SETOF text` in a test
schema; `runtests()` finds and runs them:

- functions whose names start with `startup` run once before all tests,
  `setup` before each test, `teardown` after each test (not after one that
  died), `shutdown` once at the end;
- test functions match `^test` by default (`runtests('test', '^test_')` to pick
  a schema and pattern);
- everything runs in one transaction and each test in a subtransaction that is
  rolled back, including its setup and teardown. Sequences still advance.

```sql
CREATE FUNCTION test.setup_sold_out_event()
RETURNS SETOF text
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM api.book_seats(test.make_event(in_capacity => 1, in_title => 'Sold out'),
                           'first@example.org', 1);
    RETURN;
END;
$$;

CREATE FUNCTION test.test_sold_out_event_refuses_bookings()
RETURNS SETOF text
LANGUAGE plpgsql
AS $$
DECLARE
    l_event_id bigint := (SELECT id FROM data.events WHERE title = 'Sold out');
BEGIN
    RETURN NEXT throws_ok(
        format($q$SELECT api.book_seats(%s, 'late@example.org', 1)$q$, l_event_id),
        'U7002', NULL, 'a sold-out event refuses new bookings');
END;
$$;

SELECT * FROM runtests('test', '^test_');
```

Scripts are simpler to read and to run one at a time; test functions keep
tests inside the database (handy for dumps of a test fixture) and share
setup. Pick one style per project.

## Running Tests

`pg_prove` (Perl, from CPAN `TAP::Parser::SourceHandler::pgTAP`) runs script
files or the test functions and exits non-zero on failure:

```bash
pg_prove --dbname ticketing_test --verbose db/tests/*.sql
pg_prove --dbname ticketing_test --runtests --schema test
```

A CI job only needs a PostgreSQL service of the production major version with
pgTAP installed, the migrations, and the tests:

```yaml
jobs:
  db-tests:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: postgres:18      # same major version as production
        env:
          POSTGRES_PASSWORD: ci
        ports: ["5432:5432"]
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 5s --health-retries 20
    env:
      PGHOST: localhost
      PGUSER: postgres
      PGPASSWORD: ci
    steps:
      - uses: actions/checkout@v7
      - name: Install pgTAP into the service container
        run: |
          docker exec ${{ job.services.postgres.id }} bash -c \
            "apt-get update -qq && apt-get install -y -qq postgresql-18-pgtap"
          sudo apt-get install -y -qq libtap-parser-sourcehandler-pgtap-perl
      - name: Build the database from migrations
        run: |
          createdb ticketing_test
          psql -v ON_ERROR_STOP=1 -d ticketing_test -f db/migrate_all.sql
          psql -v ON_ERROR_STOP=1 -d ticketing_test -c 'CREATE EXTENSION pgtap'
      - name: Run tests
        run: pg_prove --dbname ticketing_test db/tests/*.sql
```

More on pipelines: [cicd-integration.md](cicd-integration.md).

## Pitfalls

- **Tests that commit** (a `COMMIT` inside a script, procedures with
  transaction control, `CREATE INDEX CONCURRENTLY`, `VACUUM`) cannot roll back.
  Run them against a disposable database and recreate it per run.
- **Concurrency** (two sessions booking the last seat, lock timeouts, deadlocks)
  cannot be tested in one session. Use `pgbench` with a custom script, an
  application-level test with two connections, or PostgreSQL's isolation tester
  for extensions.
- **Unordered results**: `results_eq` compares in order; add `ORDER BY` or use
  `set_eq`/`bag_eq`.
- **Timing assertions** (`performs_ok`) are flaky on shared CI runners. Check
  plans with `EXPLAIN` in a separate, non-blocking job instead.
- **Version differences**: run the suite on every major version you support;
  catalogs, defaults and error messages change between releases.

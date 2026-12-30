# Naming Conventions

Names for schemas, tables, columns, constraints, indexes, routines and
triggers in new code. These are this skill's defaults (summarized in
[SKILL.md](../SKILL.md)); in an existing database, follow what is there. The
schema layout itself is described in
[schema-architecture.md](schema-architecture.md), PL/pgSQL variable prefixes
in [coding-standards-trivadis.md](coding-standards-trivadis.md).

## Identifier Rules

- **Lowercase `snake_case`, never quoted.** PostgreSQL folds unquoted names to
  lower case. A name created as `"LoanItems"` must be quoted, with that exact
  case, in every statement afterwards, and many tools get it wrong.
- **Letters, digits and underscores only, starting with a letter.** Anything
  else needs quotes.
- **At most 63 bytes** (`NAMEDATALEN - 1`). Longer names are truncated with a
  `NOTICE`, so two long names can collide after truncation; multibyte
  characters count as several bytes.
- **No reserved words** (`user`, `order`, `group`, `table`, `check`...), even
  where the parser accepts them unquoted in some positions.
- **No `pg_` prefix.** Schema names starting with `pg_` are reserved, and
  `pg_` relations are mistaken for system catalogs.
- **No type prefixes** (`tbl_`, `fn_`, `sp_`): the catalog already knows what
  each object is.
- **Whole words over abbreviations** unless the abbreviation is the domain's
  own term (`isbn`, `vat`). Be consistent: one word per concept across the
  schema.

## Schemas

| Schema | Holds |
|---|---|
| `data` | Tables, sequences, their indexes, views over them for internal use |
| `private` | Trigger functions and internal helpers |
| `api` | Routines the application may call |
| `app_audit` | Audit tables |
| `app_migration` | Migration bookkeeping |
| `public` | Extensions only; ordinary roles cannot create objects there (the default in databases created by 15+, revoke it explicitly in older ones) |

Prefix schemas that belong to the application but would otherwise collide
with common names (`audit`, `migration`) with `app_`.

## Tables and Views

| Object | Rule | Examples |
|---|---|---|
| Table | Plural noun | `members`, `books`, `loans` |
| Association table (many-to-many) | Both table names, alphabetical | `authors_books` |
| Child table owned by a parent | Parent singular + child plural | `loan_reminders` |
| View | `v_` + name | `v_overdue_loans` |
| Materialized view | `mv_` + name | `mv_loans_per_month` |
| Temporary table | `tmp_` + name | `tmp_import_rows` |
| Partition | Parent + suffix for the range or value | `loans_2025_03`, `invoices_nordic` |

## Columns

| Column | Rule | Examples |
|---|---|---|
| Primary key | `id` | `id` |
| Foreign key | Referenced table in singular + `_id`; a role prefix when there are several | `member_id`, `book_id`, `issued_by_staff_id` |
| Self-reference | Role + `_id` | `parent_id`, `replaces_loan_id` |
| Boolean | `is_`, `has_`, `can_` + adjective or noun | `is_reference_only`, `has_fines` |
| Point in time (`timestamptz`) | Past participle + `_at` | `created_at`, `returned_at`, `archived_at` |
| Calendar date (`date`) | Noun or participle + `_on` / `_date` | `due_on`, `birth_date` |
| Duration (`interval`) | Noun + `_period` or the unit | `grace_period` |
| Amount, quantity | Noun with its meaning, unit if not obvious | `fine_amount`, `copies_count`, `weight_g` |
| State | `status` (one lifecycle) or `{thing}_status` | `status`, `payment_status` |
| JSON document | What it holds, not `data` or `json` | `preferences`, `import_payload` |

Avoid column names that repeat the table (`books.book_title`), except for
the foreign key pattern.

## Constraints and Indexes

PostgreSQL names unnamed constraints itself (`loans_pkey`, `loans_member_id_fkey`,
`members_email_key`, `loans_due_on_check`). Explicit names are shorter,
predictable in migrations (`DROP CONSTRAINT` needs the name) and appear in
error messages, so name them in new code:

| Object | Pattern | Example |
|---|---|---|
| Primary key | `{table}_pk` | `loans_pk` |
| Foreign key | `{table}_{referenced_table}_fk` | `loans_members_fk` |
| Unique constraint | `{table}_{columns}_uk` | `members_card_no_uk` |
| Check constraint | `{table}_{column or rule}_ck` | `loans_dates_ck` |
| Exclusion constraint | `{table}_{rule}_excl` | `room_bookings_no_overlap_excl` |
| Index | `{table}_{columns}_idx` | `loans_member_id_idx` |
| Unique index | `{table}_{columns}_key` | `members_email_key` |
| Partial or expression index | Add what makes it special | `loans_open_due_on_idx`, `members_lower_email_key` |

Namespaces: index names share the namespace of tables, views and sequences
in their schema, so they must be unique per schema. Primary key and unique
constraints are backed by an index with the constraint's name, so their names
must be unique per schema too. Check and foreign key constraint names need
only be unique per table, but keeping them globally unique makes logs
unambiguous.

When two foreign keys point to the same table, add the column role:
`loans_staff_issued_by_fk`.

## Routines

`{action}_{entity}[_by_{criterion}]`, in the schema that matches the caller:

| Action | Returns | Example |
|---|---|---|
| `get_` | One row or value | `api.get_member(in_member_id)` |
| `list_` / `select_` | Several rows | `api.list_loans_by_member(in_member_id)` |
| `insert_` / `create_` | New id | `api.insert_loan(...)` |
| `update_` | Nothing or the new state | `api.update_member_email(...)` |
| `delete_` / `archive_` | Nothing | `api.archive_member(...)` |
| `upsert_` | Id | `api.upsert_book(...)` |
| Domain verb | Depends | `api.renew_loan(...)`, `api.return_book(...)` |
| `validate_`, `calculate_`, `is_` | Check or computation | `private.calculate_fine(...)`, `private.is_overdue(...)` |

Pick one verb per meaning for the whole schema (`get_` versus `fetch_`,
`list_` versus `select_`) and keep it.

Parameters and variables use the Trivadis prefixes (`in_`, `out_`, `io_`,
`l_`, `co_`, `r_`, `t_`, `c_`, `e_`, `g_`). The `in_` prefix also prevents
the parameter from clashing with a column of the same name; see
[plpgsql-table-api.md](plpgsql-table-api.md).

## Triggers

Trigger: `{table}_{timing}{events}_trg`. Timing `b` (before), `a` (after),
`i` (instead of); events `i`, `u`, `d`, `t` (truncate), in that order:
`loans_biu_trg`, `loans_ad_trg`. Several triggers for the same table, timing
and event fire in alphabetical order of their names, so when order matters,
make it visible in the name (`loans_bu_10_validate_trg`, `loans_bu_20_touch_trg`).

Trigger function: in `private`, named for what it does, not for the table,
when it is generic (`private.touch_updated_at`), or `{table}_{purpose}` when it
is specific (`private.loans_check_dates`).

## A Complete Example

```sql
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;

CREATE TABLE data.members (
    id          bigint GENERATED ALWAYS AS IDENTITY,
    card_no     text NOT NULL,
    email       text NOT NULL,
    full_name   text NOT NULL,
    is_blocked  boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    CONSTRAINT members_pk PRIMARY KEY (id),
    CONSTRAINT members_card_no_uk UNIQUE (card_no)
);
CREATE UNIQUE INDEX members_lower_email_key ON data.members (lower(email));

CREATE TABLE data.authors (
    id        bigint GENERATED ALWAYS AS IDENTITY,
    full_name text NOT NULL,
    CONSTRAINT authors_pk PRIMARY KEY (id)
);

CREATE TABLE data.books (
    id                bigint GENERATED ALWAYS AS IDENTITY,
    isbn              text NOT NULL,
    title             text NOT NULL,
    is_reference_only boolean NOT NULL DEFAULT false,
    CONSTRAINT books_pk PRIMARY KEY (id),
    CONSTRAINT books_isbn_uk UNIQUE (isbn),
    CONSTRAINT books_isbn_ck CHECK (isbn ~ '^[0-9]{13}$')
);

CREATE TABLE data.authors_books (
    author_id bigint NOT NULL,
    book_id   bigint NOT NULL,
    CONSTRAINT authors_books_pk PRIMARY KEY (author_id, book_id),
    CONSTRAINT authors_books_authors_fk FOREIGN KEY (author_id) REFERENCES data.authors (id),
    CONSTRAINT authors_books_books_fk   FOREIGN KEY (book_id)   REFERENCES data.books (id)
);
CREATE INDEX authors_books_book_id_idx ON data.authors_books (book_id);

CREATE TABLE data.loans (
    id          bigint GENERATED ALWAYS AS IDENTITY,
    member_id   bigint NOT NULL,
    book_id     bigint NOT NULL,
    lent_at     timestamptz NOT NULL DEFAULT now(),
    due_on      date NOT NULL,
    returned_at timestamptz,
    fine_amount numeric(8,2) NOT NULL DEFAULT 0,
    CONSTRAINT loans_pk PRIMARY KEY (id),
    CONSTRAINT loans_members_fk FOREIGN KEY (member_id) REFERENCES data.members (id),
    CONSTRAINT loans_books_fk   FOREIGN KEY (book_id)   REFERENCES data.books (id),
    CONSTRAINT loans_dates_ck   CHECK (returned_at IS NULL OR returned_at >= lent_at),
    CONSTRAINT loans_fine_amount_ck CHECK (fine_amount >= 0)
);
CREATE INDEX loans_member_id_idx ON data.loans (member_id);
CREATE INDEX loans_book_id_idx   ON data.loans (book_id);
CREATE INDEX loans_open_due_on_idx ON data.loans (due_on) WHERE returned_at IS NULL;

CREATE FUNCTION private.loans_check_book_lendable()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM data.books b WHERE b.id = NEW.book_id AND b.is_reference_only) THEN
        RAISE EXCEPTION 'Book % is reference only', NEW.book_id USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER loans_biu_trg
    BEFORE INSERT OR UPDATE OF book_id ON data.loans
    FOR EACH ROW EXECUTE FUNCTION private.loans_check_book_lendable();

CREATE VIEW data.v_overdue_loans AS
SELECT l.id AS loan_id, m.full_name AS member_name, b.title, l.due_on
FROM data.loans l
JOIN data.members m ON m.id = l.member_id
JOIN data.books b ON b.id = l.book_id
WHERE l.returned_at IS NULL AND l.due_on < current_date;

INSERT INTO data.members (card_no, email, full_name) VALUES ('C-0001', 'kim@example.org', 'Kim Lund');
INSERT INTO data.books (isbn, title, is_reference_only)
VALUES ('9780000000001', 'Field Guide', false), ('9780000000002', 'Atlas of Norway', true);
INSERT INTO data.loans (member_id, book_id, due_on) VALUES (1, 1, current_date + 21);
```

The trigger, and its name in the error context, when a reference-only book is
lent:

```sql
INSERT INTO data.loans (member_id, book_id, due_on) VALUES (1, 2, current_date + 21);
```

## Checking an Existing Schema

```sql
-- Identifiers that need quoting (upper case or other characters)
SELECT n.nspname AS schema, c.relname AS name, c.relkind
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname IN ('data', 'private', 'api')
  AND c.relname !~ '^[a-z_][a-z0-9_]*$'
UNION ALL
SELECT table_schema, table_name || '.' || column_name, 'column'
FROM information_schema.columns
WHERE table_schema IN ('data', 'private', 'api')
  AND column_name !~ '^[a-z_][a-z0-9_]*$';

-- Constraints still carrying generated names (_pkey, _fkey, _key, _check)
SELECT conrelid::regclass AS table_name, conname, contype
FROM pg_constraint
WHERE connamespace = 'data'::regnamespace
  AND conname ~ '_(pkey|fkey|key|check|excl)$'
ORDER BY 1, 2;

-- Foreign key columns without an index whose leading column matches
SELECT c.conrelid::regclass AS table_name, c.conname,
       a.attname AS first_fk_column
FROM pg_constraint c
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
WHERE c.contype = 'f'
  AND c.connamespace = 'data'::regnamespace
  AND NOT EXISTS (SELECT 1 FROM pg_index i
                  WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]);
```

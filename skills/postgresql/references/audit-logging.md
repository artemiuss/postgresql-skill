# Audit Trails in PostgreSQL

"Audit" covers three different questions. Answer each with the right tool:

| Question | Tool | Where the record lives |
|---|---|---|
| Who ran which statement, including reads and DDL? | pgAudit extension, or `log_statement` | Server log |
| How did this row change, and who changed it? | Trigger-based change log (most of this file) | A table in the database |
| What did this row look like on a given date? | History table with validity ranges | A table in the database |
| Feed changes to another system without slowing writes | Logical decoding / CDC | WAL, consumed by a client |

Event sourcing, where the history *is* the data model, is a different design:
see [event-sourcing.md](event-sourcing.md). Session variables for the
application user are covered in [session-management.md](session-management.md).

## Statement Auditing (pgAudit)

pgAudit writes structured audit lines to the server log. It must be in
`shared_preload_libraries` (restart), then `CREATE EXTENSION pgaudit`.

- **Session audit**: `pgaudit.log` selects statement classes: `read`,
  `write`, `function`, `role`, `ddl`, `misc`, `misc_set`, `all`, and
  exclusions such as `'all, -misc'`. Set it per database or role to limit
  volume.
- **Object audit**: set `pgaudit.role` to a role, then grant that role the
  privileges to audit (for example `SELECT` on one table). Only statements
  that use those privileges are logged, which suits "log every read of the
  salary table".
- Logs belong to whoever administers the server, are not queryable with SQL
  without shipping them elsewhere, and do not contain row values.

Without the extension, `log_statement = 'ddl'` (or `'mod'`) and
`log_connections` / `log_disconnections` give a coarser record.

## Change Log with Triggers

### Design Choices

- One shared log table for all audited tables, keyed by table name and the
  row's primary key as `jsonb`, so composite keys need no special case.
- Inserts store the full new row; deletes store the full old row; updates
  store only the changed columns, old and new. No-op updates are not logged.
- Secret columns (password hashes, tokens) are removed before writing.
- The application user comes from a transaction-scoped setting, because with
  a pooler every request uses the same database role. `nullif(..., '')`
  matters: after a transaction-local value ends, the setting reads as `''`
  for the rest of the session, not `NULL`.
- The trigger function is `SECURITY DEFINER`, so application roles need no
  privileges on the log; they can neither read nor alter it.
- `session_user` records the login role. Inside a `SECURITY DEFINER`
  function `current_user` is the function owner, which is useless here.

```sql
CREATE SCHEMA app_audit;

CREATE TABLE app_audit.row_changes (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    table_name   text NOT NULL,              -- schema-qualified
    row_key      jsonb NOT NULL,             -- {"id": 17} or {"a": 1, "b": 2}
    op           text NOT NULL CHECK (op IN ('I', 'U', 'D')),
    before       jsonb,                      -- U: old values of changed columns; D: whole row
    after        jsonb,                      -- I: whole row; U: new values of changed columns
    db_role      text NOT NULL DEFAULT session_user,
    actor        text DEFAULT nullif(current_setting('app.actor', true), ''),
    request_id   text DEFAULT nullif(current_setting('app.request_id', true), ''),
    xact_id      xid8 NOT NULL DEFAULT pg_current_xact_id(),
    changed_at   timestamptz NOT NULL DEFAULT now()   -- transaction start time
);

CREATE INDEX row_changes_row_idx ON app_audit.row_changes (table_name, row_key, id);
CREATE INDEX row_changes_actor_idx ON app_audit.row_changes (actor, changed_at) WHERE actor IS NOT NULL;
CREATE INDEX row_changes_changed_at_idx ON app_audit.row_changes USING brin (changed_at);
```

`now()` is the same for every row in a transaction, which groups a
transaction's changes; use `clock_timestamp()` if you need the moment of each
change. `xact_id` (type `xid8`, 13+) does not wrap around and identifies
everything one transaction did.

### The Trigger Function

Trigger arguments configure each table: the first is the list of key
columns, the optional second the columns to redact.

```sql
CREATE FUNCTION app_audit.capture_change()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = app_audit, pg_temp
AS $$
DECLARE
    l_keys     text[] := string_to_array(TG_ARGV[0], ',');
    l_redact   text[] := coalesce(string_to_array(TG_ARGV[1], ','), '{}');
    l_old      jsonb;
    l_new      jsonb;
    l_before   jsonb;
    l_after    jsonb;
    l_row_key  jsonb;
BEGIN
    IF TG_OP <> 'INSERT' THEN l_old := to_jsonb(OLD) - l_redact; END IF;
    IF TG_OP <> 'DELETE' THEN l_new := to_jsonb(NEW) - l_redact; END IF;

    SELECT jsonb_object_agg(k, coalesce(l_new, l_old) -> k) INTO l_row_key
    FROM unnest(l_keys) AS k;

    IF TG_OP = 'UPDATE' THEN
        SELECT jsonb_object_agg(o.key, o.value), jsonb_object_agg(o.key, n.value)
        INTO l_before, l_after
        FROM jsonb_each(l_old) o
        JOIN jsonb_each(l_new) n USING (key)
        WHERE o.value IS DISTINCT FROM n.value;

        IF l_after IS NULL THEN          -- only redacted columns changed
            RETURN NULL;
        END IF;
    ELSE
        l_before := l_old;
        l_after  := l_new;
    END IF;

    INSERT INTO app_audit.row_changes (table_name, row_key, op, before, after)
    VALUES (TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME, l_row_key, left(TG_OP, 1), l_before, l_after);

    RETURN NULL;                         -- ignored for AFTER triggers
END;
$$;

REVOKE ALL ON FUNCTION app_audit.capture_change() FROM PUBLIC;
```

### Attaching It to a Table

```sql
CREATE TABLE data.supplier_contracts (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier     text NOT NULL,
    status       text NOT NULL DEFAULT 'draft',
    annual_value numeric(14,2),
    payout_iban  text,
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER supplier_contracts_aid_trg
    AFTER INSERT OR DELETE ON data.supplier_contracts
    FOR EACH ROW EXECUTE FUNCTION app_audit.capture_change('id', 'payout_iban');

-- The WHEN clause skips identical rows without even calling the function
CREATE TRIGGER supplier_contracts_au_trg
    AFTER UPDATE ON data.supplier_contracts
    FOR EACH ROW
    WHEN (OLD IS DISTINCT FROM NEW)
    EXECUTE FUNCTION app_audit.capture_change('id', 'payout_iban');
```

Row triggers do not fire on `TRUNCATE`. Either revoke `TRUNCATE` from
application roles or add a statement-level `BEFORE TRUNCATE` trigger that
records the event (with `row_key` `'{}'` and `op` extended to allow it).

To attach the triggers to many tables, generate the statements from
`pg_index` (`indisprimary`) and run them in a migration, rather than looking
up keys on every trigger call.

### Passing the Application User

Set the context per transaction (`SET LOCAL` or `set_config(..., true)`), so
a pooled connection cannot leak one user's identity into the next request:

```sql
BEGIN;
SELECT set_config('app.actor', 'buyer:2291', true),
       set_config('app.request_id', 'req-8f2c41', true);
INSERT INTO data.supplier_contracts (supplier, annual_value, payout_iban)
VALUES ('Nordlicht Paper', 48000, 'DE02120300000000202051');
UPDATE data.supplier_contracts SET status = 'signed', updated_at = now()
WHERE supplier = 'Nordlicht Paper';
COMMIT;

SELECT op, row_key, before, after, actor, request_id FROM app_audit.row_changes ORDER BY id;
```

These settings are plain strings that any session can set, so they record
what the application claims, not an authenticated identity. `db_role` is the
part the database guarantees.

## Querying the Log

```sql
-- Full history of one row
SELECT id, op, before, after, actor, changed_at
FROM app_audit.row_changes
WHERE table_name = 'data.supplier_contracts' AND row_key = '{"id": 1}'
ORDER BY id;

-- Who changed a given column, and from what to what
SELECT changed_at, actor, before->>'status' AS old_status, after->>'status' AS new_status
FROM app_audit.row_changes
WHERE table_name = 'data.supplier_contracts'
  AND op = 'U' AND after ? 'status'
ORDER BY id DESC;

-- Everything one transaction did
SELECT table_name, op, row_key
FROM app_audit.row_changes
WHERE xact_id = (SELECT xact_id FROM app_audit.row_changes ORDER BY id DESC LIMIT 1);
```

### Reconstructing a Row at a Point in Time

Because each entry holds the full row on insert and the new values of
changed columns on update, merging the `after` values in order rebuilds the
row (minus redacted columns). `jsonb_concat` is the function behind `||`:

```sql
CREATE AGGREGATE app_audit.jsonb_merge(jsonb) (
    sfunc = jsonb_concat, stype = jsonb, initcond = '{}'
);

SELECT CASE WHEN bool_or(op = 'D') THEN NULL          -- deleted by then
            ELSE app_audit.jsonb_merge(after ORDER BY id) END AS row_as_of
FROM app_audit.row_changes
WHERE table_name = 'data.supplier_contracts'
  AND row_key = '{"id": 1}'
  AND changed_at <= now();
```

If a key can be reused after a delete (natural keys), restrict the merge to
entries after the last `'I'` before the cut-off.

## History Tables for "As Of" Queries

When point-in-time reads are frequent (prices, tariffs, contract terms), a
history table with a validity range is easier to query than a change log.
The current row stays in the main table; a trigger moves the old version to
the history table on every update or delete.

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE data.tariffs (
    tariff_code  text PRIMARY KEY,
    rate_per_kwh numeric(8,5) NOT NULL,
    valid_from   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE data.tariffs_history (
    tariff_code  text NOT NULL,
    rate_per_kwh numeric(8,5) NOT NULL,
    validity     tstzrange NOT NULL
);
CREATE INDEX tariffs_history_lookup_idx ON data.tariffs_history USING gist (tariff_code, validity);

CREATE FUNCTION private.tariffs_keep_history()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    INSERT INTO data.tariffs_history (tariff_code, rate_per_kwh, validity)
    VALUES (OLD.tariff_code, OLD.rate_per_kwh, tstzrange(OLD.valid_from, now()));
    IF TG_OP = 'UPDATE' THEN
        NEW.valid_from := now();
        RETURN NEW;
    END IF;
    RETURN OLD;
END;
$$;

CREATE TRIGGER tariffs_bud_trg
    BEFORE UPDATE OR DELETE ON data.tariffs
    FOR EACH ROW EXECUTE FUNCTION private.tariffs_keep_history();

-- Rate in force at a given instant
SELECT rate_per_kwh FROM data.tariffs
WHERE tariff_code = 'HOME-2' AND valid_from <= '2025-03-01'
UNION ALL
SELECT rate_per_kwh FROM data.tariffs_history
WHERE tariff_code = 'HOME-2' AND validity @> timestamptz '2025-03-01';
```

The GiST index on `(text, tstzrange)` needs the `btree_gist` extension for
the `text` column. Two updates of the same row in one transaction produce an
empty range (`now()` does not advance), which `tstzrange` stores as
`empty`; filter those out or use `clock_timestamp()`.

PostgreSQL 18 adds temporal keys: `PRIMARY KEY (tariff_code, validity WITHOUT
OVERLAPS)` rejects overlapping versions of the same key (and needs
`btree_gist` for the scalar part). With it, current and past versions can
live in one table.

```sql
CREATE TABLE data.tariff_versions (
    tariff_code  text NOT NULL,
    validity     tstzrange NOT NULL,
    rate_per_kwh numeric(8,5) NOT NULL,
    PRIMARY KEY (tariff_code, validity WITHOUT OVERLAPS)
);
```

## Protecting and Retaining the Log

- Own the `app_audit` schema with a dedicated role; grant `SELECT` to auditors
  only. Nobody but that owner should hold `UPDATE`, `DELETE` or `TRUNCATE`.
- Superusers can still change anything. For tamper evidence, ship the log
  (or pgAudit output) to storage the database administrators cannot write.
- Partition the log by month once it is large, and drop or archive whole
  partitions; [time-series.md](time-series.md) has partition creation and
  retention functions. Note that the primary key of a partitioned log must
  then include `changed_at`.
- Do not buffer audit rows in an `UNLOGGED` table: its contents are lost on
  a crash, which defeats the purpose.

```sql
-- Roles audit_owner (NOLOGIN) and auditor exist
ALTER SCHEMA app_audit OWNER TO audit_owner;
ALTER TABLE app_audit.row_changes OWNER TO audit_owner;
ALTER FUNCTION app_audit.capture_change() OWNER TO audit_owner;
GRANT USAGE ON SCHEMA app_audit TO auditor;
GRANT SELECT ON app_audit.row_changes TO auditor;
```

## Cost and Alternatives

- Every audited row write adds a `jsonb` build and an insert into the log,
  in the same transaction. Expect write throughput on audited tables to drop
  noticeably; measure with realistic batches.
- Skip columns that change constantly and carry no meaning (`updated_at`,
  counters) by removing them like redacted columns, and keep the `WHEN`
  clause so unchanged rows cost nothing.
- For high volumes, capture changes outside the write path with logical
  decoding (a publication plus a CDC tool such as Debezium, or an output
  plugin like wal2json). The database then only writes WAL it writes anyway.
  Logical decoding sees row values but not application context; write that
  into the WAL with `pg_logical_emit_message(true, 'audit', '{"actor": ...}')`
  in the same transaction so the consumer can attach it.

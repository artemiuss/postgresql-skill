-- Objects the examples assume but do not create
CREATE SCHEMA app_migration;
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;
-- Stand-ins for the migration runner's lock helpers (migrations.md)
CREATE FUNCTION app_migration.is_locked() RETURNS boolean LANGUAGE sql AS $$ SELECT false $$;
CREATE VIEW app_migration.lock_holder AS
SELECT pid, usename, application_name FROM pg_stat_activity WHERE false;
-- A table with a trigger, a foreign key without an index, and routines for the
-- security queries to find
CREATE TABLE data.patients (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY);
CREATE TABLE data.visits (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id bigint NOT NULL REFERENCES data.patients,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE FUNCTION private.visits_touch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;
CREATE TRIGGER visits_bu_trg BEFORE UPDATE ON data.visits
    FOR EACH ROW EXECUTE FUNCTION private.visits_touch();
ALTER TABLE data.visits DISABLE TRIGGER visits_bu_trg;
CREATE FUNCTION api.visit_count() RETURNS bigint LANGUAGE sql SECURITY DEFINER
    AS $$ SELECT count(*) FROM data.visits $$;

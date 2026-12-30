-- Objects the SKILL.md example assumes
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;
DO $$ BEGIN CREATE ROLE app_user NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$;  -- idempotent: roles are cluster-wide
CREATE TABLE data.customers (
    id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email text NOT NULL,
    name  text NOT NULL
);

-- Schemas (SKILL.md conventions) and the application role the examples grant to
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;
DO $$ BEGIN CREATE ROLE app_user NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$;  -- idempotent: roles are cluster-wide

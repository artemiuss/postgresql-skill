-- The application role the timeout examples configure
DO $$ BEGIN CREATE ROLE app_user NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$;  -- idempotent: roles are cluster-wide

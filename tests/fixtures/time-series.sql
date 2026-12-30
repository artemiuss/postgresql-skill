-- Objects the examples assume but do not create
CREATE SCHEMA data;
CREATE SCHEMA private;
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'weather_reporting') THEN
        CREATE ROLE weather_reporting NOLOGIN;
    END IF;
END $$;

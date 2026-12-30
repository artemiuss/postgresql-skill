-- The examples create these cluster-wide roles; allow reruns on one server (--keep)
DROP ROLE IF EXISTS reporting;
-- Schemas the examples assume but do not create
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;

-- The examples create these cluster-wide roles; allow reruns on one server (--keep)
DROP ROLE IF EXISTS library_app;
-- Schemas the examples assume (schema-architecture.md)
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;

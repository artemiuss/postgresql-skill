-- The examples create these cluster-wide roles; allow reruns on one server (--keep)
DROP ROLE IF EXISTS queue_worker;
-- Schemas the examples assume (schema-architecture.md)
CREATE SCHEMA data;
CREATE SCHEMA api;
CREATE SCHEMA private;

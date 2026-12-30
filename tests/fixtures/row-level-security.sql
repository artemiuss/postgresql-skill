-- The examples create these cluster-wide roles; allow reruns on one server (--keep)
DROP ROLE IF EXISTS tracker_support, tracker_bi, tracker_app, tracker_owner;
-- Schemas the examples assume but do not create
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;

-- The examples create these cluster-wide roles; allow reruns on one server (--keep)
DROP ROLE IF EXISTS metrics_reader;
-- Schemas the examples assume (SKILL.md conventions): data for tables,
-- api for the monitoring functions, app_audit for history tables
CREATE SCHEMA data;
CREATE SCHEMA api;
CREATE SCHEMA app_audit;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE TABLE data.shipments (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    carrier_code text NOT NULL,
    status       text NOT NULL DEFAULT 'created'
);
CREATE INDEX shipments_carrier_code_idx ON data.shipments (carrier_code);
INSERT INTO data.shipments (carrier_code) SELECT (ARRAY['DHL','UPS','GLS'])[1 + g % 3] FROM generate_series(1, 30000) AS g;
ANALYZE data.shipments;

-- Existing application tables the recipes change
CREATE SCHEMA data;
CREATE TABLE data.customers (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL
);
CREATE TABLE data.orders (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL,
    total       numeric(12,2) NOT NULL DEFAULT 0
);
INSERT INTO data.customers (name) SELECT 'Customer ' || g FROM generate_series(1, 100) AS g;
INSERT INTO data.orders (customer_id, total) SELECT 1 + g % 100, g FROM generate_series(1, 3000) AS g;

-- A partitioned table for the partitioned-index recipe
CREATE TABLE data.events (
    id         bigint GENERATED ALWAYS AS IDENTITY,
    created_at timestamptz NOT NULL
) PARTITION BY RANGE (created_at);
CREATE TABLE data.events_2025 PARTITION OF data.events
    FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE data.events_2026 PARTITION OF data.events
    FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
INSERT INTO data.events (created_at)
SELECT timestamptz '2025-01-01' + g * interval '1 hour' FROM generate_series(0, 15000) AS g;

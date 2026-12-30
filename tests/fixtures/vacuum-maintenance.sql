-- The examples assume an application table data.orders with an index on customer_id.
CREATE SCHEMA data;

CREATE TABLE data.orders (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id bigint NOT NULL,
    status text NOT NULL DEFAULT 'new',
    total numeric(12,2) NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX orders_customer_id_idx ON data.orders (customer_id);

INSERT INTO data.orders (customer_id, total)
SELECT g % 500, g FROM generate_series(1, 5000) AS g;
UPDATE data.orders SET status = 'paid' WHERE customer_id % 3 = 0;
DELETE FROM data.orders WHERE customer_id % 10 = 0;

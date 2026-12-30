-- Objects the examples assume but do not create: a small parcel-carrier star
-- schema (see data-warehousing-medallion.md for how such tables are loaded),
-- filled with deterministic generated data for 2025-2026.
CREATE SCHEMA gold;

CREATE TABLE gold.dim_calendar (
    date_key     integer PRIMARY KEY,
    cal_date     date NOT NULL UNIQUE,
    cal_year     smallint NOT NULL,
    cal_quarter  smallint NOT NULL,
    cal_month    smallint NOT NULL,
    iso_year     smallint NOT NULL,
    iso_week     smallint NOT NULL,
    is_weekend   boolean NOT NULL,
    is_month_end boolean NOT NULL
);
INSERT INTO gold.dim_calendar
SELECT to_char(d, 'YYYYMMDD')::integer, d, extract(year FROM d), extract(quarter FROM d),
       extract(month FROM d), extract(isoyear FROM d), extract(week FROM d),
       extract(isodow FROM d) IN (6, 7),
       d = (date_trunc('month', d) + interval '1 month - 1 day')::date
FROM generate_series(date '2025-01-01', date '2026-12-31', interval '1 day') AS g(ts),
     LATERAL (SELECT g.ts::date AS d) AS x;

CREATE TABLE gold.dim_region (
    region_code text PRIMARY KEY,
    region_name text NOT NULL,
    country     text NOT NULL
);
INSERT INTO gold.dim_region VALUES
    ('N', 'North', 'GB'), ('SW', 'South West', 'GB'), ('SE', 'South East', 'GB'), ('SC', 'Scotland', 'GB');

CREATE TABLE gold.dim_depot (
    depot_sk    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    depot_code  text NOT NULL,
    depot_name  text NOT NULL,
    region_code text NOT NULL REFERENCES gold.dim_region,
    is_current  boolean NOT NULL DEFAULT true
);
INSERT INTO gold.dim_depot (depot_code, depot_name, region_code) VALUES
    ('LDS1', 'Leeds Hub', 'N'), ('MAN1', 'Manchester Central', 'N'), ('BRS2', 'Bristol East', 'SW'),
    ('EXE1', 'Exeter', 'SW'), ('LON3', 'London Docklands', 'SE'), ('GLA1', 'Glasgow', 'SC');

CREATE TABLE gold.dim_shipper (
    shipper_sk    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipper_code  text NOT NULL UNIQUE,
    segment       text NOT NULL,
    signed_up_on  date NOT NULL
);
INSERT INTO gold.dim_shipper (shipper_code, segment, signed_up_on)
SELECT 'SH-' || lpad(g::text, 3, '0'),
       (ARRAY['enterprise', 'smb', 'marketplace'])[1 + g % 3],
       date '2025-01-01' + (g * 11) % 600
FROM generate_series(1, 80) AS g;

CREATE TABLE gold.fact_delivery (
    delivery_id        bigint NOT NULL,
    delivered_on       date NOT NULL,
    delivered_date_key integer NOT NULL,
    depot_sk           bigint NOT NULL,
    shipper_sk         bigint NOT NULL,
    service_code       text NOT NULL,
    weight_g           integer NOT NULL,
    charge             numeric(10,2) NOT NULL,
    transit_hours      numeric(6,1) NOT NULL,
    attempts           smallint NOT NULL,
    on_time            boolean NOT NULL
) PARTITION BY RANGE (delivered_on);
CREATE TABLE gold.fact_delivery_2025 PARTITION OF gold.fact_delivery
    FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE gold.fact_delivery_2026 PARTITION OF gold.fact_delivery
    FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');

-- Deterministic pseudo-random values from md5; a shipper only ships after
-- signing up, every fourth shipper leaves after 100 days, every third ships
-- only in odd months, and depot EXE1 (depot_sk 4) never delivers at weekends
INSERT INTO gold.fact_delivery
SELECT g, x.d, to_char(x.d, 'YYYYMMDD')::integer, x.depot, s.shipper_sk,
       (ARRAY['next_day', 'economy', 'same_day'])[1 + x.r3 % 3],
       200 + x.r4 % 9800,
       round(3.5 + (x.r4 % 900) / 100.0, 2),
       6 + x.r5 % 90,
       1 + (x.r3 % 11 = 0)::integer + (x.r5 % 37 = 0)::integer,
       x.r5 % 90 < 60
FROM generate_series(1, 30000) AS g
CROSS JOIN LATERAL (SELECT md5(g::text) AS h) AS m
CROSS JOIN LATERAL (
    SELECT date '2025-01-01' + abs(('x' || substr(m.h, 1, 7))::bit(28)::integer) % 730 AS d,
           1 + abs(('x' || substr(m.h, 8, 7))::bit(28)::integer) % 6  AS depot,
           1 + abs(('x' || substr(m.h, 15, 7))::bit(28)::integer) % 80 AS shipper,
           abs(('x' || substr(m.h, 22, 7))::bit(28)::integer) AS r3,
           abs(('x' || substr(m.h, 26, 7))::bit(28)::integer) AS r4,
           abs(('x' || substr(m.h, 1, 3) || substr(m.h, 29, 4))::bit(28)::integer) AS r5
) AS x
JOIN gold.dim_shipper s ON s.shipper_sk = x.shipper AND x.d >= s.signed_up_on
WHERE NOT (x.depot = 4 AND extract(isodow FROM x.d) IN (6, 7))
  AND (s.shipper_sk % 4 <> 0 OR x.d < s.signed_up_on + 100)
  AND (s.shipper_sk % 3 <> 0 OR extract(month FROM x.d)::integer % 2 = 1);

-- Parcels waiting in each depot at the end of each day (semi-additive)
CREATE TABLE gold.fact_depot_stock (
    snapshot_date_key integer NOT NULL REFERENCES gold.dim_calendar,
    depot_sk          bigint NOT NULL REFERENCES gold.dim_depot,
    parcels_on_hand   integer NOT NULL,
    PRIMARY KEY (snapshot_date_key, depot_sk)
);
INSERT INTO gold.fact_depot_stock
SELECT c.date_key, d.depot_sk, 100 + (c.date_key * d.depot_sk) % 400
FROM gold.dim_calendar c CROSS JOIN gold.dim_depot d
WHERE c.cal_date < date '2026-07-01';

ANALYZE;

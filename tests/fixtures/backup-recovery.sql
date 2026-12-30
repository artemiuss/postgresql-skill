-- The clinic tables the verification and row-recovery examples read
CREATE SCHEMA data;
CREATE TABLE data.patients (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    full_name  text NOT NULL
);
CREATE TABLE data.appointments (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id  bigint NOT NULL REFERENCES data.patients (id),
    starts_at   timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
INSERT INTO data.patients (full_name) VALUES ('Ines'), ('Omar');
INSERT INTO data.appointments (patient_id, starts_at)
SELECT 1 + g % 2, now() + g * interval '1 day' FROM generate_series(1, 20) AS g;

-- Schemas (SKILL.md conventions) and the library tables the examples read
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;
CREATE TABLE data.members (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    full_name text NOT NULL,
    email     text NOT NULL
);
CREATE TABLE data.loans (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    member_id   bigint NOT NULL,
    book_id     bigint NOT NULL,
    borrowed_at timestamptz NOT NULL DEFAULT now(),
    due_on      date NOT NULL DEFAULT current_date + 21,
    returned_at timestamptz,
    fine_cents  integer NOT NULL DEFAULT 0
);
INSERT INTO data.members (full_name, email) VALUES ('Ada', 'ada@example.org'), ('Brian', 'brian@example.org'), ('Chen', 'chen@example.org');
INSERT INTO data.loans (member_id, book_id) SELECT 1 + g % 3, g FROM generate_series(1, 100) AS g;

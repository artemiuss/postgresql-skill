-- The code under test: an event-ticketing schema (SKILL.md conventions).
-- testing-patterns.md describes these objects in prose and only shows tests.
CREATE SCHEMA data;
CREATE SCHEMA private;
CREATE SCHEMA api;
DO $$ BEGIN CREATE ROLE ticket_app NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$;  -- idempotent: roles are cluster-wide

CREATE TABLE data.events (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title      text        NOT NULL,
    starts_at  timestamptz NOT NULL,
    capacity   integer     NOT NULL CHECK (capacity > 0)
);
CREATE TABLE data.bookings (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id       bigint      NOT NULL REFERENCES data.events (id),
    attendee_email text        NOT NULL CHECK (attendee_email LIKE '%_@_%'),
    seats          integer     NOT NULL CHECK (seats BETWEEN 1 AND 10),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, attendee_email)
);
CREATE INDEX bookings_event_id_idx ON data.bookings (event_id);

CREATE FUNCTION private.set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END;
$$;
CREATE TRIGGER bookings_bu_trg BEFORE UPDATE ON data.bookings
    FOR EACH ROW EXECUTE FUNCTION private.set_updated_at();

-- Books seats; raises U7001 for an unknown event and U7002 'event % is sold out'
CREATE FUNCTION api.book_seats(in_event_id bigint, in_email text, in_seats integer)
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = data, pg_temp
AS $$
DECLARE
    l_capacity integer;
    l_taken    integer;
    l_id       bigint;
BEGIN
    SELECT capacity INTO l_capacity FROM data.events WHERE id = in_event_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'event % does not exist', in_event_id USING ERRCODE = 'U7001';
    END IF;
    SELECT coalesce(sum(seats), 0) INTO l_taken FROM data.bookings WHERE event_id = in_event_id;
    IF l_taken + in_seats > l_capacity THEN
        RAISE EXCEPTION 'event % is sold out', in_event_id USING ERRCODE = 'U7002';
    END IF;
    INSERT INTO data.bookings (event_id, attendee_email, seats)
    VALUES (in_event_id, lower(in_email), in_seats)
    RETURNING id INTO l_id;
    RETURN l_id;
END;
$$;
REVOKE EXECUTE ON FUNCTION api.book_seats(bigint, text, integer) FROM PUBLIC;
GRANT USAGE ON SCHEMA api TO ticket_app;
GRANT EXECUTE ON FUNCTION api.book_seats(bigint, text, integer) TO ticket_app;

CREATE EXTENSION IF NOT EXISTS pgtap;

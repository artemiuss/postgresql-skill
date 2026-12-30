-- Objects the examples assume but do not create
CREATE SCHEMA data;
-- The example creates this cluster-wide role; allow reruns on one server
DROP ROLE IF EXISTS streamer;
SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE slot_name = 'standby_b';

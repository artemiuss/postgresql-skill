-- The examples create these cluster-wide roles; allow reruns on one server (--keep)
DROP ROLE IF EXISTS etl_loader, bi_reader, dwh_owner;

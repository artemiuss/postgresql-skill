-- Objects the examples assume but do not create
CREATE SCHEMA private;
CREATE SCHEMA api;
CREATE SCHEMA data;
-- The examples create these cluster-wide roles; allow reruns on one server
DROP ROLE IF EXISTS web_gateway, shop_clerk, shop_manager, shop_api, shop_reports;

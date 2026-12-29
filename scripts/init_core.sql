-- 在已有 platform 和 ma_service 的专用库中执行一次。使用 psql -1 -v ON_ERROR_STOP=1。
CREATE SCHEMA core;
REVOKE ALL ON SCHEMA core FROM PUBLIC;
SET LOCAL search_path = core, pg_catalog;
\ir core.sql
GRANT USAGE ON SCHEMA core TO ma_service;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA core TO ma_service;
GRANT UPDATE ON core.scene_archives, core.scene_documents, core.agendas, core.deliveries TO ma_service;
GRANT DELETE ON core.scene_documents, core.deliveries TO ma_service;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA core TO ma_service;

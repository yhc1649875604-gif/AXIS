-- 仅连接已批准的隔离开发目标库，先确认连接信息和迁移目标。
BEGIN READ ONLY;
SELECT current_database() AS database_name, current_setting('server_version_num') AS server_version_num;

SELECT attname AS column_name, format_type(atttypid, atttypmod) AS data_type,
       attnotnull AS required, col_description(attrelid, attnum) AS description
FROM pg_attribute
WHERE attrelid = 'agent.agent_runs'::regclass AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;

SELECT obj_description('agent.agent_runs'::regclass, 'pg_class') AS table_description;

SELECT conname AS constraint_name, convalidated AS validated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = 'agent.agent_runs'::regclass ORDER BY conname;

SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = 'agent' AND tablename = 'agent_runs' ORDER BY indexname;

SELECT tgname AS trigger_name, tgenabled AS enabled, pg_get_triggerdef(oid) AS definition
FROM pg_trigger WHERE tgrelid = 'agent.agent_runs'::regclass AND NOT tgisinternal ORDER BY tgname;

SELECT protocol_version, status, count(*) AS rows
FROM agent.agent_runs GROUP BY protocol_version, status ORDER BY protocol_version, status;

SELECT count(*) AS unexpected_active_orphans
FROM agent.agent_runs WHERE finished_at IS NULL AND conversation_id IS NULL;
COMMIT;

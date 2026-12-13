-- 迁移前后通用，只读检查；不输出业务行、快照、消息或凭证。
BEGIN READ ONLY;
SELECT current_database() AS database_name, current_user AS connected_role,
       current_setting('port') AS port, current_setting('server_version_num') AS postgres_version;
SELECT to_regclass('agent.run_events') AS event_table,
       to_regclass('agent.run_executions') AS execution_ledger,
       to_regclass('agent_checkpoint.checkpoint_migrations') AS checkpoint_ledger;
SELECT count(*) FILTER (WHERE status IN ('pending','running','waiting','paused')) AS active_runs
FROM agent.agent_runs;
SELECT attname AS column_name, format_type(atttypid, atttypmod) AS column_type,
       attnotnull AS required, col_description(attrelid, attnum) AS chinese_description
FROM pg_attribute
WHERE attnum > 0 AND NOT attisdropped AND (
    attrelid = to_regclass('agent.run_events') OR
    (attrelid = 'agent.agent_runs'::regclass AND attname = 'last_event_seq')
)
ORDER BY attrelid, attnum;
SELECT obj_description(to_regclass('agent.run_events'), 'pg_class') AS events_chinese_description;
SELECT conname, convalidated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid = to_regclass('agent.run_events') OR
    (conrelid = 'agent.agent_runs'::regclass AND conname = 'ck_agent_runs_last_event_seq')
ORDER BY conname;
SELECT indexrelid::regclass AS index_name, indisready, indisvalid, pg_get_indexdef(indexrelid) AS definition
FROM pg_index WHERE indrelid = to_regclass('agent.run_events') ORDER BY indexrelid;
COMMIT;

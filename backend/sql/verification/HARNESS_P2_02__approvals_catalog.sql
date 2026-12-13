-- 迁移前后只读核对。执行变更前应另完成 pg_dump 和实际恢复演练。
BEGIN READ ONLY;

SELECT current_database() AS database_name, current_user AS effective_role,
       session_user AS login_role, inet_server_addr() AS host,
       current_setting('port') AS configured_port;

SELECT to_regclass('agent.agent_runs') AS runs, to_regclass('agent.run_requests') AS requests,
       to_regclass('agent.run_executions') AS executions,
       to_regclass('agent_checkpoint.checkpoints') AS checkpoints,
       to_regclass('agent.approvals') AS approvals;

SELECT status, count(*) FROM agent.agent_runs
WHERE status IN ('pending', 'running', 'waiting', 'paused') GROUP BY status;

SELECT pid, state, application_name FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend';

SELECT obj_description(to_regclass('agent.approvals')) AS table_comment;

SELECT attname, format_type(atttypid, atttypmod) AS data_type, attnotnull AS required,
       col_description(attrelid, attnum) AS chinese_description
FROM pg_attribute WHERE attrelid = to_regclass('agent.approvals') AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;

SELECT conname, convalidated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = to_regclass('agent.approvals') ORDER BY conname;

SELECT indexrelid::regclass, indisvalid, pg_get_indexdef(indexrelid) AS definition
FROM pg_index WHERE indrelid = to_regclass('agent.approvals') ORDER BY indexrelid::regclass::text;

COMMIT;

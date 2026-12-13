-- 在目标隔离开发库执行，只读。暂停所有开发执行进程。
BEGIN READ ONLY;
SELECT current_database() AS database_name, current_user AS connected_role,
       inet_server_addr() AS server_address, current_setting('port') AS port,
       current_setting('listen_addresses') AS listen_addresses,
       current_setting('server_version_num') AS server_version_num;

SELECT to_regclass('agent.agent_runs') AS run_table,
       to_regclass('agent.run_executions') IS NULL AS execution_table_absent;

SELECT attname, format_type(atttypid, atttypmod), attnotnull, col_description(attrelid, attnum)
FROM pg_attribute WHERE attrelid = to_regclass('agent.agent_runs') AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;

SELECT conname, convalidated, pg_get_constraintdef(oid)
FROM pg_constraint WHERE conrelid = to_regclass('agent.agent_runs') ORDER BY conname;

SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = 'agent' AND tablename = 'agent_runs' ORDER BY indexname;

SELECT protocol_version, status, count(*) FROM agent.agent_runs
GROUP BY protocol_version, status ORDER BY protocol_version, status;

SELECT count(*) AS active_run_count FROM agent.agent_runs
WHERE status IN ('pending', 'running', 'waiting', 'paused');

SELECT count(*) AS other_client_connections FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend';
COMMIT;

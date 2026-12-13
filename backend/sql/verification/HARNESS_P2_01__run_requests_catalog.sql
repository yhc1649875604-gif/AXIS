BEGIN READ ONLY;

SELECT current_database() AS database_name, session_user, current_user,
       current_setting('server_version') AS server_version,
       inet_server_addr() AS tcp_address, current_setting('port') AS server_port;

SELECT protocol_version, status, count(*) FROM agent.agent_runs GROUP BY 1, 2 ORDER BY 1, 2;
SELECT count(*) AS other_clients FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend';

SELECT c.relname, obj_description(c.oid) AS chinese_description
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'agent'
  AND c.relname IN ('conversations', 'messages', 'agent_runs', 'run_executions', 'run_events', 'run_requests')
ORDER BY c.relname;

SELECT a.attnum, a.attname, format_type(a.atttypid, a.atttypmod) AS data_type,
       a.attnotnull, a.attidentity, pg_get_expr(d.adbin, d.adrelid) AS default_expression,
       col_description(c.oid, a.attnum) AS chinese_description
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE n.nspname = 'agent' AND c.relname = 'run_requests' AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;

SELECT c.relname, x.conname, x.convalidated, pg_get_constraintdef(x.oid) AS definition
FROM pg_constraint x JOIN pg_class c ON x.conrelid = c.oid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'agent' AND c.relname IN ('conversations', 'messages', 'agent_runs', 'run_requests')
ORDER BY c.relname, x.conname;

SELECT tablename, indexname, indexdef FROM pg_indexes
WHERE schemaname = 'agent' AND tablename IN ('conversations', 'messages', 'agent_runs', 'run_requests')
ORDER BY tablename, indexname;

COMMIT;

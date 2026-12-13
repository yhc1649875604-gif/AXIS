BEGIN TRANSACTION READ ONLY;
SELECT inet_server_addr() AS server_address, inet_server_port() AS server_port,
       current_database() AS database, current_user AS role,
       system_identifier, current_setting('server_version') AS version
FROM pg_control_system();

SELECT c.relname AS table_name, obj_description(c.oid, 'pg_class') AS description,
       count(a.attnum) AS column_count,
       count(a.attnum) FILTER (WHERE nullif(btrim(col_description(c.oid, a.attnum)), '') IS NULL) AS missing_column_descriptions
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE n.nspname = 'agent' AND c.relname IN ('agent_runs', 'client_devices', 'user_extensions')
GROUP BY c.oid, c.relname
ORDER BY c.relname;

SELECT c.relname AS table_name, a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS type, NOT a.attnotnull AS nullable,
       col_description(c.oid, a.attnum) AS description
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE n.nspname = 'agent' AND (c.relname IN ('client_devices', 'user_extensions')
    OR (c.relname = 'agent_runs' AND a.attname = 'workspace_state'))
ORDER BY c.relname, a.attnum;

SELECT c.relname AS table_name, con.conname, con.convalidated,
       pg_get_constraintdef(con.oid) AS definition
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
WHERE c.oid IN (to_regclass('agent.client_devices'), to_regclass('agent.user_extensions'))
   OR (c.oid = to_regclass('agent.agent_runs') AND con.conname = 'ck_agent_runs_workspace_state')
ORDER BY c.relname, con.conname;

SELECT t.tgname, t.tgenabled, pg_get_triggerdef(t.oid), md5(p.prosrc) AS guard_md5
FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
WHERE t.tgrelid = to_regclass('agent.agent_runs')
  AND p.oid = to_regprocedure('agent.guard_harness_run_write()')
ORDER BY t.tgname;
ROLLBACK;

BEGIN READ ONLY;
SELECT current_database() AS database_name, current_user, current_setting('server_version_num') AS server_version_num;

SELECT to_regclass('agent.run_executions') AS execution_table,
       obj_description(to_regclass('agent.run_executions'), 'pg_class') AS table_description;

SELECT attname, format_type(atttypid, atttypmod), attnotnull, col_description(attrelid, attnum)
FROM pg_attribute WHERE attrelid = to_regclass('agent.run_executions') AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;

SELECT conname, convalidated, pg_get_constraintdef(oid)
FROM pg_constraint WHERE conrelid = to_regclass('agent.run_executions') ORDER BY conname;

SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = 'agent' AND tablename = 'run_executions' ORDER BY indexname;
COMMIT;

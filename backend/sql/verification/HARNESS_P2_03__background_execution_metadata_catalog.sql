-- 只读：迁移前后均可运行，核验真实结构和占用，不输出参数或业务正文。
BEGIN READ ONLY;
SELECT current_database(), current_user, inet_server_addr(), inet_server_port();
SELECT a.attname AS column_name, format_type(a.atttypid, a.atttypmod) AS data_type,
       a.attnotnull, col_description(a.attrelid, a.attnum) AS description
FROM pg_attribute a
WHERE a.attrelid = 'agent.run_executions'::regclass AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum;
SELECT conname, convalidated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = 'agent.run_executions'::regclass ORDER BY conname;
SELECT indexrelid::regclass AS index_name, indisvalid, pg_get_indexdef(indexrelid) AS definition
FROM pg_index WHERE indrelid = 'agent.run_executions'::regclass ORDER BY indexrelid::regclass::text;
SELECT obj_description('agent.run_executions'::regclass) AS table_description;
SELECT status, count(*) FROM agent.run_executions GROUP BY status ORDER BY status;
COMMIT;

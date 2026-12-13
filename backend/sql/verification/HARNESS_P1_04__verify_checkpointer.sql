BEGIN READ ONLY;
SELECT current_database() AS database_name, current_user AS connected_role,
       current_setting('port') AS port, current_setting('server_version_num') AS server_version_num;
SELECT v FROM agent_checkpoint.checkpoint_migrations ORDER BY v;
SELECT c.relname AS table_name, a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS column_type,
       obj_description(c.oid, 'pg_class') AS table_description,
       col_description(c.oid, a.attnum) AS column_description
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE n.nspname = 'agent_checkpoint' AND c.relkind = 'r'
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY c.relname, a.attnum;
SELECT c.relname AS index_name, i.indisvalid, pg_get_indexdef(i.indexrelid) AS definition
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'agent_checkpoint' ORDER BY c.relname;
COMMIT;

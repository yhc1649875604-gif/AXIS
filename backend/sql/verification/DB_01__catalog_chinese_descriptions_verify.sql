-- 只读检查实际项目 Schema。缺项会返回对象名，完整时第二个结果集为零行。
BEGIN READ ONLY;

WITH scoped AS (
    SELECT c.oid, n.nspname AS schema_name, c.relname AS table_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'f')
      AND ((n.nspname = 'agent' AND c.relname NOT IN ('index_test', 'test'))
        OR n.nspname = 'agent_checkpoint')
)
SELECT current_database() AS database_name, schema_name, count(*) AS tables_checked
FROM scoped
GROUP BY schema_name
ORDER BY schema_name;

WITH scoped AS (
    SELECT c.oid, n.nspname AS schema_name, c.relname AS table_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'f')
      AND ((n.nspname = 'agent' AND c.relname NOT IN ('index_test', 'test'))
        OR n.nspname = 'agent_checkpoint')
), described AS (
    SELECT schema_name, table_name, NULL::name AS column_name,
           obj_description(oid, 'pg_class') AS description
    FROM scoped
    UNION ALL
    SELECT s.schema_name, s.table_name, a.attname,
           col_description(s.oid, a.attnum)
    FROM scoped s
    JOIN pg_attribute a ON a.attrelid = s.oid
    WHERE a.attnum > 0 AND NOT a.attisdropped
)
SELECT schema_name, table_name, column_name, description
FROM described
WHERE description IS NULL OR description !~ '[一-鿿]'
ORDER BY schema_name, table_name, column_name NULLS FIRST;

COMMIT;

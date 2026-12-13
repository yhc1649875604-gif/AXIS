-- 只读核验。与两份冻结专项逐列对照，由执行人保存结果。
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog;

SELECT c.relname AS table_name, count(a.attnum) AS column_count,
       obj_description(c.oid, 'pg_class') AS table_comment
FROM pg_class AS c
JOIN pg_attribute AS a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE c.oid IN (to_regclass('agent.knowledge_bases'), to_regclass('agent.knowledge_base_documents'))
GROUP BY c.oid, c.relname
ORDER BY c.relname;

SELECT a.attrelid::regclass AS table_name, a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS column_type,
       a.attnotnull,
       pg_get_expr(d.adbin, d.adrelid) AS default_expression,
       col_description(a.attrelid, a.attnum) AS column_comment
FROM pg_attribute AS a
LEFT JOIN pg_attrdef AS d ON (d.adrelid, d.adnum) = (a.attrelid, a.attnum)
WHERE a.attrelid IN (to_regclass('agent.knowledge_bases'), to_regclass('agent.knowledge_base_documents'))
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attrelid::regclass::text, a.attnum;

SELECT conrelid::regclass AS table_name, conname, contype,
       convalidated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid IN (to_regclass('agent.knowledge_bases'), to_regclass('agent.knowledge_base_documents'))
ORDER BY conrelid::regclass::text, conname;

SELECT indrelid::regclass AS table_name, indexrelid::regclass AS index_name,
       indisvalid, pg_get_indexdef(indexrelid) AS definition
FROM pg_index
WHERE indrelid IN (to_regclass('agent.knowledge_bases'), to_regclass('agent.knowledge_base_documents'))
ORDER BY indrelid::regclass::text, indexrelid::regclass::text;

COMMIT;

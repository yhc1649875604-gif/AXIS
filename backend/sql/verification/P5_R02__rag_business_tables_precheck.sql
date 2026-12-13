-- DataGrip 只读预检。运行角色、迁移角色、实际库和恢复点由审批记录确认。
BEGIN READ ONLY;

SELECT current_database() AS target_database,
       current_user AS migration_role,
       current_setting('server_version') AS server_version,
       to_regnamespace('agent') IS NOT NULL AS agent_schema_exists,
       has_schema_privilege(current_user, to_regnamespace('agent'), 'CREATE') AS can_create,
       to_regclass('agent.knowledge_bases') AS existing_knowledge_bases,
       to_regclass('agent.knowledge_base_documents') AS existing_documents;

-- 预期 users.id bigint、assets.id uuid，均为单列主键。
SELECT a.attrelid::regclass AS target_relation,
       a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS column_type,
       EXISTS (
           SELECT 1 FROM pg_constraint AS c
           WHERE c.conrelid = a.attrelid AND c.contype = 'p'
             AND c.conkey = ARRAY[a.attnum]
       ) AS single_column_primary_key,
       has_column_privilege(current_user, a.attrelid, a.attnum, 'REFERENCES') AS can_reference
FROM pg_attribute AS a
WHERE a.attrelid IN (to_regclass('agent.users'), to_regclass('agent.assets'))
  AND a.attname = 'id' AND NOT a.attisdropped
ORDER BY a.attrelid::regclass::text;

COMMIT;

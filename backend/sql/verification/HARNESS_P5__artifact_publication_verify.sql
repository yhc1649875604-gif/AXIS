BEGIN READ ONLY;
SELECT current_database(), current_user, current_setting('transaction_read_only'),
       (SELECT system_identifier FROM pg_control_system()) AS system_identifier;
SELECT obj_description('agent.artifacts'::regclass, 'pg_class') AS table_comment;
SELECT attname, format_type(atttypid, atttypmod) AS field_type, attnotnull,
       col_description(attrelid, attnum) AS field_comment
FROM pg_attribute
WHERE attrelid = 'agent.artifacts'::regclass AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;
SELECT conname, convalidated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = 'agent.artifacts'::regclass ORDER BY conname;
SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = 'agent' AND tablename = 'artifacts' ORDER BY indexname;
COMMIT;

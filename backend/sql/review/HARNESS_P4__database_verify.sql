-- P4 审核 SQL 正式执行后，以只读方式核查实际目标目录和存量摘要。
BEGIN READ ONLY;
SELECT current_database(), current_user, inet_server_addr(), inet_server_port();
SELECT system_identifier FROM pg_control_system();
SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns
WHERE table_schema='agent' AND table_name IN ('shared_chat_memories','user_memories',
    'static_subagents','agent_runs','run_requests','approvals','knowledge_bases','knowledge_base_documents')
ORDER BY table_name, ordinal_position;
SELECT conrelid::regclass, conname, pg_get_constraintdef(oid) FROM pg_constraint
WHERE conrelid IN ('agent.shared_chat_memories'::regclass,'agent.user_memories'::regclass,
    'agent.static_subagents'::regclass,'agent.agent_runs'::regclass,'agent.run_requests'::regclass,
    'agent.approvals'::regclass,'agent.conversations'::regclass,'agent.knowledge_bases'::regclass,
    'agent.knowledge_base_documents'::regclass) ORDER BY 1,2;
-- D01：应仅有一项符合字段组合的非部分唯一索引，且为原 btree 索引。
SELECT idx.relname AS index_name, am.amname AS access_method,
    i.indisunique, i.indisvalid, i.indisready, i.indislive, i.indimmediate,
    i.indpred IS NULL AS non_partial, i.indexprs IS NULL AS plain_columns,
    i.indnkeyatts, i.indnatts, k1.attname AS first_key, k2.attname AS second_key,
    count(*) OVER () AS matching_unique_indexes, pg_get_indexdef(i.indexrelid) AS index_definition
FROM pg_index i
JOIN pg_class idx ON idx.oid = i.indexrelid
JOIN pg_am am ON am.oid = idx.relam
JOIN pg_attribute k1 ON k1.attrelid = i.indrelid AND k1.attnum = i.indkey[0]
JOIN pg_attribute k2 ON k2.attrelid = i.indrelid AND k2.attnum = i.indkey[1]
WHERE i.indrelid = 'agent.conversations'::regclass
  AND i.indisunique AND i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts = 2
  AND NOT k1.attisdropped AND NOT k2.attisdropped
  AND ((k1.attname = 'id' AND k2.attname = 'user_id')
      OR (k1.attname = 'user_id' AND k2.attname = 'id'))
ORDER BY idx.relname;
-- D01：应返回一条已验证的复合归属外键，且直接引用 P3 原唯一索引。
SELECT conname, convalidated, conindid::regclass AS referenced_index,
    pg_get_constraintdef(oid) AS foreign_key_definition
FROM pg_constraint
WHERE conrelid = 'agent.shared_chat_memories'::regclass
  AND conname = 'shared_memory_owner_fk' AND contype = 'f';
SELECT count(*) AS libraries FROM agent.knowledge_bases;
SELECT status,count(*) FROM agent.knowledge_base_documents GROUP BY status;
SELECT count(*) AS tables_missing_chinese FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname IN ('agent','agent_checkpoint') AND c.relkind IN ('r','p')
AND (obj_description(c.oid,'pg_class') IS NULL OR obj_description(c.oid,'pg_class') !~ '[一-龥]');
SELECT count(*) AS fields_missing_chinese FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_attribute a ON a.attrelid=c.oid
WHERE n.nspname IN ('agent','agent_checkpoint') AND c.relkind IN ('r','p')
AND a.attnum>0 AND NOT a.attisdropped
AND (col_description(c.oid,a.attnum) IS NULL OR col_description(c.oid,a.attnum) !~ '[一-龥]');
COMMIT;

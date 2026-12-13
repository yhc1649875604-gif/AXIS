-- P4 只读前置核查；任何目标或关键存量变化均重新审核。
BEGIN READ ONLY;
SELECT current_database(), current_user, inet_server_addr(), inet_server_port();
SELECT system_identifier FROM pg_control_system();
SELECT table_schema, table_name FROM information_schema.tables
WHERE table_schema IN ('agent', 'agent_checkpoint') ORDER BY 1, 2;
SELECT conrelid::regclass, conname, pg_get_constraintdef(oid)
FROM pg_constraint WHERE conrelid IN ('agent.conversations'::regclass,
    'agent.knowledge_bases'::regclass, 'agent.knowledge_base_documents'::regclass)
ORDER BY 1, 2;
SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'agent'
AND tablename IN ('conversations','knowledge_bases') ORDER BY 1;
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
SELECT status, count(*) FROM agent.agent_runs GROUP BY status ORDER BY status;
SELECT count(*) AS child_runs FROM agent.agent_runs WHERE parent_run_id IS NOT NULL;
SELECT kind, status, count(*) FROM agent.run_requests GROUP BY kind, status ORDER BY 1,2;
SELECT request_kind, status, count(*) FROM agent.approvals GROUP BY request_kind, status ORDER BY 1,2;
SELECT count(*) AS all_libraries, count(*) FILTER (WHERE cardinality(shared_user_ids)>0) AS nonempty_shares FROM agent.knowledge_bases;
SELECT status, count(*) FROM agent.knowledge_base_documents GROUP BY status ORDER BY status;
SELECT count(*) AS orphan_conversations FROM agent.conversations c LEFT JOIN agent.users u ON u.id=c.user_id WHERE u.id IS NULL;
SELECT schemaname, sequencename, increment_by, cache_size, cycle FROM pg_sequences
WHERE schemaname='agent' AND sequencename='messages_id_seq';
COMMIT;

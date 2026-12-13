-- 使用审核目标的只读查询。旧服务停止及外部操作核查另行取得证据。
BEGIN READ ONLY;
SELECT current_database() AS database_name, current_setting('server_version_num') AS server_version_num;

SELECT attname AS column_name, format_type(atttypid, atttypmod) AS data_type,
       attnotnull AS required, col_description(attrelid, attnum) AS description
FROM pg_attribute
WHERE attrelid = 'agent.agent_runs'::regclass AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;

SELECT conname AS constraint_name, convalidated AS validated, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = 'agent.agent_runs'::regclass ORDER BY conname;

SELECT indexname, indexdef FROM pg_indexes
WHERE schemaname = 'agent' AND tablename = 'agent_runs' ORDER BY indexname;

SELECT status, count(*) AS rows, count(*) FILTER (WHERE lease_expires_at > clock_timestamp()) AS active_leases
FROM agent.agent_runs GROUP BY status ORDER BY status;

SELECT count(*) FILTER (WHERE request.role IS DISTINCT FROM 'user') AS wrong_request_role,
       count(*) FILTER (WHERE run.assistant_message_id IS NOT NULL AND reply.role IS DISTINCT FROM 'assistant') AS wrong_reply_role
FROM agent.agent_runs AS run
LEFT JOIN agent.messages AS request ON request.id = run.user_message_id AND request.conversation_id = run.conversation_id
LEFT JOIN agent.messages AS reply ON reply.id = run.assistant_message_id AND reply.conversation_id = run.conversation_id;
COMMIT;

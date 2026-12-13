-- DataGrip 只读预检。先确认目标环境、会话复合唯一键以及是否已有共享协议。
SELECT current_database() AS database_name,
       current_setting('server_version_num') AS version,
       to_regclass('agent.chat_context_summaries') AS old_memory,
       to_regclass('agent.shared_chat_memories') AS shared_memory,
       to_regclass('agent.messages') AS business_messages;
SELECT indexrelid::regclass, pg_get_indexdef(indexrelid)
FROM pg_index WHERE indrelid = 'agent.conversations'::regclass AND indisunique;

-- 仅在旧表存在时单独执行以下语句。只显示计数，旧水位不用于自动合并。
-- SELECT algorithm_version, count(*), count(DISTINCT conversation_id)
-- FROM agent.chat_context_summaries GROUP BY algorithm_version ORDER BY algorithm_version;

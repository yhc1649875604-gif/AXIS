SELECT to_regclass('agent.chat_context_summaries') AS old_memory,
       to_regclass('agent.shared_chat_memories') AS shared_memory;
SELECT conname, convalidated, pg_get_constraintdef(oid)
FROM pg_constraint WHERE conrelid = 'agent.shared_chat_memories'::regclass ORDER BY conname;
SELECT protocol_version, count(*) AS rows, count(summary) AS complete_summaries,
       count(partial_message_id) AS partial_messages, count(lease_until) AS claimed
FROM agent.shared_chat_memories GROUP BY protocol_version;

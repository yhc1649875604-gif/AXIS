BEGIN;
SET LOCAL lock_timeout = '5s';

-- 新协议按正式消息重建。旧表可能未部署，或含不连续的按模型摘要，保留原状。
CREATE TABLE agent.shared_chat_memories (
    conversation_id bigint NOT NULL,
    user_id bigint NOT NULL,
    protocol_version smallint NOT NULL CHECK (protocol_version > 0),
    covered_message_id bigint NOT NULL DEFAULT 0 CHECK (covered_message_id >= 0),
    summary jsonb,
    summary_model_id varchar(64),
    partial_message_id bigint,
    partial_offset integer NOT NULL DEFAULT 0,
    partial_summary jsonb,
    batch_hash varchar(64),
    generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0),
    attempts smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
    lease_until timestamptz,
    retry_after timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (conversation_id, user_id, protocol_version),
    CONSTRAINT shared_memory_owner_fk FOREIGN KEY (conversation_id, user_id)
        REFERENCES agent.conversations (id, user_id) ON DELETE CASCADE,
    CONSTRAINT shared_memory_summary_ck CHECK (
        (covered_message_id = 0 AND summary IS NULL AND summary_model_id IS NULL)
        OR (covered_message_id > 0 AND summary IS NOT NULL AND summary_model_id IS NOT NULL
            AND jsonb_typeof(summary) = 'object' AND octet_length(summary::text) <= 8192)
    ),
    CONSTRAINT shared_memory_partial_ck CHECK (
        (partial_message_id IS NULL AND partial_offset = 0 AND partial_summary IS NULL)
        OR (partial_message_id IS NOT NULL AND partial_message_id > covered_message_id
            AND partial_offset > 0 AND partial_summary IS NOT NULL
            AND jsonb_typeof(partial_summary) = 'object' AND octet_length(partial_summary::text) <= 8192)
    ),
    CONSTRAINT shared_memory_lease_ck CHECK (
        (batch_hash IS NOT NULL OR (attempts = 0 AND lease_until IS NULL AND retry_after IS NULL))
        AND (lease_until IS NULL OR retry_after IS NULL)
    )
);

COMMENT ON TABLE agent.shared_chat_memories IS '同一用户会话按协议共享的派生摘要、分块进度和摘要租约';
COMMENT ON COLUMN agent.shared_chat_memories.conversation_id IS '所属业务会话 ID';
COMMENT ON COLUMN agent.shared_chat_memories.user_id IS '所属用户，受复合会话外键约束';
COMMENT ON COLUMN agent.shared_chat_memories.protocol_version IS '共享摘要协议版本';
COMMENT ON COLUMN agent.shared_chat_memories.covered_message_id IS '最近完整处理的正式消息 ID，0 表示未覆盖';
COMMENT ON COLUMN agent.shared_chat_memories.summary IS '仅用于模型上下文的有效结构化摘要';
COMMENT ON COLUMN agent.shared_chat_memories.summary_model_id IS '生成有效摘要所用的 Provider 模型 ID，仅用于审计';
COMMENT ON COLUMN agent.shared_chat_memories.partial_message_id IS '正在分块处理但尚未覆盖的正式消息 ID';
COMMENT ON COLUMN agent.shared_chat_memories.partial_offset IS '已处理的 Unicode 字符数';
COMMENT ON COLUMN agent.shared_chat_memories.partial_summary IS '分块候选摘要，整条消息完成前不得注入聊天';
COMMENT ON COLUMN agent.shared_chat_memories.batch_hash IS '包含作用域、水位和输入内容的摘要批次身份';
COMMENT ON COLUMN agent.shared_chat_memories.generation IS '每次重新领取递增的隔离代次';
COMMENT ON COLUMN agent.shared_chat_memories.attempts IS '本次重试周期已预留的模型请求数';
COMMENT ON COLUMN agent.shared_chat_memories.lease_until IS '执行租约到期时间，过期后可重新领取';
COMMENT ON COLUMN agent.shared_chat_memories.retry_after IS '本批失败冷却截止时间';
COMMENT ON COLUMN agent.shared_chat_memories.updated_at IS '状态最近变更时间';
COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE agent.chat_context_summaries (
    conversation_id bigint NOT NULL,
    user_id bigint NOT NULL,
    model_id varchar(64) NOT NULL,
    algorithm_version smallint NOT NULL,
    covered_message_id bigint NOT NULL,
    summary text NOT NULL CHECK (octet_length(summary) <= 2048),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (conversation_id, model_id, algorithm_version),
    CONSTRAINT fk_chat_context_summary_owner
        FOREIGN KEY (conversation_id, user_id)
        REFERENCES agent.conversations (id, user_id) ON DELETE CASCADE
);

COMMENT ON TABLE agent.chat_context_summaries IS '以正式历史为输入的可重建派生摘要，与会话一同清理';
COMMENT ON COLUMN agent.chat_context_summaries.conversation_id IS '所属会话 ID';
COMMENT ON COLUMN agent.chat_context_summaries.user_id IS '所属用户 ID，用复合外键约束';
COMMENT ON COLUMN agent.chat_context_summaries.model_id IS '摘要适用的平台模型 ID';
COMMENT ON COLUMN agent.chat_context_summaries.algorithm_version IS '摘要算法版本';
COMMENT ON COLUMN agent.chat_context_summaries.covered_message_id IS '最近纳入摘要的正式消息 ID';
COMMENT ON COLUMN agent.chat_context_summaries.summary IS '有界的历史摘录，按非可信上下文输入模型';
COMMENT ON COLUMN agent.chat_context_summaries.updated_at IS '摘要最后更新时间';

COMMIT;

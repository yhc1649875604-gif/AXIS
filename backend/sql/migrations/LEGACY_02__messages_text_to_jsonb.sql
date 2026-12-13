-- 恢复 DataGrip 历史中的单 TEXT 列升级路径。仅适用于经审核的旧版消息表。
-- 双列、已升级或其他结构需另行对账。上线前备份并核对代表性旧数据。
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns WHERE table_schema='agent'
        AND table_name='messages' AND column_name='content'
        AND data_type='text' AND is_nullable='NO'
    ) OR EXISTS (
        SELECT 1 FROM information_schema.columns WHERE table_schema='agent'
        AND table_name='messages' AND column_name='content_blocks'
    ) THEN
        RAISE EXCEPTION 'Expected the legacy single TEXT message column';
    END IF;
END $$;

ALTER TABLE agent.messages
    DROP CONSTRAINT ck_messages_content;
ALTER TABLE agent.messages
    RENAME COLUMN content TO content_blocks;
ALTER TABLE agent.messages
    ALTER COLUMN content_blocks TYPE JSONB
    USING jsonb_build_array(
        jsonb_build_object(
            'type', 'text',
            'text', content_blocks
        )
    );
ALTER TABLE agent.messages
    ADD CONSTRAINT ck_messages_content_blocks_array
    CHECK (jsonb_typeof(content_blocks) = 'array');
COMMENT ON TABLE agent.messages IS
'会话消息表，使用 Content Blocks 统一存储结构化多模态消息内容';
COMMENT ON COLUMN agent.messages.id IS
'消息唯一标识，主键';
COMMENT ON COLUMN agent.messages.conversation_id IS
'所属会话ID，用于关联消息与会话';
COMMENT ON COLUMN agent.messages.role IS '业务消息发送方；user 为用户，assistant 为模型助手。';
COMMENT ON COLUMN agent.messages.content_blocks IS
'多模态消息内容块，JSONB数组，支持文本、图片、音频、视频、文件等内容，媒体资源通过asset_id引用';
COMMENT ON COLUMN agent.messages.created_at IS
'消息创建时间，包含时区信息';
COMMIT;

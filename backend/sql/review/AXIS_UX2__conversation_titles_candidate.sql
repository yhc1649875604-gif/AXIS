-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- AXIS 会话标题 独立审核候选。目标实例须人工批准本文件及 SHA-256 后执行。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION 'AXIS 会话标题 目标实例、数据库或执行角色不匹配';
    END IF;
END;
$$;

CREATE TABLE agent.conversation_titles (
    conversation_id bigint PRIMARY KEY REFERENCES agent.conversations(id) ON DELETE CASCADE,
    source varchar(8) NOT NULL CHECK (source IN ('new','manual','legacy','ai')),
    status varchar(8) NOT NULL CHECK (status IN ('idle','running','failed','ready')),
    attempts integer NOT NULL DEFAULT 0,
    tokens integer NOT NULL DEFAULT 0,
    started_at timestamptz,
    CHECK (attempts >= 0 AND tokens >= 0)
);
COMMENT ON TABLE agent.conversation_titles IS '会话智能命名的来源、处理状态与用量；标题正文仅保存在会话表。';
COMMENT ON COLUMN agent.conversation_titles.conversation_id IS '关联 agent.conversations.id 的会话主键；删除会话时级联清理。';
COMMENT ON COLUMN agent.conversation_titles.source IS '标题来源：new 新会话占位、legacy 用户确认整理的旧占位、manual 手动命名、ai 模型命名。';
COMMENT ON COLUMN agent.conversation_titles.status IS '命名进度：idle 待首条有效输入、running 已预留、failed 未生成、ready 已命名。';
COMMENT ON COLUMN agent.conversation_titles.attempts IS '该会话已预留的命名请求次数，非负，兼作并发提交代次。';
COMMENT ON COLUMN agent.conversation_titles.tokens IS '命名累计计量，单位 Token；未取得实际用量时按预留计入。';
COMMENT ON COLUMN agent.conversation_titles.started_at IS '最近一次命名请求的预留时间，带时区；尚未调用时为空。';
COMMIT;

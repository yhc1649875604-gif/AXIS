-- 待独立审核。仅适用隔离开发数据库 harness_p1_dev，前置 P2.02。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.03 SQL 只允许在 harness_p1_dev 执行，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.agent_runs IN SHARE ROW EXCLUSIVE MODE;
DO $$
BEGIN
    IF to_regclass('agent.run_requests') IS NULL OR to_regclass('agent.approvals') IS NULL
       OR to_regclass('agent.run_executions') IS NULL OR to_regclass('agent_checkpoint.checkpoints') IS NULL THEN
        RAISE EXCEPTION 'P2.03 缺少已批准的 P2.02 前置结构';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused')) THEN
        RAISE EXCEPTION 'P2.03 迁移前必须安全收口现有未终态 Run';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
               AND pid <> pg_backend_pid() AND backend_type = 'client backend') THEN
        RAISE EXCEPTION 'P2.03 迁移前必须关闭目标库的其他客户端连接';
    END IF;
END;
$$;

ALTER TABLE agent.run_executions
    ADD COLUMN background_request JSONB,
    ADD COLUMN background_consumed_at TIMESTAMPTZ,
    ADD CONSTRAINT ck_run_executions_background_request CHECK (
        background_request IS NULL OR (
            kind = 'tool' AND attempt = 1
            AND jsonb_typeof(background_request) = 'object'
            AND octet_length(background_request::text) <= 262144
            AND background_request ?& ARRAY['message_id', 'tool_call_id', 'arguments', 'configuration_fingerprint']
            AND background_request - ARRAY['message_id', 'tool_call_id', 'arguments', 'configuration_fingerprint', 'effect_key'] = '{}'::jsonb
            AND jsonb_typeof(background_request->'message_id') = 'string'
            AND length(background_request->>'message_id') BETWEEN 1 AND 256
            AND jsonb_typeof(background_request->'tool_call_id') = 'string'
            AND length(background_request->>'tool_call_id') BETWEEN 1 AND 256
            AND jsonb_typeof(background_request->'arguments') = 'object'
            AND jsonb_typeof(background_request->'configuration_fingerprint') = 'string'
            AND background_request->>'configuration_fingerprint' ~ '^[0-9a-f]{64}$'
            AND (NOT background_request ? 'effect_key' OR (
                jsonb_typeof(background_request->'effect_key') = 'string'
                AND length(background_request->>'effect_key') BETWEEN 1 AND 256
            ))
        )
    ),
    ADD CONSTRAINT ck_run_executions_background_consumption CHECK (
        background_consumed_at IS NULL OR (
            background_request IS NOT NULL
            AND status IN ('succeeded', 'failed', 'denied', 'not_started')
            AND background_consumed_at >= created_at
        )
    );

CREATE INDEX idx_run_executions_background_unconsumed
    ON agent.run_executions (created_at, execution_id)
    WHERE background_request IS NOT NULL AND background_consumed_at IS NULL;

COMMENT ON TABLE agent.run_executions IS 'Harness 模型与工具调用的最小执行台账，按同一执行身份记录单次实际尝试、资源预留和安全结果；允许可信后台工具在首尝试记录保存有界脱敏恢复参数，不保存凭证。';
COMMENT ON COLUMN agent.run_executions.background_request IS '仅在受理的后台工具首尝试保存的有界 JSON 对象（上限 262144 字节），包含原 AIMessage ID、tool_call_id、规范化安全参数或引用、真实有效配置 SHA-256 指纹及按需业务幂等键；task_id 复用 execution_id，普通同步调用和后续尝试为空，不代表任务完成，不保存凭证。';
COMMENT ON COLUMN agent.run_executions.background_consumed_at IS '后台任务最终真实结果已由所属主 Run 安全节点可靠纳入 Checkpoint 后，服务端核对原 task_id 和最新尝试并确认消费的带时区时间；仅在首尝试记录，尚未消费或普通同步调用为空；未知结果仍保护实际资源，不作为完成消费。';

COMMIT;

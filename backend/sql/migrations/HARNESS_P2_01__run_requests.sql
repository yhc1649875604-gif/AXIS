-- P2.01 审核稿。获批后仅在 harness_p1_dev 执行。
BEGIN;

DO $guard$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.01 任务请求迁移仅允许 harness_p1_dev';
    END IF;
END;
$guard$;

SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.agent_runs IN SHARE ROW EXCLUSIVE MODE;

DO $preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM agent.agent_runs
        WHERE status IN ('pending', 'running', 'waiting', 'paused')
    ) THEN
        RAISE EXCEPTION 'P2.01 迁移前必须安全收口现有未终态 Run';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND backend_type = 'client backend'
    ) THEN
        RAISE EXCEPTION 'P2.01 迁移前必须关闭目标库的其他客户端连接';
    END IF;
END;
$preflight$;

CREATE TABLE agent.run_requests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL,
    conversation_id bigint NOT NULL,
    client_request_id uuid NOT NULL,
    kind varchar(8) NOT NULL,
    status varchar(10) NOT NULL DEFAULT 'pending',
    message_id bigint,
    run_id bigint,
    request_fingerprint varchar(64) NOT NULL,
    queue_model_id varchar(64),
    eligible_since timestamptz,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz,
    error_code varchar(64),
    CONSTRAINT uq_run_requests_client UNIQUE (user_id, conversation_id, client_request_id),
    CONSTRAINT uq_run_requests_message UNIQUE (message_id),
    CONSTRAINT fk_run_requests_conversation_owner FOREIGN KEY (conversation_id, user_id)
        REFERENCES agent.conversations (id, user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_run_requests_message FOREIGN KEY (conversation_id, message_id)
        REFERENCES agent.messages (conversation_id, id) ON DELETE RESTRICT,
    CONSTRAINT fk_run_requests_run_source FOREIGN KEY (run_id, user_id, conversation_id)
        REFERENCES agent.agent_runs (id, user_id, source_conversation_id) ON DELETE RESTRICT,
    CONSTRAINT ck_run_requests_fingerprint CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_run_requests_kind CHECK (kind IN ('queue', 'steer', 'pause', 'resume', 'cancel')),
    CONSTRAINT ck_run_requests_scope CHECK (
        (kind IN ('queue', 'steer')) = (message_id IS NOT NULL)
        AND (kind = 'queue') = (queue_model_id IS NOT NULL)
        AND (queue_model_id IS NULL OR length(btrim(queue_model_id)) > 0)
        AND ((kind <> 'queue' OR status = 'applied') = (run_id IS NOT NULL))
    ),
    CONSTRAINT ck_run_requests_state CHECK (
        status IN ('pending', 'applied', 'cancelled', 'timed_out', 'rejected')
        AND (status = 'pending') = (resolved_at IS NULL)
        AND (status IN ('timed_out', 'rejected')) = (error_code IS NOT NULL)
        AND (error_code IS NULL OR error_code ~ '^[a-z][a-z0-9_]*$')
        AND (status <> 'timed_out' OR (kind = 'queue' AND eligible_since IS NOT NULL))
        AND (resolved_at IS NULL OR resolved_at >= received_at)
        AND (eligible_since IS NULL OR (
            kind = 'queue' AND eligible_since >= received_at
            AND (resolved_at IS NULL OR eligible_since <= resolved_at)
        ))
    )
);

CREATE INDEX ix_run_requests_queue_pending
    ON agent.run_requests (conversation_id, id)
    WHERE kind = 'queue' AND status = 'pending';
CREATE INDEX ix_run_requests_run_order
    ON agent.run_requests (run_id, id)
    WHERE run_id IS NOT NULL;

COMMENT ON TABLE agent.run_requests IS '主 Run 调度请求及控制登记；业务正文保存在会话消息表，运行及结果保存在原 Run 与执行台账。';
COMMENT ON COLUMN agent.run_requests.id IS '可靠请求主键；同会话以会话锁串行登记，按此标识确定接收顺序。';
COMMENT ON COLUMN agent.run_requests.user_id IS '请求所属用户 ID；与会话及关联 Run 的来源归属联合校验。';
COMMENT ON COLUMN agent.run_requests.conversation_id IS '请求所属现存会话 ID；会话清理前需处置未消费请求并解除对本会话的引用。';
COMMENT ON COLUMN agent.run_requests.client_request_id IS '客户端请求 UUID；同用户同会话内去重，网络重试复用原 UUID。';
COMMENT ON COLUMN agent.run_requests.kind IS '请求类型：queue 排队新任务、steer 当前任务引导、pause 安全暂停、resume 原任务继续、cancel 当前任务取消。';
COMMENT ON COLUMN agent.run_requests.status IS '请求处置状态：pending 待处理、applied 已转入 Run 或生效、cancelled 未生效已取消、timed_out 排队资源超时、rejected 失去资格或不再适用；独立于 Run 状态。';
COMMENT ON COLUMN agent.run_requests.message_id IS '同会话原始用户消息 ID；Queue 和 Steer 必填且不得重复登记，纯控制为空。';
COMMENT ON COLUMN agent.run_requests.run_id IS 'Steer 及控制明确绑定的原主 Run ID；Queue 创建对应新主 Run 后填入，未转入时为空。';
COMMENT ON COLUMN agent.run_requests.request_fingerprint IS '规范化请求的 SHA-256 小写十六进制指纹，用于同请求 UUID 的内容和目标一致性核对。';
COMMENT ON COLUMN agent.run_requests.queue_model_id IS 'Queue 接收时确定的可信模型标识；领取时重新检查有效性，其他类型为空。';
COMMENT ON COLUMN agent.run_requests.eligible_since IS 'Queue 首次确认为会话队首且只缺可释放资源的时刻；未进入普通资源等待或其他类型时为空。';
COMMENT ON COLUMN agent.run_requests.received_at IS '服务端可靠接收请求的时刻，带时区；顺序使用请求主键。';
COMMENT ON COLUMN agent.run_requests.resolved_at IS '请求处置确定的时刻，带时区；待处理时为空，不代表外部执行已结束。';
COMMENT ON COLUMN agent.run_requests.error_code IS '拒绝或资源排队超时的稳定非敏感错误码；其他处置为空。';

COMMIT;

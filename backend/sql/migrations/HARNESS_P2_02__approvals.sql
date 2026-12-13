-- P2.02 待审稿。审核通过后仅可在 harness_p1_dev 执行。
BEGIN;

DO $guard$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.02 人工交互迁移仅允许 harness_p1_dev';
    END IF;
END;
$guard$;

SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.agent_runs IN SHARE ROW EXCLUSIVE MODE;

DO $preflight$
BEGIN
    IF to_regclass('agent.run_requests') IS NULL OR to_regclass('agent.run_executions') IS NULL
       OR to_regclass('agent_checkpoint.checkpoints') IS NULL THEN
        RAISE EXCEPTION 'P2.02 缺少前置调度、台账或 Checkpoint 结构';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused')) THEN
        RAISE EXCEPTION 'P2.02 迁移前必须安全收口现有未终态 Run';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND backend_type = 'client backend'
    ) THEN
        RAISE EXCEPTION 'P2.02 迁移前必须关闭目标库的其他客户端连接';
    END IF;
END;
$preflight$;

CREATE TABLE agent.approvals (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL,
    run_id bigint NOT NULL,
    source_conversation_id bigint NOT NULL,
    request_kind varchar(9) NOT NULL,
    request_key varchar(64) NOT NULL,
    target_id uuid NOT NULL,
    request_payload jsonb NOT NULL,
    request_hash varchar(64) NOT NULL,
    status varchar(11) NOT NULL DEFAULT 'pending',
    response_id uuid,
    decision varchar(17),
    response_hash varchar(64),
    decision_payload jsonb,
    decision_reason text,
    input_message_id bigint,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decided_at timestamptz,
    consumed_at timestamptz,
    CONSTRAINT uq_approvals_run_request UNIQUE (run_id, request_key),
    CONSTRAINT uq_approvals_run_response UNIQUE (run_id, response_id),
    CONSTRAINT uq_approvals_input_message UNIQUE (input_message_id),
    CONSTRAINT fk_approvals_run_source FOREIGN KEY (run_id, user_id, source_conversation_id)
        REFERENCES agent.agent_runs (id, user_id, source_conversation_id) ON DELETE RESTRICT,
    CONSTRAINT fk_approvals_input_source FOREIGN KEY (source_conversation_id, input_message_id)
        REFERENCES agent.messages (conversation_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_approvals_request CHECK (
        request_kind IN ('plan', 'operation', 'input')
        AND request_key ~ '^[0-9a-f]{64}$' AND request_hash ~ '^[0-9a-f]{64}$'
        AND jsonb_typeof(request_payload) = 'object' AND request_payload <> '{}'::jsonb
        AND octet_length(request_payload::text) <= 262144
    ),
    CONSTRAINT ck_approvals_response CHECK (
        (response_id IS NULL AND decision IS NULL AND response_hash IS NULL AND decided_at IS NULL)
        OR (response_id IS NOT NULL AND decision IS NOT NULL AND response_hash IS NOT NULL
            AND response_hash ~ '^[0-9a-f]{64}$' AND decided_at IS NOT NULL
            AND (CASE request_kind
                WHEN 'plan' THEN decision IN ('approve', 'amend_and_approve', 'reject', 'replan')
                WHEN 'operation' THEN decision IN ('approve', 'reject')
                WHEN 'input' THEN decision = 'provide_input'
                ELSE FALSE
            END))
    ),
    CONSTRAINT ck_approvals_state CHECK (
        status = 'invalidated'
        OR status = CASE COALESCE(decision, 'pending')
            WHEN 'pending' THEN 'pending'
            WHEN 'approve' THEN 'approved'
            WHEN 'amend_and_approve' THEN 'approved'
            WHEN 'reject' THEN 'rejected'
            WHEN 'replan' THEN 'rejected'
            WHEN 'provide_input' THEN 'provided'
        END
    ),
    CONSTRAINT ck_approvals_result CHECK (
        (input_message_id IS NOT NULL) = (COALESCE(decision, '') = 'provide_input')
        AND (decision_payload IS NOT NULL) = (COALESCE(decision, '') = 'amend_and_approve')
        AND (decision_payload IS NULL OR (jsonb_typeof(decision_payload) = 'object'
            AND decision_payload <> '{}'::jsonb AND octet_length(decision_payload::text) <= 262144))
        AND (decision_reason IS NULL OR (COALESCE(decision, '') IN ('reject', 'replan')
            AND octet_length(decision_reason) BETWEEN 1 AND 2048))
        AND (decided_at IS NULL OR decided_at >= created_at)
        AND (consumed_at IS NULL OR (decided_at IS NOT NULL AND consumed_at >= decided_at))
    )
);

CREATE INDEX ix_approvals_run_status ON agent.approvals (run_id, status, id);

COMMENT ON TABLE agent.approvals IS '原 Run 的统一人工交互记录；计划和操作审批与实际补充输入分别校验，原执行状态由 Run 和台账管理。';
COMMENT ON COLUMN agent.approvals.id IS '服务端稳定的人工交互请求编号；用于客户端显示、查询和匹配原交互。';
COMMENT ON COLUMN agent.approvals.user_id IS '实际发起 Run 的可信用户 ID；与原 Run 和来源会话联合约束。';
COMMENT ON COLUMN agent.approvals.run_id IS '发起人工交互的原 Run ID；系统依靠现有父子关系识别所属主 Run。';
COMMENT ON COLUMN agent.approvals.source_conversation_id IS '原 Run 的来源会话 ID；补充任务消息必须属于该会话。';
COMMENT ON COLUMN agent.approvals.request_kind IS '交互类型：plan 正式计划审批、operation 具体操作审批、input 等待实际补充输入。';
COMMENT ON COLUMN agent.approvals.request_key IS '服务端派生的稳定请求身份，小写 SHA-256 十六进制；原 Run 内唯一，节点重入复用。';
COMMENT ON COLUMN agent.approvals.target_id IS '已绑定的计划草案 UUID、原执行 UUID 或原补充问题 UUID；目标绑定不替代当前授权。';
COMMENT ON COLUMN agent.approvals.request_payload IS '脱敏的待审核实际内容或补充问题，JSON 对象上限 262144 字节；凭证仅保留可信引用。';
COMMENT ON COLUMN agent.approvals.request_hash IS '规范化实际待响应内容的小写 SHA-256 十六进制；绑定可信身份、对象和适用配置。';
COMMENT ON COLUMN agent.approvals.status IS 'pending 待响应、approved 已批准、rejected 已拒绝或要求重规划、provided 已补充输入、invalidated 已失效；独立于 Run 状态。';
COMMENT ON COLUMN agent.approvals.response_id IS '原 Run 内唯一的客户端响应 UUID；尚无有效响应时为空，重复提交复用原值。';
COMMENT ON COLUMN agent.approvals.decision IS 'approve 批准、amend_and_approve 修改后批准、reject 拒绝、replan 要求重规划、provide_input 实际补充输入；尚无有效响应时为空。';
COMMENT ON COLUMN agent.approvals.response_hash IS '实际有效响应的规范化小写 SHA-256 十六进制，用于检测同身份不同响应；尚未响应时为空。';
COMMENT ON COLUMN agent.approvals.decision_payload IS '经校验的修改后批准计划实际内容，JSON 对象上限 262144 字节；其他响应为空。';
COMMENT ON COLUMN agent.approvals.decision_reason IS '可选的拒绝或重规划原因，上限 2048 字节；其他响应为空，不作为会话消息。';
COMMENT ON COLUMN agent.approvals.input_message_id IS '实际补充任务表达的业务消息 ID，与来源会话联合验证及去重；审批和控制响应为空。';
COMMENT ON COLUMN agent.approvals.created_at IS '服务端写入可靠交互请求的带时区时间。';
COMMENT ON COLUMN agent.approvals.decided_at IS '收到有效响应的带时区时间；无有效响应时为空，失效仍保留既有响应。';
COMMENT ON COLUMN agent.approvals.consumed_at IS '原节点实际应用有效决定或消费补充输入的带时区时间；未消费时为空，不代表外部执行成功。';

COMMIT;

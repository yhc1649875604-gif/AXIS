-- 待审核。适用隔离开发库 harness_p1_dev，前置 HARNESS_P1_01。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.03 SQL 只允许在 harness_p1_dev 执行，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';

CREATE TABLE agent.run_executions (
    execution_id UUID NOT NULL,
    attempt SMALLINT NOT NULL,
    run_id BIGINT NOT NULL REFERENCES agent.agent_runs(id) ON DELETE RESTRICT,
    kind VARCHAR(5) NOT NULL,
    invocation_key VARCHAR(64) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    run_generation INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    actual_input_tokens INTEGER,
    actual_output_tokens INTEGER,
    result JSONB,
    error_code VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    PRIMARY KEY (execution_id, attempt),
    CONSTRAINT uq_run_executions_invocation UNIQUE (run_id, kind, invocation_key, attempt),
    CONSTRAINT ck_run_executions_kind CHECK (kind IN ('model', 'tool')),
    CONSTRAINT ck_run_executions_invocation CHECK (invocation_key ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_run_executions_attempt CHECK (attempt BETWEEN 1 AND (CASE WHEN kind = 'model' THEN 3 ELSE 2 END)),
    CONSTRAINT ck_run_executions_generation CHECK (run_generation > 0),
    CONSTRAINT ck_run_executions_time CHECK (
        (status = 'waiting' AND started_at IS NULL AND finished_at IS NULL)
        OR (status = 'running' AND started_at IS NOT NULL AND finished_at IS NULL)
        OR (status IN ('succeeded', 'failed', 'unknown') AND started_at IS NOT NULL AND finished_at IS NOT NULL)
        OR (status = 'denied' AND started_at IS NULL AND finished_at IS NOT NULL)
        OR (status = 'not_started' AND finished_at IS NOT NULL)
    ),
    CONSTRAINT ck_run_executions_tokens CHECK (
        (kind = 'model' AND reserved_tokens > 0 AND (
            (actual_input_tokens IS NULL AND actual_output_tokens IS NULL)
            OR (status IN ('succeeded', 'failed') AND actual_input_tokens IS NOT NULL AND actual_input_tokens >= 0
                AND actual_output_tokens IS NOT NULL AND actual_output_tokens >= 0)))
        OR (kind = 'tool' AND reserved_tokens = 0 AND actual_input_tokens IS NULL AND actual_output_tokens IS NULL)
    ),
    CONSTRAINT ck_run_executions_result CHECK (
        (status = 'succeeded' AND result IS NOT NULL AND jsonb_typeof(result) = 'object'
            AND octet_length(result::text) <= 262144 AND error_code IS NULL)
        OR (status IN ('waiting', 'running') AND result IS NULL AND error_code IS NULL)
        OR (status IN ('failed', 'unknown', 'denied', 'not_started') AND result IS NULL AND error_code IS NOT NULL)
    )
);

-- unknown 保留占用，直至真实执行状态经核查；不得由租期或重启清空。
CREATE INDEX idx_run_executions_occupied ON agent.run_executions (kind)
    WHERE status IN ('running', 'unknown');
CREATE UNIQUE INDEX uq_run_executions_one_open_attempt ON agent.run_executions (execution_id)
    WHERE status IN ('waiting', 'running', 'unknown');

COMMENT ON TABLE agent.run_executions IS 'Harness 模型与工具调用的最小执行台账，按同一执行身份记录单次实际尝试、资源预留和安全结果；不保存完整请求或凭证。';
COMMENT ON COLUMN agent.run_executions.execution_id IS '同一逻辑调用跨核查与有限重试的稳定 UUID；与实际尝试序号组成主键。';
COMMENT ON COLUMN agent.run_executions.attempt IS '执行尝试序号，从 1 开始；单模型调用最多 3 次、工具最多 2 次，包含首次调用和安全重试。';
COMMENT ON COLUMN agent.run_executions.run_id IS '所属 Run ID；用户及会话从 Run 核验，Run 有执行依赖时不可直接删除。';
COMMENT ON COLUMN agent.run_executions.kind IS '调用种类，model 为模型请求，tool 为统一工具执行。';
COMMENT ON COLUMN agent.run_executions.invocation_key IS '可信调用身份的 SHA-256 小写十六进制摘要；工具身份绑定同一 Run、AIMessage 和 tool_call_id，不含参数或凭证。';
COMMENT ON COLUMN agent.run_executions.operation IS '已注册模型或工具的服务端标识，用于核验、计量及审计。';
COMMENT ON COLUMN agent.run_executions.run_generation IS '登记调用时有效的 Run 领取代次，用于拒绝失效执行者开始新操作或提交结果。';
COMMENT ON COLUMN agent.run_executions.status IS 'waiting 等待可用名额、running 已取得占用且可能开始、succeeded 已保存结果、failed 明确失败、unknown 结果或停止情况未知、denied 准入拒绝、not_started 确认未执行。';
COMMENT ON COLUMN agent.run_executions.reserved_tokens IS '模型调用的完整输入估计与允许输出预留之和，单位 Token；工具行固定为 0。';
COMMENT ON COLUMN agent.run_executions.actual_input_tokens IS '供应商报告的实际输入 Token；未取得可信计量时为空，与保守预留分开。';
COMMENT ON COLUMN agent.run_executions.actual_output_tokens IS '供应商报告的实际输出 Token；未取得可信计量时为空，与保守预留分开。';
COMMENT ON COLUMN agent.run_executions.result IS '已成功调用的有界、脱敏、可复用结果或受控引用，JSON 对象，数据库上限 256 KiB；其他状态为空。';
COMMENT ON COLUMN agent.run_executions.error_code IS '拒绝或未成功结束的安全原因码，不含原始异常或业务正文；成功、等待和正在执行时为空。';
COMMENT ON COLUMN agent.run_executions.created_at IS '调用尝试登记时间，数据库生成的带时区时间。';
COMMENT ON COLUMN agent.run_executions.started_at IS '取得占用的数据库时间，从未取得时为空；not_started 可保留该时间，表示取得占用后确认未执行。';
COMMENT ON COLUMN agent.run_executions.finished_at IS '实际结果、明确未开始或待核查状态入账的数据库时间；等待及执行中为空。';

COMMIT;

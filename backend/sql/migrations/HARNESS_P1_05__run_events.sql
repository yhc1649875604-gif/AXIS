-- 待单独批准。仅适用 harness_p1_dev，依赖 P1.01、P1.03 和 P1.04。
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.05 仅允许在 harness_p1_dev 执行，当前数据库为 %', current_database();
    END IF;
    IF to_regclass('agent.run_executions') IS NULL OR
       to_regclass('agent_checkpoint.checkpoint_migrations') IS NULL THEN
        RAISE EXCEPTION '缺少 P1.03 或 P1.04 前置结构';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
        AND pid <> pg_backend_pid() AND backend_type = 'client backend') THEN
        RAISE EXCEPTION '存在其他开发库客户端连接，停止迁移';
    END IF;
    IF (SELECT array_agg(v ORDER BY v) FROM agent_checkpoint.checkpoint_migrations)
           IS DISTINCT FROM ARRAY[0,1,2,3,4,5,6,7,8,9] THEN
        RAISE EXCEPTION 'Checkpoint 迁移账本与已审核版本不一致';
    END IF;
    LOCK TABLE agent.agent_runs IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused')) THEN
        RAISE EXCEPTION '存在活动 Run，停止迁移';
    END IF;
END;
$$;

ALTER TABLE agent.agent_runs
    ADD COLUMN last_event_seq BIGINT NOT NULL DEFAULT 0,
    ADD CONSTRAINT ck_agent_runs_last_event_seq CHECK (
        last_event_seq >= 0 AND (
            last_event_seq = 0 OR (protocol_version = 2 AND parent_run_id IS NULL)
        )
    );

CREATE TABLE agent.run_events (
    root_run_id BIGINT NOT NULL REFERENCES agent.agent_runs(id) ON DELETE RESTRICT,
    seq BIGINT NOT NULL CHECK (seq > 0),
    run_id BIGINT NOT NULL REFERENCES agent.agent_runs(id) ON DELETE RESTRICT,
    version SMALLINT NOT NULL DEFAULT 1 CHECK (version = 1),
    event_type VARCHAR(64) NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$'),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    data JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(data) = 'object' AND octet_length(data::text) <= 16384
    ),
    PRIMARY KEY (root_run_id, seq)
);

CREATE INDEX idx_run_events_run_id ON agent.run_events (run_id);

COMMENT ON COLUMN agent.agent_runs.last_event_seq IS 'Harness 主 Run 已可靠提交的最大事件序号，从 1 递增；0 表示从未发布，旧协议和子 Run 固定为 0。事件到期后保留此水位。';
COMMENT ON TABLE agent.run_events IS 'Harness 运行观察的有序可靠事件，按主 Run 及序号补读；实际结果仍以 Run、消息、执行台账及检查点为准。';
COMMENT ON COLUMN agent.run_events.root_run_id IS '所属 Harness 主 Run ID，用于聚合同一主 Run 的主子事件并连接可靠订阅游标。';
COMMENT ON COLUMN agent.run_events.seq IS '同一主 Run 内从 1 起按提交顺序递增的可靠序号，与主 Run ID 组成主键；临时片段及心跳不占号。';
COMMENT ON COLUMN agent.run_events.run_id IS '实际生成事件的 Harness Run ID；主 Run 事件等于 root_run_id，子 Run 事件使用自身 ID。';
COMMENT ON COLUMN agent.run_events.version IS '事件协议版本，当前只允许 1。';
COMMENT ON COLUMN agent.run_events.event_type IS '小写点分事件类型标识，最长 64 字符，例如 run.completed 或 tool.completed；只登记已发生的可靠状态变化。';
COMMENT ON COLUMN agent.run_events.recorded_at IS '服务端登记事件的带时区时间，读接口映射为 timestamp；并发排序只用 seq。';
COMMENT ON COLUMN agent.run_events.data IS '脱敏后允许保留的展示元数据或受控引用，空对象为无附加信息；JSONB 文本最多 16384 字节，不含完整业务正文、凭证或私有推理。';
COMMIT;

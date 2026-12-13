-- 仅在新协议尚无运行记录时允许原结构回退，先停止有关开发进程。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.01 SQL 只允许在 harness_p1_dev 执行，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.agent_runs IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE protocol_version = 2) THEN
        RAISE EXCEPTION '已有 Harness 记录，拒绝结构回退；需保留并单独制定恢复方案';
    END IF;
END;
$$;
DROP TRIGGER check_harness_run_detachment ON agent.agent_runs;
DROP TRIGGER guard_harness_run_insert ON agent.agent_runs;
DROP TRIGGER guard_harness_run_update ON agent.agent_runs;
DROP TRIGGER guard_harness_run_delete ON agent.agent_runs;
DROP FUNCTION agent.check_harness_run_detachment();
DROP FUNCTION agent.guard_harness_run_write();
DROP INDEX agent.ux_agent_runs_active_conversation;
DROP INDEX agent.idx_agent_runs_parent_run_id;
ALTER TABLE agent.agent_runs
    DROP CONSTRAINT fk_agent_runs_parent_source,
    DROP CONSTRAINT uq_agent_runs_source_identity,
    DROP CONSTRAINT ck_agent_runs_status,
    DROP CONSTRAINT ck_agent_runs_assistant_result,
    DROP CONSTRAINT ck_agent_runs_finished_at,
    DROP CONSTRAINT ck_agent_runs_ownership,
    DROP COLUMN protocol_version,
    DROP COLUMN parent_run_id,
    DROP COLUMN source_conversation_id,
    DROP COLUMN result_completeness,
    ALTER COLUMN conversation_id SET NOT NULL,
    ALTER COLUMN user_message_id SET NOT NULL,
    ADD CONSTRAINT ck_agent_runs_status
        CHECK (
            status IN (
                'pending',
                'running',
                'completed',
                'failed',
                'cancelled',
                'interrupted'
            )
        ),
    ADD CONSTRAINT ck_agent_runs_assistant_result
        CHECK (
            (status = 'completed' AND assistant_message_id IS NOT NULL)
            OR
            (status <> 'completed' AND assistant_message_id IS NULL)
        ),
    ADD CONSTRAINT ck_agent_runs_finished_at
        CHECK (
            (status IN ('pending', 'running') AND finished_at IS NULL)
            OR
            (
                status IN (
                    'completed',
                    'failed',
                    'cancelled',
                    'interrupted'
                )
                AND finished_at IS NOT NULL
            )
        );
CREATE UNIQUE INDEX ux_agent_runs_active_conversation ON agent.agent_runs (conversation_id)
    WHERE status IN ('pending','running');
COMMENT ON TABLE agent.agent_runs
IS 'Agent执行记录表：管理聊天请求幂等、执行状态、失败恢复及消息关联';
COMMENT ON COLUMN agent.agent_runs.conversation_id
IS '本次Agent执行所属的会话ID';
COMMENT ON COLUMN agent.agent_runs.user_message_id
IS '触发本次执行的用户消息ID';
COMMENT ON COLUMN agent.agent_runs.assistant_message_id
IS '本次成功执行生成的Assistant业务消息ID，未成功时为空';
COMMENT ON COLUMN agent.agent_runs.status IS '执行状态；已受理 pending、运行中 running、成功 completed、失败 failed、已取消 cancelled、已中断 interrupted。';
COMMIT;

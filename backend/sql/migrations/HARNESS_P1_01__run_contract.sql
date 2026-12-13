-- P1.01：适用于已经执行旧 P1_04 的开发库。与会话删除保护同步启用。
-- 先审查目录、备份及旧运行处置。脚本保留原记录与状态，不接管旧执行。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.01 SQL 只允许在 harness_p1_dev 执行，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';

ALTER TABLE agent.agent_runs
    ADD COLUMN protocol_version SMALLINT NOT NULL DEFAULT 1,
    ADD COLUMN parent_run_id BIGINT,
    ADD COLUMN source_conversation_id BIGINT,
    ADD COLUMN result_completeness VARCHAR(8),
    ALTER COLUMN conversation_id DROP NOT NULL,
    ALTER COLUMN user_message_id DROP NOT NULL,
    DROP CONSTRAINT ck_agent_runs_status,
    DROP CONSTRAINT ck_agent_runs_assistant_result,
    DROP CONSTRAINT ck_agent_runs_finished_at;

ALTER TABLE agent.agent_runs
    ADD CONSTRAINT ck_agent_runs_status CHECK (
        (protocol_version = 1 AND status IN
            ('pending','running','completed','failed','cancelled','interrupted'))
        OR (protocol_version = 2 AND status IN
            ('pending','running','waiting','paused','completed','failed','cancelled','timed_out'))
    ),
    ADD CONSTRAINT ck_agent_runs_finished_at CHECK (
        (finished_at IS NULL) = (status IN ('pending','running','waiting','paused'))
    ),
    ADD CONSTRAINT ck_agent_runs_ownership CHECK (
        (protocol_version = 1 AND parent_run_id IS NULL AND source_conversation_id IS NULL
            AND conversation_id IS NOT NULL AND user_message_id IS NOT NULL)
        OR (protocol_version = 2 AND source_conversation_id IS NOT NULL AND (
            (conversation_id IS NOT NULL AND conversation_id = source_conversation_id
                AND ((parent_run_id IS NULL) = (user_message_id IS NOT NULL)))
            OR (conversation_id IS NULL AND finished_at IS NOT NULL
                AND user_message_id IS NULL AND assistant_message_id IS NULL)
        ))
    ),
    ADD CONSTRAINT ck_agent_runs_assistant_result CHECK (
        (protocol_version = 1 AND (status = 'completed') = (assistant_message_id IS NOT NULL)
            AND result_completeness IS NULL)
        OR (protocol_version = 2 AND (
            (assistant_message_id IS NULL AND result_completeness IS NULL
                AND (status <> 'completed' OR parent_run_id IS NOT NULL OR conversation_id IS NULL))
            OR (assistant_message_id IS NOT NULL AND result_completeness IS NOT NULL
                AND parent_run_id IS NULL AND conversation_id IS NOT NULL AND finished_at IS NOT NULL
                AND (result_completeness = 'partial' OR (result_completeness = 'complete' AND status = 'completed')))
        ))
    ),
    ADD CONSTRAINT uq_agent_runs_source_identity UNIQUE (id, user_id, source_conversation_id),
    ADD CONSTRAINT fk_agent_runs_parent_source FOREIGN KEY
        (parent_run_id, user_id, source_conversation_id)
        REFERENCES agent.agent_runs (id, user_id, source_conversation_id) ON DELETE RESTRICT;

DROP INDEX agent.ux_agent_runs_active_conversation;
CREATE UNIQUE INDEX ux_agent_runs_active_conversation ON agent.agent_runs (conversation_id)
    WHERE parent_run_id IS NULL AND status IN ('pending','running','waiting','paused');
CREATE INDEX idx_agent_runs_parent_run_id ON agent.agent_runs (parent_run_id)
    WHERE parent_run_id IS NOT NULL;

CREATE FUNCTION agent.guard_harness_run_write() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Harness Run 需经安全会话清理流程处理'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_harness_delete';
    END IF;
    IF TG_OP = 'INSERT' AND NEW.conversation_id IS NULL THEN
        RAISE EXCEPTION '只能从真实已关联会话的终态 Run 保留来源'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_detached_source';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF ROW(OLD.id, OLD.protocol_version, OLD.user_id, OLD.parent_run_id, OLD.source_conversation_id)
            IS DISTINCT FROM ROW(NEW.id, NEW.protocol_version, NEW.user_id, NEW.parent_run_id, NEW.source_conversation_id)
        THEN
            RAISE EXCEPTION 'Harness Run 归属身份不可变更'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_immutable_identity';
        END IF;
        IF OLD.conversation_id IS NULL AND NEW.conversation_id IS NOT NULL THEN
            RAISE EXCEPTION '已解除关联的来源身份不得重新绑定'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_detached_source';
        END IF;
        IF OLD.finished_at IS NULL AND NEW.finished_at IS NOT NULL AND EXISTS (
            SELECT 1 FROM agent.agent_runs WHERE parent_run_id = NEW.id AND finished_at IS NULL
        ) THEN
            RAISE EXCEPTION '主 Run 仍有未结束的子 Run'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_active_children';
        END IF;
        IF OLD.finished_at IS NOT NULL AND ROW(OLD.status, OLD.finished_at) IS DISTINCT FROM ROW(NEW.status, NEW.finished_at) THEN
            RAISE EXCEPTION 'Harness Run 的正式终态不可改写'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_terminal_immutable';
        END IF;
    END IF;
    IF NEW.parent_run_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.agent_runs AS parent
        WHERE parent.id = NEW.parent_run_id AND parent.id <> NEW.id
            AND parent.parent_run_id IS NULL AND parent.protocol_version = 2
            AND (parent.finished_at IS NULL OR (TG_OP = 'UPDATE' AND NEW.finished_at IS NOT NULL))
        FOR SHARE
    ) THEN
        RAISE EXCEPTION '子 Run 需要有效的所属主 Run'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_parent_kind';
    END IF;
    IF NEW.user_message_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.messages WHERE id = NEW.user_message_id
            AND conversation_id = NEW.conversation_id AND role = 'user'
    ) THEN
        RAISE EXCEPTION 'Run 请求消息必须是当前会话的用户消息'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_user_message_role';
    END IF;
    IF NEW.assistant_message_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.messages WHERE id = NEW.assistant_message_id
            AND conversation_id = NEW.conversation_id AND role = 'assistant'
    ) THEN
        RAISE EXCEPTION 'Run 回复必须是当前会话的助手消息'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_assistant_message_role';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER guard_harness_run_insert BEFORE INSERT ON agent.agent_runs
    FOR EACH ROW WHEN (NEW.protocol_version = 2) EXECUTE FUNCTION agent.guard_harness_run_write();
CREATE TRIGGER guard_harness_run_update BEFORE UPDATE ON agent.agent_runs
    FOR EACH ROW WHEN (OLD.protocol_version = 2 OR NEW.protocol_version = 2)
    EXECUTE FUNCTION agent.guard_harness_run_write();
CREATE TRIGGER guard_harness_run_delete BEFORE DELETE ON agent.agent_runs
    FOR EACH ROW WHEN (OLD.protocol_version = 2) EXECUTE FUNCTION agent.guard_harness_run_write();

CREATE FUNCTION agent.check_harness_run_detachment() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM agent.agent_runs AS run JOIN agent.conversations AS conversation
        ON conversation.id = run.source_conversation_id
        WHERE run.id = NEW.id AND run.conversation_id IS NULL
    ) THEN
        RAISE EXCEPTION '来源会话存在时不得解除终态 Run 的会话关联'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_detached_source';
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER check_harness_run_detachment AFTER INSERT OR UPDATE ON agent.agent_runs
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.protocol_version = 2 AND NEW.conversation_id IS NULL)
    EXECUTE FUNCTION agent.check_harness_run_detachment();

COMMENT ON TABLE agent.agent_runs IS 'Agent 主子运行权威记录，保存请求幂等、执行资格、生命周期、业务消息和来源归属。';
COMMENT ON COLUMN agent.agent_runs.conversation_id IS '现存所属会话 ID；外键联合校验用户归属。仅 Harness 正式终态且来源会话已删除的保留记录为空。';
COMMENT ON COLUMN agent.agent_runs.user_message_id IS '同会话触发主 Run 的真实用户消息 ID；子 Run 和已删除来源会话的终态保留记录为空。';
COMMENT ON COLUMN agent.agent_runs.assistant_message_id IS '同会话的助手业务回复 ID；可关联 Harness 主 Run 的终态部分回复；无回复、子 Run 或来源会话已删除时为空。';
COMMENT ON COLUMN agent.agent_runs.status IS '执行状态：pending 待领取、running 执行、waiting 等待、paused 暂停、completed 已完成、failed 失败、cancelled 已取消、timed_out 超时终止；interrupted 仅旧协议历史或旧入口过渡使用。';
COMMENT ON COLUMN agent.agent_runs.protocol_version IS '持久化执行协议：1 为旧执行流程，2 为 Harness；两者的恢复现场互不兼容。';
COMMENT ON COLUMN agent.agent_runs.parent_run_id IS '一次性子 Run 的直接主 Run ID；主 Run 为空。父子必须属于同用户、同来源会话。';
COMMENT ON COLUMN agent.agent_runs.source_conversation_id IS 'Harness 主子 Run 的原始会话 ID；终态按需保留，删除会话后仍保留此身份；旧协议为空。';
COMMENT ON COLUMN agent.agent_runs.result_completeness IS 'Harness 主 Run 助手回复的结果完整性：complete 完整、partial 部分；无可见回复或旧协议为空。';
COMMIT;

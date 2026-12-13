-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- 独立审核候选。仅在 P3 记录及 Workspace 权威登记均为空时可回退。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION 'P3 回退目标实例、数据库或角色不匹配';
    END IF;
END;
$$;
LOCK TABLE agent.agent_runs, agent.client_devices, agent.user_extensions IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database()
        AND backend_type = 'client backend' AND pid <> pg_backend_pid())
        OR EXISTS (SELECT FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused'))
        OR EXISTS (SELECT FROM agent.run_executions WHERE status IN ('waiting', 'running', 'unknown'))
        OR EXISTS (SELECT FROM agent.approvals WHERE status = 'pending')
        OR EXISTS (SELECT FROM agent.agent_runs WHERE workspace_state IS NOT NULL)
        OR EXISTS (SELECT FROM agent.client_devices) OR EXISTS (SELECT FROM agent.user_extensions) THEN
        RAISE EXCEPTION 'P3 数据或依赖非空，禁止回退';
    END IF;
    IF (SELECT md5(prosrc) FROM pg_proc WHERE oid = to_regprocedure('agent.guard_harness_run_write()'))
        IS DISTINCT FROM 'a9cee76410905f96bb156b43f8efc994' THEN
        RAISE EXCEPTION 'P3 当前保护函数与回退候选不一致';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION agent.guard_harness_run_write() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        -- 仅允许来源已删除、正式终态且全部依赖已安全解除的最小记录回收。
        IF OLD.finished_at IS NULL OR OLD.conversation_id IS NOT NULL
            OR OLD.user_message_id IS NOT NULL OR OLD.assistant_message_id IS NOT NULL
            OR OLD.result_completeness IS NOT NULL OR OLD.lease_expires_at IS NOT NULL
            OR EXISTS (SELECT 1 FROM agent.conversations WHERE id = OLD.source_conversation_id)
            OR EXISTS (SELECT 1 FROM agent.agent_runs WHERE parent_run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.run_executions WHERE run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.run_requests WHERE run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.approvals WHERE run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.run_events WHERE run_id = OLD.id OR root_run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoints WHERE thread_id = OLD.id::text)
            OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_blobs WHERE thread_id = OLD.id::text)
            OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_writes WHERE thread_id = OLD.id::text)
        THEN
            RAISE EXCEPTION 'Harness Run 仍有来源、活动资格或未清理依赖'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_harness_delete';
        END IF;
        RETURN OLD;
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

ALTER TABLE agent.agent_runs DROP CONSTRAINT ck_agent_runs_workspace_state, DROP COLUMN workspace_state;
DROP TABLE agent.user_extensions, agent.client_devices;
COMMIT;

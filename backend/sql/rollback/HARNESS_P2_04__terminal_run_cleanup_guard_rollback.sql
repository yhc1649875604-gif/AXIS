-- 待独立审核：恢复原 P1 DELETE 保护；不恢复已经依法清理的业务记录。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.04 SQL 只允许在 harness_p1_dev 执行';
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.agent_runs IN SHARE ROW EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
        AND pid <> pg_backend_pid() AND backend_type = 'client backend') THEN
        RAISE EXCEPTION 'P2.04 必须关闭目标库的其他客户端连接';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending','running','waiting','paused'))
        OR EXISTS (SELECT 1 FROM agent.run_executions WHERE status IN ('waiting','running','unknown')) THEN
        RAISE EXCEPTION 'P2.04 必须安全收口现有执行及实际占用';
    END IF;
    IF to_regclass('agent.run_events') IS NULL OR to_regclass('agent.run_requests') IS NULL
        OR to_regclass('agent.approvals') IS NULL OR to_regclass('agent_checkpoint.checkpoints') IS NULL
        OR to_regclass('agent_checkpoint.checkpoint_blobs') IS NULL OR to_regclass('agent_checkpoint.checkpoint_writes') IS NULL
        OR NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'agent.run_executions'::regclass
            AND attname = 'background_consumed_at' AND NOT attisdropped) THEN
        RAISE EXCEPTION 'P2.04 缺少已审核的 P2.03 前置结构';
    END IF;
    IF (SELECT md5(prosrc) FROM pg_proc WHERE oid = to_regprocedure('agent.guard_harness_run_write()'))
        IS DISTINCT FROM 'a1cb2984c83f011dc776c3edca8ce480' THEN
        RAISE EXCEPTION 'P2.04 原保护函数与审核基线不一致';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION agent.guard_harness_run_write() RETURNS trigger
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

COMMIT;

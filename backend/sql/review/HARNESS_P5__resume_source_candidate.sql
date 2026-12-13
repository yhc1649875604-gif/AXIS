-- 审核候选。仅允许经批准后以指定角色执行到 harness_p1_dev。
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $target$
BEGIN
    IF pg_catalog.current_database() <> 'harness_p1_dev' OR current_user <> 'axis_review_role' THEN
        RAISE EXCEPTION 'P5 续执行来源仅允许在批准数据库使用指定连接角色执行';
    END IF;
END;
$target$;

ALTER TABLE agent.agent_runs
    ADD COLUMN resume_source_run_id bigint,
    ADD CONSTRAINT ck_agent_runs_resume_source CHECK (
        resume_source_run_id IS NULL OR (
            protocol_version = 2 AND parent_run_id IS NULL AND source_conversation_id IS NOT NULL
            AND resume_source_run_id < id
        )
    ),
    ADD CONSTRAINT fk_agent_runs_resume_source FOREIGN KEY
        (resume_source_run_id, user_id, source_conversation_id)
        REFERENCES agent.agent_runs (id, user_id, source_conversation_id) ON DELETE RESTRICT;

COMMENT ON COLUMN agent.agent_runs.resume_source_run_id IS
    '用户在原聊天主动续执行时的直接来源终态主 Run ID；普通主 Run 和子 Run 为空。同用户、原会话沿关联链回溯业务根。';

CREATE FUNCTION agent.guard_run_resume_source() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.resume_source_run_id IS DISTINCT FROM NEW.resume_source_run_id THEN
            RAISE EXCEPTION '续执行来源在主 Run 建立后不可改写'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_resume_source';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.resume_source_run_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.agent_runs AS source
        WHERE source.id = NEW.resume_source_run_id
            AND source.user_id = NEW.user_id AND source.source_conversation_id = NEW.source_conversation_id
            AND source.conversation_id = NEW.conversation_id AND source.user_message_id = NEW.user_message_id
            AND source.protocol_version = 2 AND source.parent_run_id IS NULL AND source.finished_at IS NOT NULL
            AND (source.status IN ('failed', 'cancelled', 'timed_out')
                OR (source.status = 'completed' AND source.result_completeness = 'partial'))
        FOR SHARE
    ) THEN
        RAISE EXCEPTION '续执行来源需要同一原始用户消息下的有效终态主 Run'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_resume_source';
    END IF;
    RETURN NEW;
END;
$guard$;

CREATE TRIGGER trg_agent_runs_resume_source
    BEFORE INSERT OR UPDATE OF resume_source_run_id ON agent.agent_runs
    FOR EACH ROW EXECUTE FUNCTION agent.guard_run_resume_source();

COMMIT;

-- 审核候选。仅在没有建立任何续执行 Run 时可回退。
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $target$
BEGIN
    IF pg_catalog.current_database() <> 'harness_p1_dev' OR current_user <> 'axis_review_role' THEN
        RAISE EXCEPTION 'P5 续执行来源仅允许在批准数据库使用指定连接角色回退';
    END IF;
END;
$target$;

LOCK TABLE agent.agent_runs IN ACCESS EXCLUSIVE MODE;
DO $guard$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE resume_source_run_id IS NOT NULL) THEN
        RAISE EXCEPTION '已有续执行来源记录，禁止丢弃历史关系';
    END IF;
END;
$guard$;

DROP TRIGGER trg_agent_runs_resume_source ON agent.agent_runs;
DROP FUNCTION agent.guard_run_resume_source();
ALTER TABLE agent.agent_runs
    DROP CONSTRAINT fk_agent_runs_resume_source,
    DROP CONSTRAINT ck_agent_runs_resume_source,
    DROP COLUMN resume_source_run_id;
COMMIT;

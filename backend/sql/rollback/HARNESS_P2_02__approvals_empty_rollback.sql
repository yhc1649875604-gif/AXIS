-- 审核通过后仅在隔离库无活动 Run、应用已停用且审批表为空时撤回。
BEGIN;

DO $guard$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.02 人工交互回退仅允许 harness_p1_dev';
    END IF;
END;
$guard$;

SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.agent_runs IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE agent.approvals IN ACCESS EXCLUSIVE MODE;

DO $preflight$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused')) THEN
        RAISE EXCEPTION 'P2.02 回退前必须安全收口现有未终态 Run';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.approvals) THEN
        RAISE EXCEPTION 'P2.02 已有可靠交互记录，禁止空表回退';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND backend_type = 'client backend'
    ) THEN
        RAISE EXCEPTION 'P2.02 回退前必须关闭目标库的其他客户端连接';
    END IF;
END;
$preflight$;

DROP TABLE agent.approvals;

COMMIT;

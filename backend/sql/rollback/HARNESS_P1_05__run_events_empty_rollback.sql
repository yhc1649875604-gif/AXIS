-- 待单独批准，仅在迁移后尚未产生任何可靠游标时回退。
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.05 回退仅允许在 harness_p1_dev 执行，当前数据库为 %', current_database();
    END IF;
    IF EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
        AND pid <> pg_backend_pid() AND backend_type = 'client backend') THEN
        RAISE EXCEPTION '存在其他开发库客户端连接，停止回退';
    END IF;
END;
$$;
LOCK TABLE agent.agent_runs, agent.run_events IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.run_events) OR EXISTS (
        SELECT 1 FROM agent.agent_runs
        WHERE last_event_seq > 0 OR status IN ('pending', 'running', 'waiting', 'paused')
    ) THEN
        RAISE EXCEPTION '存在事件、已发布游标或活动 Run，停止回退并单独审核';
    END IF;
END;
$$;
DROP TABLE agent.run_events;
ALTER TABLE agent.agent_runs
    DROP CONSTRAINT ck_agent_runs_last_event_seq,
    DROP COLUMN last_event_seq;
COMMIT;

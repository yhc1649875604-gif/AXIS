-- 仅在应用停用且登记表为空时撤回初始化。保留现有 Run、消息及全部其他业务数据。
BEGIN;

DO $guard$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.01 任务请求回退仅允许 harness_p1_dev';
    END IF;
END;
$guard$;

SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.run_requests IN ACCESS EXCLUSIVE MODE;

DO $empty$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.run_requests) THEN
        RAISE EXCEPTION 'P2.01 已有可靠请求，禁止空表回退';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND backend_type = 'client backend'
    ) THEN
        RAISE EXCEPTION 'P2.01 回退前必须关闭目标库的其他客户端连接';
    END IF;
END;
$empty$;

DROP TABLE agent.run_requests;

COMMIT;

-- 待审核。仅在没有登记过执行、停止所有相关开发进程后回退。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.03 SQL 只允许在 harness_p1_dev 执行，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.run_executions IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.run_executions) THEN
        RAISE EXCEPTION '已经登记执行，不允许丢弃可靠记录；须单独审核恢复方案';
    END IF;
END;
$$;
DROP TABLE agent.run_executions RESTRICT;
COMMIT;

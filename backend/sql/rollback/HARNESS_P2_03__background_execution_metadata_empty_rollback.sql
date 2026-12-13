-- 待审核；仅可在后台元数据从未写入或全部经独立批准处置后回退。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P2.03 回退只允许在 harness_p1_dev 执行，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';
LOCK TABLE agent.run_executions IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.run_executions
               WHERE background_request IS NOT NULL OR background_consumed_at IS NOT NULL) THEN
        RAISE EXCEPTION '存在后台受理或消费记录，禁止空结构回退';
    END IF;
END;
$$;
DROP INDEX agent.idx_run_executions_background_unconsumed;
ALTER TABLE agent.run_executions
    DROP CONSTRAINT ck_run_executions_background_consumption,
    DROP CONSTRAINT ck_run_executions_background_request,
    DROP COLUMN background_consumed_at,
    DROP COLUMN background_request;
COMMENT ON TABLE agent.run_executions IS 'Harness 模型与工具调用的最小执行台账，按同一执行身份记录单次实际尝试、资源预留和安全结果；不保存完整请求或凭证。';
COMMIT;

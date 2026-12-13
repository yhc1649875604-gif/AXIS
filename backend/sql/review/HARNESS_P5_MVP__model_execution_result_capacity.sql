-- 候选 SQL。目标、文件及 SHA-256 经人工批准后执行。
BEGIN;
ALTER TABLE agent.run_executions
    DROP CONSTRAINT ck_run_executions_result,
    ADD CONSTRAINT ck_run_executions_result CHECK (
        (status = 'succeeded' AND result IS NOT NULL AND jsonb_typeof(result) = 'object'
            AND octet_length(result::text) <= CASE kind WHEN 'model' THEN 235929600 ELSE 262144 END
            AND error_code IS NULL)
        OR (status IN ('waiting', 'running') AND result IS NULL AND error_code IS NULL)
        OR (status IN ('failed', 'unknown', 'denied', 'not_started') AND result IS NULL AND error_code IS NOT NULL)
    );
COMMENT ON COLUMN agent.run_executions.result IS
    '已成功调用的有界、脱敏、可复用结果或受控引用，JSON 对象；模型结果上限 225 MiB（含转义和调用参数），工具结果上限 256 KiB；其他状态为空。';
COMMIT;

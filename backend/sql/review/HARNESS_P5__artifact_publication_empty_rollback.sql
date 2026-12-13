-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- 仅在正式批准回退、关闭发布 Worker、确认新表为空时执行。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $guard$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION '产物回退的目标数据库、角色或实例标识与审核候选不符';
    END IF;
END
$guard$;
LOCK TABLE agent.artifacts IN ACCESS EXCLUSIVE MODE;
DO $guard$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.artifacts) THEN
        RAISE EXCEPTION '存在发布或预留，禁止回退；需先单独审核资产及 OSS 处置';
    END IF;
END
$guard$;
DROP TABLE agent.artifacts;
COMMIT;

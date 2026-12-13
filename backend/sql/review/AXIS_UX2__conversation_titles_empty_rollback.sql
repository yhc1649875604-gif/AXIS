-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- AXIS 会话标题 独立审核候选。目标实例须人工批准本文件及 SHA-256 后执行。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION 'AXIS 会话标题 目标实例、数据库或执行角色不匹配';
    END IF;
END;
$$;

LOCK TABLE agent.conversation_titles IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.conversation_titles) THEN
        RAISE EXCEPTION '已有命名状态或计量，不得直接回滚，需先单独审核保留方案';
    END IF;
END;
$$;
DROP TABLE agent.conversation_titles;
COMMIT;

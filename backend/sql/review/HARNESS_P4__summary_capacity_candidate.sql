-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- 审核候选。仅在独立审核和用户批准目标、文件及 SHA-256 后执行。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
SET LOCAL search_path = pg_catalog;
DO $$
DECLARE
    current_guard text;
    expected_guard CONSTANT text := $check$CHECK ((((covered_message_id = 0) AND (summary IS NULL) AND (summary_model_id IS NULL)) OR ((covered_message_id > 0) AND (summary IS NOT NULL) AND (summary_model_id IS NOT NULL) AND (jsonb_typeof(summary) = 'object'::text) AND (octet_length((summary)::text) <= 8192))))$check$;
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION '摘要修订的目标实例、库或角色不匹配';
    END IF;
    LOCK TABLE agent.shared_chat_memories IN ACCESS EXCLUSIVE MODE;
    SELECT pg_get_constraintdef(oid) INTO current_guard FROM pg_constraint
    WHERE conrelid = 'agent.shared_chat_memories'::regclass
      AND conname = 'shared_memory_summary_ck' AND contype = 'c' AND convalidated
      AND conislocal AND coninhcount = 0 AND NOT connoinherit AND conparentid = 0;
    IF current_guard COLLATE "C" IS DISTINCT FROM expected_guard COLLATE "C" THEN
        RAISE EXCEPTION '现有摘要约束与已批准前置不符';
    END IF;
END $$;

ALTER TABLE agent.shared_chat_memories DROP CONSTRAINT shared_memory_summary_ck,
    ADD CONSTRAINT shared_memory_summary_ck CHECK (
        (covered_message_id = 0 AND summary IS NULL AND summary_model_id IS NULL)
        OR (covered_message_id > 0 AND summary IS NOT NULL AND summary_model_id IS NOT NULL
            AND jsonb_typeof(summary) = 'object')
    );
COMMENT ON COLUMN agent.shared_chat_memories.summary IS '结构化累计摘要 JSON 对象；未覆盖时为空，按应用校验事实、约束、决定、未完成和已替代条目，实际装入随当前模型预算校验';
COMMIT;

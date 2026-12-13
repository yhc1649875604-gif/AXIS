-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- 审核候选。仅在单独批准回退后执行。任何不兼容行均阻断，无数据删除或截断。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
SET LOCAL search_path = pg_catalog;
DO $$
DECLARE
    current_guard text;
    expected_guard CONSTANT text := $check$CHECK ((((covered_message_id = 0) AND (summary IS NULL) AND (summary_model_id IS NULL)) OR ((covered_message_id > 0) AND (summary IS NOT NULL) AND (summary_model_id IS NOT NULL) AND (jsonb_typeof(summary) = 'object'::text))))$check$;
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION '回退目标实例、库或角色不匹配';
    END IF;
    LOCK TABLE agent.shared_chat_memories IN ACCESS EXCLUSIVE MODE;
    SELECT pg_get_constraintdef(oid) INTO current_guard FROM pg_constraint
    WHERE conrelid = 'agent.shared_chat_memories'::regclass
      AND conname = 'shared_memory_summary_ck' AND contype = 'c' AND convalidated
      AND conislocal AND coninhcount = 0 AND NOT connoinherit AND conparentid = 0;
    IF current_guard COLLATE "C" IS DISTINCT FROM expected_guard COLLATE "C" THEN
        RAISE EXCEPTION '当前约束不符合回退前置';
    END IF;
    IF EXISTS (SELECT FROM agent.shared_chat_memories WHERE octet_length(summary::text) > 8192) THEN
        RAISE EXCEPTION '存在超出旧容量的有效摘要，禁止回退';
    END IF;
END $$;

ALTER TABLE agent.shared_chat_memories DROP CONSTRAINT shared_memory_summary_ck,
    ADD CONSTRAINT shared_memory_summary_ck CHECK (
        (covered_message_id = 0 AND summary IS NULL AND summary_model_id IS NULL)
        OR (covered_message_id > 0 AND summary IS NOT NULL AND summary_model_id IS NOT NULL
            AND jsonb_typeof(summary) = 'object' AND octet_length(summary::text) <= 8192)
    );
COMMENT ON COLUMN agent.shared_chat_memories.summary IS '结构化累计摘要 JSON 对象，最大 8192 字节；未覆盖时为空，程序验证 facts、constraints、decisions、open_items、superseded';
COMMIT;

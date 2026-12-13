-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- 单独审核后才可运行。仅可在前向迁移成功、尚未启用 P4 业务写入、
-- 已确认 RAG 原数据身份/状态及关联未改变，且 API/Worker 不接收新工作时使用。
-- 一旦已有 P4 数据或 RAG 业务变更，必须采用经独立审批的数据保留回退方案。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION '回退目标不一致';
    END IF;
END;
$$;
LOCK TABLE agent.conversations, agent.agent_runs, agent.run_requests, agent.approvals,
    agent.shared_chat_memories, agent.user_memories, agent.static_subagents,
    agent.knowledge_bases, agent.knowledge_base_documents IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.shared_chat_memories)
        OR EXISTS (SELECT 1 FROM agent.user_memories)
        OR EXISTS (SELECT 1 FROM agent.static_subagents)
        OR EXISTS (SELECT 1 FROM agent.agent_runs WHERE memory_generation IS NOT NULL
            OR memory_maintenance_status IS NOT NULL OR memory_maintenance_attempt IS NOT NULL
            OR memory_maintenance_lease_until IS NOT NULL OR delegate_execution_id IS NOT NULL
            OR subagent_spec IS NOT NULL OR rag_scope IS NOT NULL
            OR status IN ('pending','running','waiting','paused'))
        OR EXISTS (SELECT 1 FROM agent.run_requests WHERE memory_generation IS NOT NULL OR rag_scope IS NOT NULL OR status = 'pending')
        OR EXISTS (SELECT 1 FROM agent.approvals WHERE memory_generation IS NOT NULL OR status = 'pending')
        OR (SELECT count(*) FROM agent.knowledge_bases) <> 2
        OR (SELECT count(*) FROM agent.knowledge_base_documents) <> 1
        OR EXISTS (SELECT 1 FROM agent.knowledge_base_documents WHERE status <> 'ready') THEN
        RAISE EXCEPTION '存在 P4 使用痕迹或存量变化，禁止空回退';
    END IF;
END;
$$;
ALTER TABLE agent.knowledge_base_documents DROP CONSTRAINT ck_kbd_status;
ALTER TABLE agent.knowledge_base_documents ADD CONSTRAINT ck_kbd_status
    CHECK (status IN ('pending','processing','needs_review','failed','ready','deleting'));
COMMENT ON COLUMN agent.knowledge_base_documents.status IS '统一导入状态；pending 待领取、processing 处理中、needs_review 待复核、failed 失败、ready 已发布、deleting 正在删除。';
ALTER TABLE agent.knowledge_bases ADD COLUMN shared_user_ids bigint[] NOT NULL DEFAULT '{}'::bigint[];
ALTER TABLE agent.knowledge_bases ADD CONSTRAINT ck_kb_shared_users CHECK (
    CASE WHEN COALESCE(array_ndims(shared_user_ids),1) = 1
    THEN array_position(shared_user_ids,NULL::bigint) IS NULL AND NOT (owner_user_id = ANY(shared_user_ids))
    ELSE FALSE END
);
CREATE INDEX idx_kb_shared_users ON agent.knowledge_bases USING gin (shared_user_ids);
COMMENT ON TABLE agent.knowledge_bases IS 'RAG知识库：基本信息、所有者、共享权限及状态';
COMMENT ON COLUMN agent.knowledge_bases.shared_user_ids IS '具有只读共享权限的用户ID数组';
ALTER TABLE agent.run_requests DROP CONSTRAINT ck_run_requests_rag_scope, DROP COLUMN rag_scope,
    DROP CONSTRAINT ck_run_requests_memory_generation, DROP COLUMN memory_generation;
ALTER TABLE agent.approvals DROP CONSTRAINT ck_approvals_memory_generation, DROP COLUMN memory_generation;
DROP INDEX agent.idx_agent_runs_memory_maintenance_pending;
ALTER TABLE agent.agent_runs DROP CONSTRAINT ck_agent_runs_rag_scope, DROP COLUMN rag_scope,
    DROP CONSTRAINT uq_agent_runs_delegation, DROP CONSTRAINT ck_agent_runs_delegate_spec,
    DROP COLUMN delegate_execution_id, DROP COLUMN subagent_spec,
    DROP CONSTRAINT ck_agent_runs_memory_maintenance, DROP CONSTRAINT ck_agent_runs_memory_generation,
    DROP COLUMN memory_generation, DROP COLUMN memory_maintenance_status,
    DROP COLUMN memory_maintenance_attempt, DROP COLUMN memory_maintenance_lease_until;
DROP TABLE agent.static_subagents;
DROP TABLE agent.user_memories;
DROP TABLE agent.shared_chat_memories;
COMMIT;

-- 仅在审批确认同次迁移创建的两张表均为空且未启用 RAG 时执行。
-- 已有数据的环境保留表和数据，关闭入口，另审查前滚修复或备份恢复。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog;

-- 与后续业务相同，先锁知识库，再锁文档。防止空表检查后新行写入。
LOCK TABLE agent.knowledge_bases, agent.knowledge_base_documents IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent.knowledge_bases)
       OR EXISTS (SELECT 1 FROM agent.knowledge_base_documents) THEN
        RAISE EXCEPTION 'P5.R02 回退已阻断，RAG 表包含业务数据';
    END IF;
END;
$$;

DROP TABLE agent.knowledge_base_documents RESTRICT;
DROP TABLE agent.knowledge_bases RESTRICT;

COMMIT;

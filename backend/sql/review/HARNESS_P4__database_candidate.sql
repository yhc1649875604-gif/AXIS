-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- P4 统一候选。仅供独立 Chat 审核，尚未授权执行。
-- 前置：批准的 P3 基线；业务及 RAG Worker 已按审核安排停止接收新工作。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION 'P4 数据库或连接身份与审核目标不一致';
    END IF;
END;
$$;

LOCK TABLE agent.conversations, agent.agent_runs, agent.run_requests,
    agent.approvals, agent.knowledge_bases, agent.knowledge_base_documents
    IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        JOIN pg_am am ON am.oid = idx.relam
        JOIN pg_attribute k1 ON k1.attrelid = i.indrelid AND k1.attnum = i.indkey[0]
        JOIN pg_attribute k2 ON k2.attrelid = i.indrelid AND k2.attnum = i.indkey[1]
        WHERE i.indrelid = 'agent.conversations'::regclass
          AND i.indexrelid = to_regclass('agent.ux_conversations_id_user_id')
          AND am.amname = 'btree' AND i.indisunique AND i.indisvalid
          AND i.indisready AND i.indislive AND i.indimmediate
          AND i.indpred IS NULL AND i.indexprs IS NULL
          AND i.indnkeyatts = 2 AND i.indnatts = 2
          AND k1.attname = 'id' AND k2.attname = 'user_id'
          AND NOT k1.attisdropped AND NOT k2.attisdropped
    ) THEN
        RAISE EXCEPTION '会话原复合唯一索引缺失或不具备有效外键引用资格';
    END IF;
    IF to_regclass('agent.shared_chat_memories') IS NOT NULL
        OR to_regclass('agent.user_memories') IS NOT NULL
        OR to_regclass('agent.static_subagents') IS NOT NULL THEN
        RAISE EXCEPTION 'P4 候选新表已经存在，须重新核对实际目录';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending','running','waiting','paused'))
        OR EXISTS (SELECT 1 FROM agent.run_requests WHERE status = 'pending')
        OR EXISTS (SELECT 1 FROM agent.approvals WHERE status = 'pending')
        OR EXISTS (SELECT 1 FROM agent.knowledge_base_documents WHERE status IN ('processing','deleting')) THEN
        RAISE EXCEPTION '存在在途运行、控制请求、审批或文档处理，须先安全收口';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.knowledge_bases WHERE cardinality(shared_user_ids) > 0)
        OR EXISTS (SELECT 1 FROM agent.knowledge_base_documents WHERE status = 'needs_review') THEN
        RAISE EXCEPTION '共享名单或旧复核状态存量较审核时发生变化，须重新审核';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_sequences WHERE schemaname = 'agent' AND sequencename = 'messages_id_seq'
        AND increment_by = 1 AND cache_size = 1 AND NOT cycle) THEN
        RAISE EXCEPTION '消息 ID 序列与来源顺序候选前提不一致';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE parent_run_id IS NOT NULL) THEN
        RAISE EXCEPTION '已存在子 Run，须先核验新委派字段与历史兼容';
    END IF;
END;
$$;

-- P4.01：实际目录没有旧共享摘要表；复用 P3 原复合唯一索引。

CREATE TABLE agent.shared_chat_memories (
    conversation_id bigint NOT NULL,
    user_id bigint NOT NULL,
    protocol_version smallint NOT NULL CHECK (protocol_version > 0),
    covered_message_id bigint NOT NULL DEFAULT 0 CHECK (covered_message_id >= 0),
    summary jsonb,
    summary_model_id varchar(64),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (conversation_id, user_id, protocol_version),
    CONSTRAINT shared_memory_owner_fk FOREIGN KEY (conversation_id, user_id)
        REFERENCES agent.conversations (id, user_id) ON DELETE CASCADE,
    CONSTRAINT shared_memory_summary_ck CHECK (
        (covered_message_id = 0 AND summary IS NULL AND summary_model_id IS NULL)
        OR (covered_message_id > 0 AND summary IS NOT NULL AND summary_model_id IS NOT NULL
            AND jsonb_typeof(summary) = 'object' AND octet_length(summary::text) <= 8192)
    )
);
COMMENT ON TABLE agent.shared_chat_memories IS '会话级结构化增量摘要及其连续覆盖锚点，按摘要协议隔离；完整业务历史仍保存在 messages';
COMMENT ON COLUMN agent.shared_chat_memories.conversation_id IS '摘要所属业务会话 ID，与 user_id 组成归属外键';
COMMENT ON COLUMN agent.shared_chat_memories.user_id IS '摘要所属真实用户 ID，与会话实际所有者一致';
COMMENT ON COLUMN agent.shared_chat_memories.protocol_version IS '正整数摘要协议版本；旧版按消息 ID 范围的 v3 与按完整主 Run 轮次的 v4 隔离';
COMMENT ON COLUMN agent.shared_chat_memories.covered_message_id IS '连续已摘要前缀最后一个完整轮次的稳定业务消息锚点，0 表示未覆盖；v4 使用该轮原始用户消息 ID，依据真实 Run 归属定位，不按消息 ID 数值比较';
COMMENT ON COLUMN agent.shared_chat_memories.summary IS '结构化累计摘要 JSON 对象，最大 8192 字节；未覆盖时为空，程序验证 facts、constraints、decisions、open_items、superseded';
COMMENT ON COLUMN agent.shared_chat_memories.summary_model_id IS '生成有效摘要的模型标识，未覆盖时为空';
COMMENT ON COLUMN agent.shared_chat_memories.updated_at IS '最近一次有效摘要及覆盖位置更新的带时区时间';

-- P4.03：文档权威存储及接受时绑定；旧请求保持 NULL，不回填。
CREATE TABLE agent.user_memories (
    user_id bigint PRIMARY KEY REFERENCES agent.users(id) ON DELETE CASCADE,
    key_points text NOT NULL DEFAULT '',
    content text NOT NULL DEFAULT '',
    generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0),
    source_watermark bigint CHECK (source_watermark > 0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT ck_user_memories_empty CHECK (content <> '' OR key_points = '')
);
COMMENT ON TABLE agent.user_memories IS '每用户一份长期记忆正文与关键点，含手动失效代号及可靠来源水位；清除时保留空记录';
COMMENT ON COLUMN agent.user_memories.user_id IS '真实用户主键，同一用户最多一份记忆；账号删除时清理';
COMMENT ON COLUMN agent.user_memories.key_points IS '首次模型调用前有限加载的关键点，应用上限 2000 Token，空字符串表示无关键点';
COMMENT ON COLUMN agent.user_memories.content IS '完整长期记忆 Markdown 正文，应用上限 16000 Token，空字符串表示无记忆';
COMMENT ON COLUMN agent.user_memories.generation IS '手动编辑或清除时递增的失效代号，用于拒绝旧任务及旧上下文，初始为 0';
COMMENT ON COLUMN agent.user_memories.source_watermark IS '已完成维护的最高可信用户来源消息顺序锚点；同用户接收按用户锁串行分配消息 ID，空表示尚无自动维护来源';
COMMENT ON COLUMN agent.user_memories.updated_at IS '内容、代号或维护水位最近一次更新的带时区时间，用于用户编辑的并发核对';

ALTER TABLE agent.agent_runs
    ADD COLUMN memory_generation bigint CHECK (memory_generation >= 0),
    ADD COLUMN memory_maintenance_status varchar(10),
    ADD COLUMN memory_maintenance_attempt smallint CHECK (memory_maintenance_attempt BETWEEN 0 AND 3),
    ADD COLUMN memory_maintenance_lease_until timestamptz,
    ADD CONSTRAINT ck_agent_runs_memory_generation CHECK (memory_generation IS NULL OR (parent_run_id IS NULL AND protocol_version = 2)),
    ADD CONSTRAINT ck_agent_runs_memory_maintenance CHECK (
        (memory_maintenance_status IS NULL AND memory_maintenance_attempt IS NULL AND memory_maintenance_lease_until IS NULL)
        OR (memory_maintenance_status IS NOT NULL
            AND memory_maintenance_status IN ('pending','running','succeeded','skipped','failed')
            AND memory_generation IS NOT NULL AND parent_run_id IS NULL AND protocol_version = 2
            AND finished_at IS NOT NULL AND memory_maintenance_attempt IS NOT NULL
            AND (memory_maintenance_status = 'running') = (memory_maintenance_lease_until IS NOT NULL)
            AND (memory_maintenance_status <> 'running' OR memory_maintenance_attempt > 0))
    );
ALTER TABLE agent.run_requests
    ADD COLUMN memory_generation bigint CHECK (memory_generation >= 0),
    ADD CONSTRAINT ck_run_requests_memory_generation CHECK (memory_generation IS NULL OR kind IN ('queue','steer'));
ALTER TABLE agent.approvals
    ADD COLUMN memory_generation bigint CHECK (memory_generation >= 0),
    ADD CONSTRAINT ck_approvals_memory_generation CHECK (memory_generation IS NULL OR (request_kind = 'input' AND input_message_id IS NOT NULL));
COMMENT ON COLUMN agent.agent_runs.memory_generation IS '主用户请求可靠接收时的长期记忆代号，排队启动及恢复沿用；旧请求或子 Run 为空';
COMMENT ON COLUMN agent.agent_runs.memory_maintenance_status IS '每个有效终态主 Run 唯一的独立记忆维护状态：pending 待处理或补交、running 已领取、succeeded 已完成、skipped 来源不适用或失效、failed 有限重试后失败；空为尚未建立任务或不适用';
COMMENT ON COLUMN agent.agent_runs.memory_maintenance_attempt IS '独立维护任务的领取尝试次数（0 至 3），同时作为拒绝旧执行者提交的尝试代次；无维护任务为空';
COMMENT ON COLUMN agent.agent_runs.memory_maintenance_lease_until IS '当前维护尝试的可靠资格到期时间，带时区；仅 running 状态非空';
COMMENT ON COLUMN agent.run_requests.memory_generation IS 'Queue 或 Steer 可靠接收时的用户记忆代号；旧请求、纯控制为空，不在恢复或消费时补绑';
COMMENT ON COLUMN agent.approvals.memory_generation IS '实际用户补充任务表达可靠收到时的用户记忆代号；旧响应、审批及纯控制为空';
CREATE INDEX idx_agent_runs_memory_maintenance_pending ON agent.agent_runs (finished_at, id)
    WHERE memory_maintenance_status IN ('pending','running');

-- P4.04：用户主动保存的静态配置；动态配置仅随子 Run 持久化。
CREATE TABLE agent.static_subagents (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id bigint NOT NULL REFERENCES agent.users(id) ON DELETE CASCADE,
    name varchar(100) NOT NULL CHECK (length(btrim(name)) > 0),
    description text NOT NULL DEFAULT '',
    system_prompt text NOT NULL CHECK (length(btrim(system_prompt)) > 0),
    tool_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(tool_ids) = 'array'),
    skill_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(skill_ids) = 'array'),
    model_id varchar(64),
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX idx_static_subagents_user ON agent.static_subagents (user_id);
COMMENT ON TABLE agent.static_subagents IS '用户主动保存的静态子 Agent 声明式配置；运行实例沿用 agent_runs';
COMMENT ON COLUMN agent.static_subagents.id IS '静态配置唯一 UUID，委派以此稳定身份查找';
COMMENT ON COLUMN agent.static_subagents.user_id IS '配置所有者用户 ID，仅所有者可管理';
COMMENT ON COLUMN agent.static_subagents.name IS '配置展示名称，非空且最长 100 字符';
COMMENT ON COLUMN agent.static_subagents.description IS '职责说明，空字符串表示未填写，仅用于主 Agent 选择';
COMMENT ON COLUMN agent.static_subagents.system_prompt IS '用户保存的子任务指导，非空，不构成权限授予';
COMMENT ON COLUMN agent.static_subagents.tool_ids IS '声明式工具标识 JSON 数组，空数组表示无声明工具，服务端与父级实际授权取交集';
COMMENT ON COLUMN agent.static_subagents.skill_ids IS '声明式 Skill 标识 JSON 数组，空数组表示无声明 Skill，服务端核验当前有效资格';
COMMENT ON COLUMN agent.static_subagents.model_id IS '可选已注册平台模型 ID，为空时继承父 Run 模型';
COMMENT ON COLUMN agent.static_subagents.enabled IS '用户是否启用静态配置，禁用后不可新委派且旧现场须复核';
COMMENT ON COLUMN agent.static_subagents.created_at IS '用户保存配置的带时区创建时间';
COMMENT ON COLUMN agent.static_subagents.updated_at IS '配置最后修改的带时区时间，支持判断原委派配置是否仍有效';

ALTER TABLE agent.agent_runs
    ADD COLUMN delegate_execution_id uuid,
    ADD COLUMN subagent_spec jsonb,
    ADD CONSTRAINT ck_agent_runs_delegate_spec CHECK (
        (parent_run_id IS NULL AND delegate_execution_id IS NULL AND subagent_spec IS NULL)
        OR (parent_run_id IS NOT NULL AND delegate_execution_id IS NOT NULL AND subagent_spec IS NOT NULL
            AND jsonb_typeof(subagent_spec) = 'object' AND octet_length(subagent_spec::text) <= 262144)
    ),
    ADD CONSTRAINT uq_agent_runs_delegation UNIQUE (parent_run_id, delegate_execution_id);
COMMENT ON COLUMN agent.agent_runs.delegate_execution_id IS '子 Run 对应父 Run 统一委派工具执行 UUID，同一父 Run 与执行身份唯一；主 Run 为空，实际归属由执行服务核验';
COMMENT ON COLUMN agent.agent_runs.subagent_spec IS '子 Run 的已核验声明式配置及任务、有效工具与 Skill 快照和静态配置身份或指纹；最大 256 KiB 的 JSON 对象，不保存凭证；主 Run 为空';

-- P4.06：可信 RAG 范围须跨排队、重放和重启继承，不能由指纹反推任意所选 ID。
ALTER TABLE agent.agent_runs ADD COLUMN rag_scope jsonb;
ALTER TABLE agent.run_requests ADD COLUMN rag_scope jsonb;
ALTER TABLE agent.agent_runs ADD CONSTRAINT ck_agent_runs_rag_scope CHECK (
    rag_scope IS NULL OR (jsonb_typeof(rag_scope) = 'object' AND octet_length(rag_scope::text) <= 16384)
);
ALTER TABLE agent.run_requests ADD CONSTRAINT ck_run_requests_rag_scope CHECK (
    rag_scope IS NULL OR (kind = 'queue' AND jsonb_typeof(rag_scope) = 'object' AND octet_length(rag_scope::text) <= 16384)
);
COMMENT ON COLUMN agent.agent_runs.rag_scope IS '可靠受理的 RAG 范围 JSON，包含 auto、selected、off 模式及按需知识库 UUID 列表；空为旧版本请求；子 Run 保存父级权限交集且恢复重新核验';
COMMENT ON COLUMN agent.run_requests.rag_scope IS 'Queue 可靠接收时的 RAG 范围 JSON，作为新 Run 配置及幂等核对来源；旧队列和非 Queue 请求为空';

-- P4.05：现有共享名单及 needs_review 存量均为零，前置锁内重新核验。
DROP INDEX agent.idx_kb_shared_users;
ALTER TABLE agent.knowledge_bases DROP CONSTRAINT ck_kb_shared_users, DROP COLUMN shared_user_ids;
COMMENT ON TABLE agent.knowledge_bases IS 'RAG 知识库：基本信息、唯一所有者及启用停用和逻辑删除状态';
ALTER TABLE agent.knowledge_base_documents DROP CONSTRAINT ck_kbd_status;
UPDATE agent.knowledge_base_documents SET status = 'failed', updated_at = clock_timestamp() WHERE status = 'needs_review';
ALTER TABLE agent.knowledge_base_documents ADD CONSTRAINT ck_kbd_status
    CHECK (status IN ('pending','processing','failed','ready','deleting'));
COMMENT ON COLUMN agent.knowledge_base_documents.status IS '统一导入业务状态：pending 待领取、processing 处理中、failed 失败（含质量阻断）、ready 已发布、deleting 正在删除；解析质量复核语义由底层保留';
COMMIT;

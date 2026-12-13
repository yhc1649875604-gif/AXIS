-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- P3 全阶段审核候选。采用经确认的正式开发库及应用角色，批准前不执行。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION 'P3 目标实例、数据库或执行角色不匹配';
    END IF;
END;
$$;
LOCK TABLE agent.agent_runs, agent.run_executions, agent.approvals, agent.users
    IN SHARE ROW EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database()
        AND backend_type = 'client backend' AND pid <> pg_backend_pid()) THEN
        RAISE EXCEPTION '执行前必须关闭目标库的其他客户端连接';
    END IF;
    IF EXISTS (SELECT FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused'))
        OR EXISTS (SELECT FROM agent.run_executions WHERE status IN ('waiting', 'running', 'unknown'))
        OR EXISTS (SELECT FROM agent.approvals WHERE status = 'pending') THEN
        RAISE EXCEPTION '存在活动 Run、未核查执行或待决审批';
    END IF;
    IF (SELECT md5(prosrc) FROM pg_proc
        WHERE oid = to_regprocedure('agent.guard_harness_run_write()'))
        IS DISTINCT FROM 'a1cb2984c83f011dc776c3edca8ce480'
        OR (SELECT count(*) FROM pg_trigger WHERE tgrelid = 'agent.agent_runs'::regclass
            AND tgfoid = to_regprocedure('agent.guard_harness_run_write()')
            AND tgenabled = 'O' AND tgname IN (
                'guard_harness_run_insert', 'guard_harness_run_update', 'guard_harness_run_delete'
            )) <> 3 THEN
        RAISE EXCEPTION 'P2.04 Run 保护触发器与已核对基线不一致';
    END IF;
END;
$$;

ALTER TABLE agent.agent_runs
    ADD COLUMN workspace_state varchar(12),
    ADD CONSTRAINT ck_agent_runs_workspace_state CHECK (
        workspace_state IS NULL OR (
            protocol_version = 2 AND parent_run_id IS NULL
            AND workspace_state IN ('initializing', 'ready', 'reclaiming', 'reclaimed')
            AND (workspace_state NOT IN ('reclaiming', 'reclaimed') OR finished_at IS NOT NULL)
        )
    );
COMMENT ON COLUMN agent.agent_runs.workspace_state IS '主 Run 受控 Workspace 物理空间状态：空值为从未申请；initializing 为首次创建已登记、待核实；ready 为权威目录已确认；reclaiming 为终态已进入清理、禁止恢复；reclaimed 为已确认回收。旧协议和子 Run 为空。';

CREATE TABLE agent.client_devices (
    id uuid PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES agent.users(id) ON DELETE RESTRICT,
    display_name varchar(80) NOT NULL CHECK (length(btrim(display_name)) > 0),
    public_key bytea NOT NULL CHECK (octet_length(public_key) = 32),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revoked_at timestamptz CHECK (revoked_at >= created_at),
    CONSTRAINT uq_client_devices_owner_key UNIQUE (user_id, public_key)
);
COMMENT ON TABLE agent.client_devices IS '可信桌面文件桥接设备绑定，保存所属用户、公钥及撤销状态，用于当前设备证明和断线后重新认证。';
COMMENT ON COLUMN agent.client_devices.id IS '服务端分配的设备 UUID，作为设备会话及受控文件执行身份的一部分。';
COMMENT ON COLUMN agent.client_devices.user_id IS '绑定设备的用户 ID，关联 agent.users.id，每次连接及文件操作核验当前用户。';
COMMENT ON COLUMN agent.client_devices.display_name IS '设备在客户端显示的名称，最多 80 个字符，不作为认证依据。';
COMMENT ON COLUMN agent.client_devices.public_key IS '设备 Ed25519 签名验证公钥，固定 32 字节；私钥留在桌面受保护存储。';
COMMENT ON COLUMN agent.client_devices.created_at IS '设备绑定首次确认的服务端时间，带时区。';
COMMENT ON COLUMN agent.client_devices.revoked_at IS '设备绑定撤销的服务端时间，带时区；空值表示未撤销。';

CREATE TABLE agent.user_extensions (
    id uuid PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES agent.users(id) ON DELETE RESTRICT,
    kind varchar(16) NOT NULL CHECK (kind IN ('skill', 'python_tool', 'remote_mcp')),
    name varchar(80) NOT NULL CHECK (length(btrim(name)) > 0),
    config jsonb NOT NULL CHECK (jsonb_typeof(config) = 'object' AND octet_length(config::text) <= 262144),
    validation_state varchar(12) NOT NULL DEFAULT 'pending'
        CHECK (validation_state IN ('pending', 'validating', 'passed', 'rejected')),
    content_sha256 varchar(64) CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    validation_report jsonb CHECK (jsonb_typeof(validation_report) = 'object' AND octet_length(validation_report::text) <= 262144),
    enabled boolean NOT NULL DEFAULT false,
    credential_ciphertext bytea CHECK (octet_length(credential_ciphertext) BETWEEN 1 AND 65536),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK (updated_at >= created_at),
    CONSTRAINT uq_user_extensions_kind_name UNIQUE (user_id, kind, name),
    CONSTRAINT ck_user_extensions_validated CHECK (
        (validation_state <> 'passed' OR (content_sha256 IS NOT NULL AND validation_report IS NOT NULL))
        AND (NOT enabled OR validation_state = 'passed')
        AND (kind = 'remote_mcp' OR credential_ciphertext IS NULL)
    )
);
COMMENT ON TABLE agent.user_extensions IS '用户专属 Skill、自定义 Python Tool、远程 MCP 的统一配置、安装准入、启用和凭证关联权威记录。';
COMMENT ON COLUMN agent.user_extensions.id IS '服务端生成的扩展 UUID，用于受控资源及工具注册标识。';
COMMENT ON COLUMN agent.user_extensions.user_id IS '扩展所有者 ID，关联 agent.users.id；属于用户隔离范围。';
COMMENT ON COLUMN agent.user_extensions.kind IS '扩展类型：skill 为标准技能，python_tool 为自定义 Python 工具，remote_mcp 为远程 MCP 服务。';
COMMENT ON COLUMN agent.user_extensions.name IS '用户可见扩展名称，非空且最多 80 字符；同用户同类型唯一。';
COMMENT ON COLUMN agent.user_extensions.config IS '有界非敏感配置对象，按类型保存固定来源、资源引用、已授权能力范围或远程连接目标；凭证另存。';
COMMENT ON COLUMN agent.user_extensions.validation_state IS '准入状态：pending 待校验，validating 校验中，passed 已通过，rejected 未通过。';
COMMENT ON COLUMN agent.user_extensions.content_sha256 IS '固定内容及关键配置或已确认工具定义的 SHA-256 小写十六进制指纹；未形成有效指纹时为空。';
COMMENT ON COLUMN agent.user_extensions.validation_report IS '有界脱敏校验对象，可含远程工具定义快照和准入证据；尚未产生校验证据时为空。';
COMMENT ON COLUMN agent.user_extensions.enabled IS '用户已批准启用标识；只有当前版本准入已通过时允许为真。';
COMMENT ON COLUMN agent.user_extensions.credential_ciphertext IS '远程 MCP 的认证加密信封，含密钥版本及随机数；明文及主密钥不入库，无远程凭证时为空。';
COMMENT ON COLUMN agent.user_extensions.revision IS '权威配置代次，从 1 开始；配置、凭证、启用或有效授权变化时递增，阻断旧快照的调用。';
COMMENT ON COLUMN agent.user_extensions.created_at IS '扩展记录首次创建的服务端时间，带时区。';
COMMENT ON COLUMN agent.user_extensions.updated_at IS '扩展记录最近更新的服务端时间，带时区，由写入事务维护。';

-- 延续 P2.04 的原触发器，增加 Workspace 依赖与禁止重建的状态检查。
CREATE OR REPLACE FUNCTION agent.guard_harness_run_write() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        -- 仅允许来源已删除、正式终态且全部依赖已安全解除的最小记录回收。
        IF OLD.finished_at IS NULL OR OLD.conversation_id IS NOT NULL
            OR (OLD.workspace_state IS NOT NULL AND OLD.workspace_state <> 'reclaimed')
            OR OLD.user_message_id IS NOT NULL OR OLD.assistant_message_id IS NOT NULL
            OR OLD.result_completeness IS NOT NULL OR OLD.lease_expires_at IS NOT NULL
            OR EXISTS (SELECT 1 FROM agent.conversations WHERE id = OLD.source_conversation_id)
            OR EXISTS (SELECT 1 FROM agent.agent_runs WHERE parent_run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.run_executions WHERE run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.run_requests WHERE run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.approvals WHERE run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent.run_events WHERE run_id = OLD.id OR root_run_id = OLD.id)
            OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoints WHERE thread_id = OLD.id::text)
            OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_blobs WHERE thread_id = OLD.id::text)
            OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_writes WHERE thread_id = OLD.id::text)
        THEN
            RAISE EXCEPTION 'Harness Run 仍有来源、活动资格或未清理依赖'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_harness_delete';
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'INSERT' AND NEW.conversation_id IS NULL THEN
        RAISE EXCEPTION '只能从真实已关联会话的终态 Run 保留来源'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_detached_source';
    END IF;
    IF TG_OP = 'INSERT' AND NEW.workspace_state IS NOT NULL THEN
        RAISE EXCEPTION '新 Run 必须在实际需要时申请 Workspace'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_workspace_state';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.workspace_state IS DISTINCT FROM NEW.workspace_state AND (
            (OLD.workspace_state IS NULL AND NEW.workspace_state IS NOT DISTINCT FROM 'initializing' AND NEW.finished_at IS NULL)
            OR (OLD.workspace_state IS NOT DISTINCT FROM 'initializing' AND NEW.workspace_state IS NOT DISTINCT FROM 'ready' AND NEW.finished_at IS NULL)
            OR (OLD.workspace_state IN ('initializing', 'ready') AND NEW.workspace_state IS NOT DISTINCT FROM 'reclaiming' AND NEW.finished_at IS NOT NULL)
            OR (OLD.workspace_state IS NOT DISTINCT FROM 'reclaiming' AND NEW.workspace_state IS NOT DISTINCT FROM 'reclaimed' AND NEW.finished_at IS NOT NULL)
        ) IS NOT TRUE THEN
            RAISE EXCEPTION '非法 Workspace 生命周期转换'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_workspace_state';
        END IF;
        IF ROW(OLD.id, OLD.protocol_version, OLD.user_id, OLD.parent_run_id, OLD.source_conversation_id)
            IS DISTINCT FROM ROW(NEW.id, NEW.protocol_version, NEW.user_id, NEW.parent_run_id, NEW.source_conversation_id)
        THEN
            RAISE EXCEPTION 'Harness Run 归属身份不可变更'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_immutable_identity';
        END IF;
        IF OLD.conversation_id IS NULL AND NEW.conversation_id IS NOT NULL THEN
            RAISE EXCEPTION '已解除关联的来源身份不得重新绑定'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_detached_source';
        END IF;
        IF OLD.finished_at IS NULL AND NEW.finished_at IS NOT NULL AND EXISTS (
            SELECT 1 FROM agent.agent_runs WHERE parent_run_id = NEW.id AND finished_at IS NULL
        ) THEN
            RAISE EXCEPTION '主 Run 仍有未结束的子 Run'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_active_children';
        END IF;
        IF OLD.finished_at IS NOT NULL AND ROW(OLD.status, OLD.finished_at) IS DISTINCT FROM ROW(NEW.status, NEW.finished_at) THEN
            RAISE EXCEPTION 'Harness Run 的正式终态不可改写'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_terminal_immutable';
        END IF;
    END IF;
    IF NEW.parent_run_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.agent_runs AS parent
        WHERE parent.id = NEW.parent_run_id AND parent.id <> NEW.id
            AND parent.parent_run_id IS NULL AND parent.protocol_version = 2
            AND (parent.finished_at IS NULL OR (TG_OP = 'UPDATE' AND NEW.finished_at IS NOT NULL))
        FOR SHARE
    ) THEN
        RAISE EXCEPTION '子 Run 需要有效的所属主 Run'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_parent_kind';
    END IF;
    IF NEW.user_message_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.messages WHERE id = NEW.user_message_id
            AND conversation_id = NEW.conversation_id AND role = 'user'
    ) THEN
        RAISE EXCEPTION 'Run 请求消息必须是当前会话的用户消息'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_user_message_role';
    END IF;
    IF NEW.assistant_message_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM agent.messages WHERE id = NEW.assistant_message_id
            AND conversation_id = NEW.conversation_id AND role = 'assistant'
    ) THEN
        RAISE EXCEPTION 'Run 回复必须是当前会话的助手消息'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_agent_runs_assistant_message_role';
    END IF;
    RETURN NEW;
END;
$$;

COMMIT;

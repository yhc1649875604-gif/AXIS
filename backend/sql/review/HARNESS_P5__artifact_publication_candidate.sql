-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- 审核候选。审批时绑定目标实例、数据库、角色和本文件 SHA-256。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

DO $guard$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION '产物迁移的目标数据库、角色或实例标识与审核候选不符';
    END IF;
    IF to_regclass('agent.assets') IS NULL OR to_regclass('agent.agent_runs') IS NULL
        OR to_regclass('agent.run_executions') IS NULL THEN
        RAISE EXCEPTION '缺少已审核的前置资产、Run 或执行台账表';
    END IF;
END
$guard$;

CREATE TABLE agent.artifacts (
    asset_id uuid PRIMARY KEY REFERENCES agent.assets(id) ON DELETE RESTRICT,
    run_id bigint NOT NULL REFERENCES agent.agent_runs(id) ON DELETE RESTRICT,
    execution_id uuid NOT NULL UNIQUE,
    filename varchar(255) NOT NULL,
    title varchar(255) NOT NULL,
    expected_sha256 bytea,
    published_at timestamptz,
    deleted_at timestamptz,
    CONSTRAINT ck_artifacts_publication_evidence CHECK (
        (published_at IS NULL AND expected_sha256 IS NOT NULL AND octet_length(expected_sha256) = 32)
        OR (published_at IS NOT NULL AND expected_sha256 IS NULL)
    )
);
CREATE INDEX idx_artifacts_run_id ON agent.artifacts (run_id);

COMMENT ON TABLE agent.artifacts IS '正式产物和未结算的发布预留，复用资产身份、对象及归属。';
COMMENT ON COLUMN agent.artifacts.asset_id IS '预定资产 UUID，亦为正式产物 ID；与资产及其 OSS 身份一一对应。';
COMMENT ON COLUMN agent.artifacts.run_id IS '来源 Run ID；主子 Run 按来源主 Run 共同计量，禁止随会话或工作空间级联删除。';
COMMENT ON COLUMN agent.artifacts.execution_id IS '稳定发布操作 UUID；同一操作的补查与重试复用此身份，禁止重复登记。';
COMMENT ON COLUMN agent.artifacts.filename IS '用户可见文件名，不用于计算 OSS 键或访问权限。';
COMMENT ON COLUMN agent.artifacts.title IS '用户可见标题，不参与资源路径、身份及授权。';
COMMENT ON COLUMN agent.artifacts.expected_sha256 IS '发布预留时确定内容的 32 字节 SHA-256；发布后清空，核验值由资产保存。';
COMMENT ON COLUMN agent.artifacts.published_at IS '数据库正式发布的带时区时间；为空表示仍未完成对象核验和正式登记。';
COMMENT ON COLUMN agent.artifacts.deleted_at IS '开始删除并拒绝访问的带时区时间；为空表示未发起删除。';
COMMIT;

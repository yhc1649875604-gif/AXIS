-- DDL 从 DataGrip 历史恢复。适用尚未安装验证身份字段的旧版 assets 表。
-- 已安装环境仅对账。若已有不满足 ready 身份约束的旧数据，先审查并处理。
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
ALTER TABLE agent.assets
    ADD COLUMN oss_etag text,
    ADD COLUMN verified_sha256 bytea,
    ADD COLUMN verification_due_at timestamptz,
    ADD COLUMN verification_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN verification_error varchar(40);
COMMENT ON COLUMN agent.assets.oss_etag IS
    '后端从 OSS 获取并保存的强 ETag，保留双引号，用于 GetObject If-Match 条件读取';
COMMENT ON COLUMN agent.assets.verified_sha256 IS
    '后端对通过文件验证的完整原始字节计算的 SHA-256 二进制摘要，固定 32 字节';
COMMENT ON COLUMN agent.assets.verification_due_at IS
    '下次验证时间或运行中任务的恢复时间；NULL 表示未入队或暂停';
COMMENT ON COLUMN agent.assets.verification_attempts IS '本轮验证已领取次数';
COMMENT ON COLUMN agent.assets.verification_error IS '最近一次验证结果的安全原因码';
ALTER TABLE agent.assets
    ADD CONSTRAINT ck_assets_oss_etag
        CHECK (
            oss_etag IS NULL
            OR (octet_length(oss_etag) BETWEEN 3 AND 1024 AND oss_etag ~ '^"[!#-~]+"$')
        ),
    ADD CONSTRAINT ck_assets_verified_sha256
        CHECK (
            verified_sha256 IS NULL
            OR (octet_length(verified_sha256) = 32 AND oss_etag IS NOT NULL)
        ),
    ADD CONSTRAINT ck_assets_ready_identity
        CHECK (status <> 'ready' OR (oss_etag IS NOT NULL AND verified_sha256 IS NOT NULL)),
    ADD CONSTRAINT ck_assets_verification_attempts CHECK (verification_attempts >= 0);
CREATE INDEX idx_assets_verification_due
    ON agent.assets (bucket, verification_due_at, id)
    WHERE status = 'verifying' AND verification_due_at IS NOT NULL;
COMMIT;

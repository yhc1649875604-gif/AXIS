-- DataGrip 审核执行。两个冻结表在同一事务创建，任一失败均不建表。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog;

-- PostgreSQL 允许部分整型之间建外键，显式验证目标库父主键类型。
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute AS a
        JOIN pg_constraint AS c ON c.conrelid = a.attrelid
        WHERE a.attrelid = to_regclass('agent.users')
          AND a.attname = 'id' AND a.atttypid = 'bigint'::regtype
          AND NOT a.attisdropped AND c.contype = 'p'
          AND c.conkey = ARRAY[a.attnum]
    ) OR NOT EXISTS (
        SELECT 1
        FROM pg_attribute AS a
        JOIN pg_constraint AS c ON c.conrelid = a.attrelid
        WHERE a.attrelid = to_regclass('agent.assets')
          AND a.attname = 'id' AND a.atttypid = 'uuid'::regtype
          AND NOT a.attisdropped AND c.contype = 'p'
          AND c.conkey = ARRAY[a.attnum]
    ) THEN
        RAISE EXCEPTION 'P5.R02 缺少冻结契约要求的 users.bigint 或 assets.uuid 主键';
    END IF;
END;
$$;

CREATE TABLE agent.knowledge_bases (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name VARCHAR(100) NOT NULL,
    description TEXT,
    owner_user_id BIGINT NOT NULL
        REFERENCES agent.users(id) ON DELETE RESTRICT,
    shared_user_ids BIGINT[] NOT NULL DEFAULT '{}'::BIGINT[],
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ,

    CONSTRAINT ck_kb_name_nonblank CHECK (name ~ '[^[:space:]]'),
    CONSTRAINT ck_kb_shared_users CHECK (
        CASE
            WHEN COALESCE(array_ndims(shared_user_ids), 1) = 1 THEN
                array_position(shared_user_ids, NULL::BIGINT) IS NULL
                AND NOT (owner_user_id = ANY(shared_user_ids))
            ELSE FALSE
        END
    ),
    CONSTRAINT ck_kb_status CHECK (status IN ('active', 'disabled')),
    CONSTRAINT ck_kb_deleted_status CHECK (
        deleted_at IS NULL OR status = 'disabled'
    ),
    CONSTRAINT ck_kb_updated_at CHECK (updated_at >= created_at),
    CONSTRAINT ck_kb_deleted_at CHECK (
        deleted_at IS NULL OR deleted_at >= created_at
    )
);

CREATE INDEX idx_kb_owner_created
    ON agent.knowledge_bases (owner_user_id, created_at DESC);

CREATE INDEX idx_kb_shared_users
    ON agent.knowledge_bases USING GIN (shared_user_ids);

COMMENT ON TABLE agent.knowledge_bases IS 'RAG知识库：基本信息、所有者、共享权限及状态';
COMMENT ON COLUMN agent.knowledge_bases.id IS '知识库唯一标识';
COMMENT ON COLUMN agent.knowledge_bases.name IS '知识库名称';
COMMENT ON COLUMN agent.knowledge_bases.description IS '用户填写的知识库描述，业务层限制500字符';
COMMENT ON COLUMN agent.knowledge_bases.owner_user_id IS '知识库所有者用户ID';
COMMENT ON COLUMN agent.knowledge_bases.shared_user_ids IS '具有只读共享权限的用户ID数组';
COMMENT ON COLUMN agent.knowledge_bases.status IS '知识库状态；active 为启用，disabled 为停用；逻辑删除的库必须为 disabled。';
COMMENT ON COLUMN agent.knowledge_bases.created_at IS '创建时间';
COMMENT ON COLUMN agent.knowledge_bases.updated_at IS '最后更新时间，由业务层维护';
COMMENT ON COLUMN agent.knowledge_bases.deleted_at IS '逻辑删除时间，未删除时为NULL';

CREATE TABLE agent.knowledge_base_documents (
    document_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_version_id UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    knowledge_base_id UUID NOT NULL
        REFERENCES agent.knowledge_bases(id) ON DELETE RESTRICT,
    name VARCHAR(255) NOT NULL,
    source_asset_id UUID NOT NULL
        REFERENCES agent.assets(id) ON DELETE RESTRICT,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    progress SMALLINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT ck_kbd_name_nonblank CHECK (name ~ '[^[:space:]]'),
    CONSTRAINT ck_kbd_status CHECK (
        status IN ('pending', 'processing', 'needs_review',
                   'failed', 'ready', 'deleting')
    ),
    CONSTRAINT ck_kbd_progress CHECK (progress BETWEEN 0 AND 100),
    CONSTRAINT ck_kbd_ready_progress CHECK (
        (status = 'ready') = (progress = 100)
    )
);

CREATE UNIQUE INDEX uk_kbd_kb_name
    ON agent.knowledge_base_documents (knowledge_base_id, lower(btrim(name)));

CREATE INDEX idx_kbd_kb_created
    ON agent.knowledge_base_documents (knowledge_base_id, created_at DESC);

CREATE INDEX idx_kbd_asset
    ON agent.knowledge_base_documents (source_asset_id);

COMMENT ON TABLE agent.knowledge_base_documents IS '知识库文档，保存业务身份、原始文件引用及整体导入状态';
COMMENT ON COLUMN agent.knowledge_base_documents.document_id IS '文档主键';
COMMENT ON COLUMN agent.knowledge_base_documents.document_version_id IS '导入受理时固定的唯一技术版本 UUID；同一次导入重试继承该版本。';
COMMENT ON COLUMN agent.knowledge_base_documents.knowledge_base_id IS '所属知识库 ID';
COMMENT ON COLUMN agent.knowledge_base_documents.name IS '文档名称，同一知识库内规范化名称唯一';
COMMENT ON COLUMN agent.knowledge_base_documents.source_asset_id IS '原始文件 Asset ID';
COMMENT ON COLUMN agent.knowledge_base_documents.status IS '统一导入状态；pending 待领取、processing 处理中、needs_review 待复核、failed 失败、ready 已发布、deleting 正在删除。';
COMMENT ON COLUMN agent.knowledge_base_documents.progress IS '统一导入进度的整数百分比，范围 0 至 100；仅当状态为 ready 时等于 100。';
COMMENT ON COLUMN agent.knowledge_base_documents.created_at IS '创建时间';
COMMENT ON COLUMN agent.knowledge_base_documents.updated_at IS '最后修改时间，由业务层更新';

COMMIT;

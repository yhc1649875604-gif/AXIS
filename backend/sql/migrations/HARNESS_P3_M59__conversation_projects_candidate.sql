-- 仅作模板：目标实例编号必须经独立核验和审核后配置，未配置时中止。
-- M59 独立审核候选。目标实例须人工批准本文件及 SHA-256 后执行。
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev'
        OR current_user <> 'axis_review_role'
        OR (SELECT system_identifier FROM pg_control_system()) <> CAST('AXIS_TARGET_SYSTEM_ID' AS bigint) THEN
        RAISE EXCEPTION 'M59 目标实例、数据库或执行角色不匹配';
    END IF;
END;
$$;

CREATE TABLE agent.conversation_projects (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id bigint NOT NULL REFERENCES agent.users(id) ON DELETE RESTRICT,
    name varchar(100) NOT NULL CHECK (length(btrim(name)) > 0),
    default_device_id uuid REFERENCES agent.client_devices(id) ON DELETE RESTRICT,
    default_grant_id uuid,
    CONSTRAINT uq_conversation_projects_user_id UNIQUE (user_id, id),
    CONSTRAINT ck_conversation_projects_device_grant_pair
        CHECK ((default_device_id IS NULL) = (default_grant_id IS NULL))
);
COMMENT ON TABLE agent.conversation_projects IS '用户的会话分组及可选默认工作目录引用；授权由可信设备文件桥接核验。';
COMMENT ON COLUMN agent.conversation_projects.id IS '项目分组的服务端 UUID 主键。';
COMMENT ON COLUMN agent.conversation_projects.user_id IS '项目所有者账号 ID，关联 agent.users.id，用于同用户会话归属校验。';
COMMENT ON COLUMN agent.conversation_projects.name IS '项目显示名称，去除首尾空白后非空，最多 100 字符。';
COMMENT ON COLUMN agent.conversation_projects.default_device_id IS '可选默认目录所属的可信设备 UUID，关联 agent.client_devices.id；与 default_grant_id 同时为空或非空。';
COMMENT ON COLUMN agent.conversation_projects.default_grant_id IS '可选设备本地目录授权的 UUID 引用；须与项目所有者及设备共同核验有效性，空值表示未绑定，无真实路径。';

ALTER TABLE agent.conversations
    ADD COLUMN project_id uuid,
    ADD CONSTRAINT fk_conversations_user_project FOREIGN KEY (user_id, project_id)
        REFERENCES agent.conversation_projects(user_id, id) ON DELETE RESTRICT;
CREATE INDEX idx_conversations_user_project_id ON agent.conversations (user_id, project_id, id DESC);
COMMENT ON COLUMN agent.conversations.project_id IS '所属项目分组 UUID，按会话所有者关联 agent.conversation_projects；空值表示普通会话。';

ALTER TABLE agent.messages
    ADD COLUMN origin_device_id uuid REFERENCES agent.client_devices(id) ON DELETE RESTRICT;
COMMENT ON COLUMN agent.messages.origin_device_id IS '当前用户消息发起时经可信桌面连接核验的设备 UUID，用于原请求、排队和恢复选择默认项目目录；普通网页、旧消息及助手消息为空，不构成文件授权。';
COMMIT;

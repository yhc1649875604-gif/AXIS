-- 来源：langgraph-checkpoint-postgres 3.2.0 的 AsyncPostgresSaver.MIGRATIONS。

-- DataGrip 审核后用 Auto-commit 执行。CONCURRENTLY 语句需要事务外运行。

-- 仅用于首次初始化的独立 checkpoint schema，部分执行后先核对 ledger。

CREATE SCHEMA IF NOT EXISTS agent_checkpoint;

SET search_path = agent_checkpoint;

DO $$ BEGIN
        IF to_regclass('agent_checkpoint.checkpoint_migrations') IS NOT NULL THEN
            RAISE EXCEPTION 'checkpoint migration ledger exists; inspect before applying';
        END IF;
    END $$;

CREATE TABLE IF NOT EXISTS checkpoint_migrations (
    v INTEGER PRIMARY KEY
);

INSERT INTO checkpoint_migrations (v) VALUES (0);

CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

INSERT INTO checkpoint_migrations (v) VALUES (1);

CREATE TABLE IF NOT EXISTS checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);

INSERT INTO checkpoint_migrations (v) VALUES (2);

CREATE TABLE IF NOT EXISTS checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

INSERT INTO checkpoint_migrations (v) VALUES (3);

ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP not null;

INSERT INTO checkpoint_migrations (v) VALUES (4);

SELECT 1;

INSERT INTO checkpoint_migrations (v) VALUES (5);

CREATE INDEX CONCURRENTLY IF NOT EXISTS checkpoints_thread_id_idx ON checkpoints(thread_id);

INSERT INTO checkpoint_migrations (v) VALUES (6);

CREATE INDEX CONCURRENTLY IF NOT EXISTS checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id);

INSERT INTO checkpoint_migrations (v) VALUES (7);

CREATE INDEX CONCURRENTLY IF NOT EXISTS checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id);

INSERT INTO checkpoint_migrations (v) VALUES (8);

ALTER TABLE checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';

INSERT INTO checkpoint_migrations (v) VALUES (9);

RESET search_path;

-- 中文描述作为完成框架初始化后的独立元数据补充。
COMMENT ON TABLE agent_checkpoint.checkpoint_blobs IS 'LangGraph 检查点按通道和版本存储的序列化状态值。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_blobs.thread_id IS 'LangGraph 运行线程标识；平台按运行范围生成，用于定位同一运行的恢复状态。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_blobs.checkpoint_ns IS 'LangGraph 检查点命名空间；空字符串表示根图，子图使用相应命名空间。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_blobs.channel IS '图状态通道名称，用于将值与检查点的通道版本对应。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_blobs.version IS '框架生成的通道值版本标识，与线程、命名空间及通道组合唯一。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_blobs.type IS '框架序列化格式类型；empty 表示该版本没有通道值。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_blobs.blob IS '框架序列化的通道值二进制；没有通道值时为空。';

COMMENT ON TABLE agent_checkpoint.checkpoint_migrations IS 'LangGraph PostgreSQL 检查点存储的框架迁移账本。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_migrations.v IS '框架内部已完成的迁移步骤编号；从 0 起，主键防止重复登记同一步。';

COMMENT ON TABLE agent_checkpoint.checkpoint_writes IS 'LangGraph 与检查点相关的任务待提交写入及中断恢复记录。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.thread_id IS 'LangGraph 运行线程标识；平台按运行范围生成，用于定位同一运行的恢复状态。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.checkpoint_ns IS 'LangGraph 检查点命名空间；空字符串表示根图，子图使用相应命名空间。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.checkpoint_id IS '关联的检查点标识，用于恢复该检查点下尚待处理的写入。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.task_id IS '发出此写入的 LangGraph 图任务标识。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.idx IS '任务写入序号；普通写入使用非负序号，-1 错误、-2 调度、-3 中断、-4 恢复由框架保留。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.channel IS '写入目标通道，含框架控制通道和普通图状态通道。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.type IS '该写入值的框架序列化格式类型，可为空以兼容历史存储。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.blob IS '该写入值的序列化二进制内容。';
COMMENT ON COLUMN agent_checkpoint.checkpoint_writes.task_path IS '框架图任务路径，用于有序重放；默认为空字符串。';

COMMENT ON TABLE agent_checkpoint.checkpoints IS 'LangGraph 检查点快照；按线程、命名空间和检查点标识保存图恢复状态。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.thread_id IS 'LangGraph 运行线程标识；平台按运行范围生成，用于定位同一运行的恢复状态。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.checkpoint_ns IS 'LangGraph 检查点命名空间；空字符串表示根图，子图使用相应命名空间。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.checkpoint_id IS '同一线程命名空间内的检查点标识。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.parent_checkpoint_id IS '上一检查点标识；无父检查点时为空。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.type IS '框架保留的检查点类型字段；当前存储器主路径可为空。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.checkpoint IS '框架持久化的检查点 JSONB；包含图状态和通道版本等恢复信息。';
COMMENT ON COLUMN agent_checkpoint.checkpoints.metadata IS '框架检查点元数据 JSONB；默认空对象，用于关联和筛选运行记录。';

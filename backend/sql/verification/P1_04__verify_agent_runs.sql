-- P1.4：DataGrip 七项结构检查。写入约束行为由隔离库集成测试验证。
SELECT
    -- 16 个字段是否完整
    (
        SELECT COUNT(*) = 16
        FROM information_schema.columns
        WHERE table_schema = 'agent'
          AND table_name = 'agent_runs'
    ) AS columns_ok,

    -- 4 个外键是否存在
    (
        SELECT COUNT(*) = 4
        FROM pg_constraint
        WHERE conrelid = 'agent.agent_runs'::regclass
          AND contype = 'f'
    ) AS foreign_keys_ok,

    -- 2 个 UNIQUE 约束
    (
        SELECT COUNT(*) = 2
        FROM pg_constraint
        WHERE conrelid = 'agent.agent_runs'::regclass
          AND contype = 'u'
    ) AS unique_constraints_ok,

    -- 9 个 CHECK 约束
    (
        SELECT COUNT(*) = 9
        FROM pg_constraint
        WHERE conrelid = 'agent.agent_runs'::regclass
          AND contype = 'c'
    ) AS check_constraints_ok,

    -- 6 个索引（包含主键和唯一约束对应索引）
    (
        SELECT COUNT(*) = 6
        FROM pg_indexes
        WHERE schemaname = 'agent'
          AND tablename = 'agent_runs'
    ) AS indexes_ok,

    -- 16 个字段都具有数据库描述
    (
        SELECT COUNT(*) = 16
        FROM pg_attribute
        WHERE attrelid = 'agent.agent_runs'::regclass
          AND attnum > 0
          AND NOT attisdropped
          AND col_description(attrelid, attnum) IS NOT NULL
    ) AS column_comments_ok,

    -- 表本身也具有中文描述
    (
        SELECT obj_description(
            'agent.agent_runs'::regclass,
            'pg_class'
        ) IS NOT NULL
    ) AS table_comment_ok;

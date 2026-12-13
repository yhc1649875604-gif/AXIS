-- 待专项审核。与现有 P2_09 脚本在同一连接依次执行，错误即停止。
BEGIN READ ONLY;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.04 仅允许在 harness_p1_dev 初始化，当前连接为 %', current_database();
    END IF;
    IF to_regclass('agent.run_executions') IS NULL OR to_regnamespace('agent_checkpoint') IS NOT NULL THEN
        RAISE EXCEPTION 'P1.03 台账缺失或 Checkpoint Schema 已存在，须核查目录';
    END IF;
    IF EXISTS (SELECT 1 FROM agent.agent_runs WHERE status IN ('pending', 'running', 'waiting', 'paused')) THEN
        RAISE EXCEPTION '存在活跃 Run，停止初始化';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
        AND pid <> pg_backend_pid() AND backend_type = 'client backend') THEN
        RAISE EXCEPTION '存在其他连接，停止初始化';
    END IF;
END;
$$;
SELECT current_database() AS database_name, current_user AS connected_role,
       current_setting('port') AS port, current_setting('server_version_num') AS server_version_num,
       to_regnamespace('agent_checkpoint') IS NULL AS checkpoint_schema_absent;
COMMIT;

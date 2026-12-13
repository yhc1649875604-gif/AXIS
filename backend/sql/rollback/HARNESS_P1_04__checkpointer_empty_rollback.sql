-- 待专项审核。仅回退首次初始化且尚无任何快照数据的四张表。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'harness_p1_dev' THEN
        RAISE EXCEPTION 'P1.04 仅允许在 harness_p1_dev 回退，当前连接为 %', current_database();
    END IF;
END;
$$;
SET LOCAL lock_timeout = '5s';
LOCK TABLE agent_checkpoint.checkpoint_migrations, agent_checkpoint.checkpoints,
    agent_checkpoint.checkpoint_blobs, agent_checkpoint.checkpoint_writes IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent_checkpoint.checkpoints)
        OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_blobs)
        OR EXISTS (SELECT 1 FROM agent_checkpoint.checkpoint_writes) THEN
        RAISE EXCEPTION '存在持久执行现场，不允许回退初始化';
    END IF;
END;
$$;
DROP TABLE agent_checkpoint.checkpoint_writes, agent_checkpoint.checkpoint_blobs,
    agent_checkpoint.checkpoints, agent_checkpoint.checkpoint_migrations RESTRICT;
DROP SCHEMA agent_checkpoint RESTRICT;
COMMIT;

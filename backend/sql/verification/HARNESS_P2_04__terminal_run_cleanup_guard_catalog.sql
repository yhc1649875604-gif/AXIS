-- 只读：核验保护函数与完整触发器目录，无业务正文。
BEGIN READ ONLY;
SELECT current_database(), current_user, inet_server_addr(), inet_server_port();
SELECT p.oid::regprocedure AS function_name, md5(p.prosrc) AS body_md5,
       pg_get_functiondef(p.oid) AS definition
FROM pg_proc p WHERE p.oid = to_regprocedure('agent.guard_harness_run_write()');
SELECT tgname, tgenabled, pg_get_triggerdef(oid) FROM pg_trigger
WHERE tgrelid = 'agent.agent_runs'::regclass AND NOT tgisinternal ORDER BY tgname;
SELECT conname, convalidated, pg_get_constraintdef(oid) FROM pg_constraint
WHERE conrelid = 'agent.agent_runs'::regclass ORDER BY conname;
SELECT status, count(*) FROM agent.agent_runs GROUP BY status ORDER BY status;
SELECT status, count(*) FROM agent.run_executions GROUP BY status ORDER BY status;
COMMIT;

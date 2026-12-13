"""单虚拟机切换前只读检查。只报告阻断项，不接管、取消或重试旧任务。"""

import os

import psycopg
from psycopg.rows import dict_row


def main():
    from app.core.config import settings
    from app.harness.repositories.agent_run_repository import ACTIVE_STATES
    from app.harness.services.harness_chat import harness_conninfo
    from app.harness.services.harness_events import WORKER_LOCK

    # 审核目标和运行配置分别读取，不从正在连接的实例反推预期身份。
    host = os.environ["AXIS_TARGET_HOST"]
    port = int(os.environ["AXIS_TARGET_PORT"])
    role = os.environ["AXIS_TARGET_ROLE"]
    system_id = int(os.environ["AXIS_TARGET_SYSTEM_ID"])
    if not host or not role or system_id <= 0 or (settings.db_host, settings.db_port, settings.db_user) != (host, port, role):
        raise SystemExit("数据库连接参数与审核目标不符，停止切换。")
    if (settings.db_password.get_secret_value().strip() in {"", "your_password"}
            or settings.dp_llm_api_key.strip() in {"", "your_deepseek_key"}
            or len(settings.jwt_secret_key.get_secret_value()) < 48):
        raise SystemExit("请先在 deploy/local/runtime.env 中完成数据库、DeepSeek 和登录密钥配置。")
    with psycopg.connect(
        harness_conninfo(settings),
        application_name="axis_cutover_preflight",
        options="-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000",
    ) as db:
        db.read_only = True
        db.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        identity = db.execute(
            """SELECT current_database(), current_user, inet_server_port(),
                      system_identifier, current_setting('transaction_read_only'),
                      rolsuper OR rolcreaterole OR rolcreatedb,
                      current_setting('server_version_num')::integer / 10000
               FROM pg_catalog.pg_control_system(), pg_catalog.pg_roles
               WHERE rolname=current_user"""
        ).fetchone()
        if identity != (
            settings.db_name,
            settings.db_user,
            port,
            system_id,
            "on",
            False,
            16,
        ):
            raise SystemExit("数据库身份、角色权限或只读状态不符，停止切换。")

        # 只查看原 Worker 的锁，不尝试获取它。真正选举仍由 Harness Worker 完成。
        with db.cursor(row_factory=dict_row) as cur:
            checks = cur.execute(
                """SELECT (SELECT array_agg(v ORDER BY v) FROM agent_checkpoint.checkpoint_migrations)
                       IS DISTINCT FROM ARRAY[0,1,2,3,4,5,6,7,8,9] AS "检查点版本不匹配",
                   to_regclass('agent.conversation_titles') IS NULL OR to_regclass('agent.artifacts') IS NULL
                       OR to_regclass('agent.user_memories') IS NULL AS "缺少后期业务表",
                   EXISTS (
                       SELECT FROM pg_catalog.pg_locks
                       WHERE locktype='advisory' AND granted AND mode='ExclusiveLock'
                         AND database=(SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database())
                         AND classid=0 AND objid=%s AND objsubid=1
                   ) AS "原执行服务仍在运行",
                   EXISTS (SELECT FROM agent.agent_runs WHERE status=ANY(%s)) AS "任务尚未结束",
                   EXISTS (SELECT FROM agent.run_executions WHERE status='unknown') AS "调用结果待核实",
                   EXISTS (SELECT FROM agent.run_executions WHERE status IN ('waiting','running')) AS "调用尚未结束",
                   EXISTS (SELECT FROM agent.run_requests WHERE status='pending') AS "有待处理请求",
                   EXISTS (SELECT FROM agent.approvals WHERE status='pending') AS "有待处理审批或补充输入",
                   EXISTS (SELECT FROM agent.assets WHERE status='verifying') AS "附件正在验真"
                """,
                (WORKER_LOCK, [state.value for state in ACTIVE_STATES]),
            ).fetchone()
    blockers = [name for name, blocked in checks.items() if blocked]
    if blockers:
        raise SystemExit("未切换：" + "、".join(blockers) + "。")
    print("现有数据库身份及在途任务检查通过。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # 包括配置校验错误在内，不在服务日志中展开环境变量或连接详情。
        raise SystemExit(
            f"无法完成只读检查（{type(exc).__name__}），停止切换。"
        ) from None

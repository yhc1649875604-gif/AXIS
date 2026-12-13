"""离线生成自托管候选文件。不读现有 .env，不连接数据库，不执行 SQL。"""

import argparse
from hashlib import sha256
from pathlib import Path
import re
import secrets

HERE = Path(__file__).resolve().parent
SQL = HERE.parent / 'sql'
# 有依赖顺序，不扫描目录。P4 自建共享记忆表；Asset 基线已含验真字段。
SOURCES = (
    'review/AXIS_EMPTY__base_candidate.sql',
    'migrations/P1_04__create_agent_runs.sql',
    'migrations/P5_R02__rag_business_tables.sql',
    'migrations/HARNESS_P1_01__run_contract.sql',
    'migrations/HARNESS_P1_03__execution_ledger.sql',
    'migrations/P2_09__langgraph_checkpointer_3_2_0.sql',
    'migrations/HARNESS_P1_05__run_events.sql',
    'migrations/HARNESS_P2_01__run_requests.sql',
    'migrations/HARNESS_P2_02__approvals.sql',
    'migrations/HARNESS_P2_03__background_execution_metadata.sql',
    'migrations/HARNESS_P2_04__terminal_run_cleanup_guard.sql',
    'review/HARNESS_P3__workspace_devices_extensions.sql',
    'migrations/HARNESS_P3_M59__conversation_projects_candidate.sql',
    'review/HARNESS_P4__database_candidate.sql',
    'review/HARNESS_P4__summary_capacity_candidate.sql',
    'review/HARNESS_P5__artifact_publication_candidate.sql',
    'review/HARNESS_P5__resume_source_candidate.sql',
    'review/HARNESS_P5_MVP__model_execution_result_capacity.sql',
    'review/AXIS_UX2__conversation_titles_candidate.sql',
    'verification/DB_01__catalog_chinese_descriptions_verify.sql',
)


def prepare(folder: Path, *, host: str, port: int, role: str, system_id: int) -> str:
    if not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', role) or role in {'postgres', 'axis_review_role'}:
        raise ValueError('请使用专用的普通角色名（小写字母、数字、下划线）')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}', host) or not 1 <= port <= 65535:
        raise ValueError('需要主机名或 IPv4 和直连端口，不接受连接串')
    if not 0 < system_id < 2**63:
        raise ValueError('请核对 PostgreSQL 实例编号')

    sql = f'-- 空库审核候选：{host}:{port} / harness_p1_dev / {role} / {system_id}\n'
    for name in SOURCES:
        source = (SQL / name).read_text(encoding='utf-8')
        sql += f'\n-- === {name} ===\n{source.rstrip()}\n'
    sql = (sql.replace("'axis_review_role'", f"'{role}'")
           .replace('AXIS_TARGET_SYSTEM_ID', str(system_id))
           .replace('AXIS_TARGET_PORT', str(port)))
    data = sql.encode('utf-8')
    folder.mkdir(mode=0o700, exist_ok=False)
    (folder / 'bootstrap.sql').write_bytes(data)
    (folder / 'target.env').write_text(
        f'AXIS_TARGET_HOST={host}\nAXIS_TARGET_PORT={port}\n'
        f'AXIS_TARGET_ROLE={role}\nAXIS_TARGET_SYSTEM_ID={system_id}\n', encoding='utf-8')
    runtime = folder / 'runtime.env'
    runtime.touch(mode=0o600, exist_ok=False)
    runtime.write_text(
        '# 只填下面两项。Compose 按原文读取，一行一个值，不加引号。\n'
        'DB_PASSWORD=\nDP_LLM_API_KEY=\n\n'
        f'DB_HOST={host}\nDB_PORT={port}\nDB_USER={role}\n'
        f'JWT_SECRET_KEY={secrets.token_urlsafe(48)}\nDEVICE_BRIDGE_ENABLED=false\n',
        encoding='utf-8')
    return sha256(data).hexdigest()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True, help='从容器可达的独立 PostgreSQL 主机')
    parser.add_argument('--port', default=5432, type=int)
    parser.add_argument('--role', required=True)
    parser.add_argument('--system-id', required=True, type=int)
    args = parser.parse_args()
    try:
        digest = prepare(HERE / 'local', **vars(args))
    except FileExistsError:
        parser.error('deploy/local 已存在，未覆盖。请先核对并安全保管上一份配置。')
    except ValueError as error:
        parser.error(str(error))
    print(f'{digest}  deploy/local/bootstrap.sql')
    print('仅已生成。请审核目标和 SQL；未连接数据库。密钥只填入 deploy/local/runtime.env。')

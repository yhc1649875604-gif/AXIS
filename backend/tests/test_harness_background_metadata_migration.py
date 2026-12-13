"""P2.03 candidate schema only: exact guarded SQL against a disposable PostgreSQL 16."""
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb
from test_agent_runs_migration import assert_violation, insert_run, pg16
from test_harness_approvals_migration import MIGRATION as P202, prepared
from test_harness_run_requests_migration import SQL, assert_refused, target

MIGRATION = (SQL / 'migrations/HARNESS_P2_03__background_execution_metadata.sql').read_text()
ROLLBACK = (SQL / 'rollback/HARNESS_P2_03__background_execution_metadata_empty_rollback.sql').read_text()


@pytest.fixture
def pre_p203(prepared):
    conn, refs = prepared
    conn.execute(P202)
    return conn, refs


def test_guard_preconditions_and_connections(pg16, pre_p203):
    with pg16('empty_baseline') as wrong:
        for statement in (MIGRATION, ROLLBACK):
            assert_refused(wrong, statement, '只允许在 harness_p1_dev')
    conn, refs = pre_p203
    with pg16('harness_p1_dev'):
        assert_refused(conn, MIGRATION, '关闭目标库的其他客户端连接')
    insert_run(conn, refs)
    assert_refused(conn, MIGRATION, '安全收口现有未终态 Run')


def test_missing_p202_structure(target):
    conn, _ = target
    assert_refused(conn, MIGRATION, '缺少已批准的 P2.02 前置结构')


def test_old_ledger_data_and_catalog_reversible(pre_p203):
    conn, refs = pre_p203
    run = insert_run(conn, refs, status='completed', assistant_message_id=refs['assistant_id'],
                     finished_at=conn.execute('SELECT clock_timestamp()').fetchone()[0])
    conn.execute('''INSERT INTO agent.run_executions
        (execution_id, attempt, run_id, kind, invocation_key, operation, run_generation,
         status, result, started_at, finished_at)
        VALUES (%s,1,%s,'tool',%s,'synthetic_read',1,'succeeded','{"value":1}',clock_timestamp(),clock_timestamp())''',
        (uuid4(), run, 'a' * 64))
    original = conn.execute('SELECT * FROM agent.run_executions').fetchall()
    comment = conn.execute("SELECT obj_description('agent.run_executions'::regclass)").fetchone()[0]
    conn.execute(MIGRATION)
    assert conn.execute('SELECT * FROM agent.run_executions').fetchall() == [(*row, None, None) for row in original]
    columns = conn.execute("""SELECT attname, col_description(attrelid, attnum)
        FROM pg_attribute WHERE attrelid='agent.run_executions'::regclass AND attnum>0 AND NOT attisdropped""").fetchall()
    assert len(columns) == 18
    assert all(value and any('\u4e00' <= char <= '\u9fff' for char in value) for _, value in columns)
    assert conn.execute("SELECT count(*) FROM pg_constraint WHERE conrelid='agent.run_executions'::regclass AND convalidated").fetchone() == (12,)
    assert conn.execute("SELECT count(*) FROM pg_index WHERE indrelid='agent.run_executions'::regclass AND indisvalid").fetchone() == (5,)
    conn.execute(ROLLBACK)
    assert conn.execute('SELECT * FROM agent.run_executions').fetchall() == original
    assert conn.execute("SELECT obj_description('agent.run_executions'::regclass)").fetchone() == (comment,)


def test_acceptance_and_consumption_contract(pre_p203):
    conn, refs = pre_p203
    conn.execute(MIGRATION)
    run = insert_run(conn, refs)
    payload = {'message_id': 'synthetic-message', 'tool_call_id': 'synthetic-call', 'arguments': {'value': 1},
               'configuration_fingerprint': 'b' * 64}

    def add(value, *, attempt=1, kind='tool'):
        identity = uuid4()
        conn.execute('''INSERT INTO agent.run_executions
            (execution_id,attempt,run_id,kind,invocation_key,operation,run_generation,status,reserved_tokens,background_request)
            VALUES (%s,%s,%s,%s,%s,'synthetic_read',1,'waiting',%s,%s)''',
            (identity, attempt, run, kind, identity.hex * 2, 1 if kind == 'model' else 0, Jsonb(value)))
        return identity

    for value in ({}, {**payload, 'unexpected': True}, {**payload, 'arguments': []},
                  {**payload, 'configuration_fingerprint': 'invalid'}, {**payload, 'message_id': None},
                  {**payload, 'arguments': {'value': 'x' * 262144}}):
        assert_violation(conn, '23514', 'ck_run_executions_background_request', lambda: add(value))
    assert_violation(conn, '23514', 'ck_run_executions_background_request', lambda: add(payload, attempt=2))
    assert_violation(conn, '23514', 'ck_run_executions_background_request', lambda: add(payload, kind='model'))
    task = add(payload)
    assert conn.execute('SELECT status,result,background_consumed_at FROM agent.run_executions WHERE execution_id=%s', (task,)).fetchone() == ('waiting', None, None)

    def consume():
        conn.execute('UPDATE agent.run_executions SET background_consumed_at=clock_timestamp() WHERE execution_id=%s', (task,))

    assert_violation(conn, '23514', 'ck_run_executions_background_consumption', consume)
    conn.execute("UPDATE agent.run_executions SET status='running',started_at=clock_timestamp() WHERE execution_id=%s", (task,))
    assert_violation(conn, '23514', 'ck_run_executions_background_consumption', consume)
    conn.execute("UPDATE agent.run_executions SET status='unknown',error_code='worker_lost',finished_at=clock_timestamp() WHERE execution_id=%s", (task,))
    assert_violation(conn, '23514', 'ck_run_executions_background_consumption', consume)
    conn.execute("UPDATE agent.run_executions SET status='succeeded',error_code=NULL,result='{\"value\":1}' WHERE execution_id=%s", (task,))
    consume()
    assert conn.execute('SELECT background_consumed_at IS NOT NULL FROM agent.run_executions WHERE execution_id=%s', (task,)).fetchone() == (True,)
    assert_refused(conn, ROLLBACK, '存在后台受理或消费记录')

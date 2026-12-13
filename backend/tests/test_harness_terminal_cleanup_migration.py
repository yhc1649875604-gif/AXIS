"""P2.04 candidate only, exercised on an isolated PostgreSQL 16 fixture."""
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from test_agent_runs_migration import assert_violation, insert_run, pg16
from test_harness_approvals_migration import prepared
from test_harness_background_metadata_migration import MIGRATION as P203, pre_p203
from test_harness_run_requests_migration import SQL, assert_refused, target

MIGRATION = (SQL / 'migrations/HARNESS_P2_04__terminal_run_cleanup_guard.sql').read_text()
ROLLBACK = (SQL / 'rollback/HARNESS_P2_04__terminal_run_cleanup_guard_rollback.sql').read_text()
BODY = "SELECT md5(prosrc) FROM pg_proc WHERE oid='agent.guard_harness_run_write()'::regprocedure"


@pytest.fixture
def pre_p204(pre_p203):
    conn, refs = pre_p203
    conn.execute(P203)
    conn.execute((SQL / 'migrations/HARNESS_P1_05__run_events.sql').read_text())
    return conn, refs


def root(conn, refs, **values):
    return insert_run(conn, refs, protocol_version=2, source_conversation_id=refs['conversation_id'], **values)


def terminal(conn, refs):
    return root(conn, refs, status='completed', assistant_message_id=refs['assistant_id'], result_completeness='complete',
                finished_at=conn.execute('SELECT clock_timestamp()').fetchone()[0])


def detach(conn, refs):
    with conn.transaction():
        conn.execute('''UPDATE agent.agent_runs SET conversation_id=NULL,user_message_id=NULL,
            assistant_message_id=NULL,result_completeness=NULL,lease_expires_at=NULL
            WHERE source_conversation_id=%s AND user_id=%s''', (refs['conversation_id'], refs['user_id']))
        conn.execute('DELETE FROM agent.messages WHERE conversation_id=%s', (refs['conversation_id'],))
        conn.execute('DELETE FROM agent.conversations WHERE id=%s', (refs['conversation_id'],))


def refuse_delete(conn, run):
    assert_violation(conn, '23514', 'ck_agent_runs_harness_delete',
                     lambda: conn.execute('DELETE FROM agent.agent_runs WHERE id=%s', (run,)))


def test_p204_wrong_target_and_activity(pg16, pre_p204):
    with pg16('empty_baseline') as wrong:
        for statement in (MIGRATION, ROLLBACK):
            assert_refused(wrong, statement, '只允许在 harness_p1_dev')
    conn, refs = pre_p204
    with pg16('harness_p1_dev'):
        assert_refused(conn, MIGRATION, '关闭目标库的其他客户端连接')
    root(conn, refs)
    assert_refused(conn, MIGRATION, '安全收口现有执行及实际占用')
    assert conn.execute(BODY).fetchone() == ('d5c36fe75b43b74ce2aeb1f5293f90e2',)


def test_p204_function_only_roundtrip(pre_p204):
    conn, refs = pre_p204
    run = terminal(conn, refs)
    original = conn.execute('SELECT * FROM agent.agent_runs').fetchall()
    original_definition = conn.execute("SELECT pg_get_functiondef('agent.guard_harness_run_write()'::regprocedure)").fetchone()
    triggers = conn.execute("SELECT tgname,pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid='agent.agent_runs'::regclass ORDER BY tgname").fetchall()
    conn.execute(MIGRATION)
    assert conn.execute(BODY).fetchone() == ('a1cb2984c83f011dc776c3edca8ce480',)
    assert conn.execute('SELECT * FROM agent.agent_runs').fetchall() == original
    refuse_delete(conn, run)
    assert conn.execute("SELECT tgname,pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid='agent.agent_runs'::regclass ORDER BY tgname").fetchall() == triggers
    assert_refused(conn, MIGRATION, '保护函数与审核基线不一致')
    conn.execute(ROLLBACK)
    assert conn.execute("SELECT pg_get_functiondef('agent.guard_harness_run_write()'::regprocedure)").fetchone() == original_definition
    assert conn.execute('SELECT * FROM agent.agent_runs').fetchall() == original


def test_p204_detached_terminal_and_official_checkpoint_cleanup(pre_p204):
    conn, refs = pre_p204
    conn.execute(MIGRATION)
    run = terminal(conn, refs)
    refuse_delete(conn, run)
    with psycopg.connect(conn.info.dsn, options='-c search_path=agent_checkpoint', autocommit=True, row_factory=dict_row) as checkpoint:
        saver = PostgresSaver(checkpoint)
        config = {'configurable': {'thread_id': str(run), 'checkpoint_ns': ''}}
        checkpoint_value = empty_checkpoint()
        saver.put(config, checkpoint_value, {'source': 'input', 'step': 0, 'parents': {}}, {})
        assert saver.get_tuple(config) is not None
        detach(conn, refs)
        refuse_delete(conn, run)
        saver.delete_thread(str(run))
        assert saver.get_tuple(config) is None
    assert conn.execute('DELETE FROM agent.agent_runs WHERE id=%s RETURNING id', (run,)).fetchone() == (run,)
    assert conn.execute('SELECT count(*) FROM agent.agent_runs WHERE id=%s', (run,)).fetchone() == (0,)


def test_p204_preserve_parent_and_unknown_dependencies(pre_p204):
    conn, refs = pre_p204
    conn.execute(MIGRATION)
    parent = root(conn, refs)
    refuse_delete(conn, parent)
    child = root(conn, refs, user_message_id=None, parent_run_id=parent)
    conn.execute("UPDATE agent.agent_runs SET status='completed',finished_at=clock_timestamp() WHERE id=%s", (child,))
    conn.execute("UPDATE agent.agent_runs SET status='completed',assistant_message_id=%s,result_completeness='complete',finished_at=clock_timestamp() WHERE id=%s", (refs['assistant_id'], parent))
    identity = uuid4()
    conn.execute('''INSERT INTO agent.run_executions
        (execution_id,attempt,run_id,kind,invocation_key,operation,run_generation,status,error_code,started_at,finished_at)
        VALUES (%s,1,%s,'tool',%s,'synthetic_read',1,'unknown','fixture_unconfirmed',clock_timestamp(),clock_timestamp())''', (identity, child, 'd' * 64))
    detach(conn, refs)
    refuse_delete(conn, parent)
    refuse_delete(conn, child)
    assert conn.execute('SELECT id,user_id,source_conversation_id,conversation_id FROM agent.agent_runs ORDER BY id').fetchall() == [
        (parent, refs['user_id'], refs['conversation_id'], None), (child, refs['user_id'], refs['conversation_id'], None)]
    assert conn.execute('SELECT status FROM agent.run_executions WHERE execution_id=%s', (identity,)).fetchone() == ('unknown',)

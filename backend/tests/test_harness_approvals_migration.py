"""P2.02 candidate SQL on an independent PostgreSQL 16 test server."""

from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from test_agent_runs_migration import (
    assert_violation,
    execute_harness_fixture_sql,
    insert_run,
    pg16,
)
from test_harness_run_requests_migration import (
    MIGRATION as P201,
    SQL,
    assert_refused,
    new_user_message,
    target,
)

from app.harness.models.approval import Approval

MIGRATION = (SQL / "migrations/HARNESS_P2_02__approvals.sql").read_text()
ROLLBACK = (SQL / "rollback/HARNESS_P2_02__approvals_empty_rollback.sql").read_text()


@pytest.fixture
def prepared(target):
    conn, refs = target
    conn.execute(P201)
    execute_harness_fixture_sql(
        conn, (SQL / "migrations/HARNESS_P1_03__execution_ledger.sql").read_text()
    )
    conn.execute("CREATE SCHEMA agent_checkpoint")
    with psycopg.connect(
        conn.info.dsn, options="-c search_path=agent_checkpoint", autocommit=True, row_factory=dict_row,
    ) as checkpoint:
        PostgresSaver(checkpoint).setup()
    return conn, refs


def create_request(conn, refs, run, kind, key):
    return conn.execute(
        """INSERT INTO agent.approvals
           (user_id, run_id, source_conversation_id, request_kind, request_key,
            target_id, request_payload, request_hash)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (refs["user_id"], run, refs["conversation_id"], kind, key, uuid4(), Jsonb({"synthetic": True}), "a" * 64),
    ).fetchone()[0]


def respond(conn, row, status, decision, *, response=None, message=None, payload=None):
    conn.execute(
        """UPDATE agent.approvals
           SET response_id=%s, status=%s, decision=%s, response_hash=%s,
               input_message_id=%s, decision_payload=%s, decided_at=clock_timestamp()
           WHERE id=%s""",
        (response or uuid4(), status, decision, "b" * 64, message, Jsonb(payload) if payload else None, row),
    )


def test_p202_refuses_wrong_database_and_missing_prerequisites(pg16, target):
    with pg16("empty_baseline") as wrong:
        for sql in (MIGRATION, ROLLBACK):
            assert_refused(wrong, sql, "仅允许 harness_p1_dev")
    conn, _ = target
    assert_refused(conn, MIGRATION, "缺少前置调度、台账或 Checkpoint 结构")
    assert conn.execute("SELECT to_regclass('agent.approvals')").fetchone() == (None,)


def test_p202_refuses_active_run_and_other_connections(prepared, pg16):
    conn, refs = prepared
    with pg16("harness_p1_dev"):
        assert_refused(conn, MIGRATION, "关闭目标库的其他客户端连接")
    insert_run(conn, refs)
    assert_refused(conn, MIGRATION, "安全收口现有未终态 Run")


def test_p202_existing_data_chinese_descriptions_and_empty_rollback(prepared):
    conn, _ = prepared
    saved = conn.execute("SELECT * FROM agent.messages ORDER BY id").fetchall()
    conn.execute(MIGRATION)
    comment, fields, constraints, indexes = conn.execute(
        """SELECT obj_description('agent.approvals'::regclass),
              (SELECT count(*) FROM pg_attribute WHERE attrelid='agent.approvals'::regclass AND attnum>0),
              (SELECT count(*) FROM pg_constraint WHERE conrelid='agent.approvals'::regclass AND convalidated),
              (SELECT count(*) FROM pg_index WHERE indrelid='agent.approvals'::regclass AND indisvalid)"""
    ).fetchone()
    assert (comment, fields, constraints, indexes) == (Approval.__table__.comment, 19, 10, 5)
    descriptions = conn.execute(
        """SELECT attname,col_description(attrelid,attnum) FROM pg_attribute
           WHERE attrelid='agent.approvals'::regclass AND attnum>0 AND NOT attisdropped"""
    ).fetchall()
    assert dict(descriptions) == {
        column.name: column.comment for column in Approval.__table__.columns
        if column.name != "memory_generation"  # Introduced in P4.
    }
    assert all(any("\u4e00" <= char <= "\u9fff" for char in value) for _, value in descriptions)
    conn.execute(ROLLBACK)
    assert conn.execute("SELECT to_regclass('agent.approvals')").fetchone() == (None,)
    assert conn.execute("SELECT * FROM agent.messages ORDER BY id").fetchall() == saved


def test_p202_approval_and_input_response_are_distinct_and_scoped(prepared):
    conn, refs = prepared
    conn.execute(MIGRATION)
    finished = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    run = insert_run(
        conn, refs, status="completed", assistant_message_id=refs["assistant_id"],
        finished_at=finished, protocol_version=2, source_conversation_id=refs["conversation_id"],
        result_completeness="complete",
    )
    plan = create_request(conn, refs, run, "plan", "1" * 64)
    operation = create_request(conn, refs, run, "operation", "2" * 64)
    prompt = create_request(conn, refs, run, "input", "3" * 64)
    response = uuid4()
    message = new_user_message(conn, refs["conversation_id"])
    foreign_message = new_user_message(conn, refs["other_conversation_id"])
    assert_violation(conn, "23505", "uq_approvals_run_request", lambda: create_request(conn, refs, run, "plan", "1" * 64))
    assert_violation(conn, "23503", "fk_approvals_run_source", lambda: create_request(
        conn, {**refs, "user_id": refs["other_id"]}, run, "plan", "4" * 64,
    ))
    assert_violation(conn, "23514", "ck_approvals_response", lambda: respond(conn, prompt, "approved", "approve"))
    assert_violation(conn, "23514", "ck_approvals_response", lambda: respond(conn, operation, "rejected", "replan"))
    assert_violation(conn, "23514", "ck_approvals_result", lambda: respond(conn, plan, "approved", "amend_and_approve"))
    assert_violation(conn, "23503", "fk_approvals_input_source", lambda: respond(
        conn, prompt, "provided", "provide_input", message=foreign_message,
    ))
    respond(conn, plan, "approved", "amend_and_approve", response=response, payload={"todos": [{"content": "fixture"}]})
    assert_violation(conn, "23505", "uq_approvals_run_response", lambda: respond(
        conn, operation, "approved", "approve", response=response,
    ))
    respond(conn, prompt, "provided", "provide_input", message=message)
    conn.execute("UPDATE agent.approvals SET consumed_at=clock_timestamp() WHERE id=%s", (prompt,))
    conn.execute("UPDATE agent.approvals SET status='invalidated' WHERE id=%s", (plan,))
    states = conn.execute("SELECT status, decision, input_message_id FROM agent.approvals ORDER BY id").fetchall()
    assert states == [("invalidated", "amend_and_approve", None), ("pending", None, None), ("provided", "provide_input", message)]
    assert_refused(conn, ROLLBACK, "已有可靠交互记录")

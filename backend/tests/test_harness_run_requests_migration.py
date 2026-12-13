"""P2.01 SQL contracts on the existing private PostgreSQL 16 test fixture."""

from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import DatabaseError

from app.harness.models.run_request import RunRequest
from test_agent_runs_migration import (
    DDL,
    HARNESS_DDL,
    assert_violation,
    create_jsonb_baseline,
    execute_harness_fixture_sql,
    insert_run,
    pg16,
    seed,
)

SQL = Path(__file__).resolve().parents[1] / "sql"
MIGRATION = (SQL / "migrations/HARNESS_P2_01__run_requests.sql").read_text()
ROLLBACK = (SQL / "rollback/HARNESS_P2_01__run_requests_empty_rollback.sql").read_text()


@pytest.fixture
def target(pg16):
    # The fixture creates a fresh server with a unique, private Unix socket.
    # Keep the approved target name in the SQL so this exercises the exact guard.
    with pg16() as root:
        root.execute("CREATE DATABASE harness_p1_dev")
        host = root.info.host
    try:
        with pg16("harness_p1_dev") as connection:
            assert connection.info.host == host and connection.info.user == "run_test"
            create_jsonb_baseline(connection)
            connection.execute(DDL)
            execute_harness_fixture_sql(connection, HARNESS_DDL)
            yield connection, seed(connection)
    finally:
        with pg16() as root:
            assert root.info.host == host and root.info.user == "run_test"
            root.execute("DROP DATABASE harness_p1_dev")


def add_request(connection, refs, **changes):
    fields = {
        "user_id": refs["user_id"],
        "conversation_id": refs["conversation_id"],
        "client_request_id": uuid4(),
        "kind": "queue",
        "message_id": refs["user_message_id"],
        "request_fingerprint": "1" * 64,
        "queue_model_id": "qwen",
        **changes,
    }
    columns = ", ".join(fields)
    placeholders = ", ".join(["%s"] * len(fields))
    return connection.execute(
        f"INSERT INTO agent.run_requests ({columns}) VALUES ({placeholders}) RETURNING id",
        tuple(fields.values()),
    ).fetchone()[0]


def new_user_message(connection, conversation_id):
    return connection.execute(
        """INSERT INTO agent.messages (conversation_id, role, content_blocks)
           VALUES (%s, 'user', '[{"type":"text","text":"P2.01 合成消息"}]') RETURNING id""",
        (conversation_id,),
    ).fetchone()[0]


def assert_refused(connection, statement, message):
    with pytest.raises(DatabaseError, match=message):
        connection.execute(statement)
    connection.execute("ROLLBACK")


def test_p201_wrong_database_guard(pg16):
    with pg16("empty_baseline") as connection:
        for statement in (MIGRATION, ROLLBACK):
            assert_refused(connection, statement, "仅允许 harness_p1_dev")
        assert connection.execute("SELECT to_regclass('agent.run_requests')").fetchone() == (None,)


def test_p201_preflight_blocks_activity(target, pg16):
    connection, refs = target
    with pg16("harness_p1_dev"):
        assert_refused(connection, MIGRATION, "关闭目标库的其他客户端连接")
    insert_run(connection, refs)
    assert_refused(connection, MIGRATION, "必须安全收口现有未终态 Run")
    assert connection.execute("SELECT to_regclass('agent.run_requests')").fetchone() == (None,)


def test_p201_comments_and_empty_rollback_preserve_existing_messages(target):
    connection, refs = target
    finished_at = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    insert_run(
        connection,
        refs,
        status="completed",
        assistant_message_id=refs["assistant_id"],
        finished_at=finished_at,
    )
    messages = connection.execute("SELECT * FROM agent.messages ORDER BY id").fetchall()
    runs = connection.execute("SELECT * FROM agent.agent_runs ORDER BY id").fetchall()
    connection.execute(MIGRATION)
    description = connection.execute(
        "SELECT obj_description('agent.run_requests'::regclass)"
    ).fetchone()[0]
    assert description == RunRequest.__table__.comment
    columns = connection.execute(
        """SELECT attname, col_description(attrelid, attnum)
           FROM pg_attribute WHERE attrelid='agent.run_requests'::regclass
             AND attnum > 0 AND NOT attisdropped"""
    ).fetchall()
    assert dict(columns) == {
        column.name: column.comment for column in RunRequest.__table__.columns
        if column.name not in {"memory_generation", "rag_scope"}  # Introduced in P4.
    }
    assert all(
        any("\u4e00" <= char <= "\u9fff" for char in comment)
        for _, comment in columns
    )
    assert connection.execute("SELECT count(*) FROM agent.run_requests").fetchone() == (0,)
    connection.execute(ROLLBACK)
    assert connection.execute("SELECT to_regclass('agent.run_requests')").fetchone() == (None,)
    assert connection.execute("SELECT * FROM agent.messages ORDER BY id").fetchall() == messages
    assert connection.execute("SELECT * FROM agent.agent_runs ORDER BY id").fetchall() == runs


def test_p201_request_identity_scope_and_atomic_transfer(target):
    connection, refs = target
    connection.execute(MIGRATION)
    with connection.transaction(force_rollback=True):
        conversation = refs["conversation_id"]
        first = insert_run(connection, refs, protocol_version=2, source_conversation_id=conversation)
        second_message = new_user_message(connection, conversation)
        request_uuid = uuid4()
        pending = add_request(
            connection, refs, message_id=second_message, client_request_id=request_uuid
        )
        assert_violation(
            connection, "23505", "uq_run_requests_client",
            lambda: add_request(connection, refs, client_request_id=request_uuid),
        )
        assert_violation(
            connection, "23503", "fk_run_requests_conversation_owner",
            lambda: add_request(connection, refs, user_id=refs["other_id"]),
        )
        assert_violation(
            connection, "23503", "fk_run_requests_message",
            lambda: add_request(connection, refs, message_id=refs["other_message_id"]),
        )
        assert_violation(
            connection, "23514", "ck_run_requests_state",
            lambda: add_request(connection, refs, status="timed_out"),
        )
        assert_violation(
            connection, "23514", "ck_run_requests_scope",
            lambda: add_request(connection, refs, kind="cancel", queue_model_id=None, run_id=first),
        )
        assert_violation(
            connection, "23505", "ux_agent_runs_active_conversation",
            lambda: insert_run(
                connection, refs,
                user_message_id=second_message,
                protocol_version=2,
                source_conversation_id=conversation,
                client_request_id=request_uuid,
            ),
        )
        assert_violation(
            connection, "23503", "fk_run_requests_run_source",
            lambda: add_request(
                connection, refs,
                user_id=refs["other_id"],
                conversation_id=refs["other_conversation_id"],
                kind="cancel",
                message_id=None,
                queue_model_id=None,
                run_id=first,
            ),
        )
        steers = [
            add_request(
                connection, refs,
                kind="steer",
                message_id=new_user_message(connection, conversation),
                queue_model_id=None,
                run_id=first,
            )
            for _ in range(2)
        ]
        assert connection.execute(
            "SELECT id FROM agent.run_requests WHERE run_id=%s AND kind='steer' ORDER BY id",
            (first,),
        ).fetchall() == [(identity,) for identity in steers]
        connection.execute(
            """UPDATE agent.agent_runs SET status='cancelled', finished_at=clock_timestamp()
               WHERE id=%s""", (first,)
        )
        with connection.transaction(force_rollback=True):
            second = insert_run(
                connection, refs,
                user_message_id=second_message,
                protocol_version=2,
                source_conversation_id=conversation,
                client_request_id=request_uuid,
            )
            connection.execute(
                """UPDATE agent.run_requests
                   SET status='applied', run_id=%s, resolved_at=clock_timestamp() WHERE id=%s""",
                (second, pending),
            )
            assert connection.execute(
                """SELECT q.message_id, r.user_message_id
                   FROM agent.run_requests q JOIN agent.agent_runs r ON r.id=q.run_id
                   WHERE q.id=%s""",
                (pending,),
            ).fetchone() == (second_message, second_message)
        assert connection.execute(
            "SELECT status, run_id FROM agent.run_requests WHERE id=%s", (pending,)
        ).fetchone() == ("pending", None)
        assert connection.execute(
            "SELECT count(*) FROM agent.agent_runs WHERE client_request_id=%s",
            (request_uuid,),
        ).fetchone() == (0,)
    add_request(connection, refs)
    assert_refused(connection, ROLLBACK, "已有可靠请求")

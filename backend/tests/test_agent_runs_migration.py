"""在私有 PostgreSQL 16 实例上复现 P1.4，不读取项目数据库配置。"""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from app.conversation.models.conversation import Conversation
from app.conversation.models.message import Message
from app.auth.models.user import User

SQL = Path(__file__).resolve().parents[1] / "sql"
DDL = (SQL / "migrations/P1_04__create_agent_runs.sql").read_text()
HARNESS_DDL = (SQL / "migrations/HARNESS_P1_01__run_contract.sql").read_text()
HARNESS_ROLLBACK = (
    SQL / "rollback/HARNESS_P1_01__run_contract_rollback.sql"
).read_text()
VERIFY = (SQL / "verification/P1_04__verify_agent_runs.sql").read_text()
P3_DDL = (SQL / 'review/HARNESS_P3__workspace_devices_extensions.sql').read_text()
P3_DEVICE_DDL = P3_DDL[P3_DDL.index('CREATE TABLE agent.client_devices'):P3_DDL.index('CREATE TABLE agent.user_extensions')]
M59_DDL = (SQL / 'migrations/HARNESS_P3_M59__conversation_projects_candidate.sql').read_text()


def execute_device_fixture_sql(conn, statement):
    assert conn.info.user == 'run_test' and conn.info.dbname.startswith('runtime_')
    assert conn.info.host.startswith('/tmp/run-pg-')
    identifier = conn.execute('SELECT system_identifier FROM pg_control_system()').fetchone()[0]
    assert statement.count('AXIS_TARGET_SYSTEM_ID') == 1
    execute_harness_fixture_sql(conn, statement.replace('AXIS_TARGET_SYSTEM_ID', str(identifier))
                                              .replace("'axis_review_role'", "'run_test'"))



def execute_harness_fixture_sql(conn, statement):
    """限定在本模块创建的随机测试库，生产交付 SQL 固定校验其审核目标。"""
    from psycopg import sql

    expected = "current_database() <> 'harness_p1_dev'"
    assert statement.count(expected) == 1
    test_db = sql.Literal(conn.info.dbname).as_string(conn)
    conn.execute(statement.replace(expected, f"current_database() <> {test_db}"))


@pytest.fixture(scope="module")
def pg16():
    bin_dir = os.getenv("ASSET_TEST_PG_BIN")
    if not bin_dir:
        pytest.skip("设定 ASSET_TEST_PG_BIN 为 PostgreSQL 16 的 bin 目录")
    psycopg = pytest.importorskip("psycopg")
    pg_bin = Path(bin_dir).resolve()
    with TemporaryDirectory(prefix="run-pg-", dir="/tmp") as directory:
        root = Path(directory)
        cluster = root / "data"
        subprocess.run(
            [
                pg_bin / "initdb",
                "-D",
                cluster,
                "-U",
                "run_test",
                "-A",
                "trust",
                "--no-locale",
                "--encoding=UTF8",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        ctl = [pg_bin / "pg_ctl", "-D", cluster]
        subprocess.run(
            [
                *ctl,
                "-l",
                root / "postgres.log",
                "-o",
                f"-h '' -k {root}",
                "-w",
                "start",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )

        def connect(database="postgres"):
            return psycopg.connect(
                host=str(root),
                dbname=database,
                user="run_test",
                autocommit=True,
            )

        try:
            with connect() as conn:
                version = int(conn.info.server_version)
                assert 160000 <= version < 170000
                conn.execute("CREATE DATABASE empty_baseline")
                conn.execute("CREATE DATABASE jsonb_baseline")
                conn.execute("CREATE DATABASE lock_baseline")
            yield connect
        finally:
            subprocess.run([*ctl, "-m", "fast", "-w", "stop"], check=True, timeout=20)


def create_jsonb_baseline(conn):
    """仅复刻已核对的三张父表，保留 P1.4 应新增的索引给迁移脚本。"""
    conn.execute("CREATE SCHEMA agent")
    for model in (User, Conversation, Message):
        table = model.__table__
        # Keep the historical P1 baseline even when the live ORM describes M59.
        foreign_keys = [fk for fk in table.foreign_key_constraints
                        if not ({'project_id', 'origin_device_id'} & set(fk.column_keys))]
        ddl = str(CreateTable(table, include_foreign_key_constraints=foreign_keys).compile(dialect=dialect()))
        conn.execute(''.join(line for line in ddl.splitlines(keepends=True)
                             if not line.lstrip().startswith(('project_id ', 'origin_device_id '))))
        for index in table.indexes:
            if index.name != 'idx_conversations_user_project_id':
                conn.execute(str(CreateIndex(index).compile(dialect=dialect())))
    conn.execute(
        "CREATE UNIQUE INDEX ux_users_email_lower ON agent.users (lower(email)) "
        "WHERE email IS NOT NULL"
    )


def seed(conn):
    user_id = conn.execute(
        "INSERT INTO agent.users (username, password_hash) VALUES ('p1_owner', 'fixture')"
        " RETURNING id"
    ).fetchone()[0]
    other_id = conn.execute(
        "INSERT INTO agent.users (username, password_hash) VALUES ('p1_other', 'fixture')"
        " RETURNING id"
    ).fetchone()[0]

    def conversation(owner):
        return conn.execute(
            "INSERT INTO agent.conversations (user_id, title) VALUES (%s, '隔离用例') "
            "RETURNING id",
            (owner,),
        ).fetchone()[0]

    def message(conversation_id, role):
        blocks = [{"type": "text", "text": "旧消息\n第二行"}]
        return conn.execute(
            "INSERT INTO agent.messages (conversation_id, role, content_blocks) "
            "VALUES (%s, %s, %s::jsonb) RETURNING id",
            (conversation_id, role, json.dumps(blocks, ensure_ascii=False)),
        ).fetchone()[0]

    first = conversation(user_id)
    second = conversation(other_id)
    return {
        "user_id": user_id,
        "conversation_id": first,
        "user_message_id": message(first, "user"),
        "assistant_id": message(first, "assistant"),
        "other_id": other_id,
        "other_conversation_id": second,
        "other_message_id": message(second, "user"),
        "other_assistant_id": message(second, "assistant"),
    }


def insert_run(conn, refs, **overrides):
    fields = {
        "user_id": refs["user_id"],
        "conversation_id": refs["conversation_id"],
        "user_message_id": refs["user_message_id"],
        "client_request_id": uuid4(),
        "request_fingerprint": "0" * 64,
        "model_id": "qwen",
        **overrides,
    }
    # 字段名只来自本文件的测试常量。
    columns = ", ".join(fields)
    placeholders = ", ".join(["%s"] * len(fields))
    return conn.execute(
        f"INSERT INTO agent.agent_runs ({columns}) VALUES ({placeholders}) RETURNING id",
        tuple(fields.values()),
    ).fetchone()[0]


def assert_violation(conn, sqlstate, constraint, operation):
    import psycopg

    # 每个失败写入仅回滚自己的保存点，后续用例仍可使用同一组种子。
    with pytest.raises(psycopg.IntegrityError) as captured, conn.transaction():
        operation()
    assert captured.value.sqlstate == sqlstate
    assert captured.value.diag.constraint_name == constraint


def test_empty_install_matches_upgrade_and_preserves_existing_messages(pg16):
    with pg16("empty_baseline") as empty, pg16("jsonb_baseline") as old:
        for conn in (empty, old):
            create_jsonb_baseline(conn)
        seed(old)
        history_query = (
            "SELECT id, conversation_id, role, content_blocks, created_at "
            "FROM agent.messages ORDER BY id"
        )
        before = old.execute(history_query).fetchall()
        assert len(before) == 4
        for conn in (empty, old):
            conn.execute(DDL)
            assert conn.execute(VERIFY).fetchone() == (True,) * 7

        for query in (
            "SELECT table_name, column_name, column_default, is_nullable, data_type "
            "FROM information_schema.columns WHERE table_schema = 'agent' ORDER BY 1, 2",
            "SELECT conname, pg_get_constraintdef(oid), convalidated "
            "FROM pg_constraint WHERE connamespace = 'agent'::regnamespace ORDER BY 1",
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'agent' ORDER BY 1",
        ):
            assert empty.execute(query).fetchall() == old.execute(query).fetchall()
        assert old.execute(history_query).fetchall() == before


def test_lock_timeout_rolls_back_partial_migration_and_allows_retry(pg16):
    import psycopg

    with pg16("lock_baseline") as conn, pg16("lock_baseline") as holder:
        create_jsonb_baseline(conn)
        with holder.transaction():
            # 阻塞第二个索引，让第一个索引在迁移失败前已经执行。
            holder.execute("LOCK TABLE agent.messages IN ACCESS EXCLUSIVE MODE")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn.execute(DDL)
            conn.execute("ROLLBACK")
            assert conn.execute(
                "SELECT to_regclass('agent.ux_conversations_id_user_id'), "
                "to_regclass('agent.agent_runs')"
            ).fetchone() == (None, None)
        conn.execute(DDL)
        assert conn.execute(VERIFY).fetchone() == (True,) * 7


@pytest.fixture(scope="module")
def migrated_database(pg16):
    with pg16() as conn:
        create_jsonb_baseline(conn)
        conn.execute(DDL)
    return pg16


@pytest.fixture
def run_data(migrated_database):
    with migrated_database() as conn, conn.transaction(force_rollback=True):
        yield conn, seed(conn)


@pytest.mark.parametrize(
    ("sqlstate", "constraint", "overrides"),
    [
        # 未知状态也不满足结束时间规则，PostgreSQL 会先报告该 CHECK。
        ("23514", "ck_agent_runs_finished_at", {"status": "unknown"}),
        ("23514", "ck_agent_runs_generation", {"generation": -1}),
        ("23514", "ck_agent_runs_fingerprint", {"request_fingerprint": "invalid"}),
        ("23514", "ck_agent_runs_fingerprint", {"fingerprint_version": 0}),
        ("23514", "ck_agent_runs_model", {"model_id": " "}),
        (
            "23514",
            "ck_agent_runs_assistant_result",
            {"status": "completed", "finished_at": "now"},
        ),
        (
            "23514",
            "ck_agent_runs_assistant_result",
            {"assistant_message_id": "assistant_id"},
        ),
        ("23514", "ck_agent_runs_finished_at", {"status": "cancelled"}),
        ("23514", "ck_agent_runs_finished_at", {"finished_at": "now"}),
        (
            "23514",
            "ck_agent_runs_running_lease",
            {"status": "running", "generation": 1},
        ),
        ("23514", "ck_agent_runs_pending", {"generation": 1}),
        (
            "23514",
            "ck_agent_runs_failed_error",
            {"status": "failed", "finished_at": "now"},
        ),
        ("23503", "fk_agent_runs_conversation_owner", {"user_id": "other_id"}),
        (
            "23503",
            "fk_agent_runs_user_message",
            {"user_message_id": "other_message_id"},
        ),
        (
            "23503",
            "fk_agent_runs_assistant_message",
            {
                "status": "completed",
                "finished_at": "now",
                "assistant_message_id": "other_assistant_id",
            },
        ),
    ],
)
def test_invalid_run_is_rejected(run_data, sqlstate, constraint, overrides):
    conn, refs = run_data
    fields = {key: refs.get(value, value) for key, value in overrides.items()}
    assert_violation(
        conn, sqlstate, constraint, lambda: insert_run(conn, refs, **fields)
    )


@pytest.mark.parametrize("active_status", ["pending", "running"])
def test_duplicate_key_and_active_slot_then_cancelled_retry(run_data, active_status):
    conn, refs = run_data
    request_id = uuid4()
    pending = insert_run(conn, refs, client_request_id=request_id)
    if active_status == "running":
        conn.execute(
            "UPDATE agent.agent_runs SET status = 'running', generation = 1, "
            "lease_expires_at = now() + interval '1 minute' WHERE id = %s",
            (pending,),
        )
    assert_violation(
        conn,
        "23505",
        "ux_agent_runs_active_conversation",
        lambda: insert_run(conn, refs),
    )
    insert_run(
        conn,
        refs,
        user_id=refs["other_id"],
        conversation_id=refs["other_conversation_id"],
        user_message_id=refs["other_message_id"],
        client_request_id=request_id,
    )
    conn.execute(
        "UPDATE agent.agent_runs SET status = 'cancelled', finished_at = now() WHERE id = %s",
        (pending,),
    )
    assert_violation(
        conn,
        "23505",
        "uq_agent_runs_request",
        lambda: insert_run(conn, refs, client_request_id=request_id),
    )
    assert insert_run(conn, refs) != pending


def test_assistant_message_cannot_be_result_of_two_runs(run_data):
    conn, refs = run_data
    completed = {
        "status": "completed",
        "finished_at": "now",
        "assistant_message_id": refs["assistant_id"],
    }
    insert_run(conn, refs, **completed)
    assert_violation(
        conn,
        "23505",
        "uq_agent_runs_assistant_message",
        lambda: insert_run(conn, refs, **completed),
    )


def test_referenced_messages_cannot_be_deleted_before_runs(run_data):
    conn, refs = run_data
    insert_run(conn, refs)
    assert_violation(
        conn,
        "23503",
        "fk_agent_runs_user_message",
        lambda: conn.execute(
            "DELETE FROM agent.messages WHERE id = %s", (refs["user_message_id"],)
        ),
    )


@pytest.fixture
def run_sessions(pg16):
    from sqlalchemy import URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    name = f"runtime_{uuid4().hex}"
    with pg16() as root:
        root.execute(f"CREATE DATABASE {name}")
    with pg16(name) as conn:
        create_jsonb_baseline(conn)
        conn.execute(DDL)
        execute_harness_fixture_sql(conn, HARNESS_DDL)
        conn.execute(P3_DEVICE_DDL)
        execute_device_fixture_sql(conn, M59_DDL)
        p4 = (SQL / "review/HARNESS_P4__database_candidate.sql").read_text()
        conn.execute(p4[p4.index("CREATE TABLE agent.user_memories"):p4.index("ALTER TABLE agent.run_requests")])
        conn.execute(p4[p4.index("CREATE TABLE agent.static_subagents"):p4.index("-- P4.06")])
        # Reuse the approved scope DDL, applying the Run and Queue pieces when
        # their respective P1/P2 tables exist in the isolated test database.
        conn.execute(p4[p4.index("ALTER TABLE agent.agent_runs ADD COLUMN rag_scope"):p4.index("ALTER TABLE agent.run_requests ADD COLUMN rag_scope")])
        conn.execute(p4[p4.index("ALTER TABLE agent.agent_runs ADD CONSTRAINT ck_agent_runs_rag_scope"):p4.index("ALTER TABLE agent.run_requests ADD CONSTRAINT ck_run_requests_rag_scope")])
        conn.execute(p4[p4.index("COMMENT ON COLUMN agent.agent_runs.rag_scope"):p4.index("COMMENT ON COLUMN agent.run_requests.rag_scope")])
        refs = seed(conn)
        url = URL.create(
            "postgresql+asyncpg",
            username=conn.info.user,
            database=name,
            query={"host": conn.info.host},
        )
    return async_sessionmaker(create_async_engine(url), expire_on_commit=False), refs


@pytest.mark.asyncio
async def test_run_repository_claim_and_scope(run_sessions):
    import asyncio
    from datetime import timedelta

    from app.core.agent_run_state import AgentRunStatus as Status
    from app.harness.repositories import agent_run_repository as repo

    sessions, refs = run_sessions
    owner = repo.RunScope(refs["user_id"], refs["conversation_id"])
    outsider = repo.RunScope(refs["other_id"], refs["conversation_id"])
    try:
        async with sessions.begin() as db:
            run = await repo.create_run(
                db,
                owner,
                user_message_id=refs["user_message_id"],
                request_id=uuid4(),
                fingerprint="0" * 64,
                model_id="qwen",
            )

        async def claim():
            async with sessions.begin() as db:
                return await repo.claim_run(db, owner, run.id, timedelta(seconds=60))

        one, two = await asyncio.gather(claim(), claim())
        assert [row.generation for row in (one, two) if row is not None] == [1]
        async with sessions.begin() as db:
            assert await repo.get_run(db, outsider, run_id=run.id) is None
            assert (
                await repo.get_run(db, outsider, request_id=run.client_request_id)
                is None
            )
            assert (
                await repo.finish_run(
                    db,
                    owner,
                    run.id,
                    current=Status.RUNNING,
                    generation=0,
                    target=Status.CANCELLED,
                )
                is None
            )
            assert (await repo.get_run(db, owner, run_id=run.id)).status == "running"
    finally:
        await sessions.kw["bind"].dispose()




def chat_request(text="合成请求", *, model_id=None, key=None):
    from app.harness.schemas.chat_request import AgentChatRequest

    return AgentChatRequest.model_validate(
        {
            "client_request_id": key or uuid4(),
            "model_id": model_id,
            "content_blocks": [{"type": "text", "text": text}],
        }
    )








def test_versioned_text_upgrade_preserves_content_and_rejects_reapplication(pg16):
    import psycopg

    with pg16() as root:
        root.execute("CREATE DATABASE legacy_messages")
    with pg16("legacy_messages") as db:
        db.execute("""
            CREATE SCHEMA agent;
            CREATE TABLE agent.messages (
                id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                conversation_id bigint NOT NULL,
                role varchar(20) NOT NULL,
                content text NOT NULL CONSTRAINT ck_messages_content CHECK (length(btrim(content)) > 0),
                created_at timestamptz NOT NULL DEFAULT now()
            );
        """)
        for original in ("  文本\n换行  ", 'quote " and \\', "emoji 🌐"):
            db.execute(
                "INSERT INTO agent.messages (conversation_id,role,content) VALUES (1,'user',%s)",
                (original,),
            )
        before = db.execute(
            "SELECT id,conversation_id,role,created_at,content FROM agent.messages ORDER BY id"
        ).fetchall()
        ddl = (SQL / "migrations/LEGACY_02__messages_text_to_jsonb.sql").read_text()
        db.execute(ddl)
        after = db.execute("""
            SELECT id,conversation_id,role,created_at,content_blocks->0->>'text'
            FROM agent.messages WHERE content_blocks->0->>'type'='text' ORDER BY id
        """).fetchall()
        assert after == before
        with pytest.raises(psycopg.errors.RaiseException, match="Expected the legacy"):
            db.execute(ddl)
        db.execute("ROLLBACK")




@pytest.mark.asyncio
async def test_history_same_timestamp_keyset(run_sessions):
    from sqlalchemy import insert

    from app.harness.repositories.agent_run_repository import RunScope
    from app.conversation.services.message_service import get_conversation_message_page

    sessions, refs = run_sessions
    owner = RunScope(refs["user_id"], refs["conversation_id"])

    try:
        async with sessions.begin() as db:
            await db.execute(
                insert(Message),
                [
                    {
                        "conversation_id": owner.conversation_id,
                        "role": "user",
                        "content_blocks": [
                            {"type": "text", "text": f"synthetic-history-{index}"}
                        ],
                    }
                    for index in range(37)
                ],
            )
        ids = []
        cursor = None
        async with sessions() as db:
            while True:
                page = await get_conversation_message_page(
                    db,
                    user_id=owner.user_id,
                    conversation_id=owner.conversation_id,
                    limit=7,
                    before_id=cursor,
                )
                ids.extend(message.id for message in reversed(page.messages))
                cursor = page.next_cursor
                if cursor is None:
                    break
            assert len(ids) == len(set(ids)) == 39
            assert ids == sorted(ids, reverse=True)

    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_omni_list_switch_route_snapshot_and_historical_media(
    event_sessions, monkeypatch
):
    from types import SimpleNamespace
    from datetime import timedelta

    import httpx
    from fastapi import FastAPI
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from pydantic import SecretStr
    from sqlalchemy import select

    from app.harness.routers.agent_chat_controller import chat_run_error
    from app.harness.routers.agent_chat_controller import router as chats
    from app.conversation.routers.conversation_controller import router as conversations
    from app.llm.routers.models import router as models
    from app.core.exception_handlers import handle_not_found
    from app.core.exceptions import ChatRunError, ConversationNotFoundError
    from app.db.session import get_session
    from app.auth.dependencies.current_user import get_current_user
    from app.harness.models.agent_run import AgentRun
    from app.llm.services import model_factory
    from app.harness.repositories import agent_run_repository as repo
    from app.harness.services import harness_chat
    from app.core.agent_run_state import RunProtocol

    sessions, refs, conninfo = event_sessions
    monkeypatch.setattr(harness_chat, "harness_conninfo", lambda _: conninfo)
    scope = repo.RunScope(refs["user_id"], refs["conversation_id"])
    canonical = "qwen3.8-omni-flash"
    monkeypatch.setattr(
        model_factory.settings,
        "qw_llm_base_url",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    monkeypatch.setattr(
        model_factory.settings, "qw_llm_api_key", SecretStr("synthetic-key")
    )
    monkeypatch.setattr(model_factory.settings, "chat_media_enabled", True)
    monkeypatch.setattr(model_factory.settings, "chat_omni_model", canonical)
    monkeypatch.setattr(
        model_factory,
        "_model",
        lambda name, *args, **kwargs: FakeListChatModel(responses=[name]),
    )
    registry = model_factory.build_model_registry()
    service = harness_chat.HarnessChat(sessions, registry, None, model_factory.settings)

    web = FastAPI()
    for router in (models, conversations, chats):
        web.include_router(router)
    web.add_exception_handler(ChatRunError, chat_run_error)
    web.add_exception_handler(ConversationNotFoundError, handle_not_found)
    web.state.model_registry = registry
    web.state.agent_service = service
    web.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=scope.user_id
    )

    async def isolated_session():
        async with sessions() as db:
            yield db

    web.dependency_overrides[get_session] = isolated_session
    route = f"/conversations/{scope.conversation_id}"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://test"
        ) as client:
            entries = (await client.get("/api/models")).json()
            omni = next(row for row in entries if row["id"] == canonical)
            assert omni["name"] == "qwen3.8-omni-flash" and omni["available"]
            assert set(omni["input_modalities"]) == {
                "text",
                "audio",
                "file",
                "image",
                "video",
            }
            assert (
                omni["output_modalities"] == ["text"]
                and omni["provider"] == "dashscope"
            )
            assert omni["media_mime_types"]["image"] == [
                "image/jpeg",
                "image/png",
                "image/webp",
            ]
            assert omni["media_unavailable_reason"] is None
            for model in ("qwen", "deepseek"):
                entry = next(row for row in entries if row["id"] == model)
                assert not {"image", "audio", "video"} & set(entry["media"])
            assert not any(row["id"] == "qwen-omni" for row in entries)
            original = await client.patch(
                route + "/model", json={"model_id": canonical}
            )
            assert original.json()["id"] == scope.conversation_id
            assert original.json()["model_id"] == canonical
            async with sessions.begin() as db:
                history = await db.get(Message, refs["user_message_id"])
                history.content_blocks = [
                    *history.content_blocks,
                    {"type": "image", "asset_id": str(uuid4())},
                ]
            request = chat_request("冻结模型", model_id=canonical)
            response = await client.post(route + "/chat", json=request.model_dump(mode="json"))
            assert response.status_code == 202
            accepted = await service.runs.query(scope, request_id=request.client_request_id)
            claimed = await service.runs.claim(scope, accepted.run_id, timedelta(seconds=30), protocol=RunProtocol.HARNESS)
            assert claimed.model_id == canonical
            assert (
                await client.patch(route + "/model", json={"model_id": "deepseek"})
            ).status_code == 200
            outcome = await service.runs.complete(scope, claimed.id, claimed.generation,
                [{"type": "text", "text": canonical}], protocol=RunProtocol.HARNESS,
                result_completeness="complete")
            assert outcome.content_blocks[0]["text"] == canonical
            replay = await client.post(
                route + "/chat", json=request.model_dump(mode="json")
            )
            assert replay.json()["run_id"] == accepted.run_id
            conflict = await client.post(
                route + "/chat",
                json=request.model_copy(update={"model_id": "deepseek"}).model_dump(
                    mode="json"
                ),
            )
            assert conflict.status_code == 409
            unsupported = await client.post(
                route + "/chat",
                json={
                    "client_request_id": str(uuid4()),
                    "model_id": "deepseek",
                    "content_blocks": [{"type": "image", "asset_id": str(uuid4())}],
                },
            )
            assert (
                unsupported.status_code == 422
                and unsupported.json()["code"] == "unsupported_modality"
            )
            async with sessions() as db:
                assert (
                    await db.scalar(
                        select(AgentRun).where(AgentRun.id == accepted.run_id)
                    )
                ).model_id == canonical
                assert (await db.get(Message, refs["user_message_id"])).content_blocks[
                    -1
                ]["type"] == "image"
            web.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
                id=refs["other_id"]
            )
            assert (
                await client.patch(route + "/model", json={"model_id": canonical})
            ).status_code == 404
            web.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
                id=scope.user_id
            )

            monkeypatch.setattr(model_factory.settings, "chat_media_enabled", False)
            text_registry = model_factory.build_model_registry()
            web.state.model_registry = text_registry
            web.state.agent_service = harness_chat.HarnessChat(
                sessions, text_registry, None, model_factory.settings
            )
            assert not text_registry.has_media_models
            text_omni = next(
                row
                for row in (await client.get("/api/models")).json()
                if row["id"] == canonical
            )
            assert text_omni["available"] and text_omni["input_modalities"] == ["text"]
            assert (
                not text_omni["media"]
                and "CHAT_MEDIA_ENABLED=true" in text_omni["media_unavailable_reason"]
            )
            assert (
                await client.patch(route + "/model", json={"model_id": canonical})
            ).status_code == 200
            rejected_media = await client.post(
                route + "/chat",
                json={
                    "client_request_id": str(uuid4()),
                    "model_id": canonical,
                    "content_blocks": [{"type": "image", "asset_id": str(uuid4())}],
                },
            )
            assert rejected_media.status_code == 422
            assert rejected_media.json()["code"] == "media_disabled"
            assert (
                rejected_media.json()["message"]
                == text_omni["media_unavailable_reason"]
            )

            monkeypatch.setattr(
                model_factory.settings,
                "qw_llm_base_url",
                "https://unapproved.invalid/v1",
            )
            web.state.model_registry = model_factory.build_model_registry()
            disabled = next(
                row
                for row in (await client.get("/api/models")).json()
                if row["id"] == canonical
            )
            assert (
                not disabled["available"]
                and disabled["unavailable_reason"]
                and not disabled["media"]
            )
            rejected = await client.patch(
                route + "/model", json={"model_id": canonical}
            )
            assert (
                rejected.status_code == 422
                and rejected.json()["code"] == "model_unavailable"
            )
    finally:
        await sessions.kw["bind"].dispose()


def apply_shared_memory_sql(sessions, *, legacy=False):
    import psycopg

    url = sessions.kw["bind"].url
    with psycopg.connect(
        host=url.query["host"], dbname=url.database, user=url.username, autocommit=True
    ) as db:
        if legacy:
            db.execute(
                (SQL / "migrations/P2_12__chat_context_summaries.sql").read_text()
            )
            db.execute("""
                INSERT INTO agent.chat_context_summaries
                SELECT id,user_id,model,version,watermark,'legacy',now()
                FROM agent.conversations CROSS JOIN
                (VALUES ('qwen',2,999999),('deepseek',2,1),('qwen',1,2)) AS old(model,version,watermark)
            """)
        db.execute((SQL / "migrations/P2_12_01__shared_chat_memory.sql").read_text())
        if legacy:
            assert (
                db.execute(
                    "SELECT count(*) FROM agent.chat_context_summaries WHERE summary='legacy'"
                ).fetchone()[0]
                == 6
            )


async def add_memory_history(sessions, scope, values):
    from sqlalchemy import insert

    async with sessions.begin() as db:
        return list(
            await db.scalars(
                insert(Message).returning(Message.id),
                [
                    {
                        "conversation_id": scope.conversation_id,
                        "role": "user",
                        "content_blocks": [{"type": "text", "text": value}],
                    }
                    for value in values
                ],
            )
        )


async def claim_summary_run(runs, scope):
    from datetime import timedelta

    from app.harness.repositories.agent_run_repository import create_run
    from app.conversation.repositories.conversation_repository import require_owner
    from app.harness.services.chat_request_fingerprint import build_chat_request_fingerprint
    from app.conversation.repositories.message_repository import create_message

    request = chat_request()
    async with runs.sessions.begin() as db:
        conversation = await require_owner(db, scope, lock=True)
        message = await create_message(db, user_id=scope.user_id, conversation_id=scope.conversation_id,
            role="user", content_blocks=[{"type": "text", "text": "合成请求"}])
        row = await create_run(db, scope, user_message_id=message.id, request_id=request.client_request_id,
            fingerprint=build_chat_request_fingerprint(request, model_id=conversation.model_id),
            model_id=conversation.model_id)
    return await runs.claim(scope, row.id, timedelta(seconds=30))


async def close_legacy_memory_fixture(runs, scope, run, target):
    from app.harness.repositories.agent_run_repository import finish_run
    from app.core.agent_run_state import AgentRunStatus

    async with runs.sessions.begin() as db:
        return await finish_run(db, scope, run.id, current=AgentRunStatus.RUNNING,
            generation=run.generation, target=target, error_code="user_cancelled")


def memory_document(fact="PostgreSQL"):
    return {
        "facts": [fact],
        "constraints": [],
        "decisions": [],
        "open_items": [],
        "superseded": [],
    }


@pytest.mark.asyncio
async def test_memory_reuses_summary_covering_grounded_history(run_sessions):
    from app.conversation.models.chat_memory import SharedChatMemory
    from app.harness.repositories.agent_run_repository import RunScope
    from app.conversation.repositories.chat_memory_repository import find_memory
    from app.rag.schemas.citation import CITATION_BLOCK_TYPE

    sessions, refs = run_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    apply_shared_memory_sql(sessions)
    try:
        async with sessions.begin() as db:
            summary = SharedChatMemory(
                conversation_id=scope.conversation_id,
                user_id=scope.user_id,
                protocol_version=3,
                covered_message_id=refs["user_message_id"],
                summary=memory_document(),
                summary_model_id="qwen-plus",
            )
            message = Message(
                conversation_id=scope.conversation_id,
                role="assistant",
                content_blocks=[
                    {"type": "text", "text": "知识库派生回答"},
                    {"type": CITATION_BLOCK_TYPE},
                ],
            )
            db.add_all([summary, message])
            await db.flush()
            assert (await find_memory(db, scope)).summary == memory_document()
            summary.covered_message_id = message.id
            await db.flush()
            assert (await find_memory(db, scope)).summary == memory_document()
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [300, 500, 1000])
async def test_shared_memory_bounded_backlog_and_model_switch(
    run_sessions, size, monkeypatch
):
    from app.core.agent_run_state import AgentRunStatus
    from app.core.chat_context_policy import MemoryPolicy, ModelBudget
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.conversation.services.chat_context_service import ChatContextService

    sessions, refs = run_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    apply_shared_memory_sql(sessions, legacy=True)
    policy = MemoryPolicy(batch_input_tokens=800, recent_tokens=600, trigger_tokens=700)

    def budget(model):
        return ModelBudget(
            context_tokens={
                "qwen": 8192,
                "deepseek": 16384,
                "qwen3.8-omni-flash": 65536,
            }[model]
        )

    context = ChatContextService(
        AgentRunService(sessions),
        summaries=True,
        get_summary_model=lambda: None,
        get_budget=budget,
        policy=policy,
    )
    calls = []

    async def compress(batch):
        calls.append((batch.target, batch.prior))
        return memory_document()

    monkeypatch.setattr(context.memory, "_compress", compress)
    try:
        ids = await add_memory_history(
            sessions, scope, [f"history {i} " + "x" * 30 for i in range(size)]
        )
        covered = 0
        watermarks = []
        for model in ("qwen", "deepseek", "qwen3.8-omni-flash"):
            before = len(calls)
            run = await claim_summary_run(context.runs, scope)
            run.model_id = model
            snapshot = await context.build(
                scope,
                run,
                [{"type": "text", "text": "当前任务"}],
            )
            watermark, summary = await context.memory.read(scope)
            assert len(calls) - before == 1 and snapshot.incomplete
            assert covered < watermark < ids[-5]
            assert summary == memory_document()
            assert any("尚未覆盖" in msg["content"] for msg in snapshot.messages)
            if before:
                assert calls[before][1] == memory_document()
            covered = watermark
            watermarks.append(watermark)
            await close_legacy_memory_fixture(context.runs, scope, run, AgentRunStatus.CANCELLED)
        print(f"backlog={size} watermarks={watermarks} incomplete=True")
        assert [call[0] for call in calls] == sorted(set(call[0] for call in calls))
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_shared_memory_long_message_and_concurrent_watermark(
    run_sessions, monkeypatch
):
    import asyncio

    from app.core.chat_context_policy import MemoryPolicy, ModelBudget
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.conversation.services.chat_memory_service import ChatMemoryService

    sessions, refs = run_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    apply_shared_memory_sql(sessions)
    policy = MemoryPolicy(batch_input_tokens=620)

    def service():
        return ChatMemoryService(
            AgentRunService(sessions), lambda: None, lambda _: ModelBudget(), policy
        )

    worker = service()
    hold, entered = asyncio.Event(), asyncio.Event()

    async def waiting(*args):
        entered.set()
        await hold.wait()
        return memory_document("expired result")

    monkeypatch.setattr(worker, "_compress", waiting)
    task = None
    try:
        content = "a" * 750 + "MID-DECISION" + "b" * 750
        old_id, long_id = await add_memory_history(
            sessions, scope, ["以前的决定", content]
        )
        boundary = long_id + 1
        run = await claim_summary_run(worker.runs, scope)
        task = asyncio.create_task(worker.catch_up(scope, run, boundary))
        await asyncio.wait_for(entered.wait(), 3)
        other = service()

        async def success(batch):
            return memory_document("new owner")

        monkeypatch.setattr(other, "_compress", success)
        covered, summary = await other.catch_up(scope, run, boundary)
        assert covered == old_id and summary == memory_document("new owner")
        hold.set()
        assert await task == (covered, summary)

        async def fail(batch):
            assert batch.items[0]["content"] == content
            raise TimeoutError

        monkeypatch.setattr(other, "_compress", fail)
        assert await other.catch_up(scope, run, boundary) == (old_id, summary)
        assert await other.read(scope) == (old_id, summary)

        async def valid(batch):
            assert batch.prior == summary and batch.items[0]["content"] == content
            return memory_document("MID-DECISION")

        monkeypatch.setattr(other, "_compress", valid)
        assert await other.catch_up(scope, run, boundary) == (
            long_id,
            memory_document("MID-DECISION"),
        )
    finally:
        hold.set()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["ok", "failure", "timeout", "cancelled", "expired", "too_large"]
)
async def test_shared_memory_oversized_message_commits_only_complete_active_run(
    run_sessions, monkeypatch, ending
):
    import asyncio

    from sqlalchemy import text

    from app.core.agent_run_state import AgentRunStatus
    from app.core.chat_context_policy import MemoryPolicy, ModelBudget, text_tokens
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.conversation.services.chat_memory_service import (
        SUMMARY_REQUEST_OVERHEAD,
        ChatMemoryService,
        json_text,
    )

    sessions, refs = run_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    apply_shared_memory_sql(sessions)
    runs = AgentRunService(sessions)
    cap = ModelBudget(context_tokens=65536)
    policy = MemoryPolicy(attempt_seconds=0.1 if ending == "timeout" else 12)
    memory = ChatMemoryService(runs, lambda: None, lambda _: cap, policy)
    calls = []

    async def compress(batch):
        item = batch.items[0]
        if "part" not in item:
            return memory_document("原来的摘要" if not calls else "后续消息")
        assert item["role"] == "user"
        assert (
            text_tokens(json_text(item))
            + 2
            + text_tokens(json_text(batch.prior))
            + SUMMARY_REQUEST_OVERHEAD
            + policy.summary_tokens
            + cap.safety_tokens
            <= cap.context_tokens
        )
        calls.append(item["content"])
        if len(calls) == 2:
            if ending == "failure":
                raise ValueError("synthetic segment failure")
            if ending == "timeout":
                await asyncio.sleep(2)
            if ending == "cancelled":
                await close_legacy_memory_fixture(runs, scope, run, AgentRunStatus.CANCELLED)
            if ending == "expired":
                async with sessions.begin() as db:
                    await db.execute(
                        text(
                            "UPDATE agent.agent_runs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"
                        ),
                        {"id": run.id},
                    )
        return memory_document(f"已处理第{item['part']}段")

    monkeypatch.setattr(memory, "_compress", compress)
    content = ('甲"\\' * 24000) + "末尾标志"
    if ending == "too_large":
        content *= 3
    old, large, next_id = await add_memory_history(
        sessions, scope, ["先前", content, "后续"]
    )
    run = await claim_summary_run(runs, scope)
    prior = await memory.catch_up(scope, run, large)
    assert prior == (old, memory_document("原来的摘要"))
    after = await memory.catch_up(scope, run, run.user_message_id)
    if ending == "ok":
        assert "".join(calls) == content and len(calls) == 3
        assert after == (large, memory_document("已处理第3段"))
        assert (await memory.catch_up(scope, run, run.user_message_id))[0] == next_id
    else:
        assert after == prior and await memory.read(scope) == prior
        assert (
            len(calls)
            == {
                "failure": 2,
                "timeout": 2,
                "cancelled": 3,
                "expired": 3,
                "too_large": 0,
            }[ending]
        )
    async with sessions() as db:
        assert (await db.get(Message, large)).content_blocks[0]["text"] == content
        assert (
            await db.execute(
                text(
                    "SELECT partial_message_id, partial_offset, partial_summary, batch_hash "
                    "FROM agent.shared_chat_memories WHERE conversation_id=:cid"
                ),
                {"cid": scope.conversation_id},
            )
        ).one() == (None, 0, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [401, 403, 429, 503, None, "empty", "timeout"],
)
async def test_summary_failure_attempts_once_per_request(run_sessions, status):
    import asyncio

    import httpx
    from langchain_core.messages import AIMessage
    from openai import APIStatusError

    from app.core.chat_context_policy import MemoryPolicy, ModelBudget
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.conversation.services.chat_memory_service import ChatMemoryService

    sessions, refs = run_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    apply_shared_memory_sql(sessions)
    attempts = 0

    class Model:
        def bind(self, **kwargs):
            return self

        async def ainvoke(self, messages):
            nonlocal attempts
            attempts += 1
            if status == "empty":
                return AIMessage("{}")
            if status == "timeout":
                await asyncio.sleep(10)
            if status is None:
                return AIMessage(
                    '{"facts":["Previous conversation was too long to summarize."],"constraints":[],"decisions":[],"open_items":[],"superseded":[]}'
                )
            raise APIStatusError(
                "synthetic",
                response=httpx.Response(
                    status, request=httpx.Request("POST", "https://example.invalid")
                ),
                body=None,
            )

    service = ChatMemoryService(
        AgentRunService(sessions),
        lambda: Model(),
        lambda _: ModelBudget(),
        MemoryPolicy(attempt_seconds=0.03 if status == "timeout" else 12),
    )
    try:
        ids = await add_memory_history(sessions, scope, ["历史约束"])
        run = await claim_summary_run(service.runs, scope)
        assert await service.catch_up(scope, run, ids[-1] + 1) == (0, None)
        assert await service.catch_up(scope, run, ids[-1] + 1) == (0, None)
        assert attempts == 2
    finally:
        await sessions.kw["bind"].dispose()




@pytest.mark.asyncio
async def test_p4_conversation_tool_uses_same_owner_and_honors_revocation(run_sessions):
    from sqlalchemy import update

    from app.harness.repositories.agent_run_repository import RunScope
    from app.tools.runtime.agent_tools import ConversationLookup, conversation_tool
    from app.tools.services.tool_registry import ToolDenied
    from app.core.exceptions import ConversationNotFoundError

    sessions, refs = run_sessions
    cid = refs["conversation_id"]
    scope = RunScope(refs["user_id"], cid)
    foreign = RunScope(refs["other_id"], cid)
    tool = conversation_tool(sessions)

    async def call(actor, target):
        return await tool.execute(actor, ConversationLookup(conversation_id=target))

    try:
        assert await call(scope, cid) == {"conversation_id": cid, "model_id": "qwen"}
        with pytest.raises(ToolDenied):
            await call(scope, refs["other_conversation_id"])
        with pytest.raises(ConversationNotFoundError):
            await call(foreign, cid)
        async with sessions.begin() as db:
            await db.execute(update(User).where(User.id == scope.user_id).values(is_active=False))
        with pytest.raises(ConversationNotFoundError):
            await call(scope, cid)
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_p4_inflight_database_revocation_discards_result_and_finishes_claim(
    event_sessions,
):
    import asyncio
    from dataclasses import replace
    from datetime import timedelta

    from sqlalchemy import update

    from app.core.agent_run_state import AgentRunStatus
    from app.core.exceptions import ConversationNotFoundError
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.tools.services.tool_registry import ToolAccess, READ_CONVERSATION
    from app.harness.services.harness_events import HarnessEvents
    from app.harness.services.run_execution_service import RunExecutionService
    from app.harness.workers.harness_worker import HarnessWorker
    from types import SimpleNamespace
    from test_harness_controls import Election
    from app.harness.services.harness_scheduling import HarnessScheduling
    from app.core.agent_run_state import RunProtocol
    from app.harness.models.agent_run import AgentRun
    from app.tools.services.tool_registry import ToolRegistry

    sessions, refs, conninfo = event_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions, HarnessEvents(sessions, conninfo))
    prior = conversation_tool(sessions)
    read = asyncio.Event()
    release = asyncio.Event()

    async def paused_execute(actual_scope, args):
        result = await prior.execute(actual_scope, args)
        read.set()
        await release.wait()
        return result

    executor = ToolExecutor(
        ToolRegistry([replace(prior, execute=paused_execute)]), sessions
    )
    try:
        scheduling = HarnessScheduling(runs, validate=lambda *_: None)
        accepted = await scheduling.submit(scope, chat_request(model_id="qwen"), kind="start")
        claimed = await runs.claim(scope, accepted.run_id, timedelta(seconds=60), protocol=RunProtocol.HARNESS)
        ledger = RunExecutionService(sessions, events=runs.events)
        pending = asyncio.create_task(executor.run_harness(ledger,
            ToolAccess(scope, frozenset({READ_CONVERSATION}), ""), run_id=claimed.id,
            generation=claimed.generation, message_id="test", call_id="read", name="get_conversation_status",
            arguments={"conversation_id": scope.conversation_id}))
        await asyncio.wait_for(read.wait(), 2)
        async with sessions.begin() as db:
            await db.execute(
                update(User).where(User.id == scope.user_id).values(is_active=False)
            )
        release.set()
        assert await pending == {"error": "tool_denied"}
        worker = HarnessWorker(
            SimpleNamespace(runs=runs, requests=scheduling, events=runs.events),
            SimpleNamespace(tools=executor),
            Election(),
        )
        await worker.fail(scope, claimed, "tool_access_revoked")
        async with sessions() as db:
            closed = await db.get(AgentRun, claimed.id)
            assert closed.status == AgentRunStatus.FAILED and closed.assistant_message_id is None
        with pytest.raises(ConversationNotFoundError):
            await runs.query(scope, run_id=claimed.id)
    finally:
        release.set()
        await sessions.kw["bind"].dispose()


def test_harness_sql_guards_reject_wrong_database(pg16):
    import psycopg

    with pg16("lock_baseline") as conn:
        for statement in (HARNESS_DDL, HARNESS_ROLLBACK):
            with pytest.raises(
                psycopg.errors.RaiseException, match="当前连接为 lock_baseline"
            ):
                conn.execute(statement)
            conn.rollback()


def test_harness_migration_and_rollback_preserve_legacy_history_and_assets(
    pg16, tmp_path
):
    from app.assets.models.asset import Asset

    source = f"historical_{uuid4().hex}"
    recovered = f"recovered_{uuid4().hex}"
    with pg16() as root:
        root.execute(f"CREATE DATABASE {source}")
        root.execute(f"CREATE DATABASE {recovered}")
    selection = (
        "SELECT id, user_id, conversation_id, user_message_id, assistant_message_id, "
        "status, generation, finished_at FROM agent.agent_runs ORDER BY id"
    )
    with pg16(source) as conn:
        create_jsonb_baseline(conn)
        conn.execute(DDL)
        refs = seed(conn)
        insert_run(
            conn,
            refs,
            status="completed",
            assistant_message_id=refs["assistant_id"],
            finished_at="now",
            generation=1,
        )
        insert_run(conn, refs, status="interrupted", finished_at="now", generation=1)
        insert_run(conn, refs, status="running", generation=1, lease_expires_at="now")
        table = Asset.__table__
        conn.execute(str(CreateTable(table).compile(dialect=dialect())))
        conn.execute(
            "INSERT INTO agent.assets (user_id, bucket, object_key, declared_mime_type, "
            "declared_size_bytes, upload_expires_at) VALUES "
            "(%s, 'fixture', 'fixture/asset', 'text/plain', 7, now() + interval '1 hour')",
            (refs["user_id"],),
        )
        preflight = (
            SQL / "verification/HARNESS_P1_01__preflight_run_contract.sql"
        ).read_text()
        conn.execute(preflight)
        original = conn.execute(selection).fetchall()
        history = conn.execute("SELECT * FROM agent.messages ORDER BY id").fetchall()
        assets = conn.execute("SELECT * FROM agent.assets ORDER BY id").fetchall()
        bin_dir = Path(os.environ["ASSET_TEST_PG_BIN"])
        dump_path = tmp_path / "legacy.dump"
        connection_flags = ["-h", conn.info.host, "-U", conn.info.user]
        subprocess.run(
            [bin_dir / "pg_dump", *connection_flags, "-Fc", "-f", dump_path, source],
            check=True,
            timeout=20,
            capture_output=True,
        )
        subprocess.run(
            [
                bin_dir / "pg_restore",
                *connection_flags,
                "--exit-on-error",
                "-d",
                recovered,
                dump_path,
            ],
            check=True,
            timeout=20,
            capture_output=True,
        )
        execute_harness_fixture_sql(conn, HARNESS_DDL)
        verify_harness = (
            SQL / "verification/HARNESS_P1_01__verify_run_contract.sql"
        ).read_text()
        conn.execute(verify_harness)
        assert conn.execute(selection).fetchall() == original
        execute_harness_fixture_sql(conn, HARNESS_ROLLBACK)
        assert conn.execute(VERIFY).fetchone() == (True,) * 7
        assert conn.execute(selection).fetchall() == original
        assert (
            conn.execute("SELECT * FROM agent.messages ORDER BY id").fetchall()
            == history
        )
        assert (
            conn.execute("SELECT * FROM agent.assets ORDER BY id").fetchall() == assets
        )
    with pg16(recovered) as conn:
        assert conn.execute(selection).fetchall() == original
        assert (
            conn.execute("SELECT * FROM agent.messages ORDER BY id").fetchall()
            == history
        )
        assert (
            conn.execute("SELECT * FROM agent.assets ORDER BY id").fetchall() == assets
        )


def test_harness_database_ownership_and_detachment(pg16):
    import psycopg

    from app.harness.models.agent_run import AgentRun

    name = f"harness_{uuid4().hex}"
    with pg16() as root:
        root.execute(f"CREATE DATABASE {name}")
    with pg16(name) as conn:
        create_jsonb_baseline(conn)
        conn.execute(DDL)
        refs = seed(conn)
        execute_harness_fixture_sql(conn, HARNESS_DDL)
        run_fields = {
            "protocol_version": 2,
            "source_conversation_id": refs["conversation_id"],
        }

        def create(**overrides):
            return insert_run(conn, refs, **(run_fields | overrides))

        parent = create()
        child = create(parent_run_id=parent, user_message_id=None)
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_parent_kind",
            lambda: create(parent_run_id=child, user_message_id=None),
        )
        assert_violation(
            conn,
            "23503",
            "fk_agent_runs_parent_source",
            lambda: create(
                parent_run_id=parent,
                user_message_id=None,
                user_id=refs["other_id"],
                conversation_id=refs["other_conversation_id"],
                source_conversation_id=refs["other_conversation_id"],
            ),
        )
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_detached_source",
            lambda: create(conversation_id=None, user_message_id=None),
        )
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_user_message_role",
            lambda: create(user_message_id=refs["assistant_id"]),
        )
        for status, fields in (
            ("pending", ""),
            ("running", ", generation = 1, lease_expires_at = now()"),
            ("waiting", ", lease_expires_at = NULL"),
            ("paused", ""),
        ):
            conn.execute(
                f"UPDATE agent.agent_runs SET status = %s{fields} WHERE id = %s",
                (status, parent),
            )
            assert_violation(conn, "23505", "ux_agent_runs_active_conversation", create)
        terminate = "UPDATE agent.agent_runs SET status = 'cancelled', finished_at = now() WHERE id = %s"
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_active_children",
            lambda: conn.execute(terminate, (parent,)),
        )
        conn.execute(terminate, (child,))
        conn.execute(terminate, (parent,))
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_parent_kind",
            lambda: create(
                parent_run_id=parent,
                user_message_id=None,
                status="cancelled",
                finished_at="now",
            ),
        )
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_terminal_immutable",
            lambda: conn.execute(
                "UPDATE agent.agent_runs SET status='waiting', finished_at=NULL WHERE id=%s",
                (parent,),
            ),
        )
        detach = "UPDATE agent.agent_runs SET conversation_id = NULL, user_message_id = NULL WHERE id IN (%s, %s)"
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_detached_source",
            lambda: conn.execute(detach, (parent, child)),
        )
        assert_violation(
            conn,
            "23514",
            "ck_agent_runs_harness_delete",
            lambda: conn.execute(
                "DELETE FROM agent.agent_runs WHERE id = %s", (parent,)
            ),
        )
        with conn.transaction():
            conn.execute(detach, (parent, child))
            conn.execute(
                "DELETE FROM agent.messages WHERE conversation_id=%s",
                (refs["conversation_id"],),
            )
            conn.execute(
                "DELETE FROM agent.conversations WHERE id=%s",
                (refs["conversation_id"],),
            )
        assert conn.execute(
            "SELECT user_id, conversation_id, source_conversation_id, parent_run_id FROM agent.agent_runs ORDER BY id"
        ).fetchall() == [
            (refs["user_id"], None, refs["conversation_id"], None),
            (refs["user_id"], None, refs["conversation_id"], parent),
        ]
        description_query = """
            SELECT attname, col_description(attrelid, attnum)
            FROM pg_attribute WHERE attrelid = 'agent.agent_runs'::regclass
                AND attnum > 0 AND NOT attisdropped
        """
        actual = dict(conn.execute(description_query).fetchall())
        # This fixture applies P1 only. P4 columns are verified on the P4 catalog.
        expected = {
            c.name: c.comment for c in AgentRun.__table__.columns
            if not c.name.startswith("memory_")
            and c.name not in {"rag_scope", "delegate_execution_id", "subagent_spec"}
        }
        assert actual == expected
        assert all(
            any("\u4e00" <= c <= "\u9fff" for c in description)
            for description in actual.values()
        )
        with pytest.raises(psycopg.errors.RaiseException, match="已有 Harness 记录"):
            execute_harness_fixture_sql(conn, HARNESS_ROLLBACK)
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM agent.agent_runs").fetchone() == (2,)


@pytest.mark.asyncio
async def test_harness_duplicates_partial_results_and_delete_route(ledger_sessions, pg16):
    import asyncio
    from datetime import timedelta
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from app.conversation.routers.conversation_controller import router
    from app.core.agent_run_state import AgentRunStatus as Status
    from app.core.agent_run_state import RunProtocol
    from app.core.exceptions import ChatRunError
    from app.db.session import get_session
    from app.auth.dependencies.current_user import get_current_user
    from app.harness.models.agent_run import AgentRun
    from app.main import chat_run_error
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService

    sessions, refs = ledger_sessions
    with pg16(sessions.kw["bind"].url.database) as conn:
        execute_harness_fixture_sql(conn, (SQL / "migrations/HARNESS_P2_04__terminal_run_cleanup_guard.sql").read_text())
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    service = AgentRunService(sessions)
    protocol = RunProtocol.HARNESS

    from app.harness.services.harness_scheduling import HarnessScheduling
    scheduling = HarnessScheduling(service, validate=lambda *_: None)

    async def accept(request):
        return await scheduling.submit(scope, request, kind="start")

    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ChatRunError, chat_run_error)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=scope.user_id
    )

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_session] = session
    try:
        ids = []
        for status, completeness in (
            (Status.COMPLETED, "complete"),
            (Status.COMPLETED, "partial"),
            (Status.FAILED, "partial"),
            (Status.CANCELLED, "partial"),
        ):
            request = chat_request()
            accepted, duplicate = await asyncio.gather(
                accept(request), accept(request)
            )
            assert duplicate == accepted
            assert (
                await service.claim(scope, accepted.run_id, timedelta(seconds=30))
                is None
            )
            claim = await service.claim(
                scope, accepted.run_id, timedelta(seconds=30), protocol=protocol
            )
            assert claim is not None and claim.generation == 1
            body = (
                "已保存的完整结果" if completeness == "complete" else "已保存的部分结果"
            )
            blocks = [{"type": "text", "text": body}]
            if completeness == "complete":
                with pytest.raises(ValueError, match="显式指定结果完整性"):
                    await service.complete(
                        scope, claim.id, claim.generation, blocks, protocol=protocol
                    )
            saved = await service.complete(
                scope,
                claim.id,
                claim.generation,
                blocks,
                protocol=protocol,
                target=status,
                result_completeness=completeness,
                error_code="fixture_partial" if status == Status.FAILED else None,
            )
            assert saved.status == status and saved.result_completeness == completeness
            assert await service.query(scope, run_id=claim.id) == saved
            assert (
                saved.assistant_message_id and saved.content_blocks[0]["text"] == body
            )
            ids.append(claim.id)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.delete(f"/conversations/{scope.conversation_id}")
        assert response.status_code == 204
        async with sessions() as db:
            rows = (await db.scalars(select(AgentRun).order_by(AgentRun.id))).all()
            assert [row.id for row in rows] == ids
            assert all(row.user_message_id is None and row.assistant_message_id is None for row in rows)
            assert all(row.conversation_id is None and row.source_conversation_id == scope.conversation_id for row in rows)
            assert await db.get(Conversation, scope.conversation_id) is None
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_context_uses_scoped_run_rounds_instead_of_message_ids(
    ledger_sessions,
):
    from sqlalchemy import select

    from app.core.agent_run_state import RunProtocol
    from app.core.chat_context_policy import MemoryPolicy, ModelBudget
    from app.harness.models.agent_run import AgentRun
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService
    from app.conversation.services.chat_context_service import ChatContextService
    from app.llm.services.model_registry import ModelEntry

    sessions, refs = ledger_sessions
    scope = RunScope(refs["user_id"], refs["conversation_id"])
    runs = AgentRunService(sessions)
    context = ChatContextService(
        runs,
        summaries=False,
        get_summary_model=None,
        get_budget=None,
        policy=MemoryPolicy(),
    )
    try:
        async with sessions.begin() as db:
            user = await db.get(Message, refs["user_message_id"])
            reply = await db.get(Message, refs["assistant_id"])
            user.content_blocks = [{"type": "text", "text": "可信历史请求"}]
            reply.content_blocks = [{"type": "text", "text": "已有部分结果"}]
            pending_id = (
                await db.scalars(
                    select(Message.id).where(Message.id == refs["other_message_id"])
                )
            ).one()
            history_run = AgentRun(
                user_id=scope.user_id,
                conversation_id=scope.conversation_id,
                user_message_id=user.id,
                assistant_message_id=reply.id,
                client_request_id=uuid4(),
                request_fingerprint="0" * 64,
                model_id="qwen",
                protocol_version=RunProtocol.HARNESS,
                source_conversation_id=scope.conversation_id,
                status="failed",
                error_code="fixture",
                result_completeness="partial",
                generation=1,
                finished_at=user.created_at,
            )
            db.add(history_run)
        from app.harness.services.harness_scheduling import HarnessScheduling
        accepted = await HarnessScheduling(runs, validate=lambda *_: None).submit(
            scope, chat_request("当前请求"), kind="start"
        )
        async with sessions.begin() as db:
            current = await db.get(AgentRun, accepted.run_id)
            newer_reply = Message(
                conversation_id=scope.conversation_id,
                role="assistant",
                content_blocks=[{"type": "text", "text": "较晚 ID 的已收口回复"}],
            )
            db.add(newer_reply)
            await db.flush()
            previous = await db.get(AgentRun, history_run.id)
            previous.assistant_message_id = newer_reply.id
            assert newer_reply.id > current.user_message_id
        entry = ModelEntry("qwen", "Fixture", None, budget=ModelBudget())
        messages = await context.build_harness_history(scope, current, entry)
        assert [m.content for m in messages] == [
            "可信历史请求",
            "[历史 Run 状态：failed，回复为部分结果]\n较晚 ID 的已收口回复",
        ]
        assert all(m.id != f"message-{pending_id}" for m in messages)
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_atomic_run_capacity_and_release(ledger_sessions):
    import asyncio
    from datetime import timedelta

    from sqlalchemy import func, select

    from app.core.agent_run_state import AgentRunStatus as Status
    from app.core.agent_run_state import RunProtocol
    from app.core.exceptions import ChatRunError
    from app.harness.models.agent_run import AgentRun
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService

    sessions, refs = ledger_sessions
    service = AgentRunService(sessions)
    protocol = RunProtocol.HARNESS

    async def scopes(user_id, count):
        async with sessions.begin() as db:
            conversations = [
                Conversation(user_id=user_id, title="准入测试") for _ in range(count)
            ]
            db.add_all(conversations)
            await db.flush()
            return [RunScope(user_id, row.id) for row in conversations]

    from app.harness.services.harness_scheduling import HarnessScheduling
    scheduling = HarnessScheduling(service, validate=lambda *_: None)

    async def accept(scope):
        response = await scheduling.submit(scope, chat_request(), kind="start")
        return scope, response.run_id

    async def race(batch, accepted_count):
        results = await asyncio.gather(
            *(accept(scope) for scope in batch), return_exceptions=True
        )
        accepted = [result for result in results if isinstance(result, tuple)]
        rejected = [result for result in results if not isinstance(result, tuple)]
        assert len(accepted) == accepted_count
        assert len(rejected) == len(batch) - accepted_count
        assert all(
            isinstance(exc, ChatRunError)
            and exc.code == "run_capacity_exhausted"
            and exc.status == 429
            for exc in rejected
        ), rejected
        return accepted

    try:
        owner = await scopes(refs["user_id"], 11)
        other = await scopes(refs["other_id"], 10)
        async with sessions.begin() as db:
            third_user = User(username="p1_capacity_third", password_hash="fixture")
            db.add(third_user)
            await db.flush()
        third = await scopes(third_user.id, 2)
        first = await race(owner, 10)
        await race(other[:9], 9)
        await race([other[9], third[0]], 1)
        await race(third[1:], 0)

        async def claim(candidate, lease=timedelta(seconds=60)):
            scope, run_id = candidate
            return await service.claim(scope, run_id, lease, protocol=protocol)

        expired = await claim(first[0], timedelta(seconds=-1))
        assert expired is not None
        contenders = await asyncio.gather(
            claim(first[1]), claim(first[1]), claim(first[2])
        )
        assert sum(row is not None for row in contenders) == 1
        assert await claim(first[0]) is None
        assert await claim(first[3]) is None

        winner = next(row for row in contenders if row is not None)
        winner_scope = RunScope(winner.user_id, winner.conversation_id)
        finished = await service.complete(
            winner_scope,
            winner.id,
            winner.generation,
            [{"type": "text", "text": "释放运行名额"}],
            protocol=protocol,
            result_completeness="complete",
        )
        assert finished.status == Status.COMPLETED
        assert await claim(first[3]) is not None
        await race(third[1:], 1)
        async with sessions() as db:
            assert await db.scalar(select(func.count()).select_from(AgentRun)) == 21
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.role == "user")
                )
                == 23
            )  # 21 个通过准入的新消息，两条 fixture 旧消息。
    finally:
        await sessions.kw["bind"].dispose()


@pytest.fixture
def ledger_sessions(pg16, run_sessions):
    sessions, refs = run_sessions
    name = sessions.kw["bind"].url.database
    assert name.startswith("runtime_")
    with pg16(name) as conn:
        execute_harness_fixture_sql(
            conn, (SQL / "migrations/HARNESS_P1_03__execution_ledger.sql").read_text()
        )
        subprocess.run(
            [
                Path(os.environ["ASSET_TEST_PG_BIN"]) / "psql",
                "-X",
                "-w",
                "-v",
                "ON_ERROR_STOP=1",
                "-h",
                conn.info.host,
                "-U",
                conn.info.user,
                "-d",
                name,
                "-f",
                SQL / "migrations/P2_09__langgraph_checkpointer_3_2_0.sql",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        execute_harness_fixture_sql(
            conn, (SQL / "migrations/HARNESS_P1_05__run_events.sql").read_text()
        )
        for migration in (
            "HARNESS_P2_01__run_requests.sql",
            "HARNESS_P2_02__approvals.sql",
            "HARNESS_P2_03__background_execution_metadata.sql",
        ):
            execute_harness_fixture_sql(conn, (SQL / "migrations" / migration).read_text())
        p4 = (SQL / "review/HARNESS_P4__database_candidate.sql").read_text()
        conn.execute(p4[p4.index("ALTER TABLE agent.run_requests"):p4.index("-- P4.04")])
        conn.execute(p4[p4.index("ALTER TABLE agent.run_requests ADD COLUMN rag_scope"):p4.index("ALTER TABLE agent.agent_runs ADD CONSTRAINT ck_agent_runs_rag_scope")])
        conn.execute(p4[p4.index("ALTER TABLE agent.run_requests ADD CONSTRAINT ck_run_requests_rag_scope"):p4.index("COMMENT ON COLUMN agent.agent_runs.rag_scope")])
        conn.execute(p4[p4.index("COMMENT ON COLUMN agent.run_requests.rag_scope"):p4.index("-- P4.05")])
    return sessions, refs


async def start_ledger_run(sessions, refs):
    from datetime import timedelta

    from app.core.agent_run_state import RunProtocol
    from app.harness.repositories.agent_run_repository import RunScope
    from app.harness.services.agent_run_service import AgentRunService

    scope = RunScope(refs["user_id"], refs["conversation_id"])
    service = AgentRunService(sessions)
    from app.harness.services.harness_scheduling import HarnessScheduling
    accepted = await HarnessScheduling(service, validate=lambda *_: None).submit(scope, chat_request(), kind="start")
    run = await service.claim(
        scope, accepted.run_id, timedelta(seconds=90), protocol=RunProtocol.HARNESS
    )
    assert run is not None
    return scope, run


@pytest.mark.asyncio
async def test_harness_ledger_stable_identity_and_settlement(ledger_sessions):
    import asyncio
    from dataclasses import replace

    from sqlalchemy import select

    from app.harness.models.run_execution import RunExecution
    from app.harness.services.run_execution_service import (
        ExecutionLimits,
        ExecutionOutcome,
        ExecutionRequest,
        RunExecutionService,
    )

    sessions, refs = ledger_sessions
    try:
        scope, run = await start_ledger_run(sessions, refs)
        limits = ExecutionLimits(
            tokens=100, model_calls=5, model_slots=1, wait_seconds=0.05
        )
        ledger = RunExecutionService(sessions, limits)
        request = ExecutionRequest(
            scope,
            run.id,
            run.generation,
            "model",
            "turn-1",
            run.model_id,
            reserved_tokens=80,
        )
        contenders = await asyncio.gather(*(ledger.reserve(request) for _ in range(4)))
        assert sum(item.granted for item in contenders) == 1
        assert len({item.row.execution_id for item in contenders}) == 1
        row = contenders[0].row
        restarted = RunExecutionService(sessions, limits)
        first = await restarted.settle(
            request, row, ExecutionOutcome("not_started", code="safe_retry")
        )
        assert (
            first.started_at and first.finished_at and first.actual_input_tokens is None
        )
        raced_retry = await asyncio.gather(
            *(restarted.reserve(request, retry_after=1) for _ in range(3))
        )
        assert sum(item.granted for item in raced_retry) == 1
        retry = raced_retry[0].row
        assert all(
            item.row.attempt == 2 and item.row.execution_id == row.execution_id
            for item in raced_retry
        )
        duplicate_release = await restarted.settle(
            request, row, ExecutionOutcome("unknown", code="stale")
        )
        assert duplicate_release.status == "not_started"
        await restarted.settle(
            request, retry, ExecutionOutcome("failed", code="safe_retry", usage=(20, 0))
        )
        third = (await restarted.reserve(request, retry_after=2)).row
        assert third.attempt == 3 and third.execution_id == row.execution_id
        await restarted.settle(
            request,
            third,
            ExecutionOutcome("succeeded", result={"reply": "ok"}, usage=(1, 2)),
        )
        replay = await ledger.reserve(request, retry_after=3)
        assert not replay.granted and replay.row.result == {"reply": "ok"}

        new_request = replace(request, message_id="turn-2", reserved_tokens=70)
        last = await restarted.reserve(new_request)
        assert last.granted
        settled = await restarted.settle(
            new_request, last.row, ExecutionOutcome("succeeded", result={"reply": "ok"})
        )
        assert (
            settled.actual_input_tokens is None and settled.actual_output_tokens is None
        )
        rejected = await ledger.reserve(
            replace(request, message_id="turn-3", reserved_tokens=8)
        )
        assert (
            not rejected.granted
            and rejected.row.error_code == "execution_budget_exhausted"
        )
        async with sessions() as db:
            rows = (await db.scalars(select(RunExecution))).all()
            assert len(rows) == 5
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_ledger_distinguishes_local_timeout_and_unknown(ledger_sessions):
    import asyncio
    from dataclasses import replace

    from sqlalchemy import select

    from app.harness.models.run_execution import RunExecution
    from app.harness.services.run_execution_service import (
        ExecutionLimits,
        ExecutionOutcome,
        ExecutionRequest,
        RunExecutionService,
    )

    sessions, refs = ledger_sessions
    try:
        scope, run = await start_ledger_run(sessions, refs)
        limits = ExecutionLimits(
            model_slots=1,
            tool_slots=2,
            model_seconds=0.03,
            tool_seconds=0.03,
            wait_seconds=0.1,
        )
        ledger = RunExecutionService(sessions, limits)
        tool = ExecutionRequest(
            scope,
            run.id,
            run.generation,
            "tool",
            "assistant-turn",
            "read_only",
            "call-1",
        )
        model = ExecutionRequest(
            scope,
            run.id,
            run.generation,
            "model",
            "model-turn",
            run.model_id,
            reserved_tokens=500,
        )

        async def slow(_execution):
            await asyncio.sleep(10)

        async def fast(_execution):
            return ExecutionOutcome("succeeded", result={"value": "retained"})

        failure, success = await asyncio.gather(
            ledger.execute(tool, slow),
            ledger.execute(replace(tool, tool_call_id="call-2"), fast),
        )
        assert (failure.status, failure.error_code) == ("failed", "operation_timeout")
        assert success.status == "succeeded" and success.result == {"value": "retained"}
        unknown = await ledger.execute(model, slow)
        assert unknown.status == "unknown" and unknown.error_code == "operation_timeout"
        restarted = RunExecutionService(sessions, limits)
        hits = 0

        async def must_not_execute(_execution):
            nonlocal hits
            hits += 1
            return await fast(_execution)

        replay = await restarted.execute(model, must_not_execute)
        waited_request = replace(model, message_id="second-turn")
        waiter = asyncio.create_task(
            restarted.execute(waited_request, must_not_execute)
        )
        async with sessions() as db:
            for _ in range(20):
                waiting = await db.scalar(
                    select(RunExecution.status).where(
                        RunExecution.invocation_key == waited_request.key()
                    )
                )
                if waiting == "waiting":
                    break
                await asyncio.sleep(0.005)
        assert waiting == "waiting"
        expired = await waiter
        assert replay.execution_id == unknown.execution_id and hits == 0
        assert expired.status == "not_started" and expired.started_at is None
        assert expired.error_code == "resource_wait_timeout"
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_trusted_tool_authorization_and_replay(ledger_sessions):
    from dataclasses import replace

    from app.core.exceptions import ChatRunError
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.harness.services.run_execution_service import RunExecutionService
    from app.tools.services.tool_registry import READ_CONVERSATION, ToolAccess, ToolRegistry

    sessions, refs = ledger_sessions
    try:
        scope, run = await start_ledger_run(sessions, refs)
        access = ToolAccess(scope, frozenset({READ_CONVERSATION}), "")
        original = conversation_tool(sessions)
        hits = 0

        async def count(scope, query):
            nonlocal hits
            hits += 1
            return await original.execute(scope, query)

        executor = ToolExecutor(
            ToolRegistry([replace(original, execute=count)]), sessions
        )
        ledger = RunExecutionService(sessions)

        async def invoke(access, call_id, arguments):
            return await executor.run_harness(
                ledger,
                access,
                run_id=run.id,
                generation=run.generation,
                message_id="ai-1",
                call_id=call_id,
                name=original.tool.name,
                arguments=arguments,
            )

        assert await invoke(
            access, "wrong-target", {"conversation_id": refs["other_conversation_id"]}
        ) == {"error": "invalid_input"}
        assert await invoke(
            access,
            "spoof",
            {"conversation_id": scope.conversation_id, "user_id": scope.user_id},
        ) == {"error": "invalid_input"}
        assert await invoke(replace(access, permissions=frozenset()), "denied", {}) == {
            "error": "tool_denied"
        }
        with pytest.raises(ChatRunError, match="无有效执行资格"):
            await invoke(
                replace(
                    access,
                    scope=replace(
                        scope,
                        user_id=refs["other_id"],
                        conversation_id=refs["other_conversation_id"],
                    ),
                ),
                "cross-run",
                {},
            )
        payload = {"conversation_id": scope.conversation_id}
        original_result = await invoke(access, "read", payload)
        assert original_result == {**payload, "model_id": run.model_id}
        assert await invoke(access, "read", payload) == original_result
        assert hits == 1

        async def mismatched_result(scope, query):
            return {
                "conversation_id": refs["other_conversation_id"],
                "model_id": run.model_id,
            }

        executor = ToolExecutor(
            ToolRegistry([replace(original, execute=mismatched_result)]), sessions
        )
        for _ in range(2):
            assert await invoke(access, "mismatched-result", payload) == {
                "error": "invalid_result"
            }
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_ledger_real_platform_slots_and_model_overage(ledger_sessions):
    import asyncio
    from dataclasses import replace

    from app.harness.services.run_execution_service import (
        ExecutionLimits,
        ExecutionOutcome,
        ExecutionRequest,
        RunExecutionService,
    )

    sessions, refs = ledger_sessions
    try:
        scope, run = await start_ledger_run(sessions, refs)
        other_scope, other_run = await start_ledger_run(
            sessions,
            {
                "user_id": refs["other_id"],
                "conversation_id": refs["other_conversation_id"],
            },
        )
        ledger = RunExecutionService(sessions)
        tool_template = ExecutionRequest(
            scope, run.id, run.generation, "tool", "ai", "read_only", "call"
        )
        model_template = ExecutionRequest(
            scope,
            run.id,
            run.generation,
            "model",
            "model",
            run.model_id,
            reserved_tokens=100,
        )
        assert ledger.limits == ExecutionLimits(
            tokens=2_000_000, model_calls=100, tool_calls=200,
            model_slots=6, maintenance_tokens=300_000, maintenance_model_calls=3,
            tool_slots=10, model_seconds=300, tool_seconds=60, wait_seconds=600,
        )
        for kind, defaults, template in (
            ("tool", 10, tool_template),
            ("model", 6, model_template),
        ):
            requests = [
                (
                    replace(template, message_id=f"msg-{n}")
                    if n % 2
                    else replace(
                        template,
                        scope=other_scope,
                        run_id=other_run.id,
                        generation=other_run.generation,
                        message_id=f"msg-{n}",
                    )
                )
                for n in range(defaults + 2)
            ]
            decisions = await asyncio.gather(*(ledger.reserve(req) for req in requests))
            assert sum(decision.granted for decision in decisions) == defaults
            granted = [
                (req, decision.row)
                for req, decision in zip(requests, decisions)
                if decision.granted
            ]
            waiting = [
                (req, decision.row)
                for req, decision in zip(requests, decisions)
                if not decision.granted
            ]
            req, row = waiting[0]
            await ledger.abandon_wait(row)
            reread = await ledger.reserve(req)
            assert (
                reread.row.error_code == "cancelled_before_start" and not reread.granted
            )
            credited = ExecutionOutcome("not_started", code="cancelled_before_start")
            await ledger.settle(*granted[0], credited)
            req, original = waiting[1]
            released = await ledger.reserve(req)
            assert (
                released.granted and released.row.execution_id == original.execution_id
            )
            # 超出估计的供应商 usage 如实入账，之后同一主 Run 的自主操作全部阻断。
            if kind == "model":
                await ledger.settle(
                    req,
                    released.row,
                    ExecutionOutcome(
                        "failed", code="synthetic_provider_error", usage=(2_000_000, 1)
                    ),
                )
                denied = await ledger.reserve(replace(req, message_id="after-overage"))
                assert denied.row.error_code == "execution_budget_exhausted"
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_graph_replays_tools_after_snapshot_failure_and_scopes_input(
    ledger_sessions, monkeypatch
):
    from types import SimpleNamespace

    import httpx
    from langchain_openai import ChatOpenAI
    from langgraph.checkpoint.memory import InMemorySaver

    from app.core.exceptions import ChatRunError
    from app.harness.runtime import harness_graph
    from app.harness.runtime import harness_model_execution
    from app.harness.runtime.harness_graph import HarnessGraph
    from app.tools.runtime.agent_tools import ToolExecutor, conversation_tool
    from app.llm.services.model_registry import ModelEntry, ModelRegistry
    from app.harness.services.run_execution_service import RunExecutionService
    from app.tools.services.tool_registry import ToolRegistry

    sessions, refs = ledger_sessions
    secret = "p1-synthetic-secret-marker-144f"
    monkeypatch.setattr(harness_graph, "known_model_secrets", lambda: (secret,))
    monkeypatch.setattr(
        harness_model_execution, "known_model_secrets", lambda: (secret,)
    )
    calls = []
    tool_operations = 0
    original = conversation_tool(sessions)

    async def tool(scope, query):
        nonlocal tool_operations
        tool_operations += 1
        return await original.execute(scope, query)

    async def llm(request):
        payload = json.loads(request.content)
        assert secret not in request.content.decode()
        calls.append(payload)
        if len(calls) == 1:
            response = {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-graph-1",
                        "type": "function",
                        "function": {
                            "name": original.tool.name,
                            "arguments": json.dumps(
                                {"conversation_id": refs["conversation_id"]}
                            ),
                        },
                    }
                ],
            }
            stop = "tool_calls"
        else:
            assert payload["messages"][-1]["role"] == "tool"
            assert payload["messages"][-1]["tool_call_id"] == "call-graph-1"
            response = {"content": "会话显示已核验。"}
            stop = "stop"
        return httpx.Response(
            200,
            json={
                "id": "mock",
                "object": "chat.completion",
                "model": "qwen-plus",
                "created": 0,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", **response},
                        "finish_reason": stop,
                    }
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 7,
                    "total_tokens": 19,
                },
            },
        )

    class SnapshotFailure(HarnessGraph):
        async def execute_tools(self, state, runtime):
            await super().execute_tools(state, runtime)
            raise RuntimeError("synthetic failure after durable tool result")

    async def history(*args):
        return []

    async def media(scope, blocks):
        return [{"type": "text", "text": "查询当前会话。" + secret}]

    try:
        from dataclasses import replace

        from sqlalchemy import update

        from app.conversation.models.message import Message

        scope, run = await start_ledger_run(sessions, refs)
        async with sessions.begin() as db:
            await db.execute(
                update(Message)
                .where(Message.id == run.user_message_id)
                .values(
                    content_blocks=[{"type": "text", "text": "查询当前会话。" + secret}]
                )
            )
        async with httpx.AsyncClient(transport=httpx.MockTransport(llm)) as http:
            entry = ModelEntry(
                "qwen",
                "Qwen",
                ChatOpenAI(
                    model="qwen-plus",
                    api_key="synthetic-test-key",
                    base_url="https://fixture.invalid/v1",
                    http_async_client=http,
                    max_retries=0,
                    use_responses_api=False,
                ),
                provider="dashscope",
                supports_tools=True,
            )
            saver = InMemorySaver()
            dependencies = dict(
                models=ModelRegistry([entry]),
                ledger=RunExecutionService(sessions),
                tools=ToolExecutor(
                    ToolRegistry([replace(original, execute=tool)]), sessions
                ),
                history=SimpleNamespace(build_harness_history=history),
                media=SimpleNamespace(adapt=media),
            )
            failed = SnapshotFailure(saver, **dependencies)
            with pytest.raises(ChatRunError, match="未启用强制规划"):
                await failed.drive(
                    scope, run.id, run.generation, planning_mode="required"
                )
            with pytest.raises(ChatRunError, match="缺少可兼容的原运行现场"):
                await failed.drive(scope, run.id, run.generation, resume=True)
            assert not calls and not tool_operations
            with pytest.raises(RuntimeError, match="synthetic failure"):
                await failed.drive(scope, run.id, run.generation)
            assert len(calls) == tool_operations == 1
            recovered = HarnessGraph(saver, **dependencies)
            state = await recovered.drive(scope, run.id, run.generation, resume=True)
            assert set(state) == {
                "messages",
                "planning_mode",
                "planning_completed",
                "todos",
                "context_summary",
                "memory_context",
                "task_message_ids",
                "steer_cursor",
                "outcome",
            }
            assert state["outcome"]["completeness"] == "complete"
            assert state == await recovered.drive(
                scope, run.id, run.generation, resume=True
            )
            assert len(calls) == 2 and tool_operations == 1
            for snapshot in [
                row
                async for row in recovered.graph.aget_state_history(
                    {"configurable": {"thread_id": str(run.id)}}
                )
            ]:
                assert secret not in str(snapshot.values)
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_ledger_stops_at_each_actual_call_budget(ledger_sessions):
    from dataclasses import replace

    from app.harness.services.run_execution_service import (
        ExecutionLimits,
        ExecutionOutcome,
        ExecutionRequest,
        RunExecutionService,
    )

    sessions, refs = ledger_sessions
    try:
        for kind in ("model", "tool"):
            current_refs = (
                refs
                if kind == "model"
                else {
                    "user_id": refs["other_id"],
                    "conversation_id": refs["other_conversation_id"],
                }
            )
            scope, run = await start_ledger_run(sessions, current_refs)
            ledger = RunExecutionService(
                sessions, ExecutionLimits(model_calls=1, tool_calls=1)
            )
            first = ExecutionRequest(
                scope,
                run.id,
                run.generation,
                kind,
                "model-anchor",
                run.model_id if kind == "model" else "read_only",
                tool_call_id=None if kind == "model" else "tool-anchor",
                reserved_tokens=50 if kind == "model" else 0,
            )
            hits = 0

            async def operation(_execution):
                nonlocal hits
                hits += 1
                return ExecutionOutcome("succeeded", result={"value": "completed"})

            assert (await ledger.execute(first, operation)).status == "succeeded"
            second = replace(first, message_id="next-anchor")
            result = await ledger.execute(second, operation)
            assert (
                result.status == "denied"
                and result.error_code == "execution_budget_exhausted"
            )
            assert hits == 1
    finally:
        await sessions.kw["bind"].dispose()


@pytest.fixture
def event_sessions(pg16, ledger_sessions):
    from psycopg.conninfo import make_conninfo

    sessions, refs = ledger_sessions
    name = sessions.kw["bind"].url.database
    assert name.startswith("runtime_")
    with pg16(name) as conn:
        conninfo = make_conninfo(host=conn.info.host, dbname=name, user=conn.info.user)
    return sessions, refs, conninfo


@pytest.mark.asyncio
async def test_harness_event_commit_order_rollback_and_ownership(event_sessions):
    import asyncio
    from dataclasses import replace

    from sqlalchemy import text

    from app.core.exceptions import ChatRunError, ConversationNotFoundError
    from app.harness.services.harness_events import HarnessEvents

    sessions, refs, conninfo = event_sessions
    events = HarnessEvents(sessions, conninfo)
    try:
        scope, run = await start_ledger_run(sessions, refs)
        async with sessions.begin() as db:
            child = await db.scalar(
                text("""
                INSERT INTO agent.agent_runs (user_id, conversation_id, source_conversation_id,
                    parent_run_id, model_id, protocol_version, client_request_id, request_fingerprint,
                    status, generation, lease_expires_at, delegate_execution_id, subagent_spec)
                SELECT user_id, conversation_id, source_conversation_id, id, model_id, 2,
                    :key, repeat('0', 64), 'running', 1, lease_expires_at, :key, '{"name": "event fixture"}'::jsonb
                FROM agent.agent_runs WHERE id = :root RETURNING id
            """),
                {"root": run.id, "key": uuid4()},
            )
        entered = asyncio.Event()

        async def child_event():
            async with sessions.begin() as db:
                entered.set()
                return await events.append(db, scope, child, 1)

        async with sessions.begin() as db:
            assert await events.append(db, scope, run.id, run.generation) == 1
            task = asyncio.create_task(child_event())
            await entered.wait()
            assert (await events.inspection(scope, run.id))["cursor"] == 0
            assert not task.done()
        assert await asyncio.wait_for(task, 3) == 2
        page = await events._page(scope, run.id, 0)
        assert [(event["seq"], event["run_id"]) for event in page] == [
            (1, run.id),
            (2, child),
        ]
        assert [event["seq"] for event in await events._page(scope, child, 0)] == [2]
        with pytest.raises(RuntimeError, match="force rollback"):
            async with sessions.begin() as db:
                assert await events.append(db, scope, child, 1) == 3
                raise RuntimeError("force rollback")
        assert (await events.inspection(scope, run.id))["cursor"] == 2
        for bad_scope, bad_run, generation, exception in (
            (scope, child, 0, ChatRunError),
            (scope, refs["other_message_id"] + 10000, 1, ChatRunError),
            (
                replace(scope, user_id=refs["other_id"]),
                run.id,
                1,
                ConversationNotFoundError,
            ),
        ):
            with pytest.raises(exception):
                async with sessions.begin() as db:
                    await events.append(db, bad_scope, bad_run, generation)
        async with sessions.begin() as db:
            assert await events.append(db, scope, run.id, run.generation) == 3
        assert [event["seq"] for event in await events._page(scope, run.id, 0)] == [
            1,
            2,
            3,
        ]
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_event_listen_poll_and_terminal_authority(
    event_sessions, monkeypatch
):
    import asyncio
    from contextlib import aclosing
    from unittest.mock import patch

    from sqlalchemy import text

    from app.core.agent_run_state import RunProtocol
    from app.harness.services import harness_events
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_events import HarnessEvents
    from app.harness.services.run_execution_service import (
        ExecutionOutcome,
        ExecutionRequest,
        RunExecutionService,
    )

    sessions, refs, conninfo = event_sessions
    monkeypatch.setattr(harness_events, "POLL_SECONDS", 0.1)
    events = HarnessEvents(sessions, conninfo)
    runs = AgentRunService(sessions, events)
    try:
        scope, run = await start_ledger_run(sessions, refs)
        read = events.stream(scope, run.id, 0)
        async with aclosing(read):
            assert await anext(read) == (
                "run.snapshot",
                None,
                {
                    "run_id": run.id,
                    "root_run_id": run.id,
                    "cursor": 0,
                    "data": {
                        "status": "running",
                        "assistant_message_id": None,
                        "result_completeness": None,
                    },
                    "history_available": True,
                    "temporary_output": "unavailable",
                },
            )
            ledger = RunExecutionService(sessions, events=events)
            request = ExecutionRequest(
                scope,
                run.id,
                run.generation,
                "model",
                "anchor",
                run.model_id,
                reserved_tokens=20,
            )

            async def operation(_execution):
                return ExecutionOutcome(
                    "succeeded",
                    result={"fixture": "synthetic-secret-never-publish"},
                    usage=(5, 3),
                )

            assert (
                await asyncio.wait_for(ledger.execute(request, operation), 3)
            ).status == "succeeded"
            started, completed = await anext(read), await anext(read)
            assert (started[0], started[1], completed[0], completed[1]) == (
                "model.started",
                1,
                "model.completed",
                2,
            )
            assert "synthetic-secret-never-publish" not in repr((started, completed))
        assert (await runs.query(scope, run_id=run.id)).status == "running"

        # A direct append deliberately does not notify. It must still be replayed.
        async with sessions.begin() as db:
            assert await events.append(db, scope, run.id, run.generation) == 3
        async with aclosing(events.stream(scope, run.id, 2)) as read:
            assert (await anext(read))[0:2] == ("run.snapshot", None)
            assert (await anext(read))[0:2] == ("run.started", 3)

            async def broken_insert(db, *args, **kwargs):
                # Force a real PostgreSQL error after allocating/inserting under the savepoint.
                await original_append(db, *args, **kwargs)
                await db.execute(text("SELECT 1 / 0"))

            original_append = events.append
            with (
                patch.object(events, "append", broken_insert),
                patch.object(
                    harness_events.logger,
                    "warning",
                    side_effect=RuntimeError("broken logger"),
                ),
            ):
                result = await runs.complete(
                    scope,
                    run.id,
                    run.generation,
                    [{"type": "text", "text": "fixture reply"}],
                    protocol=RunProtocol.HARNESS,
                    result_completeness="complete",
                )
            assert result.status == "completed"
            frames = [frame async for frame in read]
            assert frames[-1][0:2] == ("run.snapshot", None)
            assert frames[-1][2]["data"]["status"] == "completed"
        assert (await runs.query(scope, run_id=run.id)).content_blocks == [
            {"type": "text", "text": "fixture reply"}
        ]
        assert (await events.inspection(scope, run.id))["cursor"] == 3
        assert [frame["seq"] for frame in await events._page(scope, run.id, 0)] == [
            1,
            2,
            3,
        ]
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_inspection_commit_between_cursor_and_state(
    event_sessions, monkeypatch
):
    from contextlib import aclosing
    from datetime import timedelta

    from sqlalchemy import text

    from app.core.agent_run_state import RunProtocol
    from app.core.exceptions import ConversationNotFoundError
    from app.harness.services import harness_events
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_events import HarnessEvents

    sessions, refs, conninfo = event_sessions
    events = HarnessEvents(sessions, conninfo)
    runs = AgentRunService(sessions, events)
    try:
        scope, run = await start_ledger_run(sessions, refs)
        original = events._run
        reads = 0

        async def read_between_commit(db, current_scope, run_id):
            nonlocal reads
            reads += 1
            if reads == 2:
                await runs.complete(
                    scope,
                    run.id,
                    run.generation,
                    [{"type": "text", "text": "fixture reply"}],
                    protocol=RunProtocol.HARNESS,
                    result_completeness="complete",
                )
            return await original(db, current_scope, run_id)

        monkeypatch.setattr(events, "_run", read_between_commit)
        async with aclosing(events.stream(scope, run.id, None)) as stream:
            kind, cursor, snapshot = await anext(stream)
            assert (kind, cursor, snapshot["cursor"]) == ("run.snapshot", None, 0)
            assert snapshot["data"]["status"] == "completed"
            assert (await anext(stream))[:2] == ("run.completed", 1)
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
        monkeypatch.setattr(harness_events, "HISTORY_AGE", timedelta(0))
        assert not (await events.inspection(scope, run.id))["history_available"]
        assert await events._page(scope, run.id, 0) == []
        async with sessions.begin() as db:
            await db.execute(
                text("UPDATE agent.users SET is_active = false WHERE id = :id"),
                {"id": scope.user_id},
            )
        with pytest.raises(ConversationNotFoundError):
            await events.inspection(scope, run.id)
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_harness_slow_preview_reader_does_not_block_terminal(
    event_sessions, tmp_path
):
    from contextlib import aclosing
    from types import SimpleNamespace

    from app.core.agent_run_state import RunProtocol
    from app.harness.services.agent_run_service import AgentRunService
    from app.harness.services.harness_events import HarnessEvents

    sessions, refs, conninfo = event_sessions
    events = HarnessEvents(sessions, conninfo)
    events.preview.directory = tmp_path / "private-preview"
    runs = AgentRunService(sessions, events)
    try:
        scope, run = await start_ledger_run(sessions, refs)
        execution = SimpleNamespace(
            run_id=run.id,
            execution_id=uuid4(),
            attempt=1,
            run_generation=run.generation,
        )
        events.preview.publish(execution, "第一批")
        async with aclosing(events.stream(scope, run.id, 0)) as stream:
            assert (await anext(stream))[2]["temporary_output"] == "available"
            kind, seq, batch = await anext(stream)
            assert (kind, seq, batch["text"]) == ("model.delta", None, "第一批")
            for number in range(20):
                events.preview.publish(execution, str(number))
            assert len(list(events.preview.directory.iterdir())) == 1
            events.preview.clear(run.id)
            await runs.complete(
                scope,
                run.id,
                run.generation,
                [{"type": "text", "text": "正式结果"}],
                protocol=RunProtocol.HARNESS,
                result_completeness="complete",
            )
            assert (await events.inspection(scope, run.id))[
                "temporary_output"
            ] == "unavailable"
            assert (await runs.query(scope, run_id=run.id)).content_blocks == [
                {"type": "text", "text": "正式结果"}
            ]
            frames = [item async for item in stream]
            assert [item[1] for item in frames if item[1] is not None] == [1]
            assert all(item[0] != "model.delta" for item in frames)
    finally:
        await sessions.kw["bind"].dispose()

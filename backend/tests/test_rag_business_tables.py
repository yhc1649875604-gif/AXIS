"""P5.R02 集成用例只使用原有测试工具自行创建的 PostgreSQL 16 临时集群。"""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import URL
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex, CreateTable
from test_agent_runs_migration import pg16 as pg16

from app.assets.models.asset import Asset
from app.auth.models.user import User
from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.rag.repositories.knowledge_base_repository import (
    get_document_version,
    get_knowledge_base,
)

SQL = Path(__file__).resolve().parents[1] / "sql"
MIGRATE = (SQL / "migrations/P5_R02__rag_business_tables.sql").read_text()
P4_RAG = (
    (SQL / "review/HARNESS_P4__database_candidate.sql")
    .read_text()
    .split("-- P4.05：", 1)[1]
    .split("\n", 1)[1]
    .rsplit("COMMIT;", 1)[0]
)
PRECHECK = (SQL / "verification/P5_R02__rag_business_tables_precheck.sql").read_text()
VERIFY = (SQL / "verification/P5_R02__rag_business_tables_verify.sql").read_text()
ROLLBACK = (SQL / "rollback/P5_R02__rag_business_tables_empty_only.sql").read_text()


@pytest.fixture
def target_db(pg16):
    name = f"rag_{uuid4().hex}"
    with pg16() as admin:
        admin.execute(f"CREATE DATABASE {name}")
    with pg16(name) as connection:
        yield connection


def create_parent_tables(connection):
    connection.execute("CREATE SCHEMA agent")
    for model in (User, Asset):
        table = model.__table__
        connection.execute(str(CreateTable(table).compile(dialect=dialect())))
        for index in table.indexes:
            connection.execute(str(CreateIndex(index).compile(dialect=dialect())))


def seed(connection):
    owner = connection.execute(
        "INSERT INTO agent.users(username,password_hash) VALUES ('rag_owner','hash') RETURNING id"
    ).fetchone()[0]
    asset = connection.execute(
        """
        INSERT INTO agent.assets
            (user_id,bucket,object_key,declared_mime_type,declared_size_bytes,upload_expires_at)
        VALUES (%s,'fixture','original','text/plain',5,now()) RETURNING id
        """,
        (owner,),
    ).fetchone()[0]
    return owner, asset


def column_info(connection, relation):
    return connection.execute(
        """
        SELECT a.attname, format_type(a.atttypid,a.atttypmod), NOT a.attnotnull,
               col_description(a.attrelid,a.attnum), pg_get_expr(d.adbin,d.adrelid)
        FROM pg_attribute AS a
        LEFT JOIN pg_attrdef AS d ON (d.adrelid,d.adnum)=(a.attrelid,a.attnum)
        WHERE a.attrelid=%s::regclass AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY a.attnum
        """,
        (relation,),
    ).fetchall()


def compare_model(connection, model, expected_types, expected_defaults, index_count):
    table = model.__table__
    actual = column_info(connection, table.fullname)
    assert len(actual) == len(table.columns)
    assert [column[1] for column in actual] == expected_types
    assert [column[4] for column in actual] == expected_defaults
    for column, (name, _, nullable, comment, _default) in zip(
        table.columns, actual, strict=True
    ):
        assert (column.name, column.nullable, column.comment) == (
            name,
            nullable,
            comment,
        )
        assert comment
    assert (
        connection.execute(
            "SELECT obj_description(%s::regclass,'pg_class')", (table.fullname,)
        ).fetchone()[0]
        == table.comment
    )
    assert (
        connection.execute(
            "SELECT count(*) FROM pg_index WHERE indrelid=%s::regclass AND indisvalid",
            (table.fullname,),
        ).fetchone()[0]
        == index_count
    )


def assert_rag_tables_absent(connection):
    assert connection.execute(
        "SELECT to_regclass('agent.knowledge_bases'), to_regclass('agent.knowledge_base_documents')"
    ).fetchone() == (None, None)


@pytest.mark.parametrize("messages_type", [None, "text", "jsonb"])
def test_frozen_ddl_and_empty_rollback_preserve_existing_baseline(
    target_db, messages_type
):
    connection = target_db
    create_parent_tables(connection)
    owner, asset = seed(connection)
    body = "历史文档\n  证据"
    if messages_type:
        connection.execute(
            f"CREATE TABLE agent.messages(id bigint PRIMARY KEY, content {messages_type})"
        )
        connection.execute(
            f"INSERT INTO agent.messages VALUES (7,%s::{messages_type})",
            (
                json.dumps(body, ensure_ascii=False)
                if messages_type == "jsonb"
                else body,
            ),
        )
    parents_before = [
        column_info(connection, f"agent.{name}") for name in ("users", "assets")
    ]
    connection.execute(PRECHECK)
    assert_rag_tables_absent(connection)
    connection.execute(MIGRATE)
    connection.execute(VERIFY)
    # 历史迁移按原 SQL 的原生描述验收，现行 ORM 在 P4 迁移后对比。
    assert len(column_info(connection, "agent.knowledge_bases")) == 9
    assert len(column_info(connection, "agent.knowledge_base_documents")) == 9
    for relation in ("agent.knowledge_bases", "agent.knowledge_base_documents"):
        assert all(row[3] for row in column_info(connection, relation))
    definitions = connection.execute("""
        SELECT indexname, indexdef FROM pg_indexes
        WHERE schemaname='agent' AND tablename IN ('knowledge_bases','knowledge_base_documents')
    """).fetchall()
    by_name = dict(definitions)
    assert "USING gin (shared_user_ids)" in by_name["idx_kb_shared_users"]
    assert "owner_user_id, created_at DESC" in by_name["idx_kb_owner_created"]
    assert "UNIQUE INDEX" in by_name["uk_kbd_kb_name"]
    assert "lower(btrim((name)::text))" in by_name["uk_kbd_kb_name"]
    assert "knowledge_base_id, created_at DESC" in by_name["idx_kbd_kb_created"]
    assert "(source_asset_id)" in by_name["idx_kbd_asset"]

    connection.execute(ROLLBACK)
    assert_rag_tables_absent(connection)
    assert parents_before == [
        column_info(connection, f"agent.{name}") for name in ("users", "assets")
    ]
    assert connection.execute("SELECT id FROM agent.users").fetchone() == (owner,)
    assert connection.execute("SELECT id FROM agent.assets").fetchone() == (asset,)
    if messages_type == "text":
        assert connection.execute("SELECT content FROM agent.messages").fetchone() == (
            body,
        )
    elif messages_type == "jsonb":
        assert connection.execute("SELECT content FROM agent.messages").fetchone() == (
            "历史文档\n  证据",
        )
    connection.execute(MIGRATE)


def test_database_enforces_restrict_status_and_normalized_names(target_db):
    from psycopg import errors

    connection = target_db
    create_parent_tables(connection)
    owner, asset = seed(connection)
    connection.execute(MIGRATE)

    def new_kb():
        return connection.execute(
            "INSERT INTO agent.knowledge_bases(name,owner_user_id) VALUES('同名库',%s) RETURNING id",
            (owner,),
        ).fetchone()[0]

    kb, other_kb = new_kb(), new_kb()
    assert kb != other_kb
    assert connection.execute(
        "SELECT description,shared_user_ids,status,deleted_at FROM agent.knowledge_bases WHERE id=%s",
        (kb,),
    ).fetchone() == (None, [], "active", None)

    for array in (
        "NULL",
        "ARRAY[NULL]::bigint[]",
        f"ARRAY[{owner}]::bigint[]",
        "ARRAY[[2,3]]::bigint[]",
    ):
        with pytest.raises((errors.CheckViolation, errors.NotNullViolation)):
            connection.execute(
                f"UPDATE agent.knowledge_bases SET shared_user_ids={array} WHERE id=%s",
                (kb,),
            )
    for assignment in (
        "name=E' \\t'",
        "updated_at=created_at-interval '1 day'",
        "deleted_at=now()",
        "status='unknown'",
        "status='disabled',deleted_at=created_at-interval '1 day'",
    ):
        with pytest.raises(errors.CheckViolation):
            connection.execute(
                f"UPDATE agent.knowledge_bases SET {assignment} WHERE id=%s", (kb,)
            )
    with pytest.raises(errors.ForeignKeyViolation):
        connection.execute("DELETE FROM agent.users WHERE id=%s", (owner,))

    def new_doc(knowledge_base, name):
        return connection.execute(
            """
            INSERT INTO agent.knowledge_base_documents(knowledge_base_id,source_asset_id,name)
            VALUES (%s,%s,%s) RETURNING document_id,document_version_id,status,progress
            """,
            (knowledge_base, asset, name),
        ).fetchone()

    document, version, state, progress = new_doc(kb, " Policy ")
    assert (state, progress) == ("pending", 0)
    with pytest.raises(errors.UniqueViolation):
        new_doc(kb, "policy")
    second, second_version, *_ = new_doc(other_kb, "policy")
    assert (second, second_version) != (document, version)
    with pytest.raises(errors.CheckViolation):
        new_doc(other_kb, "  \t")
    with pytest.raises(errors.UniqueViolation):
        connection.execute(
            "UPDATE agent.knowledge_base_documents SET document_version_id=%s WHERE document_id=%s",
            (version, second),
        )
    for assignment in (
        "status='ready'",
        "progress=100",
        "progress=-1",
        "status='parsed'",
    ):
        with pytest.raises(errors.CheckViolation):
            connection.execute(
                f"UPDATE agent.knowledge_base_documents SET {assignment} WHERE document_id=%s",
                (document,),
            )
    connection.execute(
        "UPDATE agent.knowledge_base_documents SET status='ready',progress=100 WHERE document_id=%s",
        (document,),
    )
    with pytest.raises(errors.CheckViolation):
        connection.execute(
            "UPDATE agent.knowledge_base_documents SET status='deleting' WHERE document_id=%s",
            (document,),
        )
    connection.execute(
        "UPDATE agent.knowledge_base_documents SET status='deleting',progress=0 WHERE document_id=%s",
        (document,),
    )
    for table, identity in (("knowledge_bases", kb), ("assets", asset)):
        with pytest.raises(errors.ForeignKeyViolation):
            connection.execute(f"DELETE FROM agent.{table} WHERE id=%s", (identity,))
    with pytest.raises(errors.RaiseException, match="包含业务数据"):
        connection.execute(ROLLBACK)
    connection.execute("ROLLBACK")
    assert connection.execute(
        "SELECT count(*) FROM agent.knowledge_bases"
    ).fetchone() == (2,)
    assert connection.execute(
        "SELECT count(*) FROM agent.knowledge_base_documents"
    ).fetchone() == (2,)


def test_ddl_rejects_wrong_parent_and_is_atomic(target_db):
    from psycopg import errors

    connection = target_db
    connection.execute("CREATE SCHEMA agent")
    connection.execute("CREATE TABLE agent.users(id integer PRIMARY KEY)")
    connection.execute("CREATE TABLE agent.assets(id uuid PRIMARY KEY)")
    with pytest.raises(errors.RaiseException, match="父|主键"):
        connection.execute(MIGRATE)
    connection.execute("ROLLBACK")
    assert_rag_tables_absent(connection)
    connection.execute("ALTER TABLE agent.users ALTER COLUMN id TYPE bigint")
    connection.execute(
        "CREATE VIEW agent.knowledge_base_documents AS SELECT 1 AS preserved"
    )
    with pytest.raises(errors.DuplicateTable):
        connection.execute(MIGRATE)
    connection.execute("ROLLBACK")
    assert connection.execute(
        "SELECT to_regclass('agent.knowledge_bases')"
    ).fetchone() == (None,)
    assert connection.execute(
        "SELECT preserved FROM agent.knowledge_base_documents"
    ).fetchone() == (1,)


def test_p4_rag_schema_matches_current_models(target_db):
    connection = target_db
    create_parent_tables(connection)
    connection.execute(MIGRATE)
    connection.execute(P4_RAG)
    compare_model(
        connection,
        KnowledgeBase,
        [
            "uuid",
            "character varying(100)",
            "text",
            "bigint",
            "character varying(20)",
            "timestamp with time zone",
            "timestamp with time zone",
            "timestamp with time zone",
        ],
        [
            "gen_random_uuid()",
            None,
            None,
            None,
            "'active'::character varying",
            "now()",
            "now()",
            None,
        ],
        2,
    )
    compare_model(
        connection,
        KnowledgeBaseDocument,
        [
            "uuid",
            "uuid",
            "uuid",
            "character varying(255)",
            "uuid",
            "character varying(20)",
            "smallint",
            "timestamp with time zone",
            "timestamp with time zone",
        ],
        [
            "gen_random_uuid()",
            "gen_random_uuid()",
            None,
            None,
            None,
            "'pending'::character varying",
            "0",
            "now()",
            "now()",
        ],
        5,
    )


@pytest.mark.asyncio
async def test_repository_reads_orm_defaults_and_trusted_version(target_db):
    create_parent_tables(target_db)
    owner, asset = seed(target_db)
    target_db.execute(MIGRATE)
    target_db.execute(P4_RAG)
    info = target_db.info
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=info.user,
            database=info.dbname,
            query={"host": info.host},
        )
    )
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as session:
            kb = KnowledgeBase(name="repo fixture", owner_user_id=owner)
            session.add(kb)
            await session.flush()
            doc = KnowledgeBaseDocument(
                name="文档",
                knowledge_base_id=kb.id,
                source_asset_id=asset,
            )
            session.add(doc)
            await session.flush()
            ids = kb.id, doc.document_id, doc.document_version_id
        async with sessions() as session:
            kb = await get_knowledge_base(session, ids[0])
            doc = await get_document_version(session, *ids)
            assert kb.description is None and kb.status == "active"
            assert (
                doc.source_asset_id == asset
                and doc.status == "pending"
                and doc.progress == 0
            )
            assert await get_document_version(session, uuid4(), ids[1], ids[2]) is None
            assert await get_document_version(session, ids[0], ids[1], uuid4()) is None
    finally:
        await engine.dispose()

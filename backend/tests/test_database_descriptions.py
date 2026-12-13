from pathlib import Path

from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.schema import SetColumnComment, SetTableComment

from app.harness.models.agent_run import AgentRun
from app.assets.models.asset import Asset
from app.conversation.models.chat_memory import SharedChatMemory
from app.conversation.models.conversation import Conversation
from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.models.knowledge_base_document import KnowledgeBaseDocument
from app.conversation.models.message import Message
from app.auth.models.user import User


def test_postgres_business_models_emit_native_chinese_comments():
    for model in (
        AgentRun,
        Asset,
        SharedChatMemory,
        Conversation,
        KnowledgeBase,
        KnowledgeBaseDocument,
        Message,
        User,
    ):
        table = model.__table__
        assert any("一" <= c <= "鿿" for c in table.comment or ""), table.fullname
        assert str(SetTableComment(table).compile(dialect=dialect())).startswith(
            "COMMENT ON TABLE "
        )
        for column in table.columns:
            assert any("一" <= c <= "鿿" for c in column.comment or ""), column.name
            assert str(SetColumnComment(column).compile(dialect=dialect())).startswith(
                "COMMENT ON COLUMN "
            )


def test_checkpoint_initializer_includes_native_table_and_column_comments():
    sql = (
        Path(__file__).resolve().parents[1]
        / "sql/migrations/P2_09__langgraph_checkpointer_3_2_0.sql"
    ).read_text()
    tables = {
        "checkpoint_migrations": "v",
        "checkpoints": "thread_id checkpoint_ns checkpoint_id parent_checkpoint_id type checkpoint metadata",
        "checkpoint_blobs": "thread_id checkpoint_ns channel version type blob",
        "checkpoint_writes": "thread_id checkpoint_ns checkpoint_id task_id idx channel type blob task_path",
    }
    for table, columns in tables.items():
        assert f"COMMENT ON TABLE agent_checkpoint.{table} IS '" in sql
        for field in columns.split():
            assert f"COMMENT ON COLUMN agent_checkpoint.{table}.{field} IS '" in sql

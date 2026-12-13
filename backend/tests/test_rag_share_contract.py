from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.rag.services.knowledge_base_service import to_response


def test_owner_bigint_contract_and_removed_share_field():
    kb = SimpleNamespace(
        id=uuid4(),
        name="样本",
        description=None,
        owner_user_id=9223372036854775807,
        status="active",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    response = to_response(kb, kb.owner_user_id).model_dump()
    assert response["owner_user_id"] == "9223372036854775807"
    assert response["is_owner"] is True
    assert "shared_user_ids" not in response


@pytest.mark.asyncio
async def test_original_query_adds_ready_and_exact_version_only_for_citations():
    from sqlalchemy.dialects.postgresql import dialect

    from app.rag.repositories.knowledge_base_repository import (
        get_original_asset_scope,
    )

    class Database:
        async def execute(self, statement):
            self.statement = statement
            return SimpleNamespace(one_or_none=lambda: None)

    actor, kb, document, version = 1, uuid4(), uuid4(), uuid4()
    db = Database()
    await get_original_asset_scope(db, actor, kb, document)
    ordinary = str(
        db.statement.compile(dialect=dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "knowledge_base_documents.status != 'deleting'" in ordinary
    assert str(version) not in ordinary
    await get_original_asset_scope(db, actor, kb, document, version)
    management = str(
        db.statement.compile(dialect=dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "knowledge_bases.status = 'active'" not in management
    await get_original_asset_scope(
        db, actor, kb, document, version, require_active=True
    )
    strict = str(
        db.statement.compile(dialect=dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "knowledge_base_documents.status = 'ready'" in strict
    assert str(version) in strict
    assert "knowledge_bases.status = 'active'" in strict

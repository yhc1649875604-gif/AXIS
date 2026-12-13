import asyncio
import hashlib
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_rag_business_tables import MIGRATE, P4_RAG, create_parent_tables
from test_rag_business_tables import pg16 as pg16
from test_rag_business_tables import target_db as target_db

from app.assets.services.asset_verification_service import AssetVerificationService
from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import get_session
from app.rag.routers.knowledge_base_controller import router
from app.rag.schemas.knowledge_base import KnowledgeBaseStatusUpdate
from app.rag.services.knowledge_base_service import update_status

PAYLOAD = b"%PDF-1.7\nsynthetic shared file"
FILE_SHA = hashlib.sha256(PAYLOAD).digest()


class Reader:
    """替代 OSS 网络，继续执行真实 Asset 快照和 SHA 校验。"""

    bucket = "fixture"

    def __init__(self):
        self.after_download = None
        self.last_target = None
        self.calls = 0

    async def download(self, key, expected, target):
        assert key.startswith("assets/")
        assert expected.etag == '"f00d"' and expected.size == len(PAYLOAD)
        self.calls += 1
        self.last_target = target
        target.write_bytes(PAYLOAD)
        if self.after_download is not None:
            await self.after_download()
        return FILE_SHA


@pytest.fixture
def setup(target_db, monkeypatch):
    create_parent_tables(target_db)
    target_db.execute(MIGRATE)
    target_db.execute(P4_RAG)
    users = [
        target_db.execute(
            "INSERT INTO agent.users(username,password_hash,is_active) VALUES (%s,'x',%s) RETURNING id",
            (f"rag_{slot}", slot != "disabled"),
        ).fetchone()[0]
        for slot in ("owner", "member", "outsider", "disabled")
    ]
    info = target_db.info
    url = URL.create(
        "postgresql+asyncpg",
        username=info.user,
        database=info.dbname,
        query={"host": info.host},
    )
    monkeypatch.setattr(
        "app.rag.routers.knowledge_base_controller.development_target",
        lambda _: True,
    )
    return target_db, users, url


async def open_api(url):
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    reader = Reader()
    app = FastAPI()
    app.include_router(router)
    app.state.verified_assets = AssetVerificationService(
        session_factory=sessions, lock_engine=engine, reader=reader
    )

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_session] = session
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    return engine, client, reader, sessions


def auth(user):
    return {"Authorization": "Bearer " + create_access_token(user)}


async def create_kb(client, owner, name="   运营资料   ", description="备注"):
    response = await client.post(
        "/knowledge-bases",
        headers=auth(owner),
        json={"name": name, "description": description},
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.asyncio
async def test_only_owners_manage_and_disabled_library_remains_manageable(setup):
    conn, (owner, member, outsider, disabled), url = setup
    engine, client, _, _ = await open_api(url)
    try:
        async with client:
            assert (await client.get("/knowledge-bases")).status_code == 401
            kb = await create_kb(client, owner)
            other = await create_kb(client, owner)
            assert kb["name"] == "运营资料" and kb["id"] != other["id"]
            path = f"/knowledge-bases/{kb['id']}"
            changed = await client.patch(
                path, headers=auth(owner), json={"name": "更名"}
            )
            assert changed.json()["description"] == "备注"
            cleared = await client.patch(
                path, headers=auth(owner), json={"description": None}
            )
            assert cleared.json()["description"] is None
            assert (
                await client.patch(path, headers=auth(owner), json={"name": None})
            ).status_code == 422
            assert (
                await client.patch(path, headers=auth(owner), json={"name": " \t"})
            ).status_code == 422
            assert (
                await client.patch(
                    path, headers=auth(owner), json={"description": "多" * 501}
                )
            ).status_code == 422

            assert (
                await client.get(path + "/shares", headers=auth(owner))
            ).status_code == 404
            assert (await client.get(path, headers=auth(member))).status_code == 404
            assert (
                await client.get("/knowledge-bases", headers=auth(member))
            ).json() == []
            assert (
                await client.get("/knowledge-bases?page_size=1", headers=auth(owner))
            ).status_code == 200

            unknown = await client.get(
                f"/knowledge-bases/{uuid4()}", headers=auth(outsider)
            )
            assert unknown.status_code == 404
            for method, subpath, body in (
                ("GET", "", None),
                ("PATCH", "", {"name": "尝试写"}),
                ("DELETE", "", None),
            ):
                attempt = await client.request(
                    method,
                    path + subpath,
                    json=body,
                    headers=auth(outsider),
                )
                assert (attempt.status_code, attempt.json()) == (404, unknown.json())
                if method != "GET":
                    attempt = await client.request(
                        method,
                        path + subpath,
                        json=body,
                        headers=auth(member),
                    )
                    assert (attempt.status_code, attempt.json()) == (
                        404,
                        unknown.json(),
                    )
            conn.execute(
                "UPDATE agent.users SET is_active=false WHERE id=%s", (member,)
            )
            assert (await client.get(path, headers=auth(member))).status_code == 401
            conn.execute("UPDATE agent.users SET is_active=true WHERE id=%s", (member,))
            assert (
                await client.patch(
                    path + "/status", headers=auth(owner), json={"status": "disabled"}
                )
            ).status_code == 200
            assert (await client.get(path, headers=auth(member))).status_code == 404
            assert (await client.get(path, headers=auth(owner))).json()[
                "status"
            ] == "disabled"
            assert [
                row["id"]
                for row in (
                    await client.get(
                        "/knowledge-bases?status=disabled", headers=auth(owner)
                    )
                ).json()
            ] == [kb["id"]]
            assert (
                await client.patch(
                    path + "/status", headers=auth(owner), json={"status": "active"}
                )
            ).status_code == 200
            assert (await client.delete(path, headers=auth(owner))).status_code == 204
            assert (await client.get(path, headers=auth(member))).status_code == 404
            assert conn.execute(
                "SELECT status,deleted_at IS NOT NULL FROM agent.knowledge_bases WHERE id=%s",
                (kb["id"],),
            ).fetchone() == ("disabled", True)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_owner_original_rereads_acl_after_oss_and_preserves_other_library(setup):
    conn, (owner, member, outsider, _), url = setup
    engine, client, reader, sessions = await open_api(url)
    try:
        async with client:
            a, b = await create_kb(client, owner), await create_kb(client, owner)
            asset = conn.execute(
                """
                INSERT INTO agent.assets(
                    user_id,bucket,object_key,declared_mime_type,declared_size_bytes,
                    mime_type,size_bytes,upload_expires_at,status,oss_etag,verified_sha256
                )
                VALUES (%s,'fixture',%s,'application/pdf',%s,'application/pdf',%s,now(),'ready','"f00d"',%s)
                RETURNING id
            """,
                (
                    owner,
                    f"assets/{owner}/original.pdf",
                    len(PAYLOAD),
                    len(PAYLOAD),
                    FILE_SHA,
                ),
            ).fetchone()[0]
            docs = []
            for kb in (a, b):
                doc = conn.execute(
                    """
                    INSERT INTO agent.knowledge_base_documents(knowledge_base_id,source_asset_id,name,status,progress)
                    VALUES (%s,%s,'original','ready',100) RETURNING document_id,document_version_id
                """,
                    (kb["id"], asset),
                ).fetchone()
                docs.append(doc)
            assert docs[0][0] != docs[1][0] and docs[0][1] != docs[1][1]
            path_a = f"/knowledge-bases/{a['id']}/documents/{docs[0][0]}/original"
            path_b = f"/knowledge-bases/{b['id']}/documents/{docs[1][0]}/original"
            wrong = f"/knowledge-bases/{b['id']}/documents/{docs[0][0]}/original"
            assert (await client.get(wrong, headers=auth(member))).status_code == 404
            assert (await client.get(path_a, headers=auth(outsider))).status_code == 404
            assert reader.calls == 0
            assert (await client.get(path_a, headers=auth(member))).status_code == 404
            result = await client.get(path_a, headers=auth(owner))
            assert result.status_code == 200 and result.content == PAYLOAD
            assert result.headers["cache-control"] == "no-store"
            assert "attachment" in result.headers["content-disposition"]
            assert not reader.last_target.exists()

            async def revoke():
                async with sessions.begin() as db:
                    await db.execute(
                        text(
                            "UPDATE agent.knowledge_bases SET deleted_at=clock_timestamp(),status='disabled' WHERE id=:kb"
                        ),
                        {"kb": a["id"]},
                    )

            reader.after_download = revoke
            blocked = await client.get(path_a, headers=auth(owner))
            assert blocked.status_code == 404 and PAYLOAD not in blocked.content
            assert not reader.last_target.exists()
            reader.after_download = None
            assert (await client.get(path_a, headers=auth(owner))).status_code == 404
            assert (await client.get(path_b, headers=auth(owner))).content == PAYLOAD
            assert conn.execute(
                "SELECT count(*) FROM agent.assets WHERE id=%s", (asset,)
            ).fetchone() == (1,)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_status_updates_hold_the_same_knowledge_base_lock(setup):
    conn, (owner, member, outsider, _), url = setup
    engine, client, _, sessions = await open_api(url)
    try:
        async with client:
            from uuid import UUID

            kb_id = UUID((await create_kb(client, owner))["id"])
            async with sessions.begin() as first:
                await first.execute(
                    text(
                        "UPDATE agent.knowledge_bases SET status='disabled' WHERE id=:kb"
                    ),
                    {"kb": kb_id},
                )

                async def second():
                    async with sessions() as db:
                        return await update_status(
                            db, owner, kb_id, KnowledgeBaseStatusUpdate(status="active")
                        )

                pending = asyncio.create_task(second())
                async with asyncio.timeout(4):
                    while not conn.execute("""
                        SELECT EXISTS (SELECT 1 FROM pg_stat_activity
                            WHERE datname=current_database() AND wait_event_type='Lock'
                              AND query LIKE '%knowledge_bases%FOR UPDATE%')
                    """).fetchone()[0]:
                        await asyncio.sleep(0.01)
                    assert not pending.done()
            assert (await pending).status == "active"
            assert conn.execute(
                "SELECT status FROM agent.knowledge_bases WHERE id=%s", (kb_id,)
            ).fetchone() == ("active",)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_management_routes_reject_disabled_rag_before_authentication(
    monkeypatch,
):
    monkeypatch.setattr(
        settings, "rag", settings.rag.model_copy(update={"mode": "disabled"})
    )
    monkeypatch.setattr(settings, "db_host", "127.0.0.1")
    monkeypatch.setattr(settings, "db_name", "agent_dev")
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.get("/knowledge-bases")
        assert result.status_code == 503

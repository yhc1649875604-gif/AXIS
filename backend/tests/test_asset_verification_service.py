import asyncio
import hashlib
import os
import subprocess
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from PIL import Image
from sqlalchemy import URL, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema

from app.assets.routers import asset_controller
from app.assets.clients.asset_oss_reader import AssetObjectChanged, ObjectSnapshot
from app.core.asset_errors import AssetNotFoundError, AssetStateConflictError
from app.assets.models.asset import Asset
from app.auth.models.user import User
from app.assets.repositories.asset_repository import (
    asset_verification_lock,
    get_asset_by_id,
)
from app.assets.services import asset_verification_service as verification
from app.assets.services.asset_service import AssetService
from app.assets.services.asset_validator import AssetValidatorUnavailable
from app.assets.workers.asset_verification import run_worker

ETAG = '"fixture"'
NOW = datetime.now(UTC)


@pytest.mark.asyncio
async def test_lock_cleanup_failure_invalidates_connection():
    connection = SimpleNamespace(
        execution_options=AsyncMock(),
        scalar=AsyncMock(side_effect=[True, OSError("unlock failed")]),
        invalidate=AsyncMock(),
    )

    @asynccontextmanager
    async def connect():
        yield connection

    with pytest.raises(OSError):
        async with asset_verification_lock(
            SimpleNamespace(connect=connect), uuid4()
        ) as acquired:
            assert acquired
    connection.execution_options.assert_awaited_once_with(isolation_level="AUTOCOMMIT")
    connection.invalidate.assert_awaited_once()


@pytest.fixture(scope="module")
def disposable_postgres():
    pg_bin = os.getenv("ASSET_TEST_PG_BIN")
    if not pg_bin:
        pytest.skip(
            "设定 ASSET_TEST_PG_BIN 为 PostgreSQL 16 的 bin 目录可启用数据库集成测试"
        )
    pg_bin = Path(pg_bin).resolve()
    # 每次新建集群，使用私有 Unix socket，测试不接受现有数据库连接地址。
    with TemporaryDirectory(prefix="asset-pg-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        cluster = root / "data"
        subprocess.run(
            [
                pg_bin / "initdb",
                "-D",
                cluster,
                "-U",
                "asset_test",
                "-A",
                "trust",
                "--no-locale",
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
        try:
            yield URL.create(
                "postgresql+asyncpg",
                username="asset_test",
                database="postgres",
                query={"host": str(root)},
            )
        finally:
            subprocess.run(
                [*ctl, "-m", "immediate", "-w", "stop"], check=True, timeout=15
            )


class FakeReader:
    bucket = "test-bucket"

    def __init__(self, data):
        self.data = data
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.block = False
        self.error = None
        self.reads = 0
        self.heads = 0

    async def inspect(self, key, version):
        self.heads += 1
        return ObjectSnapshot(ETAG, len(self.data), "image/png", version)

    async def download(self, key, expected, target):
        self.reads += 1
        self.started.set()
        if self.block:
            await self.release.wait()
        if self.error:
            raise self.error
        assert expected.etag == ETAG
        target.write_bytes(self.data)
        return hashlib.sha256(self.data).digest()


@pytest_asyncio.fixture
async def case(disposable_postgres, tmp_path):
    admin = create_async_engine(disposable_postgres, isolation_level="AUTOCOMMIT")
    database = f"asset_test_{uuid4().hex}"
    async with admin.connect() as conn:
        await conn.exec_driver_sql(f"CREATE DATABASE {database}")
    await admin.dispose()
    engine = create_async_engine(disposable_postgres.set(database=database))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(CreateSchema("agent"))
        await conn.run_sync(User.__table__.create)
        await conn.run_sync(Asset.__table__.create)
    async with sessions.begin() as db:
        db.add(User(id=7, username="asset_test", password_hash="fixture"))
    png = tmp_path / "fixture.png"
    Image.new("RGB", (32, 32)).save(png)
    reader = FakeReader(png.read_bytes())

    async def create(status="verifying", etag=ETAG, due=NOW, attempts=0):
        asset_id = uuid4()
        async with sessions.begin() as db:
            db.add(
                Asset(
                    id=asset_id,
                    user_id=7,
                    bucket=reader.bucket,
                    object_key=f"assets/7/{asset_id.hex}.png",
                    status=status,
                    declared_mime_type="image/png",
                    declared_size_bytes=len(reader.data),
                    mime_type="image/png" if status != "pending" else None,
                    size_bytes=len(reader.data) if status != "pending" else None,
                    oss_etag=etag,
                    verification_due_at=due,
                    verification_attempts=attempts,
                    upload_expires_at=NOW,
                )
            )
        return asset_id

    async def read(asset_id):
        async with sessions() as db:
            return await get_asset_by_id(db, asset_id=asset_id, user_id=7)

    async def change(asset_id, **values):
        async with sessions.begin() as db:
            await db.execute(update(Asset).where(Asset.id == asset_id).values(**values))

    def service(timeout=10):
        return verification.AssetVerificationService(
            session_factory=sessions,
            lock_engine=engine,
            reader=reader,
            timeout=timeout,
        )

    yield SimpleNamespace(
        create=create,
        read=read,
        change=change,
        service=service,
        reader=reader,
        sessions=sessions,
    )
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, status, reason",
    [
        (None, "ready", None),
        ("fake", "rejected", "invalid_content"),
        ("changed", "rejected", "object_changed"),
    ],
)
async def test_terminal_state_and_idempotence(case, failure, status, reason):
    asset_id = await case.create()
    if failure == "fake":
        case.reader.data = b"x" * len(case.reader.data)
    if failure == "changed":
        case.reader.error = AssetObjectChanged()
    for _ in range(2):
        assert await case.service().verify(user_id=7, asset_id=asset_id) == status
    row = await case.read(asset_id)
    assert (row.status, row.verification_error, row.oss_etag) == (status, reason, ETAG)
    assert row.verification_due_at is None
    assert row.object_version_id is None
    assert row.verified_sha256 == (
        hashlib.sha256(case.reader.data).digest() if status == "ready" else None
    )
    assert case.reader.reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "storage", "parser"])
async def test_failed_validation_is_terminal_and_user_can_reupload(
    case, monkeypatch, failure
):
    asset_id = await case.create()
    if failure == "timeout":
        case.reader.block = True
    if failure == "storage":
        case.reader.error = OSError("upstream temporary error")
    with monkeypatch.context() as m:
        if failure == "parser":
            m.setattr(
                verification,
                "validate_local_file",
                AsyncMock(side_effect=AssetValidatorUnavailable),
            )
        assert (
            await case.service(timeout=0.1 if failure == "timeout" else 10).verify(
                user_id=7, asset_id=asset_id
            )
            == "rejected"
        )
    row = await case.read(asset_id)
    assert row.status == "rejected" and row.verification_attempts == 1
    assert (
        row.verification_due_at is None
        and row.verification_error == "verification_failed"
    )
    before = case.reader.reads
    assert await case.service().verify(user_id=7, asset_id=asset_id) == "rejected"
    assert case.reader.reads == before
    case.reader.block = False
    case.reader.error = None
    replacement = await case.create()
    assert await case.service().verify(user_id=7, asset_id=replacement) == "ready"


@pytest.mark.asyncio
async def test_restart_closes_interrupted_validation_without_reading_again(case):
    selected = await case.create()
    legacy = await case.create(etag=None, due=None)
    case.reader.block = True
    first = asyncio.create_task(case.service().verify(user_id=7, asset_id=selected))
    await asyncio.wait_for(case.reader.started.wait(), 5)
    with pytest.raises(verification.AssetVerificationBusy):
        await case.service().verify(user_id=7, asset_id=selected)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    row = await case.read(selected)
    assert row.verification_attempts == 1
    assert row.verification_due_at > datetime.now(UTC)
    case.reader.block = False
    before = case.reader.reads
    await case.change(selected, verification_due_at=NOW)
    assert await case.service().verify(user_id=7, asset_id=selected) == "rejected"
    assert (await case.read(selected)).verification_error == "verification_interrupted"
    assert case.reader.reads == before
    assert (await case.read(legacy)).oss_etag is None


@pytest.mark.asyncio
async def test_owner_and_verified_sha256_are_checked_before_exposing_bytes(case):
    asset_id = await case.create()
    with pytest.raises(AssetNotFoundError):
        await case.service().verify(user_id=8, asset_id=asset_id)
    with pytest.raises(AssetNotFoundError):
        async with case.service().open_verified(user_id=7, asset_id=asset_id):
            pytest.fail("verifying asset escaped")
    assert case.reader.reads == 0
    assert await case.service().verify(user_id=7, asset_id=asset_id) == "ready"
    with pytest.raises(AssetNotFoundError):
        async with case.service().open_verified(user_id=8, asset_id=asset_id):
            pytest.fail("another user received the file")
    async with case.service().open_verified(user_id=7, asset_id=asset_id) as path:
        assert path.read_bytes() == case.reader.data
    assert not path.exists()
    case.reader.data = b"x" * len(case.reader.data)
    with pytest.raises(verification.AssetVerificationUnavailable):
        async with case.service().open_verified(user_id=7, asset_id=asset_id):
            pytest.fail("same ETag with changed bytes escaped")


@pytest.mark.asyncio
async def test_atomic_result_rolls_back_on_transaction_error(case, monkeypatch):
    asset_id = await case.create()
    original = verification.finish_verifying_asset

    async def fail_after_update(db, **kwargs):
        assert await original(db, **kwargs)
        raise RuntimeError("database transaction interrupted")

    with monkeypatch.context() as m:
        m.setattr(verification, "finish_verifying_asset", fail_after_update)
        with pytest.raises(RuntimeError):
            await case.service().verify(user_id=7, asset_id=asset_id)
    row = await case.read(asset_id)
    assert row.status == "verifying"
    assert row.verified_sha256 is None
    assert row.verification_due_at is not None


@pytest.mark.asyncio
async def test_state_change_conflicts_with_old_worker(case):
    asset_id = await case.create()
    case.reader.block = True
    task = asyncio.create_task(case.service().verify(user_id=7, asset_id=asset_id))
    await asyncio.wait_for(case.reader.started.wait(), 5)
    await case.change(asset_id, oss_etag='"replacement"')
    case.reader.release.set()
    with pytest.raises(AssetStateConflictError):
        await task
    assert (await case.read(asset_id)).status == "verifying"


@pytest.mark.asyncio
async def test_complete_enqueues_and_http_reports_worker_result(case, monkeypatch):
    asset_id = await case.create(status="pending", etag=None, due=None)
    meta = SimpleNamespace(
        object_type="Normal",
        storage_class="Standard",
        server_side_encryption=None,
        content_encoding=None,
        etag=ETAG,
        content_length=len(case.reader.data),
        content_type="image/png",
        version_id=None,
    )
    service = AssetService(
        session_factory=case.sessions,
        sts_service=None,
        oss_client=SimpleNamespace(head_object=AsyncMock(return_value=meta)),
    )
    app = FastAPI()
    app.include_router(asset_controller.router)
    app.dependency_overrides[asset_controller.get_current_user] = lambda: (
        SimpleNamespace(id=7)
    )
    app.dependency_overrides[asset_controller.get_asset_service] = lambda: service
    monkeypatch.setattr(asset_controller, "Async_session", case.sessions)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        route = f"/api/assets/{asset_id}"
        response = await client.post(f"{route}/complete")
        assert response.status_code == 202
        assert response.json()["status"] == "verifying"
        assert (await client.get(route)).json()["verification_pending"] is True
        assert case.reader.reads == 0
        assert await case.service().verify(user_id=7, asset_id=asset_id) == "ready"
        assert (await client.get(route)).json()["status"] == "ready"
        assert (await client.post(f"{route}/complete")).json()["status"] == "ready"
        app.dependency_overrides[asset_controller.get_current_user] = lambda: (
            SimpleNamespace(id=8)
        )
        assert (await client.get(route)).status_code == 404


@pytest.mark.asyncio
async def test_worker_drains_current_job_and_stops_claiming(case, caplog):
    asset_ids = [await case.create(), await case.create()]
    case.reader.block = True
    stop = asyncio.Event()
    with caplog.at_level("INFO", logger="app.assets.workers.asset_verification"):
        task = asyncio.create_task(
            run_worker(
                case.sessions, case.service(), case.reader.bucket, stop_event=stop
            )
        )
        try:
            await asyncio.wait_for(case.reader.started.wait(), 5)
        finally:
            stop.set()
            case.reader.release.set()
        await asyncio.wait_for(task, 10)
    assert "asset_verification_worker_heartbeat" in caplog.text
    assert case.reader.reads == 1
    assert sorted([(await case.read(asset_id)).status for asset_id in asset_ids]) == [
        "ready",
        "verifying",
    ]


@pytest.mark.asyncio
async def test_migration_preserves_legacy_rows_and_guards_ready(
    disposable_postgres, case
):
    from sqlalchemy.exc import IntegrityError

    engine = create_async_engine(disposable_postgres)
    try:
        async with engine.connect() as conn:
            driver = (await conn.get_raw_connection()).driver_connection
            await driver.execute("""
                CREATE SCHEMA agent;
                CREATE TABLE agent.assets (id int PRIMARY KEY, bucket text NOT NULL, status varchar(20) NOT NULL);
                INSERT INTO agent.assets VALUES (1, 'test-bucket', 'pending'), (2, 'test-bucket', 'verifying');
            """)
            await driver.execute(
                (
                    Path(__file__).resolve().parents[1]
                    / "sql/migrations/ASSET_02__verification_identity.sql"
                ).read_text()
            )
            rows = await driver.fetch(
                "SELECT status, oss_etag, verification_due_at FROM agent.assets ORDER BY id"
            )
            assert [tuple(row) for row in rows] == [
                ("pending", None, None),
                ("verifying", None, None),
            ]
            structure_queries = (
                """
                SELECT attname, format_type(atttypid, atttypmod), attnotnull,
                       pg_get_expr(adbin, adrelid), col_description(attrelid, attnum)
                FROM pg_attribute LEFT JOIN pg_attrdef ON (attrelid, attnum) = (adrelid, adnum)
                WHERE attrelid='agent.assets'::regclass
                AND attname IN ('oss_etag', 'verified_sha256', 'verification_due_at',
                    'verification_attempts', 'verification_error')
                ORDER BY attname
                """,
                """
                SELECT conname, convalidated, pg_get_constraintdef(oid) FROM pg_constraint
                WHERE conrelid='agent.assets'::regclass
                AND conname IN ('ck_assets_oss_etag', 'ck_assets_verified_sha256',
                    'ck_assets_ready_identity', 'ck_assets_verification_attempts')
                ORDER BY conname
                """,
                """
                SELECT indexdef FROM pg_indexes
                WHERE schemaname='agent' AND indexname='idx_assets_verification_due'
                """,
            )
            async with case.sessions() as db:
                orm_conn = await db.connection()
                for query, count in zip(structure_queries, (5, 4, 1), strict=True):
                    migrated = [tuple(row) for row in await driver.fetch(query)]
                    orm = [
                        tuple(row)
                        for row in (await orm_conn.exec_driver_sql(query)).all()
                    ]
                    assert len(migrated) == count
                    assert migrated == orm
            with pytest.raises(IntegrityError):
                await conn.exec_driver_sql(
                    "UPDATE agent.assets SET status='ready' WHERE id=2"
                )
    finally:
        await engine.dispose()

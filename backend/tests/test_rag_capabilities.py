from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.rag.routers import rag_capability_controller as api
from app.db.session import get_session
from app.auth.dependencies.current_user import get_current_user


def client(monkeypatch, *, enabled, scope=None, authenticated=True):
    @asynccontextmanager
    async def begin():
        yield

    async def execute(query):
        assert "deleted_at IS NULL" in str(query)
        return SimpleNamespace(one_or_none=lambda: scope)

    def unauthenticated():
        from fastapi import HTTPException

        raise HTTPException(401, "未登录")

    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_session] = lambda: SimpleNamespace(
        begin=begin, execute=execute
    )
    app.dependency_overrides[get_current_user] = (
        (lambda: SimpleNamespace(id=17)) if authenticated else unauthenticated
    )
    monkeypatch.setattr(api, "development_target", lambda _settings: enabled)
    return TestClient(app)


def test_disabled_status_is_private_and_all_capabilities_off(monkeypatch):
    response = client(monkeypatch, enabled=False).get(
        f"/api/rag/capabilities?knowledge_base_id={uuid4()}"
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert all(
        capability == {"available": False, "reason_code": "rag_disabled"}
        for key, capability in response.json().items()
        if key != "models"
    )

    assert (
        client(monkeypatch, enabled=False, authenticated=False)
        .get("/api/rag/capabilities")
        .status_code
        == 401
    )


def test_scope_preserves_disabled_owner_recovery_and_masks_unreadable(monkeypatch):
    path = f"/api/rag/capabilities?knowledge_base_id={uuid4()}"
    response = client(
        monkeypatch,
        enabled=True,
        scope=SimpleNamespace(owner_user_id=17, status="disabled"),
    ).get(path)
    assert response.json()["knowledge_base_management"]["available"]
    assert response.json()["retrieval"]["reason_code"] == "knowledge_base_disabled"
    assert (
        response.json()["document_import"]["reason_code"] == "knowledge_base_disabled"
    )

    response = client(
        monkeypatch,
        enabled=True,
        scope=SimpleNamespace(owner_user_id=25, status="active"),
    ).get(path)
    assert response.json()["document_import"]["reason_code"] == "owner_required"
    assert response.json()["retrieval"]["reason_code"] == "retrieval_unavailable"
    assert client(monkeypatch, enabled=True).get(path).status_code == 404

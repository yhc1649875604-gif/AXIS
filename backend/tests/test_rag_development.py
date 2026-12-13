from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import settings
from app.main import LocalDevelopmentOnly
from app.core.rag_settings import RagSettings
from app.rag.runtime.deployment import development_target


def test_development_requires_separate_vector_scope_identity_and_private_network():
    rag = RagSettings(
        mode="development",
        milvus_database="rag_daily",
        milvus_uri="https://192.0.2.15:19530",
        milvus_tls_ca_file="/tmp/test-ca.pem",
        milvus_token="fixture:fixture",
        source_upload_role_arn="daily-test-role",
    )
    config = SimpleNamespace(
        rag=rag,
        db_name="agent_dev",
        db_host="192.0.2.15",
        oss_bucket="source",
        oss_upload_role_arn="ordinary-upload-role",
    )
    assert development_target(config)
    for switch in (
        {"mode": "disabled"},
        {"source_upload_role_arn": "ordinary-upload-role"},
        {"milvus_uri": "http://192.0.2.15:19530"},
    ):
        config.rag = rag.model_copy(update=switch)
        assert not development_target(config)
    config.rag = rag
    config.db_name = "different_agent_db"
    config.rag = rag.model_copy(update={"milvus_database": "different_vector_db"})
    assert development_target(config)
    config.db_name = "agent_dev"
    config.db_host = "8.8.8.8"
    assert not development_target(config)


def test_model_registry_preserves_protocol_capabilities_without_rag_supplier_policy(
    monkeypatch,
):
    from pydantic import SecretStr

    from app.llm.services.model_factory import build_model_registry

    monkeypatch.setattr(settings, "qw_llm_api_key", SecretStr("configured-test-key"))
    monkeypatch.setattr(settings, "qw_llm_model", "qwen-plus")
    monkeypatch.setattr(settings, "dp_llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "chat_omni_model", "qwen3.8-omni-flash")
    monkeypatch.setattr(
        settings, "qw_llm_base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    monkeypatch.setattr(settings, "dp_llm_base_url", "https://api.deepseek.com/v1")
    registry = build_model_registry()
    assert all(item["supports_rag_context"] for item in registry.list_models())
    assert registry.get_entry("qwen").supports_tools
    assert registry.get_entry("deepseek").supports_tools
    assert not registry.get_entry("qwen3.8-omni-flash").supports_tools

    monkeypatch.setattr(
        settings, "qw_llm_base_url", "https://example.test/compatible-mode/v1"
    )
    monkeypatch.setattr(settings, "dp_llm_base_url", "https://example.test/v1")
    changed = build_model_registry()
    for model in ("qwen", "deepseek"):
        assert changed.get_entry(model).supports_rag_context
        assert not changed.get_entry(model).supports_tools
    assert changed.get_entry("qwen3.8-omni-flash").model is None


@pytest.mark.asyncio
async def test_development_http_only_accepts_loopback(monkeypatch):
    monkeypatch.setattr(settings, "rag", RagSettings(mode="development"))
    app = FastAPI()
    app.add_middleware(LocalDevelopmentOnly)

    @app.get("/")
    async def home():
        return {"ok": True}

    for client, server, expected in (
        ("127.0.0.1", "127.0.0.1", 200),
        ("192.0.2.21", "127.0.0.1", 403),
        ("127.0.0.1", "192.0.2.21", 403),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=(client, 5566)),
            base_url=f"http://{server}:8000",
        ) as api:
            assert (await api.get("/")).status_code == expected

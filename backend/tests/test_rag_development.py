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


def test_registry_only_registers_deepseek_even_with_legacy_settings(monkeypatch):
    from pydantic import SecretStr
    from app.llm.services.model_factory import build_model_registry

    monkeypatch.setattr(settings, "qw_llm_api_key", SecretStr("legacy-fixture"))
    monkeypatch.setattr(settings, "qw_llm_base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(settings, "dp_llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "dp_llm_base_url", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "dp_llm_api_key", "deepseek-fixture")
    monkeypatch.setattr(settings, "deepseek_tokenizer_path", None)
    registry = build_model_registry()
    assert [item["id"] for item in registry.list_models()] == ["deepseek"]
    entry = registry.get_entry("deepseek")
    assert entry.supports_rag_context and entry.supports_tools and entry.provider == "deepseek"
    assert registry.get_summary_model() is entry.model
    for old in ("qwen", "qwen3.8-omni-flash"):
        with pytest.raises(ValueError):
            registry.get_entry(old)
    monkeypatch.setattr(settings, "dp_llm_base_url", "https://example.test/v1")
    assert not build_model_registry().list_models()[0]["available"]
    monkeypatch.setattr(settings, "dp_llm_base_url", "https://api.deepseek.com")
    monkeypatch.setattr(settings, "dp_llm_api_key", "your_deepseek_key")
    assert not build_model_registry().list_models()[0]["available"]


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


def test_deepseek_defaults_and_wordlist_guard(tmp_path):
    from app.core.config import Settings
    from app.llm.services.deepseek_tokenizer import deepseek_token_counter

    defaults = Settings.model_fields
    for key in ("chat_default_model_id", "memory_model_id", "summary_model_id"):
        assert defaults[key].default == "deepseek"
    for key in ("qw_llm_api_key", "qw_llm_base_url", "qw_llm_model"):
        assert not defaults[key].is_required()
    wordlist = tmp_path / "different.json"
    wordlist.write_text("{}")
    with pytest.raises(ValueError, match="词表"):
        deepseek_token_counter(wordlist)

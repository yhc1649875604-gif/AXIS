from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.mark.parametrize("raise_in_context", [False, True])
@pytest.mark.parametrize("harness_enabled", [False, True])
def test_lifespan_starts_and_closes_oss_once(monkeypatch, raise_in_context, harness_enabled):
    registry = SimpleNamespace()
    service = object()
    oss_client = Mock(close=AsyncMock())
    build_service = Mock(return_value=service)
    create_client = Mock(return_value=oss_client)
    monkeypatch.setattr(main.settings, "harness_enabled", harness_enabled)
    monkeypatch.setattr(main.settings, "device_bridge_enabled", False)
    monkeypatch.setattr(main.settings, "sandbox", None)
    monkeypatch.setattr(main.settings, "text_skills_enabled", False)
    monkeypatch.setattr(main.settings, "db_name", "harness_p1_dev" if harness_enabled else "fixture_legacy")
    monkeypatch.setattr(main.settings, "rag", main.settings.rag.model_copy(update={"mode": "disabled"}))
    monkeypatch.setattr(main, "build_model_registry", lambda: registry)
    monkeypatch.setattr(main, "HarnessChat", build_service)
    monkeypatch.setattr(main, "harness_conninfo", Mock())
    monkeypatch.setattr(main, "create_oss_client", create_client)

    def run():
        with TestClient(main.app):
            assert main.app.state.model_registry is registry
            assert main.app.state.agent_service is (service if harness_enabled else None)
            assert main.app.state.oss_client is oss_client
            oss_client.close.assert_not_awaited()
            if raise_in_context:
                raise RuntimeError("test request body failed")

    if raise_in_context:
        with pytest.raises(RuntimeError, match="test request body failed"):
            run()
    else:
        run()
    if harness_enabled:
        build_service.assert_called_once_with(main.Async_session, registry, main.app.state.verified_assets, main.settings)
    else:
        build_service.assert_not_called()
    create_client.assert_called_once_with()
    oss_client.close.assert_awaited_once_with()

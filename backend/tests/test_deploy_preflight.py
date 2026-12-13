"""只测试部署检查的放行与拒绝逻辑，不创建或连接数据库。"""

from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr

from app.core.config import settings
from deploy import preflight


@pytest.fixture
def connect(monkeypatch):
    mocked = MagicMock()
    monkeypatch.setattr(preflight.psycopg, "connect", mocked)
    monkeypatch.setenv("AXIS_TARGET_HOST", "192.0.2.15")
    monkeypatch.setenv("AXIS_TARGET_PORT", "5432")
    monkeypatch.setenv("AXIS_TARGET_ROLE", "fixture")
    monkeypatch.setenv("AXIS_TARGET_SYSTEM_ID", "1234")
    for key, value in dict(
        dp_llm_api_key="fixture",
        jwt_secret_key=SecretStr("a" * 64),
        db_host="192.0.2.15",
        db_port=5432,
        db_name="harness_p1_dev",
        db_user="fixture",
        db_password=SecretStr("unused"),
        harness_enabled=True,
    ).items():
        monkeypatch.setattr(settings, key, value)
    return mocked


def test_wrong_database_never_connects(connect, monkeypatch):
    monkeypatch.setattr(settings, "db_name", "other")
    with pytest.raises(RuntimeError, match="隔离开发库"):
        preflight.main()
    connect.assert_not_called()


def test_only_inspect_matching_instance_and_block_unresolved_calls(connect):
    db = connect.return_value.__enter__.return_value
    identity = db.execute.return_value.fetchone
    identity.return_value = ("harness_p1_dev", "fixture", 5432, 0, "on", False, 16)
    with pytest.raises(SystemExit, match="数据库身份"):
        preflight.main()
    db.cursor.assert_not_called()
    assert db.read_only is True
    assert "default_transaction_read_only=on" in connect.call_args.kwargs["options"]

    identity.return_value = (
        "harness_p1_dev",
        "fixture",
        5432,
        1234,
        "on",
        False,
        16,
    )
    result = db.cursor.return_value.__enter__.return_value.execute.return_value.fetchone
    result.return_value = {"原执行服务仍在运行": False, "调用结果待核实": True}
    with pytest.raises(SystemExit, match="调用结果待核实"):
        preflight.main()
    result.return_value = {"原执行服务仍在运行": False, "调用结果待核实": False}
    preflight.main()


@pytest.mark.parametrize("field,value", [("db_host", "other.invalid"), ("db_user", "other"), ("dp_llm_api_key", "")])
def test_incomplete_or_changed_deployment_stops_before_connection(connect, monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    with pytest.raises(SystemExit):
        preflight.main()
    connect.assert_not_called()

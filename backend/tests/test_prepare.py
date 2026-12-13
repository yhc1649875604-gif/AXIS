"""仅生成离线候选，不调用数据库客户端。"""

from hashlib import sha256
import re

import pytest

from deploy.prepare import SOURCES, prepare

TARGET = dict(host='db.example.invalid', role='fixture', port=5432, system_id=1234)


def test_offline_candidate_is_bound_reproducible_and_non_destructive(tmp_path):
    out = tmp_path / 'local'
    checksum = prepare(out, **TARGET)
    raw = (out / 'bootstrap.sql').read_bytes()
    assert sha256(raw).hexdigest() == checksum == prepare(tmp_path / 'copy', **TARGET)
    sql = raw.decode()
    assert all(sql.count(f'-- === {name} ===') == 1 for name in SOURCES)
    assert 'AXIS_TARGET_' not in sql and 'axis_review_role' not in sql
    assert "current_user <> 'fixture'" in sql and "CAST('1234' AS bigint)" in sql
    assert sql.index('pg_control_system()') < sql.index('CREATE SCHEMA agent;')
    assert sql.count('CREATE TABLE agent.shared_chat_memories') == 1
    assert sql.count('CREATE TABLE ') == 23
    assert sql.count('CREATE INDEX CONCURRENTLY') == 3
    assert not re.search(r'(?im)^\s*(CREATE DATABASE|DROP SCHEMA|TRUNCATE|DELETE FROM)\b', sql)
    assert set(re.findall(r'(?im)^INSERT INTO (\S+)', sql)) == {'checkpoint_migrations'}
    config = (out / 'runtime.env').read_text()
    assert 'DB_PASSWORD=\nDP_LLM_API_KEY=\n' in config
    assert config != (tmp_path / 'copy/runtime.env').read_text()
    with pytest.raises(FileExistsError):
        prepare(out, **TARGET)
    assert (out / 'runtime.env').read_text() == config


@pytest.mark.parametrize('bad', [dict(role="test'"), dict(host='db\nX=1'), dict(port=0), dict(system_id=-1)])
def test_invalid_target_writes_nothing(tmp_path, bad):
    out = tmp_path / 'local'
    with pytest.raises(ValueError):
        prepare(out, **(TARGET | bad))
    assert not out.exists()

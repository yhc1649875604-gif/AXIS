import base64
from hashlib import sha256
import io
import stat
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from app.extensions.services.skill_packages import read_zip, validate_package
from app.harness.runtime.harness_graph import HarnessGraph
from app.sandbox.clients.download_egress import permitted
from app.sandbox.services.wheel_lock import validated_pins
from app.skills.services.skill_document import InvalidSkill
from app.workspace.runtime.project_tool import ProjectArguments, project_records_released, project_requires_approval
from urllib.parse import urlsplit


SKILL = '---\nname: sample\ndescription: Asset test\n---\nUse the asset.\n'


def test_binary_skill_hash_and_zip_checks():
    png = b'\x89PNG\r\n\x1a\n\0abc'
    package = validate_package('sample', {'SKILL.md': SKILL, 'assets/icon.png': {'base64': base64.b64encode(png).decode()}})
    changed = validate_package('sample', {'SKILL.md': SKILL, 'assets/icon.png': {'base64': base64.b64encode(png + b'!').decode()}})
    assert changed.content_sha256 != package.content_sha256
    for name in ('sample/assets/icon.png', 'sample/assets/../icon.png', 'sample/assets/huge.png', 'sample/assets/link.png'):
        stream = io.BytesIO()
        with ZipFile(stream, 'w') as archive:
            archive.writestr('sample/SKILL.md', SKILL)
            entry = ZipInfo(name)
            entry.external_attr = (stat.S_IFLNK << 16) if name.endswith('link.png') else 0
            archive.writestr(entry, b'x' * (512 * 1024) if name.endswith('huge.png') else png)
        if name == 'sample/assets/icon.png':
            assert read_zip('sample', stream.getvalue()).content_sha256 == package.content_sha256
        else:
            with pytest.raises(InvalidSkill):
                read_zip('sample', stream.getvalue())


def test_fixed_download_source_and_pin_grammar():
    assert permitted('pypi', urlsplit('https://pypi.org/simple/pytest/'))
    assert permitted('pypi', urlsplit('https://files.pythonhosted.org/packages/aa/x-1-py3-none-any.whl'))
    assert permitted('github', urlsplit('https://codeload.github.com/owner/repo/zip/' + 'd' * 40))
    for url in ('https://pypi.org.evil.test/simple/x/', 'https://127.0.0.1/simple/x/',
                'https://pypi.org:443/simple/x/', 'https://pypi.org/simple/x/?index=other',
                'https://files.pythonhosted.org/packages/%2e%2e/x.whl',
                'https://files.pythonhosted.org/packages/x.tar.gz', 'http://pypi.org/simple/x/'):
        assert not permitted('pypi', urlsplit(url))
    with pytest.raises(ValueError):
        validated_pins(['test @ https://pypi.org/'])


def test_install_intent_uses_current_human_message():
    call = {'name': 'connect_mcp', 'args': {'name': '测试服务', 'endpoint': 'https://mcp.example.test/mcp'}}
    text = '连接测试服务 https://mcp.example.test/mcp'
    assert HarnessGraph.extension_requested({'messages': [HumanMessage(id='current', content=text)],
                                             'task_message_ids': ['current']}, call)
    assert not HarnessGraph.extension_requested({'messages': [ToolMessage(id='current', tool_call_id='source', content=text)],
                                                 'task_message_ids': ['current']}, call)


def test_project_backup_dependency_is_conservative():
    for backup in ('none', 'released'):
        assert project_records_released(SimpleNamespace(status='succeeded', result={'desktop_record': {'backup': backup}}))
    for status in ('failed', 'unknown', 'succeeded'):
        assert not project_records_released(SimpleNamespace(status=status, error_code=None, result=None))
    assert project_records_released(SimpleNamespace(status='failed', error_code='file_exists', result=None))
    assert not project_records_released(SimpleNamespace(status='failed', error_code='result_unknown', result=None))
    assert not project_records_released(SimpleNamespace(status='succeeded', result={'desktop_record': {'backup': 'retained'}}))


@pytest.mark.parametrize(('operation', 'path', 'content', 'old_text', 'required'), [
    ('edit', 'demo.txt', 'hello axis\n', 'hello axis\n', True),
    ('edit', 'demo.txt', 'hello axis\nkeep this line\n', 'hello axis', False),
    ('edit', 'config.json', 'old\nkeep this line\n', 'old', True),
    ('write', 'demo.txt', 'hello axis\n', None, True),
    ('create', 'note.txt', None, None, False),
])
def test_project_approval_uses_actual_edit_scope(operation, path, content, old_text, required):
    args = {'device': '00000000-0000-0000-0000-000000000001',
            'project': '00000000-0000-0000-0000-000000000002',
            'operation': operation, 'path': path}
    if content is not None:
        args['expected'] = sha256(content.encode()).hexdigest()
    if operation == 'edit':
        args.update(old_text=old_text, new_text='替换后')
    else:
        args['content'] = '新内容'
    assert project_requires_approval(ProjectArguments.model_validate(args)) is required


@pytest.mark.asyncio
async def test_project_full_edit_and_write_share_the_same_effect(monkeypatch):
    from app.tools.runtime.agent_tools import ToolExecutor
    from app.harness.repositories.agent_run_repository import RunScope
    from app.tools.services.tool_registry import ToolAccess, ToolRegistry
    from app.workspace.runtime.project_tool import PROJECT_ACCESS, PROJECT_FILE, project_tool

    device = '00000000-0000-0000-0000-000000000001'
    project = '00000000-0000-0000-0000-000000000002'
    target = {'device': device, 'project': project, 'name': '测试目录'}

    async def grants(_):
        return [target]

    async def authorize(_):
        pass

    dispatch = SimpleNamespace(request=grants)
    executor = ToolExecutor(ToolRegistry([project_tool(dispatch)]), None, projects=dispatch)
    monkeypatch.setattr(executor, 'authorize', authorize)
    access = ToolAccess(RunScope(1, 1), frozenset({PROJECT_ACCESS}), "")
    args = {'device': device, 'project': project, 'path': 'demo.txt', 'expected': sha256(b'original\n').hexdigest()}
    edit = await executor.approval_payload(access, PROJECT_FILE, {**args, 'operation': 'edit', 'old_text': 'original\n', 'new_text': 'next\n'})
    write = await executor.approval_payload(access, PROJECT_FILE, {**args, 'operation': 'write', 'content': 'next\n'})
    assert edit['effect_key'] == write['effect_key']
    assert edit['arguments']['operation'] == 'edit'

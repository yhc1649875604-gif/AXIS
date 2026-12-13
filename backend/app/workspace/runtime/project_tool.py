"""Trusted macOS project tool behind the same Run ledger and approval checks."""

from hashlib import sha256
import json
import re
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.workspace.services.files import WorkspaceError, relative_parts
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor

PROJECT_FILE = 'project_file'
PROJECT_ACCESS = 'project:files'
PROJECT_OPERATIONS = frozenset({'list', 'read', 'create', 'write', 'edit', 'search', 'copy', 'stage_test'})
PROJECT_READS = frozenset({'list', 'read', 'search', 'stage_test'})


def project_records_released(row):
    if row.status in {"denied", "not_started"} or (row.status == "failed" and row.error_code == "file_exists"):
        return True
    record = (row.result or {}).get("desktop_record", {})
    if record.get("backup") in {"none", "released"}:
        return True
    # Pre-closeout successful reads had no device metadata. These fields
    # distinguish read/list/search/stage results from a write receipt.
    data = (row.result or {}).get("data", {})
    return row.status == "succeeded" and any(key in data for key in ("entries", "first_line", "snapshot_sha256"))


def project_replaces_entire_file(query):
    # The device requires expected to match the actual file before applying an edit.
    return (query.operation == 'write' and query.expected is not None
            or query.operation == 'edit' and sha256(query.old_text.encode('utf-8')).hexdigest() == query.expected)


def project_requires_approval(query):
    sensitive = any(part.casefold() in {'settings.json', 'config.json', 'config.yaml', 'config.yml'}
                    for part in query.path.split('/'))
    return (query.operation == 'stage_test' or project_replaces_entire_file(query)
            or sensitive and query.operation not in PROJECT_READS)


PROJECT_SNAPSHOT_BYTES = 128 * 1024
IDENTITY = r'^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$'


class ProjectArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    device: str = Field(pattern=IDENTITY)
    project: str = Field(pattern=IDENTITY)
    operation: Literal['list', 'read', 'create', 'write', 'edit', 'search', 'copy', 'stage_test']
    path: str = Field(default='', max_length=1024)
    versions: dict[str, str] | None = Field(default=None, min_length=1, max_length=8)
    source: str | None = Field(default=None, min_length=1, max_length=1024)
    recursive: bool | None = None
    query: str | None = Field(default=None, min_length=1, max_length=1024)
    mode: Literal['name', 'text'] | None = None
    pattern: str | None = Field(default=None, max_length=255)
    offset: int | None = Field(default=None, ge=1, le=262145)
    limit: int | None = Field(default=None, ge=1, le=100)
    column: int | None = Field(default=None, ge=0, le=262144)
    content: str | None = None
    old_text: str | None = None
    new_text: str | None = None
    expected: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def valid_operation(self):
        required, optional = {
            'list': (set(), {'recursive'}),
            'read': (set(), {'offset', 'limit', 'column'}),
            'edit': ({'old_text', 'new_text', 'expected'}, set()),
            'create': ({'content'}, set()),
            'write': ({'content'}, {'expected'}),
            'search': ({'query'}, {'mode', 'pattern'}),
            'copy': ({'source'}, set()),
            'stage_test': ({'versions'}, set()),
        }[self.operation]
        fields = set(self.model_dump(exclude_none=True)) - {'device', 'project', 'operation', 'path'}
        if not required <= fields <= required | optional or (not self.path and self.operation not in {'list', 'search', 'stage_test'}):
            raise ValueError('原文件操作参数不完整')
        if self.old_text is not None:
            self.old_text.encode('utf-8')
        if self.operation == 'stage_test':
            if self.path or any(len(digest) != 64 or any(char not in '0123456789abcdef' for char in digest)
                                for digest in self.versions.values()):
                raise ValueError('测试副本须绑定每个文件的原始摘要')
            try:
                for path in self.versions:
                    relative_parts(f'inputs/project/{path}')
            except WorkspaceError:
                raise ValueError('测试副本包含不允许的文件路径') from None
        return self


class ProjectResult(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    data: dict


def project_tool(service, workspace=None):
    async def execute(scope, query, *, execution, result_budget):
        if query.operation == 'stage_test' and (workspace is None or workspace.sandbox is None):
            raise WorkspaceError('storage_unavailable')
        args = query.model_dump(exclude={'path', 'device', 'project', 'operation'}, exclude_none=True)
        result = await service.request({'type': 'file', 'user': str(scope.user_id), 'run': str(execution.run_id),
            'execution': str(execution.execution_id), 'generation': execution.run_generation, 'device': query.device,
            'project': query.project, 'operation': query.operation, 'path': query.path, 'args': args})
        if query.operation != 'stage_test':
            return {'data': result}
        versions = query.versions
        files = result.get('files')
        if not isinstance(files, dict) or files.keys() != versions.keys() or any(not isinstance(text, str) for text in files.values()):
            raise WorkspaceError('invalid_result')
        pending = {path: text.encode() for path, text in files.items()}
        if sum(map(len, pending.values())) > PROJECT_SNAPSHOT_BYTES:
            raise WorkspaceError('capacity_exceeded')
        if any(sha256(data).hexdigest() != versions[path] for path, data in pending.items()):
            raise WorkspaceError('source_changed')
        identity = sha256(json.dumps(versions, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        directory = f'inputs/project-{identity}'
        for path, content in pending.items():
            target = f'{directory}/{path}'
            try:
                digest = await workspace.request(scope, execution.run_id, execution.run_generation, 'stage_input',
                                                 path=target, content=content)
            except WorkspaceError as exc:
                if exc.code != 'file_exists':
                    raise
                page = await workspace.request(scope, execution.run_id, execution.run_generation, 'read',
                                               path=target, limit=1, byte_budget=8)
                digest = page.get('sha256')
            if digest != versions[path]:
                raise WorkspaceError('source_changed')
        return {'data': {'snapshot_sha256': identity, 'path': f'/workspace/{directory}', 'versions': versions}}

    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=PROJECT_FILE, args_schema=ProjectArguments,
            description=('对 AXIS 桌面授权目录列目录、读取、写入、精确编辑、搜索或复制文本。path 为相对路径。'
                         '新建用 create。覆盖已有文件用 write，expected 填 read 返回的文件 SHA-256；没有 overwrite 参数。'
                         '精确编辑用 edit，也必须提供 expected；替换整份文件需要用户批准。'
                         '复制拒绝覆盖。stage_test 按版本导入断网 Sandbox 的只读测试副本。')),
        ProjectResult,
        ToolPolicy(permission=PROJECT_ACCESS, scene='project_files', timeout_seconds=30., effect='workspace_write',
                   max_input_bytes=16 * 1024, max_output_bytes=4096),
        execute,
    )


PROJECT_LOCATE = 'project_locate'


class ProjectLocation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    device: str = Field(pattern=IDENTITY)
    location: Literal['absolute', 'desktop', 'downloads', 'documents']
    path: str = Field(max_length=1024)


def project_locate_tool(service):
    async def execute(scope, query, *, execution):
        target = query.model_dump(exclude={'device'})
        result = await service.request({'type': 'locate', 'user': str(scope.user_id), 'run': str(execution.run_id),
            'execution': str(execution.execution_id), 'generation': execution.run_generation,
            'device': query.device, 'target': target})
        return {'data': result}

    return ToolDefinition(
        StructuredTool.from_function(coroutine=require_executor, name=PROJECT_LOCATE, args_schema=ProjectLocation,
            description=('定位当前用户明确指定的本机绝对路径或系统目录。desktop、downloads、documents 的 path 为相对路径。'
                         '只返回现有授权及相对路径。未授权时请用户通过「授权文件夹…」选择目标并回复，重新定位成功后才使用 project_file。')),
        ProjectResult,
        ToolPolicy(permission=PROJECT_ACCESS, scene='project_files', timeout_seconds=25., harness_read_only=True,
                   max_input_bytes=4096, max_output_bytes=2048),
        execute,
    )


def _project_result(message):
    try:
        value = json.loads(message.content)
    except (TypeError, ValueError):
        return {}
    if isinstance(value, dict) and value.get('status') == 'tool_result':
        value = value.get('result')
    return value if isinstance(value, dict) else {}


_CREATE_REQUEST = re.compile(r'新建|创建|写入(?!权限)|生成|保存|放到|放在|写一个|\b(?:create|save|write)\b', re.I)


def project_location_issue(messages, current_message_id, blocks):
    """An ungranted lookup is not a file delivery, even after a user says they granted it."""
    from langchain_core.messages import AIMessage, ToolMessage

    start = next((i for i, item in enumerate(messages) if item.id == current_message_id), len(messages))
    denied, pending = set(), set()
    written = False
    calls = {}
    for i in range(start + 1, len(messages)):
        item = messages[i]
        if isinstance(item, AIMessage):
            calls = {c['id']: c for c in item.tool_calls if c['name'] in (PROJECT_LOCATE, PROJECT_FILE)}
        if not isinstance(item, ToolMessage) or item.tool_call_id not in calls:
            continue
        call = calls.pop(item.tool_call_id)
        args = call['args']
        if call['name'] == PROJECT_LOCATE and item.status == 'success':
            data = _project_result(item).get('data')
            if not isinstance(data, dict) or not all(isinstance(args.get(k), str) for k in ('device', 'location', 'path')):
                continue
            target = (args['device'], args['location'], args['path'])
            if data.get('authorized') is False:
                denied.add(target)
            elif (target in denied and data.get('authorized') is True and isinstance(data.get('project'), str)
                  and data['project'] and isinstance(data.get('path'), str)):
                denied.remove(target)
                # Re-locating the requested file only proves access. A creation
                # request still needs its own receipt or a verified collision.
                path = data['path']
                if not args['path'] and path:
                    path += '/'  # e.g. Desktop/ inside a larger grant
                pending.add((args['device'], data['project'], path))
        elif call['name'] == PROJECT_FILE and args.get('operation') in ('create', 'write'):
            if not all(isinstance(args.get(k), str) for k in ('device', 'project', 'path', 'content')):
                continue
            key = (args['device'], args['project'], args['path'])
            data = _project_result(item).get('data')
            receipt = (item.status == 'success' and isinstance(data, dict)
                       and data.get('sha256') == sha256(args['content'].encode()).hexdigest())
            written |= receipt
            if pending and (receipt or existing_file_check(messages, i) in ('match', 'kept')):
                pending.discard(key)
                # For a folder-only lookup, require a receipt in that folder.
                # Don't impose a literal filename if the user left the name open.
                parent, sep, filename = args['path'].rpartition('/')
                text = ' '.join(b.get('text', '') for b in blocks)
                if filename in text or not re.search(r'\.[A-Za-z][A-Za-z0-9]*', text):
                    pending.discard((args['device'], args['project'], parent + sep))
    if denied:
        # A separate failed lookup does not negate an actual write. Do not
        # encourage resubmission, or infer that *all* goals were satisfied.
        return 'tool_result_incomplete' if written else 'folder_not_authorized'
    if pending and any(_CREATE_REQUEST.search(b.get('text', '')) for b in blocks):
        return 'tool_result_incomplete'
    return None


def permission_question(blocks):
    # Only an explicit status question can be answered by a negative lookup alone.
    text = ''.join(block['text'] for block in blocks if block.get('type') == 'text')
    return (not _CREATE_REQUEST.search(text) and not re.search(r'修改|覆盖|复制|删除|读取(?!权限)|打开|列出|搜索', text)
            and re.search(r'授权|权限|能否访问|能访问|可以访问|有权访问|\b(?:access|permission)\b', text, re.I) is not None
            and re.search(r'是否|有没有|有无|了没|[吗么？?]|能否|查询|检查|查看|确认', text) is not None)


def _project_operation(messages, at, name=PROJECT_FILE):
    from langchain_core.messages import AIMessage, ToolMessage

    if at < 1 or at >= len(messages) or not isinstance(messages[at - 1], AIMessage):
        return None, {}
    model, result = messages[at - 1], messages[at]
    if len(model.tool_calls) != 1 or not isinstance(result, ToolMessage):
        return None, {}
    call = model.tool_calls[0]
    if (call['name'] != name or call['id'] != result.tool_call_id
            or not isinstance(result.content, str)):
        return None, {}
    try:
        schema = ProjectLocation if name == PROJECT_LOCATE else ProjectArguments
        args = schema.model_validate(call['args'])
    except ValueError:
        return None, {}
    return args, _project_result(result)


def _verified_read(messages, at, create, path):
    read, result = _project_operation(messages, at)
    data = result.get('data')
    if (read and read.operation == 'read' and messages[at].status == 'success'
            and (read.device, read.project, read.path) == (create.device, create.project, path)
            and isinstance(data, dict) and data.get('truncated') is False and data.get('first_line') == 1
            and isinstance(data.get('content'), str) and data.get('sha256') == sha256(data['content'].encode()).hexdigest()):
        return data
    return None


def recovered_project_lookup(messages, index):
    """A failed read-only lookup, then locate → create → full read → final reply."""
    from langchain_core.messages import HumanMessage

    read_index = index + 6
    if read_index != len(messages) - 2:
        return False
    failed, error = _project_operation(messages, index, PROJECT_LOCATE)
    if not failed or error.get('error') != 'storage_unavailable':
        return False
    retry, located = _project_operation(messages, index + 2, PROJECT_LOCATE)
    data = located.get('data')
    if (not retry or messages[index + 2].status != 'success' or not isinstance(data, dict)
            or data.get('authorized') is not True or (retry.device, retry.location) != (failed.device, failed.location)):
        return False
    if failed.path != retry.path:
        # A system directory probe may be followed by the specific file, not
        # by an unrelated directory, a different file or an absolute guess.
        if failed.location == 'absolute' or failed.path or not retry.path or '/' in retry.path or '\\' in retry.path:
            return False
        request = next((m for m in reversed(messages[:index]) if isinstance(m, HumanMessage)), None)
        if not request or not re.search(r'(?<![\w./\\-])' + re.escape(retry.path) + r'(?![\w./\\-])', request.text, re.ASCII):
            return False
    create, result = _project_operation(messages, index + 4)
    if (not create or create.operation != 'create' or messages[index + 4].status != 'success'
            or (create.device, create.project, create.path) != (retry.device, data.get('project'), data.get('path'))):
        return False
    read = _verified_read(messages, read_index, create, create.path)
    receipt = result.get('data')
    return bool(read and read['content'] == create.content and isinstance(receipt, dict)
                and receipt.get('sha256') == read['sha256'])


def existing_file_check(messages, index) -> Literal['match', 'different', 'kept'] | None:
    """Only supersede a create collision with a later exact, same-target read.

    Trust paired executor results, not what the assistant subsequently says.
    A parallel read, different device/grant, later change or partial read cannot prove it.
    """
    from langchain_core.messages import AIMessage, HumanMessage

    create, error = _project_operation(messages, index)
    if not create or create.operation != 'create' or messages[index].status != 'error' or error.get('error') != 'file_exists':
        return None

    # The verification must be a separate decision, immediately following the conflict.
    data = _verified_read(messages, index + 2, create, create.path)
    if data is None:
        return None
    # An unrelated second file doesn't invalidate a verified first file.
    writes = [(pos, call['args']) for pos, item in enumerate(messages[index + 3:], index + 3)
              if isinstance(item, AIMessage) for call in item.tool_calls
              if call['name'] == PROJECT_FILE and call['args'].get('operation') not in PROJECT_READS
              and call['args'].get('device') == create.device and call['args'].get('project') == create.project]
    original_changed = any(args.get('path') == create.path for _, args in writes)
    if data['content'] == create.content:
        return None if original_changed else 'match'
    # Only an exact, consumed user choice for this collision can replace the goal.
    # This is never treated as authority to perform a write.
    paired = messages[index + 2].additional_kwargs
    if not paired.get('consumed_approval_id') or index + 3 >= len(messages):
        return 'different'
    choice = messages[index + 3]
    if (not isinstance(choice, HumanMessage) or choice.id != paired.get('collision_input_id')
            or not isinstance(choice.content, list) or len(choice.content) != 1
            or not isinstance(choice.content[0], dict) or choice.content[0].get('type') != 'text'):
        return 'different'
    decision = choice.content[0].get('text')
    if not isinstance(decision, str):
        return 'different'
    decision = decision.strip()
    if decision in ('保留原件', '保留原件。'):
        return None if original_changed else 'kept'
    alternate = re.fullmatch(r'另存为[：:\s]+([^/\\\r\n]+)', decision)
    if alternate and not original_changed:
        parent, sep, _ = create.path.rpartition('/')
        target = parent + sep + alternate[1].strip()
    elif decision == '申请覆盖':
        target = create.path
    else:
        return 'different'
    changes = [pos for pos, args in writes if args.get('path') == target]
    if len(changes) != 1:
        return 'different'
    pos = changes[0]
    write, receipt = _project_operation(messages, pos + 1)
    if not write or write.content != create.content or messages[pos + 1].status != 'success':
        return 'different'
    if alternate:
        if write.operation != 'create':
            return 'different'
    elif (write.operation != 'write' or write.expected != data['sha256']
          or not messages[pos + 1].additional_kwargs.get('consumed_approval_id')):
        return 'different'
    saved, page = receipt.get('data'), _verified_read(messages, pos + 3, create, target)
    if page and page['content'] == create.content and isinstance(saved, dict) and saved.get('sha256') == page['sha256']:
        return 'match'
    return 'different'

"""Admit and invoke finite Python tools in different quota-limited environments."""

import hashlib
import json
from contextlib import nullcontext
from dataclasses import asdict
from functools import partial
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.extensions.repositories.user_extensions import user_extensions as extensions
from app.extensions.schemas.mcp_schema import checked_schema
from app.extensions.schemas.python_tool import PythonToolSummary
from app.sandbox.services.wheel_lock import install_command
from app.sandbox.clients.sandbox_inputs import write_sandbox_input
from app.sandbox.services.docker_environment import EnvironmentKind, SandboxError

# Trusted adapter. Only the sandbox imports the submitted module and executes it.
RUNNER = b'''import importlib.util
import json
from contextlib import nullcontext
import sys

with open('/workspace/inputs/arguments.json', encoding='utf-8') as stream:
    arguments = json.load(stream)
spec = importlib.util.spec_from_file_location('user_tool', '/workspace/inputs/tool.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
result = module.run(arguments)
if not isinstance(result, dict):
    raise TypeError('tool result must be an object')
json.dump(result, sys.stdout, ensure_ascii=True, allow_nan=False)
'''


DEPENDENCY_RUNNER = RUNNER.replace(b'\nwith open', b"\nsys.path.insert(0, '/workspace/work/axis-dependencies')\n\nwith open", 1)


def runner_hash(config):
    return hashlib.sha256(DEPENDENCY_RUNNER if config.get('dependency_pins') else RUNNER).hexdigest()


def bundle_configuration(bundle):
    files, lock = bundle
    return {
        "wheel_lock": lock.decode('ascii'),
        "wheel_hashes": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }


def python_command(with_dependencies):
    runner = 'python -IB /workspace/inputs/runner.py'
    if not with_dependencies:
        return runner
    install = install_command('/workspace/inputs', '/workspace/inputs/requirements.lock',
                              '/workspace/work/axis-dependencies')
    return f'{{ {install}; }} >/tmp/axis-pip.log 2>&1 && {runner}'


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def summarize(row):
    return PythonToolSummary(
        id=row.id, name=row.name, description=row.config["description"],
        input_schema=row.config["schema"], dependencies=row.config.get("dependency_pins", []), enabled=row.enabled,
        validation_state=row.validation_state, validation_error=(row.validation_report or {}).get("error"),
        revision=row.revision,
    )


def changed():
    return ChatRunError("python_tool_changed", "Python 工具已变更或停用，请刷新后重试。")


class PythonTools:
    def __init__(self, sessions, sandbox, wheels=None):
        self.sessions = sessions
        self.sandbox = sandbox
        self.wheels = wheels

    def environment(self):
        return asdict(self.sandbox.engine.limits)

    @staticmethod
    def owned(user_id):
        return (extensions.c.user_id == user_id, extensions.c.kind == "python_tool")

    def edit(self, user_id, extension_id, revision):
        return update(extensions).where(*self.owned(user_id), extensions.c.id == extension_id,
                                        extensions.c.revision == revision).values(
            revision=extensions.c.revision + 1, updated_at=func.clock_timestamp(),
        )

    async def list(self, user_id):
        async with self.sessions() as db:
            rows = (await db.execute(select(extensions).where(*self.owned(user_id)).order_by(extensions.c.name))).all()
        return [summarize(row) for row in rows]

    async def put(self, user_id, source, *, extension_id=None):
        config = {"description": source.description, "source": source.source, "schema": source.input_schema,
                  "image": self.sandbox.engine.image_id}
        try:
            if not checked_schema(source.input_schema).is_valid(source.test_input):
                raise ValueError
            if len(canonical(config)) > 122_880 or len(canonical(source.test_input)) > 4096:
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            raise ChatRunError("python_tool_invalid", "工具内容、输入定义或测试参数无效。", 422) from None
        bundle = None
        if source.dependencies:
            if self.wheels is None:
                raise ChatRunError("python_dependencies_unavailable", "此环境未配置已核验的 Wheel 来源。", 422)
            try:
                bundle = await self.wheels.resolve(source.dependencies, user_id, 1)
                config.update(dependency_pins=source.dependencies, **bundle_configuration(bundle))
            except (OSError, SandboxError):
                raise ChatRunError("python_dependencies_unavailable", "Python 工具依赖未能锁定。", 422) from None
        config["environment"] = self.environment()
        target = extension_id or uuid4()
        values = dict(name=source.name, config=config, enabled=False, content_sha256=None,
                      validation_state="validating", validation_report=None)
        try:
            async with self.sessions.begin() as db:
                if extension_id is None:
                    await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
                    existing = (await db.execute(select(extensions).where(
                        *self.owned(user_id), extensions.c.name == source.name,
                    ))).one_or_none()
                    if existing is not None:
                        if existing.validation_state == "passed" and existing.config == config:
                            return summarize(existing)
                        raise ChatRunError("python_tool_name_exists", "同名工具已存在，请从列表中替换。")
                    count = await db.scalar(select(func.count()).select_from(extensions).where(*self.owned(user_id)))
                    if count >= 20:
                        raise ChatRunError("python_tool_limit", "已达到 20 个自定义工具的上限。")
                    command = insert(extensions).values(id=target, kind="python_tool", user_id=user_id, **values)
                else:
                    command = self.edit(user_id, target, source.revision).values(**values)
                revision = await db.scalar(command.returning(extensions.c.revision))
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            raise ChatRunError("python_tool_name_exists", "同名工具已存在。") from None
        if revision is None:
            raise changed()
        digest = hashlib.sha256(canonical(config)).hexdigest()
        try:
            # Admission has an extension identity but no formal Run yet. The volume
            # allocator still binds the temporary environment to the authenticated user.
            await self.in_sandbox(EnvironmentKind.VALIDATION, user_id, 1, config, source.test_input, bundle=bundle)
        except (SandboxError, OSError, ValueError, ChatRunError):
            validation = {"validation_state": "rejected", "validation_report": {"error": "隔离验证失败或工具未返回有效 JSON 对象。"}}
        else:
            validation = {"validation_state": "passed", "content_sha256": digest,
                          "validation_report": {"image_id": config["image"], "runner_sha256": runner_hash(config)}}
        async with self.sessions.begin() as db:
            row = (await db.execute(self.edit(user_id, target, revision).values(**validation).returning(extensions))).one_or_none()
        if row is None:
            raise changed()
        return summarize(row)

    async def switch(self, user_id, extension_id, request):
        command = self.edit(user_id, extension_id, request.revision).values(enabled=request.enabled)
        if request.enabled:
            command = command.where(extensions.c.validation_state == "passed")
        async with self.sessions.begin() as db:
            row = (await db.execute(command.returning(extensions))).one_or_none()
        if row is None:
            raise changed()
        return summarize(row)

    async def remove(self, user_id, extension_id, revision):
        async with self.sessions.begin() as db:
            removed = await db.scalar(delete(extensions).where(*self.owned(user_id), extensions.c.id == extension_id,
                extensions.c.revision == revision).returning(extensions.c.id))
        if removed is None:
            raise changed()

    async def snapshot(self, user_id, extension_id, arguments):
        async with self.sessions() as db:
            row = (await db.execute(select(extensions).where(
                *self.owned(user_id), extensions.c.id == UUID(extension_id), extensions.c.enabled.is_(True),
                extensions.c.validation_state == "passed",
            ))).one_or_none()
        if row is None:
            raise changed()
        if (row.config["image"] != self.sandbox.engine.image_id
                or ("environment" in row.config and row.config["environment"] != self.environment())
                or row.validation_report.get("runner_sha256") != runner_hash(row.config)
                or row.content_sha256 != hashlib.sha256(canonical(row.config)).hexdigest()):
            raise changed()
        if not checked_schema(row.config["schema"]).is_valid(arguments):
            raise ChatRunError("invalid_input", "实际参数不符合工具的已校验定义。", 422)
        return row

    @staticmethod
    def target(row):
        return {"name": row.name, "revision": row.revision, "configuration_sha256": row.content_sha256}

    async def guidance(self, user_id):
        async with self.sessions() as db:
            rows = (await db.execute(select(extensions.c.id, extensions.c.name, extensions.c.config).where(
                *self.owned(user_id), extensions.c.enabled.is_(True), extensions.c.validation_state == "passed",
            ).order_by(extensions.c.name))).all()
        views = []
        for row in rows:
            view = {"tool_id": str(row.id), "name": row.name, "description": row.config["description"],
                    "input_schema": row.config["schema"]}
            if len(canonical([*views, view])) > 6000:
                return views, True
            views.append(view)
        return views, False

    async def in_sandbox(self, kind, user_id, run_id, config, arguments, *, dispatch_guard=None, bundle=None):
        if config.get("dependency_pins") and bundle is None:
            if self.wheels is None:
                raise changed()
            locked_pins = [line.partition(' --hash=')[0] for line in config['wheel_lock'].splitlines()]
            try:
                bundle = await self.wheels.resolve(locked_pins, user_id, run_id,
                                                   approved_pins=config['dependency_pins'])
            except (OSError, SandboxError):
                raise ChatRunError("python_dependencies_unavailable", "锁定的依赖文件当前不可用。") from None
            if any(config.get(k) != v for k, v in bundle_configuration(bundle).items()):
                raise changed()

        def prepare(volume):
            stage = partial(write_sandbox_input, self.sandbox.volumes.host, volume)
            stage("runner.py", DEPENDENCY_RUNNER if bundle is not None else RUNNER)
            stage("tool.py", config["source"].encode())
            stage("arguments.json", canonical(arguments))
            if bundle is not None:
                files, lock = bundle
                stage("requirements.lock", lock)
                for filename, data in files.items():
                    stage(filename, data, limit=12 * 1024**2)
        async with self.sandbox.temporary(kind, user_id, run_id, prepare) as container:
            async with dispatch_guard() if dispatch_guard is not None else nullcontext():
                result = await self.sandbox.execute(
                    container, python_command(bundle is not None), timeout=15 if bundle is not None else 5, max_output=4096,
                )
        # Only classify a delivery failure *after* the container has been cleaned
        # up. If stopping/cleanup failed its exception remains uncertain.
        if result.timed_out:
            raise ChatRunError('python_tool_timeout', 'Python 工具运行超时。')
        if result.exit_code != 0 or result.truncated:
            raise ChatRunError('python_tool_failed', 'Python 工具退出或输出无效。')
        try:
            value = json.loads(result.output)
            if not isinstance(value, dict) or len(canonical(value)) > 3800:
                raise ValueError
            return value
        except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
            raise ChatRunError('python_tool_invalid_result', 'Python 工具未返回有效的 JSON 对象。') from None

"""Install exact Wheels through the normal Run ledger and a disconnected sandbox."""

import asyncio
from hashlib import sha256

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.sandbox.runtime.command_tool import SANDBOX_EXECUTE
from app.sandbox.services.wheel_lock import install_command, validated_pins
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor
from app.workspace.services.files import WorkspaceError

INSTALL_PACKAGES = "install_packages"


class PackageRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    packages: list[str] = Field(min_length=1, max_length=12)

    @field_validator("packages")
    @classmethod
    def valid_pins(cls, pins):
        return validated_pins(pins)


class InstalledPackages(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    packages: list[str]
    lock_sha256: str
    path: str


def package_tool(workspace, wheelhouse):
    from app.sandbox.services.docker_environment import SandboxError

    async def execute(scope, query, *, execution, result_budget):
        try:
            if hasattr(wheelhouse, 'resolve'):
                files, lock = await wheelhouse.resolve(query.packages, scope.user_id, execution.run_id)
            else:
                files, lock = await asyncio.to_thread(wheelhouse.prepare, query.packages)
        except (OSError, SandboxError):
            raise WorkspaceError("packages_not_approved") from None
        digest = sha256(lock).hexdigest()
        source = f"inputs/packages-{digest}"
        for name, data in {**files, "requirements.lock": lock}.items():
            path = f"{source}/{name}"
            try:
                actual = await workspace.request(scope, execution.run_id, execution.run_generation, "stage_input",
                                                 path=path, content=data)
            except WorkspaceError as exc:
                if exc.code != "file_exists":
                    raise
                result = await workspace.request(scope, execution.run_id, execution.run_generation, "read",
                                                 path=path, limit=1, byte_budget=8, metadata_only=True)
                actual = result.get("sha256")
            if actual != sha256(data).hexdigest():
                raise WorkspaceError("source_changed")
        destination = f"/workspace/dependencies/{execution.execution_id.hex}"
        command = f"umask 022 && mkdir -- {destination} && " + install_command(
            f"/workspace/{source}", f"/workspace/{source}/requirements.lock", destination,
        )
        try:
            result = await workspace.execute_command(scope, execution.run_id, execution.run_generation, command,
                                                     timeout=22, max_output=4096)
        except SandboxError:
            raise WorkspaceError("storage_unavailable") from None
        if result.timed_out or result.exit_code != 0:
            raise WorkspaceError("package_install_timed_out" if result.timed_out else "package_install_failed")
        packages = [line.partition(" --hash")[0] for line in lock.decode().splitlines()]
        return {"packages": packages, "lock_sha256": digest, "path": destination}

    return ToolDefinition(
        StructuredTool.from_function(
            coroutine=require_executor, name=INSTALL_PACKAGES, args_schema=PackageRequest,
            description="将指定包名==精确版本及其锁定依赖安装到当前断网 Run。使用返回路径设置测试命令的 PYTHONPATH。",
        ),
        InstalledPackages,
        ToolPolicy(permission=SANDBOX_EXECUTE, scene="sandbox_command", timeout_seconds=60., effect="workspace_write",
                   max_input_bytes=8 * 1024, max_output_bytes=8192),
        execute,
    )

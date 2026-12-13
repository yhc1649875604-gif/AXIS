from pathlib import Path
from typing import Literal
from uuid import UUID

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.assets.models.artifact import ARTIFACT_PUBLISH, PUBLISH_ARTIFACT, Artifact
from app.assets.repositories.artifact_repository import published_artifacts
from app.assets.services.asset_verification_service import AssetVerificationUnavailable
from app.core.asset_errors import AssetNotFoundError
from app.harness.models.agent_run import AgentRun
from app.workspace.services.files import WorkspaceError
from app.harness.runtime.harness_model_request import known_model_secrets
from app.tools.services.tool_registry import (
    ToolDefinition,
    ToolPolicy,
    require_executor,
)


class ArtifactArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    path: str = Field(min_length=1, max_length=1024)
    title: str = Field(min_length=1, max_length=255)


class ArtifactResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    artifact_id: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    format_checked: bool


def artifact_tool(publication):
    async def publish(scope, query, *, execution):
        return await publication.publish(
            scope,
            execution,
            query.path,
            query.title,
            sensitive_values=known_model_secrets(),
        )

    return ToolDefinition(
        StructuredTool.from_function(
            name=PUBLISH_ARTIFACT,
            args_schema=ArtifactArguments,
            coroutine=require_executor,
            description="将 outputs 内已完成并检查的文件发布为私有产物。完成写入后，用现有工具检查用户要求的必要内容并记录被检查文件的 SHA-256，再独立调用。仅在取得产物 ID 后确认发布；已检查摘要与返回的 sha256 不同须复查，不能宣称原检查通过。format_checked 仅是格式检查。",
        ),
        ArtifactResult,
        ToolPolicy(
            permission=ARTIFACT_PUBLISH,
            scene="artifact_publication",
            effect="artifact_publication",
            timeout_seconds=60.0,
            max_input_bytes=16 * 1024,
            max_output_bytes=2048,
        ),
        publish,
    )


IMPORT_FORMAL_ARTIFACT = "import_formal_artifact"


class ArtifactSourceArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    filename: str | None = Field(default=None, min_length=1, max_length=255)
    artifact_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F-]{36}$")


class ImportedArtifact(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["imported", "ambiguous"]
    path: str | None = None
    sha256: str | None = None
    candidates: list[dict[str, str]] = Field(default_factory=list)


def artifact_source_tool(workspace, assets, bucket):
    async def stage(scope, query, *, execution, result_budget):
        root = aliased(AgentRun)
        candidates = (published_artifacts(scope.user_id, bucket)
            .join(root, root.id == func.coalesce(AgentRun.parent_run_id, AgentRun.id))
            .add_columns(root.assistant_message_id.label("reply_id"))
            .where(AgentRun.conversation_id == scope.conversation_id, root.conversation_id == scope.conversation_id,
                   root.user_id == scope.user_id, root.assistant_message_id.is_not(None)))
        if query.artifact_id is not None:
            try:
                candidates = candidates.where(Artifact.asset_id == UUID(query.artifact_id))
            except ValueError as exc:
                raise WorkspaceError("artifact_not_found") from exc
        if query.filename is not None:
            candidates = candidates.where(Artifact.filename == query.filename)
        async with workspace.sessions() as db:
            rows = (await db.execute(candidates.order_by(root.assistant_message_id.desc(),
                Artifact.asset_id).limit(5))).all()
        if not rows:
            raise WorkspaceError("artifact_not_found")
        latest = [row[0] for row in rows if row.reply_id == rows[0].reply_id]
        if len(latest) > 1:
            return {"status": "ambiguous", "candidates": [
                {"artifact_id": str(artifact.asset_id), "filename": artifact.filename} for artifact in latest
            ]}
        selected = latest[0]
        try:
            async with assets.open_artifact(scope.user_id, selected.asset_id, preview=False) as (local, info):
                suffix = Path(info["filename"]).suffix.lower()
                if not suffix.isascii() or not suffix[1:].isalnum() or len(suffix) > 14:
                    suffix = ""
                path = f"inputs/artifact-{selected.asset_id}{suffix}"
                with local.open("rb") as source:
                    await workspace.import_artifact(scope, execution.run_id, path,
                        source, info["size_bytes"], info["sha256"])
            return {"status": "imported", "path": path, "sha256": info["sha256"]}
        except AssetNotFoundError as exc:
            raise WorkspaceError("artifact_not_found") from exc
        except AssetVerificationUnavailable as exc:
            raise WorkspaceError("artifact_source_unavailable") from exc

    return ToolDefinition(
        StructuredTool.from_function(
            name=IMPORT_FORMAL_ARTIFACT, args_schema=ArtifactSourceArguments, coroutine=require_executor,
            description="把当前聊天已交付的正式文件验权、核验后导入本任务的只读 inputs。"
                        "仅在用户要求基于已交付文件继续时使用。可按文件名或正式 ID 选择，"
                        "未指定则定位最近一条含正式文件卡片的回复。返回 ambiguous 时先请用户选择。"
                        "需要局部编辑时使用 copy_file 把 inputs 中的原件复制到 outputs，"
                        "再使用返回的 SHA-256 和 edit_file 修改目标内容，保留原正式产物。",
        ),
        ImportedArtifact,
        ToolPolicy(permission=ARTIFACT_PUBLISH, scene="workspace_files", effect="workspace_write",
                   timeout_seconds=60.0, max_input_bytes=2048, max_output_bytes=4096),
        stage,
    )

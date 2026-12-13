"""Scoped bindings for the single Harness Tool Registry."""

import json
from functools import partial
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.workspace.services.files import RESULT_BYTES, WorkspaceError

from app.tools.services.tool_registry import (
    ToolDefinition,
    ToolPolicy,
    require_executor,
)

READ_PAGE_BYTES = 16 * 1024
WORKSPACE_READ = "workspace:read"
WORKSPACE_WRITE = "workspace:write"
WORKSPACE_OPERATIONS = (
    "list_files",
    "read_file",
    "write_file",
    "edit_file",
    "search_files",
    "copy_file",
)


class WorkspaceArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ListFiles(WorkspaceArgs):
    path: str = Field(default="", max_length=1024)
    recursive: bool = False
    limit: int = Field(default=50, ge=1, le=200)
    after: str | None = Field(default=None, max_length=1024)


class ReadFile(WorkspaceArgs):
    path: str = Field(min_length=1, max_length=1024)
    offset: int = Field(default=1, ge=1, le=1_000_000)
    limit: int = Field(default=100, ge=1, le=2000)
    column: int = Field(default=0, ge=0, le=RESULT_BYTES)


class WriteFile(WorkspaceArgs):
    path: str = Field(min_length=1, max_length=1024)
    content: str
    overwrite: bool = False
    expected: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class EditFile(WorkspaceArgs):
    path: str = Field(min_length=1, max_length=1024)
    old_text: str = Field(min_length=1)
    new_text: str
    expected: str = Field(pattern=r"^[a-f0-9]{64}$")


class SearchFiles(WorkspaceArgs):
    path: str = Field(default="", max_length=1024)
    query: str = Field(min_length=1, max_length=1024)
    mode: Literal["name", "text"] = "text"
    pattern: str = Field(default="*", max_length=255)


class CopyFile(WorkspaceArgs):
    source: str = Field(min_length=1, max_length=1024)
    destination: str = Field(min_length=1, max_length=1024)


class WorkspaceResult(WorkspaceArgs):
    data: dict | str


def fit_read_page(result, query, result_budget):
    limit = min(READ_PAGE_BYTES, result_budget - 16)  # Same UTF-8 estimate as the executor.
    if len(WorkspaceResult(data=result).model_dump_json().encode()) <= limit:
        return result
    projected = {**result, "lines": [], "next": {"offset": 1_000_000, "column": RESULT_BYTES}}
    remaining = limit - len(WorkspaceResult(data=projected).model_dump_json().encode())
    for row in result["lines"]:
        separator = bool(projected["lines"])
        row_size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
        if separator + row_size <= remaining:
            projected["lines"].append(row)
            remaining -= separator + row_size
            continue
        column = query.column if row["line"] == query.offset else 0
        text = row["text"]
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            candidate = {**row, "text": text[:middle]}
            size = len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode())
            if separator + size <= remaining:
                low = middle
            else:
                high = middle - 1
        if low:
            prefix = text[:low]
            projected["lines"].append({**row, "text": prefix})
            column += len(prefix.encode())
        if not projected["lines"]:
            raise WorkspaceError("context_budget_exceeded")
        projected["next"] = {"offset": row["line"], "column": column}
        return projected
    raise WorkspaceError("context_budget_exceeded")


async def execute_files(service, operation, scope, query, *, execution, result_budget):
    args = query.model_dump()
    if operation == "write":
        args["content"] = args["content"].encode()
    if operation == "read":
        if result_budget < 232:
            raise WorkspaceError("context_budget_exceeded")
        # Fetch a bounded byte page, then account for actual JSON framing and escapes.
        args["byte_budget"] = min(READ_PAGE_BYTES, result_budget - 160)
    if operation == "read" and args["path"].startswith("parent:"):
        result = await service.read_delegated(scope, execution.run_id, execution.run_generation, **args)
    else:
        result = await service.request(
            scope, execution.run_id, execution.run_generation, operation, **args
        )
    if operation == "read":
        result = fit_read_page(result, query, result_budget)
    if operation == "list":
        while len(json.dumps({"data": result}, ensure_ascii=False).encode()) + 16 > result_budget:
            entries = result["entries"]
            if len(entries) <= 1:
                raise WorkspaceError("context_budget_exceeded")
            entries.pop()
            result.update(truncated=True, next_after=entries[-1]["path"])
    return {"data": result}


def workspace_tools(service):
    tools = (
        ("list_files", "list", ListFiles, "列出当前 Workspace 的文件和目录。", False),
        (
            "read_file",
            "read",
            ReadFile,
            "按行读取当前 Workspace 文件或本任务 result: 引用，子任务可读取显式获准的 parent: 引用。续读应使用返回的行号和列。",
            False,
        ),
        (
            "write_file",
            "write",
            WriteFile,
            "写入 work 或 outputs 中的文本文件。默认不覆盖。已有文件要求当前 SHA-256。",
            True,
        ),
        (
            "edit_file",
            "edit",
            EditFile,
            "按现有 SHA-256 和唯一匹配文本修改 work 或 outputs 中的文件。",
            True,
        ),
        (
            "search_files",
            "search",
            SearchFiles,
            "在当前 Workspace 搜索文件名或文本。",
            False,
        ),
        (
            "copy_file",
            "copy",
            CopyFile,
            "复制本任务中的常规文件到 work 或 outputs，拒绝覆盖。",
            True,
        ),
    )
    return [
        ToolDefinition(
            StructuredTool.from_function(
                coroutine=require_executor,
                name=name,
                description=description,
                args_schema=schema,
            ),
            WorkspaceResult,
            ToolPolicy(
                permission=WORKSPACE_WRITE if write else WORKSPACE_READ,
                scene="workspace_files",
                timeout_seconds=35.0,
                effect="workspace_write" if write else "read_only",
                harness_read_only=not write,
                max_input_bytes=4096,
                max_output_bytes=READ_PAGE_BYTES if operation == "read" else 32 * 1024**2,
            ),
            partial(execute_files, service, operation),
        )
        for name, operation, schema, description, write in tools
    ]

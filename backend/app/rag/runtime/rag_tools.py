import asyncio
import json
from uuid import UUID

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select, tuple_

from app.conversation.repositories.conversation_repository import require_owner
from app.core.agent_run_state import AgentRunStatus, RunProtocol
from app.core.exceptions import ChatRunError
from app.harness.repositories.agent_run_repository import get_run
from app.rag.models.knowledge_base import KnowledgeBase
from app.rag.repositories.knowledge_base_repository import readable_by
from app.rag.schemas.citation import CitationTarget
from app.rag.schemas.run_scope import RagScope
from app.rag.services.rag_outbound_citations import annotate_projection
from app.rag.services.recall import RecallAccessDenied, RecallInputInvalid, RecallRangeTooLarge
from app.rag.services.retrieval import EvidenceBudget
from app.rag.runtime.identity import RagDataError, RagUnavailable, canonical_json
from app.tools.services.tool_registry import ToolDefinition, ToolPolicy, require_executor


RAG_READ = "rag:read"
LIST_KNOWLEDGE_BASES = "list_knowledge_bases"
SEARCH_KNOWLEDGE_BASE = "search_knowledge_base"


class ListArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: str | None = Field(default=None, max_length=100)
    limit: int = Field(default=20, ge=1, le=100)
    after: str | None = Field(default=None, max_length=36)


class LibraryItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    knowledge_base_id: str
    name: str
    description: str | None


class ListResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    libraries: list[LibraryItem]
    truncated: bool
    next_after: str | None = None


class SearchArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=1, max_length=16 * 1024)
    knowledge_base_id: str | None = None
    document_id: str | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        if self.document_id and not self.knowledge_base_id:
            raise ValueError("限定文档必须指定知识库")
        for value in (self.knowledge_base_id, self.document_id):
            if value is not None:
                UUID(value)
        return self


class SearchResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    evidence: dict
    citation_targets: dict[str, CitationTarget] = Field(default_factory=dict)


async def trusted_run_scope(db, scope, execution):
    await require_owner(db, scope)
    run = await get_run(db, scope, run_id=execution.run_id, include_children=True)
    now = await db.scalar(select(func.clock_timestamp()))
    if (run is None or run.protocol_version != RunProtocol.HARNESS or run.status != AgentRunStatus.RUNNING or run.generation != execution.run_generation
            or run.lease_expires_at is None or run.lease_expires_at <= now or run.rag_scope is None):
        raise ChatRunError("rag_scope_denied", "当前 Run 无可信知识库检索资格", 403)
    config = RagScope.model_validate(run.rag_scope)
    if run.parent_run_id is not None:
        parent = await get_run(db, scope, run_id=run.parent_run_id)
        if (parent is None or parent.parent_run_id is not None or parent.rag_scope is None
                or parent.protocol_version != RunProtocol.HARNESS
                or parent.status not in {AgentRunStatus.RUNNING, AgentRunStatus.WAITING}
                or (parent.status == AgentRunStatus.RUNNING and (parent.lease_expires_at is None or parent.lease_expires_at <= now))):
            raise ChatRunError("rag_scope_denied", "当前子 Run 无有效父级检索范围", 403)
        config = config.intersect(RagScope.model_validate(parent.rag_scope))
    if config.mode == "off":
        raise ChatRunError("rag_scope_denied", "当前 Run 已关闭知识库检索", 403)
    return run, config


async def trusted_scope(db, scope, execution):
    _, config = await trusted_run_scope(db, scope, execution)
    return config


def rag_tools(sessions, binding, models=None):
    def counter(run):
        if models is None:
            # Isolated contract tests and the byte-level conservative bound.
            return lambda text: len(text.encode("utf-8"))
        entry = models.get_entry(run.model_id)
        if entry.model is None or not entry.supports_rag_context:
            raise ChatRunError("rag_scope_denied", "当前 Run 的模型无法消费知识库证据", 403)
        return entry.estimate_tokens

    async def list_libraries(scope, _query, *, execution, result_budget):
        async with sessions.begin() as db:
            run, config = await trusted_run_scope(db, scope, execution)
            statement = select(KnowledgeBase.id, KnowledgeBase.name, KnowledgeBase.description).where(*readable_by(scope.user_id))
            if config.mode == "selected":
                statement = statement.where(KnowledgeBase.id.in_(config.knowledge_base_ids))
            if _query.name:
                statement = statement.where(KnowledgeBase.name.icontains(_query.name, autoescape=True))
            if _query.after:
                try:
                    cursor = UUID(_query.after)
                except ValueError as exc:
                    raise ChatRunError("invalid_list_cursor", "知识库游标无效", 422) from exc
                position = (await db.execute(statement.where(KnowledgeBase.id == cursor))).one_or_none()
                if position is None:
                    raise ChatRunError("invalid_list_cursor", "知识库游标已失效", 422)
                statement = statement.where(tuple_(KnowledgeBase.name, KnowledgeBase.id) > tuple_(position.name, cursor))
            rows = (await db.execute(statement.order_by(KnowledgeBase.name, KnowledgeBase.id).limit(_query.limit + 1))).all()
            count = counter(run)
            result = []
            for key, name, description in rows[:_query.limit]:
                item = LibraryItem(knowledge_base_id=str(key), name=name, description=description)
                candidate = ListResult(libraries=[*result, item], truncated=True, next_after=str(key))
                encoded = candidate.model_dump_json()
                if count(encoded) + 16 > result_budget or len(encoded.encode()) > 65536:
                    break
                result.append(item)
            if not result and rows:
                raise ChatRunError("rag_budget_insufficient", "本轮预算不足以返回知识库列表", 422)
            more = len(result) < len(rows)
            return ListResult(libraries=result, truncated=more,
                              next_after=result[-1].knowledge_base_id if more else None)

    async def search(scope, query, *, execution, result_budget):
        async with sessions.begin() as db:
            run, config = await trusted_run_scope(db, scope, execution)
        kb_id = UUID(query.knowledge_base_id) if query.knowledge_base_id else None
        document_id = UUID(query.document_id) if query.document_id else None
        allowed_ids = config.knowledge_base_ids if config.mode == "selected" else None
        if allowed_ids is not None and kb_id is not None and kb_id not in allowed_ids:
            raise ChatRunError("rag_scope_denied", "知识库超出已受理的检索范围", 403)
        tokens = min(binding.budget.token_limit, result_budget)
        if tokens < 256:
            return SearchResult(evidence={"status": "budget_insufficient", "hits": [], "parents": []})
        count = counter(run)
        # Evidence is serialized as the content string in a Chat Completions tool message.
        budget = EvidenceBudget(tokens, binding.budget.byte_limit,
            lambda text: max(count(text), count(json.dumps(text, ensure_ascii=False))),
            wrap=lambda evidence: {"evidence": evidence})
        try:
            result = await binding.service.search(scope.user_id, kb_id, query.query,
                document_id=document_id, deadline=asyncio.get_running_loop().time() + binding.request_seconds,
                budget=budget, knowledge_base_ids=allowed_ids)
        except RecallAccessDenied:
            raise ChatRunError("rag_scope_denied", "知识库或文档不可检索", 403) from None
        except (RecallInputInvalid, RecallRangeTooLarge):
            raise ChatRunError("rag_query_invalid", "请缩小检索问题或范围", 422) from None
        except TimeoutError:
            raise ChatRunError("rag_deadline", "知识库检索超时") from None
        except (RagDataError, RagUnavailable):
            raise ChatRunError("rag_unavailable", "知识库检索暂不可用") from None
        content = canonical_json({"evidence": result.model_dump(mode="json")}).decode()
        projected, aliases = annotate_projection(content, budget, lambda value: json.loads(value))
        async with sessions.begin() as db:
            latest_run, latest_scope = await trusted_run_scope(db, scope, execution)
            if latest_run.model_id != run.model_id or latest_scope != config:
                raise ChatRunError("rag_scope_denied", "检索期间 Run 模型或权限范围发生变化", 403)
        return SearchResult(evidence=json.loads(projected)["evidence"], citation_targets=aliases)

    def definition(name, description, args, result, execute, scene):
        return ToolDefinition(StructuredTool.from_function(coroutine=require_executor,
            name=name, description=description, args_schema=args), result,
            ToolPolicy(permission=RAG_READ, scene=scene, timeout_seconds=30.0,
                harness_read_only=True,
                max_input_bytes=(4 if name == LIST_KNOWLEDGE_BASES else 32) * 1024,
                max_output_bytes=(64 if name == LIST_KNOWLEDGE_BASES else 256) * 1024), execute)

    return [definition(LIST_KNOWLEDGE_BASES, "列出当前 Run 受理范围内目前可检索的知识库。",
                       ListArguments, ListResult, list_libraries, "rag_list"),
            definition(SEARCH_KNOWLEDGE_BASE, "检索当前 Run 授权范围。可指定知识库和文档；引用证据使用服务端 marker。",
                       SearchArguments, SearchResult, search, "rag_search")]

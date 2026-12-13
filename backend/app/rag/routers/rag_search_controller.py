import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import DBAPIError

from app.rag.routers.knowledge_base_controller import (
    CurrentUser,
    require_knowledge_bases,
    unavailable,
)
from app.rag.runtime.identity import RagDataError, RagUnavailable
from app.rag.runtime.inference_queue import WorkerBusy, WorkerDeadline
from app.rag.runtime.rerank import RerankPairTooLong
from app.rag.runtime.worker_ipc import WorkerProtocolError
from app.rag.schemas.search import SearchRequest
from app.rag.services.recall import (
    RecallAccessDenied,
    RecallInputInvalid,
    RecallRangeTooLarge,
)
from app.rag.services.retrieval import RetrievalResult, SearchBinding

router = APIRouter(
    prefix="/knowledge-bases",
    tags=["知识库检索"],
    dependencies=[Depends(require_knowledge_bases)],
)


@router.post("/{kb_id}/search", response_model=RetrievalResult)
async def search_knowledge_base(
    kb_id: UUID, body: SearchRequest, user: CurrentUser, request: Request
):
    binding = getattr(request.app.state, "rag_search", None)
    if not isinstance(binding, SearchBinding):
        raise HTTPException(
            503, detail={"code": "RAG_UNAVAILABLE", "message": "知识库检索暂不可用"}
        )
    # 用户只指定问题与可选文档。权限、期限、实际下游计数与阈值均来自服务端绑定。
    from pymilvus.exceptions import MilvusException

    deadline = asyncio.get_running_loop().time() + binding.request_seconds
    try:
        return await binding.service.search(
            user.id,
            kb_id,
            body.query,
            document_id=body.document_id,
            deadline=deadline,
            budget=binding.budget,
        )
    except RecallAccessDenied:
        raise unavailable() from None
    except RecallInputInvalid as error:
        raise HTTPException(
            422, detail={"code": "RAG_QUERY_INVALID", "message": str(error)}
        ) from None
    except RecallRangeTooLarge:
        raise HTTPException(
            422,
            detail={
                "code": "RAG_SCOPE_TOO_LARGE",
                "message": "检索范围过大，请指定文档",
            },
        ) from None
    except RerankPairTooLong:
        raise HTTPException(
            422,
            detail={
                "code": "RERANK_PAIR_TOO_LONG",
                "message": "精排输入过长，请缩短问题",
            },
        ) from None
    except WorkerBusy:
        raise HTTPException(
            503, detail={"code": "RAG_BUSY", "message": "检索队列暂时繁忙"}
        ) from None
    except (WorkerDeadline, TimeoutError):
        raise HTTPException(
            504, detail={"code": "RAG_DEADLINE", "message": "检索处理超时"}
        ) from None
    except (
        RagDataError,
        RagUnavailable,
        DBAPIError,
        MilvusException,
        WorkerProtocolError,
    ):
        raise HTTPException(
            503, detail={"code": "RAG_UNAVAILABLE", "message": "知识库检索暂不可用"}
        ) from None

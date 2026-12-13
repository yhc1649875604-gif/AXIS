from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.asset_errors import AssetNotFoundError
from app.conversation.schemas.content_blocks import ContentBlocksChatRequest
from app.conversation.services import content_block_service


@pytest.fixture
def db():
    """模拟数据库 Session，不连接真实 PostgreSQL。"""
    return MagicMock(spec=AsyncSession)


def make_request(*blocks):
    """构造经过 Pydantic 校验的多模态请求。"""
    return ContentBlocksChatRequest.model_validate({"content_blocks": list(blocks)})


@pytest.mark.asyncio
async def test_text_only(db, monkeypatch):
    """纯文本消息不需要查询 OSS 资源。"""

    mock = AsyncMock()
    monkeypatch.setattr(content_block_service, "get_ready_asset", mock)

    request = make_request({"type": "text", "text": "你好"})

    result = await content_block_service.prepare_user_content_blocks(
        db,
        user_id=1,
        request=request,
    )

    assert result == [{"type": "text", "text": "你好"}]
    mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("block_type", "mime_type"),
    [
        ("image", "image/png"),
        ("audio", "audio/mpeg"),
        ("video", "video/mp4"),
        ("file", "application/pdf"),
    ],
)
async def test_valid_asset(db, monkeypatch, block_type, mime_type):
    """已验证资源的类型匹配时，允许生成内容块。"""

    asset_id = uuid4()

    mock = AsyncMock(return_value=SimpleNamespace(mime_type=mime_type))
    monkeypatch.setattr(content_block_service, "get_ready_asset", mock)

    request = make_request({"type": block_type, "asset_id": str(asset_id)})

    result = await content_block_service.prepare_user_content_blocks(
        db,
        user_id=1,
        request=request,
    )

    assert result == [{"type": block_type, "asset_id": str(asset_id)}]

    # 资源归属及 ready 状态查询必须携带当前用户 ID。
    mock.assert_awaited_once_with(
        db,
        asset_id=asset_id,
        user_id=1,
    )


@pytest.mark.asyncio
async def test_unavailable_asset(db, monkeypatch):
    """资源不存在、不属于用户或未 ready 时拒绝引用。"""

    mock = AsyncMock(return_value=None)
    monkeypatch.setattr(content_block_service, "get_ready_asset", mock)

    request = make_request({"type": "image", "asset_id": str(uuid4())})

    with pytest.raises(AssetNotFoundError):
        await content_block_service.prepare_user_content_blocks(
            db,
            user_id=1,
            request=request,
        )


@pytest.mark.asyncio
async def test_mime_mismatch(db, monkeypatch):
    """不能把音频资源伪装成图片。"""

    mock = AsyncMock(return_value=SimpleNamespace(mime_type="audio/mpeg"))
    monkeypatch.setattr(content_block_service, "get_ready_asset", mock)

    request = make_request({"type": "image", "asset_id": str(uuid4())})

    with pytest.raises(AssetNotFoundError):
        await content_block_service.prepare_user_content_blocks(
            db,
            user_id=1,
            request=request,
        )


@pytest.mark.asyncio
async def test_duplicate_asset(db, monkeypatch):
    """同一资源重复引用时，仅查询数据库一次。"""

    asset_id = uuid4()

    mock = AsyncMock(return_value=SimpleNamespace(mime_type="image/png"))
    monkeypatch.setattr(content_block_service, "get_ready_asset", mock)

    request = make_request(
        {"type": "image", "asset_id": str(asset_id)},
        {"type": "image", "asset_id": str(asset_id)},
    )

    result = await content_block_service.prepare_user_content_blocks(
        db,
        user_id=1,
        request=request,
    )

    assert len(result) == 2
    mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_conflicting_asset_type(db, monkeypatch):
    """同一资源不允许在单条消息中声明为不同模态。"""

    asset_id = uuid4()

    mock = AsyncMock(return_value=SimpleNamespace(mime_type="image/png"))
    monkeypatch.setattr(content_block_service, "get_ready_asset", mock)

    request = make_request(
        {"type": "image", "asset_id": str(asset_id)},
        {"type": "video", "asset_id": str(asset_id)},
    )

    with pytest.raises(AssetNotFoundError):
        await content_block_service.prepare_user_content_blocks(
            db,
            user_id=1,
            request=request,
        )

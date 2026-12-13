from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.asset_errors import AssetNotFoundError
from app.assets.repositories.asset_repository import get_ready_asset
from app.conversation.schemas.content_blocks import (
    AssetBlockDto,
    ContentBlocksChatRequest,
)


def _mime_matches(block_type: str, mime_type: str) -> bool:
    """检查内容块类型与已验证资源的 MIME 类型是否一致。"""

    if block_type == "file":
        # 当前资源上传白名单中，普通文件仅支持 PDF。
        return mime_type == "application/pdf"

    return mime_type.startswith(f"{block_type}/")


async def prepare_user_content_blocks(
    db: AsyncSession,
    *,
    user_id: int,
    request: ContentBlocksChatRequest,
) -> list[dict[str, Any]]:
    """校验用户消息中的资源引用，并生成可持久化的内容块。"""

    # 避免同一条消息重复引用相同资源时反复查询数据库。
    checked_assets: dict[UUID, str] = {}

    for block in request.content_blocks:
        if not isinstance(block, AssetBlockDto):
            continue

        # 同一个资源不能在一条消息中声明为不同媒体类型。
        previous_type = checked_assets.get(block.asset_id)
        if previous_type is not None:
            if previous_type != block.type:
                raise AssetNotFoundError("资源类型不匹配或不可使用")
            continue

        # 复用现有 Repository：
        # 同时要求当前用户拥有资源，且已通过文件验证。
        asset = await get_ready_asset(
            db,
            asset_id=block.asset_id,
            user_id=user_id,
        )

        if asset is None:
            raise AssetNotFoundError("资源不存在或尚未通过验证")

        # 防止将音频资源伪装成图片等跨模态引用。
        if not _mime_matches(block.type, asset.mime_type or ""):
            raise AssetNotFoundError("资源类型不匹配或不可使用")

        checked_assets[block.asset_id] = block.type

    # Pydantic 官方 JSON 序列化能力：
    # 将 UUID 转换为字符串，避免 PostgreSQL JSONB 序列化失败。
    # 不保存 Base64、OSS URL 或临时签名。
    return request.model_dump(mode="json")["content_blocks"]

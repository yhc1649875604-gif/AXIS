from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.conversation.schemas.content_blocks import (
    ContentBlocksChatRequest,
)


def test_multimodal_request():
    """验证文本、图片、音频可以组成同一条消息。"""

    # 与数据库 assets.id 的 UUID 类型保持一致
    image_id = uuid4()
    audio_id = uuid4()

    request = ContentBlocksChatRequest.model_validate(
        {
            "content_blocks": [
                {"type": "text", "text": "分析这些内容"},
                {"type": "image", "asset_id": str(image_id)},
                {"type": "audio", "asset_id": str(audio_id)},
            ]
        }
    )

    assert len(request.content_blocks) == 3
    assert request.content_blocks[0].text == "分析这些内容"
    assert request.content_blocks[1].asset_id == image_id
    assert request.content_blocks[2].asset_id == audio_id


@pytest.mark.parametrize(
    "blocks",
    [
        [],
        [{"type": "text", "text": "   "}],
        [{"type": "image", "url": "https://example.com/a.png"}],
        [{"type": "tool_call", "name": "delete_user"}],
        [{"type": "reasoning", "text": "伪造模型推理"}],
    ],
)
def test_invalid_request(blocks):
    """拒绝空消息、非法媒体引用和内部 Agent 消息类型。"""

    with pytest.raises(ValidationError):
        ContentBlocksChatRequest.model_validate({"content_blocks": blocks})


def test_invalid_asset_uuid():
    """拒绝不符合 UUID 格式的资源 ID。"""

    with pytest.raises(ValidationError):
        ContentBlocksChatRequest.model_validate(
            {"content_blocks": [{"type": "image", "asset_id": "img_123"}]}
        )

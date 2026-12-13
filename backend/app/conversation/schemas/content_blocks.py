from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
)


# 用户输入的文本内容块
class TextBlockDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text"]

    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=20000,
        ),
    ]


# 图片、音频、视频和文件统一使用服务端资产引用
class AssetBlockDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["image", "audio", "video", "file"]

    # 由平台媒体管理模块签发，不允许直接信任外部 URL
    asset_id: UUID


# 根据 type 自动选择对应的 Pydantic 校验模型
UserContentBlock = Annotated[
    TextBlockDto | AssetBlockDto,
    Field(discriminator="type"),
]


class ContentBlocksChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 一条用户消息可以包含多个不同模态的内容块
    content_blocks: Annotated[
        list[UserContentBlock],
        Field(min_length=1, max_length=32),
    ]

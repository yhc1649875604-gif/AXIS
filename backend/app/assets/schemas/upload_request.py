from pydantic import BaseModel, ConfigDict, Field


class AssetUploadInitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 前端声明的文件 MIME 类型，服务端仍须校验
    mime_type: str = Field(
        min_length=3,
        max_length=255,
    )

    # 前端声明的文件大小，单位字节
    size_bytes: int = Field(gt=0)

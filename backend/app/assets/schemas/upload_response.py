from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class StsCredentialsResponse(BaseModel):
    access_key_id: str = Field(repr=False)
    access_key_secret: str = Field(repr=False)
    security_token: str = Field(repr=False)
    expiration: str


class AssetUploadInitResponse(BaseModel):
    asset_id: UUID
    bucket: str
    region: str
    object_key: str
    upload_expires_at: datetime
    credentials: StsCredentialsResponse


class AssetUploadCompleteResponse(BaseModel):
    asset_id: UUID
    status: Literal["verifying", "ready", "rejected"]


class AssetStatusResponse(BaseModel):
    asset_id: UUID
    status: Literal["pending", "verifying", "ready", "rejected", "expired"]
    verification_pending: bool
    reason: (
        Literal[
            "invalid_content",
            "object_changed",
            "unsupported_object",
            "verification_failed",
            "verification_interrupted",
        ]
        | None
    )

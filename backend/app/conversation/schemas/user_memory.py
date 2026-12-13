from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


KEY_POINTS_TOKENS = 2_000
CONTENT_TOKENS = 16_000
KEY_POINTS_BYTES = 16 * 1024
CONTENT_BYTES = 128 * 1024


class UserMemoryDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    key_points: str = Field(max_length=KEY_POINTS_BYTES)
    content: str = Field(max_length=CONTENT_BYTES)


class MemoryMaintenanceResult(UserMemoryDocument):
    changed: bool


class UserMemoryEdit(UserMemoryDocument):
    expected_generation: int = Field(ge=0)
    expected_updated_at: datetime | None = Field(strict=False)


class UserMemoryView(UserMemoryDocument):
    generation: int
    updated_at: datetime | None

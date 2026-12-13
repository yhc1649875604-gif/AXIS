from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=512)
    source_asset_id: UUID

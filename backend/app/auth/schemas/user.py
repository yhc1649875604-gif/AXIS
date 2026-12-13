from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, computed_field


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: EmailStr | None
    is_active: bool
    created_at: datetime

    @computed_field
    @property
    def user_id_str(self) -> str:
        return str(self.id)

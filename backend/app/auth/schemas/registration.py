from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, computed_field


class UserRegisterRequest(BaseModel):
    username: str = Field(
        min_length=3,
        max_length=32,
        pattern=r"^[a-z][a-z0-9_]{2,31}$",
    )

    password: str = Field(
        min_length=8,
        max_length=128,
    )

    email: EmailStr | None = None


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

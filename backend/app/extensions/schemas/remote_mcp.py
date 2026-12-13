from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

Revision = Annotated[int, Field(ge=1, lt=2**31 - 1, strict=True)]


class RemoteMCPSource(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    endpoint: str = Field(min_length=1, max_length=2048)
    auth: Literal["none", "api_key", "bearer", "oauth"]
    credential: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def check_auth(self):
        if self.auth in {"none", "oauth"}:
            if self.credential is not None:
                raise ValueError("当前方式不接受凭证")
            return self
        value = self.credential.get_secret_value() if self.credential else ""
        if not 0 < len(value) <= 8170 or not all(33 <= ord(char) < 127 for char in value):
            raise ValueError("远程认证材料格式无效")
        if value in self.name or value in self.endpoint:
            raise ValueError("连接配置不能包含认证材料")
        return self


class RemoteMCPReplacement(RemoteMCPSource):
    revision: Revision


class RemoteMCPSummary(BaseModel):
    id: UUID
    name: str
    endpoint: str
    auth: Literal["none", "api_key", "bearer", "oauth"]
    credential_present: bool
    enabled: bool
    validation_state: Literal["pending", "validating", "passed", "rejected"]
    validation_error: str | None
    tool_count: int
    revision: int


class RemoteMCPSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: Revision
    enabled: bool


class MCPAuthorizationStart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: Revision
    issuer: str = Field(min_length=1, max_length=2048)
    scopes: list[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9:._/-]{1,80}$")]] = Field(default_factory=list, max_length=12)


class MCPAuthorizationStatus(BaseModel):
    state: Literal["discovering", "authorize", "verifying", "complete", "failed"]
    auth_url: str | None = None

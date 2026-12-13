from base64 import urlsafe_b64decode, urlsafe_b64encode
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class DeviceMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class DeviceHello(DeviceMessage):
    type: Literal["hello"]
    access_token: str = Field(min_length=1, max_length=8192, repr=False)
    public_key: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    enroll: bool = False


class DeviceSignature(DeviceMessage):
    type: Literal["signature"]
    signature: str = Field(pattern=r"^[A-Za-z0-9_-]{86}$", repr=False)


class DeviceHeartbeat(DeviceMessage):
    type: Literal["heartbeat"]


def encode_base64(value: bytes) -> str:
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def decode_base64(value: str, size: int) -> bytes:
    result = urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(result) != size or encode_base64(result) != value:
        raise ValueError("invalid device proof encoding")
    return result

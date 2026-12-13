from dataclasses import dataclass
from time import monotonic
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

DEVICE_PREFIX = b"axis:p3-device:v1\0"


@dataclass(frozen=True)
class DeviceChallenge:
    user_id: int
    device_id: UUID
    nonce: bytes
    deadline: float

    def verify(self, *, user_id: int, public_key: bytes, signature: bytes) -> bool:
        """Caller takes the challenge only once and rechecks current device authorization."""
        if (
            self.user_id != user_id
            or monotonic() >= self.deadline
            or len(self.nonce) != 32
            or len(public_key) != 32
            or len(signature) != 64
        ):
            return False
        try:
            Ed25519PublicKey.from_public_bytes(public_key).verify(
                signature,
                DEVICE_PREFIX + str(self.device_id).encode("ascii") + self.nonce,
            )
        except (InvalidSignature, ValueError):
            return False
        return True

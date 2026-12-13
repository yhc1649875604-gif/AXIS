"""Authenticated at-rest storage for remote MCP authentication material."""

import json
import os
import re
from collections.abc import Mapping
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAX_CREDENTIAL_BYTES = 48 * 1024


class CredentialUnavailable(Exception):
    pass


class CredentialCipher:
    def __init__(self, current_key: str, keys: Mapping[str, bytes]):
        if current_key not in keys or any(
            not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", name) or len(key) != 32
            for name, key in keys.items()
        ):
            raise ValueError("扩展主密钥配置无效")
        self.current_key = current_key
        self.keys = {name: AESGCM(key) for name, key in keys.items()}

    @staticmethod
    def identity(user_id: int, extension_id: UUID, target: str, header: bytes) -> bytes:
        if user_id <= 0 or not target or len(target) > 2048:
            raise CredentialUnavailable("扩展凭证范围无效")
        return (
            header
            + json.dumps(
                ["axis.remote_mcp", user_id, str(extension_id), target],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )

    def seal(
        self, user_id: int, extension_id: UUID, target: str, credential: bytes
    ) -> bytes:
        if not 0 < len(credential) <= MAX_CREDENTIAL_BYTES:
            raise CredentialUnavailable("扩展凭证大小无效")
        key_name = self.current_key.encode("ascii")
        header = bytes([1, len(key_name)]) + key_name
        nonce = os.urandom(12)
        data = self.keys[self.current_key].encrypt(
            nonce,
            credential,
            self.identity(user_id, extension_id, target, header),
        )
        return header + nonce + data

    def open(
        self, user_id: int, extension_id: UUID, target: str, envelope: bytes
    ) -> bytes:
        if not 32 <= len(envelope) <= MAX_CREDENTIAL_BYTES + 46 or envelope[0] != 1:
            raise CredentialUnavailable("扩展凭证不可用")
        size = envelope[1]
        if not 1 <= size <= 16:
            raise CredentialUnavailable("扩展凭证不可用")
        header, body = envelope[: 2 + size], envelope[2 + size :]
        try:
            cipher = self.keys[header[2:].decode("ascii")]
            return cipher.decrypt(
                body[:12],
                body[12:],
                self.identity(user_id, extension_id, target, header),
            )
        except (InvalidTag, KeyError, ValueError):
            raise CredentialUnavailable("扩展凭证不可用") from None


def configured_mcp_cipher(value):
    try:
        raw = bytes.fromhex(value.get_secret_value())
        return CredentialCipher("v1", {"v1": raw})
    except ValueError:
        raise RuntimeError("远程 MCP 主密钥须为 32 字节十六进制配置") from None

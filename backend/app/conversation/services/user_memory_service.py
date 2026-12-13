import re

from sqlalchemy import func, select

from app.conversation.models.user_memory import UserMemory
from app.conversation.repositories.user_memory_repository import find_user_memory, lock_memory_user
from app.conversation.schemas.user_memory import (
    CONTENT_BYTES, CONTENT_TOKENS, KEY_POINTS_BYTES, KEY_POINTS_TOKENS, UserMemoryView,
)
from app.core.config import settings
from app.llm.services.deepseek_tokenizer import deepseek_token_counter
from app.core.exceptions import ChatRunError


CREDENTIAL_PATTERN = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    r"\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{24,}|AKIA[A-Z0-9]{16}|LTAI[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{30,})\b"
)


def validate_document(key_points, content, *, count_tokens=None):
    from app.harness.runtime.harness_model_request import known_model_secrets

    if count_tokens is None:
        path = settings.deepseek_tokenizer_path
        # 与 ModelEntry.estimate_tokens 一致。未提供可信词表时按 UTF-8 字节数保守估计。
        count_tokens = deepseek_token_counter(path) if path else lambda text: len(text.encode("utf-8"))
    if (len(key_points.encode("utf-8")) > KEY_POINTS_BYTES or len(content.encode("utf-8")) > CONTENT_BYTES
            or count_tokens(key_points) > KEY_POINTS_TOKENS or count_tokens(content) > CONTENT_TOKENS
            or (not content.strip() and key_points.strip())):
        raise ChatRunError("memory_content_limit", "记忆关键点或正文超出容量，或正文为空但关键点非空", 422)
    if "\x00" in key_points or "\x00" in content:
        raise ChatRunError("memory_content_invalid", "记忆包含非法字符", 422)
    if any(secret in key_points or secret in content for secret in known_model_secrets()) or CREDENTIAL_PATTERN.search(key_points + "\n" + content):
        raise ChatRunError("memory_contains_secret", "长期记忆不得保存凭证", 422)


def as_view(row):
    if row is None:
        return UserMemoryView(key_points="", content="", generation=0, updated_at=None)
    return UserMemoryView(key_points=row.key_points, content=row.content,
                          generation=row.generation, updated_at=row.updated_at)


async def read_user_memory(db, user_id):
    async with db.begin():
        await lock_memory_user(db, user_id)
        return as_view(await find_user_memory(db, user_id))


async def edit_user_memory(db, user_id, edit):
    validate_document(edit.key_points, edit.content)
    async with db.begin():
        await lock_memory_user(db, user_id)
        row = await find_user_memory(db, user_id)
        view = as_view(row)
        if (view.generation, view.updated_at) != (edit.expected_generation, edit.expected_updated_at):
            raise ChatRunError("memory_edit_conflict", "记忆已变化，请重新读取后再编辑", 409)
        if row is None:
            row = UserMemory(user_id=user_id, generation=0)
            db.add(row)
        row.key_points, row.content = edit.key_points, edit.content
        row.generation = view.generation + 1
        with db.no_autoflush:
            row.updated_at = await db.scalar(select(func.clock_timestamp()))
        await db.flush()
        return as_view(row)


async def require_memory_generation(db, user_id, expected):
    if expected is None:
        return None
    document = await find_user_memory(db, user_id)
    actual = document.generation if document is not None else 0
    if actual != expected:
        raise ChatRunError("memory_generation_changed", "长期记忆已手动修改或清除，请开启新任务", 409)
    return document

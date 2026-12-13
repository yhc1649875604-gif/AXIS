from sqlalchemy import func, select

from app.core.exceptions import ChatRunError
from app.harness.models.static_subagent import StaticSubagent
from app.harness.runtime.harness_model_request import known_model_secrets, sanitize_reference
from app.harness.schemas.subagent import StaticSubagentView


async def static_subagent(db, user_id, config_id, *, lock=False):
    statement = select(StaticSubagent).where(StaticSubagent.id == config_id, StaticSubagent.user_id == user_id)
    row = await db.scalar(statement.with_for_update() if lock else statement)
    if row is None:
        raise ChatRunError("subagent_not_found", "未找到当前用户的子 Agent 配置", 404)
    return row


async def list_static_subagents(db, user_id):
    async with db.begin():
        rows = await db.scalars(select(StaticSubagent).where(StaticSubagent.user_id == user_id)
                                .order_by(StaticSubagent.name, StaticSubagent.id))
        return [StaticSubagentView.model_validate(row) for row in rows]


async def save_static_subagent(db, user_id, config, models, *, config_id=None):
    values = config.model_dump(mode="json")
    if sanitize_reference(values, known_model_secrets()) != values or any(
        "\x00" in values[name] for name in ("name", "description", "system_prompt")
    ):
        raise ChatRunError("subagent_config_invalid", "子 Agent 配置含无效字符或受保护凭证", 422)
    if config.model_id is not None:
        try:
            entry = models.get_entry(config.model_id)
        except ValueError:
            raise ChatRunError("model_unavailable", "子 Agent 模型未注册", 422) from None
        if entry.model is None or entry.provider is None:
            raise ChatRunError("model_unavailable", "子 Agent 模型不可用", 422)
    async with db.begin():
        if config_id is None:
            row = StaticSubagent(user_id=user_id, **values)
            db.add(row)
        else:
            row = await static_subagent(db, user_id, config_id, lock=True)
            for name, value in values.items():
                setattr(row, name, value)
            row.updated_at = func.clock_timestamp()
        await db.flush()
        await db.refresh(row)
        return StaticSubagentView.model_validate(row)


async def delete_static_subagent(db, user_id, config_id):
    async with db.begin():
        await db.delete(await static_subagent(db, user_id, config_id, lock=True))

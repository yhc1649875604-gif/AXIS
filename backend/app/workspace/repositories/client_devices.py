from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.auth.models.user import User
from app.workspace.models.client_device import client_devices


async def find_device(db, user_id, public_key):
    return (await db.execute(select(client_devices).where(
        client_devices.c.user_id == user_id, client_devices.c.public_key == public_key,
    ))).one_or_none()


async def bind_device(db, user_id, device_id, key, display_name):
    await db.execute(insert(client_devices).values(
        id=device_id, user_id=user_id, public_key=key, display_name=display_name,
    ).on_conflict_do_nothing(index_elements=[client_devices.c.user_id, client_devices.c.public_key]))
    return await find_device(db, user_id, key)


async def authorized_device(db, user_id, device_id):
    return await db.scalar(select(client_devices.c.id).join(User, User.id == client_devices.c.user_id).where(
        client_devices.c.user_id == user_id, client_devices.c.id == device_id,
        client_devices.c.revoked_at.is_(None), User.is_active.is_(True),
    )) is not None


async def revoke_device(db, user_id, device_id):
    return await db.scalar(update(client_devices).where(
        client_devices.c.user_id == user_id, client_devices.c.id == device_id,
    ).values(revoked_at=func.coalesce(client_devices.c.revoked_at, func.clock_timestamp()))
        .returning(client_devices.c.id)) is not None

"""Access the reviewed P3 extension catalog without adding an ORM initializer."""

from sqlalchemy import LargeBinary, column, select, table
from sqlalchemy.dialects.postgresql import JSONB

user_extensions = table(
    "user_extensions",
    *(column(name) for name in (
        "id", "user_id", "kind", "name", "validation_state",
        "content_sha256", "enabled", "revision", "updated_at",
    )),
    column("credential_ciphertext", LargeBinary),
    column("config", JSONB),
    column("validation_report", JSONB(none_as_null=True)),
    schema="agent",
)


async def lock_active_revision(db, user_id, kind, extension_id, revision):
    """Serialize execution against changes to the same extension version."""
    return await db.scalar(select(user_extensions.c.id).where(
        user_extensions.c.user_id == user_id,
        user_extensions.c.kind == kind,
        user_extensions.c.id == extension_id,
        user_extensions.c.revision == revision,
        user_extensions.c.enabled.is_(True),
        user_extensions.c.validation_state == "passed",
    ).with_for_update(read=True)) is not None

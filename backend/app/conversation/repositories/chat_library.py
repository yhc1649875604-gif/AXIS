"""Read-only projections for the sidebar; never search raw tool or citation metadata."""

from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB

from app.conversation.models.conversation import Conversation
from app.conversation.models.conversation_project import ConversationProject
from app.conversation.models.message import Message
from app.conversation.repositories.message_repository import visible_timeline

PLACEHOLDERS = ("新的 AI 会话", "新聊天")
EMPTY_TIME = datetime(1970, 1, 1, tzinfo=UTC)


def public_text():
    parts = func.jsonb_array_elements(Message.content_blocks).table_valued("value")
    block = parts.c.value.cast(JSONB)
    return (
        select(func.string_agg(block["text"].astext, " "))
        .select_from(parts)
        .where(
            block["type"].astext == "text", func.jsonb_typeof(block["text"]) == "string"
        )
        .correlate(Message)
        .scalar_subquery()
    )


def visible_texts(timeline):
    return (
        select(
            timeline.c.conversation_id,
            Message.id,
            Message.role,
            func.greatest(timeline.c.consumed_time, timeline.c.round_time).label("at"),
            timeline.c.message_kind,
            public_text().label("body"),
        )
        .join_from(timeline, Message, Message.id == timeline.c.message_id)
        .subquery()
    )


def last_activity(timeline):
    return (
        select(
            timeline.c.conversation_id,
            func.max(
                func.greatest(timeline.c.round_time, timeline.c.consumed_time)
            ).label("at"),
        )
        .group_by(timeline.c.conversation_id)
        .subquery()
    )


async def library_page(db, user_id, params):
    timeline = visible_timeline(user_id, params.only_id)
    active = last_activity(timeline)
    at = func.coalesce(active.c.at, EMPTY_TIME)
    stmt = (
        select(
            Conversation, active.c.at, ConversationProject.name.label("project_name")
        )
        .outerjoin(active, active.c.conversation_id == Conversation.id)
        .outerjoin(
            ConversationProject,
            and_(
                ConversationProject.id == Conversation.project_id,
                ConversationProject.user_id == user_id,
            ),
        )
        .where(Conversation.user_id == user_id)
    )
    if params.only_id:
        stmt = stmt.where(Conversation.id == params.only_id)
    if params.candidates:
        stmt = stmt.where(
            Conversation.title.in_(PLACEHOLDERS), active.c.at.is_not(None)
        )
    if params.query:
        lines = visible_texts(timeline)
        position = func.strpos(func.lower(lines.c.body), func.lower(params.query))
        hits = (
            select(
                lines.c.conversation_id,
                lines.c.id.label("message_id"),
                func.substr(lines.c.body, func.greatest(1, position - 22), 110).label(
                    "snippet"
                ),
                func.row_number()
                .over(
                    partition_by=lines.c.conversation_id,
                    order_by=(lines.c.at.desc(), lines.c.id.desc()),
                )
                .label("rank"),
            )
            .where(position > 0)
            .subquery()
        )
        stmt = (
            stmt.add_columns(hits.c.message_id, hits.c.snippet)
            .outerjoin(
                hits, and_(hits.c.conversation_id == Conversation.id, hits.c.rank == 1)
            )
            .where(
                or_(
                    hits.c.message_id.is_not(None),
                    Conversation.title.icontains(params.query, autoescape=True),
                    ConversationProject.name.icontains(params.query, autoescape=True),
                )
            )
        )
    if params.after:
        stmt = stmt.where(
            tuple_(at, Conversation.id) < tuple_(params.after.at, params.after.id)
        )
    return (
        await db.execute(
            stmt.order_by(at.desc(), Conversation.id.desc()).limit(params.limit + 1)
        )
    ).all()


async def first_tasks(db, user_id, ids):
    if not ids:
        return {}
    lines = visible_texts(visible_timeline(user_id))
    body = func.btrim(
        func.regexp_replace(func.left(lines.c.body, 480), r"\s+", " ", "g")
    )
    query = (
        select(
            lines.c.conversation_id,
            lines.c.id,
            body.label("task"),
            func.row_number()
            .over(
                partition_by=lines.c.conversation_id, order_by=(lines.c.at, lines.c.id)
            )
            .label("rank"),
        )
        .where(
            lines.c.conversation_id.in_(ids),
            lines.c.role == "user",
            lines.c.message_kind == 0,
            body != "",
            ~body.op("~*")(
                r"^(好[的吧]?|嗯+|谢谢|继续|我授权了|已授权|确认|收到|ok)[。！!. ]*$"
            ),
        )
        .subquery()
    )
    return {
        row.conversation_id: row
        for row in (await db.execute(select(query).where(query.c.rank == 1))).all()
    }


async def naming_available(db):
    # An independently approved migration is required; never auto-create on a live DB.
    return (
        await db.scalar(select(func.to_regclass("agent.conversation_titles")))
        is not None
    )


async def naming_states(db, ids):
    from app.conversation.models.conversation_title import ConversationTitle

    if not ids:
        return {}
    rows = await db.scalars(
        select(ConversationTitle).where(ConversationTitle.conversation_id.in_(ids))
    )
    return {row.conversation_id: row for row in rows}

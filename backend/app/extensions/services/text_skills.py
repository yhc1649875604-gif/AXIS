"""Admission and revocation of bounded standalone SKILL.md documents."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from app.auth.models.user import User
from app.core.exceptions import ChatRunError
from app.extensions.runtime.skill_script import validate_scripts
from app.extensions.repositories.skill_storage import SkillStorage
from app.extensions.repositories.user_extensions import user_extensions as skills
from app.extensions.schemas.text_skill import SkillSource, SkillSummary
from app.extensions.services.skill_packages import asset_bytes, validate_package
from app.skills.services.skill_document import InvalidSkill


logger = logging.getLogger(__name__)


def summary(row):
    report = row.validation_report or {}
    return SkillSummary(
        id=row.id, name=row.name, description=report.get("description"),
        validation_error=report.get("error"), validation_state=row.validation_state,
        content_sha256=row.content_sha256, enabled=row.enabled, revision=row.revision,
    )


def source_package(source):
    if isinstance(source, SkillSource):
        return validate_package(source.directory, {"SKILL.md": source.document})
    if (source.archive is None) == (source.files is None):
        raise InvalidSkill("请选择技能文件夹或 ZIP")
    if source.files is not None:
        return validate_package(source.directory, source.files)
    raise InvalidSkill("ZIP 须通过隔离环境校验")


class TextSkills:
    def __init__(self, sessions, storage_root=None, *, sandbox=None):
        self.sessions = sessions
        self.sandbox = sandbox
        self.storage = SkillStorage(storage_root) if storage_root is not None else None

    @staticmethod
    def owned(user_id):
        return (skills.c.user_id == user_id, skills.c.kind == "skill")

    async def check_catalog(self):
        async with self.sessions() as db:
            await db.execute(select(skills).limit(0))

    async def list(self, user_id):
        async with self.sessions() as db:
            rows = (await db.execute(select(
                skills.c.id, skills.c.name, skills.c.validation_report, skills.c.validation_state,
                skills.c.content_sha256, skills.c.enabled, skills.c.revision,
            ).where(*self.owned(user_id)).order_by(skills.c.name))).all()
        return [summary(row) for row in rows]

    async def archive(self, directory, archive, user_id):
        if self.sandbox is None:
            raise InvalidSkill("ZIP 技能包需要可用的隔离校验环境")
        from app.extensions.runtime.skill_archive import validate_archive
        return await validate_archive(self.sandbox, user_id, directory, archive)

    async def put(self, user_id, source, *, skill_id=None):
        values = {"name": source.directory, "enabled": False, "content_sha256": None,
                  "validation_state": "rejected", "config": {}}
        package = None
        try:
            if not isinstance(source, SkillSource) and source.archive is not None and source.files is None:
                candidate = await self.archive(source.directory, source.archive, user_id)
            else:
                candidate = await asyncio.to_thread(source_package, source)
            if self.storage is None:
                if not isinstance(source, SkillSource):
                    raise InvalidSkill("技能文件存储尚未配置")
                config = {"format": "text", "document": source.document}
                if len(json.dumps(config, ensure_ascii=False).encode()) > 256_000:
                    raise InvalidSkill("SKILL.md 归档尺寸超出限制")
            else:
                config = {"format": "package", "storage_sha256": candidate.content_sha256}
            if candidate.scripts:
                if self.sandbox is None:
                    raise InvalidSkill("脚本技能需要可用的隔离校验环境")
                from app.sandbox.services.docker_environment import SandboxError

                try:
                    valid = await validate_scripts(self.sandbox, user_id, candidate.scripts)
                except (SandboxError, OSError):
                    raise InvalidSkill("脚本技能隔离校验环境不可用") from None
                if not valid:
                    raise InvalidSkill("脚本技能未通过隔离语法校验")
            package = candidate
            values.update(config=config, content_sha256=package.content_sha256,
                          validation_state="passed", validation_report={"description": package.main.metadata.description})
        except InvalidSkill as exc:
            values["validation_report"] = {"error": str(exc)}
        previous_storage = None
        try:
            async with self.sessions.begin() as db:
                await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
                if skill_id is None:
                    existing = (await db.execute(select(skills).where(
                        *self.owned(user_id), skills.c.name == source.directory,
                    ))).one_or_none()
                    if existing is not None:
                        if values["content_sha256"] and existing.content_sha256 == values["content_sha256"]:
                            return summary(existing)
                        raise ChatRunError("skill_name_exists", "同名技能已存在，请从列表中替换。")
                    count = await db.scalar(select(func.count()).select_from(skills).where(*self.owned(user_id)))
                    if count >= 50:
                        raise ChatRunError("skill_limit", "已达到 50 个技能的上限。")
                    command = insert(skills).values(id=uuid4(), user_id=user_id, kind="skill", **values)
                else:
                    previous_storage = await db.scalar(select(skills.c.config["storage_sha256"].astext).where(
                        *self.owned(user_id), skills.c.id == skill_id, skills.c.revision == source.revision,
                    ))
                    command = self.edit(user_id, skill_id, source.revision).values(**values)
                row = (await db.execute(command.returning(skills))).one_or_none()
                if row is None:
                    raise ChatRunError("skill_changed", "技能已更新或不存在，请刷新后重试。")
                if package is not None and self.storage is not None:
                    try:
                        await asyncio.to_thread(self.storage.put, user_id, package)
                    except (InvalidSkill, OSError):
                        raise ChatRunError("skill_storage_unavailable", "无法可靠保存已校验技能包。", 503) from None
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            raise ChatRunError("skill_name_exists", "同名技能已存在，请从列表中替换。") from None
        await self.drop_unreferenced(user_id, previous_storage)
        return summary(row)

    async def drop_unreferenced(self, user_id, digest):
        if self.storage is None or not digest:
            return
        try:
            async with self.sessions.begin() as db:
                await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
                used = await db.scalar(select(skills.c.id).where(
                    *self.owned(user_id), skills.c.config["storage_sha256"].astext == digest,
                ).limit(1))
                if used is None:
                    await asyncio.to_thread(self.storage.remove, user_id, digest)
        except (InvalidSkill, OSError):
            logger.warning("Skill package storage cleanup deferred")

    def edit(self, user_id, skill_id, revision):
        return update(skills).where(
            *self.owned(user_id), skills.c.id == skill_id, skills.c.revision == revision,
        ).values(revision=skills.c.revision + 1, updated_at=func.clock_timestamp())

    async def switch(self, user_id, skill_id, change):
        command = self.edit(user_id, skill_id, change.revision).values(enabled=change.enabled)
        if change.enabled:
            command = command.where(skills.c.validation_state == "passed")
        async with self.sessions.begin() as db:
            row = (await db.execute(command.returning(skills))).one_or_none()
            if row is not None and change.enabled:
                await self.load(user_id, row)
        if row is None:
            raise ChatRunError("skill_changed", "仅可启用当前已通过校验的技能，请刷新后重试。")
        return summary(row)

    async def remove(self, user_id, skill_id, revision):
        async with self.sessions.begin() as db:
            await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
            row = (await db.execute(delete(skills).where(
                *self.owned(user_id), skills.c.id == skill_id, skills.c.revision == revision,
            ).returning(skills.c.config))).one_or_none()
            if row is None:
                raise ChatRunError("skill_changed", "技能已更新或不存在，请刷新后重试。")
        await self.drop_unreferenced(user_id, row.config.get("storage_sha256"))

    async def reference(self, user_id, skill_id):
        async with self.sessions() as db:
            row = (await db.execute(select(skills.c.revision, skills.c.content_sha256).where(
                *self.owned(user_id), skills.c.id == skill_id, skills.c.enabled.is_(True),
                skills.c.validation_state == "passed",
            ))).one_or_none()
        if row is None:
            raise ChatRunError("skill_unavailable", "技能当前不可用。")
        return {"skill_id": str(skill_id), "revision": row.revision, "content_sha256": row.content_sha256}

    async def guidance(self, user_id, references):
        if not references:
            return []
        async with self.sessions() as db:
            rows = (await db.execute(select(skills).where(
                *self.owned(user_id), skills.c.enabled.is_(True), skills.c.validation_state == "passed",
                skills.c.id.in_(references),
            ))).all()
        by_id = {row.id: row for row in rows}
        documents = []
        for skill_id, (revision, digest) in references.items():
            row = by_id.get(skill_id)
            if row is None or (row.revision, row.content_sha256) != (revision, digest):
                raise ChatRunError("skill_changed", "当前任务加载的技能已变更，请开启新任务。")
            package = await self.load(user_id, row)
            documents.append(package.main)
        return documents

    async def load(self, user_id, row):
        try:
            if row.config.get("format") == "package" and self.storage is not None:
                if row.config.get("storage_sha256") != row.content_sha256:
                    raise InvalidSkill("技能存储引用与校验记录不一致")
                blob = await asyncio.to_thread(self.storage.read, user_id, row.content_sha256)
                files = json.loads(blob)
            else:
                files = {"SKILL.md": row.config["document"]}
            package = await asyncio.to_thread(validate_package, row.name, files)
            if package.content_sha256 != row.content_sha256:
                raise InvalidSkill("技能内容与校验记录不一致")
        except (InvalidSkill, KeyError, AttributeError, OSError, TypeError, ValueError, RecursionError):
            raise ChatRunError("skill_changed", "当前技能内容无法通过完整性校验。") from None
        return package

    @asynccontextmanager
    async def authorized_package(self, user_id, skill_id, revision, digest):
        async with self.sessions.begin() as db:
            row = (await db.execute(select(skills).where(
                *self.owned(user_id), skills.c.id == skill_id, skills.c.revision == revision,
                skills.c.content_sha256 == digest, skills.c.enabled.is_(True), skills.c.validation_state == "passed",
            ).with_for_update(read=True))).one_or_none()
            if row is None:
                raise ChatRunError("skill_changed", "指定技能已停用或发生变化。")
            yield await self.load(user_id, row)

    async def resource(self, user_id, skill_id, revision, digest, path):
        async with self.authorized_package(user_id, skill_id, revision, digest) as package:
            if path is None:
                return sorted(path for path in package.files if path != "SKILL.md")
            if path not in package.files or path == "SKILL.md" or path in package.scripts:
                raise ChatRunError("skill_resource_not_found", "该技能资源不可用。", 404)
            content = package.files[path]
            return asset_bytes(content) if isinstance(content, dict) else content

    @asynccontextmanager
    async def command(self, user_id, script):
        try:
            skill_id = UUID(script.skill_id)
        except ValueError:
            raise ChatRunError("skill_unavailable", "技能标识无效。") from None
        async with self.authorized_package(user_id, skill_id, script.revision, script.content_sha256) as package:
            if script.path not in package.scripts:
                raise ChatRunError("skill_resource_not_found", "指定脚本无法执行。", 404)
            yield package

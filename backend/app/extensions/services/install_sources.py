"""Resolve only bytes from the user's current Workspace or an immutable public commit."""

import base64
from hashlib import sha256
from pathlib import PurePosixPath

from app.core.exceptions import ChatRunError
from app.extensions.runtime.skill_archive import validate_archive
from app.extensions.schemas.install_source import GitHubSource
from app.extensions.schemas.python_tool import PythonToolSource
from app.extensions.schemas.text_skill import SkillBundle, SkillSource
from app.extensions.services.skill_packages import package_path
from app.skills.services.skill_document import InvalidSkill
from app.workspace.services.files import WorkspaceError, relative_parts


def unavailable():
    return ChatRunError('extension_source_unavailable', '扩展来源不在本任务授权范围内，或固定内容已变化。', 422)


class InstallSources:
    def __init__(self, workspace, downloads, sandbox):
        self.workspace, self.downloads, self.sandbox = workspace, downloads, sandbox

    async def github(self, ref, scope, run_id):
        if self.downloads is None or self.sandbox is None:
            raise unavailable()
        package_path(ref.directory)
        target = f'https://codeload.github.com/{ref.repository.lower()}/zip/{ref.commit}'
        from app.sandbox.services.docker_environment import SandboxError

        try:
            archive = await self.downloads.run('github', target, scope.user_id, run_id)
        except SandboxError:
            raise unavailable() from None
        if not isinstance(archive, str) or len(archive) > (16 * 1024**2 * 4 // 3 + 4):
            raise unavailable()
        return archive

    async def local(self, ref, scope, run_id, generation, limit):
        if self.workspace is None:
            raise unavailable()
        relative_parts(ref.path)
        data = await self.workspace.request(scope, run_id, generation, 'read_source', path=ref.path, limit=limit)
        content = base64.b64decode(data, validate=True)
        if len(content) > limit or sha256(content).hexdigest() != ref.sha256:
            raise unavailable()
        return content

    async def resolve(self, query, scope, run_id, generation, *, skill):
        ref = query.source_ref
        params = query.model_dump(exclude={'source_ref'})
        try:
            if ref is None:
                return SkillSource.model_validate(params) if skill else PythonToolSource.model_validate(params)
            if skill and isinstance(ref, GitHubSource):
                archive = await self.github(ref, scope, run_id)
                candidate = await validate_archive(self.sandbox, scope.user_id, query.directory, archive,
                                                   subtree=ref.directory)
                if candidate.content_sha256 != ref.sha256:
                    raise unavailable()
                return SkillBundle(directory=query.directory, files=candidate.files)
            if skill:
                content = await self.local(ref, scope, run_id, generation, 512 * 1024)
                if PurePosixPath(ref.path).suffix.lower() == '.zip':
                    return SkillBundle(directory=query.directory, archive=base64.b64encode(content).decode())
                return SkillSource(directory=query.directory, document=content.decode('utf-8'))
            if isinstance(ref, GitHubSource):
                archive = await self.github(ref, scope, run_id)
                content = await self.python_source(scope, ref, archive)
            else:
                content = await self.local(ref, scope, run_id, generation, 65536)
            return PythonToolSource.model_validate({**params, 'source': content.decode('utf-8')})
        except (WorkspaceError, OSError, InvalidSkill, ValueError):
            raise unavailable() from None

    async def python_source(self, scope, ref, archive):
        from app.extensions.runtime.skill_archive import isolate_archive

        content = await isolate_archive(self.sandbox, scope.user_id, 'python-tool', archive, subtree=ref.directory,
                                        python_source=True)
        if not 0 < len(content) <= 65536 or sha256(content).hexdigest() != ref.sha256:
            raise unavailable()
        return content

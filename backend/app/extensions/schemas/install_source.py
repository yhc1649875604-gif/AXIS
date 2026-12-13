"""Immutable references accepted by the chat-driven extension tools."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.extensions.schemas.python_tool import PythonToolSource
from app.extensions.schemas.text_skill import SkillSource

Digest = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]


class WorkspaceSource(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    kind: Literal['workspace']
    path: str = Field(min_length=1, max_length=360)
    sha256: Digest


class GitHubSource(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    kind: Literal['github']
    repository: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,69}/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$')
    commit: str = Field(pattern=r'^[0-9a-f]{40}$')
    directory: str = Field(min_length=1, max_length=360)
    sha256: Digest


SourceRef = Annotated[WorkspaceSource | GitHubSource, Field(discriminator='kind')]


class SkillInstall(SkillSource):
    document: str | None = Field(default=None, min_length=1, max_length=131072, repr=False)
    source_ref: SourceRef | None = None

    @model_validator(mode='after')
    def one_source(self):
        if (self.document is None) == (self.source_ref is None):
            raise ValueError('请选择一个技能安装来源')
        return self


class ToolInstall(PythonToolSource):
    source: str | None = Field(default=None, min_length=1, max_length=65536, repr=False)
    source_ref: SourceRef | None = None

    @model_validator(mode='after')
    def one_source(self):
        if (self.source is None) == (self.source_ref is None):
            raise ValueError('请选择一个 Python 工具安装来源')
        return self

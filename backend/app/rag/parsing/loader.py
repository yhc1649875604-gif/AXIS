import csv
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from importlib.metadata import version
from pathlib import Path

from app.core.asset_policy import RAG_UPLOAD_RULES
from app.rag.runtime.identity import RagDataError, digest, file_digest
from app.rag.parsing.canonical import (
    CanonicalDocument,
    Element,
    OcrObservation,
    Relation,
    location_index,
)
from app.rag.parsing.relations import resolve_relations
from app.rag.parsing.text_loaders import (
    ParseRejected,
    load_delimited,
    load_markdown,
    load_txt,
)
from app.assets.services.asset_validator import InvalidAssetContent


@dataclass(frozen=True)
class ParsedContent:
    elements: tuple[Element, ...]
    relations: tuple[Relation, ...] = ()
    warnings: tuple[str, ...] = ()
    needs_review: bool = False
    ocr_observations: tuple[OcrObservation, ...] = ()


@dataclass(frozen=True)
class Loader:
    source_type: str
    name: str
    version: str
    parse: Callable[[Path], ParsedContent]
    options: dict = field(default_factory=dict)


def _text_content(parser, path):
    return ParsedContent(tuple(parser(path)))


def text_loaders():
    loaders = {
        "text/plain": ("txt", "python-text", "1", load_txt),
        "text/markdown": (
            "markdown",
            "markdown-it-py",
            version("markdown-it-py"),
            load_markdown,
        ),
        "text/csv": ("csv", "python-csv", "1", partial(load_delimited, delimiter=",")),
        "text/tab-separated-values": (
            "tsv",
            "python-csv",
            "1",
            partial(load_delimited, delimiter="\t"),
        ),
    }
    return {
        mime: Loader(source_type, name, revision, partial(_text_content, parser))
        for mime, (source_type, name, revision, parser) in loaders.items()
    }


class LoaderRegistry:
    def __init__(self, loaders: dict[str, Loader], *, config_version: str):
        if (
            not loaders
            or not loaders.keys() <= RAG_UPLOAD_RULES.keys()
            or not config_version
        ):
            raise ValueError("Loader 必须与已验原件白名单和版本配置匹配")
        self._loaders = loaders.copy()
        self.config_version = config_version
        self.config_sha256 = digest(
            {
                "version": config_version,
                "loaders": {
                    mime: [
                        loader.source_type,
                        loader.name,
                        loader.version,
                        loader.options,
                    ]
                    for mime, loader in self._loaders.items()
                },
            }
        )

    def parse(self, path, plan) -> CanonicalDocument:
        # 格式取已验资产的 MIME。
        loader = self._loaders.get(plan.source.mime_type)
        if loader is None:
            raise ParseRejected("source_format_unavailable")
        max_size = RAG_UPLOAD_RULES[plan.source.mime_type][1]
        source_size = path.stat().st_size
        if not 0 < source_size <= max_size or source_size != plan.source.size_bytes:
            raise RagDataError("待解析原文件字节长度发生变化")
        if file_digest(path) != plan.source.sha256:
            raise RagDataError("待解析原文件摘要与受理时不一致")
        try:
            result = loader.parse(path)
            relations, notices, critical = resolve_relations(
                result.elements, result.relations
            )
            result = ParsedContent(
                result.elements,
                relations,
                tuple(sorted(set(result.warnings + notices))),
                result.needs_review or critical,
                result.ocr_observations,
            )
            status = "needs_review" if result.needs_review else "parsed"
            if not result.elements:
                status = "failed"
                result = ParsedContent(
                    (), warnings=(*result.warnings, "no_usable_elements")
                )
        except (InvalidAssetContent, UnicodeError, csv.Error):
            status = "failed"
            result = ParsedContent((), warnings=("malformed_source",))
        except ParseRejected as exc:
            status = "failed"
            result = ParsedContent((), warnings=(str(exc),))

        return CanonicalDocument(
            document_id=plan.document_id,
            document_version_id=plan.document_version_id,
            source_asset_id=plan.source.id,
            source_sha256=plan.source.sha256,
            source_type=loader.source_type,
            parser_name=loader.name,
            parser_version=loader.version,
            parser_config_version=self.config_version,
            parser_config_sha256=self.config_sha256,
            ocr_model_sha256=loader.options.get("local_models_sha256"),
            ocr_observations=result.ocr_observations,
            status=status,
            elements=result.elements,
            element_relations=result.relations,
            warnings=result.warnings,
            element_index={
                item.element_id: i for i, item in enumerate(result.elements)
            },
            location_index=location_index(result.elements),
        )

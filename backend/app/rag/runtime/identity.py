import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.rag.runtime import text
from app.core.rag_settings import Digest, ManifestPin

MAX_LENGTH = Annotated[int, Field(ge=1, le=text.ARCH_MAX_TOKENS)]


class RagUnavailable(RuntimeError):
    """仅携带可写入日志的固定故障代码。"""


class RagDataError(RuntimeError):
    """来源、分块或向量内容与预期身份不一致。"""


@dataclass(frozen=True)
class DocumentScope:
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID

    @property
    def execution_identity(self) -> str:
        # 保持现有版本锁的键，避免更新前后的 Worker 同时操作一个版本。
        return f"rag/daily/{self.knowledge_base_id}/{self.document_id}/{self.document_version_id}"


def canonical_json(data) -> bytes:
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def digest(data) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def model_snapshot(
    path: Path, kind: Literal["embedding", "reranker"]
) -> dict[str, str]:
    weights = {"pytorch_model.bin", "model.safetensors"}
    required = {"config.json", "tokenizer.json", "tokenizer_config.json"}
    if kind == "embedding":
        required.update(("sparse_linear.pt", "colbert_linear.pt"))
    try:
        # 固定本地模型根目录和 pooling 配置。教程图片、模型卡不影响推理身份。
        files = {
            file.name: file
            for file in path.iterdir()
            if file.is_file()
            and file.suffix in {".json", ".model", ".bin", ".pt", ".safetensors"}
        }
        files.update(
            {
                f"1_Pooling/{file.name}": file
                for file in (path / "1_Pooling").glob("*.json")
                if file.is_file()
            }
        )
        if not required <= files.keys() or not weights & files.keys():
            raise RagUnavailable(f"{kind}_files_missing")
        return {name: file_digest(file) for name, file in sorted(files.items())}
    except OSError:
        raise RagUnavailable(f"{kind}_files_unreadable") from None


def tokenizer_identity(tokenizer) -> dict:
    # backend JSON 含词表、归一化及 post_processor。禁止只按 tokenizer 名称比对。
    return {
        "backend_sha256": digest(json.loads(tokenizer.backend_tokenizer.to_str())),
        "vocab_size": len(tokenizer),
        "special_ids": list(tokenizer.all_special_ids),
        "pad_id": tokenizer.pad_token_id,
        "bos_id": tokenizer.bos_token_id,
        "eos_id": tokenizer.eos_token_id,
        "padding_side": tokenizer.padding_side,
        "truncation_side": tokenizer.truncation_side,
    }


class CollectionIdentity(BaseModel):
    model_config = ConfigDict(frozen=True)
    endpoint_sha256: Digest
    database: str = Field(min_length=1)
    collection_id: int = Field(gt=0)
    created_timestamp: int = Field(gt=0)


class ModelEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)
    model_files: dict[str, Digest] = Field(min_length=1)
    tokenizer: dict = Field(min_length=1)
    device: str = Field(min_length=1)
    precision: Literal["float32"]


class EmbeddingManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1]
    model: Literal["BAAI/bge-m3"]
    evidence: ModelEvidence
    collection: CollectionIdentity
    document_limit: MAX_LENGTH
    query_limit: Annotated[int, Field(ge=1, le=text.QUERY_MAX_TOKENS)]
    text_template: Literal[text.TEXT_TEMPLATE]
    query_template: Literal[text.QUERY_TEMPLATE]
    vector_contract: Literal["cls-dense1024-float32-l2-sparse-positive-raw-v1"]


class RerankerManifest(BaseModel):
    model_config = ConfigDict(frozen=True)
    version: Literal[1]
    model: Literal["BAAI/bge-reranker-v2-m3"]
    evidence: ModelEvidence
    verified_pair_limit: MAX_LENGTH
    resource_pair_limit: MAX_LENGTH
    query_limit: Annotated[int, Field(ge=1, le=text.QUERY_MAX_TOKENS)]
    special_tokens: Literal[4]
    text_template: Literal[text.TEXT_TEMPLATE]
    pair_template: Literal[text.PAIR_TEMPLATE]
    scoring: Literal["raw-logit-sigmoid-once-v1"]

    def budget(self) -> text.RerankBudget:
        return text.RerankBudget(
            min(self.verified_pair_limit, self.resource_pair_limit), self.query_limit
        )


def load_manifest(pin: ManifestPin | None, model, base_dir: Path):
    kind = "embedding" if model is EmbeddingManifest else "reranker"
    if pin is None:
        raise RagUnavailable(f"{kind}_manifest_missing")
    try:
        # 校验部署配置固定的模型及集合绑定。
        raw = (base_dir / pin.path).read_bytes()
        data = json.loads(raw)
        encoded = canonical_json(data)
        if hashlib.sha256(encoded).hexdigest() != pin.sha256:
            raise RagUnavailable(f"{kind}_manifest_digest")
        manifest = model.model_validate(data)
        if isinstance(manifest, RerankerManifest):
            manifest.budget()
        return manifest
    except (OSError, ValueError, TypeError):
        raise RagUnavailable(f"{kind}_manifest_invalid") from None


def bound_tokenizer(path: Path, manifest: EmbeddingManifest | RerankerManifest):
    tokenizer = local_tokenizer(path)
    if tokenizer_identity(tokenizer) != manifest.evidence.tokenizer:
        raise RagUnavailable("model_tokenizer_mismatch")
    return tokenizer


def local_tokenizer(path: Path):
    from transformers import AutoTokenizer

    return AutoTokenizer.from_pretrained(
        path, local_files_only=True, trust_remote_code=False, use_fast=True
    )


def enforce_offline() -> None:
    # 模型与解析子进程使用本地依赖。审计钩子须在 import 模型 SDK 前安装。
    def deny_network(event, _args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("offline_probe_network_blocked")

    sys.addaudithook(deny_network)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"

from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
COLLECTION_NAME = "rag_chunks_v1"
RAG_DENSE_TOP = 50
RAG_SPARSE_TOP = 50
RAG_FUSION_TOP = 20
RAG_RERANK_TOP = 5
RAG_DENSE_SPARSE_WEIGHTS = (0.7, 0.3)
RAG_NPROBE = 16
RAG_THRESHOLD = 0.15
RAG_EVIDENCE_TOKENS = 6000
RAG_EVIDENCE_BYTES = 256 * 1024


class ManifestPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: Path
    sha256: Digest


class SourceOssCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    access_key_id: SecretStr
    access_key_secret: SecretStr


class ImportParserProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    python: Path
    models: Path
    config_version: str = Field(min_length=1)


class RetrievalProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    threshold: float = Field(default=RAG_THRESHOLD, ge=0, le=1)
    max_filter_bytes: int = Field(ge=65, le=65536)
    consumer_tokenizer_mode: Literal["huggingface", "dashscope-qwen-plus"] = (
        "huggingface"
    )
    consumer_tokenizer_path: Path | None = None
    consumer_tokenizer_sha256: Digest
    request_seconds: float = Field(gt=0, le=30, allow_inf_nan=False)
    evidence_tokens: int = Field(default=RAG_EVIDENCE_TOKENS, ge=1, le=262144)
    evidence_bytes: int = Field(default=RAG_EVIDENCE_BYTES, ge=1, le=256 * 1024)

    @model_validator(mode="after")
    def validate_tokenizer_mode(self):
        if (self.consumer_tokenizer_mode == "huggingface") != (
            self.consumer_tokenizer_path is not None
        ):
            raise ValueError("Tokenizer 模式与本地文件配置不一致")
        return self


class RemoteModelEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    url: str
    api_key: SecretStr | None = None
    model: str = Field(min_length=1, max_length=128)

    @field_validator("url")
    @classmethod
    def require_secure_url(cls, value):
        uri = urlsplit(value)
        if (
            uri.scheme != "https"
            or not uri.hostname
            or uri.username is not None
            or uri.password is not None
            or uri.query
            or uri.fragment
        ):
            raise ValueError("远程模型端点须为 HTTPS，凭证单独配置")
        return value


class RagSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: Literal["disabled", "development"] = "disabled"
    source_credentials: SourceOssCredentials | None = None
    source_upload_role_arn: str | None = None
    import_parser: ImportParserProfile | None = None
    retrieval_profile: RetrievalProfile | None = None
    model_socket: Path | None = None
    embedding_path: Path | None = None
    reranker_path: Path | None = None
    embedding_api: RemoteModelEndpoint | None = None
    reranker_api: RemoteModelEndpoint | None = None
    embedding_manifest: ManifestPin | None = None
    reranker_manifest: ManifestPin | None = None
    milvus_uri: str | None = None
    milvus_tls_ca_file: Path | None = None
    milvus_database: str | None = None
    milvus_token: SecretStr | None = None
    timeout_seconds: float = Field(default=5, gt=0, le=30)

    @field_validator("milvus_uri")
    @classmethod
    def validate_milvus_uri(cls, value):
        if value is not None:
            uri = urlsplit(value)
            if (
                uri.scheme not in {"http", "https"}
                or not uri.hostname
                or uri.username is not None
                or uri.password is not None
                or uri.query
                or uri.fragment
                or uri.path
            ):
                raise ValueError("Milvus URI 只允许服务地址，凭据须单独配置")
        return value

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.chat_context_policy import MemoryPolicy, ModelBudget
from app.core.rag_settings import RagSettings

# 获取项目根目录
BASE_DIR = Path(__file__).resolve().parents[2]


class WorkspaceSettings(BaseModel, frozen=True):
    ssh_host: str
    storage_root: str
    files_image: str


class SandboxSettings(BaseModel, frozen=True):
    ssh_host: str
    quota_root: str
    image_id: str
    namespace: str
    run_commands_enabled: bool = False
    download_enabled: bool = False
    download_public_ips: dict[str, str] = Field(default_factory=dict)
    wheelhouse_manifest: Path | None = None
    wheelhouse_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    volume_bytes: int
    volume_inodes: int
    disk_budget_bytes: int
    host_disk_reserve_bytes: int
    volume_slots: int
    cpus: float
    memory_bytes: int
    pids: int
    tmp_bytes: int
    execution_slots: int
    host_cpu_reserve: float = Field(gt=0)
    host_memory_reserve_bytes: int = Field(ge=256 * 1024**2)


class Settings(BaseSettings):
    # PostgreSQL 配置
    db_host: str
    db_port: int = 5432
    db_user: str
    db_password: SecretStr
    db_name: str
    dp_llm_api_key: str
    dp_llm_base_url: str
    dp_llm_model: str
    qw_llm_api_key: SecretStr
    qw_llm_base_url: str
    qw_llm_model: str
    jwt_secret_key: SecretStr
    jwt_issuer: str = "ai-agent-platform"
    jwt_audience: str = "ai-agent-api"
    harness_enabled: bool = False
    workspace: WorkspaceSettings | None = None
    sandbox: SandboxSettings | None = None
    text_skills_enabled: bool = False
    skill_storage_root: Path | None = None
    device_bridge_enabled: bool = False
    internal_artifact_capacity_bytes: int | None = Field(default=None, gt=0)
    artifact_delivery_enabled: bool = False
    remote_mcp_key: SecretStr | None = None
    mcp_oauth_callback_url: str | None = None
    chat_memory: MemoryPolicy = MemoryPolicy()
    chat_default_model_id: Literal["qwen", "deepseek", "qwen3.8-omni-flash"] = "qwen"
    summary_model_id: str = "qwen"
    session_summary_model_id: str | None = None
    run_summary_model_id: str | None = None
    memory_model_id: str = "qwen"
    chat_qwen_budget: ModelBudget = ModelBudget(context_tokens=1_000_000, output_tokens=4_096, safety_tokens=2_048)
    memory_qwen_budget: ModelBudget = ModelBudget(context_tokens=1_000_000, output_tokens=22_000)
    deepseek_tokenizer_path: Path | None = None
    memory_deepseek_budget: ModelBudget = ModelBudget(context_tokens=1_048_576, output_tokens=30_000)
    chat_deepseek_budget: ModelBudget = ModelBudget(context_tokens=1_048_576, output_tokens=8_192, safety_tokens=2_048)
    chat_omni_budget: ModelBudget = ModelBudget(context_tokens=1_000_000, output_tokens=4_096, safety_tokens=4_096)
    chat_media_enabled: bool = False
    chat_omni_model: str = "qwen3.8-omni-flash"
    # 阿里云 OSS 配置
    # OSS 配置
    oss_region: str
    oss_bucket: str
    oss_access_key_id: str
    oss_access_key_secret: SecretStr
    oss_upload_role_arn: str
    TAVILY_KEY: str

    rag: RagSettings = RagSettings()
    # 兼容现有本机配置。新部署通过 RAG__EMBEDDING_PATH 指定。
    bge_m3_model_path: Path | None = None

    # 指定环境配置文件
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_file_encoding="utf-8", env_nested_delimiter="__"
    )


settings = Settings()

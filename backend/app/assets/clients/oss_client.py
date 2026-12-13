import alibabacloud_oss_v2 as oss
import alibabacloud_oss_v2.aio as oss_aio

from app.core.config import settings


def create_oss_config() -> oss.config.Config:
    # 从项目统一配置中读取凭证
    credentials_provider = oss.credentials.StaticCredentialsProvider(
        access_key_id=settings.oss_access_key_id,
        access_key_secret=settings.oss_access_key_secret.get_secret_value(),
    )

    # 使用阿里云官方 SDK 配置
    config = oss.config.load_default()
    config.region = settings.oss_region
    config.credentials_provider = credentials_provider

    # 网络超时配置
    config.connect_timeout = 10
    config.readwrite_timeout = 20

    return config


def create_oss_client() -> oss_aio.AsyncClient:
    """初始化阿里云 OSS 异步客户端。"""
    return oss_aio.AsyncClient(create_oss_config())

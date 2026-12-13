import asyncio
import json
from dataclasses import dataclass, field
from uuid import uuid4

from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi.models import Config

from app.core.config import settings
from app.rag.runtime.deployment import development_target


@dataclass(frozen=True)
class StsUploadCredentials:
    """STS 临时上传凭证。敏感字段不参与默认 repr。"""

    access_key_id: str = field(repr=False)
    access_key_secret: str = field(repr=False)
    security_token: str = field(repr=False)
    expiration: str = ""


class StsService:
    """阿里云 STS 临时凭证签发服务。"""

    def _assume_role(self, request: AssumeRoleRequest):
        # STS SDK 的同步调用在工作线程执行
        scoped = request.role_arn != settings.oss_upload_role_arn
        use = settings.rag.source_credentials if scoped else None
        config = Config(
            access_key_id=use.access_key_id.get_secret_value()
            if use
            else settings.oss_access_key_id,
            access_key_secret=use.access_key_secret.get_secret_value()
            if use
            else settings.oss_access_key_secret.get_secret_value(),
            region_id=settings.oss_region,
            endpoint="sts.cn-hongkong.aliyuncs.com",
        )

        client = StsClient(config)
        return client.assume_role(request)

    async def issue_upload_credentials(
        self,
        *,
        object_key: str,
    ) -> StsUploadCredentials:
        """
        为指定 OSS 对象签发临时上传凭证。

        object_key 必须由经过鉴权的 AssetService
        从已登记资源生成，不得直接接收前端提供的路径。
        """

        # 仅接受平台的资源路径，避免传入其他 Bucket 路径
        if not object_key.startswith("assets/"):
            raise ValueError("不允许向指定资源目录以外签发上传权限")

        if ".." in object_key or "\\" in object_key:
            raise ValueError("非法 OSS 对象路径")

        # 每次签发都限定在指定的单个对象上
        policy = {
            "Version": "1",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["oss:PutObject"],
                    "Resource": [(f"acs:oss:*:*:{settings.oss_bucket}/{object_key}")],
                }
            ],
        }

        role_arn = settings.oss_upload_role_arn
        parts = object_key.split("/")
        if (
            settings.rag.mode == "development"
            and len(parts) == 5
            and parts[2:4] == ["rag", "daily"]
        ):
            if not development_target(settings):
                raise ValueError("日常 RAG STS 身份未配置")
            role_arn = settings.rag.source_upload_role_arn
        request = AssumeRoleRequest(
            role_arn=role_arn,
            role_session_name=f"upload-{uuid4().hex}",
            duration_seconds=900,
            policy=json.dumps(policy),
        )

        # 避免同步 STS 网络请求阻塞 FastAPI 事件循环
        response = await asyncio.to_thread(
            self._assume_role,
            request,
        )

        credentials = response.body.credentials

        if credentials is None:
            raise RuntimeError("STS 未返回临时凭证")

        return StsUploadCredentials(
            access_key_id=credentials.access_key_id,
            access_key_secret=credentials.access_key_secret,
            security_token=credentials.security_token,
            expiration=credentials.expiration,
        )

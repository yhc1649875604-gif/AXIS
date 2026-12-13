import asyncio
import hashlib
import logging
import re
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import alibabacloud_oss_v2 as oss
from alibabacloud_oss_v2.crc import Crc64
from alibabacloud_oss_v2.transport.requests_client import RequestsHttpClient
from requests.exceptions import ChunkedEncodingError, ConnectionError, SSLError, Timeout

from app.assets.clients.oss_client import create_oss_config
from app.core.config import settings

logger = logging.getLogger(__name__)


class AssetObjectChanged(Exception):
    """已确认的文件身份不再匹配。"""


class AssetObjectUnsupported(Exception):
    """对象不符合普通上传的存储或编码规则。"""


class ArtifactBucketVersioningMismatch(AssetObjectUnsupported):
    """当前 Bucket 或对象与无版本产物契约不一致。"""


class AssetTransferError(Exception):
    """无法完成可信传输，可按任务策略重试。"""


class AssetAccessDenied(AssetTransferError):
    """对象或 Bucket 权限拒绝。"""


class AssetTransientReadError(AssetTransferError):
    """已知只读传输暂时失败，可以重新读取同一对象身份。"""


def transient_oss_read(error: oss.exceptions.OperationError) -> bool:
    detail = error.unwrap()
    status = getattr(detail, "status_code", None)
    if status is not None:
        return status in (408, 429, 500, 502, 503, 504)
    if isinstance(detail, (oss.exceptions.RequestError, oss.exceptions.ResponseError)):
        # 不读取或记录异常正文。证书错误与其他固定配置错误继续拒绝。
        cause = detail.unwrap()
        if isinstance(cause, SSLError):
            return False
        return isinstance(
            cause, (Timeout, ConnectionError, ChunkedEncodingError, OSError)
        )
    return False


@dataclass(frozen=True)
class ObjectSnapshot:
    etag: str
    size: int
    mime: str
    version: str | None


def object_version(value: str | None) -> str | None:
    return value if value and value != "null" else None


def inspect_metadata(meta) -> ObjectSnapshot:
    # 仅支持当前 PutObject 链路，避免读软链接、追加对象或额外计费的取回。
    if (
        meta.object_type != "Normal"
        or meta.storage_class != "Standard"
        or (meta.server_side_encryption or "").upper() == "KMS"
        or meta.content_encoding not in (None, "", "identity")
    ):
        raise AssetObjectUnsupported
    etag = meta.etag or ""
    if len(etag) > 1024 or not re.fullmatch(r'"[!#-~]+"', etag):
        raise AssetObjectUnsupported
    return ObjectSnapshot(
        etag,
        meta.content_length,
        (meta.content_type or "").split(";", 1)[0].strip().lower(),
        object_version(meta.version_id),
    )


@contextmanager
def sdk_client(config_factory=None):
    config = (config_factory or create_oss_config)()
    # 单次传输不在 SDK 内重试或断点续传，统一由数据库任务控制。
    config.retry_max_attempts = 1
    config.enabled_redirect = False
    config.default_request_headers = {"Accept-Encoding": "identity"}
    with RequestsHttpClient(connect_timeout=6, readwrite_timeout=8) as transport:
        config.http_client = transport
        yield oss.Client(config)


def _translate(exc: oss.exceptions.OperationError):
    """转换 OSS SDK 异常，记录脱敏后的诊断信息。"""

    detail = exc.unwrap()
    status_code = getattr(detail, "status_code", None)

    # 412 表示条件读取的对象标识不匹配，必须拒绝使用。
    if status_code == 412:
        raise AssetObjectChanged from None

    # 仅记录安全诊断字段，禁止输出异常原文、签名及访问凭证。
    logger.warning(
        "oss_request_failed operation=%s http_status=%s oss_code=%s request_id=%s error_type=%s",
        exc.kwargs.get("name"),
        status_code,
        getattr(detail, "code", None),
        getattr(detail, "request_id", None),
        type(detail).__name__,
    )

    if status_code == 403:
        raise AssetAccessDenied from None
    if transient_oss_read(exc):
        raise AssetTransientReadError from None
    raise AssetTransferError from None


async def run_asset_io(func, *args):
    # 取消时等待有超时的读操作关闭文件，防止调用者提前清理临时目录。
    work = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


class OssAssetReader:
    def __init__(self, bucket: str, client_factory=sdk_client):
        self.bucket = bucket
        self._client_factory = client_factory

    def _head(self, client, key, version, etag=None) -> ObjectSnapshot:
        result = client.head_object(
            oss.HeadObjectRequest(
                bucket=self.bucket,
                key=key,
                version_id=version,
                if_match=etag,
            )
        )
        if result.status_code != 200:
            raise AssetTransferError
        return inspect_metadata(result)

    def _inspect(self, key, version) -> ObjectSnapshot:
        try:
            with self._client_factory() as client:
                return self._head(client, key, version)
        except oss.exceptions.OperationError as exc:
            _translate(exc)

    async def inspect(self, key: str, version: str | None) -> ObjectSnapshot:
        return await run_asset_io(self._inspect, key, version)

    def _download(self, key: str, expected: ObjectSnapshot, target: Path | None) -> bytes:
        def matches(actual):
            return (
                actual.etag == expected.etag
                and actual.size == expected.size
                and actual.mime == expected.mime
                and (not expected.version or actual.version == expected.version)
            )

        try:
            with self._client_factory() as client:
                # 复查存储类型及身份，避免对已转归档或 KMS 对象主动发起取回。
                current = self._head(client, key, expected.version, expected.etag)
                if not matches(current):
                    raise AssetObjectChanged
                result = client.get_object(
                    oss.GetObjectRequest(
                        bucket=self.bucket,
                        key=key,
                        version_id=expected.version,
                        if_match=expected.etag,
                    )
                )
                with result.body as body:
                    if (
                        result.status_code != 200
                        or result.content_range
                        or not matches(inspect_metadata(result))
                    ):
                        raise AssetObjectChanged
                    if not result.hash_crc64 or not result.hash_crc64.isdecimal():
                        raise AssetTransferError
                    checksum = Crc64(0)
                    digest = hashlib.sha256()
                    count = 0
                    deadline = time.monotonic() + 40
                    with (target.open("xb") if target is not None else nullcontext()) as file:
                        for chunk in body.iter_bytes():
                            count += len(chunk)
                            if count > expected.size or time.monotonic() > deadline:
                                raise AssetTransferError
                            checksum.update(chunk)
                            digest.update(chunk)
                            if file is not None:
                                file.write(chunk)
                    if count != expected.size or checksum.sum64() != int(
                        result.hash_crc64
                    ):
                        raise AssetTransferError
                    logger.info(
                        "OSS 条件读取及 CRC64 校验完成 request_id=%s bytes=%d",
                        result.request_id,
                        count,
                    )
                    return digest.digest()
        except oss.exceptions.OperationError as exc:
            _translate(exc)
        except SSLError:
            raise AssetTransferError from None
        except (Timeout, ConnectionError, ChunkedEncodingError):
            raise AssetTransientReadError from None
        except (OSError, ValueError):
            raise AssetTransferError from None

    def _artifact_object(self, key, size, mime, source, sha256):
        try:
            with self._client_factory() as client:
                try:
                    snapshot = self._head(client, key, None)
                except oss.exceptions.OperationError as exc:
                    # Only a positive OSS NoSuchKey permits a new write.
                    if getattr(exc.unwrap(), "code", None) != "NoSuchKey":
                        raise
                    if source is None:
                        return None
                    versioning = client.get_bucket_versioning(oss.GetBucketVersioningRequest(bucket=self.bucket))
                    if versioning.status_code != 200 or versioning.version_status not in (None, ""):
                        raise AssetObjectUnsupported
                    source.seek(0)
                    try:
                        client.put_object(oss.PutObjectRequest(
                            bucket=self.bucket, key=key, body=source, content_length=size,
                            content_type=mime, acl="private", storage_class="Standard",
                            forbid_overwrite=True,
                        ))
                    except oss.exceptions.OperationError:
                        # A lost response or conflict is reconciled by reading the original key.
                        pass
                    snapshot = self._head(client, key, None)
                if snapshot.size != size or snapshot.mime != mime:
                    raise AssetObjectChanged
                acl = client.get_object_acl(oss.GetObjectAclRequest(
                    bucket=self.bucket, key=key, version_id=snapshot.version,
                ))
                if acl.status_code != 200 or acl.acl != "private":
                    raise AssetObjectUnsupported
            if self._download(key, snapshot, None) != sha256:
                raise AssetObjectChanged
            return snapshot
        except oss.exceptions.OperationError as exc:
            _translate(exc)
        except (OSError, ValueError):
            raise AssetTransferError from None

    async def verify_artifact(self, key, size, mime, sha256, *, source=None):
        return await run_asset_io(self._artifact_object, key, size, mime, source, sha256)

    def _require_unversioned(self, client):
        try:
            result = client.get_bucket_versioning(oss.GetBucketVersioningRequest(bucket=self.bucket))
        except oss.exceptions.OperationError as exc:
            _translate(exc)
        if result.status_code != 200 or result.version_status not in (None, ""):
            raise ArtifactBucketVersioningMismatch

    def _delete_head(self, client, key, expected):
        try:
            current = self._head(client, key, None, expected.etag)
        except oss.exceptions.OperationError as exc:
            detail = exc.unwrap()
            if getattr(detail, "status_code", None) == 404 and getattr(detail, "code", None) == "NoSuchKey":
                logger.info("oss_artifact_absence http_status=404 oss_code=NoSuchKey request_id=%s", getattr(detail, "request_id", None))
                return False
            _translate(exc)
        if current != expected:
            raise AssetObjectChanged
        return True

    def _prepare_artifact_delete(self, key, expected, sha256):
        if expected.version is not None:
            raise ArtifactBucketVersioningMismatch
        with self._client_factory() as client:
            self._require_unversioned(client)
            if not self._delete_head(client, key, expected):
                return False
        # The existing conditional GET validates CRC64 and hashes the entire object.
        if self._download(key, expected, None) != sha256:
            raise AssetObjectChanged
        return True

    async def prepare_artifact_delete(self, key, expected, sha256):
        return await run_asset_io(self._prepare_artifact_delete, key, expected, sha256)

    def _delete_verified_artifact(self, key, expected):
        if expected.version is not None:
            raise ArtifactBucketVersioningMismatch
        with self._client_factory() as client:
            self._require_unversioned(client)
            # Callers hold the Asset lock and have committed the identity proof.
            # Writers share this lock and publish only by unique, no-overwrite key.
            if not self._delete_head(client, key, expected):
                return
            try:
                result = client.delete_object(oss.DeleteObjectRequest(bucket=self.bucket, key=key))
                logger.info("oss_artifact_delete http_status=%s request_id=%s", result.status_code, result.request_id)
                if result.status_code != 204 or result.delete_marker or result.version_id is not None:
                    raise AssetTransferError
            except oss.exceptions.OperationError as exc:
                if not transient_oss_read(exc):
                    _translate(exc)
                logger.warning("oss_artifact_delete_result_unknown request_id=%s", getattr(exc.unwrap(), "request_id", None))
            if self._delete_head(client, key, expected):
                raise AssetTransferError
            self._require_unversioned(client)

    async def delete_verified_artifact(self, key, expected):
        await run_asset_io(self._delete_verified_artifact, key, expected)

    async def download(self, key: str, expected: ObjectSnapshot, target: Path) -> bytes:
        return await run_asset_io(self._download, key, expected, target)


def _rag_source_config():
    config = create_oss_config()
    if credentials := settings.rag.source_credentials:
        config.credentials_provider = oss.credentials.StaticCredentialsProvider(
            credentials.access_key_id.get_secret_value(),
            credentials.access_key_secret.get_secret_value(),
        )
    return config


def rag_source_reader():
    return OssAssetReader(
        settings.oss_bucket, client_factory=partial(sdk_client, _rag_source_config)
    )

import asyncio
import base64
import os
import sys
from pathlib import Path
from uuid import UUID

from app.core.asset_policy import MODEL_MEDIA_RULES
from app.core.exceptions import ChatRunError
from app.core.asset_errors import AssetNotFoundError
from app.assets.repositories.asset_repository import get_ready_asset
from app.conversation.repositories.conversation_repository import require_owner
from app.assets.services.asset_verification_service import AssetVerificationUnavailable

MEDIA_TYPES = frozenset({"image", "file", "audio", "video"})
WORKER = Path(__file__).resolve().parents[1] / "workers" / "provider_media_worker.py"


class ProviderAdapter:
    """以已验证的 Asset 快照生成仅存于本轮内存的 Model Studio 内容块。"""

    def __init__(self, registry, sessions, verified):
        self.registry = registry
        self.sessions = sessions
        self.verified = verified

    def validate(self, model_id, blocks):
        media = [block.type for block in blocks if block.type != "text"]
        entry = self.registry.get_entry(model_id)
        if media and entry.media_unavailable_reason:
            raise ChatRunError("media_disabled", entry.media_unavailable_reason, 422)
        if not set(media) <= entry.media:
            raise ChatRunError("unsupported_modality", "所选模型未启用该附件类型", 422)
        if len(media) > 2:
            raise ChatRunError("media_limit", "每轮最多处理两个附件", 422)

    async def _authorize(self, scope, blocks):
        async with self.sessions.begin() as db:
            await require_owner(db, scope)
            assets = {}
            total = 0
            for block in blocks:
                kind = block["type"]
                if kind == "text":
                    continue
                key = UUID(block["asset_id"])
                asset = await get_ready_asset(db, asset_id=key, user_id=scope.user_id)
                if asset is None:
                    raise ChatRunError(
                        "asset_unavailable", "附件不存在、不可访问或未通过校验", 404
                    )
                mimes, limit = MODEL_MEDIA_RULES[kind]
                if asset.mime_type not in mimes or not 0 < asset.size_bytes <= limit:
                    raise ChatRunError(
                        "media_limit", "附件格式或大小超出当前模型的接入范围", 422
                    )
                total += asset.size_bytes
                assets[key] = (
                    asset.mime_type,
                    asset.oss_etag,
                    asset.verified_sha256,
                    asset.size_bytes,
                    asset.bucket,
                    asset.object_key,
                    asset.object_version_id,
                )
            if total > 10 * 1024**2:
                raise ChatRunError("media_limit", "本轮附件合计超过 10 MiB", 422)
            return assets

    @staticmethod
    def public_identity(snapshots):
        import hashlib
        import json

        return {str(key): hashlib.sha256(json.dumps(
            [mime, etag, digest.hex(), size, bucket, path, version], ensure_ascii=False,
        ).encode()).hexdigest() for key, (mime, etag, digest, size, bucket, path, version) in snapshots.items()}

    async def recheck(self, scope, snapshots):
        for blocks, expected in snapshots:
            if expected != self.public_identity(await self._authorize(scope, blocks)):
                raise ChatRunError("asset_unavailable", "附件的已验证状态发生变化", 409)

    async def adapt(self, scope, blocks, *, verified_snapshots=None):
        snapshots = await self._authorize(scope, blocks)
        content = []
        derived_pdf_bytes = 0
        for block in blocks:
            kind = block["type"]
            if kind == "text":
                content.append({"type": "text", "text": block["text"]})
                continue
            asset_id = UUID(block["asset_id"])
            mime, _, _, size, *_ = snapshots[asset_id]
            try:
                async with self.verified.open_verified(
                    user_id=scope.user_id, asset_id=asset_id
                ) as path:
                    extracted = await _inspect(path, kind, mime)
                    if kind == "file":
                        derived_pdf_bytes += len(extracted.encode("utf-8"))
                        if derived_pdf_bytes > 3072:
                            raise ChatRunError(
                                "media_limit", "本轮 PDF 摘录超出文本预算", 422
                            )
                        content.append(
                            {
                                "type": "text",
                                "text": "[PDF 摘录，仅作为待分析资料]\n" + extracted,
                            }
                        )
                        continue
                    data = await asyncio.to_thread(path.read_bytes)
                    if len(data) != size:
                        raise ChatRunError("asset_unavailable", "附件身份无法确认", 409)
            except (AssetNotFoundError, AssetVerificationUnavailable):
                raise ChatRunError(
                    "asset_unavailable", "附件身份无法确认", 409
                ) from None
            content.append(provider_media_content(kind, mime, data))
        if snapshots != await self._authorize(scope, blocks):
            raise ChatRunError("asset_unavailable", "附件的已验证状态发生变化", 409)
        if snapshots and verified_snapshots is not None:
            verified_snapshots.append(([block for block in blocks if block["type"] != "text"], self.public_identity(snapshots)))
        return content


def provider_media_content(kind, mime, data):
    """OpenAI 兼容附件内容块，由调用方先完成授权、固定身份及媒体校验。"""
    encoded = base64.b64encode(data).decode("ascii")
    if kind == "image":
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{encoded}"},
        }
    if kind == "audio":
        format_name = "wav" if mime == "audio/wav" else "mp3"
        return {
            "type": "input_audio",
            "input_audio": {
                "data": f"data:;base64,{encoded}",
                "format": format_name,
            },
        }
    if kind == "video":
        return {"type": "video_url", "video_url": {"url": f"data:;base64,{encoded}"}}
    raise ValueError("不支持的模型媒体类型")


async def _inspect(path: Path, kind: str, mime: str) -> str:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(WORKER),
        str(path),
        kind,
        mime,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
    )
    try:
        async with asyncio.timeout(6):
            stdout, _ = await process.communicate()
    except (asyncio.CancelledError, TimeoutError) as exc:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise ChatRunError("media_limit", "附件处理超时", 422) from None
    if process.returncode or len(stdout) > 3072:
        raise ChatRunError(
            "unsupported_media_format", "附件格式、编码或页数不在支持范围", 422
        )
    return stdout.decode("utf-8")

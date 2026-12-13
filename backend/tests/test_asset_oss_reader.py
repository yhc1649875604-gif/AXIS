import hashlib
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import alibabacloud_oss_v2 as oss
import pytest
from alibabacloud_oss_v2.crc import Crc64

from app.assets.clients.asset_oss_reader import (
    AssetObjectChanged,
    AssetObjectUnsupported,
    AssetTransferError,
    ObjectSnapshot,
    OssAssetReader,
)

PAYLOAD = b"test-bytes"
ETAG = '"example"'


class Body:
    def __init__(self, payload):
        self.payload = payload
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def iter_bytes(self):
        yield self.payload


def reader_for(payload=PAYLOAD, *, etag=ETAG, checksum=None, storage="Standard"):
    crc = Crc64(0)
    crc.update(PAYLOAD)
    metadata = dict(
        etag=ETAG,
        content_length=len(PAYLOAD),
        content_type="image/png",
        version_id=None,
        object_type="Normal",
        content_encoding=None,
        server_side_encryption=None,
        status_code=200,
        storage_class=storage,
        request_id="fixture",
    )
    result = SimpleNamespace(
        **(metadata | {"etag": etag}),
        content_range=None,
        hash_crc64=str(crc.sum64()) if checksum is None else checksum,
        body=Body(payload),
    )
    sdk = SimpleNamespace(
        head_object=Mock(return_value=SimpleNamespace(**metadata)),
        get_object=Mock(return_value=result),
    )

    @contextmanager
    def factory():
        yield sdk

    return OssAssetReader("test-bucket", factory), sdk, result


@pytest.mark.asyncio
async def test_conditional_stream_checks_crc_and_hash_without_version(tmp_path):
    reader, sdk, response = reader_for()
    destination = tmp_path / "object"
    digest = await reader.download(
        "assets/7/example.png",
        ObjectSnapshot(ETAG, len(PAYLOAD), "image/png", None),
        destination,
    )
    assert digest == hashlib.sha256(PAYLOAD).digest()
    assert destination.read_bytes() == PAYLOAD
    assert response.body.closed
    for method in (sdk.head_object, sdk.get_object):
        method.assert_called_once()
        request = method.call_args.args[0]
        assert request.if_match == ETAG
        assert request.version_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, checksum",
    [(PAYLOAD[:-1], None), (PAYLOAD + b"x", None), (PAYLOAD, "1"), (PAYLOAD, "")],
)
async def test_untrusted_transfer_cannot_pass(payload, checksum, tmp_path):
    reader, _, response = reader_for(payload, checksum=checksum)
    with pytest.raises(AssetTransferError):
        await reader.download(
            "key",
            ObjectSnapshot(ETAG, len(PAYLOAD), "image/png", None),
            tmp_path / "object",
        )
    assert response.body.closed


@pytest.mark.asyncio
async def test_http_412_is_identity_change(tmp_path):
    reader, sdk, _ = reader_for()
    sdk.get_object.side_effect = oss.exceptions.OperationError(
        name="GetObject", error=SimpleNamespace(status_code=412)
    )
    with pytest.raises(AssetObjectChanged):
        await reader.download(
            "key",
            ObjectSnapshot(ETAG, len(PAYLOAD), "image/png", None),
            tmp_path / "object",
        )


@pytest.mark.asyncio
async def test_storage_preflight_refuses_extra_retrieval(tmp_path):
    reader, sdk, _ = reader_for(storage="IA")
    with pytest.raises(AssetObjectUnsupported):
        await reader.download(
            "key",
            ObjectSnapshot(ETAG, len(PAYLOAD), "image/png", None),
            tmp_path / "object",
        )
    sdk.get_object.assert_not_called()


def test_sts_credentials_hidden_from_repr_and_still_sent_to_uploader():
    from app.assets.schemas.upload_response import StsCredentialsResponse
    from app.assets.clients.sts_service import StsUploadCredentials

    values = {
        "access_key_id": "fixture-access-id",
        "access_key_secret": "fixture-secret",
        "security_token": "fixture-token",
    }
    credentials = StsUploadCredentials(**values)
    response = StsCredentialsResponse(**values, expiration="fixture-expiration")
    for value in values.values():
        assert value not in repr(credentials)
        assert value not in repr(response)
    assert response.model_dump(include=set(values)) == values


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['deleted', 'still_present', 'timeout_absent', 'identity_changed', 'versioning_changed'])
async def test_unversioned_artifact_delete_requires_positive_absence(outcome):
    reader, sdk, _ = reader_for()
    versioning = SimpleNamespace(status_code=200, version_status=None)
    sdk.get_bucket_versioning = Mock(return_value=versioning)
    sdk.delete_object = Mock(return_value=SimpleNamespace(status_code=204, request_id='fixture-delete', delete_marker=None, version_id=None))
    snapshot = ObjectSnapshot(ETAG, len(PAYLOAD), 'image/png', None)
    key = 'artifacts/1/3b7f05a7-9b7e-4ebc-a2d9-61d29abde5de'
    assert await reader.prepare_artifact_delete(key, snapshot, hashlib.sha256(PAYLOAD).digest())
    sdk.get_object.assert_called_once()
    missing = oss.exceptions.OperationError(name='HeadObject', error=SimpleNamespace(
        status_code=404, code='NoSuchKey', request_id='fixture-head',
    ))
    if outcome == 'versioning_changed':
        versioning.version_status = 'Suspended'
        with pytest.raises(AssetObjectUnsupported):
            await reader.delete_verified_artifact(key, snapshot)
        sdk.delete_object.assert_not_called()
        return
    if outcome == 'identity_changed':
        sdk.head_object.return_value.etag = '"replacement"'
        with pytest.raises(AssetObjectChanged):
            await reader.delete_verified_artifact(key, snapshot)
        sdk.delete_object.assert_not_called()
        return
    if outcome in ('deleted', 'timeout_absent'):
        sdk.head_object.side_effect = [sdk.head_object.return_value, missing]
    if outcome == 'timeout_absent':
        sdk.delete_object.side_effect = oss.exceptions.OperationError(name='DeleteObject', error=SimpleNamespace(status_code=504))
    if outcome == 'still_present':
        with pytest.raises(AssetTransferError):
            await reader.delete_verified_artifact(key, snapshot)
    else:
        await reader.delete_verified_artifact(key, snapshot)
    sdk.delete_object.assert_called_once()
    request = sdk.delete_object.call_args.args[0]
    assert request.version_id is None and request.key == key

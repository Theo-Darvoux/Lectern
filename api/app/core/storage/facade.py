"""Object-storage facade."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from app.config import settings
from app.core.common.constants import MAGIC_HEADER_SIZE
from app.core.storage.backends.vendors import BACKENDS
from app.core.storage.contracts.object_storage import ObjectStorage

if TYPE_CHECKING:
    from types_aiobotocore_s3.client import S3Client

_storage: ObjectStorage | None = None


def get_storage() -> ObjectStorage:
    """Return the process-wide storage backend selected by ``settings.storage_backend``."""
    global _storage
    if _storage is None:
        key = settings.storage_backend.lower()
        try:
            cls = BACKENDS[key]
        except KeyError:
            raise ValueError(
                f"Unknown storage_backend {settings.storage_backend!r}. "
                f"Expected one of: {', '.join(sorted(BACKENDS))}."
            ) from None
        _storage = cls()
    return _storage


async def init_s3_client() -> None:
    await get_storage().init_s3_client()


async def close_s3_client() -> None:
    await get_storage().close_s3_client()


def get_s3_client(cfg: dict[str, Any] | None = None) -> AbstractAsyncContextManager[S3Client]:
    return get_storage().get_s3_client(cfg)


async def upload_file(
    file_obj: bytes | IO[bytes] | Any,
    file_key: str,
    content_type: str | None = None,
    content_encoding: str | None = None,
    content_disposition: str | None = "attachment",
) -> None:
    await get_storage().upload_file(
        file_obj,
        file_key,
        content_type=content_type,
        content_encoding=content_encoding,
        content_disposition=content_disposition,
    )


async def upload_file_multipart(
    file_path: Path,
    file_key: str,
    content_type: str = "application/octet-stream",
    content_encoding: str | None = None,
    content_disposition: str | None = "attachment",
    chunk_size: int | None = None,
) -> None:
    await get_storage().upload_file_multipart(
        file_path,
        file_key,
        content_type=content_type,
        content_encoding=content_encoding,
        content_disposition=content_disposition,
        chunk_size=chunk_size,
    )


async def create_multipart_upload(
    file_key: str,
    content_type: str = "application/octet-stream",
    content_encoding: str | None = None,
    content_disposition: str | None = "attachment",
) -> str:
    return await get_storage().create_multipart_upload(
        file_key,
        content_type=content_type,
        content_encoding=content_encoding,
        content_disposition=content_disposition,
    )


async def upload_part(
    file_key: str,
    s3_upload_id: str,
    part_number: int,
    body: bytes | IO[bytes] | Any,
) -> str:
    return await get_storage().upload_part(file_key, s3_upload_id, part_number, body)


async def complete_multipart_upload(
    file_key: str, s3_upload_id: str, parts: list[dict[str, int | str]]
) -> None:
    await get_storage().complete_multipart_upload(file_key, s3_upload_id, parts)


async def list_uploaded_parts(file_key: str, s3_upload_id: str) -> list[dict[str, Any]]:
    return await get_storage().list_uploaded_parts(file_key, s3_upload_id)


async def abort_multipart_upload(file_key: str, s3_upload_id: str) -> None:
    await get_storage().abort_multipart_upload(file_key, s3_upload_id)


async def generate_presigned_upload_part(
    file_key: str,
    s3_upload_id: str,
    part_number: int,
    ttl: int = 3600,
    content_length: int | None = None,
) -> str:
    return await get_storage().generate_presigned_upload_part(
        file_key,
        s3_upload_id,
        part_number,
        ttl=ttl,
        content_length=content_length,
    )


async def download_file(
    file_key: str,
    dest_path: str | Path,
    *,
    decompress: bool = False,
    max_bytes: int | None = None,
) -> None:
    await get_storage().download_file(
        file_key, dest_path, decompress=decompress, max_bytes=max_bytes
    )


async def download_file_raw(
    file_key: str, dest_path: str | Path, *, max_bytes: int | None = None
) -> None:
    """Download raw S3 bytes without gzip decompression or any other post-processing."""
    await get_storage().download_file_raw(file_key, dest_path, max_bytes=max_bytes)


async def get_object_headers(file_key: str) -> dict[str, str | None]:
    """Return ContentType / ContentEncoding / ContentDisposition / CacheControl for a key."""
    return await get_storage().get_object_headers(file_key)


async def download_file_with_hash(
    file_key: str,
    dest_path: str | Path,
    *,
    max_bytes: int | None = None,
    expected_size: int | None = None,
) -> str:
    return await get_storage().download_file_with_hash(
        file_key, dest_path, max_bytes=max_bytes, expected_size=expected_size
    )


async def read_full_object(file_key: str) -> bytes:
    return await get_storage().read_full_object(file_key)


async def read_object_bytes(file_key: str, byte_count: int = MAGIC_HEADER_SIZE) -> bytes:
    return await get_storage().read_object_bytes(file_key, byte_count)


def stream_object(file_key: str) -> AbstractAsyncContextManager[Any]:
    return get_storage().stream_object(file_key)


async def generate_presigned_put(
    file_key: str,
    content_type: str,
    ttl: int = 3600,
    content_length: int | None = None,
    checksum_sha256: str | None = None,
) -> str:
    return await get_storage().generate_presigned_put(
        file_key,
        content_type,
        ttl=ttl,
        content_length=content_length,
        checksum_sha256=checksum_sha256,
    )


async def generate_presigned_get(
    file_key: str,
    ttl: int = 900,
    force_download: bool = True,
    filename: str | None = None,
    content_type: str | None = None,
) -> str:
    return await get_storage().generate_presigned_get(
        file_key,
        ttl=ttl,
        force_download=force_download,
        filename=filename,
        content_type=content_type,
    )


async def generate_presigned_get_cached(
    file_key: str,
    redis: Any,
    ttl: int = 900,
    force_download: bool = True,
    filename: str | None = None,
    content_type: str | None = None,
) -> str:
    return await get_storage().generate_presigned_get_cached(
        file_key,
        redis,
        ttl=ttl,
        force_download=force_download,
        filename=filename,
        content_type=content_type,
    )


async def bust_presign_cache(file_key: str, redis: Any) -> None:
    await get_storage().bust_presign_cache(file_key, redis)


async def object_exists(file_key: str) -> bool:
    return await get_storage().object_exists(file_key)


async def get_object_info(file_key: str) -> dict[str, Any]:
    return await get_storage().get_object_info(file_key)


async def copy_object(source_key: str, dest_key: str) -> None:
    await get_storage().copy_object(source_key, dest_key)


async def delete_object(file_key: str) -> None:
    await get_storage().delete_object(file_key)


def list_multipart_uploads(prefix: str = "") -> AsyncIterator[dict[str, Any]]:
    return get_storage().list_multipart_uploads(prefix)


def list_objects(prefix: str = "") -> AsyncIterator[dict[str, Any]]:
    return get_storage().list_objects(prefix)

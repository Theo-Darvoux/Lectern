import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX
from app.core.events.processing import ProcessingFile
from app.core.media.mimetypes import MimeRegistry
from app.core.security.cas import hmac_cas_key
from app.core.storage.facade import upload_file_multipart


@dataclass
class FinalizeInput:
    pf: ProcessingFile
    user_id: str
    upload_id: str
    original_filename: str
    original_sha256: str
    cas_key: str
    initial_size: int
    final_mime: str
    content_encoding: str | None = None
    content_sha256: str | None = None


@dataclass
class FinalizeResult:
    final_key: str
    final_size: int
    content_sha256: str
    db_cas_key: str
    safe_name: str


async def run_finalize_storage(
    input_data: FinalizeInput,
    redis_client: Any,
    tracer: Any,
) -> FinalizeResult:
    with tracer.start_as_current_span("upload.finalize") as final_span:
        curr_ext = MimeRegistry.get_extension(input_data.original_filename)
        safe_name = input_data.original_filename
        if not curr_ext or not MimeRegistry.is_valid_extension_for_mime(
            curr_ext, input_data.final_mime
        ):
            ext = MimeRegistry.get_canonical_extension(input_data.final_mime)
            if ext and not input_data.original_filename.lower().endswith(ext.lower()):
                stem = Path(input_data.original_filename).stem
                safe_name = f"{stem}{ext}"

        content_sha256 = input_data.content_sha256 or await input_data.pf.sha256()
        # CAS identity is the exact sanitized byte sequence that is stored.
        content_cas_key = hmac_cas_key(content_sha256)
        cas_id = content_cas_key.split(":")[-1]
        cas_s3_key = f"cas/{cas_id}"

        final_span.set_attribute("upload.final_key", cas_s3_key)

        # Concurrent writes for the same content hash contain identical bytes.
        await upload_file_multipart(
            input_data.pf.path,
            cas_s3_key,
            content_type=input_data.final_mime,
            content_encoding=input_data.content_encoding,
        )

    final_size = input_data.pf.size

    # Quota tracking: use a synthetic staging key (no S3 object) so quota
    # cleanup doesn't interfere with shared CAS objects.
    staging_quota_key = f"staging:{input_data.user_id}:{input_data.upload_id}"
    await redis_client.zadd(
        f"{UPLOAD_QUOTA_PREFIX}{input_data.user_id}", {staging_quota_key: time.time()}
    )

    return FinalizeResult(
        final_key=cas_s3_key,
        final_size=final_size,
        content_sha256=content_sha256,
        db_cas_key=content_cas_key,
        safe_name=safe_name,
    )

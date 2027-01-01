"""POST /api/upload/batch-zip -- upload a zip of files, extract and process individually.

Security model:
- Zip bomb: declared uncompressed size limit + extraction byte counter
- Zip slip: all entry paths are validated for traversal sequences before extraction
- Symlinks: skipped entirely (Unix external_attr check)
- OS metadata: __MACOSX/, .DS_Store, ._* skipped automatically
- Per-file validation: same extension whitelist and MIME detection as direct upload
- Per-file quota: each file counts against the user's pending upload cap
- Max members: configurable hard cap (200 regular / 2 000 privileged)
"""

import asyncio
import contextlib
import logging
import shutil
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, Header, UploadFile

from app.config import settings
from app.core.common.batch_upload_limits import (
    BATCH_MAX_FILES,
    BATCH_MAX_FILES_PRIVILEGED,
    BATCH_MAX_ZIP_SIZE_BYTES,
)
from app.core.common.constants import MAGIC_HEADER_SIZE
from app.core.common.exceptions import BadRequestError
from app.core.common.upload_errors import UploadErrorCode
from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX
from app.core.database.database import async_session_factory
from app.core.database.post_commit import dispatch_post_commit_actions, persist_post_commit_jobs
from app.core.database.redis import RedisClient, get_redis
from app.core.events.processing import ProcessingFile
from app.core.media.mimetypes import MimeRegistry, detect_upload_mime
from app.core.security.async_utils import shielded_to_thread
from app.core.security.file_security import SvgSecurityError, check_svg_safety_stream
from app.core.security.isolated_parser import extract_zip_isolated
from app.core.security.processing_paths import make_processing_temp_dir
from app.core.security.zip_extraction import ExtractedEntry, canonical_zip_path
from app.core.storage.capacity import release_storage_reservation, reserve_storage_limit
from app.core.storage.facade import delete_object, get_s3_client
from app.dependencies.auth import CurrentUser
from app.dependencies.rate_limit import rate_limit_uploads
from app.models.user import MODERATOR_ROLES
from app.routers.upload.direct import _claim_direct_upload_idempotency
from app.routers.upload.validators import (
    _apply_mime_correction,
    _check_per_type_size,
    _validate_filename,
)
from app.schemas.material import BatchZipEntry, BatchZipResponse
from app.services.upload import (
    check_pending_cap,
    create_upload_row,
    queue_processing_after_commit,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Concurrent S3 uploads for extracted files
_UPLOAD_CONCURRENCY = 4

# Archive expansion is CPU-, memory-, and disk-intensive. Keep this process-wide
# rather than per request so concurrent uploads cannot all expand at once.
_EXTRACTION_SEMAPHORE = asyncio.Semaphore(1)


async def _extract_zip_bounded(
    zip_path: str,
    tmp_dir: str,
    max_members: int,
) -> tuple[list[ExtractedEntry], list[str]]:
    """Run isolated extraction under a process-wide resource-admission slot."""
    async with _EXTRACTION_SEMAPHORE:
        isolated_entries, skipped = await extract_zip_isolated(
            Path(zip_path),
            extraction_root=Path(tmp_dir),
            max_members=max_members,
        )
        entries: list[ExtractedEntry] = []
        for entry in isolated_entries:
            canonical = canonical_zip_path(entry.relative_path)
            if canonical is None or canonical.rstrip("/") != entry.relative_path:
                raise RuntimeError("Isolated ZIP extractor returned an unsafe relative path")
            if entry.filename != canonical.rsplit("/", 1)[-1]:
                raise RuntimeError("Isolated ZIP extractor returned inconsistent metadata")
            entries.append(
                ExtractedEntry(
                    tmp_path=entry.tmp_path,
                    filename=entry.filename,
                    relative_path=entry.relative_path,
                    size=entry.size,
                )
            )
        return entries, skipped


# ── Endpoint ──────────────────────────────────────────────────────────────────


@router.post("/batch-zip", response_model=BatchZipResponse, status_code=202)
async def upload_batch_zip(
    file: UploadFile,
    user: CurrentUser,
    redis: Annotated[RedisClient, Depends(get_redis)],
    _: Annotated[None, Depends(rate_limit_uploads)],
    requested_batch_id: Annotated[str | None, Header(alias="X-Upload-ID")] = None,
) -> BatchZipResponse:
    """Upload a zip file; extract and queue each contained file individually.

    Returns a ``BatchZipResponse`` with one ``BatchZipEntry`` per successfully
    queued file.  Each entry includes a ``quarantine_key`` the client uses to
    subscribe to the processing SSE stream, exactly as with a direct upload.

    Files that fail per-type size limits, extension validation, or quota checks
    are skipped and reported in the ``errors`` list.  A zip that contains unsafe
    paths (zip slip) or triggers zip-bomb heuristics is rejected entirely (4xx).
    """
    user_id = str(user.id)
    if requested_batch_id is None:
        batch_id = str(uuid4())
    else:
        try:
            batch_id = str(UUID(requested_batch_id))
        except ValueError:
            raise BadRequestError("X-Upload-ID must be a valid UUID")
    privileged = user.role in MODERATOR_ROLES
    max_members = BATCH_MAX_FILES_PRIVILEGED if privileged else BATCH_MAX_FILES

    allowed_exts: set[str] | None = None
    if settings.allowed_extensions:
        parts = settings.allowed_extensions.split(",")
        allowed_exts = {
            (e.strip().lower() if e.strip().startswith(".") else f".{e.strip().lower()}")
            for e in parts
            if e.strip()
        }

    allowed_mimes: set[str] | None = None
    if settings.allowed_mime_types:
        parts = settings.allowed_mime_types.split(",")
        allowed_mimes = {m.strip().lower() for m in parts if m.strip()}

    tmp_dir_path = make_processing_temp_dir(prefix="batch-zip-")
    tmp_dir = str(tmp_dir_path)
    zip_path = str(tmp_dir_path / "upload.zip")
    extraction_path = tmp_dir_path / "entries"
    extraction_path.mkdir()

    try:
        # ── Stream zip to disk ──────────────────────────────────────────────
        bytes_written = 0
        _read_chunk = 64 * 1024
        with open(zip_path, "wb") as fh:
            while True:
                chunk = await file.read(_read_chunk)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > BATCH_MAX_ZIP_SIZE_BYTES:
                    raise BadRequestError(
                        f"Zip file exceeds {BATCH_MAX_ZIP_SIZE_BYTES // (1024**2)} MiB limit.",
                        code=UploadErrorCode.BATCH_TOO_LARGE,
                    )
                await shielded_to_thread(fh.write, chunk, description="batch ZIP upload write")

        if bytes_written == 0:
            raise BadRequestError("Empty zip file.", code=UploadErrorCode.INVALID_ZIP)

        # Quick magic-byte check before full parse
        with open(zip_path, "rb") as fh:  # type: ignore[assignment]
            magic = fh.read(4)
        if magic not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
            raise BadRequestError(
                "File is not a valid zip archive.", code=UploadErrorCode.INVALID_ZIP
            )

        # ── Extract (runs in thread to avoid blocking event loop) ────────────
        entries, extract_skipped = await _extract_zip_bounded(
            zip_path, str(extraction_path), max_members
        )

        if not entries:
            return BatchZipResponse(
                batch_id=batch_id,
                files=[],
                skipped=len(extract_skipped),
                errors=extract_skipped or ["No valid files found in zip."],
            )

        # ── Process each extracted file through the upload pipeline ──────────
        results: list[BatchZipEntry] = []
        per_file_errors: list[str] = list(extract_skipped)
        skipped_count = len(extract_skipped)

        semaphore = asyncio.Semaphore(_UPLOAD_CONCURRENCY)

        async def _process_one(entry: ExtractedEntry) -> BatchZipEntry | None:
            nonlocal skipped_count
            async with semaphore:
                upload_id = ""
                quarantine_key: str | None = None
                storage_reserved = False
                quota_reserved = False
                object_uploaded = False
                commit_attempted = False
                try:
                    # Validate filename & extension
                    try:
                        safe_name, ext = _validate_filename(
                            entry.filename, allowed_extensions=allowed_exts
                        )
                    except BadRequestError as exc:
                        per_file_errors.append(f"{entry.filename}: {exc.detail}")
                        skipped_count += 1
                        return None

                    # MIME detection
                    pf = ProcessingFile(entry.tmp_path, entry.size)
                    with pf.open("rb") as fh:
                        head = fh.read(MAGIC_HEADER_SIZE)

                    real_mime = detect_upload_mime(safe_name, head)
                    if real_mime != "application/octet-stream":
                        try:
                            safe_name, ext = _apply_mime_correction(
                                safe_name, real_mime, ext, allowed_mimes=allowed_mimes
                            )
                        except BadRequestError as exc:
                            per_file_errors.append(f"{entry.filename}: {exc.detail}")
                            skipped_count += 1
                            return None

                    mime_type = real_mime
                    if mime_type == "application/octet-stream":
                        mime_type = MimeRegistry.resolve_upload_mime(safe_name, real_mime)

                    # Per-type size limit
                    try:
                        _check_per_type_size(mime_type, pf.size)
                    except BadRequestError as exc:
                        per_file_errors.append(f"{entry.filename}: {exc.detail}")
                        skipped_count += 1
                        return None

                    # SVG safety check
                    if mime_type == "image/svg+xml":
                        try:
                            with pf.open("rb") as fh:
                                check_svg_safety_stream(fh, safe_name)
                        except SvgSecurityError as exc:
                            per_file_errors.append(f"{entry.filename}: SVG unsafe — {exc}")
                            skipped_count += 1
                            return None

                    # A batch retry derives the same entry ID from the stable
                    # batch ID, tenant, path, and content. Changed files get a
                    # new ID while an identical retry can reconcile from SQL.
                    content_sha256 = await pf.sha256()
                    upload_id = str(
                        uuid5(
                            UUID(batch_id),
                            f"{user_id}\0{entry.relative_path}\0{content_sha256}",
                        )
                    )

                    quarantine_key = f"quarantine/{user_id}/{upload_id}/{safe_name}"

                    # Each concurrently processed entry owns its own transaction.
                    # AsyncSession cannot be shared between gather() tasks.
                    async with async_session_factory() as entry_db:
                        if existing := await _claim_direct_upload_idempotency(
                            entry_db, user_id, upload_id
                        ):
                            return BatchZipEntry(
                                filename=safe_name,
                                relative_path=entry.relative_path,
                                quarantine_key=existing.file_key,
                                upload_id=existing.upload_id,
                                size=existing.size,
                                mime_type=existing.mime_type,
                            )
                        try:
                            await reserve_storage_limit(pf.size, upload_id, redis, entry_db)
                            storage_reserved = True
                        except BadRequestError as exc:
                            per_file_errors.append(f"{entry.filename}: {exc.detail}")
                            skipped_count += 1
                            return None

                        try:
                            await check_pending_cap(
                                user_id,
                                redis,
                                entry_db,
                                privileged=privileged,
                                reserve_key=quarantine_key,
                            )
                            quota_reserved = True
                        except BadRequestError:
                            await release_storage_reservation(upload_id, redis)
                            storage_reserved = False
                            per_file_errors.append(
                                f"{entry.filename}: upload quota exceeded, file skipped."
                            )
                            skipped_count += 1
                            return None

                        async with get_s3_client() as s3:
                            await s3.upload_file(  # type: ignore[call-arg]
                                Filename=str(pf.path),
                                Bucket=settings.s3_bucket,
                                Key=quarantine_key,
                                ExtraArgs={"ContentType": mime_type},
                            )
                        object_uploaded = True

                        await create_upload_row(
                            upload_id=upload_id,
                            user_id=user_id,
                            quarantine_key=quarantine_key,
                            filename=safe_name,
                            mime_type=mime_type,
                            size_bytes=pf.size,
                            db=entry_db,
                        )
                        queue_processing_after_commit(
                            entry_db,
                            user_id,
                            upload_id,
                            quarantine_key,
                            safe_name,
                            mime_type,
                            file_size=pf.size,
                        )
                        await persist_post_commit_jobs(entry_db)
                        commit_attempted = True
                        await entry_db.commit()
                        await dispatch_post_commit_actions(entry_db)

                    return BatchZipEntry(
                        filename=safe_name,
                        relative_path=entry.relative_path,
                        quarantine_key=quarantine_key,
                        upload_id=upload_id,
                        size=pf.size,
                        mime_type=mime_type,
                    )

                except BadRequestError:
                    raise
                except Exception:
                    logger.exception("Unexpected error processing zip entry %s", entry.filename)
                    if not commit_attempted:
                        if object_uploaded and quarantine_key is not None:
                            with contextlib.suppress(Exception):
                                await delete_object(quarantine_key)
                        if quota_reserved and quarantine_key is not None:
                            with contextlib.suppress(Exception):
                                await redis.zrem(f"{UPLOAD_QUOTA_PREFIX}{user_id}", quarantine_key)
                        if storage_reserved:
                            with contextlib.suppress(Exception):
                                await release_storage_reservation(upload_id, redis)
                    per_file_errors.append(f"{entry.filename}: internal error, skipped.")
                    skipped_count += 1
                    return None

        task_results = await asyncio.gather(*[_process_one(e) for e in entries])
        results = [r for r in task_results if r is not None]

        return BatchZipResponse(
            batch_id=batch_id,
            files=results,
            skipped=skipped_count,
            errors=per_file_errors,
        )

    finally:
        await shielded_to_thread(
            shutil.rmtree,
            tmp_dir,
            True,
            description="batch ZIP temporary directory cleanup",
        )

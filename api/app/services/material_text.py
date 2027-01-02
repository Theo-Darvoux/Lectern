"""Editing a material's text: MIME rules, bounded diff and the staged upload it creates."""

import difflib
import gzip
import hashlib
import logging
import mimetypes as _mimetypes
import uuid
import zlib
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from io import BytesIO
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import BadRequestError, NotFoundError, ServiceUnavailableError
from app.core.common.upload_errors import UploadErrorCode
from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX
from app.core.common.upload_limits import enforce_upload_size_limit
from app.core.database.post_commit import register_transaction_callbacks
from app.core.database.redis import RedisClient
from app.core.security.contracts.malware_scanner import MalwareScannerContract
from app.core.security.processing_paths import make_processing_temp_path
from app.core.storage.capacity import release_storage_reservation, reserve_storage_limit
from app.core.storage.facade import delete_object, read_full_object, stream_object, upload_file
from app.models.upload import Upload
from app.models.user import MODERATOR_ROLES, UserRole
from app.services.upload import check_pending_cap

logger = logging.getLogger(__name__)

# Text MIME types that can be fetched / edited as plain text
_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_MIME_EXACT = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/typescript",
        "application/x-yaml",
        "application/x-sh",
        "application/sql",
    }
)
TEXT_EDIT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB cap on raw text body
_TEXT_DECOMPRESS_MAX_BYTES = TEXT_EDIT_MAX_BYTES
_TEXT_DIFF_MAX_BYTES = 1024 * 1024  # 1 MiB bound on text diff output
_TEXT_DIFF_INPUT_MAX_BYTES = 1024 * 1024  # Detailed diffs only for <= 1 MiB inputs
_TEXT_DIFF_MAX_LINES = 10_000  # Bound split-list and SequenceMatcher state
_TEXT_DIFF_OMITTED = "... diff omitted: input too large ..."
_TEXT_STAGING_RESERVATION_TTL = max(
    48 * 3600,
    (settings.pr_expiry_days + 1) * 24 * 3600,
)
GZIP_MAGIC = b"\x1f\x8b"
TEXT_VIEW_MAX_BYTES = 10 * 1024 * 1024
_TEXT_READ_CHUNK_BYTES = 64 * 1024
_TEXT_READABLE_EXACT = frozenset({"image/svg+xml"})

type TextStreamFactory = Callable[[str], AbstractAsyncContextManager[Any]]


def is_text_mime(mime: str) -> bool:
    """Return True if this MIME type can be represented as editable UTF-8 text."""
    m = (mime or "").lower()
    if any(m.startswith(p) for p in _TEXT_MIME_PREFIXES):
        return True
    return m in _TEXT_MIME_EXACT


async def _read_text_prefix(
    file_key: str,
    *,
    gzip_hint: bool,
    limit: int,
    stream_factory: TextStreamFactory | None = None,
) -> tuple[bytes, bool]:
    """Read a bounded text prefix, decompressing gzip without unbounded output."""
    out = bytearray()
    decoder: Any = None
    factory = stream_factory or stream_object
    async with factory(file_key) as body:
        first = True
        while True:
            chunk: bytes = await body.read(_TEXT_READ_CHUNK_BYTES)
            if first:
                first = False
                if gzip_hint or chunk.startswith(GZIP_MAGIC):
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            if not chunk:
                return bytes(out), False
            if decoder is None:
                out += chunk
                if len(out) > limit:
                    return bytes(out[:limit]), True
                continue
            data = chunk
            try:
                while data:
                    piece = decoder.decompress(data, limit + 1 - len(out))
                    out += piece
                    if len(out) > limit:
                        return bytes(out[:limit]), True
                    tail = decoder.unconsumed_tail
                    if not piece and tail == data:
                        break
                    data = tail
            except zlib.error as exc:
                raise BadRequestError("Failed to decompress gzip-wrapped text") from exc


def _decode_text(raw_bytes: bytes, *, truncated: bool) -> str:
    """Decode UTF-8, tolerating a multi-byte character split by truncation."""
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.start >= len(raw_bytes) - 3:
            try:
                return raw_bytes[: exc.start].decode("utf-8")
            except UnicodeDecodeError:
                pass
        return raw_bytes.decode("latin-1")


async def read_text_content(
    version: Any,
    *,
    limit: int = TEXT_VIEW_MAX_BYTES,
    stream_factory: TextStreamFactory | None = None,
) -> tuple[str, bool]:
    """Return a material version's bounded UTF-8 text and truncation state."""
    file_key = version.file_key
    if not file_key:
        raise NotFoundError("No file available")

    mime = (version.file_mime_type or "").lower()
    filename = (version.file_name or "").lower()
    is_gzip_wrapped = mime == "application/gzip" or filename.endswith(".gz")
    # File pickers can strip the HTML MIME type. The extension is enough to
    # read those files as inert text, but must not override a specific MIME.
    is_generic_html = mime in {"", "application/octet-stream"} and filename.endswith(
        (".html", ".htm")
    )
    if (
        not is_gzip_wrapped
        and not is_text_mime(mime)
        and mime not in _TEXT_READABLE_EXACT
        and not is_generic_html
    ):
        raise BadRequestError("This file is not a text-based document and cannot be edited as text")

    raw_bytes, truncated = await _read_text_prefix(
        file_key,
        gzip_hint=is_gzip_wrapped,
        limit=limit,
        stream_factory=stream_factory,
    )
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raw_bytes = raw_bytes[3:]
    return _decode_text(raw_bytes, truncated=truncated), truncated


def decompress_gzip_text(
    raw_bytes: bytes,
    *,
    max_output_bytes: int = _TEXT_DECOMPRESS_MAX_BYTES,
) -> bytes:
    """Decompress legacy gzip-wrapped text with a strict output bound."""
    if max_output_bytes < 0:
        raise ValueError("max_output_bytes must be non-negative")

    chunks: list[bytes] = []
    total = 0
    try:
        with gzip.GzipFile(fileobj=BytesIO(raw_bytes), mode="rb") as stream:
            while True:
                remaining = max_output_bytes - total
                chunk = stream.read(min(64 * 1024, remaining + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_output_bytes:
                    raise BadRequestError(
                        "Decompressed text exceeds the maximum editable-text size"
                    )
                chunks.append(chunk)
    except BadRequestError:
        raise
    except (EOFError, OSError, zlib.error) as exc:
        raise BadRequestError("Failed to decompress gzip-wrapped text") from exc

    return b"".join(chunks)


_SPLITLINE_SEPARATORS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def _exceeds_splitline_limit(text: str, max_lines: int) -> bool:
    """Return True before splitlines() would materialize more than max_lines entries."""
    if max_lines < 1:
        return bool(text)

    lines = 1
    previous_was_cr = False
    for char in text:
        if char == "\n" and previous_was_cr:
            previous_was_cr = False
            continue
        previous_was_cr = char == "\r"
        if char not in _SPLITLINE_SEPARATORS:
            previous_was_cr = False
            continue
        lines += 1
        if lines > max_lines:
            return True
    return False


def _build_bounded_text_diff(
    old_text: str,
    new_text: str,
    *,
    old_size_bytes: int,
    new_size_bytes: int,
    fromfile: str,
    tofile: str,
) -> str:
    """Build a bounded unified diff without materializing hostile line lists first."""
    if (
        old_size_bytes > _TEXT_DIFF_INPUT_MAX_BYTES
        or new_size_bytes > _TEXT_DIFF_INPUT_MAX_BYTES
        or _exceeds_splitline_limit(old_text, _TEXT_DIFF_MAX_LINES)
        or _exceeds_splitline_limit(new_text, _TEXT_DIFF_MAX_LINES)
    ):
        return f"```diff\n{_TEXT_DIFF_OMITTED}\n```"

    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    diff_lines: list[str] = []
    diff_size = 0
    for line in difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=fromfile,
        tofile=tofile,
        lineterm="",
    ):
        encoded_line_len = len(line.encode("utf-8")) + 1
        if diff_size + encoded_line_len > _TEXT_DIFF_MAX_BYTES:
            diff_lines.append("... diff truncated ...")
            break
        diff_lines.append(line)
        diff_size += encoded_line_len

    return "```diff\n" + "\n".join(diff_lines) + "\n```" if diff_lines else ""


async def _scan_text_before_clean(
    scanner: MalwareScannerContract | None,
    raw_bytes: bytes,
    filename: str,
) -> None:
    """Apply the upload-pipeline malware policy before any clean exposure."""
    if not settings.malware_scan_enabled:
        logger.warning(
            "MALWARE_SCAN_ENABLED=false: text edit %r stored WITHOUT malware scan",
            filename,
        )
        return
    if scanner is None:
        raise ServiceUnavailableError(
            "Malware scan is temporarily unavailable. Please retry in a few moments."
        )
    # Bounded: the raw body already passed the 10 MiB editor cap above.
    tmp_path = make_processing_temp_path(suffix=".txt", prefix="text-edit-")
    try:
        tmp_path.write_bytes(raw_bytes)
        await scanner.scan_file_path(tmp_path, filename)
        # Like the worker's bazaar stage: unconfigured without an API key.
        if settings.malwarebazaar_api_key:
            sha256 = hashlib.sha256(raw_bytes).hexdigest()
            try:
                threat = await scanner.check_malwarebazaar(sha256, filename)
            except httpx.HTTPError as exc:
                # Fail-closed transport error: refuse rather than expose.
                raise ServiceUnavailableError(
                    "Malware scan is temporarily unavailable. Please retry in a few moments."
                ) from exc
            if threat is not None:
                raise BadRequestError(f"ERR_MALWARE_DETECTED: {threat}")
    finally:
        tmp_path.unlink(missing_ok=True)


async def save_text_content(
    version: Any,
    body: str,
    *,
    user_id: uuid.UUID,
    user_role: UserRole,
    redis: RedisClient,
    db: AsyncSession,
    scanner: MalwareScannerContract | None = None,
) -> dict[str, Any]:
    """Store ``body`` as a clean staged upload that replaces ``version`` in a contribution."""
    user_id_str = str(user_id)

    current_mime = (version.file_mime_type or "").lower()
    current_name = version.file_name or ""

    # Strip any previous .gz suffix to derive the "logical" original name
    logical_name = current_name[:-3] if current_name.endswith(".gz") else current_name

    is_gzip_wrapped = current_mime == "application/gzip" or current_name.endswith(".gz")

    if is_gzip_wrapped:
        guessed, _encoding = _mimetypes.guess_type(logical_name)
        check_mime = guessed or "text/plain"

    else:
        check_mime = current_mime

    if not is_text_mime(check_mime) and not is_gzip_wrapped:
        raise BadRequestError("Cannot save text content for a non-text file")

    raw_bytes = body.encode("utf-8")
    file_size = len(raw_bytes)

    if file_size > TEXT_EDIT_MAX_BYTES:
        raise BadRequestError(
            "Text content exceeds the 10 MiB editor limit",
            code=UploadErrorCode.FILE_TOO_LARGE,
        )

    enforce_upload_size_limit(check_mime, file_size)

    await _scan_text_before_clean(scanner, raw_bytes, logical_name)

    # Compute text diff. Detailed diffing has a smaller resource budget than
    # the editor itself; preflight byte/line bounds before splitlines()/difflib.
    old_bytes = b""
    try:
        old_bytes = await read_full_object(version.file_key)
        if is_gzip_wrapped or old_bytes.startswith(GZIP_MAGIC):
            old_bytes = decompress_gzip_text(old_bytes)
        if old_bytes.startswith(b"\xef\xbb\xbf"):
            old_bytes = old_bytes[3:]
        try:
            old_text = old_bytes.decode("utf-8")
        except UnicodeDecodeError:
            old_text = old_bytes.decode("latin-1")
    except Exception:
        old_bytes = b""
        old_text = ""

    diff_text = _build_bounded_text_diff(
        old_text,
        body,
        old_size_bytes=len(old_bytes),
        new_size_bytes=file_size,
        fromfile=current_name,
        tofile=logical_name,
    )

    # Build deterministic storage key scoped to the user
    upload_id = str(uuid.uuid4())
    file_key = f"uploads/{user_id_str}/{upload_id}/{logical_name}"
    staging_quota_key = f"staging:{user_id_str}:{upload_id}"

    async def _noop() -> None:
        return None

    async def rollback_object() -> None:
        await delete_object(file_key)

    async def rollback_quota() -> None:
        await redis.zrem(f"{UPLOAD_QUOTA_PREFIX}{user_id_str}", staging_quota_key)

    async def rollback_storage_reservation() -> None:
        await release_storage_reservation(upload_id, redis)

    for rollback in (rollback_storage_reservation, rollback_quota, rollback_object):
        if not register_transaction_callbacks(
            db,
            on_rollback=rollback,
            on_commit=_noop,
        ):
            raise RuntimeError("Text-content storage writes require a request-managed transaction")

    await reserve_storage_limit(
        file_size,
        upload_id,
        redis,
        db,
        ttl_seconds=_TEXT_STAGING_RESERVATION_TTL,
    )
    await check_pending_cap(
        user_id_str,
        redis,
        db,
        privileged=user_role in MODERATOR_ROLES,
        reserve_key=staging_quota_key,
    )

    # Upload to object storage. The registered compensation removes this unique
    # key if upload lost-success or the following database transaction fails.
    await upload_file(
        raw_bytes,
        file_key,
        content_type=check_mime,
        content_encoding=None,
        content_disposition="attachment",
    )

    # Create a clean Upload row so PR key validation passes
    upload_row = Upload(
        upload_id=upload_id,
        user_id=user_id,
        quarantine_key=None,
        final_key=file_key,
        status="clean",
        filename=logical_name,
        mime_type=check_mime,
        size_bytes=file_size,
    )
    db.add(upload_row)

    return {
        "file_key": file_key,
        "file_name": logical_name,
        "file_size": file_size,
        "file_mime_type": check_mime,
        "diff": diff_text,
    }

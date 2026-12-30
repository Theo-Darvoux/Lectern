"""Path checks, bomb limits and extraction of untrusted batch ZIP archives.

Runs inside the sandboxed parser child: keep its imports free of the database,
Redis and routers.
"""

import os
import shutil
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.core.common.batch_upload_limits import (
    BATCH_MAX_COMPRESSION_RATIO,
    BATCH_MAX_PATH_DEPTH,
    BATCH_MAX_TOTAL_EXTRACTED_BYTES,
)
from app.core.common.exceptions import BadRequestError
from app.core.common.upload_errors import UploadErrorCode

_EXTRACTION_DISK_HEADROOM_FACTOR = 1.2

# OS-generated junk to skip silently
_SKIP_PREFIXES = ("__MACOSX/",)
_SKIP_BASENAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", ".gitkeep"})
_SKIP_BASENAME_PREFIXES = ("._",)


def canonical_zip_path(path: str) -> str | None:
    """Return one stable relative ZIP path or ``None`` when it is unsafe."""
    normalized = unicodedata.normalize("NFC", unicodedata.normalize("NFKC", path)).replace(
        "\\", "/"
    )
    if not normalized or normalized.startswith(("/", "//")):
        return None
    if "\x00" in normalized or any(
        unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in normalized
    ):
        return None
    if len(normalized) >= 2 and normalized[0].isalpha() and normalized[1] == ":":
        return None

    is_directory = normalized.endswith("/")
    parts = normalized.rstrip("/").split("/")
    if (
        not parts
        or len(normalized) > 1024
        or any(
            part in {"", ".", ".."} or len(part) > 255 or part.endswith((" ", "."))
            for part in parts
        )
    ):
        return None
    canonical = "/".join(parts)
    return canonical + "/" if is_directory else canonical


def _is_symlink_entry(info: zipfile.ZipInfo) -> bool:
    """Return True if the entry represents a Unix symlink (external_attr check)."""
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def _should_skip_metadata(info: zipfile.ZipInfo, canonical_path: str | None = None) -> bool:
    """Return True for directories, symlinks, and OS-generated junk files."""
    fname = canonical_path or info.filename
    if fname.endswith("/") or info.file_size == 0 and fname.endswith("/"):
        return True
    if _is_symlink_entry(info):
        return True
    basename = os.path.basename(fname)
    if basename in _SKIP_BASENAMES:
        return True
    for pfx in _SKIP_BASENAME_PREFIXES:
        if basename.startswith(pfx):
            return True
    return any(fname.startswith(pfx) for pfx in _SKIP_PREFIXES)


@dataclass
class ExtractedEntry:
    tmp_path: Path
    filename: str  # sanitized basename
    relative_path: str  # path within the zip (slash-separated)
    size: int


def extract_zip_sync(
    zip_path: str,
    tmp_dir: str,
    max_members: int,
) -> tuple[list[ExtractedEntry], list[str]]:
    """
    Extract zip to individual temp files.  Runs synchronously — call via to_thread.

    Returns (entries, skipped_paths).
    Raises BadRequestError on security violations (fail-fast for zip slip / zip bomb).
    """
    try:
        zf_obj = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile:
        raise BadRequestError("Not a valid zip archive.", code=UploadErrorCode.INVALID_ZIP)

    with zf_obj as zf:
        all_members = zf.infolist()

        # Canonical path and hierarchy scan. Validation happens after
        # Unicode compatibility normalization so full-width traversal characters
        # cannot become dangerous only when a downstream consumer normalizes them.
        file_members: list[tuple[zipfile.ZipInfo, str]] = []
        canonical_files: set[str] = set()
        canonical_parents: set[str] = set()
        for info in all_members:
            canonical = canonical_zip_path(info.filename)
            if canonical is None:
                raise BadRequestError(
                    f"Zip contains an unsafe path and was rejected: {info.filename!r}",
                    code=UploadErrorCode.INVALID_ZIP,
                )
            if _should_skip_metadata(info, canonical):
                continue
            if info.flag_bits & 0x1:
                raise BadRequestError(
                    f"Encrypted zip entries are not supported: {info.filename!r}",
                    code=UploadErrorCode.INVALID_ZIP,
                )

            key = canonical.casefold()
            parents = {
                "/".join(canonical.split("/")[:index]).casefold()
                for index in range(1, len(canonical.split("/")))
            }
            if key in canonical_files or key in canonical_parents or parents & canonical_files:
                raise BadRequestError(
                    f"Zip contains colliding file paths: {info.filename!r}",
                    code=UploadErrorCode.INVALID_ZIP,
                )
            canonical_files.add(key)
            canonical_parents.update(parents)
            file_members.append((info, canonical))

        if len(file_members) > max_members:
            raise BadRequestError(
                f"Zip contains {len(file_members)} files; maximum allowed is {max_members}.",
                code=UploadErrorCode.BATCH_TOO_LARGE,
            )

        total_declared = sum(info.file_size for info, _ in file_members)
        if total_declared > BATCH_MAX_TOTAL_EXTRACTED_BYTES:
            raise BadRequestError(
                f"Zip would extract to {total_declared // (1024**3):.1f} GiB; "
                f"limit is {BATCH_MAX_TOTAL_EXTRACTED_BYTES // (1024**3):.0f} GiB.",
                code=UploadErrorCode.ZIP_BOMB,
            )

        required_free = int(total_declared * _EXTRACTION_DISK_HEADROOM_FACTOR)
        if shutil.disk_usage(tmp_dir).free < required_free:
            raise BadRequestError(
                "Insufficient temporary disk space to safely extract this zip archive.",
                code=UploadErrorCode.BATCH_TOO_LARGE,
            )

        # Compression ratio check (zip bomb via header vs payload divergence)
        total_compressed = sum(info.compress_size for info, _ in file_members)
        if total_compressed > 0:
            ratio = total_declared / total_compressed
            if ratio > BATCH_MAX_COMPRESSION_RATIO:
                raise BadRequestError(
                    f"Zip compression ratio ({ratio:.0f}x) exceeds safety limit.",
                    code=UploadErrorCode.ZIP_BOMB,
                )
        for info, _ in file_members:
            if info.compress_size == 0 and info.file_size > 0:
                raise BadRequestError(
                    f"Zip entry has an invalid compressed size: {info.filename!r}",
                    code=UploadErrorCode.ZIP_BOMB,
                )
            if (
                info.compress_size
                and info.file_size / info.compress_size > BATCH_MAX_COMPRESSION_RATIO
            ):
                raise BadRequestError(
                    f"Zip entry compression ratio exceeds safety limit: {info.filename!r}",
                    code=UploadErrorCode.ZIP_BOMB,
                )

        for info, canonical in file_members:
            depth = len(canonical.rstrip("/").split("/"))
            if depth > BATCH_MAX_PATH_DEPTH:
                raise BadRequestError(
                    f"Zip entry is nested too deeply ({depth} levels): {info.filename!r}",
                    code=UploadErrorCode.INVALID_ZIP,
                )

        entries: list[ExtractedEntry] = []
        skipped: list[str] = []
        total_bytes_read = 0
        chunk = 64 * 1024

        for idx, (info, canonical) in enumerate(file_members):
            tmp_path = Path(tmp_dir) / f"entry_{idx}"
            bytes_written = 0

            try:
                with zf.open(info) as src, open(tmp_path, "wb") as dst:
                    while True:
                        data = src.read(chunk)
                        if not data:
                            break
                        bytes_written += len(data)
                        # Hard extraction limit (catches decompression bombs)
                        if (
                            bytes_written > info.file_size + 1024
                            or total_bytes_read + bytes_written > BATCH_MAX_TOTAL_EXTRACTED_BYTES
                        ):
                            dst.close()
                            tmp_path.unlink(missing_ok=True)
                            raise BadRequestError(
                                "Zip entry decompresses larger than declared; possible zip bomb.",
                                code=UploadErrorCode.ZIP_BOMB,
                            )
                        dst.write(data)
            except zipfile.BadZipFile:
                skipped.append(f"{info.filename}: corrupt entry, skipped")
                tmp_path.unlink(missing_ok=True)
                continue

            total_bytes_read += bytes_written
            sanitized = canonical.rsplit("/", 1)[-1]
            entries.append(
                ExtractedEntry(
                    tmp_path=tmp_path,
                    filename=sanitized,
                    relative_path=canonical.rstrip("/"),
                    size=bytes_written,
                )
            )

        return entries, skipped

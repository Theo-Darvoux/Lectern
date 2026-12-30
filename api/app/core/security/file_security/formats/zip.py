"""ZIP-bomb limits, entry-name checks and embedded-image sanitising for packages."""

import io
import math
import re
import unicodedata
import zipfile
from bisect import bisect_left
from collections.abc import Iterable
from pathlib import Path

from PIL import Image, ImageOps

from app.core.security.file_security.formats.image import (
    MAX_GIF_FRAMES,
    MAX_GIF_TOTAL_PIXELS,
    _validate_image_size,
)

# ZIP bomb protection thresholds
_ZIP_MAX_ENTRY_BYTES = 200 * 1024 * 1024  # 200 MB per streamed entry
_ZIP_MAX_TRANSFORM_BYTES = 64 * 1024 * 1024  # 64 MB for in-memory transforms
_ZIP_MAX_TOTAL_BYTES = 500 * 1024 * 1024  # 500 MB total uncompressed
_ZIP_MAX_ENTRIES = 10_000
_ZIP_MAX_COMPRESSION_RATIO = 1_000
_ZIP_MAX_PATH_COMPONENTS = 64
_ZIP_MAX_PATH_CHARS = 4_096
_ZIP_MAX_TOTAL_NAME_CHARS = 8 * 1024 * 1024
_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 1 * 1024 * 1024
_SANITIZED_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)

# I/O buffer for streaming zip entries (256 KiB)
_CHUNK_SIZE = 256 * 1024

# Maximum animated GIF frames — beyond this we subsample to cut size.
_GIF_MAX_FRAMES = 60

# Maximum dimension for animated GIFs inside documents.
_GIF_MAX_DIM = 480


def _sanitize_zip_entry_name(name: str) -> str:
    """Canonicalize a ZIP member name without permitting traversal semantics."""

    is_dir = name.endswith(("/", "\\"))
    normalized = unicodedata.normalize("NFKC", name)
    normalized = re.sub(r"[\x00-\x1f\x7f]", "", normalized)
    normalized = re.sub(r"^([a-zA-Z]:[\\/]|[/\\]+)", "", normalized)
    parts = re.split(r"[\\/]", normalized)
    safe_parts = ["_" if part in {".", ".."} else part[:255] for part in parts if part]
    if len(safe_parts) > _ZIP_MAX_PATH_COMPONENTS:
        raise ValueError(f"ZIP entry path has too many components (max {_ZIP_MAX_PATH_COMPONENTS})")

    safe_name = "/".join(safe_parts) or "_unknown_"
    if len(safe_name) > _ZIP_MAX_PATH_CHARS:
        raise ValueError(f"ZIP entry path is too long (max {_ZIP_MAX_PATH_CHARS} characters)")
    return f"{safe_name}/" if is_dir else safe_name


def _canonical_zip_name(name: str) -> str:
    return unicodedata.normalize("NFC", name.rstrip("/")).casefold()


def _validate_zip_name_conflicts(
    entries: Iterable[tuple[str, bool]],
) -> int:
    """Validate canonical ZIP names using O(entries) retained strings.

    Only one canonical string is retained per real archive member.  A sorted
    pass detects duplicates and file/descendant conflicts without materializing
    every implicit parent prefix.  The aggregate character budget bounds the
    memory used even when every individually valid path is near the per-name
    limit.
    """

    canonical_entries: list[tuple[str, bool, str]] = []
    total_name_chars = 0
    for safe_name, is_dir in entries:
        canonical = _canonical_zip_name(safe_name)
        total_name_chars += len(canonical)
        if total_name_chars > _ZIP_MAX_TOTAL_NAME_CHARS:
            raise ValueError(
                "ZIP archive entry names exceed aggregate character limit "
                f"({_ZIP_MAX_TOTAL_NAME_CHARS})"
            )
        canonical_entries.append((canonical, is_dir, safe_name))

    canonical_entries.sort(key=lambda entry: entry[0])
    canonical_names = [entry[0] for entry in canonical_entries]

    for index, (canonical, is_dir, safe_name) in enumerate(canonical_entries):
        if index > 0 and canonical_names[index - 1] == canonical:
            raise ValueError(f"ZIP contains duplicate sanitized entry '{safe_name}'")

        if is_dir:
            continue

        descendant_prefix = f"{canonical}/"
        descendant_index = bisect_left(canonical_names, descendant_prefix)
        if descendant_index < len(canonical_names) and canonical_names[descendant_index].startswith(
            descendant_prefix
        ):
            raise ValueError(
                f"ZIP file '{safe_name}' conflicts with descendant entry "
                f"'{canonical_entries[descendant_index][2]}'"
            )

    return len(canonical_entries)


def _validate_zip_info(item: zipfile.ZipInfo) -> None:
    if item.file_size > _ZIP_MAX_ENTRY_BYTES:
        raise ValueError(f"ZIP entry '{item.filename}' is too large")

    if item.flag_bits & 0x1:
        raise ValueError(f"Encrypted ZIP entry '{item.filename}' is not supported")

    if (
        item.file_size >= _ZIP_RATIO_MIN_UNCOMPRESSED_BYTES
        and item.compress_size > 0
        and item.file_size / item.compress_size > _ZIP_MAX_COMPRESSION_RATIO
    ):
        raise ValueError(f"ZIP entry '{item.filename}' has a suspicious compression ratio")


def _sanitized_zip_info(name: str, *, compress_type: int, is_dir: bool = False) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=name, date_time=_SANITIZED_ZIP_TIMESTAMP)
    info.create_system = 3
    info.compress_type = zipfile.ZIP_STORED if is_dir else compress_type
    info.external_attr = ((0o40700 if is_dir else 0o100600) << 16) | (0x10 if is_dir else 0)
    return info


def _compress_animated_gif(img: Image.Image, data: bytes) -> tuple[bytes, bool]:
    """Bound, resize, and re-encode an animated GIF without carrying metadata."""

    n_frames = int(getattr(img, "n_frames", 1))
    if n_frames > MAX_GIF_FRAMES:
        raise ValueError(f"Animated image exceeds frame limit ({MAX_GIF_FRAMES})")

    needs_resize = img.width > _GIF_MAX_DIM or img.height > _GIF_MAX_DIM
    step = max(1, math.ceil(n_frames / _GIF_MAX_FRAMES))
    frames: list[Image.Image] = []
    durations: list[int] = []
    total_pixels = 0
    try:
        for index in range(n_frames):
            img.seek(index)
            _validate_image_size(img)
            total_pixels += img.width * img.height
            if total_pixels > MAX_GIF_TOTAL_PIXELS:
                raise ValueError("Animated image exceeds cumulative pixel budget")
            if index % step:
                continue
            frame = img.convert("RGBA")
            if needs_resize:
                frame.thumbnail((_GIF_MAX_DIM, _GIF_MAX_DIM), Image.Resampling.LANCZOS)
            frames.append(frame)
            durations.append(int(img.info.get("duration", 100)) * step)

        if not frames:
            raise ValueError("Animated GIF contains no decodable frames")

        with io.BytesIO() as output:
            frames[0].save(
                output,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=int(img.info.get("loop", 0)),
                optimize=True,
                comment=b"",
            )
            result = output.getvalue()
        return result, result != data
    finally:
        for frame in frames:
            frame.close()


def _sanitize_embedded_image(
    data: bytes,
    entry_name: str,
    *,
    expected_format: str | None = None,
) -> bytes:
    """Remove metadata from one embedded raster image while preserving its format."""

    expected_formats = {
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".png": "PNG",
        ".gif": "GIF",
        ".tif": "TIFF",
        ".tiff": "TIFF",
        ".webp": "WEBP",
        ".bmp": "BMP",
    }
    extension = Path(entry_name).suffix.casefold()
    expected = expected_format or expected_formats.get(extension)
    if expected is None:
        return data
    expected = expected.upper()

    try:
        with io.BytesIO(data) as source, Image.open(source) as img:
            _validate_image_size(img)
            actual = (img.format or "").upper()
            if actual != expected:
                raise ValueError(
                    f"Embedded image '{entry_name}' format mismatch: expected {expected}, got {actual or 'unknown'}"
                )
            if getattr(img, "n_frames", 1) > 1 or getattr(img, "is_animated", False):
                if actual != "GIF":
                    raise ValueError(f"Embedded multi-frame image '{entry_name}' is not supported")
                return _compress_animated_gif(img, data)[0]

            img.load()
            oriented = ImageOps.exif_transpose(img)
            try:
                with io.BytesIO() as output:
                    if actual == "JPEG":
                        converted = oriented.convert("RGB")
                        try:
                            converted.save(output, format="JPEG", quality=95, optimize=True)
                        finally:
                            converted.close()
                    elif actual == "PNG":
                        oriented.save(output, format="PNG", optimize=True, compress_level=6)
                    elif actual == "GIF":
                        oriented.save(output, format="GIF", optimize=True, comment=b"")
                    elif actual == "WEBP":
                        oriented.save(output, format="WEBP", lossless=True, method=6)
                    elif actual == "TIFF":
                        oriented.save(output, format="TIFF", compression="tiff_deflate")
                    elif actual == "BMP":
                        oriented.save(output, format="BMP")
                    else:
                        raise ValueError(f"Unsupported embedded image format: {actual}")
                    return output.getvalue()
            finally:
                if oriented is not img:
                    oriented.close()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Failed to sanitize embedded image '{entry_name}'") from exc


def _read_zip_entry_bounded(
    archive: zipfile.ZipFile,
    item: zipfile.ZipInfo,
    total_before: int,
    *,
    max_entry_bytes: int | None = None,
) -> bytes:
    """Read one ZIP entry with total, per-entry, and transform-memory limits."""
    entry_limit = min(
        _ZIP_MAX_ENTRY_BYTES,
        max_entry_bytes if max_entry_bytes is not None else _ZIP_MAX_ENTRY_BYTES,
    )
    if item.file_size > entry_limit:
        raise ValueError(
            f"ZIP entry '{item.filename}' exceeds in-memory transform limit "
            f"({item.file_size} > {entry_limit})"
        )

    chunks: list[bytes] = []
    written = 0
    with archive.open(item) as src:
        while chunk := src.read(_CHUNK_SIZE):
            written += len(chunk)
            if written > entry_limit:
                raise ValueError(f"ZIP entry '{item.filename}' expanded beyond transform limit")
            if total_before + written > _ZIP_MAX_TOTAL_BYTES:
                raise ValueError("ZIP archive actual uncompressed content exceeds total limit")
            chunks.append(chunk)
    return b"".join(chunks)


def get_uncompressed_size(file_path: Path) -> int:
    """Return total uncompressed size of all entries in a ZIP archive.

    Safe to call: only reads the central directory (no full-file read or extraction).
    Returns 0 if the file is not a valid ZIP. Security-limit violations are
    propagated so callers cannot mistake a rejected archive for an empty one.
    """
    try:
        if not zipfile.is_zipfile(file_path):
            return 0
        with zipfile.ZipFile(file_path, "r") as z:
            entries = z.infolist()
            if len(entries) > _ZIP_MAX_ENTRIES:
                raise ValueError(f"ZIP archive contains too many entries (max {_ZIP_MAX_ENTRIES})")
            return sum(info.file_size for info in entries)
    except (OSError, zipfile.BadZipFile):
        return 0

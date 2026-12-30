"""Raster image validation, pixel limits and metadata stripping."""

import io
import logging
from pathlib import Path

from PIL import Image, ImageOps

from app.core.security.async_utils import shielded_to_thread as _shielded_to_thread
from app.core.security.file_security.contracts.sanitizer import FileSanitizer
from app.core.security.file_security.errors import SanitizationError, UnreadableFileError
from app.core.security.processing_paths import make_processing_temp_path as _make_temp_path

logger = logging.getLogger(__name__)

MAX_IMAGE_PIXELS = 25_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

MAX_GIF_FRAMES = 300
MAX_GIF_TOTAL_PIXELS = 100_000_000


def _validate_image_size(img: Image.Image, limit: int = MAX_IMAGE_PIXELS) -> None:
    pixels = img.width * img.height
    if pixels > limit:
        raise SanitizationError(f"Image exceeds pixel limit ({pixels:,} > {limit:,})")


ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}


def _validate_image_format_and_frames(img: Image.Image) -> str:
    """Validate that the image is an allowed format and not an unsupported multi-frame/animated image."""
    if img.format is None:
        raise SanitizationError("Unable to determine image format")

    img_format = img.format.upper()
    if img_format not in ALLOWED_IMAGE_FORMATS:
        raise SanitizationError(f"Unsupported image format: '{img_format}'")

    if getattr(img, "n_frames", 1) != 1 or getattr(img, "is_animated", False):
        raise SanitizationError("Animated and multi-frame images are not supported")

    return img_format


def _normalize_clean_image(img: Image.Image) -> Image.Image:
    """Fully decode image, apply EXIF orientation, and construct clean image object preserving alpha."""
    img.load()
    oriented = ImageOps.exif_transpose(img)

    has_alpha = oriented.mode in {"RGBA", "LA", "PA"} or "transparency" in oriented.info

    target_mode = "RGBA" if has_alpha else "RGB"
    try:
        normalized = oriented.convert(target_mode)
        try:
            clean = normalized.copy()
            clean.info.clear()
            return clean
        finally:
            normalized.close()
    finally:
        if oriented is not img:
            oriented.close()


def _save_stripped_image(
    clean: Image.Image, img_format: str, dest: "io.BytesIO | str | Path"
) -> None:
    """Save clean image to dest with metadata stripped using explicit quality parameters."""
    if img_format == "JPEG":
        save_img = clean.convert("RGB") if clean.mode != "RGB" else clean
        try:
            save_img.save(dest, format="JPEG", optimize=True, quality=90, progressive=True)
        finally:
            if save_img is not clean:
                save_img.close()
    elif img_format == "PNG":
        clean.save(dest, format="PNG", optimize=True, compress_level=6)
    elif img_format == "WEBP":
        clean.save(dest, format="WEBP", quality=90, method=6)
    elif img_format == "GIF":
        clean.save(dest, format="GIF")
    else:
        clean.save(dest, format=img_format)


def _strip_image_from_path(file_path: Path) -> Path:
    """Remove EXIF data from images by re-saving clean pixel data from a file path after EXIF orientation."""
    new_path = None
    try:
        with Image.open(file_path) as img:
            _validate_image_size(img)
            img_format = _validate_image_format_and_frames(img)
            clean = _normalize_clean_image(img)
            try:
                new_path = _make_temp_path()
                _save_stripped_image(clean, img_format, str(new_path))
                return new_path
            finally:
                clean.close()
    except SanitizationError:
        if new_path is not None:
            new_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        logger.warning("Image metadata strip path failed: %s", exc)
        if new_path is not None:
            new_path.unlink(missing_ok=True)
        raise UnreadableFileError("Failed to sanitize image metadata") from exc


class ImageSanitizer(FileSanitizer):
    fail_closed = True

    def handles(self, mime_type: str) -> bool:
        return mime_type.startswith("image/")

    async def strip(self, file_path: Path, mime_type: str) -> Path:
        # Imported here: the guard loads Redis, which parser-child operations that only
        # need the pixel limit must not do.
        from app.core.security.file_security._concurrency import image_guard

        async with image_guard():
            return await _shielded_to_thread(_strip_image_from_path, file_path)

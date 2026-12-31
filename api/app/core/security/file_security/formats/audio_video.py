"""Best-effort audio and video metadata stripping."""

import logging
import shutil
from pathlib import Path

import mutagen
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4Cover, MP4Tags

from app.core.security.async_utils import shielded_to_thread as _shielded_to_thread
from app.core.security.file_security._concurrency import _get_concurrency_guard
from app.core.security.file_security.contracts.sanitizer import FileSanitizer
from app.core.security.file_security.formats.jpeg import strip_jpeg_metadata
from app.core.security.processing_paths import make_processing_temp_path as _make_temp_path
from app.core.security.sandbox import async_sandboxed_run, rewrite_size_limit

logger = logging.getLogger(__name__)

_VIDEO_EXTENSION_HINTS: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/ogg": ".ogv",
}

_AUDIO_FILENAME_HINTS: dict[str, str] = {
    "audio/mpeg": "audio.mp3",
    "audio/mp3": "audio.mp3",
    "audio/flac": "audio.flac",
    "audio/x-flac": "audio.flac",
    "audio/ogg": "audio.ogg",
    "audio/wav": "audio.wav",
    "audio/x-wav": "audio.wav",
    "audio/mp4": "audio.m4a",
    "audio/x-m4a": "audio.m4a",
    "audio/aac": "audio.aac",
    "audio/x-aac": "audio.aac",
}


async def _strip_video_from_path(file_path: Path, mime_type: str) -> Path:
    """Remove metadata from video files using ffmpeg on disk (stream copy, no re-encoding)."""
    ext = _VIDEO_EXTENSION_HINTS.get(mime_type, ".mp4")

    dst_name = str(_make_temp_path(suffix=ext))
    success = False
    try:
        async with _get_concurrency_guard("subprocess"):
            result = await async_sandboxed_run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(file_path),
                    # Every audio and subtitle track, but no data track: phones and
                    # action cameras store GPS positions there.
                    "-map",
                    "0:v?",
                    "-map",
                    "0:a?",
                    "-map",
                    "0:s?",
                    "-map_metadata",
                    "-1",
                    "-c",
                    "copy",
                    dst_name,
                ],
                ro_paths=[file_path],
                rw_paths=[dst_name],
                timeout=30,
                file_size_limit_bytes=rewrite_size_limit(file_path),
            )
        if result.returncode != 0:
            stderr_str = result.stderr.decode("utf-8", errors="replace")
            logger.warning(
                "ffmpeg metadata strip path failed (rc=%d): %s",
                result.returncode,
                stderr_str[-500:],
            )
            return file_path
        success = True
        return Path(dst_name)
    finally:
        if not success:
            Path(dst_name).unlink(missing_ok=True)


def _clean_cover(tags: object) -> bytes | None:
    """Return the JPEG cover without its own metadata: the thumbnail is made from it."""
    if isinstance(tags, ID3):
        covers = [bytes(frame.data) for frame in tags.getall("APIC")]
    elif isinstance(tags, MP4Tags):
        covers = [bytes(cover) for cover in tags.get("covr", [])]
    else:
        return None
    for cover in covers:
        try:
            return strip_jpeg_metadata(cover)
        except ValueError:
            continue
    return None


def _strip_audio_from_path(file_path: Path, mime_type: str) -> Path:
    """Remove ID3/Vorbis/MP4 tags from audio files on disk."""
    new_path = _make_temp_path()
    success = False
    try:
        shutil.copyfile(file_path, new_path)

        hint = _AUDIO_FILENAME_HINTS.get(mime_type, "audio.mp3")
        audio = mutagen.File(str(new_path), filename=hint)
        if audio is None or audio.tags is None:
            return file_path

        cover = _clean_cover(audio.tags)
        audio.delete()
        if cover is not None:
            if audio.tags is None:
                audio.add_tags()
            if isinstance(audio.tags, ID3):
                audio.tags.add(APIC(encoding=0, mime="image/jpeg", type=3, desc="", data=cover))
            else:
                audio.tags["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        audio.save()
        success = True
        return new_path
    except Exception as exc:
        logger.warning("Audio metadata strip failed: %s", exc)
        return file_path
    finally:
        if not success:
            new_path.unlink(missing_ok=True)


class VideoSanitizer(FileSanitizer):
    fail_closed = False

    def handles(self, mime_type: str) -> bool:
        return mime_type.startswith("video/")

    async def strip(self, file_path: Path, mime_type: str) -> Path:
        return await _strip_video_from_path(file_path, mime_type)


class AudioSanitizer(FileSanitizer):
    fail_closed = False

    def handles(self, mime_type: str) -> bool:
        return mime_type.startswith("audio/")

    async def strip(self, file_path: Path, mime_type: str) -> Path:
        return await _shielded_to_thread(_strip_audio_from_path, file_path, mime_type)

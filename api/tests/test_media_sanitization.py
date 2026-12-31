"""Audio and video metadata removal on files produced by ffmpeg."""

import io
import json
import shutil
import subprocess
from pathlib import Path

import mutagen
import pytest
from PIL import Image

from app.core.security.file_security.formats import audio_video

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def _ffmpeg(*arguments: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *arguments], check=True)


def _jpeg_with_author() -> bytes:
    exif = Image.Exif()
    exif[0x013B] = "Secret Author"
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()


@pytest.mark.parametrize(("suffix", "mime"), [(".mp3", "audio/mpeg"), (".m4a", "audio/mp4")])
def test_cover_survives_without_any_other_tag(tmp_path, suffix, mime):
    cover, source = tmp_path / "cover.jpg", tmp_path / f"song{suffix}"
    cover.write_bytes(_jpeg_with_author())
    _ffmpeg(
        *("-f", "lavfi", "-i", "sine=duration=1", "-i", str(cover)),
        *("-map", "0", "-map", "1", "-c:v", "copy", "-disposition:v", "attached_pic"),
        *("-metadata", "artist=Secret Artist", str(source)),
    )
    assert b"Secret Author" in source.read_bytes()

    clean = audio_video._strip_audio_from_path(source, mime)

    data = clean.read_bytes()
    assert clean != source
    assert b"Secret" not in data
    tags = mutagen.File(str(clean), filename=f"song{suffix}").tags
    assert len(tags.getall("APIC") if suffix == ".mp3" else tags["covr"]) == 1
    _ffmpeg("-i", str(clean), "-map", "0:v:0", "-frames:v", "1", str(tmp_path / "out.png"))


@pytest.mark.asyncio
async def test_video_keeps_every_audio_track_and_loses_its_metadata(tmp_path, monkeypatch):
    source = tmp_path / "lecture.mp4"
    _ffmpeg(
        *("-f", "lavfi", "-i", "testsrc=duration=1:size=64x64"),
        *("-f", "lavfi", "-i", "sine=duration=1", "-f", "lavfi", "-i", "sine=f=880:duration=1"),
        *("-map", "0", "-map", "1", "-map", "2", "-metadata", "title=Secret Title"),
        *("-timecode", "01:00:00:00", str(source)),
    )

    async def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(cmd, capture_output=True, check=False)

    monkeypatch.setattr(audio_video, "async_sandboxed_run", run)
    clean = await audio_video._strip_video_from_path(source, "video/mp4")

    assert clean != source
    assert b"Secret Title" not in Path(clean).read_bytes()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(clean)],
        capture_output=True,
        check=True,
    )
    kinds = [stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]]
    assert kinds == ["video", "audio", "audio"]

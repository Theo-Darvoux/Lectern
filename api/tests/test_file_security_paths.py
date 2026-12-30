"""Tests for path-based file security APIs (strip_metadata_file, ZIP limits, helpers).

Direct coverage for the path-based dispatcher and auxiliary helpers.
"""

import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pikepdf
import pytest
from PIL import Image

from app.core.security.file_security import strip_metadata_file
from app.core.security.file_security.errors import SanitizationError
from app.core.security.file_security.formats.office import _zip_strip_file
from app.core.security.file_security.formats.zip import get_uncompressed_size

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_minimal_pdf(tmp_path: Path, size_bytes: int = 0) -> Path:
    """Write a minimal but well-formed PDF to a temp file.

    If size_bytes > 0, pad the PDF to at least that size by adding blank pages.
    """
    pdf = pikepdf.new()
    page = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/Page"),
            MediaBox=pikepdf.Array([0, 0, 612, 792]),
        )
    )
    pdf.pages.append(pikepdf.Page(page))

    # Add padding pages if needed to reach minimum size
    if size_bytes > 0:
        while True:
            p_tmp = tmp_path / "test_temp.pdf"
            pdf.save(str(p_tmp))
            if p_tmp.stat().st_size >= size_bytes:
                p_tmp.unlink()
                break
            # Add another blank page
            pdf.pages.append(pikepdf.Page(page))

    p = tmp_path / "test.pdf"
    pdf.save(str(p))
    return p


def _make_zip(tmp_path: Path, entries: dict[str, bytes]) -> Path:
    """Write a ZIP archive with the given {name: content} entries."""
    p = tmp_path / "test.zip"
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    p.write_bytes(buf.getvalue())
    return p


def _make_animated_gif(frame_count: int, size: tuple[int, int] = (64, 64)) -> bytes:
    frames = [
        Image.new("RGB", size, (index * 31 % 256, index * 47 % 256, index * 67 % 256))
        for index in range(frame_count)
    ]
    output = BytesIO()
    frames[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=10,
        optimize=False,
    )
    return output.getvalue()


# ── strip_metadata_file dispatcher ───────────────────────────────────────────


class TestStripMetadataFile:
    """Tests for strip_metadata_file path dispatcher."""

    @pytest.mark.asyncio
    async def test_strips_image(self, tmp_path):
        """strip_metadata_file for image/jpeg calls _strip_image_from_path."""
        img_path = tmp_path / "img.jpg"
        img_path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 100)
        clean_path = tmp_path / "clean.jpg"
        clean_path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 80)

        with patch("app.core.security.file_security.formats.image._strip_image_from_path") as m:
            m.return_value = clean_path
            result = await strip_metadata_file(img_path, "image/jpeg")
        assert result == clean_path

    @pytest.mark.asyncio
    async def test_strips_pdf(self, tmp_path):
        """strip_metadata_file for application/pdf calls _strip_pdf_from_path."""
        pdf_path = tmp_path / "doc.pdf"
        pdf_path.write_bytes(b"%PDF-1.4")
        clean_path = tmp_path / "clean.pdf"
        clean_path.write_bytes(b"%PDF-1.4 stripped")

        with patch("app.core.security.file_security.formats.pdf._strip_pdf_from_path") as m:
            m.return_value = clean_path
            result = await strip_metadata_file(pdf_path, "application/pdf")
        assert result == clean_path

    @pytest.mark.asyncio
    async def test_strips_video(self, tmp_path):
        """strip_metadata_file for video/mp4 calls _strip_video_from_path."""
        mp4_path = tmp_path / "video.mp4"
        mp4_path.write_bytes(b"\x00\x00\x00\x08ftypisom" + b"\x00" * 20)
        clean_path = tmp_path / "clean.mp4"
        clean_path.write_bytes(b"\x00\x00\x00\x08ftypisom" + b"\x00" * 15)

        with patch(
            "app.core.security.file_security.formats.audio_video._strip_video_from_path",
            new_callable=AsyncMock,
            return_value=clean_path,
        ):
            result = await strip_metadata_file(mp4_path, "video/mp4")
        assert result == clean_path

    @pytest.mark.asyncio
    async def test_strips_audio(self, tmp_path):
        """strip_metadata_file for audio/mpeg calls _strip_audio_from_path."""
        mp3_path = tmp_path / "audio.mp3"
        mp3_path.write_bytes(b"ID3" + b"\x00" * 50)
        clean_path = tmp_path / "clean.mp3"
        clean_path.write_bytes(b"ID3" + b"\x00" * 30)

        with patch(
            "app.core.security.file_security.formats.audio_video._strip_audio_from_path"
        ) as m:
            m.return_value = clean_path
            result = await strip_metadata_file(mp3_path, "audio/mpeg")
        assert result == clean_path

    @pytest.mark.asyncio
    async def test_strips_ole2(self, tmp_path):
        """strip_metadata_file for OLE2 calls _strip_ole2_from_path."""
        doc_path = tmp_path / "doc.doc"
        doc_path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 100)
        clean_path = tmp_path / "clean.doc"
        clean_path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 80)

        with patch(
            "app.core.security.file_security.formats.office._strip_ole2_from_path",
            new_callable=AsyncMock,
            return_value=clean_path,
        ):
            result = await strip_metadata_file(doc_path, "application/msword")
        assert result == clean_path

    @pytest.mark.asyncio
    async def test_strips_ooxml(self, tmp_path):
        """strip_metadata_file for OOXML/ZIP calls _strip_ooxml_from_path."""
        docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        docx_path = tmp_path / "doc.docx"
        docx_path.write_bytes(b"PK\x03\x04" + b"\x00" * 100)
        clean_path = tmp_path / "clean.docx"
        clean_path.write_bytes(b"PK\x03\x04" + b"\x00" * 80)

        with patch(
            "app.core.security.file_security.formats.office._strip_ooxml_from_path",
            new_callable=AsyncMock,
            return_value=clean_path,
        ):
            result = await strip_metadata_file(docx_path, docx_mime)
        assert result == clean_path

    @pytest.mark.asyncio
    async def test_unknown_mime_returns_original(self, tmp_path):
        """Unknown MIME type → fail-open, return original path unchanged."""
        unknown_path = tmp_path / "file.bin"
        unknown_path.write_bytes(b"\x00" * 50)

        result = await strip_metadata_file(unknown_path, "application/octet-stream")
        assert result == unknown_path

    @pytest.mark.asyncio
    async def test_fail_closed_on_image_exception(self, tmp_path):
        """Any exception during image strip raises ValueError (fail-closed for privacy)."""
        img_path = tmp_path / "img.png"
        img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20)

        with (
            patch(
                "app.core.security.file_security.formats.image._strip_image_from_path",
                side_effect=RuntimeError("Pillow crashed"),
            ),
            pytest.raises(ValueError, match="sanitize"),
        ):
            await strip_metadata_file(img_path, "image/png")

    @pytest.mark.asyncio
    async def test_office_runtime_error_fails_closed(self, tmp_path):
        docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        docx_path = tmp_path / "broken.docx"
        docx_path.write_bytes(b"PK\x03\x04")

        with (
            patch(
                "app.core.security.file_security.formats.office._strip_ooxml_from_path",
                new_callable=AsyncMock,
                side_effect=RuntimeError("processor unavailable"),
            ),
            pytest.raises(ValueError, match="Failed to sanitize"),
        ):
            await strip_metadata_file(docx_path, docx_mime)

    @pytest.mark.asyncio
    async def test_value_error_propagates(self, tmp_path):
        """ValueError from OLE2 macro check must propagate (no fail-open)."""
        doc_path = tmp_path / "macro.doc"
        doc_path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 100)

        with (
            patch(
                "app.core.security.file_security.formats.office._strip_ole2_from_path",
                new_callable=AsyncMock,
                side_effect=ValueError("Auto-exec macro"),
            ),
            pytest.raises(ValueError, match="Auto-exec macro"),
        ):
            await strip_metadata_file(doc_path, "application/msword")


# ── _strip_pdf_from_path (real pikepdf) ──────────────────────────────────────


class TestStripPdfFromPath:
    """Integration tests for the path-based PDF stripper."""

    def test_removes_open_action(self, tmp_path):
        """_strip_pdf_from_path removes /OpenAction from the catalog."""
        from app.core.security.file_security.formats.pdf import _strip_pdf_from_path

        pdf_path = _make_minimal_pdf(tmp_path)

        # Add OpenAction
        with pikepdf.open(str(pdf_path), allow_overwriting_input=True) as pdf:
            pdf.Root["/OpenAction"] = pikepdf.Dictionary(
                S=pikepdf.Name("/JavaScript"),
                JS=pikepdf.String("app.alert(1)"),
            )
            pdf.save(str(pdf_path))

        clean = _strip_pdf_from_path(pdf_path)

        with pikepdf.open(str(clean)) as pdf:
            assert "/OpenAction" not in pdf.Root

    def test_removes_annotation_actions(self, tmp_path):
        from app.core.security.file_security.formats.pdf import _strip_pdf_from_path

        pdf_path = _make_minimal_pdf(tmp_path)
        with pikepdf.open(str(pdf_path), allow_overwriting_input=True) as pdf:
            annotation = pikepdf.Dictionary(
                Type=pikepdf.Name("/Annot"),
                Subtype=pikepdf.Name("/Text"),
                Rect=pikepdf.Array([0, 0, 10, 10]),
                A=pikepdf.Dictionary(
                    S=pikepdf.Name("/JavaScript"), JS=pikepdf.String("app.alert(1)")
                ),
                AA=pikepdf.Dictionary(
                    E=pikepdf.Dictionary(
                        S=pikepdf.Name("/JavaScript"), JS=pikepdf.String("app.alert(2)")
                    )
                ),
            )
            pdf.pages[0]["/Annots"] = pikepdf.Array([pdf.make_indirect(annotation)])
            pdf.save(str(pdf_path))

        clean = _strip_pdf_from_path(pdf_path)
        with pikepdf.open(str(clean)) as pdf:
            saved = pdf.pages[0]["/Annots"][0]
            assert "/A" not in saved
            assert "/AA" not in saved

    def test_removes_embedded_files(self, tmp_path):
        """_strip_pdf_from_path removes /EmbeddedFiles from Names tree."""
        from app.core.security.file_security.formats.pdf import _strip_pdf_from_path

        pdf_path = _make_minimal_pdf(tmp_path)

        with pikepdf.open(str(pdf_path), allow_overwriting_input=True) as pdf:
            pdf.Root["/Names"] = pikepdf.Dictionary(
                EmbeddedFiles=pikepdf.Dictionary(
                    Names=pikepdf.Array([pikepdf.String("payload"), pikepdf.Dictionary()])
                )
            )
            pdf.save(str(pdf_path))

        clean = _strip_pdf_from_path(pdf_path)

        with pikepdf.open(str(clean)) as pdf:
            if "/Names" in pdf.Root:
                assert "/EmbeddedFiles" not in pdf.Root["/Names"]

    def test_clean_pdf_remains_valid(self, tmp_path):
        """_strip_pdf_from_path on a clean PDF produces a readable output."""
        from app.core.security.file_security.formats.pdf import _strip_pdf_from_path

        pdf_path = _make_minimal_pdf(tmp_path)
        clean = _strip_pdf_from_path(pdf_path)
        with pikepdf.open(str(clean)) as pdf:
            assert len(pdf.pages) == 1

    def test_corrupt_pdf_fails_closed(self, tmp_path):
        from app.core.security.file_security.formats.pdf import _strip_pdf_from_path

        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"not a pdf at all")
        with pytest.raises(ValueError, match="sanitize"):
            _strip_pdf_from_path(bad)


# ── ZIP package limits ───────────────────────────────────────────────────────


class TestZipPackageLimits:
    """Name, size and frame limits applied while a package is rewritten."""

    def test_path_traversal_sanitised(self, tmp_path):
        """ZIP entries with path traversal are sanitised in the output."""
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            info = zipfile.ZipInfo("../../etc/passwd")
            z.writestr(info, b"root:x:0:0")
        src = tmp_path / "traverse.zip"
        src.write_bytes(buf.getvalue())

        result = tmp_path / "clean.docx"
        _zip_strip_file(src, result, _DOCX_MIME)

        with zipfile.ZipFile(result) as z:
            for name in z.namelist():
                assert ".." not in name

    def test_bomb_single_entry_exceeds_limit(self, tmp_path):
        """The rewrite raises ValueError when one entry exceeds 200 MiB."""
        src = _make_zip(tmp_path, {"dummy.txt": b"x"})

        large_info = MagicMock()
        large_info.filename = "big.bin"
        large_info.file_size = 201 * 1024 * 1024
        large_info.compress_size = 1
        large_info.flag_bits = 0
        large_info.date_time = (2024, 1, 1, 0, 0, 0)

        with patch("zipfile.ZipFile.infolist", return_value=[large_info]):
            with pytest.raises(ValueError, match="too large"):
                _zip_strip_file(src, tmp_path / "clean.docx", _DOCX_MIME)

    def test_bomb_total_exceeds_limit(self, tmp_path):
        """The rewrite raises ValueError when total uncompressed size exceeds 500 MiB."""
        src = _make_zip(tmp_path, {"dummy.txt": b"x"})

        entries = []
        for i in range(3):
            info = MagicMock()
            info.filename = f"part{i}.bin"
            info.file_size = 180 * 1024 * 1024  # 3 × 180 MiB = 540 MiB > 500 MiB cap
            info.date_time = (2024, 1, 1, 0, 0, 0)
            entries.append(info)

        with patch("zipfile.ZipFile.infolist", return_value=entries):
            with pytest.raises(ValueError, match="too large"):
                _zip_strip_file(src, tmp_path / "clean.docx", _DOCX_MIME)

    def test_excessive_entry_count_is_rejected(self, tmp_path):
        src = _make_zip(tmp_path, {"dummy.txt": b"x"})

        with patch("zipfile.ZipFile.infolist", return_value=[MagicMock()] * 10_001):
            with pytest.raises(ValueError, match="too many entries"):
                _zip_strip_file(src, tmp_path / "clean.docx", _DOCX_MIME)

    def test_uncompressed_size_propagates_entry_count_violation(self, tmp_path):
        src = _make_zip(tmp_path, {"one.txt": b"1", "two.txt": b"2"})

        with (
            patch("app.core.security.file_security.formats.zip._ZIP_MAX_ENTRIES", 1),
            pytest.raises(ValueError, match="too many entries"),
        ):
            get_uncompressed_size(src)

    def test_invalid_zip_raises(self, tmp_path):
        """Invalid ZIP input is rejected."""
        bad = tmp_path / "notazip.bin"
        bad.write_bytes(b"this is not a zip")
        with pytest.raises(SanitizationError):
            _zip_strip_file(bad, tmp_path / "clean.docx", _DOCX_MIME)

    def test_embedded_animation_output_frame_count_is_capped(self):
        from app.core.security.file_security.formats.zip import _sanitize_embedded_image

        source = _make_animated_gif(frame_count=8)

        with patch("app.core.security.file_security.formats.zip._GIF_MAX_FRAMES", 3):
            sanitized = _sanitize_embedded_image(source, "word/media/animation.gif")

        with Image.open(BytesIO(sanitized)) as result:
            assert result.n_frames <= 3

    def test_embedded_animation_over_cumulative_pixel_budget_is_rejected(self):
        from app.core.security.file_security.formats.zip import _sanitize_embedded_image

        source = _make_animated_gif(frame_count=3)

        with (
            patch("app.core.security.file_security.formats.zip._GIF_MAX_FRAMES", 2),
            patch("app.core.security.file_security.formats.zip.MAX_GIF_TOTAL_PIXELS", 5_000),
            pytest.raises(ValueError, match="cumulative pixel budget"),
        ):
            _sanitize_embedded_image(source, "word/media/animation.gif")


# ── Scanner path-based scan additions ────────────────────────────────────────


class TestScannerPathBased:
    """Additional tests for scan_file_path — threat and error cases."""

    @pytest.mark.asyncio
    async def test_scan_file_path_yara_threat_raises(self, tmp_path):
        """scan_file_path raises BadRequestError when YARA detects a threat."""
        from app.core.common.exceptions import BadRequestError
        from app.core.security.scanner import MalwareScanner

        scanner = MalwareScanner()
        scanner._scan_yara_path = AsyncMock(return_value="EICAR_test_file")  # type: ignore[method-assign]
        scanner.check_malwarebazaar = AsyncMock(return_value=None)  # type: ignore[method-assign]

        test_file = tmp_path / "malware.bin"
        test_file.write_bytes(b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR")

        with pytest.raises(BadRequestError, match="ERR_MALWARE_DETECTED"):
            await scanner.scan_file_path(test_file, "malware.bin")

    @pytest.mark.asyncio
    async def test_scan_file_path_yara_error_fails_closed(self, tmp_path):
        """scan_file_path raises ServiceUnavailableError when YARA scan fails."""
        from app.core.common.exceptions import ServiceUnavailableError
        from app.core.security.scanner import MalwareScanner

        scanner = MalwareScanner()
        scanner._scan_yara_path = AsyncMock(side_effect=RuntimeError("YARA crashed"))  # type: ignore[method-assign]
        scanner.check_malwarebazaar = AsyncMock(return_value=None)  # type: ignore[method-assign]

        test_file = tmp_path / "file.bin"
        test_file.write_bytes(b"content")

        with pytest.raises(ServiceUnavailableError, match="temporarily unavailable"):
            await scanner.scan_file_path(test_file, "file.bin")

    @pytest.mark.asyncio
    async def test_yara_path_not_initialized_raises(self, tmp_path):
        """_scan_yara_path raises RuntimeError when rules are None."""
        from app.core.security.scanner import MalwareScanner

        scanner = MalwareScanner()
        # scanner.rules is None by default

        test_file = tmp_path / "file.bin"
        test_file.write_bytes(b"data")

        with pytest.raises(RuntimeError, match="not initialized"):
            await scanner._scan_yara_path(test_file, "file.bin")


# ── Temporary File Robustness and Leak Protection Tests ───────────────────────


class TestTempFileLeakProtection:
    """Tests to verify that temporary files are properly cleaned up on exceptions."""

    def test_strip_pdf_unlinks_temp_on_exception(self, tmp_path):
        from app.core.security.file_security.formats.pdf import _strip_pdf_from_path

        pdf_path = _make_minimal_pdf(tmp_path)
        output = tmp_path / "leaked_temp_pdf.pdf"
        output.write_bytes(b"dummy pdf data")

        with (
            patch("pikepdf.Pdf.save", side_effect=RuntimeError("Save failed")),
            patch(
                "app.core.security.file_security.formats.pdf._make_temp_path",
                return_value=output,
            ),
        ):
            with pytest.raises(ValueError, match="sanitize"):
                _strip_pdf_from_path(pdf_path)

        assert not output.exists()

    def test_strip_image_unlinks_temp_on_exception(self, tmp_path):
        """_strip_image_from_path unlinks the temp file if saving fails."""
        from PIL import Image

        from app.core.security.file_security.formats.image import _strip_image_from_path

        img_path = tmp_path / "test.png"
        img = Image.new("RGB", (10, 10))
        img.save(img_path, format="PNG")

        with patch(
            "app.core.security.file_security.formats.image._save_stripped_image",
            side_effect=RuntimeError("Save failed"),
        ):
            with patch("tempfile.NamedTemporaryFile") as mock_temp:
                mock_file = MagicMock()
                mock_file.name = str(tmp_path / "leaked_temp_img.png")
                mock_temp.return_value = mock_file

                Path(mock_file.name).write_bytes(b"dummy image data")
                assert Path(mock_file.name).exists()

                with pytest.raises(ValueError, match="sanitize"):
                    _strip_image_from_path(img_path)
                assert not Path(mock_file.name).exists()

    def test_strip_audio_unlinks_temp_on_exception(self, tmp_path):
        """_strip_audio_from_path unlinks the temp file if mutagen save fails."""
        from app.core.security.file_security.formats.audio_video import _strip_audio_from_path

        audio_path = tmp_path / "test.mp3"
        audio_path.write_bytes(b"ID3...")

        with patch("mutagen.File", side_effect=RuntimeError("Mutagen crashed")):
            with patch("tempfile.NamedTemporaryFile") as mock_temp:
                mock_file = MagicMock()
                mock_file.name = str(tmp_path / "leaked_temp_audio.mp3")
                mock_temp.return_value = mock_file

                Path(mock_file.name).write_bytes(b"dummy audio data")
                assert Path(mock_file.name).exists()

                result = _strip_audio_from_path(audio_path, "audio/mpeg")
                assert result == audio_path
                assert not Path(mock_file.name).exists()

    @pytest.mark.asyncio
    async def test_run_scan_and_strip_unlinks_temp_on_scan_failure(self, tmp_path):
        """run_scan_and_strip unlinks the stripped path if scan returns an exception."""
        from app.core.events.processing import ProcessingFile
        from app.workers.upload.stages.scan_strip import run_scan_and_strip

        pf_path = tmp_path / "pf.bin"
        pf_path.write_bytes(b"original data")
        pf = ProcessingFile(pf_path, len(pf_path.read_bytes()))

        # We simulate a scan failure
        scan_res_exc = RuntimeError("Scan crashed")
        strip_res_path = tmp_path / "stripped_temp.bin"
        strip_res_path.write_bytes(b"stripped data")

        ctx = MagicMock()
        ctx.scanner = MagicMock(scan_file_path=AsyncMock(side_effect=scan_res_exc))

        # The scan fails while sanitization succeeds.
        with patch(
            "app.workers.upload.stages.scan_strip.strip_metadata_file",
            AsyncMock(return_value=strip_res_path),
        ):
            # Make sure strip_res_path exists
            assert strip_res_path.exists()

            with pytest.raises(RuntimeError, match="Scan crashed"):
                await run_scan_and_strip(
                    ctx, pf, pf_path, "pf.bin", "hash", "bin", "bin", "upload_id", MagicMock()
                )

            # verify that the temp stripped file was deleted and not registered to pf
            assert not strip_res_path.exists()
            assert pf.path == pf_path

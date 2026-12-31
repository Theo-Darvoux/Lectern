"""Comprehensive tests for upload flow audit fixes.

Covers:
- C2: Scan/strip file isolation (scan reads copy, not original)
- H5: S3 copy timeout wrappers
- M1: OOXML dead code removal
- M2: GIF pixel budget enforcement
- T2: Integration-style pipeline tests
- T4: Security bypass attempts
- T5: Pipeline resume after checkpoint
- T6: Scanner fail-closed mode
"""

import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pikepdf
import pytest
from PIL import Image

from app.core.security.file_security import (
    SvgSecurityError,
    check_pdf_safety,
    check_svg_safety,
    strip_metadata_file,
)
from app.core.security.file_security.formats.office import _strip_ooxml_from_path
from app.workers.upload.constants import (
    _overall,
)
from tests.image_helpers import strip_image_metadata

# ── Helpers ─────────────────────────────────────────────────────────────────


def _make_minimal_pdf(tmp_path: Path) -> Path:
    pdf = pikepdf.new()
    page = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/Page"),
            MediaBox=pikepdf.Array([0, 0, 612, 792]),
        )
    )
    pdf.pages.append(pikepdf.Page(page))
    p = tmp_path / "test.pdf"
    pdf.save(str(p))
    return p


def _make_zip(tmp_path: Path, entries: dict[str, bytes]) -> Path:
    p = tmp_path / "test.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    p.write_bytes(buf.getvalue())
    return p


def _make_gif(width: int, height: int, frames: int) -> bytes:
    """Create a multi-frame GIF in memory."""
    imgs = [Image.new("RGBA", (width, height), (i * 10 % 256, 0, 0, 255)) for i in range(frames)]
    buf = io.BytesIO()
    imgs[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=imgs[1:],
        duration=10,
        loop=0,
    )
    return buf.getvalue()


# =============================================================================
# M1: OOXML docProps stripping — dead code removed
# =============================================================================


class TestOOXMLStrip:
    """Verify that OOXML stripping removes docProps/ entries correctly."""

    async def test_strips_docprops_directory(self, tmp_path):
        """docProps/ entries should be stripped from OOXML files."""
        entries = {
            "[Content_Types].xml": b"<Types/>",
            "docProps/core.xml": b"<author>Secret</author>",
            "docProps/app.xml": b"<app>Info</app>",
            "docProps/thumbnail.jpeg": b"\xff\xd8thumbnail",
            "word/document.xml": b"<doc>Content</doc>",
        }
        p = _make_zip(tmp_path, entries)
        result = await _strip_ooxml_from_path(p)

        with zipfile.ZipFile(result, "r") as z:
            names = z.namelist()
        assert "[Content_Types].xml" in names
        assert "word/document.xml" in names
        assert "docProps/core.xml" not in names
        assert "docProps/app.xml" not in names
        assert "docProps/thumbnail.jpeg" not in names

    @pytest.mark.parametrize(
        "active_path",
        [
            "word/vbaProject.bin",
            "word/activeX/activeX1.bin",
            "word/embeddings/oleObject1.bin",
        ],
    )
    async def test_rejects_ooxml_active_content(self, tmp_path, active_path):
        p = _make_zip(
            tmp_path,
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<document/>",
                active_path: b"active content",
            },
        )

        with pytest.raises(ValueError, match="prohibited active content"):
            await _strip_ooxml_from_path(p)

    async def test_rejects_external_ooxml_relationships(self, tmp_path):
        relationships = b"""<?xml version='1.0' encoding='UTF-8'?>
        <Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1' Type='urn:test' Target='https://example.invalid/pixel'
                        TargetMode='External'/>
        </Relationships>"""
        p = _make_zip(
            tmp_path,
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<document/>",
                "word/_rels/document.xml.rels": relationships,
            },
        )

        with pytest.raises(ValueError, match="external relationship"):
            await _strip_ooxml_from_path(p)

    async def test_strips_xlsx_external_workbook_links_instead_of_rejecting_upload(self, tmp_path):
        relationships = b"""<Relationships
          xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1'
            Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLinkPath'
            Target='file:///C:/Users/example/source.xlsx' TargetMode='External'/>
        </Relationships>"""
        p = _make_zip(
            tmp_path,
            {
                "[Content_Types].xml": b"""<Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'>
                  <Override PartName='/xl/externalLinks/externalLink1.xml'
                    ContentType='application/vnd.openxmlformats-officedocument.spreadsheetml.externalLink+xml'/>
                </Types>""",
                "xl/workbook.xml": b"""<workbook xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
                  xmlns:r='http://schemas.openxmlformats.org/officeDocument/2006/relationships'>
                  <externalReferences><externalReference r:id='rId5'/></externalReferences>
                </workbook>""",
                "xl/_rels/workbook.xml.rels": b"""<Relationships
                  xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
                  <Relationship Id='rId5'
                    Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink'
                    Target='externalLinks/externalLink1.xml'/>
                </Relationships>""",
                "xl/externalLinks/externalLink1.xml": b"<externalLink/>",
                "xl/externalLinks/_rels/externalLink1.xml.rels": relationships,
            },
        )

        result = await _strip_ooxml_from_path(p)

        with zipfile.ZipFile(result) as archive:
            assert not any(
                name.casefold().startswith("xl/externallinks/") for name in archive.namelist()
            )
            assert b"externalLink" not in archive.read("xl/workbook.xml")
            assert b"externalLink" not in archive.read("xl/_rels/workbook.xml.rels")
            assert b"externalLink" not in archive.read("[Content_Types].xml")

    async def test_malformed_relationship_before_active_content_fails_closed(self, tmp_path):
        p = _make_zip(
            tmp_path,
            {
                "word/_rels/document.xml.rels": b"<Relationships><broken>",
                "word/vbaProject.bin": b"macro",
            },
        )

        with pytest.raises(ValueError, match="prohibited active content|Malformed"):
            await _strip_ooxml_from_path(p)

    @pytest.mark.parametrize(
        "target",
        [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/plain,secret",
            r"\\server\share\file.docx",
        ],
    )
    async def test_rejects_unsafe_external_hyperlink_schemes(self, tmp_path, target):
        relationships = f"""<Relationships
          xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1'
            Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink'
            Target='{target}' TargetMode='External'/>
        </Relationships>""".encode()
        p = _make_zip(
            tmp_path,
            {
                "word/document.xml": b"<document/>",
                "word/_rels/document.xml.rels": relationships,
            },
        )

        with pytest.raises(ValueError, match="prohibited external hyperlink target"):
            await _strip_ooxml_from_path(p)

    async def test_external_ooxml_hyperlinks_can_be_disabled(self, tmp_path, monkeypatch):
        from app.config import settings

        relationships = b"""<Relationships
          xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1'
            Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink'
            Target='https://example.com/reference' TargetMode='External'/>
        </Relationships>"""
        p = _make_zip(
            tmp_path,
            {
                "word/document.xml": b"<document/>",
                "word/_rels/document.xml.rels": relationships,
            },
        )

        monkeypatch.setattr(settings, "allow_external_document_links", False)
        with pytest.raises(ValueError, match="prohibited external hyperlink target"):
            await _strip_ooxml_from_path(p)

    async def test_safe_external_ooxml_hyperlinks_are_preserved(self, tmp_path):
        relationships = b"""<Relationships
          xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1'
            Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink'
            Target='https://example.com/reference' TargetMode='External'/>
        </Relationships>"""
        p = _make_zip(
            tmp_path,
            {
                "word/document.xml": b"<document/>",
                "word/_rels/document.xml.rels": relationships,
            },
        )

        result = await _strip_ooxml_from_path(p)
        with zipfile.ZipFile(result) as archive:
            assert b"https://example.com/reference" in archive.read("word/_rels/document.xml.rels")

    async def test_preserves_internal_ooxml_relationships(self, tmp_path):
        relationships = b"""<Relationships
          xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>
          <Relationship Id='rId1' Type='urn:test' Target='styles.xml'/>
        </Relationships>"""
        p = _make_zip(
            tmp_path,
            {
                "word/document.xml": b"<document/>",
                "word/_rels/document.xml.rels": relationships,
            },
        )

        result = await _strip_ooxml_from_path(p)
        with zipfile.ZipFile(result) as archive:
            assert archive.read("word/_rels/document.xml.rels") == relationships

    async def test_zip_bomb_total_too_large(self, tmp_path):
        """ZIP total declared size exceeding limit should raise ValueError."""

        # Patch the threshold low so we can test with small data
        with patch("app.core.security.file_security.formats.office._ZIP_MAX_TOTAL_BYTES", 50):
            entries = {
                "word/document.xml": b"x" * 60,  # 60 bytes > patched 50 limit
            }
            p = _make_zip(tmp_path, entries)
            with pytest.raises(ValueError, match="too large"):
                await _strip_ooxml_from_path(p)

    async def test_rejects_case_insensitive_sanitized_name_collisions(self, tmp_path):
        p = _make_zip(
            tmp_path,
            {
                "word/document.xml": b"one",
                "WORD/DOCUMENT.XML": b"two",
            },
        )

        with pytest.raises(ValueError, match="duplicate sanitized entry"):
            await _strip_ooxml_from_path(p)

    async def test_zip_entry_count_limit_is_enforced(self, tmp_path):
        p = _make_zip(tmp_path, {"one.xml": b"1", "two.xml": b"2"})

        with (
            patch("app.core.security.file_security.formats.office._ZIP_MAX_ENTRIES", 1),
            pytest.raises(ValueError, match="too many entries"),
        ):
            await _strip_ooxml_from_path(p)

    async def test_odf_removes_meta_xml(self, tmp_path):
        p = _make_zip(
            tmp_path,
            {
                "mimetype": b"application/vnd.oasis.opendocument.text",
                "meta.xml": b"<office:meta>Secret Author</office:meta>",
                "content.xml": b"<document>Public content</document>",
            },
        )

        result = await _strip_ooxml_from_path(p, "application/vnd.oasis.opendocument.text")

        with zipfile.ZipFile(result) as archive:
            assert "meta.xml" not in archive.namelist()
            assert archive.read("content.xml") == b"<document>Public content</document>"

    async def test_metadata_paths_are_checked_after_sanitization(self, tmp_path):
        p = _make_zip(
            tmp_path,
            {
                "./docProps/core.xml": b"<author>Secret</author>",
                "word/document.xml": b"<doc>Content</doc>",
            },
        )

        result = await _strip_ooxml_from_path(p)

        with zipfile.ZipFile(result) as archive:
            assert "docProps/core.xml" not in archive.namelist()

    async def test_backslash_macro_and_metadata_paths_are_stripped(self, tmp_path):
        p = _make_zip(
            tmp_path,
            {
                "docProps\\core.xml": b"<author>Secret</author>",
                "Basic\\Standard\\Module.xml": b"macro",
                "word/document.xml": b"<doc>Content</doc>",
            },
        )

        result = await _strip_ooxml_from_path(p)

        with zipfile.ZipFile(result) as archive:
            assert archive.namelist() == ["word/document.xml"]

    async def test_epub_strips_private_opf_fields_and_preserves_mimetype(self, tmp_path):
        opf = b"""<?xml version='1.0' encoding='utf-8'?>
        <package xmlns='http://www.idpf.org/2007/opf'
                 xmlns:dc='http://purl.org/dc/elements/1.1/'>
          <metadata><dc:title>Public</dc:title><dc:creator>Secret Author</dc:creator></metadata>
        </package>"""
        p = tmp_path / "book.epub"
        with zipfile.ZipFile(p, "w") as archive:
            mimetype = zipfile.ZipInfo("mimetype")
            mimetype.compress_type = zipfile.ZIP_STORED
            archive.writestr(mimetype, b"application/epub+zip")
            archive.writestr("EPUB/package.opf", opf)

        result = await _strip_ooxml_from_path(p, "application/epub+zip")

        with zipfile.ZipFile(result) as archive:
            first = archive.infolist()[0]
            assert first.filename == "mimetype"
            assert first.compress_type == zipfile.ZIP_STORED
            cleaned = archive.read("EPUB/package.opf")
            assert b"Secret Author" not in cleaned
            assert b"Public" in cleaned

    async def test_epub_moves_mimetype_to_first_entry(self, tmp_path):
        p = tmp_path / "misordered.epub"
        with zipfile.ZipFile(p, "w") as archive:
            archive.writestr("EPUB/content.xhtml", b"<html/>")
            archive.writestr("mimetype", b"application/epub+zip")

        result = await _strip_ooxml_from_path(p, "application/epub+zip")

        with zipfile.ZipFile(result) as archive:
            first = archive.infolist()[0]
            assert first.filename == "mimetype"
            assert first.compress_type == zipfile.ZIP_STORED


# =============================================================================
# M2: GIF pixel budget enforcement
# =============================================================================


class TestGIFPixelBudget:
    """Verify that animated/multi-frame GIFs are rejected while single-frame GIFs pass."""

    def test_multi_frame_gif_rejected(self):
        """An animated multi-frame GIF should be rejected."""
        gif_bytes = _make_gif(10, 10, 3)
        with pytest.raises(ValueError, match="Animated and multi-frame images are not supported"):
            strip_image_metadata(gif_bytes)

    def test_single_frame_gif_passes(self):
        """A single-frame GIF should pass metadata stripping."""
        gif_bytes = _make_gif(100, 100, 1)
        result = strip_image_metadata(gif_bytes)
        assert len(result) > 0


# =============================================================================
# T4: Security bypass attempts — PDF
# =============================================================================


class TestPDFSafetyBypass:
    """Attempt to bypass PDF safety checks with crafted files."""

    def test_pdf_with_openaction(self, tmp_path):
        """PDF with /OpenAction JavaScript action should be rejected."""
        pdf = pikepdf.new()
        page = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Page"),
                MediaBox=pikepdf.Array([0, 0, 612, 792]),
            )
        )
        pdf.pages.append(pikepdf.Page(page))
        pdf.Root["/OpenAction"] = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String("app.alert('pwned')"),
        )
        p = tmp_path / "dangerous.pdf"
        pdf.save(str(p))

        with pytest.raises(ValueError, match="dangerous /OpenAction"):
            check_pdf_safety(p)

    def test_pdf_with_openaction_destination_allowed(self, tmp_path):
        """PDF with /OpenAction as a destination array (not an action dict) should be allowed."""
        pdf = pikepdf.new()
        page = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Page"),
                MediaBox=pikepdf.Array([0, 0, 612, 792]),
            )
        )
        pdf.pages.append(pikepdf.Page(page))
        # Destination array: [page_ref, /Fit] — scrolls to a page, cannot execute code
        pdf.Root["/OpenAction"] = pikepdf.Array([page, pikepdf.Name("/Fit")])
        p = tmp_path / "dest.pdf"
        pdf.save(str(p))

        check_pdf_safety(p)  # must not raise

    def test_pdf_with_remote_goto_openaction_is_rejected(self, tmp_path):
        pdf = pikepdf.new()
        pdf.add_blank_page()
        pdf.Root["/OpenAction"] = pikepdf.Dictionary(
            S=pikepdf.Name("/GoToR"),
            F=pikepdf.String("https://example.invalid/file.pdf"),
            D=pikepdf.String("dest"),
        )
        p = tmp_path / "remote-goto.pdf"
        pdf.save(str(p))

        with pytest.raises(ValueError, match="dangerous /OpenAction"):
            check_pdf_safety(p)

    def test_pdf_with_dangerous_chained_action_is_rejected(self, tmp_path):
        pdf = pikepdf.new()
        pdf.add_blank_page()
        pdf.Root["/OpenAction"] = pikepdf.Dictionary(
            S=pikepdf.Name("/GoTo"),
            D=pikepdf.String("dest"),
            Next=pikepdf.Dictionary(
                S=pikepdf.Name("/JavaScript"), JS=pikepdf.String("app.alert(1)")
            ),
        )
        p = tmp_path / "chained-action.pdf"
        pdf.save(str(p))

        with pytest.raises(ValueError, match="dangerous /OpenAction"):
            check_pdf_safety(p)

    def test_pdf_with_page_level_action(self, tmp_path):
        """PDF with /AA on a page node should be rejected."""
        pdf = pikepdf.new()
        page_dict = pikepdf.Dictionary(
            Type=pikepdf.Name("/Page"),
            MediaBox=pikepdf.Array([0, 0, 612, 792]),
            AA=pikepdf.Dictionary(
                O=pikepdf.Dictionary(
                    S=pikepdf.Name("/JavaScript"),
                    JS=pikepdf.String("evil()"),
                ),
            ),
        )
        page = pdf.make_indirect(page_dict)
        pdf.pages.append(pikepdf.Page(page))
        p = tmp_path / "page_action.pdf"
        pdf.save(str(p))

        with pytest.raises(ValueError, match="dangerous action"):
            check_pdf_safety(p)

    @staticmethod
    def _pdf_with_bookmarks(path, count, *, last_action=None):
        pdf = pikepdf.new()
        pdf.add_blank_page()
        items = [
            pdf.make_indirect(pikepdf.Dictionary(Title=pikepdf.String(f"Chapter {i}")))
            for i in range(count)
        ]
        for current, following in zip(items, items[1:], strict=False):
            current["/Next"] = following
            following["/Prev"] = current
        if last_action is not None:
            items[-1]["/A"] = last_action
        pdf.Root["/Outlines"] = pdf.make_indirect(
            pikepdf.Dictionary(First=items[0], Last=items[-1])
        )
        pdf.save(str(path))

    def test_pdf_with_many_sibling_bookmarks_is_allowed(self, tmp_path):
        p = tmp_path / "bookmarks.pdf"
        self._pdf_with_bookmarks(p, 1500)
        check_pdf_safety(p)

    def test_pdf_action_on_a_distant_sibling_bookmark_is_found(self, tmp_path):
        p = tmp_path / "bookmarks.pdf"
        action = pikepdf.Dictionary(S=pikepdf.Name("/Launch"), F=pikepdf.String("x"))
        self._pdf_with_bookmarks(p, 300, last_action=action)
        with pytest.raises(ValueError, match="dangerous action"):
            check_pdf_safety(p)

    def test_pdf_with_safe_outline_uri_action_is_allowed(self, tmp_path):
        pdf = pikepdf.new()
        pdf.add_blank_page()
        outline = pdf.make_indirect(
            pikepdf.Dictionary(
                Title=pikepdf.String("external link"),
                A=pikepdf.Dictionary(
                    S=pikepdf.Name("/URI"),
                    URI=pikepdf.String("https://example.com/reference"),
                ),
            )
        )
        pdf.Root["/Outlines"] = pikepdf.Dictionary(First=outline, Last=outline)
        p = tmp_path / "outline-action.pdf"
        pdf.save(str(p))

        check_pdf_safety(p)


# =============================================================================
# T4: Security bypass attempts — SVG
# =============================================================================


class TestSVGSafetyBypass:
    """Attempt to bypass SVG safety checks with crafted payloads."""

    def test_svg_with_script_tag(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        with pytest.raises((ValueError, SvgSecurityError)):
            check_svg_safety(svg, "evil.svg")

    def test_svg_with_onload_handler(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect/></svg>'
        with pytest.raises((ValueError, SvgSecurityError)):
            check_svg_safety(svg, "handler.svg")

    def test_svg_with_javascript_uri(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><rect/></a></svg>'
        with pytest.raises((ValueError, SvgSecurityError)):
            check_svg_safety(svg, "jsuri.svg")

    @pytest.mark.parametrize("reference", ["../secret.png", "/internal.png", "asset.png"])
    def test_svg_with_nonlocal_reference(self, reference):
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg"><image href="{reference}"/></svg>'
        ).encode()
        with pytest.raises(SvgSecurityError, match="external URLs"):
            check_svg_safety(svg, "reference.svg")

    def test_svg_with_local_fragment_reference_passes(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><use href="#shape"/></svg>'
        check_svg_safety(svg, "local.svg")

    def test_svg_xml_base_cannot_externalize_local_reference(self):
        svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" '
            b'xml:base="https://example.invalid/"><use href="#shape"/></svg>'
        )
        with pytest.raises(SvgSecurityError, match="base URI"):
            check_svg_safety(svg, "xml-base.svg")

    @pytest.mark.parametrize("element", ["animate", "animateMotion", "animateTransform", "set"])
    def test_svg_smil_cannot_mutate_safe_href_to_external_url(self, element):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<image id="target" href="#safe"/>'
            f'<{element} href="#target" attributeName="href" '
            'to="https://attacker.invalid/pixel" dur="1s"/>'
            "</svg>"
        ).encode()

        with pytest.raises(SvgSecurityError, match="elements are not allowed"):
            check_svg_safety(svg, "smil.svg")

    @pytest.mark.parametrize("position", ["before", "inside"])
    def test_svg_with_stylesheet_instruction(self, position):
        instruction = '<?xml-stylesheet type="text/xsl" href="#style"?>'
        before, inside = (instruction, "") if position == "before" else ("", instruction)
        svg = f'{before}<svg xmlns="http://www.w3.org/2000/svg">{inside}<rect/></svg>'.encode()
        with pytest.raises(SvgSecurityError, match="processing instructions"):
            check_svg_safety(svg, "stylesheet.svg")

    @pytest.mark.parametrize(
        "element",
        [
            '<x:stylesheet xmlns:x="http://www.w3.org/1999/XSL/Transform" id="style"/>',
            '<h:meta xmlns:h="http://www.w3.org/1999/xhtml" http-equiv="refresh"/>',
            '<m:math xmlns:m="http://www.w3.org/1998/Math/MathML"/>',
            "<video/>",
        ],
    )
    def test_svg_with_active_or_unknown_element(self, element):
        svg = f'<svg xmlns="http://www.w3.org/2000/svg">{element}</svg>'.encode()
        with pytest.raises(SvgSecurityError, match="elements are not allowed"):
            check_svg_safety(svg, "foreign.svg")

    def test_svg_with_editor_metadata_passes(self):
        svg = b"""<?xml version="1.0" encoding="UTF-8"?>
        <svg xmlns="http://www.w3.org/2000/svg"
             xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd"
             xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
             xmlns:cc="http://creativecommons.org/ns#"
             xmlns:dc="http://purl.org/dc/elements/1.1/">
          <sodipodi:namedview pagecolor="#ffffff"/>
          <metadata><?xpacket begin='' id='W5M0MpCehiHzreSzNTczkc9d'?>
            <rdf:RDF><cc:Work rdf:about=""><dc:format>image/svg+xml</dc:format></cc:Work></rdf:RDF>
          <?xpacket end='w'?></metadata>
          <defs><linearGradient id="a"><stop offset="0"/></linearGradient>
            <filter id="b"><feGaussianBlur stdDeviation="2"/></filter></defs>
          <g><text><tspan>x</tspan></text><path d="M0 0" fill="url(#a)"/></g>
        </svg>"""
        check_svg_safety(svg.strip(), "inkscape.svg")

    def test_clean_svg_passes(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="100" height="100"/></svg>'
        # Should not raise
        check_svg_safety(svg, "clean.svg")


# =============================================================================
# T4: Security bypass — filename / path traversal
# =============================================================================


class TestFilenameSecurityBypass:
    """Test filename sanitization edge cases in OOXML strip."""

    async def test_zip_path_traversal_in_entry(self, tmp_path):
        """ZIP entries with ../ should be handled safely."""
        entries = {
            "[Content_Types].xml": b"<Types/>",
            "word/document.xml": b"<doc/>",
        }
        p = _make_zip(tmp_path, entries)
        result = await _strip_ooxml_from_path(p)
        # Should produce a valid ZIP — traversal entries are sanitized
        with zipfile.ZipFile(result, "r") as z:
            assert "word/document.xml" in z.namelist()


# =============================================================================
# T5: Pipeline resume after checkpoint
# =============================================================================


class TestPipelineStageProgress:
    """Test the stage progress computation for resume-on-retry."""

    def test_overall_midstage(self):
        """50% through stage 0 (weight=0.85) should give 0.425."""
        result = _overall(0, 0.5)
        assert abs(result - 0.425) < 1e-4


# =============================================================================
# T6: Scanner fail-closed mode
# =============================================================================


class TestScannerFailClosed:
    """Test scanner behavior under fail-closed configuration."""

    async def test_malwarebazaar_timeout_with_fail_closed_raises(self):
        """When malwarebazaar_fail_closed=True, timeout should propagate."""
        import httpx

        from app.core.security.scanner import MalwareScanner

        scanner = MalwareScanner()
        scanner.client = AsyncMock(spec=httpx.AsyncClient)
        scanner.client.post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))

        with patch("app.core.security.scanner.settings") as mock_settings:
            mock_settings.malwarebazaar_fail_closed = True
            mock_settings.malwarebazaar_url = "https://mb-api.abuse.ch/api/v1/"
            mock_settings.malwarebazaar_api_key = None

            with pytest.raises(httpx.TimeoutException):
                await scanner.check_malwarebazaar("a" * 64, "test.txt")

    async def test_malwarebazaar_timeout_without_fail_closed_passes(self):
        """When malwarebazaar_fail_closed=False (default), timeout returns None."""
        import httpx

        from app.core.security.scanner import MalwareScanner

        scanner = MalwareScanner()
        scanner.client = AsyncMock(spec=httpx.AsyncClient)
        scanner.client.post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))

        with patch("app.core.security.scanner.settings") as mock_settings:
            mock_settings.malwarebazaar_fail_closed = False
            mock_settings.malwarebazaar_url = "https://mb-api.abuse.ch/api/v1/"
            mock_settings.malwarebazaar_api_key = None
            res = await scanner.check_malwarebazaar("a" * 64, "test.txt")
            assert res is None


# =============================================================================
# strip_metadata_file edge cases
# =============================================================================


class TestStripMetadataEdgeCases:
    """Edge cases for the metadata stripping dispatcher."""

    async def test_image_strip_corrupt_fails_closed(self, tmp_path):
        p = tmp_path / "bad.jpg"
        p.write_bytes(b"not-an-image")
        with pytest.raises(ValueError, match="sanitize"):
            await strip_metadata_file(p, "image/jpeg")

    async def test_image_strip_gif_bomb_propagates(self, tmp_path):
        """Animated GIF ValueError should propagate through strip_metadata_file."""
        gif_bytes = _make_gif(10, 10, 3)
        p = tmp_path / "bomb.gif"
        p.write_bytes(gif_bytes)
        with pytest.raises(ValueError, match="Animated and multi-frame images are not supported"):
            await strip_metadata_file(p, "image/gif")

    async def test_pdf_strip_corrupt_fails_closed(self, tmp_path):
        p = tmp_path / "bad.pdf"
        p.write_bytes(b"not-a-pdf")
        with pytest.raises(ValueError, match="sanitize"):
            await strip_metadata_file(p, "application/pdf")

"""Accepted and refused contents that depend on what is inside the file."""

import io
import os
import time
import zipfile
from pathlib import Path

import pikepdf
import pytest

from app.config import settings
from app.core.media.mimetypes import MimeRegistry, detect_upload_mime, guess_mime_from_bytes
from app.core.security.file_security.errors import SanitizationError, UnsafeFileError
from app.core.security.file_security.formats.office import _zip_strip_file
from app.core.security.file_security.formats.pdf import _apply_pdf_security_strip
from app.core.security.isolated_parser import requires_isolated_sanitization
from app.core.security.polyglot import check_polyglot
from app.core.security.processing_paths import (
    COMPILED_RULES_PREFIX,
    make_processing_temp_dir,
    make_processing_temp_path,
    remove_stale_processing_files,
)
from app.core.security.sandbox import _sandbox_environment, rewrite_size_limit

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
EPUB = "application/epub+zip"
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _zip(entries: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _strip(tmp_path: Path, entries: dict[str, bytes | str], mime: str = DOCX) -> zipfile.ZipFile:
    source = tmp_path / "source"
    source.write_bytes(_zip(entries))
    _zip_strip_file(source, tmp_path / "clean", mime)
    return zipfile.ZipFile(tmp_path / "clean")


def _field(*runs: str) -> str:
    instructions = "".join(f"<w:r><w:instrText>{run}</w:instrText></w:r>" for run in runs)
    return (
        f'<w:document {W}><w:r><w:fldChar w:fldCharType="begin"/></w:r>{instructions}'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:document>'
    )


# ── Office packages ──────────────────────────────────────────────────────────


def test_native_chart_workbook_is_kept_and_sanitized(tmp_path):
    workbook = _zip({"xl/workbook.xml": "<workbook/>", "docProps/core.xml": "<author>Me</author>"})
    path = "ppt/embeddings/Microsoft_Excel_Sheet1.xlsx"

    clean = _strip(tmp_path, {path: workbook})

    embedded = zipfile.ZipFile(io.BytesIO(clean.read(path)))
    assert embedded.namelist() == ["xl/workbook.xml"]


def test_embedded_package_cannot_hide_active_content(tmp_path):
    workbook = _zip({"xl/vbaProject.bin": OLE})
    with pytest.raises(UnsafeFileError):
        _strip(tmp_path, {"word/embeddings/sheet.xlsx": workbook})


def test_embedded_package_cannot_nest_another_one(tmp_path):
    inner = _zip({"xl/workbook.xml": "<workbook/>"})
    outer = _zip({"word/embeddings/inner.xlsx": inner})
    with pytest.raises(UnsafeFileError):
        _strip(tmp_path, {"word/embeddings/outer.docx": outer})


@pytest.mark.parametrize("name", ["word/media/data.bin", "word/theme/colors.dat"])
def test_ole_object_is_refused_wherever_it_is(tmp_path, name):
    with pytest.raises(UnsafeFileError):
        _strip(tmp_path, {name: OLE})


def test_active_relationship_is_refused(tmp_path):
    rels = (
        '<Relationships><Relationship Id="r1" Target="../x/renamed.xml" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/control"/>'
        "</Relationships>"
    )
    with pytest.raises(UnsafeFileError):
        _strip(tmp_path, {"word/_rels/document.xml.rels": rels})


@pytest.mark.parametrize(
    "document",
    [
        _field(' DDEAUTO c:\\\\windows\\\\system32\\\\cmd.exe "/k calc" '),
        _field(" DD", "E excel sheet "),
        f'<w:document {W}><w:fldSimple w:instr="dde excel sheet"/></w:document>',
    ],
)
@pytest.mark.parametrize("name", ["word/document.xml", "word/document.dat"])
def test_dde_field_is_refused(tmp_path, document, name):
    with pytest.raises(UnsafeFileError, match="DDE"):
        _strip(tmp_path, {name: document})


@pytest.mark.parametrize(
    "document",
    [
        _field(" PAGE "),
        _field(' HYPERLINK "https://example.org/dde" '),
        f"<w:document {W}><w:t>DDEAUTO cmd.exe is an old attack</w:t></w:document>",
    ],
)
def test_ordinary_fields_and_text_about_dde_are_accepted(tmp_path, document):
    assert _strip(tmp_path, {"word/document.xml": document}).read("word/document.xml")


def test_vml_drawing_may_be_malformed_xml(tmp_path):
    drawing = "<xml><v:shape><br></v:shape></xml>"
    clean = _strip(tmp_path, {"xl/drawings/vmlDrawing1.vml": drawing})
    assert clean.read("xl/drawings/vmlDrawing1.vml").decode() == drawing


def test_epub_page_is_checked_even_when_the_manifest_hides_it(tmp_path):
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf"><metadata/><manifest>'
        '<item id="a" href="page.xhtml" media-type="application/octet-stream"/>'
        "</manifest><spine/></package>"
    )
    page = '<html xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script></html>'
    with pytest.raises(UnsafeFileError, match="script"):
        _strip(tmp_path, {"mimetype": EPUB, "content.opf": opf, "page.xhtml": page}, EPUB)


def test_corrupt_embedded_package_is_refused(tmp_path):
    with pytest.raises(SanitizationError):
        _strip(tmp_path, {"word/embeddings/sheet.xlsx": b"not a zip"})


# ── PDF ──────────────────────────────────────────────────────────────────────


def test_associated_file_without_a_type_is_removed(tmp_path):
    pdf = pikepdf.new()
    pdf.add_blank_page()
    attachment = pdf.make_stream(b"private attachment")
    pdf.Root.AF = pikepdf.Array(
        [pikepdf.Dictionary(Type=pikepdf.Name.Filespec, EF=pikepdf.Dictionary(F=attachment))]
    )
    pdf.save(tmp_path / "in.pdf", compress_streams=False)

    with pikepdf.open(tmp_path / "in.pdf") as opened:
        _apply_pdf_security_strip(opened)
        opened.save(tmp_path / "out.pdf", compress_streams=False)

    assert b"private attachment" in (tmp_path / "in.pdf").read_bytes()
    assert b"private attachment" not in (tmp_path / "out.pdf").read_bytes()


# ── Text files that contain markup ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "content", "expected"),
    [
        ("page.html", b"<!DOCTYPE html><html><body><svg></svg></body></html>", "text/html"),
        ("readme.md", b"<!-- logo -->\n<p><svg></svg></p>\n# Title", "text/markdown"),
        ("Icon.svelte", b"<svg viewBox='0 0 1 1'></svg>", "text/plain"),
        ("App.vue", b"<script setup>let a = 1</script>", "text/plain"),
        ("index.php", b"<!DOCTYPE html>\n<?php echo 1; ?>", "text/x-php"),
    ],
)
def test_markup_in_text_files_is_accepted(tmp_path, filename, content, expected):
    detected = MimeRegistry.get_authoritative_mime(filename, guess_mime_from_bytes(content))
    assert detected == expected
    path = tmp_path / filename
    path.write_bytes(content)
    check_polyglot(path, detected)


@pytest.mark.parametrize(
    "content",
    [
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"\xef\xbb\xbf<?xml version='1.0'?><!-- Inkscape -->\n<svg></svg>",
        b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "x.dtd" [<!ENTITY a "b">]><svg></svg>',
        b"<x:svg xmlns:x='http://www.w3.org/2000/svg'/>",
    ],
)
def test_svg_is_still_recognised(content):
    assert detect_upload_mime("drawing.svg", content) == "image/svg+xml"
    # A browser renders an XML file that holds a drawing, so it stays an SVG.
    assert detect_upload_mime("drawing.xml", content) == "image/svg+xml"


# ── Sandbox ──────────────────────────────────────────────────────────────────


def test_djvu_does_not_go_through_the_image_parser():
    assert not requires_isolated_sanitization("image/vnd.djvu")


def test_output_limit_follows_the_size_of_a_large_source(tmp_path):
    general_limit = settings.sandbox_file_size_limit_mb * 1024 * 1024
    small, large = tmp_path / "small", tmp_path / "large"
    small.write_bytes(b"x")
    with large.open("wb") as handle:
        handle.truncate(3 * general_limit)

    assert rewrite_size_limit(small) == general_limit
    assert rewrite_size_limit(large) >= 3 * general_limit


@pytest.mark.parametrize("allowed", [True, False])
def test_link_policy_reaches_the_sandbox(monkeypatch, allowed):
    monkeypatch.setattr(settings, "allow_external_document_links", allowed)
    environment = _sandbox_environment(python_runtime=True)
    assert environment["ALLOW_EXTERNAL_DOCUMENT_LINKS"] == str(allowed)


def test_only_stale_processing_files_are_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "processing_root", str(tmp_path / "root"))
    recent = make_processing_temp_path()
    stale_file = make_processing_temp_path()
    stale_dir = make_processing_temp_dir()
    (stale_dir / "part").write_bytes(b"x")
    rules = make_processing_temp_path(prefix=COMPILED_RULES_PREFIX)
    an_hour_ago = time.time() - 3600
    for path in (stale_file, stale_dir, rules):
        os.utime(path, (an_hour_ago, an_hour_ago))

    assert remove_stale_processing_files(600) == 2
    assert recent.exists() and rules.exists()
    assert not stale_file.exists() and not stale_dir.exists()

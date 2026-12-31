"""Moodle XML import and export of QCM quizzes, and the quiz size limits.

Moodle stores the text of a question, answer or feedback as HTML, with its images in
sibling ``<file>`` elements that the HTML names ``@@PLUGINFILE@@/<name>``. A QCM stores
Markdown, with its images in ``images`` under an id that the text names ``qcmimg:<id>``.
"""

import base64
import binascii
import hashlib
import html
import os
import re
import uuid
from typing import Any
from urllib.parse import unquote
from xml.etree.ElementTree import Element

from defusedxml import ElementTree

QCM_MAX_QUESTIONS: int = int(os.environ.get("QCM_MAX_QUESTIONS", "100"))
QCM_MAX_ANSWERS_PER_QUESTION: int = int(os.environ.get("QCM_MAX_ANSWERS_PER_QUESTION", "10"))
QCM_MAX_IMAGES: int = int(os.environ.get("QCM_MAX_IMAGES", "30"))

_PLUGINFILE = "@@PLUGINFILE@@/"
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
)

# Only these are markup. Anything else between angle brackets is what the author wrote,
# such as ``vector<int>``: exports made before the text was escaped contain it as is.
_HTML_TAG_RE = re.compile(
    "a|abbr|audio|b|blockquote|br|caption|center|cite|code|col|colgroup|dd|del|div|dl|dt|em"
    "|figcaption|figure|font|h[1-6]|hr|i|iframe|img|ins|kbd|li|o:p|ol|p|pre|q|s|samp|script"
    "|section|small|source|span|strike|strong|style|sub|sup|table|tbody|td|tfoot|th|thead|tr"
    "|tt|u|ul|var|video"
)
_LINE_TAGS = frozenset(("blockquote", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "p", "tr"))

# No alternative can run past the next "<", which keeps hostile input linear.
_MARKUP_RE = re.compile(
    r"<!--(?:(?!<!--|-->)[\s\S])*-->"
    r"|<(?P<close>/?)(?P<tag>[a-zA-Z][\w:-]*)"
    r"(?P<attrs>(?:[\s/](?:[^<>\"']|\"[^\"<]*\"|'[^'<]*')*)?)>"
)
_ATTR_RE = re.compile(r"""([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_IMAGE_REF_RE = re.compile(r"!\[([^\]]*)\]\(qcmimg:([A-Za-z0-9_-]+)\)")
_DATA_URL_RE = re.compile(r"data:image/([a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)")
# Moodle doubles a slash that belongs to a category name.
_CATEGORY_SEPARATOR_RE = re.compile(r"(?<!/)/(?!/)")
_CATEGORY_CONTEXT_RE = re.compile(r"^\$\w+\$/(?:top/)?")
_INVALID_XML_CHARS_RE = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class _ImportedImages:
    """Images found while importing, keyed by content so a repeated file is kept once."""

    def __init__(self) -> None:
        self.by_id: dict[str, str] = {}
        self.skipped = 0

    def add(self, encoded: str) -> str | None:
        """Keep a base64 image and return its id, or None if it cannot be kept."""
        try:
            raw = base64.b64decode(encoded)
        except (binascii.Error, ValueError):
            raw = b""
        subtype = next((name for magic, name in _IMAGE_SIGNATURES if raw.startswith(magic)), None)
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            subtype = "webp"
        if subtype is None:
            self.skipped += 1
            return None

        image_id = f"img_{hashlib.sha256(raw).hexdigest()[:12]}"
        if image_id not in self.by_id:
            if len(self.by_id) >= QCM_MAX_IMAGES:
                self.skipped += 1
                return None
            data = base64.b64encode(raw).decode("ascii")
            self.by_id[image_id] = f"data:image/{subtype};base64,{data}"
        return image_id


def _image_markdown(attrs: str, files: dict[str, str], images: _ImportedImages) -> str:
    """Return the Markdown for an ``<img>`` tag, or its alternative text if it is lost."""
    values = {m[1].lower(): html.unescape(m[2] or m[3] or "") for m in _ATTR_RE.finditer(attrs)}
    src = values.get("src", "")
    alt = re.sub(r"[\[\]\s]+", " ", values.get("alt", "")).strip()

    if re.fullmatch(r"https?://[^\s()<>]+", src):
        return f"![{alt}]({src})"

    encoded = ""
    if src.startswith(_PLUGINFILE):
        encoded = files.get(unquote(src.removeprefix(_PLUGINFILE).split("?")[0]), "")
    elif inline := _DATA_URL_RE.fullmatch(src):
        encoded = inline[2]
    image_id = images.add(encoded)
    return f"![{alt}](qcmimg:{image_id})" if image_id else alt


def _html_to_markdown(source: str, files: dict[str, str], images: _ImportedImages) -> str:
    """Drop HTML markup, keeping the text, its line breaks and its images."""

    def replace(match: re.Match[str]) -> str:
        if match["tag"] is None:  # a comment
            return ""
        tag = match["tag"].lower()
        if not _HTML_TAG_RE.fullmatch(tag):
            return match[0]
        if tag == "img":
            return _image_markdown(match["attrs"], files, images)
        if tag == "br" or (match["close"] and tag in _LINE_TAGS):
            return "\n"
        return ""

    parts: list[str] = []
    cursor = 0
    for match in _MARKUP_RE.finditer(source):
        parts.append(html.unescape(source[cursor : match.start()]))
        parts.append(replace(match))
        cursor = match.end()
    parts.append(html.unescape(source[cursor:]))
    return "".join(parts).strip()


def _read_text(element: Element | None, images: _ImportedImages) -> str:
    """Read the ``<text>`` of a question, answer or feedback element as Markdown."""
    if element is None:
        return ""
    text = element.findtext("text") or ""
    if element.get("format") in ("markdown", "plain_text"):
        return text.strip()
    files = {
        f"{(file.get('path') or '/').strip('/')}/{file.get('name', '')}".lstrip("/"): file.text
        or ""
        for file in element.findall("file")
        if file.get("encoding") == "base64"
    }
    return _html_to_markdown(text, files, images)


def _category_title(path: str) -> str:
    """Return the last category of a Moodle path such as ``$course$/top/Networks/TCP//IP``."""
    relative = _CATEGORY_CONTEXT_RE.sub("", path.strip())
    return _CATEGORY_SEPARATOR_RE.split(relative)[-1].replace("//", "/").strip()


def parse_moodle_xml(xml_bytes: bytes) -> dict[str, Any]:
    """Parse a Moodle XML quiz export into a QCMFile dict.

    ``skipped_questions`` and ``skipped_images`` are added to it: what the file contains
    but a QCM cannot hold. They are not part of the QCM format.

    Raises ``ElementTree.ParseError`` on malformed XML, and ``ValueError`` or
    ``LookupError`` on XML that declares entities or an unknown encoding.
    """
    root = ElementTree.fromstring(xml_bytes)

    chapters_map: dict[str, list[dict[str, Any]]] = {}
    images = _ImportedImages()
    total = 0
    skipped = 0
    current_category: str | None = None  # set by <question type="category"> elements

    for question in root.findall("question"):
        q_type = (question.get("type") or "").lower()

        if q_type == "category":
            category_path = question.findtext("category/text")
            if category_path is not None:
                current_category = _category_title(category_path)
            continue

        if q_type not in ("multichoice", "multiple", "truefalse") or total >= QCM_MAX_QUESTIONS:
            skipped += 1
            continue

        # Primary: use the most recent category element (our export writes these).
        # Fallback: parse "Chapter: question text" from the name field (third-party
        # Moodle exports that don't use category markers).
        raw_name = (question.findtext("name/text") or "").strip()
        if current_category is not None:
            chapter_title = current_category
        else:
            chapter_title = "Questions"  # default
            _sep_match = re.match(r"^(.+?):\s+(.+)$", raw_name)
            if _sep_match:
                chapter_title = _sep_match.group(1).strip()

        q_text = _read_text(question.find("questiontext"), images) or raw_name

        answers: list[dict[str, Any]] = []
        for answer_el in question.findall("answer"):
            fraction_str = answer_el.get("fraction", "0")
            try:
                fraction = float(fraction_str)
            except ValueError:
                fraction = 0.0
            is_correct = fraction > 0

            a_text = _read_text(answer_el, images)
            if not a_text:
                continue

            answers.append(
                {
                    "id": str(uuid.uuid4()),
                    "text": a_text,
                    "correct": is_correct,
                }
            )
            if len(answers) >= QCM_MAX_ANSWERS_PER_QUESTION:
                break

        if not answers:
            skipped += 1
            continue
        total += 1

        explanation = _read_text(question.find("generalfeedback"), images)

        q_obj: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "text": q_text,
            "answers": answers,
        }
        if explanation:
            q_obj["explanation"] = explanation

        if chapter_title not in chapters_map:
            chapters_map[chapter_title] = []
        chapters_map[chapter_title].append(q_obj)

    chapters = [
        {"id": str(uuid.uuid4()), "title": title, "questions": qs}
        for title, qs in chapters_map.items()
    ]

    if not chapters:
        chapters = [{"id": str(uuid.uuid4()), "title": "Questions", "questions": []}]

    result: dict[str, Any] = {
        "version": 1,
        "chapters": chapters,
        "skipped_questions": skipped,
        "skipped_images": images.skipped,
    }
    if images.by_id:
        result["images"] = images.by_id
    return result


def _escape_xml(text: str) -> str:
    """Escape text for XML content, without the control characters XML forbids."""
    return html.escape(_INVALID_XML_CHARS_RE.sub("", text))


def _text_and_files(markdown: str, images: dict[str, str]) -> list[str]:
    """Return the ``<text>`` element of a Markdown field, then one ``<file>`` per image."""
    files: dict[str, str] = {}

    def image_tag(match: re.Match[str]) -> str:
        data_url = _DATA_URL_RE.fullmatch(images.get(match[2], ""))
        if data_url is None:
            return match[1]
        name = f"{match[2]}.{data_url[1].split('+')[0]}"
        files[name] = data_url[2]
        return f'<img src="{_PLUGINFILE}{name}" alt="{match[1]}">'

    # The Markdown is escaped first: the image references survive it, "<int>" becomes text.
    source = _IMAGE_REF_RE.sub(image_tag, html.escape(markdown)).replace("\n", "<br>")
    return [
        f"<text>{_escape_xml(source)}</text>",
        *(
            f'<file name="{name}" path="/" encoding="base64">{data}</file>'
            for name, data in files.items()
        ),
    ]


def generate_moodle_xml(qcm_data: dict[str, Any]) -> bytes:
    """Convert a QCMFile dict into Moodle XML quiz export bytes."""
    lines: list[str] = ['<?xml version="1.0" encoding="UTF-8"?>', "<quiz>"]
    images: dict[str, str] = qcm_data.get("images") or {}

    for chapter in qcm_data.get("chapters", []):
        category = _escape_xml(chapter.get("title", "Questions").replace("/", "//"))
        # Emit a Moodle category marker so the chapter survives a round-trip
        lines.append('  <question type="category">')
        lines.append(f"    <category><text>$course$/top/{category}</text></category>")
        lines.append("  </question>")

        for question in chapter.get("questions", []):
            text = question.get("text", "")
            name = " ".join(_IMAGE_REF_RE.sub("", text).split())[:255] or "Question"

            lines.append('  <question type="multichoice">')
            lines.append(f"    <name><text>{_escape_xml(name)}</text></name>")
            lines.append('    <questiontext format="html">')
            lines.extend(_text_and_files(text, images))
            lines.append("    </questiontext>")
            if explanation := question.get("explanation"):
                lines.append('    <generalfeedback format="html">')
                lines.extend(_text_and_files(explanation, images))
                lines.append("    </generalfeedback>")

            correct_answers = [a for a in question.get("answers", []) if a.get("correct")]
            num_correct = len(correct_answers) or 1
            correct_fraction = round(100 / num_correct, 4)
            lines.append(f"    <single>{'true' if num_correct == 1 else 'false'}</single>")

            for answer in question.get("answers", []):
                fraction = correct_fraction if answer.get("correct") else 0
                lines.append(f'    <answer fraction="{fraction}" format="html">')
                lines.extend(_text_and_files(answer.get("text", ""), images))
                lines.append("    </answer>")

            lines.append("  </question>")

    lines.append("</quiz>")
    return "\n".join(lines).encode("utf-8")

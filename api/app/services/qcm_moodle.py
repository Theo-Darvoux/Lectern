"""Moodle XML import and export of QCM quizzes, and the quiz size limits."""

import os
import re
import uuid
from html.parser import HTMLParser
from typing import Any
from xml.etree.ElementTree import Element

from defusedxml import ElementTree

QCM_MAX_QUESTIONS: int = int(os.environ.get("QCM_MAX_QUESTIONS", "100"))
QCM_MAX_ANSWERS_PER_QUESTION: int = int(os.environ.get("QCM_MAX_ANSWERS_PER_QUESTION", "10"))


class _HTMLStripper(HTMLParser):
    """Minimal HTML tag stripper."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts).strip()


def _strip_html(html: str) -> str:
    """Strip HTML tags and return plain text."""
    s = _HTMLStripper()
    try:
        s.feed(html or "")
    except Exception:
        return html or ""
    return s.get_text()


def _get_text(element: Element | None, path: str) -> str:
    """Extract text from an XML sub-element, stripping HTML."""
    if element is None:
        return ""
    found = element.find(path)
    if found is None or found.text is None:
        return ""
    return _strip_html(found.text)


def parse_moodle_xml(xml_bytes: bytes) -> dict[str, Any]:
    """Parse a Moodle XML quiz export into a QCMFile dict.

    Raises ``ElementTree.ParseError`` on malformed XML.
    """
    root = ElementTree.fromstring(xml_bytes)

    chapters_map: dict[str, list[dict[str, Any]]] = {}
    total = 0
    current_category: str | None = None  # set by <question type="category"> elements

    for question in root.findall("question"):
        q_type = (question.get("type") or "").lower()

        if q_type == "category":
            cat_raw = _get_text(question, "category/text")
            # Strip the common "$course$/top/" prefix that Moodle prepends
            if "/" in cat_raw:
                cat_raw = cat_raw.rsplit("/", 1)[-1]
            cat_raw = cat_raw.strip()
            if cat_raw:
                current_category = cat_raw
            continue

        if q_type not in ("multichoice", "multiple", "truefalse"):
            continue

        if total >= QCM_MAX_QUESTIONS:
            break
        total += 1

        # Primary: use the most recent category element (our export writes these).
        # Fallback: parse "Chapter: question text" from the name field (third-party
        # Moodle exports that don't use category markers).
        raw_name = _get_text(question, "name/text")
        if current_category is not None:
            chapter_title = current_category
        else:
            chapter_title = "Questions"  # default
            _sep_match = re.match(r"^(.+?):\s+(.+)$", raw_name)
            if _sep_match:
                chapter_title = _sep_match.group(1).strip()

        q_text_raw = question.find("questiontext")
        if q_text_raw is not None:
            q_text_elem = q_text_raw.find("text")
            q_text = _strip_html(q_text_elem.text or "") if q_text_elem is not None else ""
        else:
            q_text = raw_name

        if not q_text:
            q_text = raw_name

        answers: list[dict[str, Any]] = []
        for answer_el in question.findall("answer"):
            fraction_str = answer_el.get("fraction", "0")
            try:
                fraction = float(fraction_str)
            except ValueError:
                fraction = 0.0
            is_correct = fraction > 0

            text_el = answer_el.find("text")
            a_text = _strip_html(text_el.text or "") if text_el is not None else ""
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
            continue

        explanation = ""
        feedback_el = question.find("generalfeedback")
        if feedback_el is not None:
            text_el = feedback_el.find("text")
            if text_el is not None:
                explanation = _strip_html(text_el.text or "")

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

    return {"version": 1, "chapters": chapters}


def _escape_xml(text: str) -> str:
    """Escape characters that are special in XML text content."""
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def generate_moodle_xml(qcm_data: dict[str, Any]) -> bytes:
    """Convert a QCMFile dict into Moodle XML quiz export bytes."""
    lines: list[str] = ['<?xml version="1.0" encoding="UTF-8"?>', "<quiz>"]

    for chapter in qcm_data.get("chapters", []):
        chapter_title = chapter.get("title", "Questions")
        # Emit a Moodle category marker so the chapter survives a round-trip
        lines.append('  <question type="category">')
        lines.append(
            f"    <category><text>$course$/top/{_escape_xml(chapter_title)}</text></category>"
        )
        lines.append("  </question>")

        for question in chapter.get("questions", []):
            q_text = _escape_xml(question.get("text", ""))
            name_text = _escape_xml(question.get("text", "")[:255])
            explanation = _escape_xml(question.get("explanation", ""))

            lines.append('  <question type="multichoice">')
            lines.append(f"    <name><text>{name_text}</text></name>")
            lines.append(f'    <questiontext format="html"><text>{q_text}</text></questiontext>')
            if explanation:
                lines.append(
                    f'    <generalfeedback format="html"><text>{explanation}</text></generalfeedback>'
                )

            correct_answers = [a for a in question.get("answers", []) if a.get("correct")]
            num_correct = len(correct_answers) or 1
            correct_fraction = round(100 / num_correct, 4)

            for answer in question.get("answers", []):
                fraction = correct_fraction if answer.get("correct") else 0
                a_text = _escape_xml(answer.get("text", ""))
                lines.append(f'    <answer fraction="{fraction}" format="html">')
                lines.append(f"      <text>{a_text}</text>")
                lines.append("    </answer>")

            lines.append("  </question>")

    lines.append("</quiz>")
    return "\n".join(lines).encode("utf-8")

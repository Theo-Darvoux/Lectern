"""Tests for the QCM router: validation, stage, and parse-moodle endpoints."""

from __future__ import annotations

import html
import time
import uuid
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError, ServiceUnavailableError
from app.core.common.upload_errors import UploadErrorCode
from app.core.database.post_commit import (
    PostCommitKey,
    finalize_transaction_callbacks,
    rollback_transaction_callbacks,
)
from app.core.security.security import create_access_token
from app.dependencies.rate_limit import rate_limit_uploads
from app.models.cas_staging_claim import CasStagingClaim
from app.models.user import User, UserRole
from app.routers.qcm import (
    QCM_MAX_QUESTIONS,
    QCMStageRequest,
    _check_qcm_staging_quota,
    _validate_qcm_structure,
    router,
    stage_qcm,
)
from app.services import qcm_moodle

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_user(role: UserRole = UserRole.STUDENT) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"user_{uuid.uuid4().hex[:6]}@test.com",
        display_name="Test User",
        role=role,
        onboarded=True,
        gdpr_consent=True,
    )


def _auth(user: User) -> dict[str, str]:
    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


def _minimal_qcm(**overrides: Any) -> dict[str, Any]:
    """Return the smallest valid QCM structure."""
    base: dict[str, Any] = {
        "version": 1,
        "chapters": [
            {
                "id": "ch1",
                "title": "Chapter 1",
                "questions": [
                    {
                        "id": "q1",
                        "text": "What is 2+2?",
                        "answers": [
                            {"id": "a1", "text": "4", "correct": True},
                            {"id": "a2", "text": "5", "correct": False},
                        ],
                    }
                ],
            }
        ],
    }
    base.update(overrides)
    return base


# A 1x1 PNG.
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def _first_question(xml: bytes) -> dict[str, Any]:
    question: dict[str, Any] = qcm_moodle.parse_moodle_xml(xml)["chapters"][0]["questions"][0]
    return question


def _moodle_xml(questions: list[dict[str, str]]) -> bytes:
    """Build a minimal Moodle XML quiz export from a list of question dicts."""
    q_blocks = []
    for q in questions:
        q_type = q.get("type", "multichoice")
        name = q.get("name", "Question: text")
        text = q.get("text", "What is this?")
        answers = q.get(
            "answers",
            '<answer fraction="100"><text>Correct</text></answer><answer fraction="0"><text>Wrong</text></answer>',
        )
        feedback = q.get("feedback", "")
        feedback_block = (
            f"<generalfeedback format='html'><text>{feedback}</text></generalfeedback>"
            if feedback
            else ""
        )
        q_blocks.append(
            f"""<question type="{q_type}">
  <name><text>{name}</text></name>
  <questiontext format="html"><text>{text}</text></questiontext>
  {feedback_block}
  {answers}
</question>"""
        )
    return ("<?xml version='1.0' encoding='UTF-8'?><quiz>" + "".join(q_blocks) + "</quiz>").encode()


# ── _validate_qcm_structure unit tests ───────────────────────────────────────


class TestValidateQCMStructure:
    def test_valid_minimal(self):
        _validate_qcm_structure(_minimal_qcm())  # no exception

    def test_wrong_version(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(_minimal_qcm(version=2))
        assert exc.value.status_code == 422

    def test_missing_chapters(self):
        from fastapi import HTTPException

        data = {"version": 1}
        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(data)
        assert exc.value.status_code == 422

    def test_chapters_not_list(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException):
            _validate_qcm_structure({"version": 1, "chapters": "bad"})

    def test_chapter_missing_id(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        del qcm["chapters"][0]["id"]
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_chapter_missing_title(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        del qcm["chapters"][0]["title"]
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_question_missing_id(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        del qcm["chapters"][0]["questions"][0]["id"]
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_question_missing_text(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        del qcm["chapters"][0]["questions"][0]["text"]
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_answer_zero_not_allowed(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"][0]["answers"] = []
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_exceeds_max_answers(self):
        from fastapi import HTTPException

        from app.routers.qcm import QCM_MAX_ANSWERS_PER_QUESTION

        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"][0]["answers"] = [
            {"id": f"a{i}", "text": f"Answer {i}", "correct": False}
            for i in range(QCM_MAX_ANSWERS_PER_QUESTION + 1)
        ]
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_max_answers_exactly_allowed(self):
        from app.routers.qcm import QCM_MAX_ANSWERS_PER_QUESTION

        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"][0]["answers"] = [
            {"id": f"a{i}", "text": f"Answer {i}", "correct": i == 0}
            for i in range(QCM_MAX_ANSWERS_PER_QUESTION)
        ]
        _validate_qcm_structure(qcm)  # no exception

    def test_answer_missing_correct_field(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        del qcm["chapters"][0]["questions"][0]["answers"][0]["correct"]
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_answer_correct_not_bool(self):
        from fastapi import HTTPException

        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"][0]["answers"][0]["correct"] = 1  # int, not bool
        with pytest.raises(HTTPException):
            _validate_qcm_structure(qcm)

    def test_exceeds_max_questions(self):
        from fastapi import HTTPException

        questions = [
            {
                "id": f"q{i}",
                "text": f"Question {i}",
                "answers": [{"id": f"a{i}", "text": "ans", "correct": True}],
            }
            for i in range(QCM_MAX_QUESTIONS + 1)
        ]
        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"] = questions
        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(qcm)
        assert exc.value.status_code == 422
        assert "maximum" in exc.value.detail.lower()

    def test_max_questions_exactly_allowed(self):
        questions = [
            {
                "id": f"q{i}",
                "text": f"Question {i}",
                "answers": [{"id": f"a{i}", "text": "ans", "correct": True}],
            }
            for i in range(QCM_MAX_QUESTIONS)
        ]
        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"] = questions
        _validate_qcm_structure(qcm)  # no exception

    def test_multiple_chapters(self):
        qcm = _minimal_qcm()
        qcm["chapters"].append(
            {
                "id": "ch2",
                "title": "Chapter 2",
                "questions": [
                    {
                        "id": "q2",
                        "text": "Another?",
                        "answers": [{"id": "b1", "text": "Yes", "correct": True}],
                    }
                ],
            }
        )
        _validate_qcm_structure(qcm)  # no exception

    def test_optional_explanation_is_ignored(self):
        """explanation field is not required and should not cause validation failure."""
        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"][0]["explanation"] = "Some explanation"
        _validate_qcm_structure(qcm)  # no exception

    def test_explanation_must_be_text(self):
        data = _minimal_qcm()
        question = data["chapters"][0]["questions"][0]
        question["explanation"] = None
        _validate_qcm_structure(data)
        question["explanation"] = 3
        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(data)
        assert exc.value.status_code == 422


# ── parse_moodle_xml unit tests ──────────────────────────────────────────────


class TestParseMoodleXML:
    def test_basic_multichoice(self):
        xml = _moodle_xml(
            [{"name": "Maths: What is 2+2?", "text": "What is 2+2?", "type": "multichoice"}]
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        assert result["version"] == 1
        assert len(result["chapters"]) == 1
        assert result["chapters"][0]["title"] == "Maths"
        assert len(result["chapters"][0]["questions"]) == 1
        q = result["chapters"][0]["questions"][0]
        assert q["text"] == "What is 2+2?"

    def test_truefalse_question_type(self):
        xml = _moodle_xml(
            [{"type": "truefalse", "name": "Q: Is sky blue?", "text": "Is the sky blue?"}]
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        assert len(result["chapters"]) == 1

    def test_unsupported_type_skipped(self):
        xml = _moodle_xml(
            [
                {"type": "essay", "name": "Essay question"},
                {"type": "multichoice", "name": "Chapter: Real Q", "text": "Real Q?"},
            ]
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        total_questions = sum(len(ch["questions"]) for ch in result["chapters"])
        assert total_questions == 1

    def test_default_chapter_when_no_prefix(self):
        xml = _moodle_xml([{"name": "NoPrefix question", "text": "A question?"}])
        result = qcm_moodle.parse_moodle_xml(xml)
        assert result["chapters"][0]["title"] == "Questions"

    def test_chapter_grouping(self):
        xml = _moodle_xml(
            [
                {"name": "Math: Q1", "text": "Math Q1?"},
                {"name": "Math: Q2", "text": "Math Q2?"},
                {"name": "Science: Q1", "text": "Science Q1?"},
            ]
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        titles = [ch["title"] for ch in result["chapters"]]
        assert "Math" in titles
        assert "Science" in titles
        math_ch = next(ch for ch in result["chapters"] if ch["title"] == "Math")
        assert len(math_ch["questions"]) == 2

    def test_html_stripped_from_text(self):
        # Real Moodle XML escapes HTML inside <text> as character entities.
        # Build the XML manually so the content is text, not child elements.
        xml = (
            b"<?xml version='1.0'?><quiz>"
            b"<question type='multichoice'>"
            b"<name><text>Test: Q</text></name>"
            b"<questiontext format='html'>"
            b"<text>&lt;p&gt;Bold &lt;strong&gt;answer&lt;/strong&gt; here&lt;/p&gt;</text>"
            b"</questiontext>"
            b"<answer fraction='100'><text>Correct</text></answer>"
            b"</question></quiz>"
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        q_text = result["chapters"][0]["questions"][0]["text"]
        assert "<" not in q_text
        assert "Bold" in q_text

    def test_answers_have_correct_flag(self):
        answers_xml = (
            '<answer fraction="100"><text>Right</text></answer>'
            '<answer fraction="0"><text>Wrong</text></answer>'
        )
        xml = _moodle_xml([{"name": "Test: Q", "text": "Pick one?", "answers": answers_xml}])
        result = qcm_moodle.parse_moodle_xml(xml)
        answers = result["chapters"][0]["questions"][0]["answers"]
        correct = [a for a in answers if a["correct"]]
        wrong = [a for a in answers if not a["correct"]]
        assert len(correct) == 1
        assert len(wrong) == 1
        assert correct[0]["text"] == "Right"

    def test_empty_answer_text_skipped(self):
        answers_xml = (
            '<answer fraction="100"><text></text></answer>'
            '<answer fraction="0"><text>Valid answer</text></answer>'
        )
        xml = _moodle_xml([{"name": "Test: Q", "text": "Q?", "answers": answers_xml}])
        result = qcm_moodle.parse_moodle_xml(xml)
        answers = result["chapters"][0]["questions"][0]["answers"]
        assert len(answers) == 1
        assert answers[0]["text"] == "Valid answer"

    def test_explanation_extracted_from_feedback(self):
        xml = _moodle_xml([{"name": "Test: Q", "text": "Q?", "feedback": "This is why."}])
        result = qcm_moodle.parse_moodle_xml(xml)
        q = result["chapters"][0]["questions"][0]
        assert q.get("explanation") == "This is why."

    def test_no_feedback_no_explanation_field(self):
        xml = _moodle_xml([{"name": "Test: Q", "text": "Q?"}])
        result = qcm_moodle.parse_moodle_xml(xml)
        q = result["chapters"][0]["questions"][0]
        assert "explanation" not in q

    def test_max_answers_per_question(self):
        from app.routers.qcm import QCM_MAX_ANSWERS_PER_QUESTION

        answers_xml = "".join(
            f'<answer fraction="0"><text>Answer {i}</text></answer>'
            for i in range(QCM_MAX_ANSWERS_PER_QUESTION + 5)
        )
        xml = _moodle_xml([{"name": "Test: Q", "text": "Q?", "answers": answers_xml}])
        result = qcm_moodle.parse_moodle_xml(xml)
        answers = result["chapters"][0]["questions"][0]["answers"]
        assert len(answers) <= QCM_MAX_ANSWERS_PER_QUESTION

    async def test_invalid_xml_raises_422(self):
        from app.routers.qcm import parse_moodle_xml

        upload = AsyncMock()
        upload.filename = "quiz.xml"
        upload.read.return_value = b"this is not xml <<< >>>"

        with pytest.raises(HTTPException) as exc:
            await parse_moodle_xml(_make_user(), upload)
        assert exc.value.status_code == 422

    def test_empty_quiz_returns_empty_chapter(self):
        xml = b"<?xml version='1.0'?><quiz></quiz>"
        result = qcm_moodle.parse_moodle_xml(xml)
        assert result["version"] == 1
        assert len(result["chapters"]) == 1
        assert result["chapters"][0]["questions"] == []

    def test_question_ids_are_unique_uuids(self):
        xml = _moodle_xml(
            [
                {"name": "Ch: Q1", "text": "Q1?"},
                {"name": "Ch: Q2", "text": "Q2?"},
            ]
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        all_q_ids = [q["id"] for ch in result["chapters"] for q in ch["questions"]]
        assert len(set(all_q_ids)) == len(all_q_ids)

    def test_answer_ids_are_unique_uuids(self):
        xml = _moodle_xml([{"name": "Ch: Q", "text": "Q?"}])
        result = qcm_moodle.parse_moodle_xml(xml)
        answers = result["chapters"][0]["questions"][0]["answers"]
        ids = [a["id"] for a in answers]
        assert len(set(ids)) == len(ids)

    @pytest.mark.parametrize(
        "text",
        ["vector<int> v;", "a < b et b > c", "x<y", "#include <time.h>", "AT&T &lt; IBM"],
    )
    def test_text_between_angle_brackets_survives(self, text: str):
        """Exports made before the text was escaped as HTML hold it as is."""
        xml = _moodle_xml([{"name": "Q", "text": html.escape(html.escape(text))}])
        assert _first_question(xml)["text"] == text
        if "&" not in text:
            assert _first_question(_moodle_xml([{"text": html.escape(text)}]))["text"] == text

    def test_question_whose_answers_are_tags_is_kept(self):
        answers = '<answer fraction="100" format="html"><text>&lt;int&gt;</text></answer>'
        question = _first_question(_moodle_xml([{"text": "Q?", "answers": answers}]))
        assert [a["text"] for a in question["answers"]] == ["<int>"]

    def test_html_lines_and_comments(self):
        source = "<p>Un<br/>deux</p><!-- note --><p class='a>b'>trois&nbsp;!</p>"
        question = _first_question(_moodle_xml([{"text": html.escape(source)}]))
        assert question["text"] == "Un\ndeux\ntrois\xa0!"

    def test_markdown_format_is_not_read_as_html(self):
        xml = _moodle_xml([{"text": "&lt;b&gt; &amp;amp;"}]).replace(
            b'<questiontext format="html">', b'<questiontext format="markdown">'
        )
        assert _first_question(xml)["text"] == "<b> &amp;"

    @pytest.mark.parametrize(
        ("path", "title"),
        [
            ("$course$/top/Reseaux/TCP//IP", "TCP/IP"),
            ("$course$/Default for NET", "Default for NET"),
            ("$module$/top/Quiz", "Quiz"),
            ("Chapitre", "Chapitre"),
        ],
    )
    def test_category_path(self, path: str, title: str):
        category = f'<question type="category"><category><text>{path}</text></category></question>'
        xml = _moodle_xml([{"name": "Q"}]).replace(b"<quiz>", b"<quiz>" + category.encode())
        assert qcm_moodle.parse_moodle_xml(xml)["chapters"][0]["title"] == title

    def test_skipped_questions_are_counted(self):
        xml = _moodle_xml(
            [{"type": "essay"}, {"answers": "<answer fraction='100'><text/></answer>"}, {}]
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        assert result["skipped_questions"] == 2
        assert len(result["chapters"][0]["questions"]) == 1

    def test_question_without_answers_does_not_use_the_limit(self):
        with patch.object(qcm_moodle, "QCM_MAX_QUESTIONS", 1):
            result = qcm_moodle.parse_moodle_xml(
                _moodle_xml([{"answers": " "}, {"text": "A"}, {"text": "B"}])
            )
        assert [q["text"] for q in result["chapters"][0]["questions"]] == ["A"]
        assert result["skipped_questions"] == 2

    def test_unreadable_and_extra_images_are_counted(self):
        source = '<img src="@@PLUGINFILE@@/a%20b.png" alt="A"><img src="@@PLUGINFILE@@/no.png">'
        xml = _moodle_xml([{"text": html.escape(source)}]).replace(
            b"</questiontext>",
            f'<file name="a b.png" path="/" encoding="base64">{PNG}</file></questiontext>'.encode(),
        )
        result = qcm_moodle.parse_moodle_xml(xml)
        [image_id] = result["images"]
        assert result["images"][image_id] == f"data:image/png;base64,{PNG}"
        assert result["chapters"][0]["questions"][0]["text"] == f"![A](qcmimg:{image_id})"
        assert result["skipped_images"] == 1

        with patch.object(qcm_moodle, "QCM_MAX_IMAGES", 0):
            assert qcm_moodle.parse_moodle_xml(xml)["skipped_images"] == 2

    @pytest.mark.parametrize("unit", ["<", "<b ", '<b "', "<!--", "<b '>", "&", '<img src="'])
    def test_hostile_text_stays_linear(self, unit: str):
        xml = _moodle_xml([{"text": html.escape(unit * 300_000)}])
        started = time.perf_counter()
        qcm_moodle.parse_moodle_xml(xml)
        assert time.perf_counter() - started < 10


class TestMoodleRoundtrip:
    def _roundtrip(self, qcm: dict[str, Any]) -> dict[str, Any]:
        result = qcm_moodle.parse_moodle_xml(qcm_moodle.generate_moodle_xml(qcm))
        assert result.pop("skipped_questions") == 0
        assert result.pop("skipped_images") == 0
        return result

    def test_everything_survives(self):
        qcm = _minimal_qcm()
        qcm["images"] = {"img_a": f"data:image/png;base64,{PNG}"}
        chapter = qcm["chapters"][0]
        chapter["title"] = "TCP/IP & <co>"
        question = chapter["questions"][0]
        question["text"] = (
            "vector<int> \"a\" & 'b'\n\n```\n  if (a<b) c;\n```\n![x](qcmimg:img_a)\nfin"
        )
        question["explanation"] = "$a < b$ &lt; <br> <b>gras</b>"
        question["answers"] = [
            {"id": "1", "text": "![](qcmimg:img_a)", "correct": True},
            {"id": "2", "text": "<p>", "correct": True},
            {"id": "3", "text": "non", "correct": False},
        ]

        result = self._roundtrip(qcm)

        [image_id] = result["images"]
        assert result["images"][image_id] == qcm["images"]["img_a"]
        [got_chapter] = result["chapters"]
        [got] = got_chapter["questions"]
        assert got_chapter["title"] == chapter["title"]
        assert got["text"] == question["text"].replace("img_a", image_id)
        assert got["explanation"] == question["explanation"]
        assert [(a["text"], a["correct"]) for a in got["answers"]] == [
            (f"![](qcmimg:{image_id})", True),
            ("<p>", True),
            ("non", False),
        ]

    def test_untitled_chapter_stays_separate(self):
        qcm = _minimal_qcm()
        first = qcm["chapters"][0]
        qcm["chapters"].append({**first, "id": "ch2", "title": ""})
        assert [c["title"] for c in self._roundtrip(qcm)["chapters"]] == [first["title"], ""]

    def test_null_explanation_and_control_characters(self):
        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"][0].update(text="a\x0cb", explanation=None)
        question = self._roundtrip(qcm)["chapters"][0]["questions"][0]
        assert question["text"] == "ab"
        assert "explanation" not in question


# ── /api/qcm/stage endpoint tests ────────────────────────────────────────────


@pytest.fixture
def user() -> User:
    return _make_user()


@pytest.mark.asyncio
class TestStageEndpoint:
    async def test_stage_releases_capacity_when_database_transaction_fails(
        self,
        db_session: AsyncSession,
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.commit()
        db_session.info[PostCommitKey.MANAGED_TRANSACTION] = True

        with (
            patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock),
            patch("app.routers.qcm.reserve_storage_limit", new_callable=AsyncMock),
            patch("app.routers.qcm.release_storage_reservation", new_callable=AsyncMock) as release,
        ):
            result = await stage_qcm(QCMStageRequest(data=_minimal_qcm()), user, db_session)
            claim = await db_session.scalar(
                select(CasStagingClaim).where(CasStagingClaim.sha256 == result.sha256)
            )
            assert claim is not None
            claim_id = claim.id

            await db_session.rollback()
            await rollback_transaction_callbacks(db_session)

        release.assert_awaited_once_with(f"qcm-stage:{claim_id}:capacity", ANY)

    async def test_stage_valid_qcm(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis_setup
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        with (
            patch("app.routers.qcm.redis_client", fake_redis_setup),
            patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock) as mock_upload,
        ):
            mock_upload.return_value = None
            resp = await client.post(
                "/api/qcm/stage",
                json={"data": _minimal_qcm()},
                headers=_auth(user),
            )

        assert resp.status_code == 200
        body = resp.json()
        assert "file_key" in body
        assert body["file_key"].startswith("cas/")
        assert len(body["sha256"]) == 64
        assert body["file_size"] > 0

    async def test_stage_requires_auth(self, client: AsyncClient):
        resp = await client.post("/api/qcm/stage", json={"data": _minimal_qcm()})
        assert resp.status_code == 401

    async def test_stage_consumes_shared_upload_rate_budget(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        upload = AsyncMock()
        with (
            patch(
                "app.dependencies.rate_limit._UPLOAD_LIMITS",
                {"default": (0, 0), "privileged": (0, 0)},
            ),
            patch("app.routers.qcm.storage_upload_file", new=upload),
        ):
            response = await client.post(
                "/api/qcm/stage",
                json={"data": _minimal_qcm()},
                headers=_auth(user),
            )

        assert response.status_code == 429
        upload.assert_not_awaited()

    async def test_stage_invalid_version_returns_422(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        resp = await client.post(
            "/api/qcm/stage",
            json={"data": _minimal_qcm(version=99)},
            headers=_auth(user),
        )
        assert resp.status_code == 422

    async def test_stage_same_content_same_key(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis_setup
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        qcm = _minimal_qcm()
        with (
            patch("app.routers.qcm.redis_client", fake_redis_setup),
            patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock),
        ):
            r1 = await client.post("/api/qcm/stage", json={"data": qcm}, headers=_auth(user))
            r2 = await client.post("/api/qcm/stage", json={"data": qcm}, headers=_auth(user))

        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1.json()["file_key"] == r2.json()["file_key"]
        assert r1.json()["sha256"] == r2.json()["sha256"]

    async def test_stage_different_content_different_key(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis_setup
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        qcm_a = _minimal_qcm()
        qcm_b = _minimal_qcm()
        qcm_b["chapters"][0]["title"] = "Different Chapter Title"

        with (
            patch("app.routers.qcm.redis_client", fake_redis_setup),
            patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock),
        ):
            r1 = await client.post("/api/qcm/stage", json={"data": qcm_a}, headers=_auth(user))
            r2 = await client.post("/api/qcm/stage", json={"data": qcm_b}, headers=_auth(user))

        assert r1.json()["sha256"] != r2.json()["sha256"]
        assert r1.json()["file_key"] != r2.json()["file_key"]

    async def test_stage_too_many_questions(self, client: AsyncClient, db_session: AsyncSession):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        questions = [
            {
                "id": f"q{i}",
                "text": f"Q{i}",
                "answers": [{"id": f"a{i}", "text": "A", "correct": True}],
            }
            for i in range(QCM_MAX_QUESTIONS + 1)
        ]
        qcm = _minimal_qcm()
        qcm["chapters"][0]["questions"] = questions

        resp = await client.post(
            "/api/qcm/stage",
            json={"data": qcm},
            headers=_auth(user),
        )
        assert resp.status_code == 422

    async def test_stage_rejects_oversized_json_before_route_processing(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.flush()
        qcm = _minimal_qcm()
        qcm["chapters"][0]["title"] = "x" * (20 * 1024 * 1024)

        with patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock) as upload:
            response = await client.post(
                "/api/qcm/stage",
                json={"data": qcm},
                headers=_auth(user),
            )

        assert response.status_code == 413
        upload.assert_not_awaited()

    async def test_stage_uploads_to_storage(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis_setup
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        with (
            patch("app.routers.qcm.redis_client", fake_redis_setup),
            patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock) as mock_upload,
        ):
            mock_upload.return_value = None
            resp = await client.post(
                "/api/qcm/stage",
                json={"data": _minimal_qcm()},
                headers=_auth(user),
            )

        assert resp.status_code == 200
        assert mock_upload.call_count == 1
        call_kwargs = mock_upload.call_args
        assert call_kwargs[0][1].startswith("cas/")  # file_key positional arg

    async def test_stage_records_a_claim_owning_the_object(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis_setup
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        with (
            patch("app.routers.qcm.redis_client", fake_redis_setup),
            patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock),
        ):
            resp = await client.post(
                "/api/qcm/stage",
                json={"data": _minimal_qcm()},
                headers=_auth(user),
            )

        assert resp.status_code == 200
        claim = await db_session.scalar(
            select(CasStagingClaim).where(CasStagingClaim.sha256 == resp.json()["sha256"])
        )
        assert claim is not None
        assert claim.size_bytes == resp.json()["file_size"]
        assert claim.file_key == resp.json()["file_key"]

    async def test_stage_holds_capacity_until_the_claim_is_committed(
        self, db_session: AsyncSession
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.commit()
        db_session.info[PostCommitKey.MANAGED_TRANSACTION] = True
        events: list[str] = []

        async def reserve(*_args, **_kwargs):
            events.append("reserve")

        async def upload(*_args, **_kwargs):
            events.append("upload")

        async def release(*_args, **_kwargs):
            events.append("release")

        with (
            patch("app.routers.qcm.reserve_storage_limit", side_effect=reserve) as reserve_mock,
            patch("app.routers.qcm.storage_upload_file", side_effect=upload),
            patch("app.routers.qcm.release_storage_reservation", side_effect=release),
        ):
            result = await stage_qcm(QCMStageRequest(data=_minimal_qcm()), user, db_session)
            assert events == ["reserve", "upload"]

            await db_session.commit()
            await finalize_transaction_callbacks(db_session)

        assert events == ["reserve", "upload", "release"]
        reserve_args = reserve_mock.await_args
        assert reserve_args.args[0] == result.file_size
        assert str(reserve_args.args[1]).startswith("qcm-stage:")

    async def test_stage_capacity_rejection_happens_before_storage_write(
        self, db_session: AsyncSession
    ) -> None:
        from app.core.common.exceptions import BadRequestError

        user = _make_user()
        db_session.add(user)
        await db_session.commit()
        db_session.info[PostCommitKey.MANAGED_TRANSACTION] = True

        upload = AsyncMock()
        with (
            patch(
                "app.routers.qcm.reserve_storage_limit",
                new=AsyncMock(side_effect=BadRequestError("storage full")),
            ),
            patch("app.routers.qcm.storage_upload_file", new=upload),
            pytest.raises(BadRequestError, match="storage full"),
        ):
            await stage_qcm(QCMStageRequest(data=_minimal_qcm()), user, db_session)

        upload.assert_not_awaited()

    async def test_stage_quota_rejection_happens_before_storage_write(
        self, db_session: AsyncSession
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.commit()
        db_session.info[PostCommitKey.MANAGED_TRANSACTION] = True
        db_session.add(
            CasStagingClaim(
                user_id=user.id,
                file_key=f"cas/{'a' * 64}",
                sha256="a" * 64,
                size_bytes=1,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await db_session.commit()
        db_session.info[PostCommitKey.MANAGED_TRANSACTION] = True

        upload = AsyncMock()
        with (
            patch("app.routers.qcm.QCM_MAX_OUTSTANDING_CLAIMS", 1),
            patch("app.routers.qcm.storage_upload_file", new=upload),
            pytest.raises(BadRequestError) as exc_info,
        ):
            await stage_qcm(QCMStageRequest(data=_minimal_qcm()), user, db_session)

        assert exc_info.value.code == UploadErrorCode.QUOTA_EXCEEDED
        upload.assert_not_awaited()

    async def test_staging_quota_reclaims_consumed_and_expired_claims(
        self, db_session: AsyncSession
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.commit()
        now = datetime.now(UTC)
        db_session.add_all(
            [
                CasStagingClaim(
                    user_id=user.id,
                    file_key=f"cas/{'b' * 64}",
                    sha256="b" * 64,
                    size_bytes=10_000,
                    expires_at=now + timedelta(hours=1),
                    consumed_at=now,
                ),
                CasStagingClaim(
                    user_id=user.id,
                    file_key=f"cas/{'c' * 64}",
                    sha256="c" * 64,
                    size_bytes=10_000,
                    expires_at=now - timedelta(seconds=1),
                ),
            ]
        )
        await db_session.commit()

        with (
            patch("app.routers.qcm.QCM_MAX_OUTSTANDING_CLAIMS", 1),
            patch("app.routers.qcm.QCM_MAX_OUTSTANDING_BYTES", 1),
        ):
            await _check_qcm_staging_quota(db_session, user.id, 1, now=now)
        await db_session.rollback()

    async def test_staging_quota_fails_closed_for_live_legacy_unknown_size(
        self, db_session: AsyncSession
    ) -> None:
        user = _make_user()
        db_session.add(user)
        await db_session.commit()
        now = datetime.now(UTC)
        db_session.add(
            CasStagingClaim(
                user_id=user.id,
                file_key=f"cas/{'d' * 64}",
                sha256="d" * 64,
                size_bytes=None,
                expires_at=now + timedelta(hours=1),
            )
        )
        await db_session.commit()

        with pytest.raises(ServiceUnavailableError, match="legacy staging claims"):
            await _check_qcm_staging_quota(db_session, user.id, 1, now=now)
        await db_session.rollback()

    async def test_stage_uses_the_shared_upload_rate_limit_dependency(self) -> None:
        stage_route = next(
            route for route in router.routes if getattr(route, "path", None) == "/api/qcm/stage"
        )
        assert any(
            dependency.call is rate_limit_uploads
            for dependency in stage_route.dependant.dependencies
        )


# ── /api/qcm/parse-moodle endpoint tests ─────────────────────────────────────


@pytest.mark.asyncio
class TestParseMoodleEndpoint:
    def _xml_file(self, content: bytes, filename: str = "quiz.xml"):
        return {"file": (filename, BytesIO(content), "text/xml")}

    async def test_parse_moodle_valid(self, client: AsyncClient, db_session: AsyncSession):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        xml = _moodle_xml([{"name": "Math: Q1", "text": "What is 2+2?"}])
        resp = await client.post(
            "/api/qcm/parse-moodle",
            files=self._xml_file(xml),
            headers=_auth(user),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"] == 1
        assert len(body["chapters"]) >= 1

    async def test_parse_moodle_requires_auth(self, client: AsyncClient):
        xml = _moodle_xml([{"name": "Test: Q", "text": "Q?"}])
        resp = await client.post("/api/qcm/parse-moodle", files=self._xml_file(xml))
        assert resp.status_code == 401

    async def test_parse_moodle_rejects_non_xml(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        resp = await client.post(
            "/api/qcm/parse-moodle",
            files={"file": ("quiz.pdf", BytesIO(b"%PDF-1.4"), "application/pdf")},
            headers=_auth(user),
        )
        assert resp.status_code == 422

    async def test_parse_moodle_rejects_oversized_file(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        # 11 MB of data
        big_xml = b"<?xml version='1.0'?><quiz>" + b"x" * (11 * 1024 * 1024) + b"</quiz>"
        resp = await client.post(
            "/api/qcm/parse-moodle",
            files=self._xml_file(big_xml),
            headers=_auth(user),
        )
        assert resp.status_code == 413

    async def test_parse_moodle_reads_only_one_byte_past_limit(
        self, db_session: AsyncSession
    ) -> None:
        from app.routers.qcm import MOODLE_XML_MAX_BYTES, parse_moodle_xml

        user = _make_user()
        db_session.add(user)
        await db_session.flush()
        upload = AsyncMock()
        upload.filename = "quiz.xml"
        upload.read.return_value = b"x" * (MOODLE_XML_MAX_BYTES + 1)

        with pytest.raises(HTTPException) as exc_info:
            await parse_moodle_xml(user, upload)
        assert exc_info.value.status_code == 413
        upload.read.assert_awaited_once_with(MOODLE_XML_MAX_BYTES + 1)

    async def test_parse_moodle_invalid_xml_returns_422(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        resp = await client.post(
            "/api/qcm/parse-moodle",
            files=self._xml_file(b"not valid xml <<", "broken.xml"),
            headers=_auth(user),
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        "xml",
        [
            b'<!DOCTYPE q [<!ENTITY e "x">]><quiz>&e;</quiz>',
            b'<?xml version="1.0" encoding="nope"?><quiz/>',
        ],
    )
    async def test_parse_moodle_refused_xml_returns_422(
        self, client: AsyncClient, db_session: AsyncSession, xml: bytes
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.commit()

        resp = await client.post(
            "/api/qcm/parse-moodle", files=self._xml_file(xml), headers=_auth(user)
        )
        assert resp.status_code == 422

    async def test_parse_moodle_returns_valid_qcm_structure(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user = _make_user()
        db_session.add(user)
        await db_session.flush()

        xml = _moodle_xml(
            [
                {"name": "Physics: Newton's law", "text": "What is F=ma?"},
                {"name": "Physics: Gravity", "text": "g = ?"},
            ]
        )
        resp = await client.post(
            "/api/qcm/parse-moodle",
            files=self._xml_file(xml),
            headers=_auth(user),
        )
        assert resp.status_code == 200
        body = resp.json()
        # Should pass our own QCM validator (result is stageable as-is)
        _validate_qcm_structure(body)


# ── MIME / extension integration ─────────────────────────────────────────────


class TestQCMMimeType:
    def test_qcm_extension_in_allowed_extensions(self):
        from app.core.media.mimetypes import ALLOWED_EXTENSIONS

        assert ".qcm" in ALLOWED_EXTENSIONS

    def test_qcm_mime_in_allowed_mime_types(self):
        from app.core.media.mimetypes import ALLOWED_MIME_TYPES, QCM_MIME_TYPE

        assert QCM_MIME_TYPE in ALLOWED_MIME_TYPES

    def test_qcm_extension_mapping(self):
        from app.core.media.mimetypes import EXTENSION_MAPPING, QCM_MIME_TYPE

        assert QCM_MIME_TYPE in EXTENSION_MAPPING.get(".qcm", [])

    def test_qcm_mime_to_extension(self):
        from app.core.media.mimetypes import MIME_TO_EXTENSION, QCM_MIME_TYPE

        assert MIME_TO_EXTENSION[QCM_MIME_TYPE] == ".qcm"

    def test_mime_registry_is_supported_qcm(self):
        from app.core.media.mimetypes import MimeRegistry

        assert MimeRegistry.is_supported_extension(".qcm") is True

    def test_mime_registry_allowed_mime_qcm(self):
        from app.core.media.mimetypes import QCM_MIME_TYPE, MimeRegistry

        assert MimeRegistry.is_allowed_mime(QCM_MIME_TYPE) is True


# ── Schema: qcm in ALLOWED_MATERIAL_TYPES ────────────────────────────────────


class TestQCMMaterialType:
    def test_qcm_in_allowed_material_types(self):
        from app.schemas.pull_request import ALLOWED_MATERIAL_TYPES

        assert "qcm" in ALLOWED_MATERIAL_TYPES

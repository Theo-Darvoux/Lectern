"""Tests for the GET /api/qcm/limits DTO and the limits it exposes.

The DTO is the single source of truth for the QCM size limits the web client
validates against. It must expose every limit the API enforces on staged QCMs
— and only those: the API enforces no chapter-count limit, so the DTO has no
chapter entry (the web's MAX_CHAPTERS_PER_QCM is a client-side UI guard only).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.routers import qcm as qcm_router
from app.routers.qcm import _validate_qcm_structure, get_qcm_limits


def _qcm_with_images(count: int, image_payload_chars: int = 64) -> dict[str, Any]:
    """A valid QCM whose images values are ``22 + image_payload_chars`` chars long."""
    return {
        "version": 1,
        "chapters": [
            {
                "id": "ch1",
                "title": "C",
                "questions": [
                    {
                        "id": "q1",
                        "text": "Q?",
                        "answers": [{"id": "a1", "text": "A", "correct": True}],
                    }
                ],
            }
        ],
        "images": {
            f"img_{i}": "data:image/png;base64," + "A" * image_payload_chars for i in range(count)
        },
    }


def _qcm_with_questions(count: int, answers_per_question: int = 1) -> dict[str, Any]:
    qcm = _qcm_with_images(0)
    qcm["chapters"][0]["questions"] = [
        {
            "id": f"q{i}",
            "text": "Q?",
            "answers": [
                {"id": f"a{j}", "text": "A", "correct": j == 0} for j in range(answers_per_question)
            ],
        }
        for i in range(count)
    ]
    return qcm


@pytest.mark.asyncio
async def test_limits_dto_exposes_every_enforced_limit() -> None:
    dto = await get_qcm_limits()
    assert dto == {
        "max_questions_per_qcm": qcm_router.QCM_MAX_QUESTIONS,
        "max_answers_per_question": qcm_router.QCM_MAX_ANSWERS_PER_QUESTION,
        "max_images_per_qcm": qcm_router.QCM_MAX_IMAGES,
        "max_image_chars": qcm_router.QCM_MAX_IMAGE_CHARS,
    }
    # No chapter entry: the API enforces no chapter-count limit.
    assert not any("chapter" in key for key in dto)


@pytest.mark.asyncio
async def test_limits_dto_reflects_modified_limits() -> None:
    """The divergence scenario: with QCM_MAX_IMAGES=10 / QCM_MAX_IMAGE_CHARS=1000
    and questions=7 / answers=3, the DTO must report 7/3/10/1000 — previously it
    reported only the first two."""
    with (
        patch.object(qcm_router, "QCM_MAX_QUESTIONS", 7),
        patch.object(qcm_router, "QCM_MAX_ANSWERS_PER_QUESTION", 3),
        patch.object(qcm_router, "QCM_MAX_IMAGES", 10),
        patch.object(qcm_router, "QCM_MAX_IMAGE_CHARS", 1000),
    ):
        dto = await get_qcm_limits()
    assert dto == {
        "max_questions_per_qcm": 7,
        "max_answers_per_question": 3,
        "max_images_per_qcm": 10,
        "max_image_chars": 1000,
    }


def test_stage_validation_enforces_the_modified_image_count_limit() -> None:
    """11 images are refused with 422 when QCM_MAX_IMAGES is 10; the web must
    refuse the same file when the DTO says 10."""
    with patch.object(qcm_router, "QCM_MAX_IMAGES", 10):
        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(_qcm_with_images(11))
        assert exc.value.status_code == 422
        assert "10" in str(exc.value.detail)
        _validate_qcm_structure(_qcm_with_images(10))  # exactly at the limit passes


def test_stage_validation_enforces_the_modified_image_char_limit() -> None:
    with patch.object(qcm_router, "QCM_MAX_IMAGE_CHARS", 1000):
        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(_qcm_with_images(1, image_payload_chars=2000))
        assert exc.value.status_code == 422
        _validate_qcm_structure(_qcm_with_images(1, image_payload_chars=900))


def test_stage_validation_enforces_modified_question_and_answer_limits() -> None:
    with (
        patch.object(qcm_router, "QCM_MAX_QUESTIONS", 7),
        patch.object(qcm_router, "QCM_MAX_ANSWERS_PER_QUESTION", 3),
    ):
        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(_qcm_with_questions(8))
        assert exc.value.status_code == 422
        _validate_qcm_structure(_qcm_with_questions(7))

        with pytest.raises(HTTPException) as exc:
            _validate_qcm_structure(_qcm_with_questions(1, answers_per_question=4))
        assert exc.value.status_code == 422
        _validate_qcm_structure(_qcm_with_questions(1, answers_per_question=3))

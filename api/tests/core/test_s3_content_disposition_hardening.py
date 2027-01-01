"""Hardening tests for the S3-direct Content-Disposition and file_name validation.

The S3 direct path interpolates the filename into a quoted-string
``ResponseContentDisposition`` parameter. These tests capture the exact Params
handed to the S3 client and prove CR/LF, quotes and backslashes can no longer
break the quoted-string, while ``filename*`` keeps the exact UTF-8 name.

Note: this proves the header *value* handed to S3 is well-formed. An actual
HTTP response-splitting exploit against a real S3 endpoint is not demonstrated
here.
"""

from contextlib import asynccontextmanager
from urllib.parse import quote, unquote

import pytest
from pydantic import ValidationError

from app.config import settings
from app.core.storage.backends.s3 import S3Backend
from app.core.storage.content_disposition import ascii_filename_fallback
from app.schemas.pull_request import CreateMaterialOp, PullRequestCreate, _validate_file_name


class _FakeS3Client:
    """Captures the Params of generate_presigned_url instead of sending them."""

    def __init__(self, captured: dict) -> None:
        self._captured = captured

    async def generate_presigned_url(self, operation: str, **kwargs: object) -> str:
        params = kwargs["Params"]
        assert isinstance(params, dict)
        self._captured.update(params)
        return "https://s3.example.test/lectern/cas/abc123?X-Amz-Signature=abc"


def _direct_backend(monkeypatch: pytest.MonkeyPatch) -> tuple[S3Backend, dict]:
    """Return an S3Backend on the direct (non-worker) path with Params captured."""
    monkeypatch.setattr(settings, "worker_zip_url", "")
    captured: dict = {}
    backend = S3Backend()

    @asynccontextmanager
    async def fake_client(cfg: dict | None = None):
        yield _FakeS3Client(captured)

    monkeypatch.setattr(backend, "_client", fake_client)
    return backend, captured


# ---------------------------------------------------------------------------
# S3 direct Content-Disposition (captured Params)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crlf_and_quotes_cannot_break_the_quoted_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, captured = _direct_backend(monkeypatch)
    filename = 'x"\r\nX-Test: 1\r\n".pdf'

    await backend.generate_presigned_get("cas/abc123", filename=filename, force_download=True)

    disposition = captured["ResponseContentDisposition"]
    assert "\r" not in disposition
    assert "\n" not in disposition
    # Every `"`, CR and LF became `_`; printable ASCII is preserved.
    assert disposition == (
        f"attachment; filename=\"x___X-Test: 1___.pdf\"; filename*=UTF-8''{quote(filename)}"
    )
    # filename* still carries the exact original name.
    star = disposition.split("filename*=UTF-8''", 1)[1]
    assert unquote(star) == filename


@pytest.mark.asyncio
async def test_backslash_and_quote_are_replaced_in_the_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, captured = _direct_backend(monkeypatch)
    filename = 'a"b\\c.pdf'

    await backend.generate_presigned_get("cas/abc123", filename=filename)

    disposition = captured["ResponseContentDisposition"]
    assert disposition == (
        f"attachment; filename=\"a_b_c.pdf\"; filename*=UTF-8''{quote(filename)}"
    )
    assert unquote(disposition.split("filename*=UTF-8''", 1)[1]) == filename


@pytest.mark.asyncio
async def test_unicode_filename_keeps_exact_utf8_name_in_filename_star(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, captured = _direct_backend(monkeypatch)

    await backend.generate_presigned_get(
        "cas/abc123", filename="Cours Réseaux.pdf", force_download=False
    )

    disposition = captured["ResponseContentDisposition"]
    assert disposition.startswith("inline; ")
    assert 'filename="Cours R_seaux.pdf"' in disposition
    assert "filename*=UTF-8''Cours%20R%C3%A9seaux.pdf" in disposition


@pytest.mark.asyncio
async def test_normal_filename_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, captured = _direct_backend(monkeypatch)

    await backend.generate_presigned_get("cas/abc123", filename="report final.pdf")

    assert captured["ResponseContentDisposition"] == (
        "attachment; filename=\"report final.pdf\"; filename*=UTF-8''report%20final.pdf"
    )


def test_ascii_fallback_matches_the_worker_rules() -> None:
    assert ascii_filename_fallback('a"b\\c') == "a_b_c"
    assert ascii_filename_fallback("Cours Réseaux.pdf") == "Cours R_seaux.pdf"
    assert ascii_filename_fallback("tab\tdel\x7f") == "tab_del_"
    assert ascii_filename_fallback("plain-ASCII_123.txt") == "plain-ASCII_123.txt"


# ---------------------------------------------------------------------------
# _validate_file_name: C0/C1/DEL control characters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "a\rb",  # CR
        "a\nb",  # LF
        "a\r\nb",  # CRLF
        "a\x00b",  # NUL
        "a\x01b",  # C0
        "a\tb",  # HT (C0)
        "a\x0bb",  # VT (C0)
        "a\x7fb",  # DEL
        "a\x80b",  # C1
        "a\x9fb",  # C1
    ],
)
def test_validate_file_name_rejects_control_characters(bad: str) -> None:
    with pytest.raises(ValueError, match="file_name"):
        _validate_file_name(bad)


def test_validate_file_name_accepts_normal_names_unchanged() -> None:
    assert _validate_file_name(None) is None
    assert _validate_file_name("rapport final.pdf") == "rapport final.pdf"
    assert _validate_file_name("Cours Réseaux.pdf") == "Cours Réseaux.pdf"
    # Quotes stay allowed: the Content-Disposition fallback neutralizes them.
    assert _validate_file_name('guillemets "autorises".pdf') == 'guillemets "autorises".pdf'


def test_create_material_op_rejects_crlf_in_file_name() -> None:
    with pytest.raises(ValidationError):
        CreateMaterialOp(title="Doc", type="document", file_name="a\r\nb.pdf")


def test_pull_request_create_rejects_crlf_in_file_name_end_to_end() -> None:
    """strip_null_chars keeps CR/LF, so the file_name validator must catch them."""
    with pytest.raises(ValidationError):
        PullRequestCreate(
            title="Titre valide",
            operations=[
                {
                    "op": "create_material",
                    "title": "Doc",
                    "type": "document",
                    "file_name": "a\r\nb.pdf",
                }
            ],
        )


def test_pull_request_create_accepts_a_normal_file_name() -> None:
    pr = PullRequestCreate(
        title="Titre valide",
        operations=[
            {
                "op": "create_material",
                "title": "Doc",
                "type": "document",
                "file_name": "rapport final.pdf",
            }
        ],
    )
    assert pr.operations[0].file_name == "rapport final.pdf"

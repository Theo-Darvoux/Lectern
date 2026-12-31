from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def _production_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "production",
        "secret_key": "j" * 32,
        "database_url": "postgresql+asyncpg://lectern:production-password@postgres/lectern",
        "meili_master_key": "production-meili-key",
        "eurooffice_jwt_secret": "o" * 32,
        "eurooffice_file_token_secret": "f" * 32,
        "s3_access_key": "production-storage-access",
        "s3_secret_key": "production-storage-secret",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("secret_key", "short", "SECRET_KEY must contain at least 32 bytes"),
        (
            "eurooffice_jwt_secret",
            "short",
            "EUROOFFICE_JWT_SECRET must contain at least 32 bytes",
        ),
        (
            "eurooffice_file_token_secret",
            "short",
            "EUROOFFICE_FILE_TOKEN_SECRET must contain at least 32 bytes",
        ),
        (
            "database_url",
            "postgresql+asyncpg://lectern:lectern_dev_password@postgres/lectern",
            "DATABASE_URL uses an example password",
        ),
        ("meili_master_key", "change-me-to-a-random-key", "MEILI_MASTER_KEY must be set"),
        ("dev_login_code_enabled", True, "DEV_LOGIN_CODE_ENABLED is forbidden"),
        ("s3_access_key", "minioadmin", "development credentials are forbidden"),
        ("s3_secret_key", "minioadmin", "development credentials are forbidden"),
        (
            "bootstrap_token",
            "short",
            "BOOTSTRAP_TOKEN must be exactly 64 hexadecimal characters",
        ),
        (
            "bootstrap_token",
            "z" * 64,
            "BOOTSTRAP_TOKEN must be exactly 64 hexadecimal characters",
        ),
    ],
)
def test_production_rejects_weak_or_development_secrets(
    field: str,
    value: object,
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        _production_settings(**{field: value})


def test_bootstrap_token_format_is_enforced_outside_production() -> None:
    with pytest.raises(ValidationError, match="exactly 64 hexadecimal characters"):
        Settings(_env_file=None, environment="development", bootstrap_token="z" * 64)


def test_production_worker_delivery_requires_strong_hmac_secret() -> None:
    with pytest.raises(ValidationError, match="WORKER_ZIP_HMAC_SECRET must contain"):
        _production_settings(
            worker_zip_url="https://downloads.example.test",
            worker_zip_hmac_secret="short",
        )


def test_production_accepts_independent_strong_secrets() -> None:
    settings = _production_settings(
        worker_zip_url="https://downloads.example.test",
        worker_zip_hmac_secret="w" * 32,
    )
    assert settings.environment == "production"

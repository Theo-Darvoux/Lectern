"""Least-privilege validation for the worker runtime role.

Proves the role-based secret validation in ``app/config.py`` and the explicit
``x-worker-env`` anchor in ``compose.yaml``: the API keeps every production
requirement while the workers only require the secrets on the paths they
actually execute (no EuroOffice router, no delivery URL generation).

Evidence for the role split (see app/config.py ``_check_secrets``):
- EuroOffice secrets are only read by ``app/routers/eurooffice.py``, which no
  worker imports.
- Delivery (``WORKER_ZIP_*``) is only reached through ``generate_presigned_get``,
  which no worker job calls.
- ``SECRET_KEY``/CAS, ``DATABASE_URL``, ``MEILI_MASTER_KEY`` and the S3
  credentials sit on paths both roles run, so they stay required for workers.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]

# Strong, non-placeholder values for the secrets every production role needs.
_STRONG_SECRET_KEY = "unit-test-secret-key-0123456789abcdef"
_STRONG_DATABASE_URL = "postgresql+asyncpg://lectern:UnitTestDbPass@postgres:5432/lectern"
_STRONG_MEILI_KEY = "unit-test-meili-master-key"
_STRONG_S3_ACCESS = "unit-test-s3-access-key"
_STRONG_S3_SECRET = "unit-test-s3-secret-key"
# API-only secrets (EuroOffice / delivery), strong and distinct.
_STRONG_EUROOFFICE_JWT = "unit-test-eurooffice-jwt-secret-0123"
_STRONG_EUROOFFICE_FILE = "unit-test-eurooffice-file-token-secret-456"
_STRONG_HMAC = "unit-test-worker-zip-hmac-secret-789"

# config.py placeholder default for an unset EuroOffice secret.
_EUROOFFICE_JWT_PLACEHOLDER = "change-me-eurooffice-jwt-secret"

# Env vars that tests/__init__.py or the host may set and that would otherwise
# leak into Settings(); cleared so each test below is hermetic.
_LEAKY_ENV_VARS = (
    "ENVIRONMENT",
    "APP_ROLE",
    "SECRET_KEY",
    "DATABASE_URL",
    "DATABASE_POOL_MODE",
    "BOOTSTRAP_TOKEN",
    "DEV_LOGIN_CODE_ENABLED",
    "MEILI_URL",
    "MEILI_MASTER_KEY",
    "MEILI_SEARCH_KEY",
    "EUROOFFICE_JWT_SECRET",
    "EUROOFFICE_FILE_TOKEN_SECRET",
    "EUROOFFICE_INTERNAL_API_BASE_URL",
    "STORAGE_BACKEND",
    "S3_ENDPOINT",
    "S3_PUBLIC_ENDPOINT",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "S3_BUCKET",
    "S3_REGION",
    "S3_USE_SSL",
    "S3_USE_ACCELERATE_ENDPOINT",
    "WORKER_ZIP_URL",
    "WORKER_ZIP_HMAC_SECRET",
    "MALWARE_SCAN_ENABLED",
    "MALWAREBAZAAR_API_KEY",
    "MALWAREBAZAAR_URL",
    "MALWAREBAZAAR_TIMEOUT",
    "MALWAREBAZAAR_FAIL_CLOSED",
    "REDIS_URL",
    "CAS_HKDF_SALT",
    "CAS_HKDF_INFO",
)


@pytest.fixture
def clean_settings_env(monkeypatch):
    for var in _LEAKY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _set_shared_production_secrets(monkeypatch) -> None:
    """Secrets required on paths both the API and the workers execute."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SECRET_KEY", _STRONG_SECRET_KEY)
    monkeypatch.setenv("DATABASE_URL", _STRONG_DATABASE_URL)
    monkeypatch.setenv("MEILI_MASTER_KEY", _STRONG_MEILI_KEY)
    monkeypatch.setenv("S3_ACCESS_KEY", _STRONG_S3_ACCESS)
    monkeypatch.setenv("S3_SECRET_KEY", _STRONG_S3_SECRET)


def _set_api_only_secrets(monkeypatch) -> None:
    monkeypatch.setenv("EUROOFFICE_JWT_SECRET", _STRONG_EUROOFFICE_JWT)
    monkeypatch.setenv("EUROOFFICE_FILE_TOKEN_SECRET", _STRONG_EUROOFFICE_FILE)


# --- Role-based settings validation -------------------------------------


def test_worker_role_accepts_minimal_env_without_eurooffice(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "worker")
    # EUROOFFICE_* intentionally left unset -> config.py placeholder defaults.
    settings = Settings(_env_file=None)
    assert settings.app_role == "worker"
    assert settings.eurooffice_jwt_secret == _EUROOFFICE_JWT_PLACEHOLDER


def test_api_role_still_requires_eurooffice_secrets(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "api")
    with pytest.raises(ValueError, match="EUROOFFICE_JWT_SECRET"):
        Settings(_env_file=None)


def test_default_role_is_api_and_fails_safe(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    # APP_ROLE unset -> defaults to "api", so the EuroOffice guard still fires.
    with pytest.raises(ValueError, match="EUROOFFICE_JWT_SECRET"):
        Settings(_env_file=None)


def test_api_role_accepts_full_strong_env(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    _set_api_only_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "api")
    assert Settings(_env_file=None).app_role == "api"


def test_api_role_requires_distinct_eurooffice_file_token_secret(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "api")
    clean_settings_env.setenv("EUROOFFICE_JWT_SECRET", _STRONG_EUROOFFICE_JWT)
    # Same value as the JWT secret -> forbidden.
    clean_settings_env.setenv("EUROOFFICE_FILE_TOKEN_SECRET", _STRONG_EUROOFFICE_JWT)
    with pytest.raises(ValueError, match="must differ"):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "var,bad_value,match",
    [
        (
            "SECRET_KEY",
            "change-this-to-a-secure-random-string-with-at-least-32-bytes",
            "SECRET_KEY must be set",
        ),
        ("SECRET_KEY", "short", "SECRET_KEY must contain at least 32 bytes"),
        (
            "DATABASE_URL",
            "postgresql+asyncpg://lectern:lectern@postgres:5432/lectern",
            "example password",
        ),
        ("MEILI_MASTER_KEY", "change-me", "MEILI_MASTER_KEY"),
        ("S3_ACCESS_KEY", "minioadmin", "MinIO"),
        ("S3_SECRET_KEY", "minioadmin", "MinIO"),
    ],
)
def test_worker_role_refuses_missing_required_secret(
    clean_settings_env, var: str, bad_value: str, match: str
) -> None:
    _set_shared_production_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "worker")
    clean_settings_env.setenv(var, bad_value)
    with pytest.raises(ValueError, match=match):
        Settings(_env_file=None)


# --- Conditional paths, tested in both states ---------------------------


def test_api_delivery_hmac_required_when_worker_zip_url_set(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    _set_api_only_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "api")
    clean_settings_env.setenv("WORKER_ZIP_URL", "https://worker.example.com")
    clean_settings_env.setenv("WORKER_ZIP_HMAC_SECRET", "short")
    with pytest.raises(ValueError, match="WORKER_ZIP_HMAC_SECRET"):
        Settings(_env_file=None)


def test_api_delivery_hmac_accepted_when_strong_or_disabled(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    _set_api_only_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "api")
    # Enabled with a strong HMAC -> accepted.
    clean_settings_env.setenv("WORKER_ZIP_URL", "https://worker.example.com")
    clean_settings_env.setenv("WORKER_ZIP_HMAC_SECRET", _STRONG_HMAC)
    assert Settings(_env_file=None).worker_zip_hmac_secret == _STRONG_HMAC
    # Disabled (no URL) -> the HMAC is not required.
    clean_settings_env.delenv("WORKER_ZIP_URL")
    clean_settings_env.setenv("WORKER_ZIP_HMAC_SECRET", "short")
    assert Settings(_env_file=None).worker_zip_url == ""


def test_worker_role_does_not_enforce_delivery_secret(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "worker")
    # Workers never generate delivery URLs, so the delivery HMAC is an API-only
    # concern: even "enabled" with a weak secret the worker role accepts it.
    clean_settings_env.setenv("WORKER_ZIP_URL", "https://worker.example.com")
    clean_settings_env.setenv("WORKER_ZIP_HMAC_SECRET", "short")
    settings = Settings(_env_file=None)
    assert settings.app_role == "worker"
    assert settings.eurooffice_jwt_secret == _EUROOFFICE_JWT_PLACEHOLDER


def test_worker_bazaar_key_optional_in_both_states(clean_settings_env) -> None:
    _set_shared_production_secrets(clean_settings_env)
    clean_settings_env.setenv("APP_ROLE", "worker")
    # Bazaar API key absent -> accepted (YARA remains the gatekeeper).
    clean_settings_env.delenv("MALWAREBAZAAR_API_KEY", raising=False)
    assert Settings(_env_file=None).malwarebazaar_api_key is None
    # Bazaar API key present -> accepted.
    clean_settings_env.setenv("MALWAREBAZAAR_API_KEY", "unit-test-bazaar-key")
    assert Settings(_env_file=None).malwarebazaar_api_key == "unit-test-bazaar-key"


# --- Compose: explicit least-privilege worker env (static) --------------


def _service_block(compose: str, service: str, next_service: str) -> str:
    return compose.split(f"\n  {service}:\n", 1)[1].split(f"\n  {next_service}:\n", 1)[0]


def _anchor_text(compose: str, anchor: str, next_marker: str) -> str:
    return compose.split(anchor, 1)[1].split(next_marker, 1)[0]


def test_compose_workers_drop_env_file_and_api_keeps_it() -> None:
    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    for service, nxt in (
        ("worker", "worker-fast"),
        ("worker-fast", "worker-slow"),
        ("worker-slow", "web"),
    ):
        block = _service_block(compose, service, nxt)
        assert "env_file:" not in block, service
        assert "*worker-env" in block, service
    api_block = _service_block(compose, "api", "worker")
    assert "env_file:" in api_block
    assert "*common-env" in api_block


def test_compose_worker_env_anchors_exclude_api_only_secrets() -> None:
    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    shared = _anchor_text(compose, "x-shared-env: &shared-env", "x-common-env: &common-env")
    worker = _anchor_text(compose, "x-worker-env: &worker-env", "x-worker-base: &worker-base")
    for name, text in (("shared", shared), ("worker", worker)):
        for forbidden in (
            "EUROOFFICE_",
            "WORKER_ZIP_",
            "TRUSTED_PROXY_HOSTS",
            "BOOTSTRAP_TOKEN",
            "SMTP_",
            "MEILI_SEARCH_KEY",
            "FRONTEND_URL",
        ):
            assert forbidden not in text, f"{name} env must not reference {forbidden}"
    # Variables the workers genuinely need, across the two anchors they merge.
    for required in (
        "SECRET_KEY",
        "DATABASE_URL",
        "REDIS_URL",
        "CAS_HKDF_SALT",
        "MEILI_MASTER_KEY",
    ):
        assert required in shared, f"shared env missing {required}"
    for required in (
        "APP_ROLE: worker",
        "<<: *shared-env",
        "STORAGE_BACKEND",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "S3_BUCKET",
        "MAX_STORAGE_GB",
        "MAX_FILE_SIZE_MB",
        "UPLOAD_PIPELINE_MAX_SECONDS",
        "PR_EXPIRY_DAYS",
        "PR_REVERT_GRACE_DAYS",
        "THUMBNAIL_SIZE_PX",
        "MALWARE_SCAN_ENABLED",
        "OTEL_ENDPOINT",
    ):
        assert required in worker, f"worker env missing {required}"


# --- Compose: rendered environment (needs the docker CLI, no containers) --


def _render_compose(tmp_path: Path, extra_env: dict[str, str] | None = None) -> dict:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker CLI not available")
    # A throwaway runtime env file: proves the API still honours env_file while
    # the workers (no env_file) never see its variables. --env-file /dev/null
    # keeps Compose variable substitution away from any real .env.
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text(
        "ENVIRONMENT=production\nRENDER_SENTINEL=from-env-file\n", encoding="utf-8"
    )
    env = {
        **os.environ,
        "RUNTIME_ENV_FILE": str(runtime_env),
        "S3_ACCESS_KEY": "compose-dummy-access",
        "S3_SECRET_KEY": "compose-dummy-secret",
        "EUROOFFICE_JWT_SECRET": "compose-dummy-eurooffice",
        **(extra_env or {}),
    }
    cmd = [
        docker,
        "compose",
        "--env-file",
        "/dev/null",
        "-f",
        "compose.yaml",
        "config",
        "--format",
        "json",
    ]
    rendered = subprocess.run(
        cmd, cwd=REPO_ROOT, env=env, check=True, capture_output=True, text=True
    )
    return json.loads(rendered.stdout)


_WORKER_REQUIRED_ENV = (
    "STORAGE_BACKEND",
    "S3_ENDPOINT",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "S3_BUCKET",
    "S3_REGION",
    "SECRET_KEY",
    "CAS_HKDF_SALT",
    "CAS_HKDF_INFO",
    "MEILI_URL",
    "MEILI_MASTER_KEY",
    "DATABASE_URL",
    "REDIS_URL",
    "PROCESSING_ROOT",
    "MAX_STORAGE_GB",
    "MAX_FILE_SIZE_MB",
    "MAX_IMAGE_SIZE_MB",
    "MAX_VIDEO_SIZE_MB",
    "ALLOWED_EXTENSIONS",
    "ALLOWED_MIME_TYPES",
    "ALLOW_EXTERNAL_DOCUMENT_LINKS",
    "UPLOAD_PIPELINE_MAX_SECONDS",
    "TUS_MAX_SIZE_BYTES",
    "ENABLE_PRESIGNED_MULTIPART",
    "DIRECT_UPLOAD_THRESHOLD_MB",
    "PR_EXPIRY_DAYS",
    "PR_REVERT_GRACE_DAYS",
    "PR_MAX_OPS_STUDENT",
    "THUMBNAIL_QUALITY",
    "THUMBNAIL_SIZE_PX",
    "MALWARE_SCAN_ENABLED",
    "YARA_RULES_DIR",
    "MALWAREBAZAAR_API_KEY",
    "OTEL_ENDPOINT",
    "SANDBOX_MEMORY_LIMIT_MB",
    "GLOBAL_MAX_SUBPROCESSES",
)

_WORKER_FORBIDDEN_ENV = (
    "EUROOFFICE_JWT_SECRET",
    "EUROOFFICE_FILE_TOKEN_SECRET",
    "EUROOFFICE_INTERNAL_API_BASE_URL",
    "WORKER_ZIP_URL",
    "WORKER_ZIP_HMAC_SECRET",
    "TRUSTED_PROXY_HOSTS",
    "BOOTSTRAP_TOKEN",
    "SMTP_PASSWORD",
    "SMTP_USER",
    "MEILI_SEARCH_KEY",
    "FRONTEND_URL",
    "JWT_ACCESS_TOKEN_EXPIRE_DAYS",
    "RENDER_SENTINEL",
)


def test_compose_rendered_workers_have_least_privilege_env(tmp_path: Path) -> None:
    services = _render_compose(tmp_path)["services"]
    for name in ("worker", "worker-fast", "worker-slow"):
        env = services[name]["environment"]
        assert env.get("APP_ROLE") == "worker", name
        for key in _WORKER_REQUIRED_ENV:
            assert key in env, f"{name} missing required {key}"
        for key in _WORKER_FORBIDDEN_ENV:
            assert key not in env, f"{name} unexpectedly exposes {key}"
    api_env = services["api"]["environment"]
    assert api_env.get("APP_ROLE") == "api"
    assert "EUROOFFICE_JWT_SECRET" in api_env
    # The API still reads its env_file; the workers do not.
    assert api_env.get("RENDER_SENTINEL") == "from-env-file"


def test_compose_rendered_workers_keep_customised_behaviour_values(tmp_path: Path) -> None:
    """Non-default values must reach the workers, not silently revert to defaults.

    Before the explicit x-worker-env these came from env_file; this guards against
    a regression where a customised deployment falls back to config.py defaults.
    """
    custom = {
        "MAX_STORAGE_GB": "42",
        "UPLOAD_PIPELINE_MAX_SECONDS": "1234",
        "TUS_MAX_SIZE_BYTES": "777000",
        "PR_EXPIRY_DAYS": "21",
        "MAX_VIDEO_SIZE_MB": "333",
        "THUMBNAIL_SIZE_PX": "1024",
        "DIRECT_UPLOAD_THRESHOLD_MB": "25",
    }
    services = _render_compose(tmp_path, extra_env=custom)["services"]
    for name in ("worker", "worker-fast", "worker-slow"):
        env = services[name]["environment"]
        for key, value in custom.items():
            assert env.get(key) == value, f"{name} did not pass through {key}={value}"
    # The API's explicit environment layer is unchanged: these behaviour fields are
    # not injected into the API via common-env (it still reads them from env_file).
    api_env = services["api"]["environment"]
    assert "MAX_STORAGE_GB" not in api_env
    assert "UPLOAD_PIPELINE_MAX_SECONDS" not in api_env

"""Which email domains may register, and the admin view of the auth configuration."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.auth_config import AllowedDomain
from app.models.user import User

# Fallback used when DB has no AllowedDomain rows and ALLOWED_DOMAINS env is unset.
# Empty by default — operators configure allowed domains via the admin UI,
# the ALLOWED_DOMAINS env var, or enable allow_all_domains.
_FALLBACK_DOMAINS: list[dict[str, Any]] = []


def _parse_allowed_domains(raw: str) -> list[dict[str, Any]]:
    """Parse ALLOWED_DOMAINS env string into a list of domain policy dicts.

    Format: "domain1:auto,domain2:manual" — "auto" sets auto_approve=True,
    "manual" sets auto_approve=False. Default when mode is omitted is auto.
    """
    result = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            domain, mode = part.rsplit(":", 1)
            auto_approve = mode.strip().lower() != "manual"
        else:
            domain = part
            auto_approve = True
        result.append({"domain": domain.strip(), "auto_approve": auto_approve})
    return result


async def get_allowed_domains(db: AsyncSession) -> tuple[list[dict[str, Any]], bool]:
    """Resolve the allowed domain list from env override, DB rows, or hardcoded fallback.

    Returns ``(domains, domains_from_env)``.
    Domain resolution order:
    1. ALLOWED_DOMAINS env var — read-only; the UI shows an "overridden by .env" banner.
    2. allowed_domains DB table — editable via admin CRUD.
    3. _FALLBACK_DOMAINS — empty by default (no domains baked in).
    """
    if settings.allowed_domains:
        return _parse_allowed_domains(settings.allowed_domains), True
    domain_rows = list((await db.execute(select(AllowedDomain))).scalars().all())
    domains = (
        [{"id": str(d.id), "domain": d.domain, "auto_approve": d.auto_approve} for d in domain_rows]
        if domain_rows
        else _FALLBACK_DOMAINS
    )
    return domains, False


async def get_full_auth_config(db: AsyncSession) -> dict[str, Any]:
    """Return the full admin-facing config dict derived from environment settings.

    Only call this from the admin GET /config endpoint. All other callers should
    read ``settings`` directly — this function exists solely to produce the
    complete config dump in one pass for admin inspection.
    """
    domains, domains_from_env = await get_allowed_domains(db)

    return {
        "totp_enabled": settings.totp_enabled,
        "google_oauth_enabled": settings.google_oauth_enabled,
        "google_client_id": settings.google_client_id,
        "classic_auth_enabled": settings.classic_auth_enabled,
        "allow_all_domains": settings.allow_all_domains,
        "auto_approve_all_domains": settings.auto_approve_all_domains,
        "guest_access_enabled": settings.guest_access_enabled,
        "allow_external_document_links": settings.allow_external_document_links,
        "jwt_access_expire_days": settings.jwt_access_token_expire_days,
        "jwt_refresh_expire_days": settings.jwt_refresh_token_expire_days,
        "smtp_host": settings.smtp_host,
        "smtp_ip": settings.smtp_ip,
        "smtp_port": settings.smtp_port,
        "smtp_user": settings.smtp_user,
        "smtp_password": settings.smtp_password,
        "smtp_from": settings.smtp_from,
        "smtp_sender_name": settings.smtp_sender_name,
        "smtp_avatar_url": settings.smtp_avatar_url,
        "smtp_use_tls": settings.smtp_use_tls,
        "s3_endpoint": settings.s3_endpoint,
        "s3_access_key": settings.s3_access_key,
        "s3_secret_key": settings.s3_secret_key,
        "s3_bucket": settings.s3_bucket,
        "s3_public_endpoint": settings.s3_public_endpoint,
        "s3_region": settings.s3_region,
        "s3_use_ssl": settings.s3_use_ssl,
        "max_storage_gb": settings.max_storage_gb,
        "max_file_size_mb": settings.max_file_size_mb,
        "max_image_size_mb": settings.max_image_size_mb,
        "max_audio_size_mb": settings.max_audio_size_mb,
        "max_video_size_mb": settings.max_video_size_mb,
        "max_document_size_mb": settings.max_document_size_mb,
        "max_office_size_mb": settings.max_office_size_mb,
        "max_text_size_mb": settings.max_text_size_mb,
        "thumbnail_quality": settings.thumbnail_quality,
        "thumbnail_size_px": settings.thumbnail_size_px,
        "allowed_extensions": settings.allowed_extensions,
        "allowed_mime_types": settings.allowed_mime_types,
        "site_name": settings.site_name,
        "site_name_style": settings.site_name_style,
        "site_description": settings.site_description,
        "site_logo_url": settings.site_logo_url,
        "site_favicon_url": settings.site_favicon_url,
        "primary_color": settings.primary_color,
        "footer_text": settings.footer_text,
        "footer_logo_url": settings.footer_logo_url,
        "organization_url": settings.organization_url,
        "og_image_url": settings.og_image_url,
        "bg_watermark_url": settings.bg_watermark_url,
        "bg_watermark_opacity_light": settings.bg_watermark_opacity_light,
        "bg_watermark_opacity_dark": settings.bg_watermark_opacity_dark,
        "legal_name": settings.legal_name,
        "legal_address": settings.legal_address,
        "legal_siret": settings.legal_siret,
        "contact_email": settings.contact_email,
        "dpo_email": settings.dpo_email,
        "dpo_address": settings.dpo_address,
        "data_transfers": settings.data_transfers,
        "legal_version": settings.legal_version,
        "domains": domains,
        "domains_from_env": domains_from_env,
    }


async def validate_email_for_auth(email: str, db: AsyncSession) -> bool:
    """Validate an email for authentication or first-time registration.

    Existing accounts are always allowed to authenticate regardless of the
    current domain registration policy. Domain restrictions govern who may
    create a *new* account; removing a domain must not lock existing users (and
    especially the bootstrap administrator) out of the installation.

    For new accounts, returns the matching domain's ``auto_approve`` flag for
    role assignment. Raises ``ValueError`` when the domain is not allowed and
    ``allow_all_domains`` is False.
    """
    email = email.strip().lower()

    existing_user = await db.scalar(
        select(User).where(User.email == email, User.deleted_at.is_(None))
    )
    if existing_user is not None:
        return bool(existing_user.auto_approve)

    domains, _ = await get_allowed_domains(db)

    domain = email.split("@")[1] if "@" in email else ""
    for d in domains:
        if d["domain"] == domain:
            return bool(d["auto_approve"])

    if settings.allow_all_domains:
        return bool(settings.auto_approve_all_domains)

    raise ValueError(f"Email domain @{domain} is not allowed")

from __future__ import annotations

import hashlib
import hmac as _hmac

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import settings


def _derive_cas_signing_key() -> bytes:
    """Derive a dedicated CAS signing key from the server's secret key using HKDF."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=settings.cas_hkdf_salt.encode(),
        info=settings.cas_hkdf_info.encode(),
    )
    return hkdf.derive(settings.secret_key.get_secret_value().encode())


_cas_signing_key: bytes | None = None


def hmac_cas_key(sha256: str) -> str:
    """Return the stored CAS key of a file SHA-256.

    The object lives at ``cas/<digest>``, where ``digest`` follows the last colon.
    """
    global _cas_signing_key
    if _cas_signing_key is None:
        _cas_signing_key = _derive_cas_signing_key()
    digest = _hmac.new(_cas_signing_key, sha256.encode(), hashlib.sha256).hexdigest()
    return f"upload:cas:{digest}"

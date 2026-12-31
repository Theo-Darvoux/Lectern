"""Redis key names and TTLs of upload lifecycle state."""

from app.core.common.upload_keys import UPLOAD_CANCEL_PREFIX

IDEM_KEY_PREFIX = "upload:idem:"
IDEM_TTL = 25 * 3600  # 25 h -- slightly longer than the 24 h file TTL
UPLOAD_INTENT_PREFIX = "upload:intent:"
UPLOAD_INTENT_TTL = 3600  # 1 h to complete a presigned single-part upload
MULTIPART_INTENT_TTL = 24 * 3600  # resumable, so it matches the tus session lifetime
UPLOAD_CANCEL_TTL = 24 * 3600
DIRECT_UPLOAD_CANCEL_TTL = 600


def direct_upload_cancel_key(user_id: str, upload_id: str) -> str:
    """Marks a cancellation that arrived before the direct upload had a database row."""
    return f"upload:cancelled-direct:{user_id}:{upload_id}"


def upload_cancel_key(upload_id: str) -> str:
    return f"{UPLOAD_CANCEL_PREFIX}{upload_id}"


def upload_lifecycle_lock_name(upload_id: str) -> str:
    return f"upload-lifecycle:{upload_id}"

"""Upload lifecycle shared by the upload routes and workers.

The transports (direct, presigned, tus, batch zip) stay in the routers: their state
and the order in which they reserve capacity differ.
"""

from app.services.upload.admission import (
    MAX_PENDING_UPLOADS,
    check_pending_cap,
    create_upload_row,
)
from app.services.upload.cancellation import UploadCancellationResult, cancel_upload_lifecycle
from app.services.upload.keys import (
    DIRECT_UPLOAD_CANCEL_TTL,
    IDEM_KEY_PREFIX,
    IDEM_TTL,
    MULTIPART_INTENT_TTL,
    UPLOAD_INTENT_PREFIX,
    UPLOAD_INTENT_TTL,
    direct_upload_cancel_key,
    upload_cancel_key,
    upload_lifecycle_lock_name,
)
from app.services.upload.processing_queue import enqueue_processing, queue_processing_after_commit
from app.services.upload.tus_sessions import (
    TUS_ACTIVE_SESSIONS,
    TUS_STATE_PREFIX,
    TUS_STATE_TTL,
    create_tus_session,
    delete_tus_session,
    load_tus_session,
    tus_lock_name,
    tus_state_key,
)

__all__ = [
    "DIRECT_UPLOAD_CANCEL_TTL",
    "direct_upload_cancel_key",
    "IDEM_KEY_PREFIX",
    "IDEM_TTL",
    "MAX_PENDING_UPLOADS",
    "MULTIPART_INTENT_TTL",
    "TUS_ACTIVE_SESSIONS",
    "TUS_STATE_PREFIX",
    "TUS_STATE_TTL",
    "UPLOAD_INTENT_PREFIX",
    "UPLOAD_INTENT_TTL",
    "UploadCancellationResult",
    "cancel_upload_lifecycle",
    "check_pending_cap",
    "create_tus_session",
    "create_upload_row",
    "delete_tus_session",
    "enqueue_processing",
    "load_tus_session",
    "queue_processing_after_commit",
    "tus_lock_name",
    "tus_state_key",
    "upload_cancel_key",
    "upload_lifecycle_lock_name",
]

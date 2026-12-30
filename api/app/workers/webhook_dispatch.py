"""Webhook dispatch ARQ job.

Reads an Upload row, signs a JSON payload with HMAC-SHA256, and POSTs it to the
registered webhook_url. Makes up to 3 attempts, then writes a dead letter.

Payload shape
-------------
{
  "event":      "upload.complete",
  "upload_id":  "<uuid>",
  "status":     "clean",
  "file_key":   "<s3-key or null>",
  "mime_type":  "<mime or null>",
  "size":       <bytes or null>,
  "sha256":     "<hex or null>",
  "timestamp":  "<ISO-8601 UTC>"
}

Signature
---------
Each request includes two headers:
  X-Lectern-Signature: sha256=<hex>
  X-Lectern-Delivery:  <random UUID per attempt>

The HMAC is computed over the UTF-8-encoded JSON body using the webhook secret
(``settings.webhook_secret``, which falls back to ``settings.secret_key``).
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.core.observability.metrics import upload_webhook_total
from app.core.security.url_validation import (
    PinnedRequestError,
    ResolvedHttpsUrl,
    post_pinned_https,
    resolve_safe_url_async,
)
from app.models.upload import Upload
from app.workers.retry import retry_unless_exhausted
from app.workers.upload.context import WorkerContext
from app.workers.upload.lifecycle_lock import upload_lifecycle_guard
from app.workers.upload.repository import UploadWorkerRepository

logger = logging.getLogger(__name__)

_RETRY_DELAYS = (30, 120)  # seconds before the second and third attempts
_MAX_ATTEMPTS = len(_RETRY_DELAYS) + 1
_TIMEOUT_SECONDS = 10.0


def _signing_secret() -> bytes:
    """Return the HMAC secret as bytes."""
    secret = settings.webhook_secret or settings.secret_key.get_secret_value()
    return secret.encode()


def _sign(body: bytes) -> str:
    """Compute HMAC-SHA256 signature over ``body``. Returns ``sha256=<hex>``."""
    sig = hmac.new(_signing_secret(), body, hashlib.sha256).hexdigest()
    return f"sha256={sig}"


async def _delivery_target(upload: Upload | None, upload_id: str) -> ResolvedHttpsUrl | None:
    """Return where to deliver, or ``None`` when the upload has no webhook to send."""
    if upload is None:
        logger.warning("dispatch_webhook: Upload %s not found in DB — skipping", upload_id)
        return None
    if not upload.webhook_url:
        return None
    if upload.status not in ("clean", "applied") or not upload.final_key:
        logger.info(
            "dispatch_webhook: upload %s is no longer publishable (status=%s) — skipping",
            upload_id,
            upload.status,
        )
        return None
    if (
        upload.status == "clean"
        and upload.final_key.startswith("cas/")
        and int(upload.cas_ref_count or 0) <= 0
    ):
        logger.info(
            "dispatch_webhook: upload %s no longer owns its CAS object — skipping", upload_id
        )
        return None

    target = await resolve_safe_url_async(upload.webhook_url)
    if target is None:
        # Callback URLs commonly contain provider capabilities in their
        # query string. Never serialize the configured URL into logs.
        logger.warning("dispatch_webhook: invalid webhook URL for upload %s — skipping", upload_id)
    return target


def _signed_request(upload: Upload) -> tuple[bytes, dict[str, str]]:
    """Build the body and headers of one delivery."""
    payload = {
        "event": "upload.complete",
        "upload_id": upload.upload_id,
        # Applied uploads transferred ownership into MaterialVersion, but
        # the immutable event being delivered is still upload completion.
        "status": "clean",
        "file_key": upload.final_key,
        "mime_type": upload.mime_type,
        "size": upload.size_bytes,
        "sha256": upload.sha256,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Lectern-Signature": _sign(body),
        "X-Lectern-Delivery": str(uuid.uuid4()),
        "X-Lectern-Event": "upload.complete",
        "User-Agent": "Lectern-Webhook/1.0",
    }
    return body, headers


async def _deliver_webhook_once(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    upload_id: str,
    attempt: int,
) -> str | None:
    """Deliver while holding the authoritative upload row lock.

    Returning a string requests a deferred retry. ``None`` means the attempt was
    delivered or authoritatively skipped. Database failures propagate so the caller
    can retry instead of silently losing the completion event.
    """
    async with session_factory() as session:
        upload = await session.scalar(
            select(Upload).where(Upload.upload_id == upload_id).with_for_update()
        )
        target = await _delivery_target(upload, upload_id)
        if upload is None or target is None:
            upload_webhook_total.labels(outcome="skipped").inc()
            return None

        body, headers = _signed_request(upload)
        try:
            response = await post_pinned_https(
                target, content=body, headers=headers, timeout=_TIMEOUT_SECONDS
            )
        except PinnedRequestError:
            # aiohttp exception strings can include the full request URL.
            return "pinned HTTPS request failed"

    if response.is_success:
        logger.info(
            "Webhook delivered for upload %s (attempt %d/%d, status %d)",
            upload_id,
            attempt,
            _MAX_ATTEMPTS,
            response.status_code,
        )
        upload_webhook_total.labels(outcome="success").inc()
        return None
    if response.status_code < 500:
        logger.warning(
            "Webhook HTTP %d for upload %s (permanent, not retrying)",
            response.status_code,
            upload_id,
        )
        upload_webhook_total.labels(outcome="http_error").inc()
        return None
    return f"HTTP {response.status_code}"


async def dispatch_webhook(ctx: dict, *, upload_id: str, attempt: int | None = None) -> None:  # type: ignore[type-arg]
    """Deliver one immutable completion event serialized with terminal transitions.

    ``attempt`` is ignored; jobs and dead letters from older versions still pass it.
    """
    worker_ctx = WorkerContext.from_arq_ctx(ctx)
    job_try = worker_ctx.job_try
    cause: Exception | None = None
    try:
        async with upload_lifecycle_guard(worker_ctx.redis, upload_id):
            failure = await _deliver_webhook_once(
                worker_ctx.db_sessionmaker, upload_id=upload_id, attempt=job_try
            )
    except Exception as exc:
        cause = exc
        failure = f"{type(exc).__name__}: {exc}"

    if failure is None:
        return

    # Retry scheduling happens after releasing all lifecycle/row locks. A
    # terminal transition may win before the retry, which then exits above.
    logger.warning(
        "Webhook attempt %d/%d failed for upload %s: %s",
        job_try,
        _MAX_ATTEMPTS,
        upload_id,
        failure,
    )
    retry_unless_exhausted(job_try, _RETRY_DELAYS, cause)

    logger.error("Webhook delivery failed for upload %s after %d attempts", upload_id, job_try)
    upload_webhook_total.labels(outcome="network_error").inc()

    repo = UploadWorkerRepository(worker_ctx)
    await repo.insert_dead_letter(
        upload_id=upload_id,
        job_name="dispatch_webhook",
        payload={"upload_id": upload_id},
        error=failure,
        attempts=job_try,
    )

"""Check the file hash against MalwareBazaar before a clean upload is published."""

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

import httpx

from app.config import settings
from app.core.common.exceptions import ServiceUnavailableError
from app.core.common.upload_errors import UploadErrorCode
from app.schemas.material import UploadStatus
from app.workers.upload.context import WorkerContext
from app.workers.upload.exceptions import UploadError
from app.workers.upload.scanner import get_fallback_scanner

logger = logging.getLogger(__name__)

_BAZAAR_ATTEMPTS = 3
_BAZAAR_RETRY_DELAYS_SECONDS = (0.5, 1.5)
_BAZAAR_CLEAN_TTL_SECONDS = 7 * 24 * 3600


class EmitStatus(Protocol):
    async def __call__(
        self,
        status: UploadStatus,
        detail: str | None = None,
        *,
        stage_name_or_label: str | None = None,
        stage_percent: float = 0.0,
    ) -> None: ...


async def run_bazaar_check(
    ctx: WorkerContext,
    *,
    upload_id: str,
    original_filename: str,
    original_sha256: str,
    emit_status: EmitStatus,
    remaining_seconds: Callable[[str], float],
) -> None:
    """Raise ``UploadError`` when the file is known malware or must not be published yet."""
    # Return before the lookup: a skipped check must not cache a clean verdict.
    if not settings.malware_scan_enabled:
        return
    # MalwareBazaar rejects anonymous requests, so without a key the lookup is
    # unconfigured rather than unavailable. Worker startup logs this once.
    if not settings.malwarebazaar_api_key:
        return
    cache_key = f"bazaar:clean:{original_sha256}"
    if await ctx.redis.get(cache_key):
        return

    await emit_status(
        UploadStatus.PROCESSING,
        detail="Checking against known malware signatures",
        stage_name_or_label="scanning",
        stage_percent=0.9,
    )

    scanner = ctx.scanner
    owns_scanner = scanner is None
    if scanner is None:
        scanner = get_fallback_scanner()
    try:
        threat: str | None = None
        for attempt in range(_BAZAAR_ATTEMPTS):
            try:
                threat = await scanner.check_malwarebazaar(
                    original_sha256,
                    original_filename,
                    fail_closed=True,
                )
                break
            except (httpx.HTTPError, ServiceUnavailableError) as exc:
                if attempt == _BAZAAR_ATTEMPTS - 1:
                    if not settings.malwarebazaar_fail_closed:
                        logger.warning(
                            "External malware scan unavailable for upload %s; "
                            "continuing under fail-open policy without caching a clean verdict: %s",
                            upload_id,
                            exc,
                        )
                        return
                    raise _scan_unavailable() from exc

                delay = _BAZAAR_RETRY_DELAYS_SECONDS[attempt]
                if remaining_seconds("malwarebazaar retry") <= delay:
                    raise _scan_unavailable() from exc
                await emit_status(
                    UploadStatus.PROCESSING,
                    detail=(
                        "External malware scan temporarily unavailable; "
                        f"retrying ({attempt + 2}/{_BAZAAR_ATTEMPTS})"
                    ),
                    stage_name_or_label="scanning",
                    stage_percent=0.9,
                )
                await asyncio.sleep(delay)
    finally:
        if owns_scanner:
            await scanner.close()

    if threat is None:
        try:
            await ctx.redis.set(cache_key, "1", ex=_BAZAAR_CLEAN_TTL_SECONDS)
        except Exception as exc:
            logger.warning(
                "Failed to cache clean MalwareBazaar verdict for upload %s: %s",
                upload_id,
                exc,
            )
        return

    safe_threat = str(threat).strip()[:200] or "unnamed threat"
    raise UploadError(
        UploadStatus.MALICIOUS,
        f'ERR_MALWARE_DETECTED: File hash matched known malware signature "{safe_threat}".',
    )


def _scan_unavailable() -> UploadError:
    return UploadError(
        UploadStatus.FAILED,
        "External malware scan is temporarily unavailable; please retry this upload.",
        error_code=UploadErrorCode.SCAN_UNAVAILABLE,
    )

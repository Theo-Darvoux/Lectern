from typing import Any

from arq.cron import cron

from app.config import settings
from app.core.common.upload_queues import UPLOAD_FAST_QUEUE, UPLOAD_SLOW_QUEUE
from app.core.database.redis import build_redis_settings, close_arq_pool, init_arq_pool
from app.workers.cleanup_uploads import cleanup_uploads
from app.workers.gdpr_cleanup import gdpr_cleanup
from app.workers.heartbeat import start_heartbeat, stop_heartbeat
from app.workers.index_content import (
    delete_indexed_item,
    index_directories_batch,
    index_directory,
    index_material,
    index_materials_batch,
    reconcile_search_documents,
)
from app.workers.outbox import dispatch_outbox
from app.workers.process_upload import process_upload
from app.workers.process_upload_post_scan import process_upload_post_scan
from app.workers.reap_stuck_uploads import reap_stuck_uploads
from app.workers.recalculate_thumbnail import recalculate_thumbnail
from app.workers.reconcile_multipart import reconcile_multipart_uploads
from app.workers.retention import purge_expired_history
from app.workers.storage_ops import (
    delete_storage_objects,
    release_storage_reservations,
    release_upload_quota,
)
from app.workers.upload.constants import UPLOAD_JOB_TIMEOUT_SECONDS
from app.workers.view_reset import reset_14d_views, reset_daily_views
from app.workers.year_rollover import year_rollover


async def startup(ctx: dict[str, Any]) -> None:
    import logging
    import shutil

    logger = logging.getLogger(__name__)

    if not shutil.which("bwrap"):
        raise RuntimeError(
            "bwrap (bubblewrap) is required but not found. Install it: apt install bubblewrap"
        )

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.security.processing_paths import remove_stale_processing_files
    from app.core.security.scanner import MalwareScanner

    if removed := remove_stale_processing_files(UPLOAD_JOB_TIMEOUT_SECONDS):
        logger.info("Removed %d stale file(s) from the processing root", removed)

    # Workers need their own arq pool to enqueue follow-up jobs (outbox rows).
    try:
        await init_arq_pool()
    except Exception as exc:
        logger.warning(
            "ARQ pool init failed in worker (follow-up jobs stay in the outbox): %s", exc
        )

    # Workers produce SSE events (e.g. auto-merge -> pr_approved) but never hold
    # client connections, so publish-only: no subscriber loop needed.
    from app.core.events.sse import start_sse_pubsub

    try:
        await start_sse_pubsub(subscribe=False)
    except Exception as exc:
        logger.warning("SSE pub/sub init failed in worker (live updates degraded): %s", exc)

    scanner = MalwareScanner()
    scanner.initialize()
    ctx["scanner"] = scanner
    if settings.malware_scan_enabled and not settings.malwarebazaar_api_key:
        logger.warning(
            "MALWAREBAZAAR_API_KEY is not set: skipping MalwareBazaar lookups (YARA still runs)."
        )

    from app.core.observability.telemetry import setup_telemetry

    setup_telemetry()

    # Provide a DB session factory for workers that need to persist upload state.
    _is_sqlite = settings.database_url.startswith("sqlite")
    engine = create_async_engine(
        settings.database_url,
        echo=False,
        **({} if _is_sqlite else {"pool_size": 5, "max_overflow": 2}),
    )
    ctx["db_engine"] = engine
    ctx["db_sessionmaker"] = async_sessionmaker(engine, expire_on_commit=False)

    from app.core.database.redis import redis_client
    from app.core.observability.worker_metrics import start_metrics_publisher

    ctx["metrics_task"] = start_metrics_publisher(redis_client)

    # Last, so the container only turns healthy once startup has finished.
    ctx["heartbeat_task"] = start_heartbeat()

    print("Worker startup complete", flush=True)


async def shutdown(ctx: dict[str, Any]) -> None:
    from app.core.events.sse import stop_sse_pubsub
    from app.core.observability.telemetry import shutdown_telemetry

    heartbeat_task = ctx.get("heartbeat_task")
    if heartbeat_task is not None:
        await stop_heartbeat(heartbeat_task)

    metrics_task = ctx.get("metrics_task")
    if metrics_task is not None:
        metrics_task.cancel()

    await stop_sse_pubsub()
    await close_arq_pool()

    scanner = ctx.get("scanner")
    if scanner is not None:
        await scanner.close()

    engine = ctx.get("db_engine")
    if engine is not None:
        await engine.dispose()

    shutdown_telemetry()


# Cleanup lists whole buckets, so it needs more than an upload's timeout. ARQ also uses the
# longest timeout of a worker to decide when a killed worker's jobs may be picked up again,
# which is why this is not higher.
CLEANUP_TIMEOUT_SECONDS = 30 * 60


class WorkerSettings:
    """Main worker: handles all non-upload background tasks + fallback upload queue."""

    redis_settings = build_redis_settings()
    functions = [
        index_material,
        index_materials_batch,
        index_directory,
        index_directories_batch,
        delete_indexed_item,
        delete_storage_objects,
        release_storage_reservations,
        release_upload_quota,
        process_upload,
        process_upload_post_scan,
        recalculate_thumbnail,
        reset_14d_views,
        dispatch_outbox,
    ]
    cron_jobs = [
        cron(cleanup_uploads, hour=3, minute=0, timeout=CLEANUP_TIMEOUT_SECONDS),
        cron(reap_stuck_uploads, minute=set(range(2, 60, 5))),
        cron(gdpr_cleanup, hour=4, minute=0),
        cron(purge_expired_history, hour=4, minute=30),
        cron(year_rollover, month={9}, day=1, hour=2, minute=0),
        cron(reconcile_multipart_uploads, hour={2, 14}, minute=0),
        cron(reset_daily_views, hour=0, minute=0),
        cron(reset_14d_views, day={1, 15}, hour=1, minute=0),
        cron(dispatch_outbox, minute=set(range(60))),
        cron(reconcile_search_documents, hour=5, minute=30),
    ]
    job_timeout = UPLOAD_JOB_TIMEOUT_SECONDS
    health_check_interval = 30
    on_startup = startup
    on_shutdown = shutdown


class UploadFastWorkerSettings:
    """Dedicated worker for small uploads (< 5 MiB). Deploy separately for priority isolation."""

    redis_settings = build_redis_settings()
    queue_name = UPLOAD_FAST_QUEUE
    max_jobs = settings.worker_fast_max_jobs
    job_timeout = UPLOAD_JOB_TIMEOUT_SECONDS
    health_check_interval = 30
    functions = [process_upload, process_upload_post_scan, recalculate_thumbnail]
    on_startup = startup
    on_shutdown = shutdown


class UploadSlowWorkerSettings:
    """Dedicated worker for large uploads (≥ 5 MiB). Deploy separately to avoid starving fast queue."""

    redis_settings = build_redis_settings()
    queue_name = UPLOAD_SLOW_QUEUE
    max_jobs = settings.worker_slow_max_jobs
    job_timeout = UPLOAD_JOB_TIMEOUT_SECONDS
    health_check_interval = 30
    functions = [process_upload, process_upload_post_scan, recalculate_thumbnail]
    on_startup = startup
    on_shutdown = shutdown

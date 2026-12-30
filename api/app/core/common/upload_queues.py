"""ARQ queues dedicated to upload processing, and the rule that picks one."""

UPLOAD_FAST_QUEUE = "upload-fast"
UPLOAD_SLOW_QUEUE = "upload-slow"

FAST_QUEUE_THRESHOLD = 5 * 1024 * 1024  # 5 MiB


def processing_queue_name(mime_type: str, file_size: int) -> str:
    """Choose the ARQ queue that processes an upload and renders its thumbnail."""
    if mime_type.startswith("video/"):
        return UPLOAD_SLOW_QUEUE
    if mime_type.startswith(("text/", "image/")):
        return UPLOAD_FAST_QUEUE
    # Size decides for everything else, so a short PDF never waits behind a large one.
    return UPLOAD_FAST_QUEUE if file_size < FAST_QUEUE_THRESHOLD else UPLOAD_SLOW_QUEUE

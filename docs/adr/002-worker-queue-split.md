# ADR 002 — Split upload queues: fast and slow workers

## Status

Accepted

## Context

Upload processing spans a wide range of workloads:
- A 20 KB PNG image: a few milliseconds of YARA scan + EXIF strip.
- A 500 MB lecture video: minutes of FFmpeg transcoding, YARA scan over a large buffer.

With a single shared queue, a batch of video transcodes would saturate all worker slots. An instructor submitting a corrected PDF minutes before a lecture would wait behind the video queue. The two workloads have fundamentally different resource profiles (CPU-bound transcoding vs. I/O-bound small file processing).

## Decision

Three worker tiers:

| Worker | Queue | MIME types / size | Concurrency | Memory |
|---|---|---|---|---|
| `worker-fast` | `upload-fast` | `text/*`, `image/*`, any other non-video type under 5 MiB | 4 jobs per replica | 2 GB / replica |
| `worker-slow` | `upload-slow` | video, any other non-text, non-image type ≥ 5 MiB | 2 jobs per replica | 2 GB / replica |
| `worker` | default | indexing, cleanup, scheduled jobs, and the steps that follow a clean scan (thumbnail, auto-merge) | 10 jobs (ARQ default) | 1 GB |

Queue routing runs at job enqueue time in `services/upload/processing_queue.py`. Video always goes to `upload-slow`, even at 3 MiB. Documents such as PDFs are routed by size, so a short PDF does not wait behind a large one.

Replicas are configurable via `WORKER_FAST_REPLICAS` and `WORKER_SLOW_REPLICAS` env vars (1 each by default, 2 or more advised in production), allowing the slow queue to scale horizontally during high-load events without touching the fast path.

## Consequences

- **Priority isolation**: a video transcode backlog cannot starve image or text uploads.
- **Resource limits**: `worker-fast` and `worker-slow` have the same memory limit, but `worker-slow` runs half as many jobs, so each large file has more room.
- **Operational complexity**: three worker processes to monitor instead of one. The main `worker` does not read the two upload queues: if a dedicated worker is down, its uploads wait until it is back.
- **Misclassification risk**: MIME detection is based on magic bytes, not file extension. A deliberately mislabelled file will be reclassified at the download stage and may land on the wrong queue for a single job before the correct routing applies on retry.

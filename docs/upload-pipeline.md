# Upload Pipeline

Every file upload goes through two phases: an **admission and transfer gateway**
in the API followed by hostile-file scanning and processing in an ARQ worker.

---

## Overview

```
Client                       API                          ARQ Worker
  │                           │                               │
  ├─ validate (size/type) ───►│                               │
  ├─ transfer to S3 ─────────►│ quarantine/{user}/{id}/file   │
  ├─ complete upload ────────►│                               │
  │                           ├── enqueue ───────────────────►│
  │◄── upload_id, status ─────┤                               │
  │                           │                               ├─ download & hash    
  │                           │                               ├─ YARA scan
  │                           │                               ├─ strip metadata
  │                           │                               ├─ publish to CAS
  │                           │                               ├─ generate thumbnail
  │◄── SSE: uploads channel ──┤◄── SSE event ─────────────────┤
```

---

## Phase 1 — Prescan gateway (API)

### 1. Initiation

Every entry point validates:
- File size against per-type and global limits
- Anki decks (`.apkg`) are accepted as opaque ZIPs (`application/vnd.anki`): the decompression-bomb and polyglot checks run, but the contents are never unpacked, stripped or previewed; users download them to import into Anki
- MIME type and extension against the allowlist (including `ALLOWED_EXTENSIONS` and `ALLOWED_MIME_TYPES` when set)
- [Storage capacity](#storage-capacity)
- Pending upload cap (prevents queue flooding)

A database `Upload` row is created with `status=pending` and a `quarantine_key` pointing to `quarantine/{user_id}/{upload_id}/{filename}` in S3.

#### Storage capacity

`MAX_STORAGE_GB` limits the sum of two numbers:

- **Stored bytes**, summed from PostgreSQL at most every 5 seconds per process. Each object key counts
  once, however many material versions, uploads or QCM drafts share it. Deleted
  versions count until cleanup removes their object. Thumbnails are not counted.
- **Reservations**, held in Redis for uploads that are not stored yet. They are
  released when the upload succeeds or fails, and expire on their own if neither
  happens. Text edits wait in `uploads/` and stay reserved until that object is
  deleted.

An upload over the limit is rejected with the `STORAGE_FULL` error code. The limit
is soft: uploads that finish within the same 5 seconds can be missed, so it can be
slightly exceeded. The next sum counts them. Space freed by a deletion is also seen
after 5 seconds at most.

### 2. Transfer

The client chooses a transfer strategy based on `GET /api/upload/config`:

| Size | Strategy |
|---|---|
| Below `DIRECT_UPLOAD_THRESHOLD_MB` (10 MiB by default) | `POST /api/upload` through the API |
| At or above that threshold | Presigned multipart straight to S3 (8 MiB parts, 4 in parallel) |
| Multipart disabled, or the browser cannot reach the bucket | Resumable [tus](https://tus.io/) through the API (8 MiB chunks) |

Four files transfer at once. A file releases its slot as soon as its bytes are
stored, so server-side scanning never delays the next transfer.

Transfers survive interruptions:

- Direct uploads retry transient failures with the same `X-Upload-ID`. The server
  returns the original upload rather than creating a second one.
- Multipart sessions last 24 hours. `POST /api/upload/presigned-multipart/{id}/resume`
  returns the ETags of stored parts and fresh URLs for the missing ones, so a retry,
  pause, or page reload re-sends only what is missing.
  Resume and completion answer `409` once the upload is cancelled, failed, malicious,
  or applied; the client then starts a new session.
- tus sessions last 24 hours and retry busy-server (`429`) responses.
- Direct uploads and the start of a multipart session wait out the per-minute upload
  limit (`429`) for up to 80 seconds before they fail. The daily limit is also a `429`,
  with `error_code` set to `ERR_DAILY_LIMIT`; the client does not retry it.

The client reports a processing timeout after 15 minutes without progress, counted from
the moment a worker starts the file. Time spent waiting in the queue does not count.

The queue is kept per browser tab and per account. Files discarded from the draft are
cancelled on the server, which frees their pending-upload slot. Cancelling answers `409`
when an open contribution needs the file, unless the same user has another upload of the
same content. After a reload, files already stored continue
processing without any action. Files still transferring need their `File` back:
re-attach the file or drop the same folder again.

**Multipart endpoints:**
- `POST /api/upload/presigned-multipart/init` : start session, returns part URLs
- `POST /api/upload/presigned-multipart/{id}/resume` : stored ETags and fresh URLs
- `POST /api/upload/presigned-multipart/complete` : finish and enqueue
- `DELETE /api/upload/presigned-multipart/{id}` : abort

**Tus endpoints:**
- `POST /api/upload/tus` : start session, begins S3 multipart
- `HEAD /api/upload/tus/{id}` : query offset (resumption)
- `PATCH /api/upload/tus/{id}` : append chunk
- `DELETE /api/upload/tus/{id}` : abort

### 3. Completion and queue admission

The API verifies the completed object's size and authoritative MIME type, records
the upload, and enqueues processing. CAS reuse happens only after the current
scan policy has been applied; an old clean result is not a bypass around the
worker's security gate.

### 4. Queue routing

| Condition | Queue |
|---|---|
| MIME is `video/*` | `upload-slow` |
| MIME is `text/*` or `image/*` | `upload-fast` |
| Any other type, size < 5 MiB | `upload-fast` |
| Any other type, size ≥ 5 MiB | `upload-slow` |

The fast and slow queues run on separate worker replicas with different resource limits, preventing a large video from blocking a quick image upload.

The same rule routes the post-scan job of Phase 2, so thumbnails are rendered by the
upload workers and not by the main worker.

### 5. Folder uploads

The browser traverses folders, preserves each file's relative directory path,
and sends every readable file through the normal per-file transfer strategy.
This avoids constructing one large in-memory archive and gives every file its
own resumable upload ID, progress, retry, and terminal status. An unreadable, unsupported, oversized, or
malicious entry is reported on that entry and does not cancel clean siblings.
Once all entries reach a terminal state, clean files can be added to the draft
even while failed entries remain visible.

When more than one file is added at once, from a folder or a multi-file
selection, the browser requests one bounded admission with
`POST /api/upload/groups`. Each admitted file sends that group ID together with
its stable upload ID. The server counts distinct IDs up to the role's advertised
limit, so a large batch does not consume the ordinary upload rate limit. One file may start
five sessions this way (retries, or a change of transport); further ones count against the
ordinary limit. After a browser reload, persisted queue
rows no longer hold their `File` objects; dropping the same folder again matches
interrupted rows by destination, relative path, size and modification time, restores those
references, and resumes them in bulk. Folder structure and destination are stored
with each queue row, so they survive the reload.

`POST /api/upload/batch-zip` remains available for older API clients; the web
client does not use it. Its current
limits are advertised by `GET /api/upload/config`; clients should reuse one
`X-Upload-ID` when retrying a batch. Entry IDs are derived from that batch ID,
the tenant, relative path, and content hash, so a lost response can be retried
without duplicating committed uploads.

---

## Phase 2 : Background processing (ARQ worker)

### Stage 1 : Download and verify

The worker downloads the file from `quarantine/` to a local temp file and computes its SHA-256.

Real MIME type is detected from magic bytes (not trusted from the client).

### Stage 2 : Scan and strip (parallel)

Two operations run concurrently:

**YARA scan** : the file is matched against compiled rules in `YARA_RULES_DIR`. A match raises `ERR_MALWARE_DETECTED` and aborts the upload immediately. Setting `MALWARE_SCAN_ENABLED=false` skips both this scan and the MalwareBazaar lookup; metadata stripping still runs.

**Metadata strip** : image, PDF and Office files wait for a slot limited by `MAX_CONCURRENT_IMAGE_OPS`, for up to 5 minutes. The sanitizer then has 60 seconds to finish. Large batches therefore queue instead of failing. It removes identifying metadata:
- PDFs: document information, XMP metadata, embedded files, scripts and automatic actions
  (pikepdf). Fonts and comments are kept. A PDF of more than 500 pages is rejected.
- Office (DOCX, XLSX, PPTX, OpenDocument) and EPUB: author and document properties. A file
  with VBA macros, ActiveX controls, OLE objects or DDE fields is rejected. A workbook or
  document embedded as DOCX, XLSX or PPTX, such as the data of a native chart, is kept and
  goes through the same checks. The old `.doc`, `.xls` and `.ppt` formats are not accepted:
  their properties cannot be removed reliably. Files published earlier stay readable.
- Images: EXIF data stripped (piexif, Pillow)
- DjVu: annotations, which hold the author, XMP metadata and links (`djvused`). The text and
  the bookmarks are kept.
- Audio: tags. A JPEG cover is kept in MP3 and M4A files, without its own metadata.
- Video: metadata and data tracks, such as GPS positions. Every audio and subtitle track is
  kept. If FFmpeg cannot rewrite the file, it is published unchanged.

A sanitized file may be as large as `SANDBOX_FILE_SIZE_LIMIT_MB`, or twice the size of the
uploaded file when that is more.

SVG files are checked, not rewritten. Only static SVG elements and the metadata that common
drawing tools add are accepted. Scripts, animations, HTML, external links and stylesheet
instructions are refused. As a second barrier, an SVG is always sent to the browser as an
attachment. Previews still work, because `<img>` ignores that header.

**MalwareBazaar** runs before publication when `MALWAREBAZAAR_API_KEY` is set (the
service rejects anonymous requests, so without a key the lookup is skipped and
workers log a warning at startup). A clean verdict is cached by hash
for 7 days. With `MALWAREBAZAAR_FAIL_CLOSED=true` a lookup error
rejects publication, after three attempts for short-lived failures: the file fails
with an explicit retry-later error rather than being labeled as malware. In
fail-open mode (the default, `MALWAREBAZAAR_FAIL_CLOSED=false`) an unavailable
service is skipped and no verdict is cached.

### Stage 3 : Content-Addressed Storage (CAS)

The file is moved from `quarantine/` to `cas/{hmac(sha256)}`.

The CAS key is HMAC-SHA256 over the content hash using a dedicated key derived
from `SECRET_KEY` with HKDF (`CAS_HKDF_SALT` and `CAS_HKDF_INFO`), not the raw
hash. This prevents users from probing for known content by hash alone and
separates CAS signing from other uses of the application secret.

A duplicate writes the same bytes to the same key, so it uses no extra storage.

PostgreSQL alone decides whether an object is still needed. An object is kept while
one of these rows names it:

- a material version, until cleanup removes it at the end of the revert period;
- an upload that owns its object (`cas_ref_count = 1`) or changed in the last 48 hours;
- a QCM draft claim;
- a file claim of an open contribution.

Every night, cleanup deletes the objects that no row names and that were written more
than 48 hours ago.

The `Upload` row is updated to `status=clean, processing_status=pending`. Once that
update is committed, the storage reservation and the pending-upload slot are released.
From then on a rerun, a late failure or a timeout can no longer turn the upload back
to `processing` or `failed`.

Scanning and sanitization always run in the same worker attempt: their result
exists only in that attempt's temporary file. A rerun after a worker restart
repeats both. A rerun after publication does nothing.

### Stage 4 : Post-scan processing

A follow-up `process_upload_post_scan` job runs:

It downloads the sanitized CAS object, so nothing is scanned or stripped twice.

**Thumbnail generation** (soft failure). Every thumbnail is a WebP that fits in a
`THUMBNAIL_SIZE_PX` square (default 640 px) at `THUMBNAIL_QUALITY` (default 85).
The renderer is chosen from the detected MIME type
(`api/app/core/media/thumbnails.py`):

| File type | Thumbnail |
|---|---|
| PNG, JPEG, WebP, GIF | Resized image. Animated GIF/WebP use their first frame. |
| SVG | Rendered by `rsvg-convert`, flattened onto white. |
| DjVu | Page 1, rendered by `ddjvu`. |
| PDF | Page 1, or page 2 when page 1 is blank (cover sheets), rendered by `pdftoppm`. |
| Word, Excel, PowerPoint, OpenDocument | Converted to PDF by LibreOffice, then page 1. If that fails, the largest image embedded in the file. |
| EPUB | The cover image the book declares. No cover: no thumbnail. |
| Video | A frame 2 s in, or the first frame for shorter clips. |
| Audio | The embedded cover art. No cover: no thumbnail. |
| Text, code, Markdown, notebooks, QCM, Anki decks (`.apkg`), archives | None. The interface shows a generic card with the language or format. |

The thumbnail is stored at `thumbnails/{cas_id}/{upload_id}.webp`, so each upload
owns its own object. `thumbnail_status` records the outcome: `ok`, `skipped` (the
file type or the file has nothing to show), or `failed`. A render error (a corrupt
file, a crashed converter) is not retried: the same bytes would fail again. Other
errors, such as a timeout, get one more attempt.

On completion, `processing_status=complete`, whatever the thumbnail outcome.
`processing_status=degraded` means the job could not finish: the sanitized object
could not be downloaded, or the job failed 3 times. A degraded file is served without a
thumbnail.

Both states are final: a contribution waiting for this file can then merge automatically. If that merge fails, only the merge is retried. The file keeps its
state and its thumbnail.

A moderator can approve a contribution before this job has finished. The upload is then
`applied`: the job still publishes its result and adds the thumbnail to the published
version. The upload stays `applied`. The [lost jobs](#lost-jobs)
check covers it too.

**Regenerating thumbnails.** Moderators can regenerate one material's thumbnail
from its menu. To regenerate in bulk, for example after a renderer change, run from
`api/`:

```bash
uv run python -m app.cli recalculate-thumbnails            # missing or failed thumbnails
uv run python -m app.cli recalculate-thumbnails --force    # every file
```

Each regeneration publishes a new object key, then removes the old object when
nothing references it.

**Serving.** Directory listings, the home page, profiles and saved items include
`thumbnail_url` and `thumbnail_type` in each material's `current_version_info`,
so cards need no extra request. Without a generated thumbnail, images, videos and
PDFs fall back to the original file (`thumbnail_type: "fallback"`), which the
browser renders itself. Other types get `thumbnail_type: "none"`.
`GET /api/materials/{id}/thumbnail` returns the same information for one material.

---

## Error handling summary

| Stage | Failure mode | Outcome |
|---|---|---|
| YARA match | Hard | Upload rejected, no retry |
| Office macro detected | Hard | Upload rejected |
| Unexpected worker error (storage outage, …) | Transient | Retried up to 3 attempts with no client-visible failure, then `failed` and dead-lettered |
| Job timeout, or worker killed too many times | Hard | Marked `failed` by a periodic check, see below |
| Parser killed by a memory or CPU limit | Transient | Same as an unexpected worker error; the file is never labeled as malware |
| Worker restart during processing | Transient | Job reruns from the start |
| Thumbnail failure | Soft | No thumbnail, upload completes |
| Post-scan or automatic merge error | Transient | Retried up to 3 attempts, then dead-lettered |
| MalwareBazaar unreachable | Configurable | Three bounded attempts, then retry-later in fail-closed mode; skipped in fail-open mode |

### Lost jobs

ARQ drops a job that exceeds its timeout, without giving it a chance to report. Every
5 minutes the main worker looks for uploads that have made no progress for the length of
three full attempts (about 33 minutes with the default `UPLOAD_PIPELINE_MAX_SECONDS`)
**and** that have no job left in any queue. A long queue therefore never causes a failure.

- Still `processing`: the upload becomes `failed`, the client is told, and its storage
  reservation and pending-upload slot are released.
- `clean` or `applied` but post-processing never finished: `processing_status` becomes `degraded`, so
  automatic merges are no longer blocked.

### Dead letters

Jobs that used all their attempts appear in the admin dead-letter list, where they can be
retried or dismissed. The original file of a failed upload stays in `quarantine/` for
7 days for that purpose. After that, or once the entry is dismissed, the nightly cleanup
deletes it, and a retry is refused because the file is gone.

---

## Monitoring

- Upload status: `GET /api/upload/{id}/status`
- Live progress updates: the `uploads` channel of `GET /api/events/sse`, one stream per browser. `GET /api/upload/status/{file_key}` remains the source of truth: clients reconcile against it at start, after any stream gap, and on a slow timer.
- ARQ queue depth: `ZCARD` on the Redis keys `upload-fast`, `upload-slow` and `arq:queue` (main worker). Running jobs are included.

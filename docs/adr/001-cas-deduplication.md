# ADR 001 — Content-Addressed Storage for file deduplication

## Status

Accepted

## Context

Course materials are frequently re-uploaded: a PDF distributed to multiple cohorts, a corrected version with a typo fix, or the same reference document added to several directories. Without deduplication, each upload would consume separate storage, increasing cost and quota exhaustion for large files.

A naïve deduplication by filename or path is unreliable. Two identically-named files may have different content; two differently-named files may be identical.

## Decision

Files are stored under a **content-addressed key** derived from their SHA-256
hash: `cas/{HMAC-SHA256(sha256, HKDF(SECRET_KEY, CAS_HKDF_*))}`.

The HMAC wrapper over the raw hash serves a specific purpose: it prevents an
attacker from probing whether known content exists without possessing it. HKDF
provides a domain-separated CAS key instead of reusing `SECRET_KEY` directly.

A duplicate upload writes the same bytes to the same key, so it consumes no additional storage.

Nothing counts references. An object is live while a database row owns it: a `MaterialVersion`, an `Upload` with `cas_ref_count = 1` or changed in the last 48 hours, a `CasStagingClaim`, or a `PRFileClaim`. Ownership moves from one row to another inside one transaction. `Upload.cas_ref_count` is a flag, 1 or 0, despite its name.

Expired claims and expired soft-deleted versions own their object until the nightly cleanup deletes the row. The cleanup then deletes from S3 the objects that no row owns and that were written more than 48 hours ago. It treats `thumbnails/` the same way. `core/storage/liveness.py` holds the only ownership rule, shared by the cleanup, the admin report and the manual purge.

Writes, copies and deletions under `cas/` are plain S3 operations. A failed write affects only its own upload: a retry writes the same bytes to the same key. A PostgreSQL advisory lock per key stops cleanup from deleting an object while an upload adopts it. The upload takes the lock, writes the object and commits its row in one transaction. If that connection drops, the lock and the commit are lost together, and the job starts again.

## Consequences

- **Storage costs are bounded by unique content**, not upload frequency.
- **Deduplication saves storage, not scanning.** Every upload is scanned with the current YARA rules, even when its content is already stored. Rule updates do not re-scan existing materials.
- **Cross-user deduplication** happens transparently — two users uploading the same file share one physical object. This is intentional on a shared academic platform.
- **Capacity accounting** (`MAX_STORAGE_GB`) counts each object once. It is a PostgreSQL sum over distinct object keys, plus Redis reservations for uploads in progress. An earlier version kept an exact byte counter in Redis, with a durable journal and a global lock around every CAS mutation. One failed write then blocked all uploads for about 31 minutes, which was a poor trade for a soft limit.
- **No reference count to repair.** An earlier version also counted references in Redis. The count leaked when a worker died between the increment and the publication, and the object was then kept forever. The jobs `add_cas_references` and `release_cas_references` no longer exist. If an outbox row from an older version still names one, ARQ logs `function not found` once and nothing else happens. Old `upload:cas:*` and `cas:operation:*` Redis keys are ignored.
- **Objects without an owner are not counted.** Bytes left by an upload that failed after its CAS write stay invisible to the limit until cleanup removes them, at least 48 hours later. Thumbnails, avatars and staging files are not counted either. The admin system page therefore shows two figures: the bytes counted in the quota, and the real size of the bucket (`get_bucket_bytes`, refreshed every ten minutes).

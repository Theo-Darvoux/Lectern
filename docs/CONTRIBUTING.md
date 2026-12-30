# Contributing to the code

This guide says where code goes and what a change must respect. To contribute
course materials, see [pull-requests.md](pull-requests.md) instead.

## Find the right file

Read the contract or the entry point first. Open an implementation only when you
change it.

### Object storage: `api/app/core/storage/`

| You want to | Open |
|---|---|
| Call storage from a router, service or worker | `facade.py` |
| Know what a storage backend must provide | `contracts/object_storage.py` |
| Know how a file URL reaches the browser | `contracts/delivery.py`, then `delivery.py` |
| Add a backend or change its quirks | `backends/vendors.py` |
| Change how S3 is called | `backends/s3.py` |
| Change the global storage limit | `capacity.py` |
| Decide whether an object may be deleted | `liveness.py` |
| Change how a multipart upload is completed | `multipart_completion.py` |

Application code outside this folder imports `facade`, `capacity`, `liveness` or
`multipart_completion`. Only tests of a backend import `backends`.

### Background jobs: `api/app/workers/`

Each file directly in `workers/` is one job or one family of jobs, named after it.
`settings.py` registers every job and its schedule.

| You want to | Open |
|---|---|
| Change how an uploaded file is scanned and published | `upload/pipeline.py`, then the step in `upload/stages/` |
| Change what happens after publication (thumbnail) | `process_upload_post_scan.py` |
| Change the automatic merge of a contribution | `upload/auto_merge.py` |
| Read or write an upload row from a worker | `upload/repository.py` |
| Retry a job | `retry.py` |
| Confirm an outbox job once it has finished | `outbox_completion.py` |

## Rules

### Structure

- Fix the cause, in the smallest place that owns it.
- Add an abstract contract only when it has at least two implementations, or when it
  hides an external system. Put it in a `contracts/` folder, away from the
  implementations. A contract contains signatures and types, and no logic.
- Do not add a layer that only forwards calls. `storage/facade.py` is the one
  exception: it hides which backend is configured.
- Write shared logic once. Before you add a helper, search for an existing one.
- Production code has no branch, export or fallback that exists only for tests.
- Delete code that nothing calls. A test is not a caller.

### Comments

- Explain why, or state a behaviour that the code does not show: an ordering, a race,
  a limit of an external system.
- Do not describe the next line, number the steps of a function, or tell the history
  of a change. Git has the history.

### Background jobs

- ARQ ends a job on any ordinary exception. A job that needs another attempt calls
  `retry_unless_exhausted`, then handles its final failure.
- A job may run twice. Running it again must be harmless.
- A job name and its arguments are stored in Redis and PostgreSQL. A deployment can
  deliver a job that the previous version wrote, so keep accepting its name and
  arguments for one release.
- Write the outbox row in the transaction that makes the job necessary.

### Storage

- Objects under `cas/` are shared. Only the orphan cleanup deletes them, after
  `storage_key_is_live`.
- Take the lifecycle lock of a key before you write the object, in the transaction that
  commits the row that owns it. A lock on another connection can be lost unnoticed.
- Commit the row that owns an object before you release its storage reservation.

See [ADR 001](adr/001-cas-deduplication.md) for the reasons.

## Before you submit

Run these commands from `api/`:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy app/
uv run pytest -m "not integration"
```

Run these from `web/` when you change the frontend:

```bash
pnpm lint
pnpm tsc --noEmit
pnpm test
pnpm i18n:check
```

A new column needs an Alembic migration. A change of behaviour, setting or command
updates the matching document in `docs/` in the same change.

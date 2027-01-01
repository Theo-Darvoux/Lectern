# Contributing to the code

This guide says where code goes and what a change must respect. To contribute
course materials, see [pull-requests.md](pull-requests.md) instead.

## Find the right file

Shared code keeps what callers need apart from how it works:

- `contracts/` holds the abstract classes and protocols: signatures and types.
- `__init__.py` (or `facade.py`) of a package lists what the rest of the code may use.
- The other files are implementations.

Read the contract or the entry point first. Open an implementation only when you
change it.

### Contracts

| Contract | Hides | Implementations |
|---|---|---|
| `core/storage/contracts/object_storage.py` | the object store | `core/storage/backends/` |
| `core/storage/contracts/delivery.py` | how a file URL reaches the browser | `core/storage/delivery.py` |
| `core/search/contracts/search_index.py` | MeiliSearch | `core/search/meilisearch.py` |
| `core/security/contracts/malware_scanner.py` | YARA and MalwareBazaar | `core/security/scanner.py` |
| `core/security/file_security/contracts/sanitizer.py` | metadata removal for one format | `core/security/file_security/formats/` |
| `services/pr/contracts/operation.py` | one operation of a contribution | `services/pr/operations/` |
| `services/health/contracts/health_check.py` | the check of one service | `services/health/checks/` |

Paths are relative to `api/app/`. To add an implementation, write the class in the
folder of the last column, then register it: `_SANITIZERS` in `file_security/strip.py`,
`FORWARD_OPERATIONS` and `REVERSE_OPERATIONS` in `services/pr/operations/__init__.py`,
the list in `services/health/report.py`.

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

### Services: `api/app/services/`

Routers handle HTTP and call a service. Services, workers and `core/` never import a
router. Import a package from its `__init__.py`, not from its submodules.

| You want to change | Open |
|---|---|
| Sign-in, passwords, sessions, admin rights | the file named after it in `auth/` |
| Backup or restore | `backup/create.py`, `backup/restore.py` |
| Directory listing, paths, previews, ZIP download | `directory/` |
| How a contribution is applied or reverted | `pr/apply.py`, `pr/revert.py` |
| What one operation of a contribution does | `pr/operations/` |
| Pending-upload limit, upload row, processing queue, cancellation | `upload/` |
| Saving text edited in the browser | `material_text.py` |
| Export or deletion of an account | `account_data.py` |
| Orphaned objects in storage | `storage_reconciliation.py` |

The four upload transports (`routers/tus.py`, and `direct.py`, `presigned.py`,
`batch_zip.py` in `routers/upload/`) have no common contract: they keep different state
and reserve capacity in a different order.

### File security: `api/app/core/security/`

| You want to change | Open |
|---|---|
| How a hostile file is parsed outside the worker process | `isolated_parser.py` (caller), `parser_child.py` (child) |
| The sandbox around a subprocess | `sandbox.py` |
| Which failures reject a file | `file_security/strip.py` |
| The rules of one format | `file_security/formats/` |
| ZIP extraction limits | `zip_extraction.py` |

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
  implementations. A contract contains signatures and types, and no logic. Use an ABC
  for classes that a registry lists, a `Protocol` for an external system.
- Split a file that has several responsibilities into a package. Its `__init__.py`
  re-exports the names used outside, and nothing else.
- Do not add a layer that only forwards calls. The exceptions are `storage/facade.py`,
  which hides the configured backend, and the `__init__.py` of a package.
- Write shared logic once. Before you add a helper, search for an existing one.
- Production code has no branch, export or fallback that exists only for tests.
- Delete code that nothing calls. A test is not a caller.

### Comments

Names and structure come first: if a comment explains what a file is for or how to use
it, move the code or write a contract instead.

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

## Memory: one heavy suite at a time

systemd-oomd killed 21 processes in a Vibe session scope after five agents and
parallel checks ran at once; the application slice peaked around 13.5 GiB on a
14 GiB machine with 4 GiB of swap. This is a correlation, not an exact
attribution, and the mitigations below have not been validated against that
original load.

- Run only one heavy suite (Vitest, pytest, a build) at a time. Do not launch
  several test-running agents in parallel on the same machine.
- `web/vitest.config.ts` sets `maxWorkers: 2`. The bound applies per Vitest
  process: two Vitest runs side by side still spawn up to four workers, so the
  rule above still applies. Vitest 4 has no `minWorkers` option; workers spawn
  on demand and the minimum is already 1.
- Measure before and after a run: `ps -eo pid,rss,comm --sort=-rss | head -15`
  lists the heaviest processes by RSS; `systemd-cgls` locates the session scope
  and `cat /sys/fs/cgroup/<scope-path>/memory.peak` reads that cgroup's peak
  memory.
- To contain a runaway suite, run it inside a cgroup scope with a memory
  ceiling, for example `systemd-run --user --scope -p MemoryMax=6G pnpm test`.
  This containment, like the worker cap, has not been validated on the original
  load.
- Never disable systemd-oomd: it is what kept the machine responsive.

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

The hosted MCP adapter lives in `api/app/mcp/`; there is no separate service or
build. When you change it, update `api/tests/test_mcp.py` and
[mcp-technical.md](mcp-technical.md) in the same change, then run these targeted
checks from `api/` in addition to the full checks above:

```bash
uv run ruff check app/mcp tests/test_mcp.py
uv run mypy app/mcp
uv run pytest tests/test_mcp.py
```

A new column needs an Alembic migration. A change of behaviour, setting or command
updates the matching document in `docs/` in the same change.

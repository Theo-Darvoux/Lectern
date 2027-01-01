# Installation & Deployment

This page covers getting the platform running — locally for development, and in
production. For *what each setting does*, see the
[Configuration guide](configuration.md) and the
[Environment Variables Reference](environment-variables.md).

## Prerequisites

- Docker + Docker Compose (for the full stack)
- Python 3.12 + [uv](https://github.com/astral-sh/uv) (API only)
- Node.js 20+ + pnpm (frontend only)

---

## Compose file structure

The project uses a base **`compose.yaml`** (optimized for development) and overlays production configurations with **`compose.prod.yaml`** using the Docker Compose `-f` flags.

Two mechanisms handle environment differences:

- **Profiles** — optional service groups started by setting `COMPOSE_PROFILES`
  in `.env`. The `seaweedfs-dev` profile (default in `.env.example`) starts the
  local SeaweedFS single-node storage. The `seaweedfs-prod` profile starts the
  production cluster. The `selfhost-worker` profile adds the self-hosted
  HMAC-signed delivery worker. The `eurooffice` profile (default in
  `.env.example`) runs the EuroOffice document server that previews Office
  files; it needs about 2 GB of RAM. Without it, Office files show an error
  with a download button.
- **Production Overrides** — production specific server commands (Gunicorn), 
  build targets (runner stage), resource limits, and production Nginx config templates 
  are configured in `compose.prod.yaml`. Production deployments merge both files.

---

## Option A : Full stack development environment with docker compose

```bash
# 1. Copy the env file (single file at project root), then generate the S3
#    storage credentials: Compose refuses to start while S3_ACCESS_KEY /
#    S3_SECRET_KEY are unset or empty (no weak default is shipped). Run the
#    command twice and paste each result into .env as S3_ACCESS_KEY and
#    S3_SECRET_KEY.
cp .env.example .env
openssl rand -hex 32

# 2. Start all services — COMPOSE_PROFILES=postgres,seaweedfs-dev,eurooffice is the default
docker compose up
```

What the default dev configuration provides:
- **SeaweedFS** (`seaweedfs-dev` profile): local S3-compatible storage, bucket
  auto-created by the one-shot `seaweedfs-setup` container. Its S3 identities are
  rendered by Compose from `S3_ACCESS_KEY`/`S3_SECRET_KEY` (top-level `configs`
  in `compose.yaml`) — no credential file is stored in the repository.
- **uvicorn `--reload`** for the API, **`next dev --turbopack`** for the frontend.
- Source bind-mount on `./web` so the Next.js dev server reads live source.
- **Hot-reload via file-sync** (Docker Compose v2.22+): `docker compose up --watch`
  syncs changes in `./api/app` and `./web/src` directly into the running
  containers without restarting them.
- Dev Nginx config (`infra/nginx/nginx.dev.conf.template`) with inline CORS
  and EuroOffice routing.

Services available after `docker compose up`:

| Service | Exposed port | Purpose |
|---|---|---|
| nginx | 80 | Reverse proxy — main entry point |
| api | 8000 (this machine only) | FastAPI backend (direct access, bypasses nginx) |
| web | 3000 | Next.js dev server |
| postgres | 5432 (this machine only) | PostgreSQL 16 |
| redis | — | Cache, rate limiting, ARQ queues |
| meilisearch | — | Full-text search |
| seaweedfs | 8333 (this machine only) | Local S3 storage; the filer (8888) and master (9333) admin interfaces stay on the internal Docker network |
| eurooffice | — | EuroOffice document server (internal only, `eurooffice` profile) |
| worker | — | ARQ worker (indexing, cleanup, scheduled jobs, thumbnails) |
| worker-fast | — | ARQ worker for small uploads (text, images) |
| worker-slow | — | ARQ worker for large uploads (video, PDF, Office) |

Database migrations run automatically when the `api` container starts (see the [migrations note](#database-migrations) below), so there's nothing to apply by hand.

To create your first account, open the app in a browser — you are redirected to a **first-run setup screen** that prompts you to create the initial administrator account (email, password, and an optional display name). This only appears while no admin exists.

Without an SMTP server, no sign-in code reaches you. Set `DEV_LOGIN_CODE_ENABLED=true` in `.env` to sign in to any account with the code `AAAAAAAA`. It works in development only.

---

## Option B : Production deployment

Every push to `main` runs CI, then builds the `api`, `worker`, `web` and
`selfhost-worker` images (linux/amd64) and pushes them to GHCR under one immutable
tag: `ghcr.io/theo-darvoux/lectern/<image>:sha-<commit>`. No mutable tag (`latest`,
`alpha-*`) is ever moved onto the images, so a failed build cannot leave the
registry on two versions. The workflow summary carries the deployment manifest
(`IMAGE_TAG=sha-<commit>`); pushing an `alpha-*` tag also publishes a GitHub
Release whose notes give the same immutable tag.

On the server, check out the repository, fill in `.env` from `.env.example`, copy
the `IMAGE_TAG=sha-<commit>` line from the workflow summary (or the Release notes)
into `.env`, then:

```bash
docker compose -f compose.yaml -f compose.prod.yaml pull
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

`IMAGE_TAG` is required: the overlay refuses to render without it. The overlay
needs Docker Compose 2.24.4 or newer.

To deploy another build, set `IMAGE_TAG` to its `sha-<commit>` tag in `.env` or the
shell. To go back to an older build, follow [Roll back](#roll-back): changing
`IMAGE_TAG` alone fails once a migration has run.
Optional `postgres`, `seaweedfs-prod`, `selfhost-worker` and `eurooffice` services
are enabled through `COMPOSE_PROFILES` (or `--profile` flags on both commands).
Include `eurooffice` in production, or Office files cannot be previewed.

What production mode changes relative to the dev defaults:
- App services use the pre-built GHCR images (required `IMAGE_TAG`, an immutable `sha-<commit>` tag) instead of building locally
- API runs under **gunicorn** with 4 uvicorn workers (defined in `compose.prod.yaml`)
- Web runs the Next.js server from the standalone build (`node server.js`, 512 MB container, defined in `compose.prod.yaml`). It renders every page with the branding it reads from the API, so the image holds no instance settings and a rebrand needs no rebuild
- The production overlay forces `ENVIRONMENT=production`, activating secret validation and hiding OpenAPI docs
- Resource limits are set per service (defined in `compose.prod.yaml`)
- `worker-fast` and `worker-slow` scale horizontally via `WORKER_FAST_REPLICAS` / `WORKER_SLOW_REPLICAS`
- Nginx exposes port `9080` only, not port 80 (defined in `compose.prod.yaml`; put a reverse proxy or load balancer in front)
- Compose assigns nginx the exact addresses `10.233.254.10` (backend) and `10.233.255.10` (frontend), and trusts only those addresses plus loopback by default. Behind an additional reverse proxy, append its exact address to `TRUSTED_PROXY_HOSTS`; do not trust a whole private subnet. If you override `LECTERN_NGINX_*_IP` or the two `LECTERN_*_SUBNET` values because of an address conflict, update `TRUSTED_PROXY_HOSTS` with the new exact nginx addresses. Do not forget the upstream proxy: all visitors would otherwise share its limits
- Dynamic container addresses use `10.233.254.128/25` and `10.233.255.128/25`, keeping nginx's static `.10` addresses outside the allocation pool during parallel startup. If you override a subnet, also set `LECTERN_*_DYNAMIC_RANGE` inside that subnet and outside the nginx addresses
- The `postgres` service publishes no port; use `docker compose exec postgres psql` to reach it
- No local storage container; `STORAGE_BACKEND` points at Cloudflare R2 or a self-hosted S3 backend

After first deploy, the `api` container applies database migrations automatically on startup (see [Database migrations](#database-migrations) below). Before exposing a fresh production instance, generate a one-time operator bootstrap capability and place it in the runtime environment:

```bash
openssl rand -hex 32
# store the 64-character hexadecimal result as BOOTSTRAP_TOKEN in .env
```

Open the site in a browser, enter that same capability in the **first-run setup screen**, and create the initial administrator account. The capability is checked server-side and the database records a one-way installation marker in the same transaction as the administrator creation. After setup commits, HTTP bootstrap never reopens even if administrators are later changed, and `BOOTSTRAP_TOKEN` may be removed from the runtime environment.

If administrative authority ever needs offline recovery, stop every API/worker instance and run `python -m app.cli recover-admin-offline --confirm-offline --email you@example.com`; this restores an administrator without clearing the one-way bootstrap marker.

### Database migrations

Migrations run automatically when the `api` container starts. To run them out-of-band instead (for example, to apply them during a controlled maintenance window), set `RUN_MIGRATIONS=false` on the `api` service and apply them yourself:

```bash
docker compose -f compose.yaml -f compose.prod.yaml run --rm -e RUN_MIGRATIONS=false api \
  alembic upgrade head
```

The workers wait until the database has the schema of their image, then start. After
10 minutes without it they exit, and Docker starts them again.

If a migration fails on startup, the API prints a large banner to its logs and **refuses to start** rather than running against a broken schema — fix the migration and redeploy. With the default `restart: unless-stopped` policy the container will keep retrying (re-printing the banner) until the migration succeeds.

### Roll back

An older image does not know the migrations added after it, and its API refuses to start
(`Can't locate revision`). Move the schema back first, with the **current** image, which
contains the downgrade steps:

```bash
dc="docker compose -f compose.yaml -f compose.prod.yaml"

# 1. Back up the database.
$dc exec -T postgres sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > before-rollback.dump

# 2. Ask the older image for its schema revision.
IMAGE_TAG=sha-<older-commit> $dc run --rm --no-deps -e RUN_MIGRATIONS=false api alembic heads

# 3. Move the schema back to it, with the current image.
$dc stop api worker worker-fast worker-slow
$dc run --rm -e RUN_MIGRATIONS=false api alembic downgrade <revision>

# 4. Set IMAGE_TAG=sha-<older-commit> in .env, then start it.
$dc pull
$dc up -d
```

If step 2 prints the revision the database already has (`$dc exec api alembic current`),
skip step 3. With an external database, run `pg_dump` against it in step 1. A downgrade
recreates dropped columns empty, and data written only to newer columns is lost: the dump
is the only way to get it back.

### Search index upgrades

Releases that change indexed search fields require one full backfill after the
new API is healthy. Run the reindex command before exposing the upgraded site;
it waits for both MeiliSearch tasks and exits non-zero if either task fails:

```bash
docker compose exec api python -m app.cli reindex
```

This is required for the enhanced folder status filtering and external-link
navigation introduced by the search UX upgrade. New and edited content is kept
up to date automatically by the indexing workers afterward.

---

### Data retention

The worker deletes old data every night:

| Data | Kept for |
|---|---|
| Download records (IP address and browser), notifications | 6 months (180 days) |
| History of finished uploads (the files themselves are not affected) | 6 months (180 days) |
| Accounts marked as deleted | 30 days |

The first two durations are set in `api/app/workers/retention.py`. Keep them in line with
the privacy page.

### Backup and restore

A backup is one ZIP file with every database table and every stored file, except files
still waiting for their scan. In production it is made and restored from the command
line, with the API and the workers stopped, so that the database and the files match.

Create a backup:

```bash
dc="docker compose -f compose.yaml -f compose.prod.yaml"
$dc stop api worker worker-fast worker-slow
$dc run --rm -e RUN_MIGRATIONS=false api python -m app.cli create-backup-offline \
  --confirm-offline "/var/lib/lectern/backups/backup_$(date -u +%Y%m%d_%H%M%S).zip"
$dc up -d
```

The file stays in the `lectern_backups` volume and appears in **Staff → Backup**, where
an administrator can download it. Keep a copy on another machine. The archive is checked
with the rules of a restore before the command succeeds. The API container needs free
disk space for about twice the size of the stored files.

If the command reports that the backup expands beyond the storage capacity, add
`-e MAX_STORAGE_GB=0` to it, and to the restore.

Restore a backup. This replaces the whole database and all stored files:

```bash
$dc stop api worker worker-fast worker-slow
$dc run --rm api python -m app.cli restore-backup-offline --confirm-offline \
  /var/lib/lectern/backups/<file>.zip
$dc up -d
```

- The application must be the version that made the backup, or a newer one: an older
  database schema is migrated during the restore.
- Backups made before the schema revision was recorded in them may ask for
  `--schema-revision <revision>`: the last Alembic migration applied when the backup
  was made (`drop_text_thumbnails` for the last version before this change).
- The search index is rebuilt at the end. If only that step fails, the data is restored:
  start MeiliSearch and run `python -m app.cli reindex`.
- If the restore fails, the database and the files go back to their previous state. If
  the process is killed, the database is unchanged and the previous files are still in
  the bucket, under `restore-rollback/<id>/`. Copy them back with any S3 client, for
  example `aws s3 cp --recursive s3://<bucket>/restore-rollback/<id>/ s3://<bucket>/`,
  then delete that prefix.

---

## Option C : Bare-metal (API + frontend separately)

Useful when you want fast iteration on a single component without rebuilding containers.

### API

```bash
# From the root. Redis and MeiliSearch publish no port by default: open them
# to this machine only. Docker Compose reads this file automatically.
cat > compose.override.yaml <<'EOF'
services:
  redis:
    ports: [ "127.0.0.1:6379:6379" ]
  meilisearch:
    ports: [ "127.0.0.1:7700:7700" ]
EOF
docker compose --profile postgres --profile seaweedfs-dev up -d \
  postgres redis meilisearch seaweedfs seaweedfs-setup

# In another terminal, so that Compose does not see these addresses. They replace
# the container names of .env. Use the password of your own .env.
cd api
export DATABASE_URL=postgresql+asyncpg://lectern:lectern_dev_password@localhost:5432/lectern
export REDIS_URL=redis://localhost:6379/0 MEILI_URL=http://localhost:7700
export S3_ENDPOINT=localhost:8333 S3_PUBLIC_ENDPOINT=localhost:8333
export BACKUP_DIR=/tmp/lectern-backups

uv sync                           # install dependencies
uv run --env-file ../.env alembic upgrade head       # apply migrations
uv run --env-file ../.env uvicorn app.main:app --reload --port 8000
```

No worker runs in this setup: uploads stay in processing and new content does not
reach the search. Use Option A to work on them.

Then open the frontend and complete the first-run setup screen to create your admin account. (You can still create one from the CLI with `uv run --env-file ../.env python -m app.cli seed --email admin@example.com` if you prefer.)

### Frontend

```bash
cd web
pnpm install
export NEXT_PUBLIC_API_URL=http://localhost:8000/api API_INTERNAL_URL=http://localhost:8000
pnpm dev                          # starts on port 3000
```

The frontend does not read the root `.env`. Without Nginx in front, it must know the
address of the API, and `FRONTEND_URL` must stay `http://localhost:3000` (the default)
for the API to accept its requests.

---

## MCP server

The first-party MCP server is included in the FastAPI API at `/api/mcp/`; there
is no separate container, process, or build. Start the API normally and configure
an MCP client with that URL and, by default, the OAuth authorization-code + PKCE
flow when `MCP_OAUTH_ENABLED=true`. The current user's bearer token remains
supported as an alternative for clients that cannot use OAuth.

The transport is stateless Streamable HTTP with JSON responses, so it works with
the multiple production Gunicorn workers without sticky sessions. In production,
use HTTPS and set `MCP_ALLOWED_HOSTS` to the public API host. Browser clients also
need `MCP_ALLOWED_ORIGINS` and the MCP headers in `CORS_ALLOWED_HEADERS`. OAuth
additionally requires `MCP_PUBLIC_ORIGIN` as the canonical HTTPS API origin on
the same HTTPS hostname as `FRONTEND_URL` (ports may differ), preserving the
Strict same-site consent and refresh cookies. The checked-in Nginx templates
route its root `/.well-known/oauth-*` metadata to the API.

Client setup is documented in [the MCP user guide](mcp.md). Authentication,
read and PR tools, file staging, and security limits are documented in the
[MCP technical reference](mcp-technical.md).

---

## Environment variables

All variables live in a single `.env` at the project root — there are no
per-component env files. Copy the template and fill it in:

```bash
cp .env.example .env
```

The bare minimum to boot in production: `SECRET_KEY`, `POSTGRES_PASSWORD` +
`DATABASE_URL`, `MEILI_MASTER_KEY`, the `S3_*` storage credentials, two distinct
EuroOffice secrets, and your `FRONTEND_URL`. A fresh install also needs
`BOOTSTRAP_TOKEN`, and a delivery worker needs `WORKER_ZIP_HMAC_SECRET`. The app refuses to start
in production while critical secrets are still placeholders.

- **[Configuration guide](configuration.md)** — task-oriented: turn on Google
  login, change the logo, raise upload limits, scale workers, …
- **[Environment Variables Reference](environment-variables.md)** — every
  variable, grouped, with defaults.

---

## Running tests

```bash
# API uses SQLite in-memory, no external services needed
cd api
uv run pytest

# Frontend vitest unit tests
cd web
pnpm test
```

---

## Useful commands

```bash
# API
uv run ruff check --fix .              # lint
uv run ruff format .                   # format
uv run mypy app/                       # type-check
uv run alembic revision --autogenerate -m "description"  # new migration
uv run python -m app.cli reindex       # rebuild Meilisearch index

# Frontend
pnpm lint                              # eslint
pnpm tsc --noEmit                      # type-check
pnpm i18n:check                        # verify all i18n keys present
pnpm generate-api-types                # regenerate api-types.ts (API must be running)
pnpm knip                              # dead-code detection
```

---

## Common issues

**`EUROOFFICE_JWT_SECRET` validation fails at startup** : the two EuroOffice secrets must be distinct values. The defaults in `.env.example` are distinct; check that neither was copied over the other.

**Uploads stuck in `processing_status=pending`** : `worker-fast` / `worker-slow` are not running or can't reach Redis. Check `docker compose logs worker-fast worker-slow` and Redis connectivity.

**A worker container is `unhealthy`** : each worker touches `/tmp/worker-heartbeat` every 10 s once it has started, and the healthcheck fails when that file is missing or older than 60 s. The worker is then still starting, stopped or blocked; check its logs. Docker Compose does not restart unhealthy containers by itself. Queue-level liveness is shown in the admin health page (arq keys refreshed every 30 s).

**`ERR_MALWARE_DETECTED` on clean files** : YARA rules directory is missing or contains overly broad rules. Check `YARA_RULES_DIR`.

**MeiliSearch index out of sync** : re-index with `uv run python -m app.cli reindex`.

**SeaweedFS bucket missing in dev** : the `seaweedfs-setup` one-shot container creates the bucket on first start. If it failed, run `docker compose up seaweedfs-setup` again (the `seaweedfs-dev` profile must be active, i.e. `COMPOSE_PROFILES=seaweedfs-dev` in `.env`).

# Environment Variables Reference

Every setting the platform understands lives in a single `.env` file at the project
root. There are no per-component env files — the API, the frontend build, and the
Docker Compose stack all read the same file. The background workers are the
exception: Compose passes them an explicit least-privilege subset of these
variables (the `x-worker-env` anchor in `compose.yaml`) rather than the whole file,
so secrets they never use never reach them. See *Worker runtime role* under
*Scaling & worker concurrency*.

Start by copying the template and editing it:

```bash
cp .env.example .env
```

This page is the exhaustive reference. If you just want to get something
specific done ("turn on Google login", "change the logo", "raise the upload
limit"), read the task-oriented [Configuration guide](configuration.md) first —
it tells you which variables to touch and links back here for the details.

## How to read this page

- **Required** variables must have a real value before the app will start (or
  start *correctly*) in production. Most have safe-ish dev defaults baked into
  the code, but you should never ship those.
- **Default** is the value the API falls back to when the variable is unset
  (from `api/app/config.py`). A blank default means "unset / empty".
- Anything marked **secret** must be a long random string. Generate one with:

  ```bash
  openssl rand -hex 32      # or: python -c "import secrets; print(secrets.token_hex(32))"
  ```

- In production the app runs a **startup validator** that refuses to boot if
  certain secrets are still set to their placeholder values, or if the two
  EuroOffice secrets are identical. This is intentional — it stops you from
  accidentally deploying with `change-me` secrets.

> Naming note: the document-editing integration is wired through
> `EUROOFFICE_*` variables everywhere the code actually reads them
> (`api/app/config.py`, both compose files, and `.env.example`).

---

## Core

| Variable | Default | Description |
|---|---|---|
| `ENVIRONMENT` | `development` | `development`, `production`, or `test`. Production turns on the secret validator, hides the OpenAPI docs, and changes logging. Set `ENVIRONMENT=production` in `.env` for production deployments. |
| `SECRET_KEY` | *(dev placeholder)* | **Required, secret.** Signs JWTs and derives the CAS HMAC. Changing it invalidates every existing session. |
| `CAS_HKDF_SALT` | `lectern-cas-salt-v1` | HKDF salt seeding CAS key derivation (over `SECRET_KEY`). Determines the `cas/` S3 object keys. **Keep constant for the life of a deployment** — changing it re-derives all digests, so new uploads stop de-duplicating against existing ones and storage accounting drifts (existing files stay accessible). |
| `CAS_HKDF_INFO` | `lectern-cas-v1` | HKDF `info` paired with `CAS_HKDF_SALT`. |
| `BOOTSTRAP_TOKEN` | *(unset)* | **Secret.** Required in production to create the first administrator in the browser. Exactly 64 hexadecimal characters (`openssl rand -hex 32`), or the API refuses to start. Can be removed once the account exists. |
| `FRONTEND_URL` | `http://localhost:3000` | Public base URL of the frontend. Used for CORS and for links inside emails. Set this to your real origin in production. When MCP OAuth is enabled outside development, it must use the same HTTPS hostname as `MCP_PUBLIC_ORIGIN` (ports may differ). |
| `RUN_MIGRATIONS` | `true` | When `true`, the `api` container runs `alembic upgrade head` on startup. Set to `false` to skip migrations (e.g. to apply them out-of-band during a maintenance window). If a migration fails, the API prints a banner and refuses to start rather than running against a broken schema. |

---

## PostgreSQL

`POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` are consumed by the
`postgres` container; `DATABASE_URL` is what the API actually connects with.
Keep them consistent.

| Variable | Default | Description |
|---|---|---|
| `POSTGRES_USER` | `lectern` | Database role created on first boot. |
| `POSTGRES_PASSWORD` | *(dev placeholder)* | **Required.** Database password. Only read when the database is first created: to change it later, run `ALTER ROLE <user> PASSWORD '...'` in PostgreSQL, then update `DATABASE_URL`. |
| `POSTGRES_DB` | `lectern` | Database name. |
| `POSTGRES_HOST`, `POSTGRES_PORT` | `postgres`, `5432` | In `.env.example` as a reminder only: nothing reads them. Set the host and port in `DATABASE_URL`. |
| `DATABASE_URL` | `postgresql+asyncpg://lectern:lectern@localhost:5432/lectern` | **Required.** Async SQLAlchemy connection string. Must use the `postgresql+asyncpg://` scheme. In Docker the host is `postgres`, not `localhost`. The startup validator rejects the example passwords in production. |
| `DATABASE_POOL_MODE` | `session` | Leave it as is. With PostgreSQL, the API refuses to start with `transaction`: a transaction-pooled proxy is not supported. |

---

## Redis

| Variable | Default | Description |
|---|---|---|
| `REDIS_URL` | `redis://localhost:6379/0` | **Required.** Backs caching, rate limiting, and the ARQ job queues. In Docker the host is `redis`. |

---

## Search (MeiliSearch)

| Variable | Default | Description |
|---|---|---|
| `MEILI_URL` | `http://localhost:7700` | MeiliSearch base URL (`http://meilisearch:7700` in Docker). |
| `MEILI_MASTER_KEY` | `change-me` | **Required in prod, secret.** Admin key. The startup validator rejects the example values (`change-me`, `change-me-to-a-random-key`) in production. |
| `MEILI_SEARCH_KEY` | *(unset)* | Search-only key used by the public search route. If it is unset or MeiliSearch rejects it, the API finds or creates a search-only key by itself at startup. The master key is never used for searches. |

---

## Object storage (S3-compatible)

The platform is storage-backend-agnostic: every backend speaks S3, and per-backend
quirks (checksum mode, signed-URL host rewriting) are handled automatically
in `api/app/core/storage/backends/vendors.py`. Switching backends is env-only.

| Variable | Default | Description |
|---|---|---|
| `STORAGE_BACKEND` | `r2` | One of `r2` (Cloudflare R2), `seaweedfs`, `garage`, `rustfs`. Dev compose ships `seaweedfs`. |
| `S3_ENDPOINT` | `localhost:9000` | Internal S3 endpoint the API talks to (`seaweedfs:8333` in dev). |
| `S3_PUBLIC_ENDPOINT` | *(unset)* | Endpoint the browser uses, when it differs from the internal one (e.g. `localhost/s3` in dev). |
| `S3_ACCESS_KEY` | *(none)* | **Required.** Access key. Compose refuses to start while it is unset or empty — no weak default is shipped. The dev SeaweedFS config (rendered by Compose), `seaweedfs-setup` and the self-hosted worker all read it. Generate with `openssl rand -hex 32`. |
| `S3_SECRET_KEY` | *(none)* | **Required, secret.** Secret key, same rule as `S3_ACCESS_KEY`; generate an independent value with `openssl rand -hex 32`. The production startup validator also rejects the old `minioadmin` development credentials. |
| `S3_BUCKET` | `lectern` | Bucket name. |
| `S3_REGION` | `us-east-1` | Region. For R2 this is effectively `auto`/ignored. |
| `S3_USE_SSL` | `false` | `true` when the endpoint is HTTPS. |
| `S3_USE_ACCELERATE_ENDPOINT` | `false` | Enable S3 Transfer Acceleration (AWS S3 only). |
| `MAX_STORAGE_GB` | `10` | Total storage quota in GB. Counts each stored file once, plus uploads in progress. `0` disables the limit. See [Storage capacity](upload-pipeline.md#storage-capacity). |

### Signed delivery via the Worker (optional)

When set, single-file downloads and branding assets are served through an
HMAC-signed worker instead of presigned S3 GETs. Point it at
**either** the Cloudflare Worker **or** the self-hosted Node worker — the token
contract is identical, so switching is URL-only. Only public branding is
cacheable; authenticated file requests must reach the token verifier.

| Variable | Default | Description |
|---|---|---|
| `WORKER_ZIP_URL` | *(unset)* | Worker base URL. Leave empty to fall back to presigned S3 / server-side streaming. |
| `WORKER_ZIP_HMAC_SECRET` | *(unset)* | **Secret.** Needed only with a delivery worker. At least 32 bytes: the self-hosted worker refuses to start with less, and so does the API in production when `WORKER_ZIP_URL` is set. Must match the secret configured on the worker (`wrangler secret put HMAC_SECRET`, or the env var on the Node worker). |
| `SELFHOST_WORKER_HOST_PORT` | `8788` | Port of the self-hosted worker on this machine (`127.0.0.1` only). |
| `SELFHOST_WORKER_IMAGE` | `ghcr.io/theo-darvoux/lectern/selfhost-worker:latest` | Image of the self-hosted worker with `compose.yaml` alone. Production uses `IMAGE_TAG`. |
| `SELFHOST_WORKER_S3_ENDPOINT` | `seaweedfs-s3:8333` in production Compose | Optional storage endpoint override used only by the self-hosted Node worker. |

---

## Document editing (EuroOffice)

| Variable | Default | Description |
|---|---|---|
| `EUROOFFICE_JWT_SECRET` | *(dev placeholder)* | **Required in prod, secret.** Shared with the EuroOffice document server. |
| `EUROOFFICE_FILE_TOKEN_SECRET` | *(dev placeholder)* | **Required in prod, secret.** Signs short-lived file-access tokens. **Must differ from `EUROOFFICE_JWT_SECRET`** so a compromised EuroOffice container cannot forge download tokens — the validator enforces this. |
| `EUROOFFICE_FILE_TOKEN_TTL` | `600` | Lifetime (seconds) of a file-access token. EuroOffice fetches the file only once its editor has loaded in the browser, so a short value breaks opening on slow connections (editor error `-4`). The token is also bound to the document-server JWT and to the material version. |
| `EUROOFFICE_INTERNAL_API_BASE_URL` | `http://api:8000` | URL the EuroOffice container uses to fetch files from the API (internal network address). |
| `EUROOFFICE_PUBLIC_URL` | *(unset)* | Browser-facing EuroOffice URL (can also be set as `NEXT_PUBLIC_EUROOFFICE_URL`). If unset, falls back to `/eurooffice/`. |
| `EUROOFFICE_IMAGE` | `ghcr.io/euro-office/documentserver:v9.3.4` | Document server image (Compose, `eurooffice` profile). Pinned so upgrades are deliberate; change the tag to upgrade. **Do not upgrade past v9.3.4 yet**: v9.3.5 through v9.3.10 need a CPU above baseline x86-64 ([Euro-Office/DocumentServer#415](https://github.com/Euro-Office/DocumentServer/issues/415)) — on a VM with a generic CPU model the converter binaries fail with `CPU ISA level is lower than required` and no document opens. The issue is still open; a fix is planned for the next upstream release. |
| `EUROOFFICE_CPU_LIMIT` | `2.0` | CPU cap for the document server container (Compose), so large conversions cannot starve the API and workers. |

The document server only runs when the `eurooffice` profile is in `COMPOSE_PROFILES`.

---

## Authentication

| Variable | Default | Description |
|---|---|---|
| `TOTP_ENABLED` | `true` | Allow TOTP (authenticator-app) two-factor login. |
| `GOOGLE_OAUTH_ENABLED` | `false` | Enable "Sign in with Google". |
| `GOOGLE_CLIENT_ID` | *(unset)* | Google OAuth client ID. Required when Google login is on. |
| `CLASSIC_AUTH_ENABLED` | `false` | Enable classic email + password login. |
| `CLASSIC_AUTH_MAX_CONCURRENT_HASHES` | `4` | Passwords each API process may hash at the same time (1–32). The others wait. |
| `EMAIL_PLACEHOLDER` | *(unset)* | Example address shown in the login field. Unset: a default text in the visitor's language. |
| `GUEST_ACCESS_ENABLED` | `false` | Allow unauthenticated read-only browsing. While it is off, link previews and page metadata show the site only, never the title of a document, folder, QCM or profile. |
| `DEV_LOGIN_CODE_ENABLED` | `false` | Development only: the code `00000000` or `AAAAAAAA` signs in to **any** account. Ignored unless `ENVIRONMENT=development`; the API refuses to start with it in production. |
| `TUTORIALS_ENABLED` | `true` | In-app interactive tutorials (guided tours). Set to `false` to disable platform-wide — no first-visit auto-launch and the Help center hides them. Runtime toggle, served via the public config. The build-time `NEXT_PUBLIC_TUTORIALS=off` still wins if set. |
| `ALLOW_EXTERNAL_DOCUMENT_LINKS` | `true` | Allow clickable `http`, `https`, and `mailto` links in PDF, Markdown, EPUB, and Office documents. Set to `false` to reject inspectable external links during document sanitization and disable them in the native PDF and Markdown viewers. Runtime toggle, served via the public config. |
| `ALLOW_ALL_DOMAINS` | `false` | Accept sign-ups from any email domain (otherwise only `ALLOWED_DOMAINS`). |
| `AUTO_APPROVE_ALL_DOMAINS` | `false` | Auto-approve every new account instead of holding them for staff review. |
| `ALLOWED_DOMAINS` | *(empty)* | Comma-separated `domain:auto` / `domain:manual` entries, e.g. `example.com:auto,example.org:manual`. `auto` = approved on first login, `manual` = needs staff approval. When set, this overrides the editable `allowed_domains` DB table (the admin UI then shows it read-only). Empty = use the DB table. **Required setup:** a fresh install has no allowed domains, so registration is blocked until you set this, add domains via the admin UI, or enable `ALLOW_ALL_DOMAINS`. The first admin is exempt. |
| `JWT_ACCESS_TOKEN_EXPIRE_DAYS` | `7` | Access-token lifetime. |
| `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | `31` | Refresh-token lifetime. |

---

## Email (SMTP)

Used for verification emails, magic links, and notifications.

| Variable | Default | Description |
|---|---|---|
| `SMTP_HOST` | `smtp.example.com` | SMTP server hostname. |
| `SMTP_PORT` | `587` | SMTP port. |
| `SMTP_USER` | *(empty)* | SMTP username. |
| `SMTP_PASSWORD` | *(empty)* | **Secret.** SMTP password. |
| `SMTP_FROM` | *(empty)* | `From:` address on outgoing mail. |
| `SMTP_USE_TLS` | `true` | Encrypt the connection: implicit TLS on port 465, STARTTLS on any other port. `false` sends in clear text. |
| `SMTP_TLS_MODE` | *(unset)* | `none`, `starttls` or `implicit`. When set, it replaces `SMTP_USE_TLS`. |
| `SMTP_IP` | *(unset)* | Connect to this IP directly instead of resolving `SMTP_HOST` (handy when DNS is unreliable). |
| `SMTP_SENDER_NAME` | *(unset)* | Display name in the `From:` header (e.g. `Lectern`). |
| `SMTP_AVATAR_URL` | *(unset)* | Avatar image shown in verification emails. |

---

## Branding

All optional — sensible defaults ship in the code. The API reads them at
startup, and the web server renders them into every page it serves (title,
favicon, colors, wordmark, link previews). A change needs an API restart only:
no web rebuild, and no flash of the default branding on load.

| Variable | Default | Description |
|---|---|---|
| `SITE_NAME` | `Lectern` | Instance display name shown in the UI, page titles and emails. Set it to rebrand a deployment; defaults to `Lectern`. |
| `SITE_DESCRIPTION` | `Collaborative course materials platform` | Meta description / tagline. |
| `SITE_NAME_STYLE` | *(unset)* | Advanced: JSON array of styled name segments for a multi-color wordmark. Generate it with the visual **Wordmark Builder** in the admin dashboard (Config → Branding) — see [configuration.md](configuration.md#designing-the-wordmark-site_name_style). |
| `PRIMARY_COLOR` | `#3b82f6` | Accent color (hex). |
| `FOOTER_TEXT` | *(unset)* | Footer text. Hidden when empty. |
| `ORGANIZATION_URL` | *(none)* | Link behind the organization name. |
| `REPO_URL` | *(unset)* | Source-repository URL for the footer/About links (can also be set as `NEXT_PUBLIC_REPO_URL`). Hidden when empty. |
| `SITE_LOGO_URL` | *(unset)* | Logo image URL. |
| `SITE_FAVICON_URL` | *(unset)* | Favicon URL. Unset: the bundled INTellect logo (`/favicon.ico`). |
| `APP_ICON_PATH` | `app/assets/brand/app-icon.png` | Home-screen (PWA / iOS) icon: a square PNG on the API's disk; relative paths resolve against the API folder. A sibling `<name>-maskable.png`, if present, is used for Android's round-cropped icon; otherwise the image is shrunk to 80% on its corner color. Set it empty to use a monogram (first letter of the name on the theme color). See [configuration.md](configuration.md#home-screen-app-phones). |
| `OG_IMAGE_URL` | *(unset)* | Custom Open Graph preview image. When unset, a dynamic 1200x630 branded card is generated automatically via `/api/og/image`. |
| `OG_TITLE` | *(unset)* | Open Graph title override for site / homepage (falls back to `SITE_NAME`). |
| `OG_DESCRIPTION` | *(unset)* | Open Graph description override for site / homepage (falls back to `SITE_DESCRIPTION`). |
| `OG_THEME_COLOR` | *(unset)* | Embed accent / theme color (hex format, e.g. `#8b5cf6`). Sets Discord embed left border accent. Falls back to `PRIMARY_COLOR`. |
| `OG_TAGLINE` | `Partage collaboratif de cours & annales` | Tagline shown as subtitle/badge on dynamic OG image cards. |
| `OG_SITE_NAME` | *(unset)* | Site name override in Open Graph metadata (falls back to `SITE_NAME`). |
| `OG_LOCALE` | `fr_FR` | Open Graph locale tag. |
| `OG_TWITTER_SITE` | *(unset)* | Twitter / X site handle (e.g. `@ClubCode`). |
| `OG_TWITTER_CREATOR` | *(unset)* | Twitter / X creator handle (e.g. `@ClubCodeDev`). |
| `FOOTER_LOGO_URL` | *(unset)* | Logo shown in the footer. |
| `BG_WATERMARK_URL` | *(unset)* | Background watermark image. |
| `BG_WATERMARK_OPACITY_LIGHT` | *(unset)* | Watermark opacity in light mode (0–1). |
| `BG_WATERMARK_OPACITY_DARK` | *(unset)* | Watermark opacity in dark mode (0–1). |

---

## Legal / GDPR

All optional. Populate them to fill in the legal-notice and privacy pages.

| Variable | Default | Description |
|---|---|---|
| `LEGAL_NAME` | *(unset)* | Legal entity name. |
| `LEGAL_ADDRESS` | *(unset)* | Registered address. |
| `LEGAL_SIRET` | *(unset)* | SIRET / company registration number. |
| `CONTACT_EMAIL` | *(unset)* | Public contact address. |
| `DPO_EMAIL` | *(unset)* | Data Protection Officer email. |
| `DPO_ADDRESS` | *(unset)* | DPO postal address. |
| `DATA_TRANSFERS` | *(EU-hosting statement, in French)* | Free-text statement about international data transfers. |
| `LEGAL_VERSION` | `1.0` | Version stamp for the legal terms. |

---

## File pipeline & upload limits

Size caps are enforced server-side **before** transfer/processing. All sizes are
in MiB unless noted.

| Variable | Default | Description |
|---|---|---|
| `MAX_FILE_SIZE_MB` | `100` | Fallback cap for MIME types without a category-specific limit. |
| `MAX_SVG_SIZE_MB` | `5` | Per-category cap for SVGs. |
| `MAX_IMAGE_SIZE_MB` | `50` | Per-category cap for images. |
| `MAX_AUDIO_SIZE_MB` | `200` | Per-category cap for audio. |
| `MAX_VIDEO_SIZE_MB` | `500` | Per-category cap for video. |
| `MAX_DOCUMENT_SIZE_MB` | `200` | Per-category cap for PDFs/documents. |
| `MAX_OFFICE_SIZE_MB` | `100` | Per-category cap for Office files. |
| `MAX_TEXT_SIZE_MB` | `20` | Per-category cap for text/code. |
| `ALLOWED_EXTENSIONS` | *(empty = all)* | Comma-separated allowlist, e.g. `.pdf,.docx`. |
| `ALLOWED_MIME_TYPES` | *(empty = all)* | Comma-separated MIME-type allowlist. |
| `THUMBNAIL_QUALITY` | `85` | Thumbnail WebP quality (0–100). |
| `THUMBNAIL_SIZE_PX` | `640` | Longest edge of generated thumbnails, in pixels (64–2048). Existing thumbnails keep their size until regenerated. |

### tus resumable-upload internals

Rarely need touching; defaults match S3 multipart constraints.

| Variable | Default | Description |
|---|---|---|
| `UPLOAD_PIPELINE_MAX_SECONDS` | `600` | Hard deadline for the whole worker pipeline per upload. |
| `TUS_CHUNK_MIN_BYTES` | `5 MiB` | Minimum chunk size (S3 multipart minimum). |
| `TUS_CHUNK_MAX_BYTES` | `100 MiB` | Maximum chunk size. |
| `TUS_MAX_SIZE_BYTES` | `500 MiB` | Maximum resumable upload size. |
| `TUS_MAX_CONCURRENT_PER_USER` | `8` | Chunks one user may send at the same time. |
| `TUS_MAX_CONCURRENT_GLOBAL` | `8` | Chunks all users together may send at the same time (1–64). |
| `ENABLE_PRESIGNED_MULTIPART` | `true` | Send large uploads straight from the browser to object storage. Needs bucket CORS that exposes `ETag`; without it, browsers fall back to tus through the API. Set `false` to always use tus. |
| `DIRECT_UPLOAD_THRESHOLD_MB` | `10` | Files below this go through the API. Larger files use presigned multipart, or tus when multipart is disabled. |

### Processing sandbox

Each file is processed in a separate process with its own limits, inside the
limits of the worker container.

| Variable | Default | Description |
|---|---|---|
| `PROCESSING_ROOT` | `/tmp/lectern-processing` | Folder for temporary files. Must be an absolute path without symbolic links. Compose sets `/var/lib/lectern/processing`. |
| `SANDBOX_MEMORY_LIMIT_MB` | `1024` | Memory per process (at least 128). |
| `SANDBOX_CPU_LIMIT_SECONDS` | `60` | CPU time per process. |
| `SANDBOX_FILE_SIZE_LIMIT_MB` | `100` | Largest file a process may write. A sanitizer may always write up to twice the size of its source. |
| `SANDBOX_PROCESS_LIMIT` | `64` | Processes and threads allowed (`prlimit --nproc`). |

---

## QCM limits

Read from the environment only: put them in the root `.env` with Compose, or
export them when you run the API by hand.

| Variable | Default | Description |
|---|---|---|
| `QCM_MAX_QUESTIONS` | `100` | Questions per QCM. |
| `QCM_MAX_ANSWERS_PER_QUESTION` | `10` | Answers per question. |
| `QCM_MAX_IMAGES` | `30` | Images per QCM. The web editor has its own copy of this limit (`web/src/lib/qcm-types.ts`): change both. |
| `QCM_MAX_IMAGE_CHARS` | `500000` | Size of one image, in base64 characters. Same remark. |
| `QCM_MAX_OUTSTANDING_CLAIMS` | `50` | QCM files one user may have prepared but not yet submitted. |
| `QCM_MAX_OUTSTANDING_BYTES` | `104857600` | Total size of those files, in bytes (100 MiB). |

---

## Malware scanning

| Variable | Default | Description |
|---|---|---|
| `MALWARE_SCAN_ENABLED` | `true` | Master switch for the YARA and MalwareBazaar checks on uploads. When `false`, uploads are published without a malware check and are still recorded as clean. They are not scanned retroactively if you turn it back on. Metadata stripping and the other file-safety checks still run. YARA rules must still exist at startup. |
| `YARA_RULES_DIR` | `yara_rules` | Directory of compiled YARA rules. |
| `YARA_SCAN_TIMEOUT` | `60` | Seconds before a YARA scan is aborted. |
| `MALWAREBAZAAR_URL` | `https://mb-api.abuse.ch/api/v1/` | MalwareBazaar API endpoint. |
| `MALWAREBAZAAR_API_KEY` | *(unset)* | MalwareBazaar API key. When unset, the lookup is skipped with a startup warning; YARA and sanitization still run. |
| `MALWAREBAZAAR_TIMEOUT` | `5` | Request timeout in seconds. |
| `MALWAREBAZAAR_FAIL_CLOSED` | `false` | When `true`, a MalwareBazaar error/timeout fails the scan (rejects the upload). When `false`, YARA stays the authoritative gate on API failure. |

---

## Pull-request limits

| Variable | Default | Description |
|---|---|---|
| `PR_MAX_OPS_STUDENT` | `50` | Max operations per PR for students. |
| `PR_MAX_OPS_STAFF` | `500` | Max operations per PR for staff. |
| `PR_MAX_ATTACHMENTS_PER_MATERIAL` | `50` | Max attachments per material in a PR, for every role. |
| `PR_MAX_FILE_KEYS_PER_PR` | `200` | Max distinct staged file keys referenced by one PR; duplicate references count once. |
| `PR_MAX_OPEN_PER_USER` | `5` | Max simultaneously open PRs per user. |
| `PR_EXPIRY_DAYS` | `7` | Days before an inactive PR expires. |
| `PR_REVERT_GRACE_DAYS` | `7` | Window during which a merged PR can be reverted. |

---

## Deployment images

| Variable | Default | Description |
|---|---|---|
| `IMAGE_TAG` | *(required; no default)* | Production only (`compose.prod.yaml`): immutable `sha-<commit>` tag of the `api`, `worker`, `web` and `selfhost-worker` images pulled from `ghcr.io/theo-darvoux/lectern/`. Copy it from the release workflow summary or GitHub Release notes. The overlay refuses to render without it; CI no longer publishes mutable `latest` or `alpha-*` image tags. |
| `COMPOSE_PROFILES` | *(empty)* | Optional services to start, comma-separated: `postgres`, `seaweedfs-dev`, `seaweedfs-prod`, `selfhost-worker`, `eurooffice`. `.env.example` sets `postgres,seaweedfs-dev,eurooffice`. |
| `RUNTIME_ENV_FILE` | `.env` | File whose variables Compose passes to the **API** container (`env_file`). The workers no longer read this file: now that `api/app/config.py` validates production secrets per runtime role, Compose gives them an explicit least-privilege set via the `x-worker-env` anchor instead (see *Worker runtime role* below). |
| `API_HOST_PORT` | `8000` | Port of the API on this machine (`127.0.0.1` only). |
| `WEB_CPU_LIMIT`, `WEB_MEMORY_LIMIT` | `4.0`, `4G` | Development only: limits of the `web` container. Production sets its own in `compose.prod.yaml`. |
| `WEB_CPU_RESERVATION`, `WEB_MEMORY_RESERVATION` | `1.0`, `1G` | Development only: reservations of the `web` container. |
| `NODE_OPTIONS`, `WATCHPACK_POLLING` | `--max-old-space-size=3584`, `true` | Development only: memory of the Next.js dev server, and file watching by polling. |
| `SEAWEEDFS_IMAGE` | `chrislusf/seaweedfs:4.29` | SeaweedFS image for the `seaweedfs-dev` / `seaweedfs-prod` profiles. |

---

## Scaling & worker concurrency

`WORKER_FAST_REPLICAS` / `WORKER_SLOW_REPLICAS` control how many containers
`docker compose` starts for each worker type; the `*_MAX_JOBS` values control
concurrency *inside* each replica. Total throughput = replicas × max-jobs.
The default in `compose.yaml` is 1 replica for dev; set these to 2+ in production.

| Variable | Default | Description |
|---|---|---|
| `WORKER_FAST_REPLICAS` | `1` | Number of `worker-fast` containers (small files). Set to 2+ in production. |
| `WORKER_FAST_MAX_JOBS` | `4` | Concurrent jobs per fast worker (I/O-bound, safe to over-subscribe). |
| `WORKER_SLOW_REPLICAS` | `1` | Number of `worker-slow` containers (large/video files). Set to 2+ in production. |
| `WORKER_SLOW_MAX_JOBS` | `2` | Concurrent jobs per slow worker (CPU-heavy, keep low). |
| `WORKER_PIDS_LIMIT` | `512` | Processes and threads allowed in each worker container. |
| `GLOBAL_MAX_SUBPROCESSES` | `4` | Cap on heavy sandboxed subprocesses. In production it applies across all worker replicas (Redis semaphore), so adding replicas does not raise it. |
| `MAX_CONCURRENT_IMAGE_OPS` | `3` | Cap on image, PDF and Office sanitizing and thumbnails. In production it applies across all worker replicas (Redis semaphore), so adding replicas does not raise it. Set it to at most the CPUs available to the workers. |

### Worker runtime role

The background workers (`worker`, `worker-fast`, `worker-slow`) run with an
explicit, minimal environment defined by the `x-worker-env` anchor in
`compose.yaml` — they no longer receive the whole `RUNTIME_ENV_FILE`. Compose sets
`APP_ROLE=worker` for them (and `APP_ROLE=api` for the API), and
`api/app/config.py` validates production secrets **per role**: the API keeps every
current requirement, while a worker only needs the secrets on the paths it actually
executes. `APP_ROLE` defaults to `api`, so a missing value fails safe (full
validation); do not set it in `.env`, Compose sets it per service.

Workers receive: `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `CAS_HKDF_SALT` /
`CAS_HKDF_INFO` (these must match the API or CAS digests diverge), `MEILI_URL` /
`MEILI_MASTER_KEY` (workers index documents through the admin client), the storage
backend and every `S3_*` variable, `MAX_STORAGE_GB`, the upload size limits
(`MAX_FILE_SIZE_MB`, `MAX_*_SIZE_MB`, `ALLOWED_EXTENSIONS`, `ALLOWED_MIME_TYPES`,
`ALLOW_EXTERNAL_DOCUMENT_LINKS`), the pipeline deadline and tus/multipart settings
(`UPLOAD_PIPELINE_MAX_SECONDS`, `TUS_*`, `ENABLE_PRESIGNED_MULTIPART`,
`DIRECT_UPLOAD_THRESHOLD_MB`), the pull-request retention/limits (`PR_*`), the
thumbnail settings (`THUMBNAIL_*`), the malware-scanning settings (`MALWARE_*`,
`YARA_*`), the sandbox/processing limits and `OTEL_ENDPOINT` / `OTEL_INSECURE`.
Behaviour fields are passed through with their `config.py` default, so a
customised deployment keeps its values instead of silently reverting.

Workers do **not** receive the following, because no worker path reads them
(verified against the worker import graph): the EuroOffice secrets
(`EUROOFFICE_JWT_SECRET`, `EUROOFFICE_FILE_TOKEN_SECRET`,
`EUROOFFICE_INTERNAL_API_BASE_URL` — only `app/routers/eurooffice.py` reads them);
the delivery pair `WORKER_ZIP_URL` / `WORKER_ZIP_HMAC_SECRET` (only
`generate_presigned_get` reaches the delivery signer, and no worker job calls it);
`BOOTSTRAP_TOKEN` (HTTP first-run bootstrap); the SMTP credentials; `MEILI_SEARCH_KEY`
(read only during the API startup search `configure()`); and the web/branding/auth-only
settings (`TRUSTED_PROXY_HOSTS`, `FRONTEND_URL`, `CORS_ALLOWED_HEADERS`, branding,
legal, login toggles, JWT expiry days, `METRICS_TOKEN`, `BACKUP_DIR`).

---

## Observability

| Variable | Default | Description |
|---|---|---|
| `METRICS_TOKEN` | *(empty)* | When set, `/metrics` requires `Authorization: Bearer <value>`. Query-string credentials are rejected. Empty = unauthenticated scraping (fine inside a private network). |
| `OTEL_ENDPOINT` | *(empty)* | OTLP collector endpoint for OpenTelemetry traces, e.g. `localhost:4317`. Empty disables export. |
| `OTEL_INSECURE` | `false` | Send traces without TLS. Not needed when `OTEL_ENDPOINT` starts with `http://`. |

---

## Networking & CORS

| Variable | Default | Description |
|---|---|---|
| `CORS_ALLOWED_HEADERS` | *(the headers the site sends, including MCP headers)* | Headers the API accepts from a site on another origin. Comma-separated. Keep `X-Upload-Group-ID` for multi-file uploads and `MCP-Protocol-Version`, `MCP-Method`, and `MCP-Name` for browser MCP clients when customizing this list. |
| `TRUSTED_PROXY_HOSTS` | loopback + exact nginx IPs `10.233.254.10` and `10.233.255.10` in Compose | Proxy IPs/CIDRs whose forwarded client IP and scheme headers the API may trust. Other private peers are not trusted by default. Include every trusted hop, including an external load balancer in front of the checked-in nginx, or client-IP limits will resolve to the first omitted proxy. If you override `LECTERN_NGINX_*_IP`, update this list with the exact new addresses (see [setup.md](setup.md#option-b--production-deployment)). For a bare-metal API, prefer loopback only; never use `*` on an Internet-reachable port. |

---

## Hosted MCP

| Variable | Default | Description |
|---|---|---|
| `MCP_ENABLED` | `true` | Mount `/api/mcp/` and run the official SDK manager in the API lifespan. |
| `MCP_ALLOWED_HOSTS` | frontend host + loopback in development/test | Comma-separated `Host` allowlist for DNS-rebinding protection. Explicit values replace the derived list. Set the public API host in production; unmatched hosts receive `421`. |
| `MCP_ALLOWED_ORIGINS` | `FRONTEND_URL` + loopback in development/test | Comma-separated `Origin` allowlist. Explicit values replace the derived list. Native clients may omit `Origin`; browser clients need their exact origin or receive `403`. |
| `MCP_OAUTH_ENABLED` | `false` | Enable OAuth 2.0 authorization-code + PKCE discovery, dynamic public-client registration, consent, token, refresh and revocation routes. |
| `MCP_PUBLIC_ORIGIN` | derived from `FRONTEND_URL` in development | Canonical API origin used in OAuth metadata, such as `https://intellect.example.org`. Required as an explicit HTTPS origin without a path when OAuth is enabled outside development, and must use the same HTTPS hostname as `FRONTEND_URL` for Strict same-site consent/refresh cookies. |
| `MCP_OAUTH_ACCESS_TOKEN_EXPIRE_SECONDS` | `3600` | OAuth access-token lifetime in seconds (300–86400), always capped by the grant expiry. |
| `MCP_OAUTH_REFRESH_TOKEN_EXPIRE_SECONDS` | `2592000` | Maximum OAuth refresh-token lifetime in seconds (3600–7776000), also capped by the first-party refresh session. |

The endpoint is stateless Streamable HTTP with JSON responses, so no sticky
session is required between API workers. See [mcp-technical.md](mcp-technical.md)
for authentication, tools, PR submissions, and file staging. End users should
follow [the client guide](mcp.md).

---

## Backups

| Variable | Default | Description |
|---|---|---|
| `BACKUP_DIR` | `/var/lib/lectern/backups` | Where the API writes backups (mounted as a volume in compose). |

---

## Frontend

The web image holds no instance settings: branding, the EuroOffice URL and the
repository URL are API settings that the web server reads on every request
(see [ADR 009](adr/009-server-rendered-runtime-branding.md)). The web container
gets no `.env` file. `NEXT_PUBLIC_*` values are inlined into the bundle when
the image is built (`docker build --build-arg`), not when it starts.

| Variable | Default | Description |
|---|---|---|
| `API_INTERNAL_URL` | `http://api:8000` | Runtime. URL the web server calls to read the branding, public config and page metadata while rendering. If the API does not answer within 3 s, the page renders with neutral defaults and the browser fetches the config itself. |
| `NEXT_PUBLIC_API_URL` | `/api` | Build-time. Browser-facing API path. Dev compose sets `http://localhost/api`. |
| `NEXT_PUBLIC_MAX_FILE_SIZE_MB` | `100` | Client-side fallback when runtime upload configuration is unavailable. |
| `NEXT_PUBLIC_COMMIT_SHA` | *(unset)* | Build commit SHA, shown in the About panel. Baked in at build-time. |
| `NEXT_PUBLIC_TUTORIALS` | `on` | Build-time kill-switch for the interactive tutorials. Set to `off`/`false`/`0` to hard-disable at build. For a runtime toggle prefer the backend `TUTORIALS_ENABLED`; this build-time switch still wins if set. Baked in at build-time. |

---

## Capturing live config before an upgrade

Some settings used to live in the database (the admin dashboard now shows them
read-only). Before upgrading an existing instance, export the current DB values
as `.env`-ready lines so nothing silently reverts to a default:

```bash
docker compose exec api python -m app.cli config-export-env
```

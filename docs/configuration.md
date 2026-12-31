# Configuration

This guide is task-oriented: pick the thing you want to change, follow the
steps. Every setting is a variable in the root `.env` file — for the full,
alphabetised list with defaults, see the
[Environment Variables Reference](environment-variables.md).

After editing `.env`, apply changes by restarting the affected services:

```bash
docker compose up -d
```

A handful of branding/auth settings can also be edited live in the **Admin
Dashboard** without a restart. Where `.env` and the dashboard disagree, `.env`
wins and the dashboard shows the value read-only — that way your declared config
is always the source of truth.

---

## First-run essentials

Before anything else works in production, set these:

1. **`SECRET_KEY`** — `openssl rand -hex 32`. Rotating it logs everyone out.
2. **Database** — `POSTGRES_PASSWORD` and a matching `DATABASE_URL`.
3. **`MEILI_MASTER_KEY`** — any long random string.
4. **Storage** — `STORAGE_BACKEND` plus the `S3_*` credentials for it.
5. **EuroOffice** — `EUROOFFICE_JWT_SECRET` and `EUROOFFICE_FILE_TOKEN_SECRET`,
   **two different** random strings.
6. **`FRONTEND_URL`** — your real public origin (e.g. `https://app.example.com`).

The app will refuse to start in production if any of the critical secrets are
still at their placeholder values, or if the two EuroOffice secrets match. That
guard is deliberate.

---

## Choosing a storage backend

The platform talks S3 to everything; you pick the implementation with
`STORAGE_BACKEND`. Per-backend quirks are handled for you in code, so switching
is just env changes.

| Goal | Set |
|---|---|
| **Local dev** | `STORAGE_BACKEND=seaweedfs` (this is the compose default — SeaweedFS runs automatically). |
| **Cloudflare R2** | `STORAGE_BACKEND=r2`, point `S3_ENDPOINT`/`S3_ACCESS_KEY`/`S3_SECRET_KEY` at your R2 bucket, and set `S3_USE_SSL=true`. |
| **Self-hosted (Garage / RustFS / SeaweedFS in prod)** | the matching `STORAGE_BACKEND` value plus its `S3_*` endpoint and keys. |

If the browser reaches storage on a different address than the API does
(common behind a reverse proxy), set `S3_PUBLIC_ENDPOINT` to the browser-facing
one. With the `seaweedfs-prod` profile, use `<your-domain>/s3`: the bundled nginx forwards
that path to SeaweedFS.

### Signed delivery worker (optional)

To serve single-file downloads and branding assets through an HMAC-signed
worker instead of presigned S3 URLs, set `WORKER_ZIP_URL` and
`WORKER_ZIP_HMAC_SECRET` (the secret must match the worker's). It works with
both the Cloudflare Worker and the self-hosted Node worker — same token
contract, so you only change the URL. Authenticated file requests are
verified on every request and must not be cached ahead of the worker; public
branding may be cached. Leave `WORKER_ZIP_URL` empty to fall back to presigned
S3 / server-side streaming. When the self-hosted worker uses an external S3
service, set `SELFHOST_WORKER_S3_ENDPOINT`; the production SeaweedFS profile
otherwise targets `seaweedfs-s3:8333`.

The PDF viewer reads documents with HTTP range requests, so the first pages
show before a large file has downloaded. The worker already allows this. Without
the worker (presigned S3 URLs), the bucket's CORS rules must expose
`Accept-Ranges`, `Content-Range`, `Content-Length` and `Content-Encoding`
(see `infra/nginx/cors.json`); otherwise the viewer still works but waits for
the whole file.

---

## Setting up sign-in

The platform supports several login methods; turn on the ones you want.

- **Google** — `GOOGLE_OAUTH_ENABLED=true` and `GOOGLE_CLIENT_ID=<your id>`.
- **Email + password** — `CLASSIC_AUTH_ENABLED=true`.
- **Two-factor (TOTP)** — on by default (`TOTP_ENABLED=true`).
- **Guest browsing** — `GUEST_ACCESS_ENABLED=true` for read-only access without
  an account. While it is off, link previews show only the site's name and
  description.

A new account must accept the privacy terms on its first visit. Until then the API
refuses every change except giving that consent, signing out and deleting the account.

Sign-in codes are limited to 3 per email address every 15 minutes, and to 60 requests
per IP address, so that a campus behind one address can sign in at the same time.

When email + password login is enabled, users who originally registered with an
email code or Google can create their first password under **Settings →
Security**. Accounts that already have a password can use **Forgot password?**
on the login screen. Reset links are sent through the configured SMTP relay,
expire after 15 minutes, are single-use, and invalidate the account's existing
sessions when consumed. The reset request always shows the same confirmation,
including for unknown addresses, to avoid exposing which accounts exist.

### Restricting who can register

Only configured email domains may sign up. **A fresh install ships with no
allowed domains, so registration is blocked until you configure at least one** —
this is a required setup step. You have three options:

1. **Set `ALLOWED_DOMAINS`** to a comma-separated list of `domain:auto` /
   `domain:manual` entries:

   ```dotenv
   ALLOWED_DOMAINS=example.com:auto,example.org:manual
   ```

   - `auto` — approved automatically on first login.
   - `manual` — created but held until a staff member approves them.

2. **Leave `ALLOWED_DOMAINS` empty and manage the list from the admin UI**
   (**Authentication → Domains**). The first admin (created via the first-run
   setup screen below) is exempt from the domain check, so you can always
   bootstrap an instance and add domains from there.

3. **Accept *any* domain** by setting `ALLOW_ALL_DOMAINS=true` (and optionally
   `AUTO_APPROVE_ALL_DOMAINS=true`).

If none of these is configured, no one other than the first admin can register.

### Creating the first admin

On a fresh instance with no admin account, open the app in a browser: you are
redirected to a **first-run setup screen** that prompts you to create the initial
administrator — email, password (8+ characters), and an optional display name —
with the `bureau` role. The screen is only reachable while no admin exists; once
one does, the setup endpoint permanently returns a conflict and the screen
redirects to the login page.

In production the screen also asks for `BOOTSTRAP_TOKEN`: generate it with
`openssl rand -hex 32`, set it in `.env` and restart the API before you open the
screen. Without it, the setup is refused. You can remove it once the account exists.

Prefer the CLI? You can still seed an admin directly:

```bash
docker compose exec api python -m app.cli seed --email you@yourorg.com
```

In production, stop the API and the workers first and add `--confirm-offline`;
the command refuses to run otherwise.

This promotes (or creates) that user to the `bureau` role. Need to log someone
in without sending mail? `... app.cli magic-link you@yourorg.com`.

Typed the wrong email during setup? Fix it without recreating the account:

```bash
docker compose exec api python -m app.cli change-email wrong@yourorg.com you@yourorg.com
```

---

## Email (SMTP)

Verification mails and magic links need a working SMTP server:

```dotenv
SMTP_HOST=smtp.yourprovider.com
SMTP_PORT=587
SMTP_USER=postmaster@yourorg.com
SMTP_PASSWORD=...
SMTP_FROM=no-reply@yourorg.com
SMTP_USE_TLS=true
SMTP_SENDER_NAME=Lectern
```

If outbound DNS is flaky, pin the server IP with `SMTP_IP` while keeping
`SMTP_HOST` for the TLS certificate name.

---

## Branding the instance

Make it look like your school, not the default. The common knobs:

```dotenv
SITE_NAME=My Course Wiki
SITE_DESCRIPTION=Lecture notes and past exams
PRIMARY_COLOR=#7c3aed
SITE_LOGO_URL=https://cdn.example.com/logo.svg
SITE_FAVICON_URL=https://cdn.example.com/favicon.ico
# OG_IMAGE_URL is optional: when unset, a dynamic 1200x630 branded card is auto-generated!
# OG_IMAGE_URL=https://cdn.example.com/og.png
OG_TITLE=My Course Wiki — Notes & Exams
OG_THEME_COLOR=#7c3aed
OG_TAGLINE=Collaborative notes and exams platform
FOOTER_TEXT=© 2026 My School
ORGANIZATION_URL=https://www.myschool.edu
```

There's also a background watermark (`BG_WATERMARK_URL` + the two opacity
values), dynamic social share cards (`/api/og/image` with `OG_THEME_COLOR`, `OG_TITLE`, `OG_TAGLINE`), and an advanced multi-color wordmark (`SITE_NAME_STYLE`).

These are API settings. The web server reads them from the API on every
request and renders them into the page, so the first paint already shows your
branding, and link previews (Slack, Discord, WhatsApp…) show it too, with the
title of the shared folder, document, profile or QCM. To apply a change, edit
`.env` and restart the API (`docker compose up -d api`). The web image needs no
rebuild.

### Home-screen app (phones)

Users can install the site on their phone's home screen. On Android, open
Chrome's ⋮ menu and choose **Install app** (or **Add to Home screen**). On
iOS, tap Safari's Share button and choose **Add to Home Screen**. The site
then opens full screen, without the browser's address bar.

The API serves the web app manifest and the icons, so no web rebuild is needed
after a rebrand:

- `GET /api/app/manifest.webmanifest`: the name comes from `OG_SITE_NAME`, or
  `SITE_NAME` when it is unset. Launchers show at most 12 characters under
  the icon. The theme color comes from `OG_THEME_COLOR`, or `PRIMARY_COLOR`.
- `GET /api/app/icon-{180,192,512}.png` and `/api/app/icon-maskable-512.png`:
  the image at `APP_ICON_PATH`, resized. By default this is the bundled
  INTellect logo (`api/app/assets/brand/app-icon.png`).

To use your own icon, put a square PNG (512×512 or larger, no transparency)
where the API can read it, for example in a mounted volume, and set
`APP_ICON_PATH` to its path. Android may crop the icon to a circle. To keep
your artwork intact, also provide `<name>-maskable.png` next to it, with the
important part inside the central 80% circle. Without that file, the API
shrinks the icon to 80% and fills the margin with the color of its top-left
pixel. Set `APP_ICON_PATH=` (empty) to get a monogram instead: the first
letter of the name on the theme color.

The browser-tab favicon is separate. It is `/favicon.ico` from the web app
(the same INTellect logo) unless `SITE_FAVICON_URL` is set.

Phones keep the icon they downloaded when the app was installed. After a
rebrand, users must remove the shortcut and add it again to get the new
icon. This only works when the API is on the same origin as the site, under
`/api` (the default setup).

### Designing the wordmark (`SITE_NAME_STYLE`)

`SITE_NAME_STYLE` makes the site name in the navbar render as styled segments —
each with its own text, font, color, and bold/italic — instead of plain text.
The value is a JSON array, which is awkward to write by hand, so the admin
dashboard ships a visual builder for it.

**In the dashboard:** sign in as an admin and open **Config → Branding →
Wordmark Builder**. Add a segment per styled piece of the name (e.g. `Lect` +
`ern`), pick a font and color, toggle bold/italic, and watch the live preview.
The builder generates the exact line to set:

```dotenv
SITE_NAME_STYLE=[{"text":"Lect","font":"Inter","color":"#7c3aed","bold":true,"italic":false},{"text":"ern","font":"Inter","color":null,"bold":true,"italic":false}]
```

Copy it with the **Copy to Clipboard** button, paste it into your `.env`
(replacing any existing `SITE_NAME_STYLE` line), and restart the stack
(`docker compose up -d`) to apply it. Notes:

- The whole admin Config screen is **read-only** — it reflects what's in the
  environment and can't write it back, so applying a wordmark always means
  editing `.env` and restarting. The builder only produces the value for you.
- Each segment's `font` must be one of the fonts the builder offers (Inter,
  Poppins, Playfair Display, …); the public site auto-loads the
  Google Fonts for whichever ones the wordmark uses. A `color` of `null` (or an
  omitted color) inherits the default gradient.
- Don't wrap the value in quotes — both Docker Compose and the API read the raw
  JSON as-is. If the JSON is malformed, the site silently falls back to plain
  `SITE_NAME`.

Fill in the legal/GDPR block (`LEGAL_NAME`, `CONTACT_EMAIL`, `DPO_EMAIL`, …) to
populate the legal-notice and privacy pages.

---

## Tuning uploads and file safety

- **Bigger files** — raise the relevant per-category cap
  (`MAX_VIDEO_SIZE_MB`, `MAX_DOCUMENT_SIZE_MB`, …). `MAX_FILE_SIZE_MB` is the
  fallback for MIME types without a category. The client fetches the per-MIME
  limits dynamically from the backend configuration.
- **Restrict file types** — `ALLOWED_EXTENSIONS=.pdf,.docx` and/or
  `ALLOWED_MIME_TYPES`. Empty = allow everything.
- **Smaller thumbnails** — shrink `THUMBNAIL_SIZE_PX` or lower
  `THUMBNAIL_QUALITY`.
- **Malware policy** — `MALWAREBAZAAR_FAIL_CLOSED=true` rejects uploads when the
  MalwareBazaar API is unreachable; `false` lets YARA stay the gate. New YARA
  rules apply to every upload made after the workers restart, including files
  that are already stored; existing materials are not scanned again.
  `MALWARE_SCAN_ENABLED=false` turns off both YARA and MalwareBazaar;
  files accepted while it is off are not scanned later.

---

## Scaling for load

Throughput for uploads is `replicas × max-jobs` per queue. Small files go to the
fast queue, large/video files to the slow queue:

```dotenv
WORKER_FAST_REPLICAS=4
WORKER_FAST_MAX_JOBS=4
WORKER_SLOW_REPLICAS=2
WORKER_SLOW_MAX_JOBS=2
```

Replica counts are read from `WORKER_FAST_REPLICAS` / `WORKER_SLOW_REPLICAS` in
`.env`. Keep slow-queue concurrency modest — large video files are CPU- and
memory-hungry, and the per-service resource limits in the compose file assume that.

---

## Observability

- **Metrics** — Prometheus scrapes `GET /metrics` on the API. It covers every worker,
  each with its own `worker` label (the container ID). Nginx does not expose it: scrape
  `127.0.0.1:8000` on the host, or `api:8000` from the Compose network. Inside a private network you
  can leave it open; otherwise set `METRICS_TOKEN` and send it as
  `Authorization: Bearer <value>`. Secrets are not accepted in query strings.
- **Tracing** — point `OTEL_ENDPOINT` at your OTLP collector (e.g.
  `localhost:4317`) to export OpenTelemetry traces. Empty disables it.
- **Health** — `GET /api/health` needs no authentication. It answers `503` when the
  database, Redis or the job queue client is unavailable, and names which one.

---

## Where to go next

- [Environment Variables Reference](environment-variables.md) — every variable,
  with defaults.
- [Installation & Deployment](setup.md) — getting the stack running in dev and
  prod.

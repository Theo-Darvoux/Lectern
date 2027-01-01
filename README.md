# Lectern

Collaborative course-materials platform. Students and staff upload, browse, annotate, and collaboratively review documents through a pull-request workflow.

## Stack

| Layer | Technology |
|---|---|
| API | FastAPI · SQLAlchemy async · PostgreSQL · Redis/ARQ · Alembic |
| MCP | Official Python SDK · stateless Streamable HTTP · hosted in FastAPI |
| Frontend | Next.js 16 · React 19 · TypeScript · Tailwind v4 · shadcn/ui |
| Storage | Cloudflare R2 (S3-compatible) with CAS deduplication |
| Search | MeiliSearch |
| Document editing | EuroOffice |
| File safety | YARA · MalwareBazaar · pikepdf |
| Background jobs | ARQ : fast queue (images/text) and slow queue (video/PDF) |

## Prerequisites

- **Docker Engine ≥ 24** with the **Compose v2 plugin** (`docker compose version` should print `v2.24.4+`)
- **4 GB RAM** minimum (8 GB recommended for video processing)
- **Ports 80** (and 443 if you terminate TLS at the host) available on the machine
- **S3-compatible object storage** — Cloudflare R2, AWS S3, or a self-hosted backend (SeaweedFS is started automatically in dev via Docker Compose)
- A domain name and reverse proxy (nginx, Caddy…) for production; the included `infra/` configs provide a starting point

## Quick start

```bash
cp .env.example .env      # works as is for dev

docker compose up         # dev: compose.yaml alone
```

The app is available at `http://localhost` (Nginx on port 80). SeaweedFS (local S3 storage) is started automatically in dev.

For production, pull the images built by CI and start the production overlay
(see [docs/setup.md : Option B](docs/setup.md#option-b--production-deployment)):

```bash
docker compose -f compose.yaml -f compose.prod.yaml pull
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

For a full local dev setup (running components individually, seeding the database, env var reference), see [docs/setup.md](docs/setup.md).

## Documentation

| Doc | What it covers |
|---|---|
| [docs/setup.md](docs/setup.md) | Installation & deployment — dev, production, and bare-metal |
| [docs/mcp.md](docs/mcp.md) | End-user guide — connect Claude, Vibe, and other MCP clients |
| [docs/mcp-technical.md](docs/mcp-technical.md) | MCP administrator/contributor reference — OAuth, tools, PR proposals, files, and security |
| [docs/configuration.md](docs/configuration.md) | How to configure the app: auth, storage, branding, limits, scaling |
| [docs/environment-variables.md](docs/environment-variables.md) | Complete `.env` reference with defaults |
| [docs/upload-pipeline.md](docs/upload-pipeline.md) | File upload flow: tus → CAS → scanner → ARQ |
| [docs/pull-requests.md](docs/pull-requests.md) | Collaborative PR workflow for material changes |
| [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) | Where code goes, coding rules, checks to run |
| [docs/adr/](docs/adr/) | Architecture Decision Records |

## Project layout

```
api/                  FastAPI backend, workers, migrations, hosted MCP (app/mcp)
web/                  Next.js frontend
worker/               Cloudflare Worker (HMAC-signed file and branding delivery)
infra/                Nginx configs, Docker init scripts
compose.yaml          Service definitions, ready for dev (SeaweedFS, hot reload, source mounts)
compose.prod.yaml     Prod overlay, explicit (prebuilt images, gunicorn, resource limits)
```

## Contributing

To change the code, read [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md): where each file goes, the rules, and the checks to run.

All changes to materials and directories go through the pull-request workflow, see [docs/pull-requests.md](docs/pull-requests.md).

# INTellect MCP server

INTellect exposes a first-party Model Context Protocol server inside its FastAPI
application. It uses the official Python MCP SDK and Streamable HTTP at:

```text
/api/mcp/
```

There is no separate process, binary, or stdio installation. The implementation
lives in `api/app/mcp/` and uses the same authentication, services, transactions,
and pull-request workflow as the rest of the API.

## Run the server

Install and start the API normally; the MCP dependency is included in
`api/pyproject.toml` and `api/uv.lock`:

```bash
cd api
uv sync
uv run --env-file ../.env uvicorn app.main:app --reload --port 8000
```

The endpoint uses JSON responses and `stateless_http=True`. Every POST is
self-contained, so requests can be handled by different Gunicorn workers without
sticky-session configuration. The host application still runs the SDK session
manager in its lifespan, as required by the SDK.

Both the handshake-era `2025-11-25` transport and the handshake-free
`2026-07-28` transport are supported. Modern clients carry protocol version and
capabilities in `params._meta` and mirror the method/name in `MCP-Method` and
`MCP-Name`; they do not need `initialize` or a session identifier.

## Connect a client

Configure the client with the endpoint URL and an INTellect access token. A
typical remote-server entry looks like this; field names vary between MCP hosts:

```json
{
  "mcpServers": {
    "intellect": {
      "url": "https://intellect.example.org/api/mcp/",
      "headers": {
        "Authorization": "Bearer replace-with-a-user-access-token"
      }
    }
  }
}
```

For local development:

| API access | MCP URL |
|---|---|
| Docker stack through Nginx | `http://localhost/api/mcp/` |
| Bare-metal API directly | `http://127.0.0.1:8000/api/mcp/` |

Use HTTPS for every remote instance. Keep real tokens out of Git and shared
client configuration.

## Authentication and identity

- The bearer credential is the **current user's normal INTellect access JWT**.
  There is no shared server token and no caller-supplied author identity.
- Every HTTP request is validated independently: token type, expiry, JTI
  blacklist, session revocation, user existence, credential generation, guest
  policy, and pending-account status.
- The transport is stateless and returns no `Mcp-Session-Id`. A client does not
  need session affinity, but it must send a valid token on every request.
- INTellect does not become an OAuth authorization server through this endpoint.
  Login, token issuance, and refresh remain in the normal authentication flow.
- Guests keep the read permissions of the corresponding HTTP endpoints. They
  cannot use PR tools or any write tool. Unonboarded accounts cannot write, and
  pending accounts are rejected during authentication.

## Tools

| Name | Purpose | Write |
|---|---|---|
| `search` | Search materials and directories with filters and pagination | No |
| `browse` | Browse the root or resolve a slash-separated path | No |
| `get_material` | Read current material metadata and version information | No |
| `get_material_text` | Return `{content, truncated}` for supported text | No |
| `create_pull_request` | Submit a batch of modification operations as a PR | Yes |
| `list_pull_requests` | List and filter PRs; returns `items`, `total`, `page`, `limit` | No |
| `get_pull_request` | Read one PR with anonymous-authorship projection | No |
| `get_pull_request_diff` | Read the existing file-change summary | No |
| `get_pull_request_preview` | Get an authorized presigned file preview | No |
| `cancel_pull_request` | Cancel an open PR owned by the caller | Yes |

Read tools have `readOnlyHint=true`. Creation and cancellation have explicit
non-read-only annotations. The server does **not** register approve, reject,
revert, direct-apply, account, or administration tools.

Two resource templates are also available:

- `intellect://materials/{material_id}` returns material metadata as JSON.
- `intellect://materials/{material_id}/text` returns text and its truncation
  state as JSON.

## Pull-request operations

`create_pull_request` accepts the existing `PullRequestCreate` discriminated
union, covering all seven forward operations:

- `create_material`
- `edit_material`
- `delete_material`
- `create_directory`
- `edit_directory`
- `delete_directory`
- `move_item`

Temporary `$…` references, inline attachments, anonymous submissions, role
limits, open-PR quotas, and file claims use the existing server-side validation.
MCP submissions always pass `allow_auto_approve=False`: even a moderator whose
account has `auto_approve=True` creates an open proposal, not an applied change.
Approval and rejection remain moderator operations outside MCP.

### Stage files before referencing them

The MCP tools accept file **references**, not file bytes. Do not add base64
content to an operation. Use the existing upload APIs with the same user token:

1. Upload through `POST /api/upload`, presigned multipart, TUS, or the appropriate
   specialized text/QCM staging endpoint.
2. Poll `GET /api/upload/status/{file_key}` with the quarantine key until the
   status is `clean`.
3. Read the final metadata from `result`: map `file_key`, `file_name`, `size` to
   `file_size`, and `mime_type` to `file_mime_type`. Do not submit the quarantine
   key as the PR `file_key`.
4. For an `edit_material` file replacement, read the current
   `current_version_info.version_lock` with `get_material` and send that exact
   integer as `version_lock`.
5. Call `create_pull_request` with the staged references.

```json
{
  "title": "Add the corrected course notes",
  "operations": [
    {
      "op": "create_material",
      "directory_id": "00000000-0000-0000-0000-000000000000",
      "title": "Corrected notes",
      "type": "document",
      "file_key": "cas/verified-key-from-upload-status",
      "file_name": "notes.pdf",
      "file_size": 12345,
      "file_mime_type": "application/pdf"
    }
  ]
}
```

`content_sha256` is optional. Omit it unless the server returned an authoritative
sanitized-content hash; never substitute the original upload hash or derive it
from the CAS key. Ownership, clean-scan state, CAS references, object existence,
single-open-PR claims, and version locks are rechecked by the PR service. Staged
files retain their existing roughly 48-hour lifetime.

## HTTP and deployment safety

| Setting | Default | Meaning |
|---|---|---|
| `MCP_ENABLED` | `true` | Mount the endpoint and run its SDK manager |
| `MCP_ALLOWED_HOSTS` | derived | Comma-separated allowed `Host` values; explicit values replace the derived list |
| `MCP_ALLOWED_ORIGINS` | derived | Comma-separated allowed `Origin` values; explicit values replace the derived list |

Development defaults allow loopback and the configured frontend. Production
fails closed when the public host is not allowed. Set the public API host and,
for browser clients, the exact frontend origin, for example:

```bash
MCP_ALLOWED_HOSTS=intellect.example.org
MCP_ALLOWED_ORIGINS=https://app.example.org
```

Native clients commonly omit `Origin`. Browser clients need both the transport
allowlist and CORS permission. If `CORS_ALLOWED_HEADERS` is customized, retain
`Authorization`, `Content-Type`, `Accept`, `MCP-Protocol-Version`, `MCP-Method`,
and `MCP-Name`; the default also includes `Mcp-Session-Id` and `Last-Event-ID`
for compatible clients.

Additional boundaries:

- MCP JSON bodies and ordinary PR HTTP bodies share the 1 MiB application limit.
  File transfer stays on the upload routes with their own streaming limits.
- Text reads retain the existing 10 MiB decompressed-text cap and return
  `truncated: true` beyond it.
- Browse paths reject null bytes and `.`/`..` segments and are limited to 500
  UTF-8 bytes. Other argument validation follows the FastAPI/Pydantic schemas.
- Published tool schemas and raw arguments reject unknown fields with
  `additionalProperties: false`; explicitly open metadata maps remain open.
- Expected domain failures become model-readable tool errors without bearer
  tokens, request headers, or stack traces.

## Development and verification

The adapter is split into authentication (`auth.py`), transaction/request
helpers (`runtime.py`), the tool catalog (`tools.py`), strict argument validation
(`validation.py`), and server construction (`server.py`). Shared domain behavior
remains in the existing services and schemas.

```bash
cd api
uv run ruff check app/mcp tests/test_mcp.py
uv run mypy app/mcp
uv run pytest tests/test_mcp.py
```

`tests/test_mcp.py` exercises real JSON-RPC requests over ASGI with isolated
SQLite data and mocked Redis/external services. Coverage includes the complete
catalog, all seven operations, staff auto-approval refusal, member anonymity,
author-only cancellation, guest/onboarding/pending restrictions, file ownership
and version locks, Host/Origin rejection, stateless requests, guest projections,
text reading, resources, search rate limiting, unknown-argument rejection, and
modern `2026-07-28` tool calls.

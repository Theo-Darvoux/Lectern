# INTellect MCP technical reference

This document is for INTellect administrators and contributors. To connect
Claude, Vibe, or another client, follow the [end-user guide](mcp.md).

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

The MCP resource URL is `https://intellect.example.org/api/mcp/` (use the real
public origin). For interactive clients, OAuth 2.0 authorization code with PKCE
is the default and recommended connection method when `MCP_OAUTH_ENABLED=true`.
The existing static bearer-token setup remains supported as an alternative for
clients that cannot use OAuth. This client preference does not change the
server-side default: OAuth must still be enabled explicitly.

### OAuth 2.0 authorization code + PKCE

The client discovers the protected-resource metadata at
`/.well-known/oauth-protected-resource/api/mcp/`, then the authorization-server
metadata at `/.well-known/oauth-authorization-server/api/auth/mcp`. It registers
a public client, opens the authorization endpoint, and approves or denies the
request on the INTellect consent page at `/mcp/authorize`.

```text
MCP client -> metadata -> dynamic registration -> /api/auth/mcp/authorize
           -> INTellect login/consent -> loopback callback with code + state
           -> /api/auth/mcp/token with the PKCE verifier -> /api/mcp/
```

Only public clients (`token_endpoint_auth_method=none`) are accepted. PKCE S256
is mandatory, the only scope is `mcp`, and redirect URIs must use HTTPS or an
HTTP loopback address (`localhost`, `127.0.0.1` or `::1`). Registered redirect
URIs cannot contain an `iss` query parameter; the server emits exactly one
RFC 9207 `iss` value on authorization responses. Authorization
transactions last 10 minutes and authorization codes last 5 minutes; both are
single-use. Consent introspection and decision use
`POST /api/auth/mcp/transaction/introspect` and
`POST /api/auth/mcp/transaction/decision`, with the transaction ID in the JSON
body rather than the URL. The authorization endpoint sets an HttpOnly, Secure,
SameSite=Strict cookie specific to that transaction, containing an HMAC of the
transaction ID. Concurrent tabs therefore keep independent proofs; completing
one flow clears only its own cookie. Both consent routes require the matching
proof, so a leaked ID alone cannot be used from another browser. Session
credentials, the client, redirect URI, scopes and resource are revalidated
before the transaction is consumed. The normal INTellect JWT is sent only in
the consent request's `Authorization` header, never in a URL.

Dynamic client records are limited to 4096 bytes. Their TTL covers the longer
of the first-party and OAuth refresh lifetimes plus the transaction/code
window; successful approval, code exchange and refresh renew active records,
while idle records expire. Pending transactions store only the client ID, not
a second copy of the client, and are also limited to 4096 bytes. Registration is limited to 5 requests per
minute per source IP and 100 per hour globally; authorization is limited to 30
per minute per source IP and 1000 per minute globally. Authorization errors and
denials include the RFC 9207 `iss` parameter. A token-request `resource` that
differs from the canonical MCP resource is rejected with `invalid_target` for
both authorization-code and refresh-token grants.

OAuth access and refresh tokens have dedicated `mcp_oauth_access` and
`mcp_oauth_refresh` types. They are valid for this MCP resource only and are
rejected by the ordinary INTellect API authentication dependencies.

### Static bearer token (alternative)

For clients that cannot use OAuth, a typical static remote-server entry looks
like this; field names vary between MCP hosts:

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

- Every HTTP request is validated independently: token type, expiry, JTI
  blacklist, session revocation, user existence, credential generation, guest
  policy, and pending-account status. There is no shared server token and no
  caller-supplied author identity.
- OAuth grants are bound to the registered client, exact redirect URI, PKCE
  challenge, `mcp` scope, canonical resource, INTellect user, session ID and
  credential generation. Access tokens default to one hour. Refresh tokens
  rotate under a per-grant lock, cannot expand scopes, and never outlive the
  first-party refresh session or the configured maximum lifetime.
- Authorization codes are consumed only after INTellect session validation, so
  an invalid or temporarily revoked session does not burn a valid code.
- Concurrent requests and retries within 30 seconds receive the same successor
  token pair. Session validity, grant revocation and both expiry timestamps are
  rechecked after acquiring the rotation lock. Reusing a consumed refresh token
  after that idempotency window revokes the whole OAuth grant. The `/api/auth/mcp/revoke` endpoint also
  revokes the grant, and first-party logout, session revocation or
  credential-generation changes invalidate its tokens.
- OAuth consent requires an authenticated, onboarded, non-guest INTellect user
  and proof that the access and refresh credentials belong to the same session.
  Guests keep their read-only permissions with a static JWT but cannot approve
  an OAuth grant. Unonboarded accounts cannot write, and pending accounts are
  rejected during authentication.
- The transport is stateless and returns no `Mcp-Session-Id`. A client does not
  need session affinity, but it must send a valid token on every request.
- Redis holds size-bounded dynamic clients, short-lived transactions/codes,
  30-second rotation results and revocation markers so multiple API workers
  share the same state. Production Redis must be persistent and must not be
  flushed while tokens are live: flushing it can remove replay and revocation
  evidence until those tokens expire.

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
| `init_multipart_upload` | Create an owned upload and pre-signed part URLs | Yes |
| `resume_multipart_upload` | Refresh part URLs and return stored ETags | Yes |
| `complete_multipart_upload` | Verify and complete an owned multipart upload | Yes |
| `abort_multipart_upload` | Cancel an owned upload and release its lifecycle state | Yes |
| `get_upload_status` | Poll status and the final clean CAS key | No |
| `stage_qcm` | Validate and stage inline or uploaded QCM JSON | Yes |
| `import_moodle_xml` | Parse and stage Moodle XML as QCM | Yes |
| `export_moodle_xml` | Generate bounded Moodle XML for a current QCM | No |
| `get_qcm_limits` | Read structural and MCP payload limits | No |
| `get_material_download_url` | Sign the current file and record its download | Audit |
| `get_material_version_download_url` | Sign an explicit version and record its download | Audit |
| `get_directory_download_urls` | Sign each file in a bounded directory tree | No |
| `list_material_versions` | List paginated version metadata with `is_current` | No |
| `get_material_version` | Read one explicit version | No |
| `get_material_version_text` | Read bounded text from an explicit version | No |
| `list_material_attachments` | List direct child documents with pagination | No |

Read tools have `readOnlyHint=true`. Creation, upload lifecycle and cancellation
have explicit non-read-only annotations. Download/export tools are marked as
non-idempotent where they consume budget, sign content or write download audit
state. The server does **not** register approve, reject, revert, direct-apply,
account, or administration tools.

Two resource templates are also available:

- `intellect://materials/{material_id}` returns material metadata as JSON.
- `intellect://materials/{material_id}/text` returns text and its truncation
  state as JSON.

Every authenticated MCP POST consumes a per-account budget of 120 requests per
minute (300 in development) and a per-source budget of 600 per minute (1000 in
development) before the request body is parsed. Exceeding either budget returns
HTTP 429 with `Retry-After: 60`. Redis command, ACL, connection and response
conversion failures return HTTP 503 with `Retry-After: 5`; requests fail closed
rather than bypassing both budgets. The SDK's 1 MiB body limit runs inside this
authenticated/budgeted stack, including for declared and chunked body sizes.
The modern `subscriptions/listen` method is disabled: the application has no cross-worker subscription event publisher, so
the SDK's default in-process bus is not exposed.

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
Entity references must be canonical UUIDs or declared `$…` references matching
the published temp-ID pattern; arbitrary strings are rejected by both the JSON
Schema and Pydantic layers and are never converted into SSE topics. MCP operation
models are converted back to JSON-compatible dictionaries before validation, so
nested metadata receives the same Unicode cleaning and depth/node/container
budgets as ordinary HTTP input. Every role is limited to 50 attachments per
material and 200 distinct file keys per PR. Object-existence checks have a
shared limit of 10 per event loop and a distributed Redis limit of 10 across
production workers; all checks settle before an error is propagated.
MCP submissions always pass `allow_auto_approve=False`: even a moderator whose
account has `auto_approve=True` creates an open proposal, not an applied change.
Approval and rejection remain moderator operations outside MCP.

### Upload data plane and file references

Binary file bytes do not pass through MCP JSON-RPC. The upload tools are a
JSON control plane around the existing presigned-multipart application logic;
the client sends bytes directly to storage:

1. `init_multipart_upload` validates the filename, MIME type, size and admission
   limits, creates the owned upload row and returns pre-signed part URLs.
2. The client `PUT`s each part to its URL and retains its `PartNumber` and
   `ETag`. `resume_multipart_upload` returns fresh URLs and stored ETags after
   an interruption; `abort_multipart_upload` cancels the owned lifecycle.
3. `complete_multipart_upload` validates the complete manifest, completes the
   storage upload, rechecks authoritative size/MIME metadata and enqueues the
   normal security processing pipeline.
4. `get_upload_status` polls the authoritative upload row. When the status is
   `clean`, map `result.file_key`, `file_name`, `size` and `mime_type` to the PR
   fields `file_key`, `file_name`, `file_size` and `file_mime_type`. Never submit
   the quarantine key as the PR file key.
5. For an `edit_material` file replacement, read the current
   `current_version_info.version_lock` with `get_material` and send that exact
   integer as `version_lock`. Then call `create_pull_request` with the staged
   references.

Parts are normally 8 MiB. A single final part may be smaller than 5 MiB, which
allows small MCP uploads without inlining them; non-final parts retain the
storage provider's minimum-size rules. Per-MIME upload limits still apply.
This flow requires `ENABLE_PRESIGNED_MULTIPART=true` (the default). Browser
clients also need bucket CORS rules for their direct `PUT`/`GET` requests and
must be able to read the `ETag` response header; native clients do not use CORS.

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

For `stage_qcm` and `import_moodle_xml`, a supplied `file_key` is read only when
an `Upload` row proves all of the following: it belongs to the authenticated
user, its `final_key` exactly matches the supplied key, and its status is
`clean`. The object read is bounded to the applicable limit plus one byte;
foreign, pending, failed and oversized objects are rejected before staging.
Inline arguments and file-based arguments are mutually exclusive.

### QCM, Moodle XML, downloads and document history

- `stage_qcm` accepts inline QCM JSON up to 700 KiB or an owned clean upload up
  to the normal 20 MiB QCM limit. `import_moodle_xml` accepts inline XML up to
  600 KiB or an owned clean `.xml` upload up to 10 MiB. The parser supports the
  existing `multichoice`, `multiple` and `truefalse` question types and returns
  `skipped_questions`/`skipped_images`; normal QCM validation and staging quotas
  still apply. Browser-style optional image re-encoding is not performed by the
  MCP importer.
- `export_moodle_xml` reads the current QCM version, generates XML with the
  existing generator and returns `filename`, `mime_type`, `content` and `size`.
  Responses above 4 MiB are rejected rather than truncated.
- `get_material_download_url` and `get_material_version_download_url` reuse the
  material route behavior with explicit authentication and download budgets.
  Current-file downloads retain the existing counter increment and audit row;
  version-pinned downloads retain their audit row without incrementing the
  current-file counter. The returned URL expires and the client saves the
  response locally.
- `get_directory_download_urls` reuses the directory entry builder and its
  500-file/500-MiB safety limits. It returns relative paths and one signed URL
  per file so a client can recreate a local archive without streaming ZIP bytes
  through JSON-RPC.
- `list_material_versions`, `get_material_version` and
  `get_material_version_text` expose live `MaterialVersion` rows, newest first
  with pagination where applicable, plus the existing member/guest projections.
  Text reads retain the 10 MiB decompressed cap and `truncated` flag. This is
  version history, not an immutable audit log.
- `list_material_attachments` exposes direct child materials. Attachment
  creation, editing and deletion use the existing `create_pull_request`
  operations (`parent_material_id`, inline `attachments`, `edit_material` and
  `delete_material`), so no direct mutation bypasses review. Restoring an older
  file follows the same proposal path: download it, upload it again, then submit
  `edit_material` with the new clean key and current `version_lock`.

The document adapters invoke authentication, rate limiters and transaction
boundaries explicitly because direct Python calls do not run FastAPI `Depends`
injection. They use the same managed `get_db` commit/rollback and post-commit
callbacks as the HTTP routes.

## HTTP and deployment safety

| Setting | Default | Meaning |
|---|---|---|
| `MCP_ENABLED` | `true` | Mount the endpoint and run its SDK manager |
| `MCP_ALLOWED_HOSTS` | derived | Comma-separated allowed `Host` values; explicit values replace the derived list |
| `MCP_ALLOWED_ORIGINS` | derived | Comma-separated allowed `Origin` values; explicit values replace the derived list |
| `MCP_OAUTH_ENABLED` | `false` | Enable OAuth discovery, dynamic public clients, consent, token, refresh and revocation routes |
| `MCP_PUBLIC_ORIGIN` | derived in development | Canonical HTTPS API origin used in metadata; required, path-free and on the `FRONTEND_URL` HTTPS hostname when OAuth is enabled outside development |
| `MCP_OAUTH_ACCESS_TOKEN_EXPIRE_SECONDS` | `3600` | OAuth access-token lifetime, bounded by the grant expiry (300–86400) |
| `MCP_OAUTH_REFRESH_TOKEN_EXPIRE_SECONDS` | `2592000` | Maximum OAuth refresh lifetime, also bounded by the first-party session (3600–7776000) |

Development defaults allow loopback and the configured frontend. Production
fails closed when the public host is not allowed. Set the public API host and,
for browser clients, the exact frontend origin, for example:

```bash
FRONTEND_URL=https://intellect.example.org
MCP_ALLOWED_HOSTS=intellect.example.org
MCP_ALLOWED_ORIGINS=https://intellect.example.org
MCP_OAUTH_ENABLED=true
MCP_PUBLIC_ORIGIN=https://intellect.example.org
```

Outside development, OAuth requires `FRONTEND_URL` and `MCP_PUBLIC_ORIGIN` to
use the same HTTPS hostname. This keeps the Strict consent and first-party
refresh cookies same-site; cross-site credentialed consent is deliberately not
supported. Different ports on that hostname are allowed.

The checked-in Nginx templates proxy both root `/.well-known/oauth-*` families
to FastAPI and omit query strings from access logs. A custom reverse proxy must
do the same; otherwise discovery reaches the frontend or OAuth `state`, codes
and transaction identifiers can leak into logs.

Native clients commonly omit `Origin`. Browser clients need both the transport
allowlist and CORS permission. If `CORS_ALLOWED_HEADERS` is customized, retain
`Authorization`, `Content-Type`, `Accept`, `MCP-Protocol-Version`, `MCP-Method`,
and `MCP-Name`; the default also includes `Mcp-Session-Id` and `Last-Event-ID`
for compatible clients.

Additional boundaries:

- MCP JSON bodies and ordinary PR HTTP bodies each have a 1 MiB application
  limit. MCP is exempt from the generic pre-authentication middleware and uses
  the SDK limit inside its authenticated/budgeted stack. Binary upload and
  download bytes use pre-signed storage URLs and storage streaming limits, not
  JSON-RPC bodies; only their control messages use MCP.
- Text reads retain the existing 10 MiB decompressed-text cap and return
  `truncated: true` beyond it.
- Browse paths reject null bytes and `.`/`..` segments and are limited to 500
  UTF-8 bytes. Other argument validation follows the FastAPI/Pydantic schemas.
- Published tool schemas and raw arguments reject unknown fields with
  `additionalProperties: false`; explicitly open metadata maps remain open.
  Modern `2026-07-28` validation errors include `resultType: complete`; legacy
  response shapes are unchanged.
- Expected domain failures become model-readable tool errors without bearer
  tokens, request headers, or stack traces.

## Development and verification

The adapter is split into authentication (`auth.py`), OAuth provider
(`oauth.py`), HTTP OAuth routes (`routers/mcp_oauth.py`), transaction/request
helpers (`runtime.py`), the base tool catalog (`tools.py`), document tools
(`document_tools.py`), strict argument validation (`validation.py`), transport
budgets (`rate_limit.py`), and server construction (`server.py`). Shared domain
behavior remains in the existing services and schemas.

```bash
cd api
uv run ruff check app/mcp app/routers/mcp_oauth.py app/routers/upload/presigned.py tests/test_mcp.py tests/test_mcp_oauth.py tests/test_mcp_documents.py
uv run mypy app/mcp app/routers/mcp_oauth.py app/routers/upload/presigned.py
uv run pytest tests/test_mcp.py tests/test_mcp_oauth.py tests/test_mcp_documents.py
```

`tests/test_mcp.py` exercises real JSON-RPC requests over ASGI with isolated
SQLite data and mocked Redis/external services. Coverage includes the complete
catalog, all seven operations, staff auto-approval refusal, member anonymity,
author-only cancellation, guest/onboarding/pending restrictions, file ownership
and version locks, Host/Origin rejection, stateless requests, guest projections,
text reading, resources, transport and search rate limiting, metadata
sanitization, forged-topic rejection, unknown-argument rejection, disabled
subscriptions, full-stack body-limit ordering, Redis failure handling, explicit
operation-ID schemas, and modern `2026-07-28` tool calls and error shapes.

`tests/test_mcp_documents.py` exercises real JSON-RPC document calls with
isolated database rows and simulated storage/Redis. It covers multipart
initialization, resume, single-part completion and abort, upload ownership, QCM
staging/import/export, current and version download URLs and audit behavior,
directory URLs, version pagination/text, attachments and guest projections.

`tests/test_mcp_oauth.py` covers metadata, client registration restrictions and
global/per-source rate limits, concurrent browser cookie jars, browser-bound
consent approval/denial, decision-time revalidation, PKCE and single-use codes,
non-consumption after invalid sessions, token-type isolation, empty/mismatched
resources, client-lifetime renewal, bounded Redis records, refresh expiry during
lock waits, concurrent rotation and replay revocation, grant revocation, legacy
JWT compatibility, a complete flow driven by the MCP SDK's own OAuth client, and
an OAuth-authenticated `get_qcm_limits` domain call.

These suites use in-memory SQLite, stateful fake Redis implementations and
simulated storage. Real multi-worker Redis coordination, Redis exhaustion,
S3/SeaweedFS behavior and storage outages remain deployment integration checks;
no such live test or production deployment is claimed here.

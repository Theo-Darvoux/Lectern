# Connect INTellect to an MCP client

This guide is for end users who want to use INTellect and its document
workflows from Claude, Vibe, or another MCP-compatible client. You do not need
to install or configure the INTellect server yourself.

Administrators and contributors can find the OAuth implementation, tool schemas,
file-staging rules, and deployment settings in the
[MCP technical reference](mcp-technical.md).

## Before you start

You need:

- an INTellect account that can sign in and has completed onboarding;
- a client that supports remote MCP over Streamable HTTP and OAuth 2.0 with
  PKCE;
- a browser for the INTellect sign-in and consent step.

Use this server URL:

```text
https://intellect.clubcode.fr/api/mcp/
```

For another INTellect installation, replace `https://intellect.clubcode.fr`
with its public origin. Keep `/api/mcp/` and the trailing slash.

**OAuth is the default and recommended connection method.** The client opens
the INTellect sign-in and consent page and stores the resulting tokens itself.
Never paste your INTellect password, JWT, or bearer token into a conversation or
shared configuration. A static bearer token is only a fallback for clients that
cannot use OAuth; ask your INTellect administrator for the supported procedure.

If a client asks for a scope, enter `mcp`.

## Add INTellect to Claude Desktop

Claude Desktop adds remote MCP servers as custom connectors. Menu names can vary
between Claude versions and plans.

1. Open **Customize → Connectors** (or **Settings → Connectors**).
2. Select **Add custom connector**.
3. Enter the server URL above and continue.
4. Name the connector `INTellect`.
5. Under **Sign-in method**, select **OAuth**.
6. Complete the INTellect sign-in and approve access in your browser.
7. Return to Claude and start a new conversation. Enable the INTellect connector
   if Claude asks you to choose connectors.

If Claude asks for **Your own OAuth client** or a client secret, do not invent
or paste credentials. INTellect supports dynamic public-client registration
with PKCE; ask your administrator whether your Claude version supports that
flow.

See the official
[Claude custom-connector guide](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

## Add INTellect to Claude Code

Run these commands in a terminal, not in the Claude conversation:

```bash
claude mcp add --transport http intellect https://intellect.clubcode.fr/api/mcp/
claude mcp login intellect
```

The `login` command starts the browser OAuth flow. If the `add` command already
opened the browser and the connection is active, you do not need to repeat the
login. Start a new Claude Code session after signing in.

See the official
[Claude Code MCP guide](https://docs.anthropic.com/en/docs/claude-code/mcp).

## Add INTellect to Vibe Desktop

Vibe Desktop reads user-configured MCP servers from `~/.vibe/config.toml` on
macOS and Linux, or `%USERPROFILE%\.vibe\config.toml` on Windows. Edit that file
with a text editor. The Desktop **Connectors** page is not where these
`config.toml` servers are added.

If an `intellect` server already exists, edit its block instead of adding a
duplicate. Otherwise, append this block while preserving your other settings:

```toml
[[mcp_servers]]
name = "intellect"
transport = "streamable-http"
url = "https://intellect.clubcode.fr/api/mcp/"

[mcp_servers.auth]
type = "oauth"
scopes = ["mcp"]
```

Save the file and open a **new** Vibe Desktop session. Existing sessions keep
their previous tool snapshot. Follow the browser sign-in and consent prompt if
one appears.

When available, **Settings → MCP servers** shows server status and switches for
Work. Adding, editing, and removing servers still happens in `config.toml`;
Code sessions ignore the Work switches.

If Desktop shows **Needs sign-in** but does not offer a browser flow, fully quit
and reopen Vibe Desktop, then open a new session. If you also use Vibe CLI on
the same machine, you can perform the initial sign-in with the command in the
next section: CLI and Desktop share the same `~/.vibe` configuration and
credential store. Otherwise, ask your administrator for the sign-in method
supported by your Desktop deployment. Do not work around the prompt by pasting
a token into `config.toml`.

## Add INTellect to Vibe CLI

For Vibe used in a terminal, run:

```bash
vibe mcp add intellect \
  --url https://intellect.clubcode.fr/api/mcp/ \
  --transport streamable-http \
  --scope mcp
```

Vibe opens a browser for the INTellect sign-in and consent step. Start a new
Vibe session afterwards. If Vibe runs on a remote machine over SSH, the OAuth
callback must be able to reach that machine; follow the callback-port forwarding
instructions in the official guide.

See the official
[Vibe MCP server guide](https://docs.mistral.ai/vibe/code/cli/mcp-servers).

## Add INTellect to another client

Use these values in the client's remote MCP or custom connector settings:

| Setting | Value |
|---|---|
| Name | `intellect` |
| Transport | Streamable HTTP, or HTTP when that is the client's label |
| URL | `https://intellect.clubcode.fr/api/mcp/` |
| Authentication | OAuth 2.0 authorization code with PKCE |
| Scope | `mcp` |

Do not choose **stdio**: INTellect is a hosted remote server, so there is no
local command or npm package to install. If a client only supports static
`Authorization` headers, ask your administrator for the supported fallback
instead of sharing your personal token.

## Test the connection

Open a new conversation and ask, for example:

> List the root directories available in INTellect.

Or:

> Search INTellect for a course I can access and show its title.

The client should use INTellect tools such as `browse` or `search`, and the
result should reflect your INTellect permissions. Modification requests create
pull-request proposals for review; MCP does not directly approve or apply them.

## Use document features through MCP

The catalog includes document workflows as well as search and browse. Every
change is still a pull-request proposal: uploading or staging a file does not
publish it, and MCP never approves or applies a proposal directly.

| Capability | MCP tools | Result for the client |
|---|---|---|
| Upload a file | `init_multipart_upload`, `resume_multipart_upload`, `complete_multipart_upload`, `abort_multipart_upload`, `get_upload_status` | Pre-signed URLs for direct binary `PUT`s, then a clean CAS `file_key` for a proposal |
| Create or edit a QCM | `stage_qcm`, `get_qcm_limits`, `create_pull_request` | A staged QCM reference to use in `create_material` or `edit_material` |
| Import Moodle XML | `import_moodle_xml` | A staged QCM plus skipped-question and skipped-image counts |
| Export Moodle XML | `export_moodle_xml` | XML text, filename, MIME type and size to save locally |
| Download a file or version | `get_material_download_url`, `get_material_version_download_url` | An expiring URL to `GET` and save locally |
| Download a directory | `get_directory_download_urls` | One expiring URL per relative file path; the client can assemble a local ZIP |
| Read version history | `list_material_versions`, `get_material_version`, `get_material_version_text` | Paginated metadata, a current-version marker and bounded text |
| Read and manage attachments | `list_material_attachments`, `create_pull_request` | Direct attachment metadata; additions, edits and deletions are submitted as proposals |

A remote MCP server cannot write to your computer. The client performs the
binary `PUT`/`GET` requests and chooses the local destination. Binary files are
not base64-encoded into JSON-RPC messages.

### Upload files

1. Call `init_multipart_upload` with `filename`, `size` and `mime_type`. It
   returns an `upload_id`, a quarantine key, an expiry and one entry per part.
2. For each entry, send the requested bytes with an HTTP `PUT` directly to its
   pre-signed `url`. Keep the returned `ETag` and `part_number`. Parts are
   normally 8 MiB; a small file can use one final part.
3. If the connection interrupts, call `resume_multipart_upload` with the
   `upload_id` to get fresh URLs and the ETags already received by storage.
4. Call `complete_multipart_upload` with the `upload_id` and every part as
   `{"PartNumber": 1, "ETag": "..."}`. Use `abort_multipart_upload` instead
   if you want to cancel an owned upload.
5. Poll `get_upload_status` with the quarantine key until the status is
   `clean`. Read the final CAS key from `result.file_key`; never submit the
   quarantine key as a document file.
6. Pass that clean key and its returned metadata to `create_pull_request` in a
   `create_material` or `edit_material` operation. The normal malware, ownership,
   quota and review checks still run.

The pre-signed URLs expire, so resume rather than reusing an old URL. File size
and MIME limits are the same as for the corresponding INTellect upload type.
Binary bytes stay on the storage data plane; only the control messages use MCP.
The deployment must enable presigned multipart, and browser-based clients need
storage CORS permission for their `PUT`/`GET` requests with `ETag` exposed. If
initialization reports that multipart is disabled, ask the INTellect
administrator to enable it or use the web upload workflow.

### QCM and Moodle XML

#### Create or edit a QCM

1. Call `get_qcm_limits` for the current question, answer and image limits.
2. Call `stage_qcm` with exactly one of `data` (a QCM JSON object) or `file_key`
   (an owned, clean upload). Inline QCM JSON is limited to 700 KiB; the
   file-based path accepts the normal QCM limit of 20 MiB.
3. Use the returned `file_key`, `file_size` and SHA-256 in a
   `create_pull_request` operation. For a new QCM, use type `qcm`, a `.qcm`
   filename and MIME type `application/vnd.lectern.qcm+json`. For an edit,
   include the current `version_lock` when replacing the file.

#### Import and export Moodle XML

- `import_moodle_xml` accepts exactly one of inline `xml` or an owned clean
  `.xml` `file_key`. Inline XML is limited to 600 KiB; the file-based import
  limit is 10 MiB. It parses and stages the QCM, returning the staged file
  metadata plus `skipped_questions` and `skipped_images`. Review those counts
  before submitting the resulting key through `create_pull_request`.
- `export_moodle_xml` takes a `material_id` whose current version is a QCM and
  returns `filename`, `mime_type`, `content` and `size`. Save `content` using
  the returned filename. The MCP response is capped at 4 MiB; larger exports
  are rejected rather than truncated.

### Download to your computer

- Call `get_material_download_url` with a `material_id` for the current file,
  or `get_material_version_download_url` with `material_id` and
  `version_number` for an older version. `GET` the returned expiring `url` and
  save the response as the returned `filename`. The normal download budget and
  audit behavior applies.
- Call `get_directory_download_urls` with a `directory_id` to download a
  directory tree. It returns `directory`, `total` and `files`; each file has a
  relative `path`, a `filename` and an expiring `url`. Download each URL and
  preserve the relative paths if you want to recreate a ZIP locally. The
  existing directory safety limits are 500 files and 500 MiB.
- `get_material_text` and `get_material_version_text` are bounded text reads,
  not substitutes for the original binary file; their `truncated` flag tells
  you when content was cut.

### Document versions and attachments

#### Versions

- `list_material_versions` accepts `material_id`, `page` and `limit` (1–100).
  It returns `items`, `total`, `page` and `limit`, newest first; each item has
  an `is_current` marker. `get_material_version` reads one explicit version.
- `get_material_version_text` returns bounded UTF-8 text (up to 10 MiB
  decompressed) and `truncated`. `get_material_version_download_url` returns
  the original file URL for that version.
- To restore an older version, download it, upload the bytes again through the
  multipart flow, and submit an `edit_material` proposal with the new clean
  `file_key`, its metadata and the current `version_lock`. Approval creates a
  new version; MCP does not overwrite the current version directly.

#### Attachments

- `list_material_attachments` accepts `material_id`, `page` and `limit` and
  returns the direct child documents with their current-version metadata.
- After uploading an attachment, submit a `create_material` operation with the
  parent document's UUID in `parent_material_id` and the attachment's clean
  file metadata. New parents can also include an `attachments` array in the
  same `create_pull_request` batch.
- Use `edit_material` or `delete_material` with the attachment's own UUID to
  propose an edit or removal. Attachment changes follow the same review and
  permission rules as other document changes.

## Troubleshooting

| Symptom | What to do |
|---|---|
| `Needs sign-in`, `401`, or `invalid_token` | Repeat the client's OAuth sign-in with the correct INTellect account, then open a new session. Fully restart the client if it keeps using the old session state. |
| No browser opens or the OAuth callback fails | Use the authorization URL displayed by the client on the machine running the client. For SSH or remote setups, follow that client's callback-port forwarding instructions. Do not share the authorization URL with other people. |
| OAuth is not offered or discovery returns `404` | The INTellect administrator must enable OAuth and configure the public HTTPS origin. This cannot be fixed by pasting a token into the client. |
| A redirect or URL error occurs | Check that the URL is exactly `https://intellect.clubcode.fr/api/mcp/`, including the final slash. |
| `403` or `421` | Send the exact error to your INTellect administrator. The server host or origin allowlist may need to include the client. |
| Consent is unavailable for a guest account | Sign in with an activated, onboarded, non-guest INTellect account. |
| The INTellect tools are not listed | Open a new session or restart the client. Check that it supports remote Streamable HTTP and OAuth, and that the configuration contains only one `intellect` entry. |
| A modification was not applied directly | This is expected: MCP submits a proposal for review in INTellect. |

## What the connection allows

- Search, browse, and read materials and directories allowed by your account.
- Upload, resume, complete, cancel and poll files through the multipart control
  plane, then reference the clean file in a proposal.
- Stage QCM JSON, import and export Moodle XML, and download current files,
  older versions or directory contents through expiring URLs or bounded content.
- Read version history and attachments, and submit attachment or version
  changes through the pull-request workflow.
- Submit and track modification proposals according to your INTellect role.
- Use only the permissions of your own INTellect identity; connecting a client
  does not bypass server-side checks.

The client is responsible for saving downloads and uploading binary parts on
your computer. MCP does not expose account administration, pull-request
approval or rejection, or direct application of proposed changes.

# Connect INTellect to an MCP client

This guide is for end users who want to use INTellect from Claude, Vibe, or
another MCP-compatible client. You do not need to install or configure the
INTellect server yourself.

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
- Submit and track modification proposals according to your INTellect role.
- Use only the permissions of your own INTellect identity; connecting a client
  does not bypass server-side checks.

MCP does not expose account administration, pull-request approval or rejection,
or direct application of proposed changes.

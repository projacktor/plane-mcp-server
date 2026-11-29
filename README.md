# Plane MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io) server for
[Plane](https://plane.so). Gives an AI agent tools to read and manage projects,
work items, cycles, modules, releases, customers and more.

Built on [FastMCP](https://github.com/jlowin/fastmcp) and the official
[`plane-sdk`](https://pypi.org/project/plane-sdk/).

- **Two API profiles**: the self-hosted Plane fork by default (**7 tools**), or
  the plane.so cloud catalogue via `PLANE_API_PROFILE=cloud` — **33 tools**, one
  per Plane resource, covering 233 operations
- **Local or remote** — stdio, streamable HTTP, SSE
- **OAuth or API key** authentication

## Quick start

Get an API key from Plane: **Workspace Settings → API tokens**.

Add this to your MCP client's configuration:

```json
{
  "mcpServers": {
    "plane": {
      "command": "uvx",
      "args": ["plane-mcp-server", "stdio"],
      "env": {
        "PLANE_API_KEY": "<your-api-key>",
        "PLANE_WORKSPACE_SLUG": "<your-workspace-slug>"
      }
    }
  }
}
```

`uvx` needs no install step. Requires Python 3.11+.

For a self-hosted Plane, add `"PLANE_BASE_URL": "https://plane.example.com"`.

## Transports

### stdio — local

Runs as a subprocess of your MCP client. Configuration as shown above; needs
`PLANE_API_KEY` and `PLANE_WORKSPACE_SLUG`.

```bash
PLANE_API_KEY=... PLANE_WORKSPACE_SLUG=... uvx plane-mcp-server stdio
```

### HTTP with OAuth — hosted

`https://mcp.plane.so/http/mcp`

The OAuth flow is handled on connect; no credentials in your config. For clients
without native remote MCP support, bridge with `mcp-remote`:

```json
{
  "mcpServers": {
    "plane": {
      "command": "npx",
      "args": ["mcp-remote@latest", "https://mcp.plane.so/http/mcp"]
    }
  }
}
```

Requires Node.js 22+.

### HTTP with a personal access token — hosted

`https://mcp.plane.so/http/api-key/mcp`

| Header | Value |
|---|---|
| `Authorization` | `Bearer <PAT>` |
| `X-Workspace-slug` | `<workspace-slug>` |

```json
{
  "mcpServers": {
    "plane": {
      "command": "npx",
      "args": ["mcp-remote@latest", "https://mcp.plane.so/http/api-key/mcp"],
      "headers": {
        "Authorization": "Bearer <PAT>",
        "X-Workspace-slug": "<workspace-slug>"
      }
    }
  }
}
```

### SSE — deprecated

`https://mcp.plane.so/sse` is maintained for backward compatibility only. Use an
HTTP transport instead.

## Tools

The default `fork-v1` profile advertises the seven fork tools; the opt-in
`cloud` profile advertises 33 tools, one per resource. Each takes an `action`
parameter that selects the operation:

```python
workitem(action="create", project_id=..., name="Fix login")
workitem(action="list", project_id=..., pql='state__group = "started"')
cycle(action="archive", project_id=..., cycle_id=...)
```

Every tool's description lists its actions with their required and optional
parameters, so the catalogue is self-documenting at call time.

**Argument checking.** An argument an action has no use for is refused with an
MCP tool error (`isError: true`) before anything reaches Plane — with a
parameter suggestion when exactly one accepted name is close (`state_id`
suggests `state`). A value equal to the parameter's advertised default is
treated as client padding rather than as a choice, so callers that fill every
parameter from the schema keep working; any other explicitly sent value counts,
including `false`, `0` and `null`. An `update` that carries no field at all is
refused instead of being sent as an empty PATCH.

**→ [Full tool and action reference](plane_mcp/tools/README.md)**

### Querying work items

List, count and search accept **PQL**, Plane's query language:

```python
workitem(action="list", project_id=..., pql='state__group = "started" AND priority = "urgent"')
workitem(action="count", pql='assignees__id = "<member id>"', group_by="state_id")
```

Call `get_pql_reference` for the full syntax, operators and worked examples.

### Upgrading from the per-operation tools

Earlier releases exposed one tool per API operation. **Existing integrations keep
working**: 169 of those 177 names still resolve to the consolidated tool, so a
saved prompt or script calling `create_work_item` or `list_cycles` needs no
change. They are no longer advertised, and they keep the parameter names they
shipped with (`work_item_id`, not `workitem_id`).

Seven names chose between two operations with a parameter
(`manage_project_archive(archive=False)`), which one tool-and-action pair cannot
reproduce; calling one tells you its replacement. `get_pql_reference` is
unchanged.

## API Profiles

The operator chooses the API surface with `PLANE_API_PROFILE`:

1. **Unset or blank — `fork-v1`, the default (Plane Fork v1)**:
   - Direct Django REST API adapter for the Plane fork backend (`@15c103573`).
   - Dedicated catalogue of **7 tools**: `state`, `workitem`, `member`, `workitem_relation`, `project`, `intake`, `asset`.
   - Native support for the `hold` workflow state group without SDK model drop or PQL dependency.
   - Authentication via API key / PAT over stdio or HTTP headers (`/http/api-key/mcp`). OAuth is not built
     and no OAuth credential is ever required. `PLANE_API_PROFILE=fork-v1` is accepted as an explicit
     spelling of the default, but is not needed.
2. **`cloud` (upstream cloud & standard deployments)** — explicit opt-in via `PLANE_API_PROFILE=cloud`:
   - Uses the official `plane-sdk==0.3.3`.
   - Full catalogue of 33 tools across standard resources, PQL query filtering, and OAuth / PAT / stdio transports.
   - `PLANE_API_PROFILE=default` is accepted as a deprecated alias for `cloud`, so a deployment that pins
     the old name keeps the catalogue it had.

Any other value is refused at startup with an error naming the accepted values.

### Starting the Server (fork-v1, the default)

**stdio:**
```bash
export PLANE_API_KEY="<your-api-key>"
export PLANE_WORKSPACE_SLUG="<your-workspace-slug>"
export PLANE_BASE_URL="http://localhost:8000"           # or self-hosted URL
export PLANE_ASSET_STORAGE_ORIGINS="http://localhost:9000,https://s3.example.com"
uvx plane-mcp-server stdio
```

**Streamable HTTP with Personal Access Token (PAT):**
```bash
export PLANE_BASE_URL="http://localhost:8000"
export PLANE_ASSET_STORAGE_ORIGINS="http://localhost:9000"
python -m plane_mcp http
```
By default only the API-key transport is mounted, at `/http/api-key/mcp`;
the OAuth and SSE apps are not built and no OAuth configuration is read. The
bind defaults to port 8211 on all interfaces; `PLANE_HTTP_HOST` and
`PLANE_HTTP_PORT` override it (e.g. `127.0.0.1` and a free port for a local
stand). Clients connect to `/http/api-key/mcp` with headers:
- `Authorization: Bearer <PAT>`
- `X-Workspace-slug: <workspace-slug>`

A request with a missing or wrong PAT, or without the workspace header, is
rejected with 401.

### Fork v1 Workflows & Examples

#### 1. States & Hold Lifecycle (`state` and `workitem`)
Manage project workflow states and transition work items into or out of Hold:
```python
# Create a dedicated Hold state (group must be one of: backlog, unstarted, hold, started, completed, cancelled)
state(action="create", project_id="<uuid>", name="On Hold", color="#F59E0B", group="hold")

# Create a work item in default state
workitem(action="create", project_id="<uuid>", name="Feature task", priority="medium")

# Move to Hold state by explicit state UUID:
workitem(action="update", project_id="<uuid>", workitem_id="<uuid>", state="<hold_state_uuid>")

# Or target the project's single hold state by group:
workitem(action="update", project_id="<uuid>", workitem_id="<uuid>", state_group="hold")

# List work items filtered to a state group (walks paginated cursors):
workitem(action="list", project_id="<uuid>", state_group="hold", per_page=20)

# Return to active progress by naming the target state or group:
workitem(action="update", project_id="<uuid>", workitem_id="<uuid>", state_group="started")
```

#### 2. Project Members (`member`)
Addresses memberships by membership UUID while listing user UUIDs:
```python
# List project members (reports user_id, role, is_active)
member(action="list_project", project_id="<uuid>")

# Add user to project (role: admin (20), member (15), guest (5); default: member)
# Returns {"membership_id": "<uuid>", "user_id": "<uuid>", "role": 15}
member(action="add_to_project", project_id="<uuid>", user_id="<user_uuid>", role="member")

# Change project role using the returned membership_id
member(action="change_project_role", project_id="<uuid>", membership_id="<membership_uuid>", role="admin")

# Remove member from project (needs membership_id, not user_id)
member(action="remove_from_project", project_id="<uuid>", membership_id="<membership_uuid>")
```

#### 3. Work Item Relations (`workitem_relation`)
Read and create links across 8 built-in types (`blocking`, `blocked_by`, `duplicate`, `relates_to`, `start_before`, `start_after`, `finish_before`, `finish_after`):
```python
# Create relation (target work items can belong to any project in the workspace)
workitem_relation(
    action="create",
    project_id="<uuid>",
    workitem_id="<issue_uuid_1>",
    relation_type="blocking",
    workitem_ids=["<issue_uuid_2>"],
)

# List relations (backend mirrors directions; reads grouped by relation type)
workitem_relation(action="list", project_id="<uuid>", workitem_id="<issue_uuid_1>")
```

#### 4. Project Summary (`project`)
Query specific metrics without pulling every counter:
```python
# Returns {id, name, identifier, counts: {issues: N, states: M}}
project(action="summary", project_id="<uuid>", fields=["issues", "states"])
```

#### 5. Intake Queue Triage (`intake`)
Manage the triage queue with verified single-PATCH updates:
```python
# Create an intake issue
intake(action="create", project_id="<uuid>", name="Bug report", priority="high")

# Triage: update status (-2: pending, -1: declined, 0: snoozed, 1: accepted, 2: duplicate)
# Status 0 requires snoozed_till; status 2 requires duplicate_to
intake(
    action="update",
    project_id="<uuid>",
    workitem_id="<workitem_uuid>",
    status=0,
    snoozed_till="2026-12-01T09:00:00Z",
)

# Retrieve intake issue details
intake(action="retrieve", project_id="<uuid>", workitem_id="<workitem_uuid>")

# Delete unaccepted intake issue (removes both intake record and underlying issue)
intake(action="delete", project_id="<uuid>", workitem_id="<workitem_uuid>")
```

#### 6. Files & Assets (`asset`)
3-phase upload (register with Plane, upload directly to object storage, confirm) for unbound project files and user avatars/covers:
```python
# Upload project file not bound to a work item
asset(
    action="upload_project",
    project_id="<uuid>",
    name="document.pdf",
    mime_type="application/pdf",
    content_base64="<base64-encoded-content>",
)

# Get temporary signed download URL
asset(action="download_url", asset_id="<asset_uuid>")

# Upload user profile avatar or cover image (raster images: jpeg, png, webp, gif)
asset(
    action="upload_user",
    entity_type="USER_AVATAR",
    name="avatar.png",
    mime_type="image/png",
    content_base64="<base64-encoded-image>",
)

# Delete user asset
asset(action="delete_user", asset_id="<user_asset_uuid>")
```

### Acceptance & Smoke Testing

**Offline test suite** (contract tests plus the wire regression; no real
stand needed):
```bash
uv run --extra dev pytest tests/fork_v1/ -v
```
The wire regression installs the built wheel into a clean virtualenv outside
the source tree, runs the `plane-mcp-server` entry point as a child process,
and speaks real MCP over child stdio and real streamable HTTP against a
controlled mock of the fork REST API and its storage, all on loopback sockets.
The children run with no `PLANE_API_PROFILE` and no OAuth variable at all, so
the regression also proves the packaged default serves the fork catalogue over
PAT alone.
It covers all seven tools and the six workflows above, list/text/None result
decoding, the cursor walk across empty filtered pages, snooze day-start
verification, byte-exact upload/download round-trips, the PAT header matrix
(missing, wrong, missing workspace header, success) and a child-log scan
proving the PAT is never logged. It is a locally runnable regression only: it
does not replace the real live acceptance below.

**Live smoke against a disposable stand** (opt-in, fail closed):

The destructive smoke runs only when the gate below is fully satisfied.
PLANE_FORK_LIVE must be exactly 1 (any other value is refused, never guessed
at) and PLANE_FORK_LIVE_CONFIRM_DISPOSABLE must be exactly DISPOSABLE, an
explicit acknowledgement that the target is a throwaway stand whose data may
be destroyed. The stand URL must be named explicitly on a loopback host and
the expected workspace and project are verified against the stand's own
responses; there is no fallback to PLANE_BASE_URL, to the public default, or
to a stale PLANE_INTERNAL_BASE_URL, which is refused outright. Credentials
come from the environment only -- never from repository files -- and are
never echoed into failure messages or logs.

```bash
export PLANE_FORK_LIVE=1
export PLANE_FORK_LIVE_CONFIRM_DISPOSABLE=DISPOSABLE
export PLANE_FORK_LIVE_BASE_URL="http://127.0.0.1:8000"     # the disposable stand, loopback only
export PLANE_FORK_LIVE_API_KEY="<dedicated-stand-pat>"
export PLANE_FORK_LIVE_WORKSPACE="<expected-workspace-slug>"
export PLANE_FORK_LIVE_PROJECT_ID="<expected-project-uuid>"
export PLANE_FORK_LIVE_TEST_USER_ID="<disposable-test-user-uuid>"
export PLANE_FORK_LIVE_STORAGE_ORIGINS="http://127.0.0.1:9000"
uv run --extra dev pytest tests/fork_v1/test_live.py -v
```

With PLANE_FORK_LIVE unset the smoke is skipped; with it set and the gate
unmet, the smoke FAILS listing every unmet requirement by variable name (no
SKIP). The smoke runs the packaged wheel the same way as the wire regression
and additionally verifies the effective workspace/project identity, the six
workflows, decoding, the cursor walk, snooze and byte-exact downloads against
the real stand. The browser end-to-end run is a separate dependent task, and
tearing down the disposable stand (generic assets and relations have no
DELETE) is part of the stand owner's teardown.

## Configuration

### Authentication

| Variable | Required for | Purpose |
|---|---|---|
| `PLANE_API_KEY` | stdio | API key |
| `PLANE_WORKSPACE_SLUG` | stdio | Target workspace |
| `PLANE_BASE_URL` | optional | Plane API URL (default `https://api.plane.so`) |

The remote transports carry credentials in the connection — the OAuth flow or the
PAT headers — and need none of these.

### Outbound proxy for attachment uploads

`HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` (and their lowercase forms) are honored
for the attachment-upload-from-URL fetch (`upload_from_url`). When a proxy
applies to a given request, **the proxy — not this server — is that request's
SSRF control**: the server does not pin or validate the target's resolved
address itself, since the proxy connects to and resolves the target
independently. Scope `NO_PROXY` and proxy egress policy accordingly.

Self-hosting the server itself:

| Variable | Purpose |
|---|---|
| `PLANE_INTERNAL_BASE_URL` | Internal URL for server-to-server calls, preferred over `PLANE_BASE_URL` |
| `PLANE_API_PROFILE` | API profile: unset for the default `fork-v1` catalogue, `cloud` for the plane.so cloud catalogue |
| `REDIS_URL` | OAuth token storage as one connection URL (`redis://` or `rediss://` for TLS); wins over host/port |
| `REDIS_HOST` / `REDIS_PORT` | OAuth token storage; falls back to in-memory |
| `PLANE_OAUTH_PROVIDER_*` | OAuth client credentials and base URL — `cloud` profile only; the default fork profile never reads them |
| `MCP_PATH_PREFIX` | Path prefix for the HTTP routes, when mounted behind a proxy — `/plane` serves `/plane/http/mcp` |

### OAuth redirect URIs

The OAuth transports validate each client's redirect URI against an allowlist.
Common clients (Cursor, VS Code, Claude.ai, ChatGPT connectors, localhost) are
allowed by default.

To onboard a new client without a release, append patterns:

```bash
export PLANE_OAUTH_ALLOWED_REDIRECT_URIS="https://newclient.com/cb,https://other.app/oauth/*"
```

`*` matches any port, path segment or subdomain. Keep the host pinned and
wildcard only the port or path.

### Logging

Structured JSON. Each tool call logs its name, duration, status and — when
available — an opaque user id and the workspace slug.

```bash
export LOG_USER_INFO=false    # also log the display name (PII);
export LOG_PAYLOADS=false    # keep request payloads out of logs; default true
```

Only the OAuth and PAT transports carry a display name; stdio is unaffected.

## Development

```bash
git clone https://github.com/makeplane/plane-mcp-server
cd plane-mcp-server
uv pip install -e ".[dev]"
```

Run the server against a workspace:

```bash
PLANE_API_KEY=... PLANE_WORKSPACE_SLUG=... python -m plane_mcp stdio
python -m plane_mcp http            # port 8211
```

Tests, format, lint:

```bash
pytest                              # no network or credentials needed
ruff format plane_mcp/ tests/       # line length 120
ruff check plane_mcp/ tests/        # rules E, F, I, UP, B
```

The suite runs fully offline — every action of every resource is
executed against a stand-in that binds each call against the genuine `plane-sdk`
signature. See [`plane_mcp/tools/README.md`](plane_mcp/tools/README.md#tests).

Live integration tests are skipped unless you point them at a running server:

```bash
export PLANE_TEST_API_KEY=... PLANE_TEST_WORKSPACE_SLUG=...
export PLANE_TEST_MCP_URL=http://localhost:8211    # optional; this is the default
pytest tests/test_integration.py -v
```

They write real data to that workspace.

### Repository layout

| Path | Contents |
|---|---|
| `plane_mcp/__main__.py` | entry point; picks the transport from `argv[1]` |
| `plane_mcp/server.py` | one factory per transport |
| `plane_mcp/client.py` | resolves credentials into a `plane-sdk` client |
| `plane_mcp/auth/` | OAuth provider and header auth |
| `plane_mcp/tools/` | the tool surface: one module per Plane resource |
| `plane_mcp/toolkit/` | shared building blocks for the tool surface |
| `plane_mcp/pql_reference.py` | PQL syntax reference served to models |

## Contributing

Pull requests welcome. Please run `pytest` and `ruff check` before submitting; new
tools should come with the invariants described in
[`plane_mcp/tools/README.md`](plane_mcp/tools/README.md).

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Migrating from the Node.js server

`@makeplane/plane-mcp-server` (Node.js) is deprecated and unmaintained. This
Python implementation replaces it.

| Node.js | Python |
|---|---|
| `PLANE_API_KEY` | `PLANE_API_KEY` |
| `PLANE_API_HOST_URL` | `PLANE_BASE_URL` |
| `PLANE_WORKSPACE_SLUG` | `PLANE_WORKSPACE_SLUG` |

Replace the `command` and `args` with the stdio configuration in
[Quick start](#quick-start).

## License

MIT — see [LICENSE](LICENSE).

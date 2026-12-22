# arcane-mcp

An MCP server that exposes [Arcane](https://getarcane.app) Docker management capabilities to AI agents via the Model Context Protocol. Built with FastMCP.

Covers the core Docker management API: containers, images, volumes, networks, Compose projects, registries, vulnerability scanning, port mappings, webhooks, system management, updater, activities/events, and environment management.

**121 tools across 14 modules.**

> **Requires Arcane v3.0.0 or newer** (built against the v3.1.1
> API, tested on v3.4.2). The v2 API was dropped in 1.0.0: v3 renamed `/api/environments` to `/api/agents`, moved resource
> actions onto query parameters (`POST /containers/{id}?action=start`), and changed
> project deploy to `/projects/{id}/deploy`. If you are still on Arcane 2.x, pin
> `arcane-mcp` at `0.4.0` — that is the last release with v2 support.

## Install

Not on PyPI. Install directly from GitHub:

```bash
# pip
pip install git+https://github.com/Maxmystere/arcane-mcp.git

# uv
uv tool install git+https://github.com/Maxmystere/arcane-mcp.git

# or clone and install locally
git clone https://github.com/Maxmystere/arcane-mcp.git
cd arcane-mcp
uv sync
```

## Configuration

Two environment variables, and that is the whole config:

| Variable | Purpose |
|---|---|
| `ARCANE_BASE_URL` | Your Arcane instance, e.g. `https://arcane.example.com:3552` |
| `ARCANE_API_KEY` | API key from Arcane → Settings → API Keys |

`ARCANE_API_KEY_FILE` may name a file that holds the key instead (a Docker / Kubernetes secret;
surrounding whitespace is stripped). Set one of the two, not both: the server refuses to start when
both are set or the file cannot be read. The file is read once, when the first request is sent.

Optional: `ARCANE_MCP_TOOLSET` and the variables around it choose which tools the server offers
(default: the 26 `core` tools) — see [Tool sets](#tool-sets).
`ARCANE_MCP_TRANSPORT=http` serves Streamable HTTP behind a bearer token instead of stdio — see
[HTTP transport](#http-transport-optional).

Pass them in your MCP client's config (below). A `.env` is read only when the server is launched
from the directory containing it, so the client config is the reliable path.

### OpenCode v2

`~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "arcane-mcp": {
      "type": "local",
      "command": ["arcane-mcp"],
      "environment": {
        "ARCANE_BASE_URL": "https://arcane.example.com:3552",
        "ARCANE_API_KEY": "{env:ARCANE_API_KEY}"
      }
    }
  }
}
```

Declare the server flat under `mcp`. OpenCode's docs show a `mcp.servers` nesting, but the shipping
v2.0.26 build does not read servers declared there — verified with `opencode mcp list`, which reports
none configured. `{env:VAR}` is OpenCode's own syntax; a shell `$VAR` is not expanded.
v2 enables `codemode` by default, so tools surface as `tools.arcane_mcp.list_containers`.

### Claude Code

```bash
claude mcp add arcane-mcp \
  --env ARCANE_BASE_URL=https://arcane.example.com:3552 \
  --env ARCANE_API_KEY=your-key \
  --transport stdio \
  -- arcane-mcp
```

`--transport stdio` must come between the last `--env` and the server name: with a name directly
after `--env`, the CLI reads it as another `KEY=value` pair. Add `--scope project` to write a
committable `.mcp.json` instead of the default local scope.

### Claude Desktop

`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS),
`%APPDATA%\Claude\claude_desktop_config.json` (Windows),
`~/.config/Claude/claude_desktop_config.json` (Linux):

```json
{
  "mcpServers": {
    "arcane-mcp": {
      "command": "arcane-mcp",
      "args": [],
      "env": {
        "ARCANE_BASE_URL": "https://arcane.example.com:3552",
        "ARCANE_API_KEY": "your-key"
      }
    }
  }
}
```

Desktop does not document variable interpolation — put the key in literally, then restart the app
fully.

### Cursor

`.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global):

```json
{
  "mcpServers": {
    "arcane-mcp": {
      "type": "stdio",
      "command": "arcane-mcp",
      "args": [],
      "env": {
        "ARCANE_BASE_URL": "https://arcane.example.com:3552",
        "ARCANE_API_KEY": "${env:ARCANE_API_KEY}"
      }
    }
  }
}
```

### VS Code

Portable form at the workspace root, `.mcp.json`:

```json
{
  "mcpServers": {
    "arcane-mcp": {
      "type": "stdio",
      "command": "arcane-mcp",
      "args": [],
      "env": {
        "ARCANE_BASE_URL": "https://arcane.example.com:3552",
        "ARCANE_API_KEY": "${ARCANE_API_KEY}"
      }
    }
  }
}
```

The older editor-managed `.vscode/mcp.json` with a `"servers"` key still works but is deprecated, and
it uses a different substitution syntax (`${env:NAME}`).

## Tool sets

A model reads the definition of every tool on every request, and a tool that is not there cannot be
called by mistake. So the server registers a selection, decided once at startup:

| `ARCANE_MCP_TOOLSET` | Tools | Definitions | What it is |
|---|---:|---:|---|
| `core` (default) | 26 | 20,023 chars | daily operations: find / list / inspect projects and containers, update images, redeploy, up / down / restart, logs, updater status, events, activities, audit log, `confirm_operation` |
| `readonly` | 56 | 38,178 chars | every tool that changes nothing (class `read` in [docs/tool-classification.md](docs/tool-classification.md)) |
| `full` | 121 | 68,888 chars | everything |
| `none` | 0 | – | nothing; for "exactly the tools I list" together with `ARCANE_MCP_TOOLS_INCLUDE` |

Then, in this order:

1. `ARCANE_MCP_TOOLS_INCLUDE` adds tools: a comma-separated list of tool names and / or tags.
2. `ARCANE_MCP_TOOLS_EXCLUDE` removes tools (same syntax). It always wins over the tool set and the include list.
3. `ARCANE_MCP_READ_ONLY=1` removes every tool that is not of class `read`, whatever the other variables say.

A tag is a tool set (`core`, `readonly`, `full`), a class (`read`, `write`, `destructive`) or a group
(`activities`, `containers`, `environments`, `images`, `networks`, `ports`, `projects`, `registries`,
`system`, `updater`, `volumes`, `vulnerabilities`, `webhooks`, `operations`). The table in
[docs/tool-classification.md](docs/tool-classification.md) shows each tool's group, class and whether it is in `core`.

```bash
ARCANE_MCP_TOOLS_INCLUDE=volumes                      # core plus the volume tools
ARCANE_MCP_TOOLS_INCLUDE=volumes ARCANE_MCP_TOOLS_EXCLUDE=destructive   # ... without the ones that delete
ARCANE_MCP_TOOLSET=full ARCANE_MCP_READ_ONLY=1        # the same tools as ARCANE_MCP_TOOLSET=readonly
ARCANE_MCP_TOOLSET=none ARCANE_MCP_TOOLS_INCLUDE=list_containers,list_projects,restart_container   # exactly these three
```

The selection is enforced at registration: a tool outside it is not registered, so it is not listed
and a call to it fails with "Unknown tool" — also when the client's own tool filter is wrong. The
server logs one line at startup (standard error), e.g.
`arcane-mcp: toolset=core: 26 of 121 tools; confirmation mode: elicit`.

It fails closed. The server does not start when the tool set is unknown, when a name in either list
is neither a tool nor a tag (the message names it), when `ARCANE_MCP_READ_ONLY` is not a switch,
when no tool is left, or when `ARCANE_MCP_CONFIRM=token` is combined with tools that ask for
confirmation but without `confirm_operation`. With `ARCANE_MCP_CONFIRM=none` the two token tools
(`confirm_operation`, `get_operation_status`) do not exist in any tool set. In `elicit` mode,
excluding `confirm_operation` rules out the token fallback: a client that cannot ask its user then
gets an error instead of a token.

`ARCANE_MCP_CONFIRM` only applies to the tools that ask for confirmation (every destructive one and
a few risky writes). To have the user approve **every** change, set `ARCANE_MCP_CONFIRM_WRITES=1`
together with `ARCANE_MCP_CONFIRM=elicit`: then each other write tool (`restart_container`,
`start_container`, `pull_project_images`, `create_volume` ...) asks through MCP elicitation before it
sends anything — the question names the tool, its target and its arguments (credentials masked).
Read tools never ask. These tools have no token fallback, so a client without elicitation gets an
error and nothing is sent; with any other confirmation mode the server does not start. The startup
line then says `confirmation mode: elicit (every write asks)`.

## HTTP transport (optional)

By default the server speaks MCP over stdio. `ARCANE_MCP_TRANSPORT=http` makes it a Streamable HTTP
server instead — no stdio-to-HTTP proxy in front of it:

| Variable | Default | Purpose |
|---|---|---|
| `ARCANE_MCP_TRANSPORT` | `stdio` | `stdio` or `http`. Anything else: the server does not start. |
| `ARCANE_MCP_HTTP_TOKEN` / `ARCANE_MCP_HTTP_TOKEN_FILE` | — | **Required** for `http`: the bearer token, or a file holding it (whitespace stripped). At least 16 visible ASCII characters, e.g. `openssl rand -hex 32`. |
| `ARCANE_MCP_HTTP_HOST` | `127.0.0.1` | Address to bind. In a container: `0.0.0.0`. |
| `ARCANE_MCP_HTTP_PORT` | `8000` | Port to bind. |
| `ARCANE_MCP_HTTP_ALLOWED_HOSTS` | — | Comma-separated `host` or `host:port` values a client may send as `Host`, in addition to `localhost`, `127.0.0.1`, `[::1]` and the bind host. `host` alone allows any port. No wildcards. |

The endpoint is `http://<host>:<port>/mcp`. Every request — to `/mcp`, to `/healthz`, to anything —
must carry `Authorization: Bearer <token>`:

| Request | Answer |
|---|---|
| `Host` not on the allowlist (DNS-rebinding protection) | `421` |
| an `Origin` header naming a host that is not on the allowlist | `403` |
| no token, a wrong token, another scheme | `401` with `WWW-Authenticate: Bearer realm="arcane-mcp"` |
| `GET /healthz` with the token | `200 {"status": "ok"}` (the process answers; Arcane is not asked) |

There is no unauthenticated mode and no unauthenticated health check: without a token the server
refuses to start, also when it is launched as `fastmcp run ... --transport http`. The token is never
logged (refusals are, with the client address). It is plain HTTP: terminate TLS in a reverse proxy,
or keep it on a private container network. Whoever holds the token can call every registered tool,
so combine it with [tool sets](#tool-sets) and the confirmation mode you want.

```yaml
# docker compose: the client reaches the server as http://arcane-mcp:8000/mcp
services:
  arcane-mcp:
    read_only: true
    environment:
      ARCANE_BASE_URL: http://arcane:3552
      ARCANE_API_KEY_FILE: /run/secrets/arcane_api_key
      ARCANE_MCP_TRANSPORT: http
      ARCANE_MCP_HTTP_HOST: 0.0.0.0
      ARCANE_MCP_HTTP_TOKEN_FILE: /run/secrets/mcp_token
      ARCANE_MCP_HTTP_ALLOWED_HOSTS: arcane-mcp:8000
      ARCANE_MCP_AUDIT_LOG: stderr
    secrets: [arcane_api_key, mcp_token]
    healthcheck:
      test: ["CMD-SHELL", "python -c \"import os,urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:8000/healthz', headers={'Authorization': 'Bearer ' + open(os.environ['ARCANE_MCP_HTTP_TOKEN_FILE']).read().strip()}))\""]
```

Elicitation (the default confirmation mode) and progress notifications work over HTTP as they do
over stdio. uvicorn's access log goes to stdout, everything else to stderr.

## Tools (121 with `ARCANE_MCP_TOOLSET=full`)

Not available, because Arcane v3 has no REST endpoint this server can use for it: exec in a container and
live container stats (websocket only), creating / uploading / deleting files in a volume (workspace
manifest), triggering a webhook (the hook's token would be a tool argument), uploading an image
archive, and downloading an image export or a volume backup (binary files; use the Arcane UI). The
tools that only said so or could only fail (`exec_in_container`, `get_container_stats`,
`create_volume_directory`, `upload_to_volume`, `delete_volume_file`, `trigger_webhook`, `upload_image`,
`get_image_export`, `download_volume_backup`) were removed in 2.0.

### Containers (16)
list_containers, inspect_container, create_container, start_container, stop_container, restart_container, kill_container, pause_container, unpause_container, remove_container, redeploy_container, commit_container, update_container, set_container_auto_update, get_container_logs, get_container_counts

### Images (17)
list_images, inspect_image, pull_image, remove_image, tag_image, prune_images, get_image_counts, build_image, search_images, get_image_history, get_image_attestations, scan_image_vulnerabilities, get_image_vulnerabilities, get_vulnerability_summary, check_image_update, check_all_image_updates, get_image_update_summary

### Volumes (14)
list_volumes, create_volume, inspect_volume, remove_volume, prune_volumes, get_volume_counts, get_volume_sizes, get_volume_usage, list_volume_backups, create_volume_backup, restore_volume_backup, delete_volume_backup, browse_volume, read_volume_file

### Projects / Compose (21)
list_projects, find_project, projects_with_updates, update_project_images, get_project, deploy_project, redeploy_project, remove_project, update_project, get_project_counts, project_up, project_down, restart_project, build_project, archive_project, unarchive_project, pull_project_images, get_project_compose, get_project_file, update_project_services, get_project_runtime

### Networks (9)
list_networks, create_network, inspect_network, remove_network, connect_container_to_network, disconnect_container_from_network, prune_networks, get_network_counts, get_network_topology

### Environments (5)
list_environments, get_environment, create_environment, update_environment, remove_environment

### System (9)
get_docker_info, get_docker_version, prune_system, get_system_health, check_system_upgrade, trigger_upgrade, start_all_containers, start_stopped_containers, stop_all_containers

### Activities & Events (7)
list_activities, get_activity, cancel_activity, clear_activity_history, list_events, get_environment_events, delete_event

### Container Registries (6)
list_registries, create_registry, get_registry, update_registry, delete_registry, test_registry

### Vulnerabilities (6)
get_vulnerability_summary_all, list_all_vulnerabilities, ignore_vulnerability, list_ignored_vulnerabilities, unignore_vulnerability, get_scanner_status

### Webhooks (4)
list_webhooks, create_webhook, update_webhook, delete_webhook

### Updater (3)
run_updater, get_updater_status, get_updater_history

### Ports (1)
list_ports

### Operations / Safety (3)
confirm_operation, read_audit_log, get_operation_status

## Usage

All resource tools accept an optional `env_id` to target a specific Arcane environment (local Docker is `"0"`, remote agents use UUIDs; see `list_environments`). Its default is `ARCANE_MCP_DEFAULT_ENV` (default `"0"`); each tool's schema shows the effective value, and an invalid value stops the server at startup.

No tool takes a credential for Arcane: the server authenticates with `ARCANE_API_KEY` only, and Arcane itself authenticates to remote agents. (`agent_token` was removed in 2.0.)

## Safety

### 1. Confirmation

Every destructive tool, and a few writes that reach many containers or store a compose file, asks
before it changes anything. `ARCANE_MCP_CONFIRM` decides how:

| `ARCANE_MCP_CONFIRM` | What happens | Who approves |
|---|---|---|
| `elicit` (default) | Your MCP client shows you a question naming the action, its target and the risks found; the operation runs in the same call if you accept. | you |
| `token` | The tool returns a `confirmation_token`; the agent must call `confirm_operation(token)` within 120 seconds. | the agent itself |
| `none` | The operation runs at once. | your MCP client, if it asks before each tool call |

**If your client does not support MCP elicitation, `elicit` falls back to the token flow**, where the
agent can confirm its own request: a second look, not human approval. To get an error instead, set
`ARCANE_MCP_TOOLS_EXCLUDE=confirm_operation`.

Other writes (`restart_container`, `stop_container`, ...) run without asking unless
`ARCANE_MCP_CONFIRM_WRITES=1` is set. [docs/tool-classification.md](docs/tool-classification.md)
lists which tools ask; see also [Tool sets](#tool-sets).

### 2. Dry run

`prune_images`, `prune_volumes`, `prune_networks`, `prune_system` and `clear_activity_history` default
to `dry_run=true`: they report what would be removed and change nothing. With `dry_run=false` they
ask for confirmation as above.

### 3. Secrets and incomplete files

Secret-looking values are replaced by `[redacted]` in every result, unless a read tool is called with
`reveal_secrets=true` (which is logged). Detection goes by names and patterns, so it can miss some.

Results longer than `ARCANE_MCP_MAX_RESPONSE_CHARS` (default 20000, `0` = no limit) are shortened.
`update_project` and `deploy_project` refuse a file that still contains a `[redacted]` or
`[N chars truncated]` marker, because saving it would destroy the real content. To edit a project
larger than the limit, raise the limit.

### 4. Audit log

Every change made through this server, confirmed or not, is recorded as JSON lines, without request
bodies and with secrets redacted. Read it with `read_audit_log`. The file is `~/.arcane-mcp-audit.log`;
`ARCANE_MCP_AUDIT_LOG` names another one, or `stderr`.

## Development

```bash
git clone https://github.com/Maxmystere/arcane-mcp.git
cd arcane-mcp
uv sync
uv run fastmcp run src/arcane_mcp/server.py
```

## Changelog

See [CHANGELOG.md](CHANGELOG.md). 0.4.0 fixed the Compose project create/update/teardown
payloads and added runtime support for Arcane v3's `/api/agents` routes.

## License

MIT

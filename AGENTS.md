# AGENTS.md — Arcane MCP Server

MCP server that exposes the [Arcane API](https://getarcane.app/api-reference) to AI agents.
Built with **FastMCP (Python)** and managed with **UV**.

**Status:** Active development. 130 tools across 14 categories covering all major Arcane API endpoints.

---

## Stack

- **MCP Framework:** FastMCP ≥3.3.1
- **HTTP Client:** httpx (async, lazy client via `client.py`)
- **Env Loading:** python-dotenv (loaded at import in `client.py`)
- **Package Manager:** UV (`uv add`, `uv run`, `uv sync`)
- **Python:** 3.11 (`.python-version`, `>=3.11` in `pyproject.toml`)
- **Build:** hatchling
- **Memory:** Hivemind (per-project: `arcane-mcp-<role>`)

---

## Quick Commands

```bash
uv sync                                            # Install deps
uv run python -m arcane_mcp.server        # Run the MCP server (stdio)
uv run fastmcp run src/arcane_mcp/server.py  # Same, via FastMCP CLI
uv run fastmcp dev src/arcane_mcp/server.py   # Dev mode with inspector (browser UI)
uv build                                            # Build wheel
uv publish                                          # Push to PyPI
```

**Note:** ruff and mypy are configured in `pyproject.toml`; the suite runs with `uv run pytest`.
Tests never touch the network: `pytest-httpx` fails any request that has no registered response.

---

## Releasing — two repos must agree

The code lives in **GitHub** (`MikeCase/arcane-mcp`); the landing page lives in **Forgejo**
(`fj.splaq.us/splaq/arcane-mcp-site`) and is served at <https://arcanemcp.splaq.us>. Nothing links
them, so a release means touching both or the page quietly lies about the version.

1. **Code repo** — bump `pyproject.toml` `version`, add a `CHANGELOG.md` entry, commit, push to
   `origin` (GitHub).
2. **Count the tools** (only when tools were added or removed):
   ```bash
   grep -rh '@mcp.tool()' src/arcane_mcp/tools/*.py | wc -l
   ```
3. **Site repo** — clone `git@fj.splaq.us:splaq/arcane-mcp-site.git`, then update three places in
   `index.html`: the hero badge, the stats block (`stat-number`), and the architecture caption
   (`<div class="desc">`). Commit and push to `main`.
4. **Verify** — Arcane's GitOps sync publishes within ~5 minutes:
   ```bash
   curl -s https://arcanemcp.splaq.us | grep -o 'v[0-9.]* &middot; [0-9]* tools'
   ```

Skipping step 3 is how the badge sat at `v0.3.0 · 125 tools` while the server was `0.4.0` with 127.

---

## Architecture

### Module pattern (NOT global client)

Each tool category is a separate file in `tools/` exporting a `register(mcp: FastMCP) -> None` function.
`server.py` imports and calls all `register()` functions.

### Client pattern (lazy, env-gated)

`client.py` owns the one `httpx.AsyncClient`: `require_client()` lazily creates it from env vars and caches it.
If `ARCANE_BASE_URL` or `ARCANE_API_KEY` is missing it raises at tool-call time, not at import —
and `@handle_api_errors` hands that to the agent as an `{"error": ...}` result.

**Tool modules never call `require_client()` or touch `httpx` themselves.** `api_request()` is the
only caller; a tool module imports the path builders, `api_request` / `try_api_request` and
`handle_api_errors`, nothing else from `client.py` (lists: `listing.fetch_list`). `tests/test_tool_module_hygiene.py` enforces this.

### Tool pattern

```python
from fastmcp import FastMCP
from ..client import agent_path, api_request, handle_api_errors

def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def my_tool(thing_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Tool docstring becomes MCP tool description."""
        return await api_request("GET", agent_path(env_id, "some", "resource", thing_id), agent_token=agent_token)
```

- `api_request()` is the only place a tool talks to httpx. It sends the request, calls
  `raise_for_status()` and returns `resp.json()` (`stream=True`: the parsed NDJSON action log;
  `raw=True`: the `httpx.Response`, no status check).
- `@handle_api_errors` (directly under `@mcp.tool()`) turns every exception into the
  `{"error", "status_code", "detail"}` result shape. Do not write `try/except` in tools.
- **Never build a path with an f-string.** `agent_path(env_id, *segments)`,
  `agent_collection_path()` and `api_path(*segments)` percent-encode each segment
  (`quote(seg, safe="")`) and raise `InvalidPathError` before any request is made for a segment
  that is empty or contains a `.` / `..` part — bare (`..`), inside a value (`../containers/abc`,
  `a/../b`, `..\x`) or percent-encoded at any depth (`%2e%2e`, `..%2Fx`, `%252e%252e`).
  Pass segments separately — `agent_path(env_id, "images", image_id, "history")` — a `/` inside a
  segment is encoded to `%2F` (image references such as `ghcr.io/org/app:tag` need that).
  IDs come from the model; interpolating them let `remove_volume("../containers/abc")` send
  `DELETE /api/agents/0/containers/abc` (httpx removes dot segments). Encoding the slash is not
  enough either: Arcane decodes path parameters and the Docker client `path.Join`s them into its
  own URL, so the traversal would just happen one hop later — hence rejection.
  That Docker client also trims the ID first (`strings.TrimSpace`), so a segment is refused as
  well when it starts or ends with whitespace, when a `/`-separated part of it is `.` / `..`
  once stripped (`a/ ../b`), or when it contains a control character — `" ../containers/abc"`,
  `"..\n"`, `%20..%2Fx`. A space inside a name (`a b`) is fine. Segments longer than `MAX_SEGMENT_LENGTH` (1024) are refused, and
  `InvalidPathError` messages quote at most 80 characters of the value.
- `api_request()` re-checks every path (no `?`, `#`, backslash, empty segment such as a leading
  `//`, nor any segment the builders would refuse at any depth of percent-decoding), including
  endpoints replayed from a confirmation token.

### Tests that guard this

- `tests/test_spec_routes.py` — drives **every** registered tool with dummy arguments and checks
  each request (route, method, query params, body fields) against `docs/arcane-openapi-v3.1.1.json`.
  A new tool is covered automatically; a deliberate mismatch must be listed in `KNOWN_DRIFT`.
- `tests/test_path_traversal.py` — feeds traversal payloads into every string argument of every
  tool: a path argument must be refused (no request, no token), any other argument must not change
  the route.
- `tests/test_tool_module_hygiene.py` — static check that tool modules contain no `httpx`,
  `require_client`, `raise_for_status`, `try` blocks, hand-built paths or direct token-store use.
- `tests/test_budget.py` — property-style check that any result shape fits the response budget.
- `tests/test_budget_all_tools.py` — drives **every** tool against oversized answers (JSON and
  NDJSON stream): no result, proposal or confirmation may exceed the budget.
- `tests/test_list_tools.py` — the list contract. `LIST_TOOLS` names every list tool; each must
  have `limit` / `start` / `detail`, return the `fetch_list` envelope with compact items, keep its
  description under 300 characters and describe every parameter. Every tool is driven once and
  each GET is looked up in the spec: a tool that reads a list endpoint must be in `LIST_TOOLS`
  or justified in `OTHER_LIST_READERS`.
- `tests/test_hermes_tools.py` — 30 tool names one deployment filters on are **pinned** (do not
  rename them); their default results are measured against realistic amounts of data
  (`uv run python -m tests.hermes_report` prints the table kept in `NOTES.md`) and their schemas
  together must stay under `MAX_TOTAL_SCHEMA`.
- `tests/test_acceptance_phase3.py` — the "radarr" scenario on 40 full-size projects.
- `tests/payloads.py` — full-size example records generated from the spec's response schemas.
- `tests/conftest.py` — autouse fixtures clear the project-resolution cache and replace
  `workflows.sleep` / `clock` so no test waits. The `mcp` fixture registers every resource module (`RESOURCE_MODULES`);
  `operations` is added per test with `register_operations(mcp)`; `full_mcp` /
  `build_full_server()` is every tool module plus the budget middleware. There is no API-version pinning:
  the server speaks v3 only and `ARCANE_API_VERSION` is not read anywhere.

### Key conventions

- **`env_id: str = "0"`** on every resource tool (string, NOT int — the API uses UUIDs for remote agents)
- **`agent_token: str | None = None`** on every resource tool (passed as `X-Arcane-Agent-Token` header for remote agent auth)
- **Error handling:** always return a dict, never raise — `@handle_api_errors` does it.
- **List tools** take the filters the v3.1.1 spec has (snake_case arguments mapped to the API's
  camelCase names), plus `limit: int = 50`, `start: int = 0`, `detail: bool = False`, and return
  `fetch_list`'s `{total, returned, start, limit, has_more, items}` with **compact** items
  (a projector built from `listing.pick` / `nested` / `short_id` / `clip`). Every filter must be
  checked against the spec in a test (`tests.spec_utils.load_spec().accepts_query_param`).
  Events are requested newest first and take a client-side `since`; vulnerability lists default
  to worst first; `list_containers(project=...)` is sent as the compose-project `label` filter.
- **Descriptions are schema, and the schema is sent with every request.** A tool docstring is one
  or two sentences (what it returns, what the item id is for). Per-parameter guidance goes into
  the argument: `search: Annotated[str | None, Field(description="...")] = None`; use
  `listing.Limit` / `Start` / `Detail` / `Order` for the shared ones. No `ge=` / `le=` on tool
  arguments — a bad value must come back as an `{"error": ...}` result, not a validation error.
- **Container tools take `container`** — a name or ID (full or the 12-character one the lists
  show); Arcane hands it to Docker's inspect. `update_container` resolves it to the ID first
  (`resolve_container_id`) because that endpoint matches IDs only. Scan reports and ignore
  records are keyed by the complete image ID: use `resolve_image_id`.
- **Project tools take `project: str`** — a name or UUID — and start with
  `ref = await resolve_project(project, env_id, agent_token)`; use `ref.id` in the path. A failed
  or ambiguous resolution is an `{"error", "candidates", "hint"}` result and nothing else is sent.
  Never shorten or guess a project id; Arcane has no name prefix rule.
  A tool that **changes** a project passes `fresh=True` (the 60 s cache serves reads only); a gated
  tool that sends no GET of its own also passes `verify=True` (a UUID is checked, so an unknown one
  gets no token). `confirm_operation` clears the cache after everything it executes.
- **Response size budget:** `@handle_api_errors` shortens any result above
  `ARCANE_MCP_MAX_RESPONSE_CHARS` (default 20000; `0` disables) and marks it `truncated` with a
  `hint`; the server also installs `budget.ResponseBudgetMiddleware` for tools without the decorator.
  Lists lose items, long strings keep head and tail, big dicts lose trailing keys
  (`"...": "N more keys omitted"`); `confirmation_token` / `operation_hash` are never cut. The budget
  is per representation (text block and `structuredContent` each).
- **Streams:** `api_request(..., stream=True)` reports `success: false, incomplete: true` for a body
  that ends without `{"done": true}` or an error line — never treat "no error" as success.
- **Long executors** call `safety.report_progress(message)`; `confirm_operation` forwards it as MCP
  progress notifications.
- **Multi-step gated operations** register an executor (`safety.register_executor`, see
  `workflows.py`) and call `propose_operation(executor=..., executor_args=...)` — one
  confirmation for all steps.
- **Destructive tools** (`remove_*`, `prune_*`) use a three-layer safety system: confirmation tokens (two-step handshake via `confirm_operation()`), dry-run default on prune tools, and structured audit logging to `~/.arcane-mcp-audit.log`.

---

## Actual Project Structure

```
src/arcane_mcp/
├── __init__.py
├── server.py              # FastMCP entrypoint — calls all register() functions
├── client.py              # httpx client factory, path builders, api_request, error handling, pagination
├── budget.py              # response size budget (ARCANE_MCP_MAX_RESPONSE_CHARS) + FastMCP middleware
├── listing.py             # fetch_list(): bounded paging, one list shape, compact projection helpers, Limit/Start/Detail/Order
├── events.py              # event lists: compact items, newest-first default, client-side `since`
├── resolve.py             # resolve_project(): project name or UUID -> project id (cached 60 s); image / container ID lookups
├── safety.py              # confirmation tokens, propose_operation, named executors, audit log
├── workflows.py           # multi-step executors run after one confirmation (update_project_images)
└── tools/
    ├── __init__.py
    ├── activities.py      # 7 tools: list_activities, get_activity, cancel_activity, clear_activity_history, list_events, get_environment_events, delete_event
    ├── containers.py      # 18 tools: list, inspect, create, start, stop, restart, kill, pause, unpause, remove, redeploy, commit, update, exec, logs, stats, set_auto_update, counts
    ├── environments.py    # 5 tools: list, get, create, update, remove
    ├── images.py          # 19 tools: list, inspect, pull, remove, tag, prune, counts, build, search, upload, history, export, attestations, scan_vulns, get_vulns (paged list), vuln_summary, check_update, check_all_updates, update_summary
    ├── networks.py        # 9 tools: list, create, inspect, remove, connect, disconnect, prune, counts, topology
    ├── ports.py           # 1 tool: list_ports
    ├── projects.py        # 20 tools: list, find_project, projects_with_updates, update_project_images, get, deploy, redeploy, update, remove, counts, down, restart, build, archive, unarchive, pull_images, compose, file, update_services, runtime
    ├── registries.py      # 6 tools: list, create, get, update, delete, test
    ├── system.py          # 9 tools: get_docker_info, get_docker_version, prune_system, health, check_upgrade, trigger_upgrade, start_all, start_stopped, stop_all
    ├── updater.py         # 3 tools: run, status, history
    ├── volumes.py         # 18 tools: list, create, inspect, remove, prune, counts, sizes (list), usage, list_backups, create_backup, restore_backup, delete_backup, download_backup, browse, read_file, create_dir, upload, delete_file
    ├── vulnerabilities.py # 6 tools: summary_all, list_all, ignore, list_ignored, unignore, scanner_status
    └── webhooks.py        # 5 tools: trigger, list, create, update, delete
```

---

## Environment & Auth

- `.env` holds `ARCANE_API_KEY` and `ARCANE_BASE_URL` — already in `.gitignore`
- Auth via `X-Api-Key` header (NOT Bearer token), added at client construction
- Remote agents send `X-Arcane-Agent-Token` header via `api_request(..., agent_token=agent_token)`
- Default Arcane port: 3552 (`http://localhost:3552`)
- API is multi-tenant: `/api/agents/{env_id}/{resource}`. **v3+ only** — the v2 `/api/environments`
  routes were dropped in 1.0.0 (Arcane 2.x users must pin `0.4.0`).
- Environment "0" = default local. Remote agents use UUIDs.
- Interactive API docs live **in the Arcane UI** at Settings → API Keys → API Reference
- The full OpenAPI spec is served at `GET /api/openapi.json` — the fastest way to settle any
  contract question (field names, content types, method). Do not guess at payload shapes.

### API targeting (v3 only)

Arcane **v3.0.0** renamed `/api/environments` → `/api/agents` (PR #4731), moved resource *actions*
onto query parameters, and switched project update to `PATCH`. **1.0.0 dropped v2 entirely** — there
is no runtime branching left.

| Helper | Returns |
|---|---|
| `agent_path(env_id, *segments)` | `/api/agents/{env_id}/seg/seg` (each segment encoded and validated) |
| `agent_collection_path()` | `/api/agents` (no `env_id`) |
| `api_path(*segments)` | `/api/seg/seg` for routes outside an environment (`events`, `registries`) |
| `await api_request(method, path, params=, json=, files=, stream=, raw=, agent_token=)` | parsed response; raises on failure |
| `await try_api_request(method, path, ...)` | `(body, None)` or `(None, error result)` — for an optional second call |
| `await listing.fetch_list(path, params=, limit=, start=, compact=, detail=, ...)` | `{total, returned, start, limit, has_more, items}` — what every list tool returns |
| `await resolve.resolve_project(ref, env_id)` | `ProjectRef(id, name, matched)` for a project name or UUID; raises an error result otherwise |
| `await events.fetch_events(path, severity=, event_type=, since=, ...)` | `fetch_list` for the two event lists: newest first, client-side `since` |
| `await resolve.resolve_image_id(ref, env_id)` / `resolve_container_id(ref, env_id)` | the complete Docker ID, for the endpoints that need one (scan reports, ignore records, container update) |

The path helpers are synchronous and make no request.

Three things about v3 that bite:

- **Actions are query params**, not sub-paths: `POST /containers/{id}?action=start`,
  `POST /projects/{id}?action=down|restart|archive|unarchive|updateservices`,
  `POST /system/containers?action=startall|startstopped|stopall`. Project up/redeploy/pull is
  `POST /projects/{id}/deploy?action=...` with a `ProjectDeployOptions` body.
- **Lists paginate at 20** with a `pagination.hasNextPage` envelope. Any tool that lists things must
  go through `listing.fetch_list`, which pages up to the tool's `limit` and always reports
  `total` / `has_more`, so an agent never silently sees the first 20 of 35.
- `GET /system/health` is gone — **HEAD** only.

Resolve endpoints at **proposal time** when storing them on a confirmation token, so the token
carries the fully-qualified, already-encoded path. There is no version detection: the v2 code paths
(`detect_api_version`, `ARCANE_API_VERSION`) were removed.

---

## Arcane API Key Endpoints

Base: `/api/agents/{env_id}` — always build routes with `agent_path()`. The full spec is at `GET /api/openapi.json`.

| Resource | Endpoints (verified against `docs/arcane-openapi-v3.1.1.json` by `tests/test_spec_routes.py`) |
|----------|-----------|
| Containers | GET `/containers`, GET `/containers/counts`, GET `/containers/{id}`, POST `/containers`, POST `/containers/{id}?action=start\|stop\|restart\|kill\|pause\|unpause`, POST `/containers/{id}/redeploy\|commit\|update`, PUT `/containers/{id}/autoupdate`, DELETE `/containers/{id}` |
| Images | GET `/images`, GET `/images/counts`, GET `/images/search`, GET `/images/{id}`, POST `/images/pull\|prune\|build\|upload`, DELETE `/images/{id}`, POST `/images/{id}/tag`, GET `/images/{id}/history\|export\|attestations\|vulnerabilities\|vulnerabilities/summary`, POST `/images/{id}/vulnerabilities/scan`, GET `/images/updates/check\|summary`, POST `/images/updates/check?action=all` |
| Volumes | GET `/volumes`, GET `/volumes/counts\|sizes`, GET `/volumes/{name}`, GET `/volumes/{name}/usage\|workspace\|workspace/file`, POST `/volumes`, POST `/volumes/prune`, DELETE `/volumes/{name}`, GET/POST `/volumes/{name}/backups`, POST `/volumes/{name}/backups/{backupId}?action=restore`, DELETE `/volumes/backups/{backupId}`, GET `/volumes/backups/{backupId}/download` |
| Networks | GET `/networks`, GET `/networks/counts\|topology`, GET `/networks/{id}`, POST `/networks`, POST `/networks/prune`, DELETE `/networks/{id}`, POST `/networks/{id}?action=connect\|disconnect` |
| Projects | GET `/projects`, GET `/projects/counts`, GET `/projects/{id}`, **POST `/projects` (multipart — see below)**, **PATCH** `/projects/{id}` (JSON), DELETE `/projects/{id}`, POST `/projects/{id}?action=down\|restart\|archive\|unarchive\|updateservices`, POST `/projects/{id}/deploy?action=redeploy\|pull`, POST `/projects/{id}/build`, GET `/projects/{id}/compose\|runtime\|workspace/file` |
| System | GET `/system/docker/info`, HEAD `/system/health`, POST `/system/prune`, GET `/version`, POST `/system/containers?action=startall\|startstopped\|stopall`, GET `/system/upgrade/check`, POST `/system/upgrade/jobs` |
| Activities | GET `/activities`, GET `/activities/{id}`, POST `/activities/{id}?action=cancel`, DELETE `/activities/history` |
| Updater | GET `/updater/status\|history`, POST `/updater/run` |
| Vulnerabilities | GET `/vulnerabilities/all\|summary\|scanner\|ignored`, POST `/vulnerabilities/ignored`, DELETE `/vulnerabilities/ignored/{id}` |
| Webhooks | GET/POST `/webhooks`, PATCH/DELETE `/webhooks/{id}` (the v2 `/api/webhooks/trigger/{token}` route is gone) |
| Ports | GET `/ports` |
| Environments | `/api/agents` itself (`agent_collection_path()`): GET, POST; `/api/agents/{id}` (`agent_path(id)`): GET, PATCH, DELETE |
| Events (global) | GET `/api/events`, GET `/api/events/agent/{id}`, DELETE `/api/events/{id}` — `api_path("events", ...)` |
| Registries (global) | GET/POST `/api/registries`, GET/PATCH/DELETE `/api/registries/{id}`, POST `/api/registries/{id}?action=test` — `api_path("registries", ...)` |

### Project create is multipart-only

`POST /projects` has taken **`multipart/form-data`** since Arcane v2.8.0, and there is no JSON
variant (a JSON body returns `422 cannot read multipart form`). Two mandatory text parts, exactly
one each:

| Part | Content |
|---|---|
| `project` | JSON string: `{"name": "...", "composeContent": "<compose yaml>", "envContent"?, "directory"?, "tags"?}` |
| `manifest` | JSON string workspace manifest; send `{"fileChanges": []}` for a plain create |

The compose text lives in `composeContent` **inside the `project` part** — there is no top-level
`compose` field on any version. Optional `files` parts are real uploads referenced by
`manifest.fileChanges[].uploadIndex`. Success is `200`, not `201`.

Confirmation tokens carry an `encoding` (`"json"` or `"multipart"`) so `confirm_operation()` replays
the body correctly; `multipart` bodies must be a flat `dict[str, str]`.


---

## Destructive Operations — Safety Pattern

Any tool that removes, prunes, force-stops, or overwrites must:

Destructive and high-risk writes do **not** execute on call. They propose, then require a second call.

1. The tool ends with `return await propose_operation(...)` (`safety.py`) — the one place a
   confirmation token is created — passing the action, target, fully-built endpoint (`agent_path`),
   method, body, params, `encoding`, and optionally a custom `warning` and `extra` response keys.
2. It returns the proposal dict: `confirmation_token`, `operation_hash`, `classification`,
   `warning`, `target`, `action` — plus the `extra` keys (`risk_level`, `plan` for compose). Nothing is sent.
3. The caller then invokes `confirm_operation(token=..., operation_hash=...)`, which consumes the
   token, re-checks the resource hash, replays the request, and writes the audit events.

Example shape from `projects.py`:
```python
@mcp.tool()
@handle_api_errors
async def remove_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
    """Remove a Compose project. project: name or UUID."""
    ref = await resolve_project(project, env_id, agent_token)
    return await propose_operation(
        action="remove_project",
        target=ref.id,
        endpoint=agent_path(env_id, "projects", ref.id),
        method="DELETE",
        env_id=env_id,
        agent_token=agent_token,
    )
```

Tokens live in memory, expire after 120 s, and are bound to the operation hash (which covers action,
target, body and params) — changing any argument invalidates the token.

---

## Security

- `.env` must stay gitignored (already is)
- Auth via `X-Api-Key` — never expose in URLs, return values, or logs
- `exec_in_container` is high-privilege — returns API-gap notice (Arcane API doesn't expose exec). Use SSH workaround.
- `ARCANE_API_KEY` is a secret; treat it like a password

---

## Hivemind Memory

Use per-project agent ID `arcane-mcp-<role>` (e.g. `arcane-mcp-orchestrator`, `arcane-mcp-fixer`).

Useful memory keys:
- `arcane.containers.recent` — recently inspected container IDs
- `arcane.preferences.log_tail` — default log tail lines
- `arcane.preferences.default_env_id` — default environment ID (usually "0")
- `arcane.history.destructive` — `{action, target, timestamp}` logs

**Read before:** listing containers, destructive operations
**Write after:** destructive ops, preference changes, container inspections by name

---

## Naming Conventions

- Tool names: `snake_case`, verb-first (`list_`, `get_`, `create_`, `remove_`, `start_`, `stop_`)
- Keep docstrings concise — they become MCP tool descriptions in the schema

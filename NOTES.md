# Working notes — arcane-mcp 2.0 hardening

Running log of decisions, deviations from the brief, and facts later phases rely
on. Append; do not delete other phases' notes.

## Phase 1 — Baseline and API ground truth

### Environment

* Branch `claude/trusting-keller-vrmlia`, based on upstream `MikeCase/arcane-mcp`
  `main` at `f6a31e1`.
* **This repo is not (yet) a GitHub fork.** The user asked to start without one;
  `origin` is a standalone repository and `upstream` (`MikeCase/arcane-mcp`) is
  configured as a second remote. Nothing has been pushed and no PR opened.
* **No live Arcane server was available** (`ARCANE_BASE_URL` / `ARCANE_API_KEY`
  are not set). Every statement about Arcane's behaviour comes from the saved
  OpenAPI spec or the Arcane Go source at tag `v3.1.1`; nothing was observed on
  the wire. The "live read-only" steps of the brief (Phase 3.8, 9.3) cannot be run.
* Installed: fastmcp 3.3.1, mcp 1.27.1, httpx 0.28.1, pytest-httpx 0.36.2
  (`uv sync --all-extras`; run tools with `uv run ...`).

### Baseline at `f6a31e1` (before any change)

| Check | Result |
|---|---|
| `uv run ruff check .` | clean |
| `uv run ruff format --check .` | clean |
| `uv run mypy src` | **2 errors** (pre-existing, see below) |
| `uv run pytest` | 181 passed |

Pre-existing mypy errors, fixed minimally in the first commit of this phase so
later phases can be green (no behaviour change):

* `src/arcane_mcp/tools/projects.py:69` `var-annotated` — annotated `plan` in
  `_parse_compose_plan` as `dict[str, list[str]]`.
* `src/arcane_mcp/tools/activities.py:145` `arg-type` — `delete_event` passes
  `env_id=None` (events are global). `TokenStore.create` now declares
  `env_id: str | None`, which is what the code already did at runtime.

### How the OpenAPI spec was obtained

The brief's first option (live `GET /api/openapi.json`) was not possible. The
spec was **generated from source**: `getarcaneapp/arcane` checked out at tag
`v3.1.1`, then `go run ./cmd/main.go openapi -f json` in `backend/` (with a stub
`frontend/dist` so the embed compiles). Saved as
`docs/arcane-openapi-v3.1.1.json` — OpenAPI 3.1.0, 326 paths.

* `info.version` says `dev`, not `3.1.1`, because it is a source build; the file
  name carries the real version.
* Paths have no `/api` prefix (`servers[0].url` ends in `/api`).
* The spec declares no response content type for Huma `StreamResponse`
  operations, so "is this NDJSON?" cannot be answered from the spec — see
  `docs/api-notes.md` §2.4 (from the Go source).
* Websocket routes (`/agents/{id}/ws/...`: live logs, stats, terminal) are not in
  the spec at all.

### Deliverables

* `docs/api-notes.md` — per-resource list params / item fields (generated from
  the spec) and the answers to every "confirm" question, with spec path or Go
  `file:line` evidence.
* `docs/fastmcp-notes.md` — FastMCP 3.3.1 facts verified from the installed
  source, with snippets that were actually run.
* `tests/spec_utils.py` — loads the spec; `has_route`, `match`, `query_params`,
  `accepts_query_param`, `query_param_enum`, `request_body_schema`.
* `tests/test_spec_routes.py` — the route guard (below).

### Key findings (details and evidence in `docs/api-notes.md`)

1. `GET /projects` **supports `name=`** in v3.1.1 (exact, case-sensitive, comma
   separated) and `search` (substring over `name`, `path`, `status`, `dir_name`,
   tag names — **not** `compose_project_name`). Also `status`, `updates`,
   `archived`, `tags`, `label`, `sort`, `order`, `start`, `limit`.
2. Project name fields: `name` (resolved compose project name, else normalized
   dir name), `dirName`, `composeName` (only set when it differs from the
   normalized dir name). **Arcane has no `ar-` prefix rule**; do not strip
   prefixes. Resolve by comparing against all three fields, then fall back to
   `GET /projects?label=com.docker.compose.project=<ref>`.
3. **No stop/restart timeout parameter exists** (`action` + `signal` only) →
   remove the `timeout` argument in Phase 6.
4. Container create body: `environment`/`env` = `list["KEY=VAL"]`, `labels` =
   object, `command`/`cmd` = `list[str]`. The API **always starts** the container
   after creating it; there is no start flag.
5. Logs: `GET /agents/{id}/containers/{containerId}/logs/download` exists, takes
   **no parameters**, returns the whole log as `application/octet-stream` text.
   `get_container_logs` is implementable only with client-side tailing.
   No REST stats/exec endpoints (websocket only).
6. **`X-Arcane-Agent-Token` is never needed** with the manager API key: the
   manager injects the environment's stored token itself when proxying → delete
   `agent_token` support entirely in Phase 5.
7. NDJSON (`application/x-json-stream`) is used by exactly five operations:
   project `deploy` (`up|redeploy|pull`), project `build`, project job `run`,
   image `pull`, image `build`. `redeploy` already pulls images first.
8. Updater: `/updater/status` has no schedule. The schedule is
   `GET /agents/{id}/jobs/schedules` → `autoUpdateInterval` (cron) and
   `GET /agents/{id}/jobs` → job `auto-update` (`schedule`, `nextRun`, `enabled`).
9. Prune: no endpoint has a dry-run. Previews must be built from
   `images?inUse=false`, `volumes?inUse=false`, `containers?status=stopped`,
   `networks?inUse=false` and `GET /system/df`.
   **`POST /images/prune` with no body prunes all unused images, not only
   dangling ones** — which is what `prune_images` sends today.
10. Request schemas are `additionalProperties: false`: unknown body fields are a
    422, read-only fields are silently ignored.
11. FastMCP: a tool called through `mcp.call_tool()` directly (as
    `tests/conftest.py::call_tool` does) has **no session**: `ctx.elicit` raises
    `RuntimeError`; a connected client without elicitation support makes it raise
    `McpError(-32600, "Elicitation not supported")`. Both must fall back to token
    mode. Tag filtering is `server.enable(tags=..., only=True)` /
    `server.disable(...)`; the 2.x `include_tags`/`exclude_tags` are gone.

### Route guard design (`tests/test_spec_routes.py`)

Every module under `arcane_mcp.tools` is registered; each tool is called for
real with dummy arguments derived from its own input schema while `pytest-httpx`
answers every request; gated tools are followed through `confirm_operation`.
Each captured request is checked against the spec: route + method, `{param}`
segments must carry a supplied value (no hidden literal sub-routes), query names
and enums, required query params, and top-level body fields (unknown / read-only /
missing-required / wrong JSON type). 127 tools → 127 parametrized cases, plus
self-tests for the helper.

Three strict tables hold all per-tool knowledge — a stale entry fails the suite:
`ARG_OVERRIDES`, `NO_REQUEST_TOOLS`, `KNOWN_DRIFT`. When a later phase fixes a
drift item or removes a stub, the test fails until the entry is deleted.

Notes for later phases:

* Dummy strings are `dummy-<param>`. If `resolve_project` adds a lookup before the
  real call, extend `_catch_all` to return a matching project, or give the
  parameter a UUID via `ARG_OVERRIDES`.
* The guard follows `confirmation_token`. In `elicit` mode the direct
  `mcp.call_tool` path has no session, so the tool must fall back to the token
  flow there (or the fixture must set `ARCANE_MCP_CONFIRM=token`).
* The guard went beyond the brief (which asked for route + method only) by also
  checking query parameters and body fields; that is where most drift was found.

### Route drift found in Phase 1

All routes and methods the tools call **exist** in the v3.1.1 spec — no v2 path
is left. The drift is in query parameters and request bodies. Each item is listed
in `KNOWN_DRIFT` in `tests/test_spec_routes.py` with the same wording.
"422" below is the expected result from Huma's validation, not an observed one.

| Tool | Request | Problem | Effect | Suggested phase |
|---|---|---|---|---|
| `list_containers` | `GET /containers?all=` | `all` is not a parameter | ignored; list always includes stopped containers | 3 |
| `list_webhooks` | `GET /webhooks?start=&limit=` | endpoint takes no query params and is not paginated | ignored; works by accident | 3 |
| `search_images` | `GET /images/search?query=` | parameter is `term` | 400 "term is required" — tool is broken | 6 |
| `pull_image` | `POST /images/pull` | sends `repository`; schema wants `imageName` (+`tag`) | 422 — tool is broken | 6 |
| `tag_image` | `POST /images/{name}/tag` | sends `repo`; schema wants `repository` | 422 — tool is broken | 6 |
| `commit_container` | `POST /containers/{id}/commit` | always sends `repo`; schema wants `repository` | 422 — tool is broken | 6 |
| `build_image` | `POST /images/build` | sends `tag`; schema wants `tags` (array) and requires `contextDir` | 422 — tool is broken | 6 |
| `create_network` | `POST /networks` | always sends top-level `driver`; schema is `{name, options: {driver, ...}}` | 422 — tool is broken | 6 |
| `create_container` | `POST /containers` | `env` and `labels` sent as strings; schema wants array / object | 422 when given (review finding 10) | 6 |
| `create_environment` | `POST /agents` | sends `accessToken` (not a field) and `apiUrl` (read-only) | 422 | 5 |
| `update_environment` | `PATCH /agents/{id}` | same | 422 when either is given | 5 |
| `remove_image` | `DELETE /images/{id}` | sends `force` in a JSON body; it is a query param, no body defined | `force` is ignored | 6 |
| `update_container` | `POST /containers/{id}/update` | sends `{}`; operation has no body (only `?async=`) | harmless noise | 2 |
| `prune_system` | `POST /system/prune` | sends booleans; schema wants `{mode, until}` objects per category | 422 expected (Go decoder alone would accept booleans) | 4 |

Not expressible as a spec mismatch but found on the way (not in `KNOWN_DRIFT`):

* `prune_images` sends no body and no `dangling` query → Arcane defaults to mode
  `all` (prunes every unused image). Send `{"mode": "dangling"}` unless the caller
  asks for all. (Phase 4, with the prune previews.)
* `stop_container` / `restart_container` `timeout`: nothing to send it to (Phase 6).
* `create_volume_backup` and `trigger_upgrade` parse their responses as NDJSON
  streams; those endpoints answer plain JSON. Harmless (the parser accepts a
  single document) but the "stream" label is wrong.
* `create_registry` / `update_registry`: the tool argument is called `password`
  but is sent as `token`, which is the correct field name.

Tools that make no request at all (`NO_REQUEST_TOOLS`):

| Tool | Why |
|---|---|
| `confirm_operation`, `get_operation_status`, `read_audit_log` | local safety helpers, by design |
| `classify_tool` | local lookup; to be deleted (review finding 12) |
| `exec_in_container`, `get_container_stats` | stubs; Arcane offers these over websocket only |
| `get_container_logs` | stub; implementable via `/logs/download` with client-side tail (Phase 6) |
| `trigger_webhook` | stub; trigger routes were removed in Arcane v3 |
| `create_volume_directory`, `delete_volume_file`, `upload_to_volume` | stubs; v3 has `PATCH /volumes/{volumeName}/workspace` instead |

### Deviations from the brief in Phase 1

* Spec generated from source instead of fetched from a live server (no server).
* The two baseline mypy errors were fixed here rather than left for Phase 2, so
  every later phase can require a clean `mypy`.
* `docs/api-notes.md` also covers volume backups, registries, webhooks,
  vulnerabilities, ports and environments, since Phase 3 needs their list params.

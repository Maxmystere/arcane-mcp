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
| `list_containers` | `GET /containers?all=` | `all` is not a parameter | ignored; list always includes stopped containers | 3 — **fixed** (`d8f5cbe`, argument removed) |
| `list_webhooks` | `GET /webhooks?start=&limit=` | endpoint takes no query params and is not paginated | ignored; works by accident | 3 — **fixed** (`6cc548b`, window cut client-side) |
| `search_images` | `GET /images/search?query=` | parameter is `term` | 400 "term is required" — tool is broken | 6 — **fixed** (`28af88b`) |
| `pull_image` | `POST /images/pull` | sends `repository`; schema wants `imageName` (+`tag`) | 422 — tool is broken | 6 — **fixed** (`28af88b`) |
| `tag_image` | `POST /images/{name}/tag` | sends `repo`; schema wants `repository` | 422 — tool is broken | 6 — **fixed** (`28af88b`) |
| `commit_container` | `POST /containers/{id}/commit` | always sends `repo`; schema wants `repository` | 422 — tool is broken | 6 — **fixed** (`81fcc53`) |
| `build_image` | `POST /images/build` | sends `tag`; schema wants `tags` (array) and requires `contextDir` | 422 — tool is broken | 6 — **fixed** (`28af88b`) |
| `create_network` | `POST /networks` | always sends top-level `driver`; schema is `{name, options: {driver, ...}}` | 422 — tool is broken | 6 — **fixed** (`a4d7837`) |
| `create_container` | `POST /containers` | `env` and `labels` sent as strings; schema wants array / object | 422 when given (review finding 10) | 6 — **fixed** (`81fcc53`) |
| `create_environment` | `POST /agents` | sends `accessToken` (not a field) and `apiUrl` (read-only) | 422 | 5 | — **fixed** (`2a45a1c`)
| `update_environment` | `PATCH /agents/{id}` | same | 422 when either is given | 5 | — **fixed** (`2a45a1c`)
| `remove_image` | `DELETE /images/{id}` | sends `force` in a JSON body; it is a query param, no body defined | `force` is ignored | 6 — **fixed** in Phase 4 |
| `update_container` | `POST /containers/{id}/update` | sends `{}`; operation has no body (only `?async=`) | harmless noise | 2 — **fixed** in Phase 4 |
| `prune_system` | `POST /system/prune` | sends booleans; schema wants `{mode, until}` objects per category | 422 expected (Go decoder alone would accept booleans) | 4 — **fixed** in Phase 4 |

Not expressible as a spec mismatch but found on the way (not in `KNOWN_DRIFT`):

* `prune_images` sends no body and no `dangling` query → Arcane defaults to mode
  `all` (prunes every unused image). Send `{"mode": "dangling"}` unless the caller
  asks for all. (Phase 4, with the prune previews.)
* `stop_container` / `restart_container` `timeout`: nothing to send it to — **removed** (`7605129`).
* `create_volume_backup` and `trigger_upgrade` parse their responses as NDJSON
  streams; those endpoints answer plain JSON. ~~Harmless (the parser accepts a
  single document) but the "stream" label is wrong.~~ Not harmless for the
  backup: its record was lost — **fixed** (`2e9573c`); `trigger_upgrade`
  sends a plain JSON request to `/system/upgrade/jobs` and reads JSON.
* `create_registry` / `update_registry`: the tool argument is called `password`
  but is sent as `token`, which is the correct field name.

Tools that make no request at all (`NO_REQUEST_TOOLS`):

| Tool | Why |
|---|---|
| `confirm_operation`, `get_operation_status`, `read_audit_log` | local safety helpers, by design |
| `classify_tool` | local lookup; to be deleted (review finding 12) |
| `exec_in_container`, `get_container_stats` | stubs; Arcane offers these over websocket only — **removed** (`b2aab64`) |
| `get_container_logs` | stub; implementable via `/logs/download` with client-side tail (Phase 6) — **implemented** (`278d4d6`) |
| `trigger_webhook` | stub; ~~trigger routes were removed in Arcane v3~~ the route exists, hidden (see Phase 6 part A) — **removed** (`b2aab64`) |
| `create_volume_directory`, `delete_volume_file`, `upload_to_volume` | stubs; v3 has `PATCH /volumes/{volumeName}/workspace` instead — **removed** (`b2aab64`) |

### Deviations from the brief in Phase 1

* Spec generated from source instead of fetched from a live server (no server).
* The two baseline mypy errors were fixed here rather than left for Phase 2, so
  every later phase can require a clean `mypy`.
* `docs/api-notes.md` also covers volume backups, registries, webhooks,
  vulnerabilities, ports and environments, since Phase 3 needs their list params.

---

## Phase 2 core — request plumbing, path safety, shared proposal

Scope of this step: `client.py`, `safety.py`, and the two exemplar modules
`tools/projects.py` and `tools/operations.py`. The other 12 tool modules are
converted afterwards following the same pattern.

### What exists now

| Where | Name | Purpose |
|---|---|---|
| `client.py` | `agent_path(env_id, *segments)`, `agent_collection_path()`, `api_path(*segments)` | synchronous path builders; every segment percent-encoded with `quote(seg, safe="")` |
| `client.py` | `encode_segment`, `InvalidPathError(ValueError)` | rejects empty, `.`, `..`, and anything that decodes to `.`/`..` at any depth (`%2e%2e`, `%252e%252e`) |
| `client.py` | `api_request(method, path, *, params, json, files, stream, raw, agent_token)` | the one request helper: headers, `raise_for_status`, JSON or NDJSON parsing |
| `client.py` | `handle_api_errors` (decorator), `error_result(exc)` | exceptions -> `{"error", "status_code", "detail"}` |
| `client.py` | `multipart_fields(dict)` | plain form fields in httpx `files=` format |
| `safety.py` | `await propose_operation(...)`, `DEFAULT_CONFIRM_WARNING` | the one place a confirmation token is created |

Removed: `detect_api_version`, `_parse_major`, `_get_version_lock`,
`reset_version_cache`, the version cache globals, `api_prefix`, their tests, and
the `ARCANE_API_VERSION` pin in the test fixtures.

### Path traversal (review finding 4)

Confirmed against httpx 0.28.1: `build_request("DELETE",
"/api/agents/0/volumes/../containers/abc")` has raw path
`/api/agents/0/containers/abc` (pinned by
`tests/test_client.py::test_httpx_normalises_dot_segments`). With the builder,
`../containers/abc` is sent as `..%2Fcontainers%2Fabc` — one segment under the
intended collection — and a bare `..` never produces a request.

`api_request` additionally refuses any path containing `?`, `#` or a dot segment
(literal or `%2e`), so a path assembled without the builders — or replayed from a
stored token — cannot be rewritten into another route either.

Fixed for the project tools and for everything replayed by `confirm_operation`.
**Not yet fixed for the other 12 modules** until they are converted: the
deprecated `env_path` shim they still call does no encoding. Their paginated
list calls already pass through `api_request`'s path check.

### Decisions and deviations

* **`api_request` raises; the decorator converts.** The brief describes one
  helper that both sends the request and returns the error dict. Split in two
  instead: `api_request` raises (`httpx.HTTPStatusError`, `InvalidPathError`,
  ...) and `@handle_api_errors` turns any exception from the tool body into the
  error dict. Reasons: tools that post-process a result (`get_project_compose`
  wraps it) need no "is this an error dict?" check; composite tools planned for
  Phase 3 can tell a failed step from a successful one; and the decorator also
  covers errors raised before the request exists (a rejected path segment).
  `confirm_operation` uses `error_result()` directly because it must write the
  audit event on failure.
* **`propose_operation` is a coroutine** although it awaits nothing yet. Call
  sites are `return await propose_operation(...)`, so Phase 4 can add the
  elicitation mode inside it without touching the tools again.
* **Deprecated shims kept**: `env_path` and `api_collection` (async, no
  encoding) and `_build_headers` stay in `client.py` only so the unconverted
  modules keep working. Delete them when the last module is converted.
* **`a/b`, `foo?x=1`, unicode are encoded, not rejected.** Docker image
  references legitimately contain `/` and `:`; rejecting them would break
  `inspect_image("library/nginx:latest")`-style calls. Only empty and dot
  segments are rejected.

### Behaviour changes in this step (everything else is unchanged)

* Path segments are encoded / rejected for the project tools (the point).
* A tool called without `ARCANE_BASE_URL`/`ARCANE_API_KEY` now returns
  `{"error": "ARCANE_BASE_URL and ARCANE_API_KEY must be set ..."}` instead of
  raising; before, most tools called `require_client()` outside their `try`.
  `list_projects` already returned the dict.
* The warning log line for an HTTP error shows the raw request path including
  the query string.
* `TokenStore.create` / `compute_operation_hash` accept `params: dict[str, Any]`
  (was `dict[str, str]`); type only.

### Not verified

* Whether Arcane's router (Huma) resolves an encoded slash (`%2F`) inside a path
  parameter, e.g. an image reference `library%2Fnginx`. Before this change the
  same input was sent with a literal `/` and addressed a different route, so
  nothing that worked can have regressed — but image names with a slash may need
  the image ID instead. No live server to check.

---

## Phase 2 — integration (all modules converted, shims removed)

### What changed

* **All 14 tool modules** now go through the shared helpers. The remaining 12
  (`activities`, `containers`, `environments`, `images`, `networks`, `ports`,
  `registries`, `system`, `updater`, `volumes`, `vulnerabilities`, `webhooks`)
  were converted the same way as `projects`/`operations`: `@handle_api_errors`
  under `@mcp.tool()`, paths from `agent_path` / `agent_collection_path` /
  `api_path` (one argument per segment), requests through `api_request` /
  `paginate_all`, proposals through `propose_operation`. `src/` shrank by
  ~1000 lines (349 insertions, 1323 deletions against the Phase 2 core commit).
* **Shims deleted** from `client.py`: async `env_path` and `api_collection`.
  `detect_api_version`, `_parse_major`, the version cache/lock,
  `reset_version_cache` and `api_prefix` were already gone; nothing reads
  `ARCANE_API_VERSION` (`tests/test_client.py::test_no_v2_leftovers`).
* `tests/conftest.py`: the `mcp` fixture registers every resource module
  (`RESOURCE_MODULES`, 13 modules; it was 8). `operations` stays opt-in through
  `register_operations()` because it binds the token store and audit log when
  registered.

### Proof that nothing else changed

Each of the 127 tools was called with four argument sets (all arguments,
all booleans false, required arguments only, `dry_run=True`) against a 200 and a
500 response, once on the pre-conversion modules (commit `80db8a4`, in a
throw-away worktree) and once on the converted ones — 1016 cases. For every
case the tool result (token masked), and each request's method, raw path +
query, `X-Arcane-Agent-Token` header, content type and body were identical.
Gated tools were followed through `confirm_operation`. The script lived in the
scratchpad and is not part of the repo.

The path-safety tests the converting agents wrote were also run against the
unconverted modules (before the stricter rule below): 297 of them failed there (the rest are cases the old code happened to get right, such
as unicode names), so they are real fail-before regressions.

### Path traversal: dot parts inside a value are now rejected, not encoded

The Phase 2 core step encoded `../containers/abc` as one segment
(`..%2Fcontainers%2Fabc`). Reading the Arcane v3.1.1 source showed that is not
enough:

* `backend/internal/bootstrap/router_bootstrap.go:129` creates the Echo router
  with `UnescapePathParamValues: true`, and Echo v5 matches on `URL.RawPath`.
  So `DELETE /api/agents/0/volumes/..%2Fcontainers%2Fabc` matches
  `/agents/{id}/volumes/{volumeName}` and the handler receives
  `volumeName = "../containers/abc"`. No path parameter in the spec has a
  `pattern`, and `volume.Service.DeleteVolume` passes the name on unchanged.
* The Docker client (`moby/moby/client` v0.6.3) builds its URL with
  `path.Join(basePath, "/v"+version, "/volumes/"+name)` (`client.go`
  `getAPIPath`), which removes dot segments: the daemon would be asked for
  `DELETE /v1.xx/containers/abc?force=1`.

So an encoded traversal would very likely still reach another Docker route, one
hop later. `encode_segment` therefore rejects any value with a `.` / `..` part
between `/` or `\` separators, at every level of percent-decoding
(`../containers/abc`, `a/../b`, `..%2Fx`, `%2e%2e%2fx`, `..\x`), and
`api_request`'s final path check does the same for prebuilt/replayed paths.
A plain `/` is still encoded and allowed: image references
(`ghcr.io/org/app:tag`) need it, and the same router setting means
`inspect_image("library/nginx")` now reaches the `{imageId}` route with the
decoded name (before, the literal `/` addressed a route that does not exist).
This supersedes the "encoded, not rejected" bullet in the Phase 2 core section
for values containing dot parts, and answers its "Not verified" item about
`%2F` — from source only; **no live server was available to confirm either
point.**

Tests: `tests/test_client.py::test_dot_parts_inside_a_segment_are_rejected`,
`tests/test_tools/test_volumes.py::test_remove_volume_traversal_cannot_reach_containers_route`
(the review's exact case: error result, no token, no request), and
`tests/test_path_traversal.py`, which puts five traversal payloads into every
string argument of every registered tool and requires either a refusal (no
request, no token) or an unchanged route. Twenty per-module tests written
against the earlier "encode" rule were changed to a slash-only payload
(`up/containers/abc`); they still check single-segment encoding and the
`confirm_operation` replay.

### Guards added

* `tests/test_tool_module_hygiene.py` — AST check over the 13 resource modules:
  no `httpx`, `require_client`, `get_client`, `get_token_store`,
  `compute_operation_hash`, `parse_stream_response`, `raise_for_status`,
  `_build_headers`, no `try` block, no path built by f-string/concatenation or
  pre-joined literal, every `api_request` / `paginate_all` /
  `propose_operation(endpoint=)` path comes from a builder, and every tool that
  uses a helper has `@handle_api_errors` directly under `@mcp.tool()`. The
  checker is tested against each old pattern.
* `tests/test_spec_routes.py` exercises all 127 registered tools (116 send a
  request that is checked against the spec, 11 are listed in `NO_REQUEST_TOOLS`
  with a reason); `test_every_tool_module_is_registered_by_the_server` ties that
  set to the real server.

### Remaining exceptions (justified)

* `tools/operations.py` — `confirm_operation` keeps one `try/except` and reads
  the token store directly: it replays a stored endpoint and must write the
  audit record on failure (it uses `client.error_result`). It is the only module
  exempt from the hygiene test. Its resource-hash block is still dead code;
  Phase 4 deletes it.
* `client._build_headers` stays as `api_request`'s private helper (two upstream
  tests cover it); no tool module imports it. `require_client` is called only
  by `api_request`.
* The seven stub tools (`exec_in_container`, `get_container_logs`,
  `get_container_stats`, `trigger_webhook`, `create_volume_directory`,
  `upload_to_volume`, `delete_volume_file`) have no decorator: they build no
  path and send nothing. (The brief says six stubs; there are seven.) Phase 6
  removes them.

### Deviations and things left for later phases

* **Behaviour change beyond encoding** (both recorded above): values with dot
  parts are refused instead of sent; a tool called without
  `ARCANE_BASE_URL`/`ARCANE_API_KEY` returns `{"error": ...}` instead of
  raising. `delete_webhook`'s proposal dict has the same six keys in a
  different order.
* Kept on purpose, with a `TODO(phase 5/6)` where it applies: `list_containers`
  and `list_networks` do not forward `agent_token` (finding 8);
  `create_environment` / `update_environment` send `agent_token` as the
  `accessToken` body field (which the v3.1.1 schema does not have —
  `KNOWN_DRIFT`); registry tools accept `env_id` but registries are global, so
  it is never part of the URL and is not validated; `remove_image` sends
  `force` as a DELETE body (`KNOWN_DRIFT`: it should be a query parameter);
  `update_registry` returns its "No update payload provided." warning before the
  ID is looked at.
* A slash without dot parts in an ID (`a/b`) is encoded, not refused, for every
  resource — only images need it. Arcane decodes it and the Docker client asks
  for `/volumes/a/b`, which stays under the same collection (not checked
  against a daemon). Refusing `/` outside image references would be stricter
  and can be done when Phase 3 introduces name resolution.
* The CHANGELOG has no entry for these changes yet (Phase 8 writes 2.0.0).
* Existing tests that call `register_operations()` without isolating the audit
  log still append to `~/.arcane-mcp-audit.log` (pre-existing; Phase 4).

---

## Phase 1-2 review fixes (after two adversarial reviews)

### Fixed

* **Whitespace / control characters hid a dot segment (major).** `encode_segment`
  compared each part with `.` / `..` exactly, so `" ../containers/abc"`, `"..\n"`
  and `"\t.."` were accepted and sent as `%20..%2Fcontainers%2Fabc` etc.
  Verified in source: Arcane's Echo router unescapes path parameters
  (`router_bootstrap.go:129`), `volume.Service.DeleteVolume` passes the name on,
  and moby client v0.6.3 `VolumeRemove` calls `trimID` (`utils.go:28`,
  `strings.TrimSpace`) before `cli.delete("/volumes/"+id)`, whose `getAPIPath`
  does `path.Join` — so the daemon would get `DELETE /v1.xx/containers/abc`.
  `trimID` is also used by container and network removal. (Source reading plus
  the reviewer's fake-daemon PoC; no live Arcane.) Now refused, at every level
  of percent-decoding: a value that starts or ends with whitespace, a
  `/`- or `\`-separated part that is `.` / `..` after stripping, and any C0/C1
  control character, DEL, U+2028 or U+2029. A space inside a name is still
  encoded and allowed. Tests: `tests/test_client.py::test_whitespace_padding_and_control_characters_are_rejected`,
  five new payloads in `tests/test_path_traversal.py::PAYLOADS` (every string
  argument of every tool), four new names in
  `tests/test_tools/test_volumes.py::test_remove_volume_traversal_cannot_reach_containers_route`.
* **`_check_request_path` gaps (minor).** It now refuses empty segments (so
  `//evil.example/x`, which httpx reads as a network-path reference, and
  trailing slashes), backslashes, and paths with more layers of
  percent-encoding than it peels (it silently accepted them before; the builder
  already refused). It shares one checker with `encode_segment` and peels one
  round more, because its input is already encoded once
  (`test_builder_output_always_passes_the_request_path_check`). The reviewer's
  literal example (`%25` repeated nine times before `2e`) is not nine layers —
  it decodes to `%%%%%%%%.` in two rounds and is not a dot segment; the gap was
  real for genuinely nested encoding (`%252525...2e`), which is what the test
  uses.
* **Unbounded echo in `InvalidPathError` (minor).** Messages quote at most the
  first 80 characters plus the length; segments longer than
  `client.MAX_SEGMENT_LENGTH` (1024) are refused up front. Tests:
  `test_oversized_segment_is_rejected_with_a_short_message`,
  `test_invalid_path_error_quotes_a_bounded_prefix`,
  `test_oversized_name_gives_a_small_error_result`,
  `test_api_request_path_error_is_bounded`.

### Not changed

* **Unconfigured client returns `{"error": ...}` instead of raising.** Kept: it
  is the same shape every other failure has (HTTP errors never set `isError`
  either), it is recorded under "Behaviour changes in this step" and pinned by
  `test_handle_api_errors_unconfigured_client`. It needs a CHANGELOG line in
  Phase 8.
* The 1024-character cap and the whitespace/control rule are behaviour changes
  beyond pure encoding, like the dot-part rule before them: such values were
  previously sent to Arcane and now come back as an `Invalid path segment`
  error without a request.

---

## Phase 3 core — list machinery, size budget, project resolution, projects + updater tools

Scope of this step: the shared pieces every list tool uses, plus everything in
`tools/projects.py` and `tools/updater.py`. The list tools of the other modules
are converted afterwards with the same helpers (recipe:
`LISTS.md` in the session scratchpad; the rules are also in `AGENTS.md`).
**No live Arcane was available**: every API statement below comes from
`docs/arcane-openapi-v3.1.1.json` or the Go source at tag `v3.1.1`.

### What exists now

| Where | Name | Purpose |
|---|---|---|
| `budget.py` | `fit_to_budget(result, max_chars=, hint=)`, `max_response_chars()`, `serialized_size()` | shorten a result to `ARCANE_MCP_MAX_RESPONSE_CHARS` (default 20000, `0` = off) |
| `budget.py` | `ResponseBudgetMiddleware`, `install_response_budget(server)` | the same for tools without `@handle_api_errors` |
| `listing.py` | `fetch_list(path, params=, limit=, start=, compact=, detail=, include_total=, paginated=, ...)` | the one list helper; returns `{total, returned, start, limit, has_more, [next_start], items}` |
| `listing.py` | `pick`, `nested`, `short_id`, `clip`, `clean_params` | building blocks for compact projectors |
| `resolve.py` | `resolve_project(ref, env_id)`, `lookup_project`, `rank_suggestions`, `check_reference`, `project_summary`, `clear_cache`, `clock` | project name or UUID -> `ProjectRef(id, name, matched)` |
| `client.py` | `ToolResultError`, `try_api_request` | an exception that carries its tool result; an optional request that returns `(body, error)` |
| `safety.py` | `register_executor`, `get_executor`, `run_executor`; `propose_operation(executor=, executor_args=)` | named multi-step operations behind one confirmation |
| `workflows.py` | `run_update_project_images`, `update_timeout()`, `poll_interval()`, `sleep`, `clock` | the pull -> redeploy -> poll executor |
| `tools/projects.py` | `find_project`, `projects_with_updates`, `update_project_images` (new); `list_projects` filters; `project` instead of `project_id` everywhere | 20 tools (was 17) |
| `tools/updater.py` | `get_updater_status` with `schedule`, `get_updater_history(limit, start, detail)` | |

Tool count: 130 (127 + 3). `paginate_all` was still used by the unconverted
list tools at this point; it is deleted in the integration step below.

### Response size budget — how it is applied and what it measures

* Measured: the JSON text FastMCP puts in the result's text block
  (`pydantic_core.to_json`, the same serializer `fastmcp/tools/base.py` uses),
  in **characters**. FastMCP also sends the same data as `structuredContent`,
  so the bytes on the wire are roughly twice the budget; the budget is about
  what a client shows the model.
* Applied in two places (verified in fastmcp 3.3.1:
  `server/middleware/middleware.py` `Middleware.on_call_tool`,
  `server/server.py:1143` runs the chain for `mcp.call_tool` too):
  `client.handle_api_errors` (every tool that talks to Arcane — works on any
  test server) and `ResponseBudgetMiddleware`, installed by `server.py`, for
  the tools without the decorator. `confirm_operation` also calls
  `fit_to_budget` directly, because test servers have no middleware and a
  confirmed redeploy can return megabytes of logs. Applying it twice is a no-op.
* Rules: list (`items`, or the legacy `data` key of unconverted tools) -> drop
  items from the end, `truncated`, `returned`, `has_more: true`, `next_start`,
  `hint`; `logs` -> keep head and tail lines, `logs_dropped`, marker line
  between them, lines over 500 chars shortened first; `error` results keep
  `error` / `status_code` and shorten `detail`; anything else -> the largest
  string/list fields are shortened, largest first, and named in
  `truncated_fields`; last resort `{"truncated", "hint", "preview"}`.
* **Deviations / decisions**
  * Budgets from 1 to 399 are raised to 400 (`budget.MIN_BUDGET`): below that
    the truncation notice itself does not fit, so "the result fits" could not
    be guaranteed. `0` or negative disables the budget.
  * A truncated top-level list (e.g. `read_audit_log`) becomes
    `{"items": [...], "truncated": true, ...}` — a list cannot carry the
    notice. Untruncated results keep their shape.
  * When not even one list item fits (a `detail=True` record with a whole
    compose file), the first item is kept and its largest fields are
    shortened, instead of returning an empty list.
  * The audit log still receives the full result (review finding 3 — Phase 4).
* Guarantee tested property-style in `tests/test_budget.py`
  (`test_any_result_fits_the_budget`: 300 random shapes x budgets).

### List helper — decisions

* **The list key is `items`**, not Arcane's `data`: the result is this server's
  shape, not a pass-through envelope, and `data` already means "the wrapped
  payload" in `get_project_compose`. `pagination` is replaced by the flat
  `total` / `has_more` / `start` / `limit` / `returned` (+ `next_start`).
* `limit` is clamped to 1000 (`listing.MAX_LIMIT`); `limit < 1` or
  `start < 0` is an `{"error": ...}` result without a request.
* `total` is `null` when the API does not report one (`totalItems = -1`
  without `includeTotal`, un-paginated endpoints with a server-side cap);
  `has_more` then comes from `hasNextPage`. `includeTotal=true` is sent with
  the first page only and only when the caller says the endpoint has it.
* Short IDs: `short_id` gives 12 hex chars without the `sha256:` prefix.
  Arcane passes container, image and network IDs straight to the Docker
  client (`container/service.go:1521`, `image/service.go:255,351`,
  `network/service.go:74`), so a unique prefix works for follow-up calls —
  from source, **not verified against a daemon**. Project (and other Arcane)
  UUIDs are never shortened.

### Project resolution — decisions (`resolve.py`)

* Order: UUID passthrough (no request, not verified by a GET) ->
  `?name=<ref>` -> `?search=<ref>` compared case-insensitively on `name`,
  `dirName`, `composeName` -> `?label=com.docker.compose.project=<ref>`.
  All four lookups send `archived=all` so archived projects resolve
  (`unarchive_project`); `archived=all` is in `service.go:2657`.
* **An exact `name` hit wins** over another project whose `dirName` /
  `composeName` equals the reference (one request in the common case). Two
  rows in the same tier are an ambiguity error. This is a tiering choice, not
  in the brief; without it every resolution would need the search request too.
* **No prefix stripping.** `ar-sync-in` resolves only if a project really has
  that name / dir name / compose name, or its running containers carry that
  compose project label. Otherwise the error lists candidates: the search
  results, or — when the search found nothing — one bounded request
  (`limit=100`, first page only) ranked with `difflib` plus containment, so
  `sync-in` is *suggested* for `ar-sync-in`, never chosen.
* The reference goes through `encode_segment` first: traversal payloads,
  control characters and leading/trailing whitespace are refused before any
  lookup (keeps `tests/test_path_traversal.py` meaningful for `project`).
  A name is only ever sent as a query value.
* Cache: 60 s per `(env_id, ref)`, successes only, monotonic clock
  (`resolve.clock`). *Corrected in "Phase 3 review fixes" below:* the cache is
  cleared when a confirmed operation **executes** (not when it is proposed),
  and tools that change a project never read it.
* Untracked `isDiscovered` compose projects (ID `compose:<name>` in v3.1.1 —
  not an empty ID as first assumed, see the review fixes) are never candidates.

### `update_project_images` — decisions

* **Pull, then redeploy, then poll** — the explicit pull is kept although
  `redeploy` pulls: `RedeployProject` swallows a pull failure
  (`project/service.go:1919-1926`: logs "WARNING: failed to pull project
  images; deploying with local images" and continues), so redeploy alone
  would report success on stale images. `deploy?action=pull` returns the
  joined pull errors as a failed stream, which stops the workflow before
  anything is recreated. If the redeploy's own pull still fails, its warning
  line is surfaced in `redeploy.warnings` and `errors`.
* Both requests send `{}` (`ProjectDeployOptions` is optional). Unlike
  `redeploy_project` it does **not** send `build: true`: the tool is about
  pulled images, not rebuilding local build contexts.
* State is read from `GET /projects/{id}/runtime` (`runtimeServices`: image,
  container id, status) and `GET /projects/{id}/updates` (`status`,
  `updateInfo.hasUpdate`, `updateInfo.serviceUpdates[svc].updateInfo`
  current/latest digest and version). Digests/versions exist only for images
  Arcane has checked; the summary shows what the API provided and nothing
  else. `POST /updater/projects/{id}/check` (forces a registry re-check) is
  **not** called; if Arcane keeps reporting `hasUpdate: true` after the
  redeploy, the run ends as a timeout with `final_status: running`,
  `update_pending: true` — reported, not papered over. *Answered from the Go
  source in "Phase 3 review fixes" below:* a successful pull clears the flag
  for digest updates (`image/service.go:589` ->
  `imageupdate.MarkImageRefUpToDateAfterPull`).
* Done = `status == "running"` and `updateInfo.hasUpdate` is not true.
  *Changed in the review fixes:* a project that was `partially running` before
  and has the same services down afterwards counts as settled.
* `ARCANE_MCP_UPDATE_TIMEOUT` (default 300 s) and
  `ARCANE_MCP_UPDATE_POLL_INTERVAL` (default 5 s; not in the brief).
  `workflows.sleep` / `workflows.clock` are module attributes that the autouse
  `fake_time` fixture replaces.
* The *proposal* step sends two GETs (name lookup, `/updates`) to show the plan
  and to reject an unknown UUID before a token exists.

### For Phase 4 (confirmation modes) — the executor registry

* A token entry now has `executor` (str | None) and `executor_args`
  (dict | None). With an executor, `endpoint` is `""` and
  `method/body/params/encoding` are unused; `TokenStore.create` refuses an
  entry with both or neither. `operation_hash` covers `executor_args`.
* `safety.register_executor(name, async fn(args) -> result)`;
  `workflows.py` registers `"update_project_images"` on import
  (`tools/projects.py` imports it). The entry references the executor **by
  name**, so it stays plain data.
* `confirm_operation` dispatches: `run_executor(entry["executor"],
  entry["executor_args"])` instead of `api_request(...)`; a result dict with
  `success: false` (same convention as a stream) is audited as a failure. In
  `elicit` / `none` mode the same branch must run right after approval — the
  cleanest way is to move "execute a stored entry" (request **or** executor,
  plus the audit events) out of `tools/operations.py` into one function in
  `safety.py` that `propose_operation` and `confirm_operation` both call.
* `update_project_images` must be classified destructive in the Phase 4
  table; `find_project` / `projects_with_updates` are reads.
* Proposals of project tools carry `project_name` (and
  `update_project_images` a `project: {id, name}` and `plan`) — use them for
  the elicitation text ("target name and ID").
* `executor_args` currently contains `agent_token` (like every token entry);
  Phase 5 removes it.

### Updater

* `get_updater_status` = `/updater/status` + `schedule: {cron, job: {id,
  enabled, schedule, nextRun, lastSuccess, lastError, lastRun}}` from
  `/jobs/schedules` (`autoUpdateInterval`) and `/jobs` (job id `auto-update`,
  `scheduler/auto_update_job.go:21`). Both extra calls are optional: on
  failure `schedule` is `null` (or partial) and `schedule_note` says which
  call failed. The note also states that the job only applies updates when
  settings `autoUpdate` and `pollingEnabled` are on — the tool does not read
  the settings to check.
* The spec shows `/jobs` and `/jobs/schedules` answering the bare object
  (`JobListResponse`, `JobScheduleConfig`), not the `{success, data}`
  envelope; the tool accepts both.
* `get_updater_history`: the endpoint only has `limit`, so the tool asks for
  `start + limit + 1` records and cuts the window client-side (`total` is
  `null`). The result carries a `note` that records have no project field and
  that a record id is not an activity id.

### Guard changes

* `tests/test_spec_routes.py::_catch_all` answers `GET .../projects?name=`
  with one project (`RESOLVED_PROJECT_ID`), so tools taking `project` reach
  their real route; `tests/test_path_traversal.py` reuses it, clears the
  resolve cache before each call and skips enum-typed arguments (FastMCP
  rejects other values before the tool runs).
* `tests/test_tool_module_hygiene.py`: `fetch_list` / `try_api_request` paths
  must come from a path builder; `propose_operation` needs `endpoint=` from a
  builder **or** `executor=`, not both.
* `tests/conftest.py`: autouse `clear_resolution_cache` and `fake_time`;
  `PROJECT_ID`, `project_lookup(name)`.

### Not done here / left for later

* Container tools still take `container_id`; "container: name or ID"
  (brief 3.5) and the other list tools are the parallel conversions.
* `README.md`, `CHANGELOG.md` and `.skills/arcane-mcp/SKILL.md` are untouched
  (Phase 8); the skill still describes `paginate_all` and `project_id`.
  `AGENTS.md` was updated.
* `pull_project_images` and `redeploy_project` are still ungated (Phase 4.2).
* The acceptance scenario was run mocked only
  (`tests/test_tools/test_project_lists.py::test_radarr_to_uuid_in_one_small_call`,
  `::test_default_list_of_40_projects_stays_under_the_budget`): `find_project`
  is one tool call (one to three GETs) returning well under 2 KB; `list_projects()`
  over 40 full records (>80 KB raw) returns under 8 KB.

## Phase 3 — integration (every list tool converted, acceptance, measured sizes)

Commits `d8f5cbe..HEAD`. Four parallel conversions (containers/networks/ports,
images/registries/vulnerabilities, volumes/webhooks, activities/events/
environments) were reviewed, made consistent and finished here. **No live
Arcane was available**: API statements come from
`docs/arcane-openapi-v3.1.1.json` and the Go source at tag `v3.1.1`.

Tool count: **130** (127 in 1.0.0 + `find_project`, `projects_with_updates`,
`update_project_images`). `list_image_vulnerabilities`, added during the
parallel conversions, was folded into `get_image_vulnerabilities` (below).
`paginate_all` is deleted.

### Which tools return lists (all 130 classified)

`tests/test_list_tools.py` drives every registered tool once and looks each
`GET` it sends up in the spec. A tool whose request answers with a list must be
in `LIST_TOOLS` or justified in `OTHER_LIST_READERS`; both tables are strict.

* **18 list tools** — `limit` (50) / `start` (0) / `detail` (false), compact
  items, `{total, returned, start, limit, has_more, [next_start], items}`:
  `list_projects`, `list_containers`, `list_images`, `list_volumes`,
  `list_networks`, `list_ports`, `list_events`, `get_environment_events`,
  `list_activities`, `list_volume_backups`, `get_volume_sizes`,
  `list_registries`, `list_webhooks`, `list_environments`,
  `list_all_vulnerabilities`, `list_ignored_vulnerabilities`,
  `get_image_vulnerabilities`, `get_updater_history`.
* **4 other tools read a list endpoint** and are bounded differently:
  `find_project` (at most `MAX_CANDIDATES` compact matches),
  `projects_with_updates` (first page, at most 100 compact projects, `has_more`
  and a hint to `list_projects(updates=...)`), `get_image_history` (one record
  per image layer) and `search_images` (registry search; its request is known
  drift, Phase 6). The last two are limited by the response budget only.
* Everything else returns one object, counts, or an action log; the budget
  covers those (`tests/test_budget_all_tools.py`).

### Changes made while integrating (beyond what the four reports list)

* **`get_image_vulnerabilities` is now the paged list.** It returned the whole
  scan report — megabytes for an image with thousands of findings, shortened
  only by the generic budget, which keeps the *first* fields it meets. The
  deployment in `HERMES.md` registers this tool but not
  `list_image_vulnerabilities`, so the bounded version has to live under the
  old name: `severity` / `search` / `sort` / `order` / `limit` / `start` /
  `detail`, compact findings from `GET .../vulnerabilities/list`, plus `scan`
  (`status`, `scanTime`, `summary` counts) from `.../vulnerabilities/summary`
  (optional: omitted if that request fails). `list_image_vulnerabilities` is
  removed again.
* **`get_volume_sizes` is a list tool** (`name`, `size`, `refCount`; window cut
  client-side — the endpoint has no paging). 300 volumes were 52 KB.
* **`get_activity`** sends the spec's `limit` (new argument `tail`, default 50,
  Arcane caps at 500 — `defaultActivityMessages`,
  `backend/internal/activity/service.go:61`) and returns
  `{activity, messages_returned, [note], messages}` with each message as one
  `"<time> <level> <text>"` line cut to 200 characters. Before: the raw
  envelope with up to 500 full messages (the generic budget would have kept
  the *oldest* lines). `detail=True` returns Arcane's answer unchanged.
* **`list_containers(project=...)`** — the deployment asked for a project
  filter; v3.1.1 has none, so it is sent as
  `label=com.docker.compose.project=<name>`. Arcane's label filter takes a
  single label (`pagination.LabelFilter`, `NoSplit`), so `project` together
  with `label` is refused with an error result instead of silently dropping one.
* **Vulnerability lists are worst first by default**: `list_all_vulnerabilities`
  and `get_image_vulnerabilities` send `sort=severity&order=desc` unless the
  caller names a sort column (`SeverityRank`: CRITICAL=4 … UNKNOWN=0,
  `backend/pkg/vuln/risk.go:84`).
* **Truncation note.** A list cut by the budget says
  `"N of M items shown, K omitted. Continue with start=X, or narrow the request
  with filters. Filters: ..."`. When not even the first item can be shortened
  enough, the result keeps its envelope with an empty list and says so,
  instead of the raw-JSON `preview` of the last resort.
* Smaller compact items: event `title` cut to 120 and `description` to 160
  characters (was: title unbounded, description 200); ignore `reason` to 120;
  updater-history `error` to 200 and at most 3 entries of
  `oldImageVersions` / `newImageVersions` (a `"..."` key says how many more).
* `update_project_images` / `find_project` no longer raise on a list-shaped
  answer (`_record`), found by the oversized-answer guard.
* `fetch_list(extra={...})`: keys a tool adds itself (`note`, `scan`) are now
  inside the budget; `get_updater_history` used to add its note afterwards.

### Tool descriptions (the schema is sent with every request)

* Verified in fastmcp 3.3.1 (probe script, and `tests/test_list_tools.py`): a
  parameter annotated `Annotated[T, pydantic.Field(description="...")]` gets
  that text as `description` in the tool's `inputSchema`; the docstring
  becomes the tool `description` unchanged.
* Every list tool, every tool among the 30 pinned ones and every tool touched
  in this phase now has a one- or two-sentence description (≤ 300 characters,
  guarded) and per-parameter descriptions (≤ 140 characters, guarded).
  `listing.Limit` / `Start` / `Detail` / `Order` are shared types.
* No `ge=` / `le=` on arguments: FastMCP would reject the call with a
  validation error before the tool runs, and the convention is an
  `{"error": ...}` result.
* **Schema size went up, not down** — measured as compact JSON of
  `{name, description, inputSchema}`:

  | revision | all tools | the 30 pinned tools |
  |---|---:|---:|
  | 1.0.0 (`f6a31e1`), 127 tools, no filters | 46,035 | 9,037 |
  | Phase 3 core (`9cd5316`), 130 tools | 52,464 | 12,681 |
  | after the parallel conversions (`6790757`), long docstrings | 78,930 | 29,524 |
  | now (short descriptions, described parameters) | 69,991 | 25,591 |

  The growth is the filters themselves: an optional string parameter costs
  about 60 characters of JSON Schema (`anyOf` / `default`) before its
  description, and the brief asks for every filter the spec has. Moving the
  guidance out of the docstrings saved 13 % against the converted state, but
  the 30 tools are still 2.8 times their 1.0 size. Known remaining savings:
  `agent_token` leaves every schema in Phase 5 (about 70 characters per tool);
  a deployment that wants fewer filters needs a lean variant, which is a
  Phase 7 (toolset) decision. `tests/test_hermes_tools.py` caps the 30 tools
  at 27,000 characters so further growth is a decision.

### Measured result sizes — the 30 tools of the `HERMES.md` deployment

(State after Phase 3. The current table, with the annotation values of each
tool, is in "Phase 4 — integration".)

`uv run python -m tests.hermes_report` (asserted in
`tests/test_hermes_tools.py`). Arcane is mocked with records generated from the
v3.1.1 response schemas (`tests/payloads.py`): **every** optional field
present, 12 labels, free-text fields of 400 characters — heavier than typical
records (a generated container is 6.4 KB; the brief's 138 KB list was about 50
containers), so compact items are at their maximum length. Amounts: 300
containers, 500 images, 120 networks, 600 ports, 300 volumes, 40 projects,
2,000 vulnerabilities (per image and overall), 200 ignore records, 200 update
records, 300 activities (705 KB), 300 events, an activity with 500 messages of
1,400 characters, deploy streams of 300 lines of 400 characters.

"1.0 result" is what the old tool handed over for the same data: every page
merged (lists), the raw answer (objects), every log line (streams).
"Default result now" is the text block of a call with default arguments;
budget 20,000 characters, the client's spill limit is 50,000.

| tool | answer | 1.0 result (chars) | default result now (chars) | what the default result holds | schema (chars) |
|---|---|---:|---:|---|---:|
| `list_containers` | list | 1,921,915 | 13,145 | 50 of 300 items | 2,239 |
| `get_container_counts` | object | 149 | 149 |  | 304 |
| `list_images` | list | 2,341,557 | 19,880 | 42 of 500 items, cut by the budget (has_more, next_start) | 1,746 |
| `get_image_counts` | object | 162 | 162 |  | 283 |
| `list_networks` | list | 402,353 | 7,690 | 50 of 120 items | 1,397 |
| `get_network_counts` | object | 65 | 65 |  | 283 |
| `list_ports` | list | 239,141 | 9,865 | 50 of 600 items | 1,182 |
| `list_volumes` | list | 853,271 | 4,665 | 50 of 300 items | 1,526 |
| `get_volume_counts` | object | 65 | 65 |  | 299 |
| `get_volume_sizes` | list | 51,941 | 3,390 | 50 of 300 items | 634 |
| `list_projects` | list | 464,548 | 10,614 | 40 of 40 items | 2,046 |
| `get_project_counts` | object | 140 | 140 |  | 294 |
| `get_docker_info` | object | 10,082 | 10,082 |  | 291 |
| `check_image_update` | object | 1,834 | 1,834 |  | 367 |
| `get_image_update_summary` | object | 109 | 109 |  | 285 |
| `get_updater_status` | object | 251 | 459 |  | 423 |
| `get_updater_history` | list | 606,901 | 19,229 | 24 of unknown total items, cut by the budget (has_more, next_start) | 740 |
| `get_image_vulnerabilities` | list | 3,041,263 | 15,396 | 50 of 2000 items | 1,516 |
| `get_vulnerability_summary` | object | 709 | 709 |  | 422 |
| `get_vulnerability_summary_all` | object | 181 | 181 |  | 317 |
| `list_all_vulnerabilities` | list | 3,713,593 | 19,912 | 40 of 2000 items, cut by the budget (has_more, next_start) | 1,882 |
| `list_ignored_vulnerabilities` | list | 169,401 | 19,735 | 42 of 200 items, cut by the budget (has_more, next_start) | 1,179 |
| `get_scanner_status` | object | 72 | 72 |  | 279 |
| `list_activities` | list | 704,771 | 19,788 | 40 of 300 items, cut by the budget (has_more, next_start) | 1,690 |
| `get_activity` | object | 845,772 | 14,502 | latest 50 of 500 log messages | 615 |
| `list_events` | list | 589,001 | 19,980 | 48 of 300 items, cut by the budget (has_more, next_start) | 1,679 |
| `restart_container` | object | 489 | 489 |  | 416 |
| `start_container` | object | 489 | 489 |  | 370 |
| `pull_project_images` | stream | 128,190 | 19,710 | 48 of 300 log lines (head and tail), 252 dropped | 464 |
| `redeploy_project` | stream | 128,190 | 19,710 | 48 of 300 log lines (head and tail), 252 dropped | 423 |
| **30 tools** | | 16,216,605 | 252,216 | largest: 19,980 | 25,591 |

Reading the table:

* Every default result is ≤ 20,000 characters; the largest is 19,980. The 30
  together are 252 K characters against 16.2 M before.
* "cut by the budget" rows: with maximum-length compact items, 50 of them do
  not fit, so the page is shorter (24–48 items) and carries `truncated`,
  `has_more`, `next_start` and the omitted count. That is the worst case by
  construction; with typical records (short titles, one or two tags) the same
  calls return all 50. Nothing is lost — the next page starts at `next_start`.
* `get_updater_status` grew (251 → 459): it now includes the schedule.
* Unchanged pass-through objects (`get_docker_info` 10 KB, counts, summaries)
  were measured with every field of their schema filled in.
* Not measured against a live server. Real record sizes and real totals are
  unknown; the brief's own figures (86 KB / 138 KB / 278 KB / 700 KB) are the
  only real data points and all are below what the fixtures hold.

### Acceptance scenario (brief 3.8) — mocked

`tests/test_acceptance_phase3.py`, 40 generated `Project` records (465 KB raw;
the real list was 86 KB) named like a homelab, including `radarr`,
`radarr-4k` and `sync-in`, behind a fake that implements `name` / `search` /
`updates` / `label` / paging:

| step | result |
|---|---|
| `find_project("radarr")` | one tool call, 2 list requests, exact match with the UUID; `radarr-4k` only as a "search" match; 397 chars (limit 2,000) |
| `find_project("ar-sync-in")` | no match, `sync-in` suggested, nothing chosen; `pull_project_images("ar-sync-in")` is refused with candidates and sends no write |
| `list_projects()` | 40 of 40, not truncated, 6,598 chars for 465 KB of records, one request |
| `projects_with_updates()` | the three outdated projects, < 2,000 chars |
| `update_project_images("radarr")` → `confirm_operation` | nothing written before the confirmation; then pull and redeploy on radarr's UUID, polled to `running`, digests before/after; < 4,000 chars |
| `pull_project_images` / `redeploy_project` with `"radarr"` / `"sync-in"` | one write each, on the right UUID |

The live read-only half of the acceptance step was **not** run (no server).

### Budget across all tools

`tests/test_budget_all_tools.py`: every registered tool is called with dummy
arguments (list tools with `limit=300`, with and without `detail`) against
answers of 120 full records per page with 3,000-character texts and
`hasNextPage` forever, objects with 300-item arrays, and — in a second mode,
because the spec declares every response `application/json` — a 300-line
NDJSON stream with 2,000-character lines for every non-GET request. The text
of the tool result, and of `confirm_operation` for gated tools, must be
≤ 20,000 characters. Ten named cases prove the answers were oversized
(`list_activities` receives over 700 KB) and check what was cut.

### Open after Phase 3

* `get_registry` and `list_environments(detail=True)` return records as Arcane
  sends them (`get_registry`: credential fields are write-only in the spec;
  environments: mTLS certificate details). Redaction is Phase 4/5.
* The audit log still stores whole results (review finding 3, Phase 4);
  `read_audit_log` is limited by the budget middleware
  (`test_audit_log_of_oversized_results_is_read_within_the_budget`).
* `pull_project_images` / `redeploy_project` are still ungated (Phase 4.2).
* `stop_container` / `restart_container` still ignore `timeout`;
  `search_images`, `create_container`, `commit_container`, `create_network`,
  `update_container` (`{}` body) keep their `KNOWN_DRIFT` entries (Phase 6).
* `README.md`, `CHANGELOG.md` and the rest of `.skills/arcane-mcp/SKILL.md`
  still describe 1.0 (Phase 8). `AGENTS.md` and the two wrong statements in the
  skill file (`paginate_all`, IDs only) were corrected.
* The test suite takes about 5.5 minutes (was 3): the two all-tools guards add
  roughly 100 seconds.
* From source reading only, never observed on a server: short IDs and names in
  path segments; the name → ID lookup for `update_container`; scans keyed by
  the complete image ID; event order without `sort`; sort column names; the
  comma-separated `status` / `severity` values; the 500-message cap.

## Phase 3 review fixes (after two adversarial reviews)

Every finding was re-checked against the code, the saved spec and the Arcane
v3.1.1 Go source before it was touched. All 19 were real (two were reported by
both reviewers).

### Fixed

| # | Finding | What changed | Regression test |
|---|---|---|---|
| 1 | Resolve cache cleared at *proposal*, not execution: after two renames a name acted on the wrong project | `confirm_operation` clears the cache after everything it runs (success or failure). Tools that change a project resolve with `fresh=True` (never read the cache), so a rename in the Arcane UI / GitOps within 60 s cannot misdirect a write either. The proposal-time `clear_cache()` calls are gone. | `test_projects.py::test_rename_confirmed_after_a_lookup_does_not_leave_the_old_name_cached`, `::test_mutating_tool_never_trusts_a_cached_name`, `::test_failed_confirmed_operation_clears_the_cache_too` |
| 2 | `remove_project` deleted the project directory by default | Verified: `project/handler.go` DestroyProject, `RemoveFiles ... .OrElse(true)`; `service.go:1843` `RemoveAll`. New `remove_files=False` / `remove_volumes=False`; the body `{removeFiles, removeVolumes}` is **always** sent; the warning names the project and says what is deleted or kept. | `::test_remove_project_always_sends_remove_files_false_by_default`, `::test_remove_project_deleting_files_and_volumes_is_explicit_and_spelled_out`, `::test_remove_project_body_fields_are_in_the_spec` |
| 3 | `update_project_services` misdescribed | Verified: `handler.go:466-481` -> `UpdateProjectServices(DiscoverTags: true)` -> `ImageChanges` + `saveProjectServiceImages` (rewrites the compose file), then pull + recreate. Docstring rewritten; optional `services` list (`query:"services,explode"`). **Gating is Phase 4** (see open issues). `update_project_images` now reads `updateType`: `tag` updates are listed in the plan (`not_applied`) and in the result (`remaining_updates`) and are not waited for. | `::test_update_project_services_says_what_the_endpoint_does`, `::test_update_project_services_can_target_services`, `test_update_project_images.py::test_tag_updates_are_reported_not_waited_for` |
| 4 | Lookups read only the first 100 rows | `_query` follows `pagination.hasNextPage` (10 pages = 1000 rows). If a lookup still is not exhausted, a single match is refused ("Too many projects match ...") instead of trusted. | `test_resolve.py::test_ambiguity_beyond_the_first_page_is_still_found`, `::test_single_match_is_not_trusted_when_the_lookup_could_not_be_read_completely` |
| 5 | Untracked rows have ID `compose:<name>`, not `""` | Verified: `project/children/listing/service.go:480`. Fixtures corrected. `project_summary` shows such a row without `id` (`discoveredRef` + `note`), in `list_projects` too; a `compose:` reference is refused before any lookup, without fuzzy suggestions. | `test_resolve.py::test_compose_pseudo_id_is_refused_before_any_lookup`, `::test_project_summary_of_an_untracked_compose_project_has_no_id`, `test_project_lists.py::test_untracked_compose_reference_is_refused_without_fuzzy_suggestions` |
| 6 | Upper-case UUID -> 404; UUID-shaped names; tokens for unknown UUIDs | UUIDs are lower-cased (`uuid.New().String()` is lower-case, `WHERE id = ?`). The gated tools without a GET of their own (`remove_project`, `update_project`, `project_down`, `restart_project`) resolve with `verify=True`: one `GET /projects/{id}`; a 404 falls back to the name lookup and ends in the usual `{error, candidates, hint}`. `find_project` does the same. Read tools still pass a UUID through (one request less; their own 404 is the answer). | `test_resolve.py::test_uppercase_uuid_is_lowercased`, `::test_verified_uuid_*`, `::test_project_named_like_a_uuid_is_found_by_name_when_verified`, `test_projects.py::test_gated_tool_with_an_unknown_uuid_gets_no_token` |
| 7, 12 | No match for an exact `composeName` of a stopped project; case-insensitive names fail on PostgreSQL; the hint denied what the candidate showed | New last lookup tier `list-scan`: the project list (paged) is compared case-insensitively on `name` / `dirName` / `composeName`. One hit resolves, several are an ambiguity error. It replaces the separate suggestion request, so the request count on the not-found path is unchanged (4). `find_project` uses the same rows. A failing scan surfaces as that HTTP error instead of "no such project". | `test_resolve.py::test_stopped_project_is_found_by_its_compose_name_through_the_list_scan`, `::test_name_differing_in_case_resolves_when_search_is_case_sensitive`, `test_project_lists.py::test_find_project_finds_a_stopped_project_by_its_exact_compose_name` |
| 8, 15 | A project with a one-shot service always timed out | Settled also when the status is `partially running`, was `partially running` before, and the same services are not running (`workflows._settled`). `ProjectStatus` verified in `project/children/listing/service.go:148-173`. | `test_update_project_images.py::test_project_with_a_one_shot_service_settles_as_partially_running`, `::test_partially_running_with_a_different_service_down_is_not_settled` |
| 9 | Cut-off / empty / HTML 200 stream counted as success | `parse_stream_response`: a body with neither `{"done": true}` nor an error line is `success: false, incomplete: true` with an explanatory `error` (all stream tools). A single plain `{success, data}` document keeps its own verdict (volume backups answer with plain JSON). The workflow stops before the redeploy. | `test_streaming.py::test_stream_without_done_is_incomplete_not_a_success`, `::test_html_error_page_with_status_200_is_not_a_success`, `test_update_project_images.py::test_cut_off_pull_stream_is_not_a_success_and_nothing_is_redeployed` |
| 10 | Over-budget proposal lost its `confirmation_token` | `confirmation_token` / `operation_hash` are never shortened; `action`, `target`, `classification` are never dropped; `_last_resort` carries them over. The plan itself is cut by the new dict trimming (`"...": "N more keys omitted"`). | `test_budget.py::test_oversized_proposal_keeps_its_confirmation_token` |
| 11 | Dict-heavy results became a `preview` of cut-off JSON; a list page could point at itself forever | The generic shrinker now has four stages: long strings (> 256 chars), then trailing entries of the heaviest dicts / lists (marker with the count; `id` / `name` / `status` / `state` / `error` / `success` are kept), then the remaining strings > 64 chars, then top-level keys. 71-character digests are no longer mangled before anything else is tried. The "first item does not fit" case trims the item; should that ever fail, `next_start` skips it. | `test_budget.py::test_dict_heavy_inspect_result_stays_structured`, `::test_first_item_of_many_small_fields_is_trimmed_not_replaced_by_an_empty_page`, `::test_list_page_that_cannot_show_its_first_item_points_past_it` |
| 13 | Shrinker was O(rounds x size) | Each round handles all the candidates it needs with one serialisation (estimates are conservative), at most 40 rounds per stage. 50,000 entries / 5.7 MB: about 0.1 s instead of about 60 s. | `test_budget.py::test_shrinking_many_small_fields_is_fast` |
| 14 | `wait=False` / unreadable update state reported plain success; unbounded env values | New `verified` flag (true only when waited, settled and the update state was readable and clear). Unreadable state -> `update_pending: "unknown"` plus a note. `ARCANE_MCP_UPDATE_TIMEOUT` is clamped to 3600 s and rejects `inf` / `nan`; the poll interval is clamped to 1..60 s. `errors` are de-duplicated; httpx's "For more information check: https://developer.mozilla.org/..." suffix is cut from every HTTP error result (`client.error_result`). | `test_update_project_images.py::test_unreadable_update_state_is_reported_as_unknown_not_as_no_update`, `::test_update_timeout_env`, `::test_poll_interval_env_is_never_a_busy_loop`, `::test_wait_false_skips_polling` |
| 16 | `confirm_operation` silent for minutes | Executors call `safety.report_progress()`; `confirm_operation` takes the FastMCP `Context` (not part of the schema) and forwards each line as an MCP progress notification (`Context.report_progress`, fastmcp 3.3.1 `server/context.py:389`). The proposal's `plan.duration` states the expected duration and names `wait=False`. | `test_update_project_images.py::test_confirm_reports_progress_for_each_stage_and_poll`, `::test_confirm_operation_schema_does_not_expose_the_context` |
| 17 | `read_audit_log` truncation kept the oldest entries | `fit_to_budget(..., keep="tail")`; `read_audit_log` applies it itself with a hint that names `lines`. | `test_budget.py::test_keep_tail_drops_the_oldest_items`, `::test_real_server_limits_undecorated_tools` |
| 18 | Truncation marker understated the dropped characters | A string is always re-cut from its original text (`_ShrinkState`), so the marker counts everything that is missing. | `test_budget.py::test_truncation_marker_counts_every_dropped_character` |
| 19 | Text block + `structuredContent` = twice the budget on the wire | **Documented, not changed**: the budget is per representation (`budget.py` module docstring). The MCP specification asks a server that returns structured content to also return the serialised JSON as text, and which of the two a client shows its model is the client's choice; dropping `structuredContent` would be a protocol-visible change for every tool. Left as a decision for the owner (open issue). | — |

### Decisions and things that could not be verified

* **`remove_project` default is now "keep files and volumes"** (Arcane's own
  default without a body is to delete the files). Breaking; listed below.
* **Tag updates.** `MarkImageRefUpToDateAfterPull` (`imageupdate/service.go:963-1040`)
  only clears project check records with `update_type = digest`, so a `tag`
  update cannot be cleared by pull + redeploy. Which images get a non-digest
  policy by default could not be determined (`tagpolicy` lives in an external
  module) and nothing was observed live. The workflow therefore does not
  *switch* to `updateservices`; it reports tag updates and points at
  `update_project_services`. Building `update_project_images` on
  `?action=updateservices` (it rewrites the compose file) is a product
  decision left open.
* **`verify=True` costs one GET** per gated project proposal that is addressed
  by UUID. `update_project_images` needs none: its `GET .../updates` already
  fails for an unknown project before a token exists.
* **`success` with `wait=False` stays `true`** (pull and redeploy succeeded);
  `verified: false` and the note say that the end state was not looked at.
* **More than 1000 projects**: the list scan is then incomplete and a
  reference that only it could resolve is refused with the candidate and a
  hint to use the ID.
* Progress notifications were tested with the in-memory FastMCP client; whether
  a given MCP client resets its request timeout on progress is up to that client.

## Phase 4 core — classification table, MCP errors, audit log, confirmation modes

Scope: brief Phase 4 items 1, 3, 4, 5, 6 and `HERMES.md` items 1 (annotations),
3 (errors) and 5 (audit log). Not in this step (feature agents): gating of the
individual tools (4.2), secret redaction in inspect results (4.7), the compose
plan (4.8), prune previews (4.9). The recipe for them is `SAFETY.md` in the
session scratchpad; the same rules are in `AGENTS.md` ("Tool pattern", "Gated
operations").

Commits: `37e478d` (table + annotations), `5f4eabb` (MCP errors), `740576e`
(audit module), `221e66f` (modes, audit wiring) and the follow-ups after them
(mode-neutral descriptions + guard, docs).

### What exists now

* **`safety.TOOLS`** — one row per tool (129: 59 read, 39 write, 31
  destructive; 33 gated). `ToolSpec(cls, title, idempotent, gated)`.
  `safety.tool(mcp)` is the only registration decorator: it looks the function
  name up (no row → `KeyError`, nothing registered), passes `title=` and
  `annotations=annotations_for(spec)` to `mcp.tool(...)`, applies
  `handle_api_errors` and, for non-read rows, the direct-write audit wrapper.
  This was the least repetitive mechanism FastMCP 3.3.1 offers (`mcp.tool`
  takes `title` / `annotations` keywords, `fastmcp/server/server.py:1635`);
  `ParamSpec` keeps mypy strict happy without an ignore.
* **Annotations**: all four hints always explicit; `readOnlyHint = (cls is
  READ)`, `destructiveHint = (cls is DESTRUCTIVE)`, `idempotentHint` from the
  row, `openWorldHint=False` everywhere. The title is `Tool.title`, not
  repeated inside the annotations.
* **`client.ToolFailure`** (a `fastmcp.exceptions.ToolError`): FastMCP passes
  it through and the MCP layer answers `CallToolResult(isError=True,
  content=[text])` (checked on the wire in
  `test_errors.py::test_a_failed_call_is_an_mcp_error_on_the_wire`).
  `describe_failure` maps every exception to one; `handle_api_errors` prefixes
  `"<tool> failed: "`.
* **`audit.py`** — `AuditLog.write/tail`, `summarize`, `redact`, rotation,
  fallbacks. `safety._audit` writes the gated events; `safety._audited_directly`
  the ungated ones.
* **Modes** — `safety.confirm_mode()`, `propose_operation` (tools call it as before), `execute_operation` (the one
  place an operation runs: request or executor, progress, audit, resolve-cache
  clear), `confirm_proposed` (body of `confirm_operation`).
  `tools/operations.py` registers `confirm_operation` /
  `get_operation_status` only when `token_tools_enabled()`.

### Decisions

* **Classes are read / write / destructive**, not the brief's four. "Credential
  sensitive" is not a class of *effect* and has no MCP hint; results that can
  carry secrets are still wrapped by `sensitive_result` (label
  `credential_sensitive`), and Phase 5 handles credential arguments.
* **`readOnlyHint=True` only for tools that send GET / HEAD or nothing.**
  `check_all_image_updates` (POST), `scan_image_vulnerabilities`,
  `test_registry` (POST) are `write` although they "only look". The four stub
  tools that would write if implemented (`exec_in_container`,
  `trigger_webhook`, `create_volume_directory`, `upload_to_volume`) are
  `write`, `delete_volume_file` is `destructive`; `get_container_logs` /
  `get_container_stats` are `read`. `read_audit_log` and
  `get_operation_status` are local reads.
* **`openWorldHint=False` for every tool**, also pull / search (the brief
  suggested true for registry access): the server itself only ever talks to the
  configured Arcane instance, and for the Hermes deployment a single consistent
  value was decided.
* **Deviation from the brief's destructive list: `build_project`,
  `build_image`, `pull_image`, `pull_project_images` are `write`, not
  destructive, and not gated.** Checked in the Go source: `BuildProjectServices`
  (`project/service.go:2027`) only calls `composeCoordinator.BuildServices`,
  `PullProjectImages` (`:1934`) only pulls; neither recreates a container nor
  deletes anything. `archive_project` only sets `is_archived` and refuses a
  running project (`:1280-1313`). Destructive by semantics although the name
  does not say so (reasons and sources in
  `test_classification.py::MUST_BE_DESTRUCTIVE`): `kill_container`,
  `redeploy_container`, `update_container`, `deploy_project`, `update_project`,
  `update_project_images`, `update_project_services`, `redeploy_project`,
  `project_down`, `restore_volume_backup`, `stop_all_containers`,
  `trigger_upgrade`, `run_updater`, `unignore_vulnerability`.
* **Gated = every destructive row + `restart_project`,
  `start_all_containers`, `start_stopped_containers`** (they were gated
  before). `confirm_operation` is destructive (it runs whatever was proposed)
  and is the only ungated destructive row.
* **Unknown `ARCANE_MCP_CONFIRM` value: error, not "strictest mode".**
  `server.py` calls `confirm_mode()` at import, so the server does not start;
  a gated tool on a server built some other way raises `ConfigurationError`
  before anything is stored, asked or sent
  (`test_safety.py::test_unknown_confirm_mode_fails_closed`,
  `::test_server_does_not_start_with_an_unknown_mode`,
  `::test_gated_tool_with_an_unknown_mode_does_nothing`). Unset / empty = `elicit`.
* **Elicitation**: `ctx.elicit(message, response_type=["yes", "no"])` — a
  typed choice, not the deprecated `None` form; only an *accepted* `"yes"`
  runs. "Unsupported" (→ token flow with a `note`) is: no MCP session
  (`mcp.call_tool` on the server object), capability not advertised, or the
  client answering the request with an `McpError`. The message is at most 2000
  characters, each `extra` value 700, values pass `audit.summarize` (redacted).
  One narrow `# type: ignore[arg-type]` on the `elicit` call: mypy sees only
  the first overload of `Context.elicit` in fastmcp 3.3.1.
* **Token mode** has no `operation_hash`. The token is 16 hex characters from
  `secrets`, valid once, 120 s (`TOKEN_TTL`). The proposal says in `next_step`
  that the second call is a check for the agent, not approval by the user.
* **`none` mode** still writes `operation_proposed` and `operation_result`
  (no `operation_approved`: nobody approved inside this server).
* **Errors — when a failure is still a result.** Decided once: a *single*
  request that fails, including one action stream that reports an error or is
  cut off, is an MCP error (the text carries the last 5 log lines and the
  activity id). A *multi-step executor that ran to its end* and partly failed
  (`update_project_images`: pull ok, redeploy failed; timeout while polling)
  returns its summary with `success: false` — the model needs to know which
  steps happened — and is audited as failed. An executor that raises is an MCP
  error. User decline / cancel is a result (`executed: false`), not an error.
* **Error text**: `"<tool> failed: <METHOD> <path> failed: HTTP <status>:
  <Arcane's text>. Candidates: ... Hint: ..."`, at most 1500 characters
  (`MAX_ERROR_CHARS`) and never more than the response budget (`ToolFailure.__str__`
  → `budget.fit_error_text`; the middleware bounds errors of undecorated tools,
  `test_errors.py::test_middleware_bounds_errors_of_tools_without_the_decorator`).
  The path is shown without query string; headers never. Arcane's text comes
  from Huma problem documents (`detail` + `errors[].message`) or
  `{"error"|"message"}`; an HTML page is quoted short.
* **Never retried**: `api_request` sends once; httpx has no retry configured.
  A timeout / broken connection on a POST / PUT / PATCH / DELETE says the
  outcome is unknown and to check first
  (`test_errors.py::test_a_failed_change_is_sent_exactly_once`,
  `::test_timeout_of_a_change_says_the_outcome_is_unknown_and_is_not_retried`).
* **Audit of ungated writes** (HERMES item 5: "record the four action tools").
  `@tool(mcp)` installs a per-call list (`client.sent_changes`); `api_request`
  appends every non-GET/HEAD request line; if the call did not go through the
  confirmation path, one `operation_result` with `mode: "direct"` is written.
  So `restart_container`, `start_container`, `pull_project_images` and (until
  it is gated) `redeploy_project` are audited now, without any code in the tools.
* **Audit entries** are bounded at 4000 characters; `result` is
  `summarize(result)` (strings 200 chars, lists first / last 3, dicts 24 keys,
  depth 6). Confirmation tokens are not logged; events of one operation share
  `op`, a random id that grants nothing. The body is never logged, only a
  summary of it as `arguments`. Redaction is by key name (token, password,
  passwd, passphrase, secret, key, authorization, credential — substring, any
  case, any depth), by `NAME=value` / `NAME: value` inside strings, and URL
  user-info. Known over-redaction: any key *containing* `key` (e.g.
  `keyword`) is redacted — accepted for a log.
* **Audit destination**: configured path → `<tempfile.gettempdir()>/arcane-mcp-audit.log`
  → stderr; a failed destination is not tried again in that process. The file
  is opened with `O_NOFOLLOW`, mode `0600` (the fallback is in a shared
  directory). `read_audit_log` returns `{"log", "returned", "items"}` and a
  `note` when the log goes to stderr (nothing can be read back then).
* **Tool descriptions are mode-neutral** ("Asks for confirmation."); a guard
  refuses "confirmation token" / "confirm_operation" in any description outside
  the two token tools.

### Guards

* `tests/test_classification.py` — table ⇔ registry; title + four hints per
  tool, also on the wire; read rows send only GET / HEAD and never propose;
  any tool that sends an unsafe method is not read; `remove_` / `prune_` /
  `delete_` / `clear_` names, every tool that sends DELETE and
  `MUST_BE_DESTRUCTIVE` are destructive; every destructive row is gated; a
  tool proposes exactly when its row says gated, except `PENDING_GATING`; the
  26 read / 4 action Hermes tools (`readOnlyHint is True` / `is False`).
* `tests/test_tool_module_hygiene.py` — additionally: a lone `@tool(mcp)` is
  the only registration, no `mcp.tool`, no `handle_api_errors`, no
  `get_audit_log` / `AuditLog` / `execute_operation` / `confirm_proposed` /
  token store in a resource module.
* `tests/test_confirmation.py` (modes through `fastmcp.Client`),
  `tests/test_safety.py` (mode parsing, token store, proposal shape, audit of
  each path), `tests/test_errors.py`, `tests/test_audit.py`.
* `tests/conftest.py`: `call_tool_error`, `call_tool_any`, `audit_entries`;
  autouse `isolated_safety_state` (per-test audit file and token store,
  `ARCANE_MCP_CONFIRM=token`).

### Open after Phase 4 core

(The first three points were closed by "Phase 4 — integration" below: the
pending set is empty, `pull_project_images` stays ungated, and reveals are
audited as `secrets_revealed`.)

* `PENDING_GATING` (must be emptied by the gating step): `redeploy_project`,
  `redeploy_container`, `update_container`, `update_project_services` — rows
  say gated, the tools still send directly (they are audited as `direct`);
  `delete_volume_file` is a stub that Phase 6 removes.
* `pull_project_images` is `write` and ungated (the brief's 4.2 says "decide
  per spec semantics": it only pulls). The gating step may still decide to
  gate it by setting `gated=True` on the row.
* A read tool that reveals secrets on request (4.7 `reveal_secrets=True`) is
  not covered by either audit path; `SAFETY.md` §6 says how to add it.
* `agent_token` is still an argument and travels in `Operation.agent_token` /
  `executor_args`; it is redacted from proposals, elicitation text and audit
  entries (`test_safety.py::test_agent_token_never_reaches_the_audit_log_or_the_proposal`).
  Phase 5 removes it.
* `README.md`, `CHANGELOG.md`, `.skills/arcane-mcp/SKILL.md` still describe
  `operation_hash`, `classify_tool` and the old error shape (Phase 8).
  `server.py` still logs "Registered 14 tool modules" and is named
  `opencode-arcane-mcp` (Phase 8).
* Not verifiable without a client: how Hermes / mcp-proxy render an
  `isError` result and an elicitation request; whether a given client shows
  the `title`. Elicitation was exercised with FastMCP's in-memory client only.

## Phase 4 — integration (gating, previews, secrets, compose plan; all tools in all modes)

Scope: the rest of brief Phase 4 (4.2 gating, 4.7 secrets in results, 4.8
compose plan, 4.9 prune previews, 4.10 tests) on top of "Phase 4 core", plus
the Hermes scenario. Four feature agents changed the tool modules; this step
reviewed and unified their work, added the cross-cutting guards and committed
it per concern.

### What exists now

* **Every gated row proposes.** `PENDING_GATING` is gone from
  `tests/test_classification.py`; the only tools that cannot be driven to a
  proposal are the stubs in `NO_REQUEST_TOOLS` (they refuse first; Phase 6
  removes them). 129 tools: 59 read, 40 write, 30 destructive; 33 ask for
  confirmation. `docs/tool-classification.md` is generated from the table
  (`safety.classification_document()`); a test fails when they differ. The
  README (Phase 8) should include or link it — brief 4.2 "document the table".
* **Newly gated:** `redeploy_project`, `update_project_services`,
  `redeploy_container`, `update_container`. `pull_project_images` and
  `build_project` stay ungated writes (Phase 4 core decision: they only pull /
  build).
* **`src/arcane_mcp/previews.py`** — one vocabulary for previews. A *category*
  is `{count, [count_is_minimum], [reclaimable_bytes, reclaimable], items,
  [items_omitted]}`; `prune_images` / `prune_volumes` / `prune_networks`
  return one (plus `notes`, `next_step`), `prune_system` one per kind under
  `would_remove` (plus `mode` and a one-line `summary`). `PREVIEW_SCAN` (500
  records read), `PREVIEW_ITEMS` / `REPORT_ITEMS` (10 listed), `human_size`,
  `byte_count`, and Docker's rules (`is_dangling_image`,
  `is_anonymous_volume`, `is_predefined_network`) exist once. The four agents
  had three copies of `_human` / `_bytes`, two of the dangling test, two of the
  anonymous label and two different item keys (`images` / `volumes` /
  `networks` vs `items`).
* **`safety.preview_wanted()`** replaces eleven copies of
  `confirm_mode() is not ConfirmMode.NONE`: a gated tool fetches a preview only
  when somebody will read it. In `none` mode it sends exactly its one changing
  request (so an unknown target is the 404 of that request). `dry_run` always
  previews.
* **Secrets in results — masked by default, in one place.** `@tool(mcp)`
  passes every result through `audit.mask_secrets` (`safety._mask_output`):
  strings under secret-looking keys, `NAME=value` strings with such a name,
  secret-looking lines in `composeContent` / `envContent` / `content`
  (`audit.TEXT_KEYS`), URL user-info. `confirmation_token` is exempt. A result
  that carries a credential on purpose is marked `safety.unmasked(...)`
  (`reveal_secrets=True`, the token of a new webhook, registry records).
  Read tools over env vars / compose files have `reveal_secrets`
  (`safety.RevealSecrets`, `secret_bearing_result`): `inspect_container`,
  `inspect_image`, `get_project`, `get_project_compose`, `get_project_file`,
  `get_project_runtime`, `read_volume_file`. Their default result is
  `{secrets_redacted, note?, data}` with Arcane's `{success, data}`
  envelope taken off; a reveal is one `secrets_revealed` audit entry.
  `get_environment` is masked without a reveal option.
* **`safety.refuse_masked_content`**: `deploy_project` / `update_project`
  refuse compose content that still contains `[redacted]` — otherwise "read
  (masked), edit, save" would overwrite every secret with the placeholder.
* **Compose plan** (`compose.py`, `yaml.safe_load`), **short stream
  summaries** (`workflows.action_summary`), **`run_updater(dry_run=...)`** —
  as the project agent's report describes; details in the module docstrings
  and `docs/api-notes.md` §updater.
* **Name previews for `remove_container` / `kill_container`** (one inspect
  when a preview is wanted): the confirmation says `'radarr' (4f9a1c2b3d4e)`
  and whether it is running.

### Guards added in this step

* `tests/test_gated_modes.py` — every gated row × `none` / `token` / `elicit`
  accept / decline / cancel (161 cases), generated from the table.
* `tests/test_no_secret_leaks.py` — every tool against answers generated from
  the spec's schemas with a credential planted in every secret-looking field,
  env list, label map and file text, and with planted credential arguments;
  token and none mode, compact and `detail`. Nothing planted may be in the
  audit file, a proposal, an elicitation text or (except
  `RETURNS_A_CREDENTIAL`) a result. This found real leaks that the per-tool
  work had missed: labels in `inspect_volume` / `inspect_network` /
  `create_volume`, `get_docker_info`, the `Project` record that
  `update_project` returns after confirmation (compose file with env values),
  and list values under secret-looking keys. That is why masking moved into
  `@tool(mcp)`.
* `tests/test_hermes_scenario.py` — see below.
* `tests/test_previews.py`, more cases in `tests/test_mask_secrets.py`,
  `tests/test_audit.py` (linear-time redaction).

### Decisions and deviations

* **`deploy_project` is `write` (gated), title "Create project"** — not
  destructive as the brief's list and the Phase 4 core table had it. Verified
  in `project/service.go` `CreateProject` (`:1480-1560`): it creates a unique
  directory, writes the files and stores the project with status stopped;
  nothing is started and nothing existing is overwritten. It still asks for
  confirmation because the stored file is what the next deploy executes.
  Consequence for clients: `destructiveHint` is now false for it.
* **Blanket masking over-masks by design**: a label or env *name* that
  contains `key` / `token` (e.g. `traefik.http.routers.keycloak.rule`) has its
  value hidden, as do Docker's `Swarm...SigningCAKey` and a job's
  `settingsKey`. `reveal_secrets=True` exists on the inspect tools; for other
  tools there is no way to see such a value through this server. Registry
  records keep `awsAccessKeyId` (Phase 3 decision) through `unmasked`.
  Our own result keys must not look secret: the compose diff's `keys` became
  `settings`.
* **Masked by name only.** A secret in free text under a neutral key (a
  `command` line with `--password hunter2`, a log line, an activity message)
  is not recognised. Separate argv items are not either.
* **`get_project_compose` no longer returns the file as it is.** An agent that
  wants to edit a compose file must read it with `reveal_secrets=true`; the
  note in the masked result and the refusal in `update_project` both say so.
* **`redeploy_project` / `redeploy_container` / `prune_images` /
  `prune_volumes` / `prune_networks` run as named executors** although each is
  one request, so that every mode returns a short report instead of a log or a
  record with env vars. Their audit / elicitation request line is
  `steps: <name>` rather than the POST path.
* **`run_updater`** sends `automatic=true` by default (an agent's finding:
  `updater/handler.go:55` — without it a manual run also updates containers
  the operator excluded); `include_excluded=True` restores the old behaviour.
  `dry_run=True` is Arcane's own dry run: a direct, audited POST, not a GET
  preview.
* **`resolve.resolve_container_id` is deleted** (no tool used it any more;
  `update_container` gets the ID from the inspect call it makes for its
  preview).
* **Previews are estimates and say so.** Not locked against changes between
  preview and prune; shared image layers are counted in full for dangling
  images; networks used only by stopped containers are not listed although
  Docker prunes them; the build cache has a size but no list.

### Bug found while integrating: quadratic redaction

`audit.redact_text` (used for every audit entry, every error text and the
compose diff) rescanned long runs of name characters from every position:
20 KB of `a.a.a.` took 11 s, 100 KB of one letter 8 s. Both patterns are
bounded now (`_NAME` at most 128 characters on either side of the secret word,
the URL scheme starts at a boundary); 200 KB takes milliseconds.
Regression: `tests/test_audit.py::test_redaction_is_linear_in_the_length_of_the_text`.
An unbroken identifier of more than 128 characters before the secret word is
no longer recognised as one name (the match starts at a later word boundary
inside it, if there is one).

### Test suite run time

`uv run pytest --durations=25` showed no slow test but a slow *fixture*: every
test built a FastMCP server with 130 tools, i.e. 130 pydantic schemas, 0.16 s
each time — about 470 s of the 472 s suite. `tests/conftest.py` now builds the
tool objects of each module once per session (`_module_tools`) and adds them
to each test's fresh server; `operations` is still registered for real
(mode-dependent). 472 s → about 100 s with 520 more tests. Two tests were
slow on their own: the redaction regexes above (8 s), and a 50 KB exception
message that FastMCP renders through rich's traceback logger (21 s; the test
uses 5 KB now). Left alone: `find_project` in `test_budget_all_tools.py`
(12 s + 10 s — it reads 26 pages of 500 KB by design).

### The Hermes deployment (`ARCANE_MCP_CONFIRM=none`)

`tests/test_hermes_scenario.py`, through the in-memory MCP client:

* 127 tools, no `confirm_operation` / `get_operation_status`; on the wire the
  26 read tools have `readOnlyHint: true`, the 4 action tools `false`;
  `openWorldHint: false` everywhere.
* Each action tool runs in the one call: exactly one POST, sent once; no
  confirmation text in the result. Result sizes with the full-size fixtures:
  `restart_container` 489, `start_container` 489, `pull_project_images` 1,030,
  `redeploy_project` 1,027 characters (limit in the test: 1,500).
* Audit: `restart_container`, `start_container`, `pull_project_images` write
  one `operation_result` with `mode: "direct"`; `redeploy_project` (gated)
  writes `operation_proposed` + `operation_result` with `mode: "none"`.
* Read-only container: without `ARCANE_MCP_AUDIT_LOG` and with a home
  directory that cannot be written, the entries are in
  `<tmp>/arcane-mcp-audit.log` and `read_audit_log` reads them back.
* Errors: 404 / 401 / 500 / connection refused / timeout on
  `restart_container` are `isError: true`, at most 400 characters, start with
  `restart_container failed: POST /api/agents/0/containers/radarr`, carry the
  status, Arcane's text and one hint, never the API key, and the request is
  sent once. With Arcane down every one of the 30 tools answers with `isError`.

Annotations, default result and measured size of the 30 tools
(`uv run python -m tests.hermes_report`; same fixtures as the Phase 3 table,
which this one replaces):

| tool | class | readOnly | destructive | idempotent | openWorld | answer | 1.0 result (chars) | default result now (chars) | what the default result holds | schema (chars) |
|---|---|:-:|:-:|:-:|:-:|---|---:|---:|---|---:|
| `list_containers` | read | yes | no | yes | no | list | 1,921,915 | 13,145 | 50 of 300 items | 2,239 |
| `get_container_counts` | read | yes | no | yes | no | object | 149 | 149 |  | 304 |
| `list_images` | read | yes | no | yes | no | list | 2,341,557 | 19,880 | 42 of 500 items, cut by the budget (has_more, next_start) | 1,746 |
| `get_image_counts` | read | yes | no | yes | no | object | 162 | 162 |  | 283 |
| `list_networks` | read | yes | no | yes | no | list | 402,353 | 7,690 | 50 of 120 items | 1,397 |
| `get_network_counts` | read | yes | no | yes | no | object | 65 | 65 |  | 283 |
| `list_ports` | read | yes | no | yes | no | list | 239,141 | 9,865 | 50 of 600 items | 1,182 |
| `list_volumes` | read | yes | no | yes | no | list | 853,271 | 4,665 | 50 of 300 items | 1,526 |
| `get_volume_counts` | read | yes | no | yes | no | object | 65 | 65 |  | 299 |
| `get_volume_sizes` | read | yes | no | yes | no | list | 51,941 | 3,390 | 50 of 300 items | 634 |
| `list_projects` | read | yes | no | yes | no | list | 464,548 | 13,714 | 40 of 40 items | 2,089 |
| `get_project_counts` | read | yes | no | yes | no | object | 140 | 140 |  | 294 |
| `get_docker_info` | read | yes | no | yes | no | object | 10,082 | 10,043 |  | 335 |
| `check_image_update` | read | yes | no | yes | no | object | 1,834 | 1,834 |  | 367 |
| `get_image_update_summary` | read | yes | no | yes | no | object | 109 | 109 |  | 285 |
| `get_updater_status` | read | yes | no | yes | no | object | 251 | 459 |  | 423 |
| `get_updater_history` | read | yes | no | yes | no | list | 606,901 | 19,229 | 24 of unknown total items, cut by the budget (has_more, next_start) | 740 |
| `get_image_vulnerabilities` | read | yes | no | yes | no | list | 3,041,263 | 15,396 | 50 of 2000 items | 1,516 |
| `get_vulnerability_summary` | read | yes | no | yes | no | object | 709 | 709 |  | 422 |
| `get_vulnerability_summary_all` | read | yes | no | yes | no | object | 181 | 181 |  | 317 |
| `list_all_vulnerabilities` | read | yes | no | yes | no | list | 3,713,593 | 19,912 | 40 of 2000 items, cut by the budget (has_more, next_start) | 1,882 |
| `list_ignored_vulnerabilities` | read | yes | no | yes | no | list | 169,401 | 19,735 | 42 of 200 items, cut by the budget (has_more, next_start) | 1,179 |
| `get_scanner_status` | read | yes | no | yes | no | object | 72 | 72 |  | 279 |
| `list_activities` | read | yes | no | yes | no | list | 704,771 | 19,788 | 40 of 300 items, cut by the budget (has_more, next_start) | 1,690 |
| `get_activity` | read | yes | no | yes | no | object | 845,772 | 14,502 | latest 50 of 500 log messages | 615 |
| `list_events` | read | yes | no | yes | no | list | 589,001 | 19,980 | 48 of 300 items, cut by the budget (has_more, next_start) | 1,679 |
| `restart_container` | write | no | no | no | no | object | 489 | 489 |  | 416 |
| `start_container` | write | no | no | yes | no | object | 489 | 489 |  | 370 |
| `pull_project_images` | write | no | no | no | no | stream | 128,190 | 1,030 | summary: the last 5 of 300 log lines, each clipped | 542 |
| `redeploy_project` | destructive | no | yes | no | no | stream | 128,190 | 1,027 | summary: the last 5 of 300 log lines, each clipped | 540 |
| **30 tools** | | | | | | | 16,216,605 | 217,914 | largest: 19,980 | 25,873 |

Changes against the Phase 3 table: the two stream tools return a summary
(19,710 → about 1,030 characters); `get_docker_info` lost 39 characters to
masked fields; `list_projects` is 13,714 (Phase 3 review fixes added fields).
The worst-case default output of a single tool is 19,980 characters
(`list_events`), under the 20,000 budget and far under the client's 50,000.

### Brief Phase 4, item by item

| item | state |
|---|---|
| 4.1 annotations, title, one table, guard | done in core (`37e478d`); `deploy_project` reclassified here |
| 4.2 gating consistency | done; `pull_project_images` deliberately ungated (only pulls); table documented in `docs/tool-classification.md`, README in Phase 8 |
| 4.3 modes elicit / token / none | done in core; every gated tool × every mode in `tests/test_gated_modes.py` |
| 4.4 dead resource-change detection | deleted in core (no `resource_hash` / `inspect_endpoint` left in `src`) |
| 4.5 `classify_tool`, `__import__("time")` | deleted in core |
| 4.6 audit events, summaries, redaction, rotation, tail | done in core; leak guard over all tools here |
| 4.7 redact env values unless `reveal_secrets` | done, and wider than asked: every tool result is masked by default |
| 4.8 compose plan with `yaml.safe_load`, risks, diff | done (`compose.py`, `tests/test_compose.py`) |
| 4.9 prune previews | done for images, volumes, networks, system, activity history; build cache is size only and says so |
| 4.10 tests per mode, audit, redaction, rotation, compose, previews | done |
| HERMES 1 annotations | done; values pinned in `tests/test_hermes_scenario.py` |
| HERMES 3 errors as `isError` with short text | done in core; scenario test here |
| HERMES 5 audit default / fallback, the four action tools, no secrets | done |

### Open after Phase 4

* `agent_token` is still a tool argument (Phase 5). It is redacted in
  proposals, elicitation texts and audit entries; the leak guard plants it.
* Stubs (`exec_in_container`, `get_container_logs`, `get_container_stats`,
  `trigger_webhook`, the three volume workspace writes) still exist (Phase 6).
  `trigger_webhook`'s text says the route was removed in v3; it exists in
  v3.1.1 as a hidden, token-authenticated route
  (`backend/internal/webhook/module.go:40-49`) — Phase 6 decides.
* `KNOWN_DRIFT` still lists `stop_container` / `restart_container` timeout,
  `create_container`, `commit_container`, `create_network`, `search_images`,
  `pull_image`, `build_image`, `tag_image` (Phase 6). Fixed here because the
  safety work needed them: `prune_system` body, `update_container` body,
  `remove_image` `force`, `prune_images` mode.
* `run_updater`'s real run returns Arcane's `UpdaterResult` as it is (bounded
  by the budget only).
* `remove_volume` turns container IDs into names from one page of 100
  containers; users beyond that are shown as short IDs.
* README, CHANGELOG, SKILL.md still describe 1.0 (Phase 8).
* Not verifiable without a live Arcane or a real client: that Huma accepts the
  mode-object prune bodies; that `inUse=false` selects exactly what Docker's
  prunes remove; the anonymous-volume label on real lists; the item list of a
  real updater dry run; how a client renders a 2,000-character elicitation;
  how Hermes / mcp-proxy show an `isError` result.

## Phase 4 review fixes (after two adversarial reviews)

Fourteen findings were reported against Phase 4. Each was checked against the
code (and, where it names Arcane or compose-go behaviour, against the v3.1.1
source); all fourteen describe real defects, one of them overstated in part
(1). Commits `e895374..` (one per concern where the files allowed it — see
"Commit granularity" below).

### Per finding

| # | finding | verdict | fix | regression test |
|---|---|---|---|---|
| 1 | elicit mode: an elicitation *error* fell back to the token flow, i.e. the agent could confirm by itself | **real** for a client that answers with an error or whose handler raises (the old test pinned it). **Not reproduced** for a malformed `accept` (`{}`, `{"value": "YES"}` ...): at `c6237d4` `ctx.elicit` raises a pydantic `ValidationError` for those, which was an MCP error, not a token — but it left `operation_proposed` without a closing audit event | `safety._ask_user` returns "unsupported" only without a session, without the advertised capability, or for JSON-RPC `-32601`; anything else raises `ElicitationFailed` → `operation_declined` (reason `elicitation failed: ...`) and an MCP error, no token. A call cancelled while the question is open is audited as declined | `test_confirmation.py::test_a_failed_or_malformed_elicitation_is_not_a_yes_and_not_a_token` (8 cases), `::test_a_client_that_advertises_elicitation_but_does_not_implement_it_gets_the_token_flow` |
| 2 | `prune_system` confirmation shows "volumes: 0" while the run deletes the volumes of stopped containers | **real** (`prune/service.go` `runSystemPrune`: containers first, then `preparePrunePlan` for the rest; `selectPruneVolumes` keeps volumes whose `RefCount` is covered by the removed containers) | cascade sentence in the *warning* (elicitation and proposal); image / volume / network counts are minimums (`count_is_minimum`, `0+`) when stopped containers are selected; the volumes those containers mount are named (`also_removed_with_their_containers`, per mode) | `test_system.py::test_prune_system_names_the_volumes_that_go_with_the_stopped_containers`, `::test_prune_system_without_stopped_containers_gives_exact_counts` |
| 3, 12 | the confirmation text is built from unbounded, multi-line model strings: risk lines pushed out of the 2000 characters or forged | **real** | `confirmation_message`: every part one bounded line, the server's findings (`risk_level`, `risks`, `changes`, `would_remove`, `reclaimable`, `count`) directly after the request line, only trailing previews are cut; `deploy_project` / `update_project` refuse a `project_name` that is not 1..100 printable characters; `kill_container` validates `signal`; names in warnings are clipped; compose service names are flattened to one line | `test_confirmation.py::test_model_supplied_text_cannot_displace_or_forge_the_risk_lines`, `::test_update_project_shows_its_risks_whatever_the_new_name_is`, `::test_kill_container_only_accepts_a_signal_as_signal`, `test_compose.py::test_names_cannot_start_a_line_of_their_own` |
| 4 | `update_environment` / `update_registry` replace an endpoint URL / credential without confirmation | **real** (minor) | both rows are `write`, `gated=True`; the proposal shows the current record and what changes, never a credential | `test_environments.py::test_update_environment_asks_before_it_repoints_an_environment`, `test_registry_safety.py::test_update_registry_asks_before_it_replaces_a_login`; both are driven in every mode by `test_gated_modes.py` |
| 5 | MCP error texts bypass the mask (Arcane's error text, stream log tails), and the response body is logged | **real** | `ToolFailure.__str__` redacts message and candidates (`audit.redact_inline`); upstream text and log lines are redacted before they are cut; warning logs are redacted; the unexpected-error log prints frames, not a rendered traceback | `test_no_secret_leaks.py::test_no_error_text_leaks_a_secret` (every tool × HTTP 500 on writes / on reads / failing stream; error text, audit file, log records), `::test_the_failing_answers_reach_the_error_text` |
| 6 | the name list misses `*_PASS` / `PWD` / `AUTH`; URL credentials without user or colon; a password containing `@` | **real** | words `pass`, `pwd`, `auth(s)`, `cookie`, `dsn` (as name components — `PWD`, `OLDPWD`, `authType`, `bypass`, `author` stay readable); URL login = everything before the last `@` of the authority | `test_mask_secrets.py::test_more_spellings_of_a_secret_name`, `::test_names_that_only_look_alike_are_kept`, `::test_url_credentials_without_a_user_or_without_a_colon`; planted in `test_no_secret_leaks.py` |
| 7 | multi-line secret values are only redacted on their first line | **real** | PEM private-key blocks anywhere; the lines a YAML value continues on (block / folded / multi-line scalars); quoted multi-line `.env` values; one `NAME=value` entry with line breaks | `test_mask_secrets.py::test_multi_line_values_are_redacted_whole`, `test_compose.py::test_a_changed_multi_line_secret_is_not_shown` |
| 8 | `mask_secrets` is weaker than `redact` | **real** | assignments, `--flag value` and `"name": "value"` inside prose; JSON strings; numbers; everything below `secrets` / `credentials` / `auth` / `tokens`; any multi-line string is treated as a file | `test_mask_secrets.py::test_secrets_inside_ordinary_strings_and_below_secret_keys`; prose plants in `test_no_secret_leaks.py` |
| 9 | the compose diff is clipped before it is redacted | **real** | both files are redacted whole, then compared (also fixes 7 for diffs); a change only visible in secret values is `secret_values_changed` | `test_compose.py::test_a_long_url_password_in_a_changed_line_is_not_shown` |
| 10 | compose risk flags are evadable with variable defaults and quoted YAML 1.1 booleans | **real** (compose-go v2.17.0 `toBoolean`: `true`, `y`, `yes`, `on`; interpolation before casting) | `compose._truthy`, `compose._expand` (defaults, nested, `${VAR-x}`, `:+`), bare `$VAR`; a risky setting from a variable without default is flagged medium as unchecked; a whole volume entry in a variable is expanded or listed as unknown; "none found" names what was not checked | `test_compose.py::test_risks_that_were_evadable_are_flagged` (27 cases), `::test_no_risks_never_reads_as_checked_when_something_was_not` |
| 11 | the plan misses host access outside `volumes:` and reads `22:22` as 1342 | **real** | top-level `secrets` / `configs` `file:`; `use_api_socket`; `cgroup: host`; `container:` / `service:` namespaces; `build.privileged`, `build.network: host`, build contexts; directories that contain a high path (`/var/lib`); credential directories; `/proc/...`; `~/..`; whole shared trees (`/mnt`, `/home/<user>`) medium; a `SafeLoader` subclass with YAML 1.2 scalars | same parametrised test, `::test_host_files_behind_secrets_and_configs_are_judged_like_mounts`, `::test_unquoted_port_pairs_are_read_like_compose_reads_them` |
| 13 | cancelled changing calls are audited as success (direct) or not at all (gated) | **real** | both audit paths catch `BaseException`, write `success: false, outcome: "unknown"` and re-raise | `test_confirmation.py::test_a_cancelled_direct_change_is_audited_as_unknown_not_as_success`, `::test_a_cancelled_gated_change_still_gets_its_result_entry` |
| 14 | invalid tool arguments are logged with their values; the error text is pydantic's | **real** (FastMCP 3.3.1 `server/server.py:1280`) | the server middleware turns the `ValidationError` into `"<tool> failed: invalid arguments: <where>: <what>. Hint: ..."`; a `logging.Filter` on `fastmcp.server.server` rewrites the warning to locations and messages | `test_errors.py::test_invalid_arguments_are_a_short_error_and_their_values_are_logged_nowhere` |

### Decisions

* **Elicitation errors fail closed with an MCP error**, not with a
  `{"status": "not_confirmed"}` result: the model must not mistake it for
  something it can retry or route around, and Hermes shows `isError`.
* **`update_environment` / `update_registry` stay class `write`** (their
  `destructiveHint` is unchanged) and are gated on every call, also for a mere
  rename: a row is either gated or not, which keeps the table, the guards
  (`gated = proposes`) and the client's expectations simple. Their executed
  result is Arcane's answer through the general mask (so `awsAccessKeyId` is
  masked there, unlike in `get_registry`).
* **Two redaction strengths, one name list.** *File* mode (`redact_text`: audit
  entries, compose / `.env` / multi-line strings) removes a secret value to the
  end of the line and its continuation lines. *Prose* mode (`redact_inline`:
  single-line strings in results, error texts, log lines) removes only the
  value token, and `name: value` only when the name is more than a bare word —
  otherwise "invalid token: expired" or "API key: not found" would lose the
  reason. `Authorization:` / `Cookie:` headers are always redacted;
  `KeyError: 'data'` is not a key.
* **Booleans and `<placeholders>` are never a secret value**
  (`reveal_secrets=true`, `confirm_operation(token=<confirmation_token>)` in
  our own texts); `secrets_redacted` is not a secret name.
* **A number under a secret-looking name is masked unless the name says what it
  measures** (`TOKEN_TTL`, `passkeyCount`, `tokenTtlSeconds` stay).
* **Not added to the name list**: `bearer`, `private`, `cert`, `session` (the
  reviewer's longer list) — `isPrivate`, `sessionAffinity`, certificates are
  common and public; private keys are caught by value (PEM blocks).
* **URL credentials are looked for in the authority only** (up to the first
  `/`, `?`, `#`). A password with an unencoded `/` is not a valid URL and keeps
  its tail; widening the pattern would redact `https://host/users/me@example.com`.
* **Compose: the medium flag for "a whole tree"** is limited to the top
  directories (`/mnt`, `/srv`, `/opt`, `/media`, `/data`, `/var/lib`,
  `/var/log`, `/tmp`, `/home/<user>`, `/var/lib/<x>`). A deep path such as
  `/mnt/media/tv` or `/opt/appdata/radarr` is listed under `host_mounts` and
  not flagged: flagging every absolute bind mount would make every ordinary
  stack "medium" and the flag meaningless.
* **Compose is loaded with YAML 1.2 scalars** (`compose._ComposeLoader`, still a
  `SafeLoader`): unquoted `yes` / `on` / `no` are strings (compose-go then
  casts them), `010` is a string, `22:22` is a string.
* **`prune_system` names volumes, not images or networks, of the cascade.** The
  container list carries each mount's name; whether another container shares
  the volume is not known there, so the text says "unless another container
  uses them". For images and networks the counts are marked as minimums.
* **A bug of my own, found by the suite's run time and fixed in the same
  series** (`6873f15`): the first version of the wider name pattern had two
  bounded quantifiers in a row, which made a 1.3 MB build log take 19 s to
  mask. A case for it is in `test_redaction_is_linear_in_the_length_of_the_text`.

### Brief Phase 4 and HERMES 1 / 3 / 5, walked again

The integration agent's table ("Brief Phase 4, item by item" above) was checked
item by item against code and tests; nothing was missing. Changes to it from
this step: 4.2 — two more gated rows (35 tools ask); 4.3 — the fallback is
narrower; 4.6 — a cancelled call has a result entry; 4.7 — the mask covers
error texts and more spellings; 4.8 — the plan cannot be evaded with variables;
4.9 — `prune_system` shows the container cascade. `grep` confirms no
`classify_tool`, `__import__`, `resource_hash`, `inspect_endpoint`,
`operation_hash` in `src`.

The table of the 30 Hermes tools above (annotations, default result, measured
sizes) was regenerated with `uv run python -m tests.hermes_report` after these
fixes: **identical**, character for character — the wider mask changes none of
the 30 default results on the fixtures, and none of the 30 tools is one of the
two newly gated ones.

### Commit granularity

`df4d00e` carries three things that share `safety.py` / `test_confirmation.py`
and could not be separated without rewriting the test file twice: the
confirmation text layout (3, 12), the argument checks in `containers.py` /
`projects.py` that belong to it, and the elicitation fallback (1). The tests
for `46be61f` (13) are in that commit's test file too. Everything else is one
finding (or one module) per commit.

### Open after the Phase 4 review fixes

* (2) The cascade is not computed for images and networks, and a volume named
  as "also removed" may survive if a running container shares it.
* (8) Still by name only: a bare `password: hunter2` inside one line of prose,
  a secret that is its own argv item (`["--password", "hunter2"]`), and a
  multi-line base64 value without PEM markers inside a file whose later lines
  look like assignments.
* (3) The fixed head of the confirmation text is bounded per line, not as a
  whole: with every verdict key at its maximum it can reach about 3,500
  characters. `secrets_redacted` can count a PEM block inside a block scalar
  twice.
* (11) `build.secrets` / `build.ssh`, `extends` across files, `include` and
  `env_file` contents are still not analysed (named in `notes`).
* Not verifiable without a live Arcane or a real client: that the container
  list carries `mounts` for stopped containers as the schema says; how a client
  renders the elicitation text; which JSON-RPC error a real client without a
  working elicitation dialog returns (FastMCP's own client turns every handler
  error into `-32603`).
* Phase 5 (unchanged): `agent_token` is still a tool argument, and
  `create_environment` / `update_environment` take the access token as one.

## Phase 5 — credentials out of tool arguments (+ HERMES item 4)

Commits `545493f..7ad20eb` (after `becec08`), one concern each:

| Commit | What |
|---|---|
| `545493f` | `agent_token` removed from every tool and from the whole request path |
| `b031ab6` | `ARCANE_MCP_DEFAULT_ENV`: the default `env_id` of every tool |
| `2a45a1c` | `create_environment` / `update_environment` send the fields v3.1.1 has |
| `29c0f2b` | a credential the call sent is redacted by value (registry password echoed by Arcane) |
| `cef2b81` | guard: no credential-looking tool parameter; headers from config only |
| `7ad20eb` | descriptions: one or two sentences on every tool; guard and schema-size ceilings |

### 1. `agent_token` — deleted, no configuration form

The evidence in `docs/api-notes.md` §1.6 was read again in the Go source
(tag v3.1.1) and holds:

* the manager authenticates the caller first and only then proxies
  (`backend/internal/middleware/environment.go:115-119`), looks the
  environment's access token up itself (`:141`) and sets it on the outgoing
  request (`:234`, `agent.SetAgentToken` → `X-Arcane-Agent-Token` and
  `X-Api-Key`, `backend/pkg/agent/remenv.go:56-62`); the caller's own
  `X-Api-Key` / `Authorization` are not forwarded (`remenv.go:30-36`, `skipHeaders`);
* environment `0` is not proxied at all (`environment.go:103`);
* on the manager, `X-Arcane-Agent-Token` is itself a login: `managerAuth`
  tries it *before* the API key and, when it matches an environment, the
  request runs with that environment's permissions
  (`backend/internal/auth/handler.go:1001-1006`; the Huma-side middleware
  accepts it as a login too, `:760-764`, there after the API key).

So the brief's alternative (`ARCANE_AGENT_TOKENS`) is not implemented: nothing
needs the header, and sending it would replace the API key's identity.
`api_request` now sends **no** per-request headers; the only header this
package sets is `X-Api-Key` on the client (`client.get_client`). `Operation`
(the token store) and executor arguments hold no credential any more.

Removed from: 120 tool signatures (122 with the two environment tools, where
it was a body field — see 3), `api_request`, `fetch_list`,
`fetch_events`, `previews.scan`, `resolve_project` / `lookup_project` /
`resolve_image_id`, `Operation`, `propose_operation`, `workflows`, the prune
executors. Old tests that proved forwarding now prove the opposite
(`test_agent_token_is_not_an_argument`,
`test_a_remote_environment_is_reached_with_the_api_key_alone`,
`test_a_stored_operation_carries_no_credential`,
`test_api_request_takes_no_credential_and_no_header`).

### 2. `ARCANE_MCP_DEFAULT_ENV`

* One reader: `client.read_default_env_id()`; its result is the module
  constant `client.DEFAULT_ENV_ID`, computed at import (after `load_dotenv()`).
  Every optional `env_id` is `env_id: str = DEFAULT_ENV_ID`, so the schema
  default is the effective value. Unset **or empty** means `"0"` (an empty
  value is what `${VAR:-}` in a compose file produces).
* The value must pass `encode_segment` (it is a path segment of every
  request); otherwise `DefaultEnvironmentError` is raised at import — the
  server process ends with
  `ARCANE_MCP_DEFAULT_ENV='../0' is not a valid environment ID: ...`.
  Whether the environment *exists* is not checked at startup (that would be a
  request before the first tool call; an unknown id is the first call's 404).
* The internal defaults (`resolve_*`, `propose_operation`, `Operation`, the
  executors' `args.get("env_id", ...)`) use the same constant;
  `test_no_module_hard_codes_the_local_environment_as_a_default` keeps `"0"`
  out of the package.
* `env_id` has **no description** in the schema (decision): it sits on ~120
  tools, and one sentence would add about 6,000 characters to the full set.
  `list_environments`' description says what the ids are.
* `tests/__init__.py` pins the variable to `"0"` for the suite (a developer's
  `.env` may name another one; the constant is read once). The chain
  environment → constant → schema is tested on the real entrypoint in a
  subprocess (`tests/test_default_env.py`), the per-tool behaviour in-process
  by re-registering every module with a patched constant.
* Deviation: the brief says "env_id default from server config"; a per-call
  lookup was not chosen because the schema could not show it.

### 3. Environments

`Environment` (the body of both `POST /api/agents` and `PATCH /api/agents/{id}`)
has two writable fields, `name` and `enabled`
(`handler.go:372-`, `:444-`; details in `docs/api-notes.md` §5.13).

* `create_environment(name, enabled=True)` — was `(name, api_url, agent_token)`.
  Creates a `pending` record; Arcane assigns the `agent://` URL. **The answer
  holds no token or API key** (it is the `Environment` record), so nothing has
  to be echoed, marked or specially audited; the result passes the default
  mask like any other. Connecting the agent (pairing / enrollment tokens /
  the deployment snippet) is not exposed: those routes hand out credentials
  and are out of scope for this server.
* `update_environment(env_id, name=None, enabled=None)` — was
  `(env_id, name, api_url, agent_token)`. **No longer gated**: the reason for
  gating (Phase 4 review) was the URL and the token; a rename or an
  enable / disable is undone by the same tool. It is audited as `direct`.
  `enabled` on environment `0` is refused locally — Arcane drops it and
  answers 200, which would read as a success.
* Both `KNOWN_DRIFT` entries are gone; `docs/tool-classification.md` regenerated.

### 4. Registry password

Phase 4 already covered results, proposals, the confirmation text and the
audit arguments. Tested again per mode over the wire
(`test_update_registry_password_in_every_mode`: both result representations,
`get_operation_status`, `confirm_operation`, audit) — and one real leak found:

* **Bug (fixed, `29c0f2b`)**: redaction is by *name*. A server that quotes a
  rejected value in a sentence — Huma's validation errors do
  (`"validation failed: token hunter2 rejected"`) — put the password into the
  MCP error text, the `HTTP 422 on ...` log line and the audit entry.
  Now `api_request` remembers the string values a JSON body carries under
  secret-looking names (`audit.remember_sent_secrets`) and every text the
  redactor sees until the tool call ends is searched for them
  (`audit.sent_secrets_scope`, entered by `@tool(mcp)`).
* Limits: values shorter than 4 characters are not searched for (a 2-letter
  password would shred every text); only JSON bodies are scanned (the
  multipart `project` part carries files, which the name-based file redaction
  handles); a server that returns the value transformed (base64, upper-cased)
  is not caught.
* The stored operation of `update_registry` necessarily holds the password in
  memory until it is confirmed or expires (120 s); it is in no output.
* Not changed: the registry tools still take an unused `env_id` (registries
  are global). Removing it is a breaking change without a safety gain; noted
  for Phase 7/8.

### 5. Guard

`tests/test_credential_arguments.py`. The name check is the audit log's
`is_secret_key` plus a few names it does not need (`passphrase`, `api_key`,
`cert`, `session` ...). `ALLOWED` (each with its reason): the registry
`password` ×2, the confirmation `token` ×2, `reveal_secrets` ×7 (a boolean),
and `trigger_webhook.token` — **found by the guard**: a stub that takes a
webhook token and sends nothing. It is listed with the note that Phase 6
removes the stub; the stale-entry check then forces the entry out.
Headers: no request function has a `headers` parameter, the package contains
one `headers=` (AST), and every tool is driven in `none` and `token` mode with
a marker in its arguments — only httpx's own header names plus `x-api-key`
appear, with the configured value.

### 6. Descriptions and schema size

All 129 descriptions were walked. Twelve had three or four sentences or
"NOTE:" paragraphs; they are two sentences now and the argument guidance is
on the arguments. `create_container` claimed "optionally start": Arcane always
starts what it creates (`container/service.go` `CreateContainer`, the
`ContainerStart` after the create), and the description says so.
`"Asks for confirmation."` counts as one of the two sentences.

Still without a parameter description (`UNDESCRIBED` in
`tests/test_descriptions.py`, must be empty after Phase 6): the six stubs with
arguments, the tools whose request Phase 6 rewrites (`build_image`,
`commit_container`, `create_container`, `create_network`, `pull_image`,
`search_images`, `tag_image`) and `timeout` of `stop_container` /
`restart_container`.

Total definition size per tool set — characters of compact JSON of
`{name, description, inputSchema}`, the measure `tests/hermes_report.schema_sizes`
uses (title and annotations add about 170 characters per tool on the wire):

| Tool set (to be, Phase 7) | Tools | Before Phase 5 (`becec08`) | After | Ceiling in the test |
|---|---|---|---|---|
| `full` (token / elicit mode) | 129 | 77,074 | 69,021 | 71,000 |
| `readonly` (every `read` row) | 59 | 42,665 | 38,798 | 40,000 |
| `core` (the brief's list; all 24 exist) | 24 | 19,961 | 18,077 | 19,000 |
| the 30 Hermes tools | 30 | 25,873 | 23,669 | 24,500 |

On the wire (`tools/list`, with title and annotations) the full set is 90,784
characters (98,394 before). Removing `agent_token` (and the two environment
arguments) saved about 8,800 characters in the full set; the new parameter
descriptions cost about 1,200 net of the shorter `reveal_secrets` text.

### The Hermes deployment — what changed for the 30 tools

* **Requests: unchanged.** Same routes, methods, parameters and bodies. The
  only difference on the wire: `X-Arcane-Agent-Token` can no longer be sent
  (it was only sent when the model passed `agent_token`).
* **Schemas**: `agent_token` is gone from all 30; `env_id` shows the value of
  `ARCANE_MCP_DEFAULT_ENV`. A call that still passes `agent_token` is refused
  as an invalid argument (MCP error) before any request.
* **Descriptions**: `redeploy_project` is one sentence shorter (the
  `images_pulled=false` remark is gone); the others are unchanged.
* New optional variable for that deployment: `ARCANE_MCP_DEFAULT_ENV`.

### Deviations and decisions

* Brief 5.2 ("keep [the access token argument] only if necessary"): not
  necessary — the API has no such field — so it is removed, not marked.
* `update_environment` lost its confirmation (see 3). `tests/test_classification.py`'s
  list of gated writes shrank by one.
* `DEFAULT_ENV_ID` is fixed at import, like `ARCANE_MCP_CONFIRM` is checked at
  start; changing it needs a restart.
* The value-based redaction (4) was not in the brief; it is the fix for the
  leak its item 3 asked to verify.

### Open after Phase 5

* Phase 6: empty `UNDESCRIBED` and remove `("trigger_webhook", "token")` from
  `ALLOWED` together with the stubs; `KNOWN_DRIFT` still lists the container /
  image / network tools.
* The registry tools' unused `env_id`.
* Not verifiable without a live Arcane: that `POST /api/agents` with
  `{name, enabled}` passes Huma's validation (the schema marks the read-only
  fields `id` / `apiUrl` / `status` as required; that read-only fields are not
  required of a request is the assumption the route guard has made since
  Phase 1 — never observed on a server);
  that a remote environment really answers with the manager's API key alone
  (source reading only: no remote agent was ever called); the exact text of a
  Huma 422 for a registry body.
* README / CHANGELOG / SKILL.md beyond the corrected lines still describe 1.0 (Phase 8).

## Phase 6, part A — containers and stubs

Five code commits on top of `e08a5c1` (plus `5dd15da`, the schema ceiling, and the docs commit). Checked against `docs/arcane-openapi-v3.1.1.json`
and the Go source at tag v3.1.1 (paths below are relative to that checkout). 123
tools are registered (121 with `ARCANE_MCP_CONFIRM=none`); before: 129 / 127.

| Commit | What |
|---|---|
| `7605129` | `stop_container` / `restart_container`: `timeout` removed |
| `81fcc53` | `create_container` (command, env, labels) and `commit_container` (`repository`) send what the spec has |
| `d000864` | a secret `NAME=value` entry a call sent is redacted by value |
| `b2aab64` | six stub tools removed |
| `278d4d6` | `get_container_logs` implemented on `/logs/download` |

### `stop_container` / `restart_container` (review finding 9)

Re-verified: `ContainerActionInput` (`backend/internal/container/handler.go:88-93`)
has `action` and `signal` and nothing else, and the spec agrees. There is nothing to
map `timeout` to, so the argument is removed; a call that still passes it is an
argument error instead of a silently ignored value. `start_container` and
`restart_container` (two of Hermes' four action tools) still send exactly one
`POST .../containers/{id}?action=...` each; the only change for that deployment is
that `restart_container`'s schema lost `timeout` and its audit entry no longer
carries `"timeout": 10`.

### `create_container` (review finding 10)

* `command` is split with `shlex.split` and sent as `command` (the canonical
  field; `cmd` is its alias). An unbalanced quote is refused before any request.
* `env` is `list[str]` (`NAME=value`) or `dict[str, str]`, sent as `environment`
  (canonical; `env` is the alias). An entry without `=` or without a name is
  refused; the error names the variable, never the value.
* `labels` is `dict[str, str]` or the `a=1,b=2` string, sent as an object.
  `_labels_to_dict` moved from `volumes.py` to `listing.labels_to_dict` and is
  shared with `create_volume`; it now refuses a pair without a key.
* **No `start` argument** (deviation from the brief's "add `start: bool = False`
  ... or fix the docstring"): `ContainerService.CreateContainer` always calls
  `ContainerStart` right after `ContainerCreate` and force-removes the container
  when the start fails (`backend/internal/container/service.go:1806-1811`); the
  `Container` schema has no start flag. "Create without starting" cannot be
  offered, so the description says "create and start" (it has since Phase 5) and
  a test pins that there is no `start` property.
* Still `write`, not gated: only image, name, command, env and labels can be
  given — no mounts, ports, privileges or host config.
* Both `KNOWN_DRIFT` entries are gone; the body is checked against the spec's
  `Container` schema in `tests/test_tools/test_containers.py`.

Found on the way: environment values are credentials, and only the *name* found
them. When Arcane quotes a rejected value bare ("bad value hunter2 in
environment") it reached the error text, the server log and the audit entry.
`audit.remember_sent_secrets` now also remembers the value of a `NAME=value`
string whose name looks secret (`d000864`; the regression test fails without it).

### `commit_container`

`ContainerCommitRequest` has `repository`, `tag`, `comment`, `author`, `changes`,
`noPause`; the tool sent `repo`, which `additionalProperties: false` rejects. The
argument is now `repository` and required: with an empty one Arcane commits an
untagged image (`service.go:613-615`), which nobody asking for a snapshot wants.

### `list_containers` `all`, `list_networks`

Nothing left to change. `all` was removed in Phase 3 (`d8f5cbe`), and review
finding 8 (both tools not forwarding `agent_token`) ended with `agent_token`
itself in Phase 5. The explicit tests the brief asks for exist:
`tests/test_tools/test_container_lists.py` (the spec has no `all`, the tool has no
`all`, passing it is refused, every filter exists in the spec and reaches the
query string) and `tests/test_tools/test_network_lists.py` (same for networks).
Neither tool has a parameter that is not sent.

### Stub tools (review finding 13)

Seven tools sent no request and only failed (the brief says six). Six are removed
from registration, from `safety.TOOLS` and from `docs/tool-classification.md`:
`exec_in_container`, `get_container_stats`, `trigger_webhook`,
`create_volume_directory`, `upload_to_volume`, `delete_volume_file`. The seventh,
`get_container_logs`, is implemented. `tests/test_spec_routes.py` now asserts that
the only tools without a request are the three local helpers
(`confirm_operation`, `get_operation_status`, `read_audit_log`) and that none of
the six names comes back. No other notice-only tool exists (searched the tool
modules for "not supported" / "not available" / "notice").

**Unsupported capabilities — for the README (Phase 8):**

| Capability | Why there is no tool | What to use |
|---|---|---|
| Exec in a container | websocket only: `/api/agents/{id}/ws/containers/{containerId}/terminal` (`backend/api/ws/proxy_permissions.go`), not in the OpenAPI spec | the Arcane UI terminal, or `docker exec` on the host |
| Live container statistics (CPU, memory) | websocket only: `.../ws/containers/{containerId}/stats` | the Arcane UI; `inspect_container` for state, restart count and limits |
| Live / followed logs, project-level logs | websocket only (`.../ws/containers/{containerId}/logs`, `.../ws/projects/{projectId}/logs`) | `get_container_logs` per container (a snapshot of the last lines) |
| Create a directory, upload or delete a file in a volume | v3 replaced the volume browser's write routes with `PATCH .../volumes/{volumeName}/workspace`, a multipart request with a JSON manifest and file parts; not implemented | the Arcane UI; reading works (`browse_volume`, `read_volume_file`) |
| Trigger a webhook | `POST /api/webhooks/trigger/{token}` exists in v3.1.1 but is hidden from the spec and authenticated by the hook's token alone (`backend/internal/webhook/module.go:40-49`); a tool would take that credential as a model-supplied argument (Phase 5 rule) | call the URL from the CI system that owns the token; from the agent, the hook's action itself: `redeploy_project`, `update_container`, `run_updater` |
| A stop / restart timeout | `POST .../containers/{id}` takes `action` and `signal` only | set `stop_grace_period` in the compose file |
| Create a container without starting it | Arcane starts every container it creates | `create_container`, then `stop_container` |

Correction to earlier notes: Phase 1 recorded `trigger_webhook` as "trigger routes
were removed in Arcane v3", and the stub told the model so. The route was removed
from the *spec*, not from the server (`docs/api-notes.md` §4 already said so).

### `get_container_logs`

Route, parameters and content type re-verified:
`GET /api/agents/{id}/containers/{containerId}/logs/download` — operation
`download-container-logs`, path parameters only, a 200 without a schema in the
spec; `DownloadContainerLogs` (`handler.go:363-370`) -> `DownloadLogs`
(`service.go:2610-2635`: stdout + stderr, `Tail: "all"`, `Timestamps: true`,
demultiplexed unless the container has a TTY) -> `handlerutil.DownloadResponse`
(`application/octet-stream`, no `Content-Length`). It is in the agent command
table (`backend/pkg/agent/commands.go:37`), so remote environments are served.

Design (`src/arcane_mcp/logs.py`, `client.api_download`):

* **Arguments:** `container`, `tail` (default 50, lowered to 1000 at most, `< 1`
  is an error before any request), `search` (substring, case-insensitive for
  ASCII, no regex — a model-written regex on megabytes of log is a hazard and a
  substring covers "error", a request id, a date prefix), `env_id`.
* **Result:** `{container, lines_total, [search, lines_matched], returned,
  [truncated, hint], [note], lines}`, oldest first, newest last.
* **Never the whole body:** `api_download` hands chunks to `LineTail.feed`, which
  holds a `deque(maxlen=tail)` of lines of at most 8 KB each (the rest of a
  longer line is skipped). A test streams 20 MB and checks what is held.
* **Download limit:** `ARCANE_MCP_MAX_LOG_BYTES` (default 50 000 000, `0` = no
  limit). Beyond it the download is stopped and the call **fails**. Decision:
  the lines read by then are the *oldest*; returning them under a tool that
  promises the newest would mislead more than an error that says where to look.
* **Cleaning:** terminal escape sequences and control characters are removed
  (TTY containers), Docker's nanosecond fraction is cut from the timestamp
  (10 characters a line), invalid UTF-8 becomes U+FFFD.
* **Secrets:** every line goes through `mask_secrets` (URL credentials,
  `NAME=value`, JSON pairs, flags) *before* it is shortened to 500 characters,
  and a line cut at 8 KB loses its incomplete last word first — otherwise a URL
  cut before its `@` would show half a password (the test for it fails when
  that step is taken out). There is no `reveal_secrets`: a log line is not
  something that is edited and written back, and the switch would be one more
  credential-looking parameter. A line that is exactly `NAME=value ...` with a
  secret name is redacted from the `=` to its end (the env-entry rule of
  `mask_secrets`) — over-redaction accepted.
* **Budget:** lines are taken newest first until `ARCANE_MCP_MAX_RESPONSE_CHARS`
  minus 700 characters is used; when that drops lines the result says
  `truncated` and how many fit. The generic budget of `@tool(mcp)` stays behind
  it as the backstop.
* **Failures:** a 404 quotes Arcane ("No such container"); a connection cut
  mid-download is an error, not a short log; nothing is retried.
* Classified `read` (GET only; `readOnlyHint: true`), in no gated path, not
  audited. It is not one of Hermes' 30 tools.

Cost on a 50 MB log of 95-byte lines (526 315 lines), collector only, measured
once on this machine: 0.2 s without and 0.3 s with a search text. Rendering 1000
ordinary lines: 0.05 s.

### Schema size after this step (`tests/test_descriptions.py`)

| Tool set | Tools | Before (Phase 5) | After |
|---|---|---|---|
| full | 123 (was 129) | 69,021 | 67,784 |
| readonly | 58 (was 59) | 38,798 | 38,641 |
| core (to be) | 24 | 18,077 | 18,286 |
| Hermes 30 | 30 | 23,669 | 23,627 |

`core` grew by the real `get_container_logs` schema (651 characters). The ceiling
for `full` is lowered to 69,000.

### The Hermes deployment — what changed for the 30 tools

* `restart_container`: no `timeout` in the schema, none in the audit entry's
  `arguments`. Request unchanged (`POST .../containers/{id}?action=restart`, no
  body). `start_container`: unchanged.
* The other 28: unchanged. No pinned tool was renamed, removed or given a request.

### Deviations and decisions

* `create_container` has no `start` argument (above).
* `commit_container.repository` is required, although Arcane accepts none.
* The stub count is seven, not six; six removed, one implemented.
* `get_container_logs` fails on a log over the download limit instead of
  returning what it has.
* `README.md`, `SCENARIOS.md` and `.skills/arcane-mcp/SKILL.md` were corrected
  only where they named a removed tool or a wrong count; the rewrite is Phase 8.

### Not verifiable without a live Arcane

* That `/logs/download` really streams (chunked, no buffering in Arcane or in a
  reverse proxy in front of it) and how long a multi-hundred-MB log takes; the
  timeout between chunks is `ARCANE_HTTP_TIMEOUT` (120 s).
* The download through a remote agent's tunnel (source reading only).
* Huma's 422 texts for a `create_container` / `commit_container` body, and that
  `POST /containers` with `{image, name}` alone passes validation (the schema
  lists no required fields; the handler checks name and image itself).

### Open after Phase 6 part A

* Part B: `KNOWN_DRIFT` / `UNDESCRIBED` still list `search_images`, `pull_image`,
  `tag_image`, `build_image`, `create_network` (and `remove_image`'s `force`).
* Phase 7: `get_container_logs` belongs in `core` and `readonly`.
* Phase 8: README table of unsupported capabilities (above), `ARCANE_MCP_MAX_LOG_BYTES`
  in the configuration table, CHANGELOG.

## Phase 6, part B — everything else that was wrong against the spec

Nine code commits on top of `4038aa4`, each checked against
`docs/arcane-openapi-v3.1.1.json` and the Go source at tag v3.1.1 (evidence with
file and line in `docs/api-notes.md` §2.4, §2.5 and §3 "Scoped runs"). 121 tools
are registered (119 with `ARCANE_MCP_CONFIRM=none`); before: 123 / 121.

| Commit | What |
|---|---|
| `354b991` | `upload_image`, `get_image_export`, `download_volume_backup` removed; the route guard reports a missing required body and a JSON-parsed file download |
| `28af88b` | `search_images` (`term`), `pull_image` (`imageName`), `tag_image` (`repository` / `tag`), `build_image` (`contextDir`, `tags`, `dockerfileInline`) |
| `a4d7837` | `create_network`: `options.driver` |
| `2e9573c` | `create_volume_backup` reads the 202 JSON answer and returns the backup record |
| `b4934e4` | new `project_up` (`deploy?action=up`) |
| `8113bf6` | `update_project(env_content=...)` |
| `c632dd4` | `run_updater(scope=, targets=)` and a short report of the executed run |
| `8a59b94` | the registry tools lose their unused `env_id` |
| `6fd56bb` | `get_project_file` takes `path` (`relativePath`) |

### `KNOWN_DRIFT` is empty

| Entry | Fix |
|---|---|
| `search_images` `query:query` | sends `term`. The endpoint is Docker's registry search (Docker Hub), not a search of the local images: the description says so; the result is `{term, count, items: [{name, description (120 chars), starCount, official?}]}` |
| `pull_image` `repository` / missing `imageName` | one argument `image` (`nginx:1.27`, `ghcr.io/org/app`). Body `{imageName}`; `tag: "latest"` is added only when the reference has no tag or digest (a colon before the last `/` is a registry port). Whitespace in a reference is refused before the request |
| `tag_image` `repo` / missing `repository` | `target` stays one `repo[:tag]` argument and is split into `{repository, tag}`; a digest reference is refused |
| `build_image` `tag` / missing `contextDir` | `context_dir` (required: a directory on the Arcane host or a git URL), `tags` (list, at least one), `dockerfile_content` (optional, sent as `dockerfileInline`; the spec's `dockerfile` is a path). `load: true` is always sent so the image ends up in the local Docker daemon, as the Arcane UI does for the local build provider |
| `create_network` top-level `driver` | `{name, options: {driver}}` |

Already fixed by earlier phases and only re-checked here (tests exist):
`remove_image` `force` as a query parameter
(`test_image_safety.py`), `list_webhooks` without `start` / `limit`
(`6cc548b`), `prune_system` mode objects, `update_container` without a body,
`trigger_upgrade` as plain JSON on `/system/upgrade/jobs`.

`pull_image` and `build_image` return the short stream summary the project
actions return (`workflows.stream_summary`: `success`, `action`, `image` /
`tags`, `activityId`, `log_lines`, `log_tail` — the last five lines) instead of
the whole pull / build log cut by the budget. No tool returns a raw action
stream any more.

### The route guard found three more tools that could not work

`check_request` in `tests/test_spec_routes.py` had two blind spots: it only
looked at a body when one was sent, and it never looked at the answer. Two new
problem codes:

* `body-required` — no body although the operation's `requestBody` is required;
* `response-not-json` — a GET whose 200 declares no JSON content (Huma declares
  none for a streamed answer; on a GET that is a file download or an event
  stream). `FILE_DOWNLOADS` lists the one tool that reads such an answer on
  purpose, `get_container_logs` (streamed, bounded).

They found exactly three tools, all removed (same reasoning as review finding
13: a tool that can only fail costs schema space in every request and invites a
call that cannot work):

| Tool | Why it could not work |
|---|---|
| `upload_image` | posted no body; `POST .../images/upload` requires `{uploadId}` of a finished upload session (`image/handler.go:541-549`) — 422. The server cannot create that session from a tool argument |
| `get_image_export` | `GET .../images/{name}/export` streams a tar archive; the tool read all of it into memory and then failed with "body is not JSON" |
| `download_volume_backup` | the same with `GET .../volumes/backups/{id}/download` |

For the README's table of unsupported capabilities (Phase 8), in addition to
the rows of part A:

| Capability | Why there is no tool | What to use |
|---|---|---|
| Upload an image archive (`docker load`) | needs a chunked upload session and the archive's bytes; neither can come from a model | the Arcane UI, or `pull_image` |
| Download an image export or a volume backup | binary archives of any size; an MCP result is text | the Arcane UI; `list_volume_backups` shows what exists, `restore_volume_backup` uses one in place |

### `create_volume_backup`

The endpoint answers 202 with one JSON document (`VolumeBackupEntry`, status
`running`, with an `activityId`); the backup itself runs as an activity. Read as
an action stream the answer became `{"success": true, "logs": []}` — the record
was lost (the regression test fails with a `KeyError` on the old code). Result
now: `{started, backup: {id, volumeName, createdAt, status, size, type},
activityId, note}`. The three optional body fields (`destination`, `policyId`,
`s3DestinationId`) are not exposed.

Seen on the way, not changed: backup fixtures in the volume tests use the status
`completed`; v3.1.1 has `running` / `succeeded` / `failed`
(`types/backup.go:276-278`). No code depends on the value.

### `project_up`

`POST .../projects/{id}/deploy?action=up` is in the spec (`action` enum `up,
redeploy, pull`) and is `ProjectService.DeployProject` — the deploy that
`redeploy` runs after its pull. Sent with empty `ProjectDeployOptions`: images
are pulled or built only when missing, containers whose configuration or image
differs from the compose file are recreated (`RecreateDiverged`), volumes are
kept, orphans are removed only for GitOps-managed projects.

* **Classification: `destructive`, idempotent, gated.** Decided by what it does:
  on a stopped project it only creates and starts, but on a running project
  whose compose file was changed (by `update_project`, the UI or GitOps) it
  replaces the containers that diverged, and whatever those kept outside volumes
  is gone. It is also the step at which a stored compose file — privileged
  containers, host mounts — starts to run. Same gate as `redeploy_project`; a
  second call on an up-to-date project changes nothing (idempotent).
* Result: `workflows.action_summary` through an executor shared with
  `redeploy_project` (`workflows._run_deploy`), no `images_pulled` note (there
  is no pull that could have failed first).
* `deploy_project` ("created stopped — start it with ...") and the warning of
  `project_down` now point at `project_up`; `update_project` names both.
* No GET of its own; like the other gated project tools it resolves with
  `fresh=True, verify=True`.
* For Phase 7: `project_up` belongs in `core` next to `project_down` (the
  brief's list predates the tool). `CORE_TO_BE` in `tests/test_descriptions.py`
  is unchanged.

### `update_project(env_content=...)`

`envContent` is a writable field of the PATCH body and the handler applies only
the submitted fields, so the three arguments are independent. Rules, the same
as for `compose_content`:

* `refuse_masked_content(env_content, ".env file")` before any request, in
  every mode;
* one `GET .../compose` (it carries `composeContent` and `envContent`) serves
  both comparisons; a missing `envContent` is an empty file;
* proposal: `changes` gains `.env: adds A; REMOVES B; changes C` (variable
  names only — a name is not a secret, a value may be), `env` holds the name
  lists and `secret_values_changed`, `env_diff` is the unified diff of the two
  **redacted** files (`compose.unified_diff`, so a line that differs only in a
  secret value does not appear). `env_diff` keeps its line structure in the
  elicitation text like `diff`;
* no risk analysis for an `.env` file: `risk_level` / `risks` / `plan` are only
  there when a compose file is sent. A variable can switch on something the
  compose file reads (`${PRIVILEGED:-false}`): `compose_plan` flags such
  settings on the compose side as "from a variable", and that flag is not
  re-evaluated against the new `.env`. Listed as open.

Not verified: what Arcane does with `envContent: ""` (the write path skips an
empty value when *creating*; for an update the source was not followed to the
end). The description says "replaces the current one" and nothing more.

### `run_updater`: `scope` / `targets`, and a short report

`UpdaterOptions` has `type` and `resourceIds` (`docs/api-notes.md` §3 "Scoped
runs"). Two arguments instead of one per kind keep the schema small:
`scope: project | container | image` and `targets: list[str]` (at most 20; both
or neither).

* `project`: names and UUIDs go through `resolve_project(fresh=True)`;
  `compose:<name>` — the pseudo-ID `projects_with_updates` shows as
  `discoveredRef` — is sent as it is. That closes the open issue "untracked
  compose projects cannot be updated": `resolve.check_reference`'s hint now
  names this call.
* `container`: one inspect GET per target turns a name or short ID into the
  complete ID (the scoped path hands the ID to the engine as given); an unknown
  container is that request's 404 and nothing is proposed.
* `image`: sent as given (Arcane normalises the reference itself).
* The dry run takes the same scope.
* `forceUpdate` is not exposed.

The executed run now goes through an executor and returns
`updater._run_summary`: the counters, `activityId`, `duration`, and at most 20
each of `updated_items` (`from` → `to`), `failed_items` (`error`) and
`not_updated` (`reason`) — instead of `UpdaterResult` with the `details` of
every resource (closes "Open after Phase 4": "run_updater's real run returns
Arcane's UpdaterResult as it is"). `success` is false when an item failed
(`UpdaterResult.success` is `omitempty`, i.e. absent when false); a run that
ran to its end and partly failed *returns* that report, as
`update_project_images` does.

Changed for callers: the confirmation token of `run_updater` stores an executor
with `{env_id, params, body}` instead of an endpoint, and the `target` of a
scoped run is `"<scope>: <ids>"`.

### `trigger_webhook`

Decided in part A and unchanged: removed, not moved to the v3 route.
`POST /api/webhooks/trigger/{token}` exists in v3.1.1 but is hidden from the
spec and authenticated by the hook's token alone, so a tool would take that
credential as a model-supplied argument (Phase 5 rule); what a hook does is
available directly (`redeploy_project`, `project_up`, `update_container`,
`run_updater`).

### Two more "argument that is never sent / never enough" bugs

* **Registry tools' `env_id`** (open after Phase 5): removed from all six.
  Guard: `tests/test_default_env.py::test_a_tool_that_takes_env_id_sends_it`
  drives every tool that has the argument and requires it in a request path.
* **`get_project_file`** sent no `relativePath`, i.e. asked for the project
  directory: 400 "workspace path is a directory". New required `path`. There is
  still no tool that *lists* a project's workspace
  (`GET .../projects/{id}/workspace?path=`); left out to keep the schema small —
  the compose file names the files a project uses.

### Schema size after this step (`tests/test_descriptions.py`)

| Tool set | Tools | Before (part A) | After |
|---|---|---|---|
| full | 121 (was 123) | 67,784 | 68,888 |
| readonly | 56 (was 58) | 38,641 | 38,178 |
| core (to be) | 24 | 18,286 | 18,446 |
| Hermes 30 | 30 | 23,627 | 23,627 |

`full` grew although two tools went: every parameter of the five rewritten
tools now has a description, and `project_up`, `env_content`, `scope` /
`targets` and `path` are new. It is 112 characters under its ceiling (69,000);
the next addition to `full` has to raise the ceiling on purpose.

### The Hermes deployment — what changed for the 30 tools

Nothing. `uv run python -m tests.hermes_report` at `4038aa4` and at `6fd56bb`
prints the same table, character for character (annotations, default result
sizes, schema sizes), and none of the 30 tools was edited:
`pull_project_images` and `redeploy_project` still send the same single POST
(`redeploy_project` through the shared `_run_deploy`, same body `{"build":
true}`, same progress line, same summary).

### Open-issue lists walked

"Open after Phase 3":

| Item | State |
|---|---|
| `get_registry` / `list_environments(detail=True)` unredacted | closed in Phase 4 / 5 |
| audit log stores whole results | closed in Phase 4 |
| `pull_project_images` / `redeploy_project` ungated | closed in Phase 4 (`pull_project_images` stays ungated by decision) |
| `timeout`, `KNOWN_DRIFT` entries | closed: part A and this step; the table is empty |
| README / CHANGELOG / SKILL describe 1.0 | Phase 8 (only counts and tool names were corrected here) |
| suite run time | about 2 min 50 s now (4,702 tests) |
| read in the source only (short IDs in paths, sort columns, ...) | unchanged: needs a live Arcane |

"Phase 3 review fixes": (19) text block + `structuredContent` = twice the budget
— left, a decision for the owner as recorded there.

"Open after Phase 4" / "Phase 4 — integration":

| Item | State |
|---|---|
| `agent_token`, stubs, `trigger_webhook` | closed in Phase 5 / part A |
| `KNOWN_DRIFT` list | closed here |
| `run_updater`'s real run returns `UpdaterResult` as it is | **fixed here** (`c632dd4`) |
| `remove_volume` names users from one page of 100 containers | left: preview text only (users beyond the page are shown as short IDs, nothing is hidden); a second page costs a request on every removal |
| not verifiable without a live Arcane | unchanged |

"Open after the Phase 4 review fixes":

| Item | State |
|---|---|
| (2) cascade not computed for images / networks | left: the counts are marked as minimums; computing it means re-implementing Arcane's prune plan |
| (8) by-name-only masking gaps (bare `password: x` in prose, argv pairs, unmarked base64) | left: heuristics of the mask, no spec question; each widening has cost false positives before |
| (3) fixed head of the confirmation text bounded per line, not as a whole | left; `env_diff` is a trailing preview and is cut like `diff`, the verdict line `changes` is one bounded line also with the `.env` part |
| (11) `build.secrets` / `build.ssh`, `extends`, `include`, `env_file` not analysed | left (named in the plan's `notes`); new here: a new `.env` is not evaluated against the compose file's variables |

"Open after Phase 5": `UNDESCRIBED` is empty; the registry tools' `env_id` is
gone; the rest is Phase 8 or needs a live Arcane.

### Deviations and decisions

* Three tools removed that the brief does not name (above).
* `pull_image` has one `image` argument instead of the spec's `imageName` +
  `tag` pair; `tag_image` keeps `target` and splits it.
* `build_image` always sends `load: true` and exposes none of the other
  `BuildRequest` options (`push`, `platforms`, `buildArgs`, `noCache`, ...).
* `project_up` is classified destructive although "start" sounds harmless.
* `run_updater` takes `scope` + `targets`, not three id lists; `container`
  targets cost one GET each before the proposal.
* `create_network` got no new options (`internal`, `attachable`, `labels`).
* `README.md` and `.skills/arcane-mcp/SKILL.md` were corrected only where they
  named a removed tool or a wrong count; the rewrite is Phase 8.

### Not verifiable without a live Arcane

* Every body and parameter above is from the spec and the Go source; none was
  sent to a server. In particular: that Huma accepts `{imageName}` without
  `tag`; that a build with `load: true` and an inline Dockerfile works with the
  local provider (the build engine is an external module); the 25-result limit
  of the registry search (Docker's default, not set by Arcane).
* `deploy?action=up` on a running, unchanged project is a no-op (compose's
  `RecreateDiverged`) — the reason for `idempotent`.
* Scoped updater runs: that `engine.UpdateContainer` needs the complete
  container ID (the tool resolves it either way), and the item list a scoped
  run returns.
* `PATCH` with `{envContent: ""}`.

### Open after Phase 6 part B

* Phase 7: `project_up` in `core`; `get_container_logs` in `core` and
  `readonly` (part A).
* Phase 8: README rows for the removed tools (above), CHANGELOG entry from the
  list below, the `full` schema ceiling.
* A new `.env` is not checked against risky compose settings that read a
  variable.
* No tool lists a project's workspace files.

## Phase 7 — tool sets (and HERMES item 6: server-side limits)

A server now registers a selection of the table's tools, decided once at
startup. Default: the 26 `core` tools instead of all 121.

### What was built

* `src/arcane_mcp/toolsets.py` — `resolve(environ, mode) -> Selection`, a pure
  function over `safety.TOOLS`:
  `ARCANE_MCP_TOOLSET` (`core` default | `readonly` | `full` | `none`) →
  `ARCANE_MCP_TOOLS_INCLUDE` adds → `ARCANE_MCP_TOOLS_EXCLUDE` removes →
  `ARCANE_MCP_READ_ONLY=1` keeps class `read` only.
* One source: `safety.TOOLS`. The table is now written as one block per tool
  module (`safety._TABLE`); a row's block is its `group`, and `core=True` on a
  row puts it into the default set. `readonly` is "class is `read`" — the same
  field `readOnlyHint` comes from, so the two cannot disagree. No name
  patterns anywhere. `docs/tool-classification.md` (generated) gained the
  `group` and `core` columns.
* Tags for the include / exclude lists: the tool sets (`core`, `readonly`,
  `full`), the classes (`read`, `write`, `destructive`) and the 14 groups.
  A test checks that a tool's group is the module that registers it.
* Enforcement: `safety.serve_only(mcp, names)` before the modules'
  `register(mcp)`; `@tool(mcp)` then skips every function outside the set.
  `server.build_server()` afterwards compares what was registered with what
  was selected and refuses to start on a difference.
* `server.py`: `build_server()` (the module still exposes `mcp`, built at
  import, for `fastmcp run` and the console script); server name `arcane-mcp`
  (brief Phase 8, trivial — done here); the hard-coded "Registered 14 tool
  modules" is replaced by
  `arcane-mcp: toolset=core: 26 of 121 tools; confirmation mode: elicit`
  on stderr (include / exclude / read-only are named when set).

### Verified in FastMCP 3.3.1

`docs/fastmcp-notes.md` §3 describes tags and `enable()` / `disable()`. I did
not use them: a visibility transform can be undone by a later `enable()` —
also per session with `ctx.enable_components` —, tags travel to the client in
`_meta.fastmcp.tags` with every definition, and the pydantic schemas of the
unselected tools would still be built at every start. A function that is never
passed to `mcp.tool()` cannot come back. Observable behaviour is the same as
for a disabled tool, checked through the in-memory client
(`tests/test_toolsets.py`) and once by hand over stdio
(`python -m arcane_mcp.server`, `fastmcp.Client` with `StdioTransport`): the
tool is absent from `tools/list` and `tools/call` answers
`Unknown tool: 'remove_volume'`.

### `core` (26)

The brief's list, adjusted to the tools that exist:

`find_project list_projects get_project projects_with_updates
get_project_compose update_project update_project_images redeploy_project
restart_project project_up project_down list_containers inspect_container
get_container_logs start_container stop_container restart_container
list_images list_environments get_updater_status get_updater_history
list_events list_activities get_activity read_audit_log confirm_operation`

* `project_up` (Phase 6B) is in: without it `project_down` has no opposite.
* `get_container_logs` (Phase 6A) is in.
* `list_environments` is added (not in the brief's list): every core tool
  takes `env_id`, and no other tool tells a model which IDs exist. It costs
  1,138 characters; without it `core` would be 18,885.
* `confirm_operation` is in `core` by its row, and — like every token tool —
  not registered with `ARCANE_MCP_CONFIRM=none` (25 tools then).
  `get_operation_status` is not in `core`.

### "Exactly these tools": `ARCANE_MCP_TOOLSET=none` + include

The brief leaves the spelling open. I chose `none` over an extra
`ARCANE_MCP_TOOLS_ONLY` variable: it needs no rule for what the other
variables mean when "only" is set, and the one resolution order explains it
(start from nothing, add the list). For the Hermes deployment:

```
ARCANE_MCP_CONFIRM=none
ARCANE_MCP_AUDIT_LOG=stderr
ARCANE_MCP_TOOLSET=none
ARCANE_MCP_TOOLS_INCLUDE=list_containers,get_container_counts,list_images,get_image_counts,list_networks,get_network_counts,list_ports,list_volumes,get_volume_counts,get_volume_sizes,list_projects,get_project_counts,get_docker_info,check_image_update,get_image_update_summary,get_updater_status,get_updater_history,get_image_vulnerabilities,get_vulnerability_summary,get_vulnerability_summary_all,list_all_vulnerabilities,list_ignored_vulnerabilities,get_scanner_status,list_activities,get_activity,list_events,restart_container,start_container,pull_project_images,redeploy_project
```

That serves exactly the 30 names, 26 with `readOnlyHint == True` and 4
without (`test_the_hermes_list_as_the_only_tools`). Adding
`ARCANE_MCP_READ_ONLY=1` leaves the 26. A `none` tool set without an include
list is a startup error, not a server with no tools.

**Without these variables the Hermes deployment breaks on upgrade:** `core`
has only 11 of its 30 names. This is the main breaking change of the phase.

### Fail closed

The server does not start (`ConfigurationError` at import of
`arcane_mcp.server`, before any transport is opened) for:

| case | message names |
|---|---|
| unknown `ARCANE_MCP_TOOLSET` | the value and the four valid ones |
| an include / exclude entry that is neither a tool nor a tag | the entry, the closest known name, the list of tags |
| `ARCANE_MCP_READ_ONLY` that is not `1/true/yes/on` or `0/false/no/off`/empty | the value |
| nothing left to serve | the settings |
| `ARCANE_MCP_CONFIRM=token`, a gated tool selected, `confirm_operation` not | the gated tools |
| `confirm_operation` / `get_operation_status` named in the include list with `ARCANE_MCP_CONFIRM=none` | the tool |
| a selected tool that no module registered | the tool |

Names are exact: no case folding, no wildcards. A typo in the *exclude* list
is the dangerous one (the tool it meant would be served), hence an error there
too.

### Decisions beyond the brief

* **`ARCANE_MCP_READ_ONLY=1` drops silently.** A non-read tool that another
  variable asked for — even by name — is removed without an error: the switch
  is the backstop "whatever the other variables say", so it must not depend on
  the other variables being consistent with it. The startup line says
  `read-only` and the count.
* **`token` mode without `confirm_operation` is refused at startup** when a
  gated tool is selected: every such call would end in a token nobody can
  redeem.
* **`elicit` mode without `confirm_operation` is allowed** — it is how an
  operator rules out the agent-only token fallback. `propose_operation` then
  fails closed for a client that cannot be asked: a `ToolFailure`, an
  `operation_declined` audit entry, no token
  (`test_elicit_without_confirm_operation_fails_closed_for_a_client_that_cannot_be_asked`;
  it fails when the new check is disabled). A server without a recorded
  selection (tests) behaves as before.
* **`readonly` contains `get_operation_status`** (class `read`) in `elicit` /
  `token` mode although nothing in `readonly` issues a token. Kept: the brief
  defines the set as every read row, and a special case would be a second
  rule. `ARCANE_MCP_TOOLS_EXCLUDE=operations` removes it (and `read_audit_log`).
* **A tag never brings in a token tool in `none` mode**; only naming one is an
  error.
* Not done: an `arcane://tools` resource listing every tool with its sets
  (RS17 idea). `docs/tool-classification.md` carries the same information
  statically.

### Schema size per tool set

`tests/test_descriptions.py::test_total_schema_size_per_tool_set` (ceilings;
`core` must also stay under 30 % of `full`). "Definitions" is compact JSON of
`{name, description, inputSchema}`; "wire" is the complete `tools/list` entry
(`title`, `annotations`, `outputSchema`, `_meta` as well), measured over stdio.

| `ARCANE_MCP_TOOLSET` | tools | read-only | definitions | wire | ceiling (definitions) |
|---|---:|---:|---:|---:|---:|
| `core` (default) | 26 | 16 | 20,023 | 24,301 | 20,500 |
| `readonly` | 56 | 56 | 38,178 | 47,390 | 40,000 |
| `full` | 121 | 56 | 68,888 | 88,889 | 69,000 |
| Hermes: `none` + its 30 names, `ARCANE_MCP_CONFIRM=none` | 30 | 26 | 23,627 | 28,569 | 24,500 |

With `ARCANE_MCP_CONFIRM=none`: `core` 25 tools, `readonly` 55, `full` 119.
The default went from 68,888 to 20,023 characters of definitions (29 %).

### The Hermes deployment — what changed for the 30 tools

Requests, schemas, annotations and results of the 30 tools are unchanged
(`uv run python -m tests.hermes_report` prints the same table). What changes
is whether they are registered: set the four variables above. The server name
in `initialize` is now `arcane-mcp` (was `opencode-arcane-mcp`).

### Tests

`tests/test_toolsets.py` (43 tests): golden lists of the three sets; each set
on the real server through the in-memory client, with the startup line;
`readonly` has only `readOnlyHint == True`; include / exclude / none /
read-only combinations on the pure function; every fail-closed row above;
unselected tools not listed and not callable; `serve_only` misuse; the Hermes
list as the only tools (30, 26 / 4), with the read-only switch (26), and
refused in `token` mode. Changed: `test_spec_routes`
(`test_every_tool_module_is_registered_by_the_server` builds the server with
`full`), `test_default_env` (its subprocess sets `full`),
`test_classification` (document columns), `test_descriptions` (tool sets from
the table, `core` 26).

### Not verifiable without a live Arcane

Nothing in this phase talks to Arcane. Not checked against real clients: how
Hermes / mcp-proxy 0.15.2 show a server whose startup fails (the process exits
with a traceback ending in the `ConfigurationError` line on stderr).

### Open after Phase 7

* Phase 8: CHANGELOG entry (list below); README "Tools" section still lists
  all 121 by category without marking `core`; `.skills/arcane-mcp/SKILL.md`
  and `SCENARIOS.md` still speak of 121 tools without the tool sets.
* The startup traceback could be a one-line message (catch
  `ConfigurationError` in `main()`); the import-time build keeps
  `fastmcp run src/arcane_mcp/server.py` working, which is why it raises there.

## HERMES item 7 — native Streamable HTTP transport, and `ARCANE_API_KEY_FILE`

Two commits (`feat(client)`: the key file; `feat(transport)`: the transport),
then docs. stdio remains the default; nothing changes for a deployment that
sets none of the new variables, except the two points under "Decisions".

### What was built

| Variable | Default | |
|---|---|---|
| `ARCANE_MCP_TRANSPORT` | `stdio` | `stdio` \| `http`; anything else stops the server |
| `ARCANE_MCP_HTTP_HOST` / `_PORT` | `127.0.0.1` / `8000` | bind address; the path is always `/mcp` |
| `ARCANE_MCP_HTTP_TOKEN` / `_TOKEN_FILE` | — | mandatory for `http`; ≥ 16 visible ASCII characters |
| `ARCANE_MCP_HTTP_ALLOWED_HOSTS` | — | extra `host` / `host:port` values accepted as `Host` |
| `ARCANE_API_KEY_FILE` | — | file with the Arcane API key (instead of `ARCANE_API_KEY`) |

* `src/arcane_mcp/secretfile.py` — `read_secret(NAME)`: `NAME`, or the stripped
  content of the file `NAME_FILE` names. Both set → error. A named file that
  is missing, unreadable, empty, not UTF-8 or over 16 KiB → error; never
  "no secret". No message contains a secret.
* `src/arcane_mcp/transport.py` — `read_transport`, `read_http_settings`
  (validates everything, fails closed), `HTTPGuard` (ASGI middleware),
  `GuardedFastMCP` (FastMCP subclass: `/healthz` route, `http_app` override
  that always puts the guard first), `run(server)`.
* `server.py` — `build_server()` validates the transport and the key-file
  configuration before anything is registered; the startup line ends in
  `; transport: stdio` or `; transport: http on 127.0.0.1:8000/mcp (bearer
  token required; allowed hosts: localhost, 127.0.0.1, [::1])`.

Guard order and answers (each a fixed JSON body, nothing about the server):

1. `Host`: exactly one header, parsed strictly (`host`, `host:port`, `[v6]`,
   `[v6]:port`), must match the allowlist → otherwise **421** (the status the
   MCP SDK's own check uses).
2. `Origin`, if present: scheme `http` / `https` and a host on the same
   allowlist → otherwise **403** (`null`, `file://`, other sites).
3. `Authorization: Bearer <token>`: exactly one header; SHA-256 digests
   compared with `hmac.compare_digest` (one comparison whatever was sent, so
   neither content nor length shows in timing) → otherwise **401** with
   `WWW-Authenticate: Bearer realm="arcane-mcp"` (plus
   `error="invalid_token"` when a bearer token was presented).

A token in the query string, a cookie or another header is not accepted
(uvicorn's access log prints the request line, so a query-string token would
be logged). WebSocket scopes are closed (1008); the server has none.

### Verified in FastMCP 3.3.1 / mcp 1.27.1 (details: `docs/fastmcp-notes.md` §8)

* `run(transport="http", host, port, path)` → `run_http_async` → **`http_app`**
  → uvicorn; `"streamable-http"` is the same transport; the `fastmcp` CLI goes
  through `run_async` and therefore through `http_app` too.
* FastMCP does not pass the SDK's `TransportSecuritySettings` to the session
  manager: no Host / Origin check exists unless we add one.
* `FastMCP(auth=...)` is built for OAuth / JWT. Its static variant
  (`StaticTokenVerifier`) is a development helper with a dictionary lookup,
  and an auth provider wraps only the MCP route — a custom route (`/healthz`)
  would be open. Hence one ASGI middleware in front of everything.
* Elicitation and progress over HTTP work in the default stateful mode
  (tested over a real loopback socket). With `FASTMCP_STATELESS_HTTP=true`
  elicitation is impossible; the existing fallback (token flow with a note)
  applies and nothing runs unasked. Run by hand, both modes.

### Decisions

* **Subclass instead of "add middleware in `main()`".** The first version of
  the idea — pass `middleware=[guard]` to `mcp.run()` — leaves
  `fastmcp run src/arcane_mcp/server.py --transport http` (documented in
  AGENTS.md "Quick Commands") serving the same server with no token at all.
  `GuardedFastMCP.http_app` closes that: any HTTP application of this server
  has the guard, and building one without a token raises. Test:
  `test_there_is_no_way_to_an_http_application_without_the_guard` (http,
  streamable-http, sse).
* **`main()` now runs `transport="stdio"` explicitly** instead of
  `mcp.run()`: before, `FASTMCP_TRANSPORT=http` in the environment turned the
  entrypoint into an unauthenticated HTTP server. One variable decides now.
  (Breaking for anyone who relied on that; listed below.)
* **Loopback names are always allowed**, `ARCANE_MCP_HTTP_ALLOWED_HOSTS` adds
  to them rather than replacing them: the container's own health check calls
  `127.0.0.1`, and a `Host: localhost` request cannot be produced by a
  DNS-rebinding page (its `Host` is the attacker's name). The brief's wording
  ("default localhost forms plus the bind host") allowed either reading.
* **An entry without a port allows any port**; with a port, only that one.
  No wildcards (`*`, `*.example.org`, `host:*`) — refused at start.
* **Token rules beyond the brief:** at least 16 characters, visible ASCII, no
  whitespace (a header value); `TOKEN` and `TOKEN_FILE` together are refused.
  A placeholder such as `changeme` does not start a network service.
* **`/healthz` is liveness only** (`{"status": "ok"}`), behind the token like
  every route, and sends nothing to Arcane: the deployment filters routes in
  front of Arcane, and a health check that fails when Arcane is down would
  restart a healthy MCP server.
* **No TLS, no rate limit.** uvicorn could take a certificate, but the
  deployment has a private container network; README says to put a reverse
  proxy in front for anything else.
* **The key file is read once**, when the first request builds the client
  (startup only validates it). Rotating the key means restarting the server —
  same as with the variable.
* **Messages for a missing API key are unchanged** (they still name
  `ARCANE_API_KEY` only): they are model-facing error texts pinned by tests.

### The Hermes deployment — what changes

Nothing for the 30 tools: requests, schemas, annotations, results are the same
on both transports. To drop mcp-proxy:

```
ARCANE_MCP_TRANSPORT=http
ARCANE_MCP_HTTP_HOST=0.0.0.0
ARCANE_MCP_HTTP_TOKEN_FILE=/run/secrets/<token file>      # the token mcp-proxy checked
ARCANE_MCP_HTTP_ALLOWED_HOSTS=<the name:port Hermes uses in its URL>
ARCANE_API_KEY_FILE=/run/secrets/<key file>               # optional, instead of ARCANE_API_KEY
```

Hermes' URL becomes `http://<name>:8000/mcp` with the same bearer token; the
health check must send the token to `/healthz`. `read_only: true` is fine:
the HTTP transport writes no file. uvicorn's access log goes to stdout (there
is no stdio protocol on it in this mode), the audit log to stderr as before.

### Tests

`tests/test_secretfile.py` (22) and `tests/test_http_transport.py` (104, most
of them parametrised hosts / origins / tokens / bad configurations). The guard
tests fail when the guard is taken out of `http_app` and when the digest
comparison is skipped (both tried). `test_credential_arguments` now pins that
`"ARCANE_API_KEY` appears in `client.py` only and that nothing reads it with
`environ.get`.

### Not verified

* Hermes v1.0.3 as the HTTP client (session handling, its reaction to 401 /
  421, whether it sends `Origin`) — only FastMCP's own client and raw
  JSON-RPC were used.
* Behind a reverse proxy: which `Host` arrives depends on the proxy
  (`proxy_set_header Host`); list that name in `ARCANE_MCP_HTTP_ALLOWED_HOSTS`.
* IPv6 binding (`ARCANE_MCP_HTTP_HOST=::1`) is only tested up to the arguments
  handed to `run`; no socket was opened on `::1`.

### Open after this step

* Phase 8: CHANGELOG, and `.skills/arcane-mcp/SKILL.md` does not mention the
  transport.
* A failed start is still a traceback ending in the `ConfigurationError` line
  (see "Open after Phase 7").

## ARCANE_MCP_CONFIRM_WRITES — every write asks (after Phase 7)

Asked for by the operator of the Hermes deployment: Hermes ignores `readOnlyHint` on untrusted
servers (its own prompt says so), so the read / write split cannot come from Hermes. Hermes does
support MCP form elicitation and shows it as a clarify prompt, so the server can do the asking —
but only `redeploy_project` of the four action tools was gated.

- `ARCANE_MCP_CONFIRM_WRITES` = `1` / `true` / `yes` / `on`, or off (unset, empty, `0` / `false` /
  `no` / `off`). Anything else, or on with `ARCANE_MCP_CONFIRM` other than `elicit`, is a
  `ConfigurationError` at startup (`server.build_server`) and again per call.
- On: every tool of class `write` / `destructive` that is not gated (31 rows today, minus the token
  tools) asks before it runs, through the same elicitation and `confirmation_message` as a gated
  operation. The request line is the tool call with its arguments (`summarize` + `redact_inline`;
  `env_id` left out), the target is the first of `container`, `project`, `image`, `name` ... .
- Yes: the tool runs as usual; audit `operation_proposed` / `operation_approved` /
  `operation_result`, all `mode: "elicit"`, one `op` id. No / cancel: the declined dict, nothing sent.
  A client that cannot be asked or answers unusably: an MCP error, nothing sent, no token.
- Decisions: asked **before** the tool runs, so `pull_project_images` does not even resolve the
  project name before the answer (the question shows the name as given, not the UUID); the
  warning line is the generic one of the class; gated tools are not wrapped (one question, not two);
  the switch is read per call like `ARCANE_MCP_CONFIRM`, the startup line says
  `confirmation mode: elicit (every write asks)`.
- Not breaking: off by default, nothing changes without the variable.
- Not verified: Hermes' clarify prompt with this form (`{"value": "yes" | "no"}` enum), and whether
  Hermes' `approvals.approvers` limits who may answer a clarify prompt.

## A project UUID is checked against the project list (after Phase 7)

Reported from the Hermes deployment: `redeploy_project(<uuid>)` failed because its route guard
refuses `GET /projects/{id}` — on purpose, since that answer carries the project's
`composeContent` and `envContent`. `resolve_project(..., verify=True)` used exactly that route to
check a UUID before proposing. It now looks the ID up in the paged project list
(`GET /projects?archived=all`, up to `_MAX_PAGES` × `_LOOKUP_LIMIT` rows), which the name lookups
already use; not found still falls through to the name lookups (a project *named* like a UUID).
When the list is longer than what is read and the ID is not among the rows, the check refuses
with a hint to pass the name — it cannot tell. Affects the gated project tools that verify a UUID
(`redeploy_project`, `remove_project`, `update_project`, `project_down`, `restart_project`,
`update_project_services`). A by-name call is unchanged. Tests: `tests/test_resolve.py`
(`test_verify_never_reads_the_project_record`, `test_verify_refuses_an_id_beyond_the_rows_it_can_read`).

## Live tests against Arcane v3.4.2 (first contact with a real server)

`tests/live/`, 21 tests on the local host and the same 21 through a remote agent (`arcane agent:v3.4.2`
on its own Docker engine). The v3.4.2 spec removes no operation of v3.1.1 (454 -> 525); eight shared
operations gained optional query parameters. Request bodies were not compared.

Found and fixed:

- `prune_system` passed on Arcane's immediate answer, `success: true` with every `...SpaceReclaimed` at 0,
  before anything was removed. It now returns `{started, activityId, note}`.
- The hint for every HTTP 403 blamed the API key. Arcane also answers 403 for a projects directory it
  cannot write and for `compose.yaml` / `.env` through the workspace route.
- `get_project` promised services, compose and `.env`; v3.4.2 returns status, path, tags and counts. The
  files and services are in `get_project_compose`. Both descriptions corrected.

Observed on v3.4.2 (what Arcane checks itself when a project is saved / deployed):

- Refused at save: invalid YAML, `${VAR:?err}` without a value. So a project with an unset required
  variable cannot be created at all.
- Saved, then fails at deploy with a clear text: unknown compose key, missing external network, port in use.
- Deployed without a word: unset plain `${VAR}`, two projects with the same Traefik `Host()` rule,
  privileged with the Docker socket.
- `POST /projects/{id}?action=restart&services=a` restarts only that service.
- A service that exits by itself makes `deploy?action=up` fail ("container ... exited (0)").
- `ARCANE_ADMIN_STATIC_API_KEY` must start with `arc_`; otherwise only a log warning and 401s.

Not covered live: `trigger_upgrade` (only declined), vulnerability data from a real scan, the HTTP
transport, Hermes as the client, and every tool the suite does not name.

On Windows five tests fail before and after this step (`test_audit.py` x4, `test_hermes_scenario.py` x1):
they assume POSIX file modes, `HOME`, symlinks and line endings.

## Breaking changes for CHANGELOG (running list — Phase 8 writes the entry)

From Phase 2:

* Values with `.` / `..` parts, leading/trailing whitespace, control characters
  or more than 1024 characters are refused as IDs/names (`Invalid path
  segment`) instead of being sent.
* A tool called without `ARCANE_BASE_URL` / `ARCANE_API_KEY` returns
  `{"error": ...}` instead of raising.

From Phase 3 core:

* Every project tool takes `project` (name or UUID) instead of `project_id`:
  `get_project`, `update_project`, `remove_project`, `redeploy_project`,
  `project_down`, `restart_project`, `build_project`, `archive_project`,
  `unarchive_project`, `pull_project_images`, `get_project_compose`,
  `get_project_file`, `update_project_services`, `get_project_runtime`.
* `list_projects` returns `{total, returned, start, limit, has_more, items}`
  instead of Arcane's `{data, pagination}` envelope; items are compact by
  default (`detail=True` for full records); at most `limit` items (default 50)
  instead of every page.
* `get_updater_history` returns the same list shape with compact records
  (default 50) plus `note`, instead of Arcane's raw response.
* `get_updater_status` has two extra top-level keys, `schedule` and
  `schedule_note`, and sends two more GET requests.
* Any tool result larger than `ARCANE_MCP_MAX_RESPONSE_CHARS` (default 20000)
  is shortened and marked `truncated` (set the variable to `0` for the old
  behaviour). A shortened top-level list becomes `{"items": [...], ...}`.
* Proposals of project tools use the resolved project UUID as `target` and may
  carry `project_name`.
* New environment variables: `ARCANE_MCP_MAX_RESPONSE_CHARS`,
  `ARCANE_MCP_UPDATE_TIMEOUT`, `ARCANE_MCP_UPDATE_POLL_INTERVAL`.
* New tools: `find_project`, `projects_with_updates`, `update_project_images`.

From Phase 3 integration (list tools of every module):

* **Result shape.** `list_containers`, `list_images`, `list_volumes`,
  `list_networks`, `list_ports`, `list_events`, `get_environment_events`,
  `list_activities`, `list_volume_backups`, `list_registries`,
  `list_webhooks`, `list_environments`, `list_all_vulnerabilities` and
  `list_ignored_vulnerabilities` return
  `{total, returned, start, limit, has_more, [next_start], items}` with
  compact items and at most `limit` items (default 50), instead of Arcane's
  `{data, pagination}` envelope with every page of full records merged.
  `detail=True` returns full records. `counts` (containers, networks,
  volumes) and `warnings` (volume backups) are still passed through;
  `list_images` no longer returns `maxImageUploadSize`.
* **Short IDs.** Compact container, image and network items carry the
  12-character Docker ID (no `sha256:` prefix); vulnerability and ignore items
  keep the full `imageId`.
* **Renamed parameter `container_id` → `container`** (name or ID) on
  `inspect_container`, `start_container`, `stop_container`,
  `restart_container`, `remove_container`, `kill_container`,
  `pause_container`, `unpause_container`, `redeploy_container`,
  `commit_container`, `update_container`, `set_container_auto_update`,
  `exec_in_container`, `get_container_logs`, `get_container_stats`,
  `connect_container_to_network`, `disconnect_container_from_network`. The
  three stub tools echo it under the key `container`.
* **Removed parameter:** `list_containers(all=...)` (not in the v3.1.1 spec;
  stopped containers are always listed — narrow with `status`).
* **`get_image_vulnerabilities`** returns a paged, compact list of findings
  (list shape above, plus `scan`) instead of the whole scan report; new
  arguments `severity`, `search`, `sort`, `order`, `limit`, `start`, `detail`.
* **`get_volume_sizes`** returns the list shape with `{name, size, refCount}`
  items instead of Arcane's envelope; new arguments `limit`, `start`, `detail`.
* **`get_activity`** returns `{activity, messages_returned, [note], messages}`
  with the newest `tail` (default 50) messages as text lines instead of the
  raw `{success, data: {activity, messages}}` with up to 500 messages;
  `detail=True` gives the raw answer.
* **Default order changes.** `list_events` / `get_environment_events` are
  newest first (they send `sort=timestamp&order=desc`);
  `list_all_vulnerabilities` and `get_image_vulnerabilities` are worst first
  (`sort=severity&order=desc`). Naming a `sort` restores Arcane's behaviour.
* **Extra requests.** `update_container` sends one inspect `GET` first (name →
  ID); `get_image_vulnerabilities`, `get_vulnerability_summary` and
  `ignore_vulnerability` send one `GET /images/{ref}` unless given a complete
  `sha256:` ID; `get_image_vulnerabilities` also reads the scan summary. An
  unknown container / image now fails at that lookup.
* **`list_registries`** never returns `token`, `awsSecretAccessKey`,
  `ecrToken` or `password`, also with `detail=True`; **`list_webhooks`** drops
  `token` / `tokenHash` / `secret` if a server sends them, and no longer sends
  `start` / `limit` to Arcane.
* **`get_updater_history`**: compact `error` is cut at 200 characters (was
  300) and the image-version maps at 3 entries; the `note` text changed.
* **Truncation hint wording** changed ("N of M items shown, K omitted. …").
* **New arguments** (all optional): the filters of each list tool (see the
  tool schemas), `list_containers(project=...)`, `since` on the two event
  tools, `get_activity(tail=, detail=)`.
* **Tool descriptions** of the list tools and of the project / container tools
  were rewritten (shorter); clients that match on description text are affected.
* `client.paginate_all` is removed (internal).

Added by the Phase 3 review fixes:

* `remove_project` no longer deletes the project directory unless
  `remove_files=True` is passed (it always sends `{"removeFiles", "removeVolumes"}`;
  Arcane's default without a body is `removeFiles: true`). New parameters
  `remove_files`, `remove_volumes`; the proposal carries both.
* Stream tools (`redeploy_project`, `pull_project_images`, `build_project`,
  `pull_image`, `build_image`, `update_project_images`): a response without
  `{"done": true}` or an error line is `success: false, incomplete: true`
  (was `success: true`).
* Untracked compose projects in project lists have no `id` any more; the
  pseudo-ID is `discoveredRef`, with a `note`. A `compose:<name>` reference is
  refused by every project tool.
* `update_project_images` result: new `verified`; `update_pending` is
  `"unknown"` instead of `null` when it could not be read; `remaining_updates`;
  a project that stays `partially running` as before now succeeds.
  `ARCANE_MCP_UPDATE_TIMEOUT` is capped at 3600 s, `ARCANE_MCP_UPDATE_POLL_INTERVAL`
  clamped to 1..60 s.
* Oversized non-list results are trimmed structurally (`"...": "N more keys omitted"`,
  `"... [N more items omitted]"`) instead of collapsing into a `preview` string.
* HTTP error results: `error` no longer ends with httpx's
  "For more information check: https://developer.mozilla.org/..." line.
* `read_audit_log`: when the entries exceed the response budget the newest are kept.
* `resolve_project` (Python API): UUIDs are returned lower-cased; `suggest_projects`
  is replaced by `rank_suggestions`; new `fresh` / `verify` arguments; `matched`
  may be `"list-scan"`.
* The gated project tools `remove_project`, `update_project`, `project_down`,
  `restart_project` verify a UUID (one extra `GET`) and return
  `{error, candidates, hint}` for an unknown one instead of a token.
* `update_project_services`: new optional `services` argument; description rewritten.

From Phase 4 core:

* **Failed calls are MCP errors.** A tool call that fails returns
  `isError: true` with one short text (`"<tool> failed: ... Hint: ..."`)
  instead of a result `{"error", "status_code", "detail"}`. This includes HTTP
  errors, transport errors, a missing configuration, refused IDs, unresolved
  projects (the candidates are in the text), the "not supported" stub tools,
  and a single action stream (`pull_image`, `build_image`, `build_project`,
  `pull_project_images`, `redeploy_project`) that reports an error or is cut
  off (was a result with `success: false`). `update_project_images` still
  returns its summary with `success: false` when a step failed.
* **`ARCANE_MCP_CONFIRM`** (new; `elicit` | `token` | `none`, default
  `elicit`): gated tools now ask the user through MCP elicitation and run in
  the same call; clients without elicitation get the token flow. An unknown
  value stops the server from starting.
* **`operation_hash` is gone**: not in proposals, not an argument of
  `confirm_operation(token)`.
* **Proposal shape**: `{"status": "confirmation_required", "confirmation_token",
  "expires_in_seconds", "action", "target", "classification", "warning",
  "next_step", ...extra}`; `classification` is `write` or `destructive` (was
  `reversible_write` / `destructive_write`). A declined elicitation returns
  `{"status": "declined" | "cancelled", "executed": false, ...}`.
* **Removed tool: `classify_tool`.** `confirm_operation` and
  `get_operation_status` are not registered with `ARCANE_MCP_CONFIRM=none`.
  `get_operation_status` returns `{valid, expires_in_seconds, action, target,
  classification, request}`.
* **Every tool has a title and explicit annotations** (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint=false`); clients that
  act on annotations (approval prompts, replays) behave differently.
* **Audit log format**: events `operation_proposed`, `operation_approved`,
  `operation_declined`, `operation_result` with `op`, `action`, `target`,
  `env_id`, `classification`, `mode`, `success`, `duration_ms`, short `result`
  / `error`; no full responses, no tokens, secrets redacted. Ungated writes
  are logged too (`mode: "direct"`). The file is rotated at 5 MB (3 files),
  created with mode 0600, and falls back to the temp dir, then stderr, when
  the configured location is not writable; `ARCANE_MCP_AUDIT_LOG=stderr` / `-`.
* **`read_audit_log`** returns `{"log", "returned", "items"}` (at most 1000
  entries, read from the end of the file).
* **`trigger_webhook`** (stub) no longer echoes the hook token.
* Descriptions of the gated tools no longer mention confirmation tokens.
* Python API: `handle_api_errors` raises `ToolFailure`; `try_api_request`
  returns `(None, ToolFailure)`; `resolve_project` raises `ToolFailure`;
  `safety.ToolClass` values are `read` / `write` / `destructive`;
  `compute_operation_hash`, `compute_resource_hash` and `CLASSIFICATION_LABELS` are removed, `AuditLog`
  moved to `arcane_mcp.audit`; tools are registered with
  `safety.tool(mcp)`.

From Phase 4 integration:

* **Newly asking for confirmation:** `redeploy_project`,
  `update_project_services`, `redeploy_container`, `update_container`.
* **Secrets are masked in every tool result** (`[redacted]`): values under
  secret-looking keys, `NAME=value` strings, secret-looking lines of compose /
  `.env` / file content, URL passwords — also with `detail=True`.
* **New result shape `{secrets_redacted, note?, data}`** (the record directly
  under `data`, without Arcane's `{success, data}` envelope) and a new
  `reveal_secrets` argument on `inspect_container`, `inspect_image`,
  `get_project`, `get_project_compose`, `get_project_file`,
  `get_project_runtime`, `read_volume_file`; `get_environment` returns the
  same shape without the option. With `reveal_secrets=true` the result is
  `{classification, warning, data}` and the call is audited.
* **`deploy_project` / `update_project`** refuse invalid YAML, a compose file
  without services and content that contains `[redacted]`; their proposals
  carry a computed `risk_level`, `risks`, `changes`, `diff`, `rename` and a
  new `plan` shape. `update_project` without arguments is an error.
  `deploy_project` is annotated `destructiveHint: false`.
* **`redeploy_project`, `pull_project_images`, `build_project`** return a
  short summary (`success`, `action`, `project`, `activityId`, `log_lines`,
  `log_tail`, `warnings`) instead of the parsed stream (`logs`, `done`).
  `redeploy_container` returns `{success, replaced, container}` instead of
  `ContainerDetails`.
* **`prune_system`**: `images` / `volumes` / `build_cache` are mode strings
  (`dangling|all|none`, `anonymous|all|none`, `unused|all|none`), no longer
  booleans; the default no longer prunes all unused images; the request body
  is the spec's mode objects.
* **`prune_images`** has `mode` (`dangling` default | `all`) and always sends
  it — 1.x sent no body, which Arcane reads as "all unused images".
* **Dry runs are real previews** with a new shape (`dry_run`, `count`,
  `reclaimable_bytes`, `reclaimable`, `items`, `items_omitted`, `notes`,
  `next_step`; `prune_system`: `would_remove` per kind):
  `prune_images`, `prune_volumes`, `prune_networks`, `prune_system`,
  `clear_activity_history` (`would_delete`). The executed `prune_images` /
  `prune_volumes` / `prune_networks` return `{success, deleted_count,
  space_reclaimed, deleted, ...}` instead of Arcane's envelope.
* **`remove_image`** sends `force` as a query parameter (the JSON body was
  ignored by Arcane, so `force=True` never worked).
* **Gated tools send GETs before proposing** (not in `none` mode):
  `remove_image`, `remove_volume`, `remove_network`, `remove_container`,
  `kill_container`, `restore_volume_backup`, `delete_webhook`,
  `delete_registry`, the three bulk container actions, the prunes; an unknown
  image / volume / network / container / registry is an error at that point.
  Their proposals carry extra keys (`image`, `volume`, `network`, `container`,
  `backup`, `webhook`, `registry`, `would_remove`, `count`).
* **`run_updater`** sends `automatic=true` by default (containers excluded
  from updates are left alone; `include_excluded=True` for the old behaviour)
  and has `dry_run`.
* **Registries**: `get_registry`, `create_registry`, `update_registry` return
  the record without credential fields; `update_registry` without fields is an
  error. **Webhooks**: `list_webhooks(detail=True)` no longer returns
  `tokenPrefix`; `create_webhook` returns a flat record with `token` and `note`.
* **Audit log**: one more event, `secrets_revealed` (a read with `reveal_secrets=true`).
* New runtime dependency `pyyaml`.
* Python API: `resolve.resolve_container_id` is removed; `safety.sensitive_result`
  marks its result unmasked; new `safety.secret_bearing_result`, `masked_result`,
  `unmasked`, `preview_wanted`, `refuse_masked_content`, `classification_document`;
  new modules `arcane_mcp.previews` and `arcane_mcp.compose`;
  `projects._parse_compose_plan` is gone.

From the Phase 4 review fixes:

* **`update_environment` and `update_registry` ask for confirmation** (elicit /
  token mode); `update_environment` without a field is an error. Their executed
  result is Arcane's answer through the general mask.
* **`elicit` mode: a failed elicitation is an MCP error** ("The user could not
  be asked ... Nothing was changed"), no longer a `confirmation_token`. The
  token fallback remains for clients without the elicitation capability.
* **The mask is wider**: names with `pass` / `pwd` / `auth` / `cookie` / `dsn`;
  URL logins without user or colon; multi-line values and PEM private keys;
  `NAME=value`, `--flag value`, `"name": "value"` inside messages and log
  lines; JSON strings; numbers; everything below `secrets` / `credentials` /
  `auth`; any multi-line string is treated like a file. MCP error texts are
  redacted too.
* **Compose proposals**: new and changed `risks` texts (variables, quoted
  booleans, `use_api_socket`, secrets / configs files, build settings, more
  host paths); a port from a variable reads `8080->80 (from a variable;
  default shown)`; the `diff` no longer contains lines that differ only in a
  secret value — `secret_values_changed: true` and "changes secret values (not
  shown)" instead; unquoted `yes` / `on` / `22:22` are read as compose reads
  them.
* **`deploy_project` / `update_project`** refuse a `project_name` that is not 1
  to 100 printable characters; **`kill_container`** refuses a `signal` that is
  not a signal name or number.
* **`prune_system`** previews: `count_is_minimum` / `N+` on images, volumes and
  networks when stopped containers are selected; new
  `also_removed_with_their_containers` / `also_removed_omitted` under
  `would_remove.volumes`; the warning carries the cascade sentence.
* **Confirmation text layout**: `risk_level`, `risks`, `changes`,
  `would_remove`, `reclaimable`, `count` follow the request line; every part is
  one line; only the trailing previews are cut.
* **Invalid arguments**: the error text is `"<tool> failed: invalid arguments:
  <where>: <what>. Hint: ..."` instead of pydantic's text.
* **Audit log**: `outcome: "unknown"` on the `operation_result` of a cancelled
  call (`success: false`); `operation_declined` reasons `elicitation failed:
  ...` and `the call ended before the user answered`.
* Python API: new `audit.redact_inline`, `safety.ElicitationFailed`,
  `safety.CANCELLED`, `compose.one_line`, `budget.argument_errors`;
  `audit.redact_text` also applies the inline patterns; `compose.unified_diff`
  returns `secret_values_changed`.

From Phase 5:

* **`agent_token` is removed** from every tool (120 signatures) and from the
  Python helpers (`api_request`, `fetch_list`, `fetch_events`,
  `resolve_project`, `lookup_project`, `resolve_image_id`, `previews.scan`,
  `propose_operation`, `Operation`). A call that passes it is refused as an
  invalid argument. Nothing replaces it: Arcane authenticates to remote agents
  itself; `X-Arcane-Agent-Token` is never sent.
* **`create_environment(name, enabled=True)`** — `api_url` and `agent_token`
  are gone (Arcane v3.1.1 accepts neither); the environment is created
  `pending` and is connected from the Arcane UI.
* **`update_environment(env_id, name=None, enabled=None)`** — `api_url` and
  `agent_token` are gone, `enabled` is new; the tool no longer asks for
  confirmation; `enabled` for environment `0` is an error.
* **New environment variable `ARCANE_MCP_DEFAULT_ENV`**: the default `env_id`
  of every tool (default `"0"`). An invalid value stops the server at start.
* **Tool descriptions** of `create_webhook`, `create_container`,
  `upload_image`, `exec_in_container`, `get_container_logs`,
  `get_container_stats`, `redeploy_project`, `update_project_services`,
  `run_updater`, `restore_volume_backup`, `prune_volumes`, `prune_networks`,
  `create_volume`, `create_volume_backup`, `check_image_update`,
  `ignore_vulnerability`, `remove_container` changed; many parameters gained a
  description; `reveal_secrets`' description is shorter.
* **Error texts and audit entries**: a credential the call itself sent
  (registry password) is replaced by `[redacted]` wherever Arcane's answer
  quotes it.
* Python API: new `client.DEFAULT_ENV_ID`, `client.LOCAL_ENV_ID`,
  `client.DEFAULT_ENV_VAR`, `client.read_default_env_id`,
  `client.DefaultEnvironmentError`, `audit.remember_sent_secrets`,
  `audit.sent_secrets_scope`; `client._build_headers` is gone.

From Phase 6 part A:

* **Removed tools** (they could only answer "not supported"):
  `exec_in_container`, `get_container_stats`, `trigger_webhook`,
  `create_volume_directory`, `upload_to_volume`, `delete_volume_file`.
  123 tools remain (121 with `ARCANE_MCP_CONFIRM=none`).
* **`get_container_logs`** works: `(container, tail=50, search=None, env_id)`
  returns `{container, lines_total, [search, lines_matched], returned, lines}`.
  It was a stub that always failed; its default `tail` was 100.
* **`stop_container` / `restart_container`**: the `timeout` argument is removed
  (it was never sent). Passing it is an argument error.
* **`create_container`**: `env` is a list of `NAME=value` strings or a map (was
  a string), `labels` a map or `"a=1,b=2"` (was a raw string); `command` is
  split like a shell does. The body carries `command` / `environment` instead
  of `cmd` / `env`. Malformed entries are refused before the request.
* **`commit_container`**: `repo` is renamed `repository` and is required.
* **`create_volume`**: a label pair without a name (`"=x"`) is refused.
* **New environment variable `ARCANE_MCP_MAX_LOG_BYTES`** (default 50000000;
  `0` disables): the most bytes `get_container_logs` downloads.
* **Error texts and audit entries**: the value of a secret-named `NAME=value`
  entry the call sent is replaced by `[redacted]` wherever Arcane quotes it.
* Python API: new `arcane_mcp.logs`, `client.api_download`,
  `listing.labels_to_dict`, `listing.split_command`.

From Phase 6 part B:

* **Removed tools** (they could only fail): `upload_image`, `get_image_export`,
  `download_volume_backup`. 121 tools remain (119 with `ARCANE_MCP_CONFIRM=none`).
* **New tool `project_up`** (`project`, `env_id`): compose up; asks for
  confirmation; returns the short action summary.
* **`search_images(term)`** — `query` is renamed `term`; the result is
  `{term, count, items}` with compact Docker Hub results instead of Arcane's envelope.
* **`pull_image(image)`** — `repository` and `tag` are replaced by one image
  reference; the result is a short summary (`success`, `action`, `image`,
  `activityId`, `log_lines`, `log_tail`) instead of the parsed stream (`logs`, `done`).
* **`build_image(context_dir, tags, dockerfile_content=None)`** — `context_dir`
  and `tags` (a list) are required, `tag` is gone, `dockerfile_content` is
  optional; the result is the same short summary with `tags`.
* **`tag_image`**: a `target` that is a digest reference or contains whitespace
  is refused; `repo:tag` is sent as `{repository, tag}`.
* **`create_network`**: the body is `{name, options: {driver}}` (it was rejected before).
* **`create_volume_backup`** returns `{started, backup, activityId, note}`
  instead of `{success, logs}`.
* **`update_project`**: new optional `env_content`; the error text for a call
  without fields names it; proposals may carry `env` and `env_diff`, and
  `changes` may have a `.env: ...` part. The warning text changed.
* **`run_updater`**: new optional `scope` and `targets`; the executed run
  returns a short report (`success`, counters, `activityId`, `duration`,
  `updated_items`, `failed_items`, `not_updated`) instead of Arcane's
  `{success, data: UpdaterResult}`; `success` is false when an item failed.
* **Registry tools** (`list_registries`, `get_registry`, `create_registry`,
  `update_registry`, `delete_registry`, `test_registry`): the `env_id` argument
  is removed (it was never used); passing it is an argument error.
* **`get_project_file`**: new required `path` (the file inside the project
  directory); without it the call could only fail.
* **Descriptions** of `deploy_project`, `update_project`, `get_project_file`,
  `list_registries`, `list_volume_backups`, `run_updater` and of the rewritten
  image / network tools changed; the warning of `project_down` names `project_up`.
* Python API: new `workflows.stream_summary`, `workflows.PROJECT_UP`,
  `workflows.run_project_up`, `compose.env_variables`, `compose.env_diff`,
  `compose.env_changes_text`; `updater.RUN_UPDATER` executor.

From Phase 7 (tool sets):

* **Default tool set.** Without configuration the server registers the 26
  `core` tools instead of all 121; the other 95 are not listed and a call to
  one fails with `Unknown tool`. `ARCANE_MCP_TOOLSET=full` restores the old
  behaviour. A deployment that filters on its own names (Hermes: 30 tools, 11
  of them in `core`) must set `ARCANE_MCP_TOOLSET=none` plus
  `ARCANE_MCP_TOOLS_INCLUDE=<its names>` or `ARCANE_MCP_TOOLSET=full`.
* New environment variables: `ARCANE_MCP_TOOLSET` (`core` | `readonly` |
  `full` | `none`), `ARCANE_MCP_TOOLS_INCLUDE`, `ARCANE_MCP_TOOLS_EXCLUDE`,
  `ARCANE_MCP_READ_ONLY`. An unknown value or name stops the server at startup.
* `ARCANE_MCP_CONFIRM=token` with a tool selection that has gated tools but no
  `confirm_operation` stops the server at startup.
* In `elicit` mode on a server that does not serve `confirm_operation`, a
  gated tool called by a client without elicitation fails (MCP error) instead
  of returning a confirmation token.
* The server's name in `initialize` is `arcane-mcp` (was `opencode-arcane-mcp`).
* Startup log line: `arcane-mcp: toolset=...: N of 121 tools; confirmation
  mode: ...` replaces `Registered 14 tool modules; confirmation mode: ...`.
* `docs/tool-classification.md` has two more columns (`group`, `core`).
* Python API: `arcane_mcp.server.build_server()`, `SERVER_NAME`,
  `TOOL_MODULES`; `server.CONFIRM_MODE` is gone; new module
  `arcane_mcp.toolsets`; `safety.ToolSpec` has `core` and `group`;
  `safety.serve_only`, `served_tools`, `registered_tools`, `TOKEN_TOOLS`.

From HERMES item 7 (HTTP transport):

* The entrypoint (`arcane-mcp`, `python -m arcane_mcp.server`) runs stdio
  unless `ARCANE_MCP_TRANSPORT=http`; FastMCP's `FASTMCP_TRANSPORT` no longer
  switches it. Serving the server over HTTP in any way
  (`fastmcp run ... --transport http` included) requires
  `ARCANE_MCP_HTTP_TOKEN` / `_TOKEN_FILE` and answers only to allowed `Host`
  values.
* `ARCANE_API_KEY` together with `ARCANE_API_KEY_FILE`, or an unreadable /
  empty key file, stops the server at start.
* An unknown `ARCANE_MCP_TRANSPORT` value stops the server at start.
* New environment variables: `ARCANE_MCP_TRANSPORT`, `ARCANE_MCP_HTTP_HOST`,
  `ARCANE_MCP_HTTP_PORT`, `ARCANE_MCP_HTTP_TOKEN`, `ARCANE_MCP_HTTP_TOKEN_FILE`,
  `ARCANE_MCP_HTTP_ALLOWED_HOSTS`, `ARCANE_API_KEY_FILE`.
* The startup line on stderr ends in `; transport: ...`.

From the live tests:

* **`prune_system(dry_run=false)`** returns `{started, activityId, note}` instead of Arcane's
  `{success, data}` envelope: the prune has only started when the call returns.

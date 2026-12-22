# AGENTS.md — Arcane MCP Server

MCP server that exposes the [Arcane API](https://getarcane.app/api-reference) to AI agents.
Built with **FastMCP (Python)** and managed with **UV**.

**Status:** Active development. 121 tools across 14 categories (119 with `ARCANE_MCP_CONFIRM=none`) covering all major Arcane API endpoints; a server registers the 26 `core` tools unless `ARCANE_MCP_TOOLSET` says otherwise.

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
ARCANE_MCP_TRANSPORT=http ARCANE_MCP_HTTP_TOKEN=$(openssl rand -hex 32) uv run arcane-mcp   # Streamable HTTP on 127.0.0.1:8000/mcp
uv build                                            # Build wheel
uv publish                                          # Push to PyPI
```

**Note:** ruff and mypy are configured in `pyproject.toml`; the suite runs with `uv run pytest`.
Tests never touch the network: `pytest-httpx` fails any request that has no registered response
(except the opt-in `tests/live/`).

---

## Releasing — two repos must agree

The code lives in **GitHub** (`MikeCase/arcane-mcp`); the landing page lives in **Forgejo**
(`fj.splaq.us/splaq/arcane-mcp-site`) and is served at <https://arcanemcp.splaq.us>. Nothing links
them, so a release means touching both or the page quietly lies about the version.

1. **Code repo** — bump `pyproject.toml` `version`, add a `CHANGELOG.md` entry, commit, push to
   `origin` (GitHub).
2. **Count the tools** (only when tools were added or removed):
   ```bash
   grep -rh '@tool(mcp)' src/arcane_mcp/tools/*.py | wc -l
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
and `@tool(mcp)` hands that to the agent as an MCP error (`isError: true`) with a hint.

**Tool modules never call `require_client()` or touch `httpx` themselves.** `api_request()` is the
only caller; a tool module imports the path builders, `api_request` / `try_api_request` and
`ToolFailure`, nothing else from `client.py` (lists: `listing.fetch_list`; registration and gating:
`safety.tool` / `safety.propose_operation`). `tests/test_tool_module_hygiene.py` enforces this.

### Tool pattern

```python
from fastmcp import FastMCP
from ..client import DEFAULT_ENV_ID, agent_path, api_request
from ..safety import tool

def register(mcp: FastMCP) -> None:
    @tool(mcp)   # the only decorator; `my_tool` needs a row in safety.TOOLS
    async def my_tool(thing_id: ThingId, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Tool docstring becomes MCP tool description."""
        return await api_request("GET", agent_path(env_id, "some", "resource", thing_id))
```

- `api_request()` is the only place a tool talks to httpx. It sends the request, calls
  `raise_for_status()` and returns `resp.json()` (`stream=True`: the parsed NDJSON action log;
  `raw=True`: the `httpx.Response`, no status check).
- `@tool(mcp)` (`safety.tool`) is the only way to register a tool. It looks the function's name up
  in **`safety.TOOLS`** — the one classification table: class `read` / `write` / `destructive`,
  `idempotent`, `gated`, `core`, group, title — and derives the title and all four MCP hints from the row
  (`readOnlyHint` is true only for `read`; `openWorldHint` is always false). No row, no tool.
  It also applies `client.handle_api_errors`, the secret mask (next point) and, for non-read
  tools, the audit wrapper. Never use `@mcp.tool()` or `handle_api_errors` in a tool module.
  `docs/tool-classification.md` is the table as a document (generated; a test keeps it in step).
- **No secret reaches the model by default.** `@tool(mcp)` passes *every* result — results,
  proposals, lists with `detail=True` — through `audit.mask_secrets`: a string or number under a
  secret-looking key (`token`, `password`, `secret`, `key`, `authorization`, `credential`, `cookie`
  anywhere in the name; `pass` / `pwd` / `auth` / `dsn` as a part of it: `DB_PASS`, `MYSQL_PWD`,
  `REDIS_AUTH`), everything below a key that names credentials (`secrets`, `credentials`, `auth`),
  a `NAME=value` string with such a name, `NAME=value` / `--password value` / `"name": "value"`
  inside a log line or message, secret-looking lines of any multi-line text (with the lines a
  value continues on: block scalars, PEM keys), and the login part of URLs (`user:pw@`, `:pw@`,
  `token@`) become `[redacted]`. So a new tool that just returns Arcane's answer leaks nothing.
  **An MCP error text is not a result**: `ToolFailure` redacts its own text
  (`audit.redact_inline`), and whatever is quoted from Arcane (error detail, stream log lines) is
  redacted *before* it is cut. Never log `resp.text` or an exception message unredacted.
  Consequences:
  - A read tool whose data carries env vars or compose files takes
    `reveal_secrets: RevealSecrets = False` and returns
    `secret_bearing_result(body, reveal=reveal_secrets, action="<tool>", target=..., env_id=...)`:
    `{secrets_redacted, note?, data}` by default, the real values plus a `secrets_revealed` audit
    entry on request (`inspect_container`, `inspect_image`, `get_project`, `get_project_compose`,
    `get_project_file`, `get_project_runtime`, `read_volume_file`).
  - A result that must carry a credential says so: `safety.unmasked({...})` (the token of a new
    webhook; registry records, which `registries.py` filters field by field). The list of such
    tools is `RETURNS_A_CREDENTIAL` in `tests/test_no_secret_leaks.py`.
  - Do not name a result key `key`, `keys`, `token` ... unless it holds one (it would be masked);
    `confirmation_token` is the one exception.
  - `deploy_project` / `update_project` call `refuse_masked_content(compose_content, ...)`: a file
    that still contains `[redacted]` is a masked copy, one with a `[N chars truncated]` marker was cut by
    the response budget (`budget.is_cut`); neither is saved.
- **A failed call is an MCP error**, not a result: any exception becomes a `ToolFailure`
  (`fastmcp.exceptions.ToolError` → `isError: true`) whose short text is
  `"<tool> failed: <METHOD> <path> failed: HTTP <status>: <Arcane's text>. Hint: <one line>"`
  (at most 1500 characters, also bounded by the response budget). Do not write `try/except` in
  tools and never return `{"error": ...}`; to refuse a call raise
  `ToolFailure("what is wrong", hint="what to do")` (a plain `ValueError` works too).
  Exception, decided once: a multi-step executor that ran to its end and partly failed
  (`update_project_images`) *returns* its summary with `success: false`.
- **Nothing is retried.** `api_request` sends each request once; a timeout on a change tells the
  model to check the state first.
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
  A new tool is covered automatically; a deliberate mismatch must be listed in `KNOWN_DRIFT`
  (empty: an entry needs a written reason). It also reports a request without the body the
  operation requires (`body-required`) and a GET whose answer is a file, not JSON
  (`response-not-json`; `get_container_logs`, which streams it, is the one entry of `FILE_DOWNLOADS`).
  `tests/test_default_env.py` drives every tool that takes `env_id` and requires it in a request path.
- `tests/test_path_traversal.py` — feeds traversal payloads into every string argument of every
  tool: a path argument must be refused (no request, no token), any other argument must not change
  the route.
- `tests/test_tool_module_hygiene.py` — static check that tool modules contain no `httpx`,
  `require_client`, `raise_for_status`, `try` blocks, hand-built paths, direct token-store /
  audit-log / `execute_operation` use, and no registration other than a lone `@tool(mcp)`.
- `tests/test_classification.py` — `safety.TOOLS` against the registry and against what each tool
  really sends (read = GET/HEAD only, DELETE = destructive, gated = proposes); the 26 / 4 split of
  the Hermes tools; `docs/tool-classification.md` equals the table. `tests/test_confirmation.py`,
  `tests/test_errors.py`, `tests/test_audit.py`, `tests/test_safety.py` — modes, MCP errors, audit
  log, tokens.
- `tests/test_gated_modes.py` — **every** gated row of the table in `none` / `token` / `elicit`
  (accept, decline, cancel): what is sent when, and the audit events of each path.
- `tests/test_no_secret_leaks.py` — **every** tool against an Arcane whose answers are full of
  planted credentials, and with planted credential arguments: none may show up in a result, a
  proposal, an elicitation text or the audit file. A tool that hands a credential out on purpose
  must be listed in `RETURNS_A_CREDENTIAL`. Also every tool against an Arcane that *fails* with
  credentials in its error detail and in a failing build stream: none may be in the MCP error
  text, the audit file or a log record.
- `tests/test_http_transport.py` — the ASGI application of the real server in-process: 401 without
  or with a wrong token on every path, 421 for a `Host` off the allowlist, 403 for a foreign
  `Origin`, `tools/list` with the token, every startup refusal, the token in no log line; once over
  a real loopback socket with a FastMCP client (elicitation and progress). `tests/test_secretfile.py`
  — `NAME` / `NAME_FILE` rules and `ARCANE_API_KEY_FILE`.
- `tests/test_toolsets.py` — golden name lists of `core` / `readonly` / `full`, include / exclude /
  read-only combinations, every fail-closed case, "not listed and not callable" through the
  in-memory client, and the Hermes list of 30 served as the only tools (26 read / 4 action).
- `tests/test_hermes_scenario.py` — the `ARCANE_MCP_CONFIRM=none` deployment: the four action
  tools run in one call with short, audited results; the audit log lands in the temp dir when the
  home directory is not writable; failures are `isError` with a short text; the annotation values
  of the 30 tools.
- `tests/test_compose.py` (the compose plan and diff), `tests/test_previews.py` (the preview
  vocabulary), `tests/test_mask_secrets.py`, and per module `tests/test_tools/test_*_safety.py`.
- `tests/test_default_env.py` — `ARCANE_MCP_DEFAULT_ENV`: the reader, every tool's schema default and
  requests with a remote default, and the real entrypoint in a subprocess (good and bad value).
- `tests/test_credential_arguments.py` — no credential-looking tool parameter outside `ALLOWED`; no
  request function takes a header; every request of every tool carries only the configured key.
- `tests/test_descriptions.py` — description and parameter-description limits for all tools; the
  parameters still undescribed (`UNDESCRIBED`: the image / network tools Phase 6 rewrites); schema size per tool set.
- `tests/test_logs.py`, `tests/test_tools/test_container_logs.py` — the line collector (any chunking, bounded memory, the
  download limit) and `get_container_logs` (tail, search, masking, budget, a cut connection).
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
- `tests/live/` — the real server against a real, disposable Arcane (local host and remote agent); skipped unless
  `ARCANE_LIVE_URL` / `ARCANE_LIVE_API_KEY` are set, refuses a Docker host without the engine label
  `arcane-mcp.live-test=1`. See `tests/live/README.md`.
- `tests/payloads.py` — full-size example records generated from the spec's response schemas.
- `tests/conftest.py` — autouse fixtures clear the project-resolution cache and replace
  `workflows.sleep` / `clock` so no test waits. Tool objects are built once per session and added
  to each test's fresh server (`_module_tools`; building 130 pydantic schemas per test was most of
  the suite's run time — it takes about 100 s now). The `mcp` fixture has every resource module (`RESOURCE_MODULES`);
  `operations` is added per test with `register_operations(mcp)`; `full_mcp` /
  `build_full_server()` is every tool module plus the budget middleware. There is no API-version pinning:
  the server speaks v3 only and `ARCANE_API_VERSION` is not read anywhere.

### Key conventions

- **`env_id: str = DEFAULT_ENV_ID`** on every resource tool (string, NOT int — the API uses UUIDs for remote agents).
  The registry tools take none: registries are global (`/api/registries`), and an argument nothing sends is a bug.
  `client.DEFAULT_ENV_ID` is `ARCANE_MCP_DEFAULT_ENV` (default `"0"`, the local host), read once at import by
  `client.read_default_env_id()` — the only reader. It is validated like any path segment; a bad value raises
  `DefaultEnvironmentError` and the server does not start. Never write `"0"` as a default
  (`tests/test_default_env.py` guards it); the schema of each tool shows the effective default.
- **No credential is a tool argument, and no header comes from a caller.** `X-Api-Key` is set once on the HTTP
  client from `ARCANE_API_KEY`; `api_request` takes no headers. There is no agent token: Arcane attaches a remote
  agent's token itself when it proxies (`docs/api-notes.md` §1.6). A parameter whose name looks like a credential
  needs an entry with a reason in `ALLOWED` (`tests/test_credential_arguments.py`): today the registry `password`,
  the confirmation `token` and the `reveal_secrets` switch.
- **A credential a tool does send** (a registry password) is known by value for that call
  (`audit.remember_sent_secrets`, called by `api_request` for JSON bodies): it is replaced wherever Arcane quotes
  it back — error text, server log, audit entry.
- **Error handling:** results are dicts; failures are raised (`ToolFailure`) and reach the client as MCP errors — `@tool(mcp)` does it.
- **List tools** take the filters the v3.1.1 spec has (snake_case arguments mapped to the API's
  camelCase names), plus `limit: int = 50`, `start: int = 0`, `detail: bool = False`, and return
  `fetch_list`'s `{total, returned, start, limit, has_more, items}` with **compact** items
  (a projector built from `listing.pick` / `nested` / `short_id` / `clip`). Every filter must be
  checked against the spec in a test (`tests.spec_utils.load_spec().accepts_query_param`).
  Events are requested newest first and take a client-side `since`; vulnerability lists default
  to worst first; `list_containers(project=...)` is sent as the compose-project `label` filter.
- **Descriptions are schema, and the schema is sent with every request.** A tool docstring is one
  or two sentences (what it returns, what the item id is for; "Asks for confirmation." counts as
  one), at most 300 characters. Per-parameter guidance goes into the argument:
  `search: Annotated[str | None, Field(description="...")] = None` (at most 140 characters; every
  parameter but `env_id` has one); use `listing.Limit` / `Start` / `Detail` / `Order` and the
  per-module id types (`Container`, `Project`, `ImageRef`, `VolumeName`, `NetworkRef`,
  `ActivityId`, `RegistryId`) for the shared ones. `tests/test_descriptions.py` holds every tool
  to this and caps the total definition size per tool set. No `ge=` / `le=` on tool
  arguments — a bad value must come back as an MCP error with our own text (`ToolFailure` / `ValueError`
  in the tool), not as a pydantic validation error.
- **Container tools take `container`** — a name or ID (full or the 12-character one the lists
  show); Arcane hands it to Docker's inspect. `update_container` / `redeploy_container` inspect
  the container first (`containers._lookup`): that is their confirmation preview and yields the
  full ID the update endpoint needs. Scan reports and ignore records are keyed by the complete
  image ID: use `resolve_image_id`.
- **Project tools take `project: str`** — a name or UUID — and start with
  `ref = await resolve_project(project, env_id)`; use `ref.id` in the path. A failed
  or ambiguous resolution raises a `ToolFailure` whose text lists the candidates (name, id, status)
  and a hint; nothing else is sent.
  Never shorten or guess a project id; Arcane has no name prefix rule.
  A tool that **changes** a project passes `fresh=True` (the 60 s cache serves reads only); a gated
  tool that sends no GET of its own also passes `verify=True` (a UUID is checked against the project
  list — never `GET /projects/{id}`, whose answer may carry the compose and .env files — so an unknown
  one is never proposed). `safety.execute_operation` clears the cache after everything it runs.
- **`prune_system` previews the cascade**: Arcane removes stopped containers first, so with
  containers selected the image / volume / network counts are minimums and the volumes those
  containers mount are named.
- **Response size budget:** `@tool(mcp)` (`handle_api_errors`) shortens any result above
  `ARCANE_MCP_MAX_RESPONSE_CHARS` (default 20000; `0` disables) and marks it `truncated` with a
  `hint`; the server also installs `budget.ResponseBudgetMiddleware` for tools without the decorator.
  Lists lose items, long strings keep head and tail, big dicts lose trailing keys
  (`"...": "N more keys omitted"`); `confirmation_token` is never cut; error texts are bounded too. The budget
  is per representation (text block and `structuredContent` each).
- **Container logs** are one file download without parameters (`.../logs/download`: every line Docker keeps).
  `get_container_logs` cuts the tail here: `logs.LineTail` holds the last `tail` lines (default 50, at most 1000, 8 KB a
  line) that contain `search` while the body streams past; the result is cleaned, masked, 500 characters a line and within
  the budget, newest lines winning. More than `ARCANE_MCP_MAX_LOG_BYTES` (default 50 MB, `0` = no limit) fails — the lines
  read by then would be the oldest. Stats and exec are websocket-only in Arcane and have no tool.
- **Streams:** `api_request(..., stream=True)` raises a `ToolFailure` (with the log tail; the parsed
  stream is `failure.result`) for a stream that reports an error or ends without `{"done": true}` —
  never treat "no error" as success.
- **Long executors** call `safety.report_progress(message)`; whoever runs the operation (the gated
  tool itself in `elicit` / `none` mode, `confirm_operation` in `token` mode) forwards it as MCP
  progress notifications.
- **Multi-step gated operations** register an executor (`safety.register_executor`, see
  `workflows.py`) and call `propose_operation(executor=..., executor_args=...)` — one
  confirmation for all steps.
- **Gated tools** (every `destructive` row and the `write` rows marked `gated=True`) end with
  `return await propose_operation(...)`; `ARCANE_MCP_CONFIRM` decides what that does (see
  "Gated operations" below). Every change — gated or not — is written to the audit log.
- **Stream actions return a summary, not the log**: `pull_project_images`, `build_project`,
  `redeploy_project`, `project_up` return `workflows.action_summary(...)` — `{success, action, project,
  activityId, log_lines, log_tail (last 5), warnings}`; `pull_image` / `build_image` the same through
  `workflows.stream_summary(action, result, image=... / tags=...)`. The whole log is `get_activity(activityId)`.
- **Send only what the spec has, and send everything a tool accepts.** An argument that is never
  sent is a bug (`timeout`, the registry tools' `env_id`); so is an endpoint that needs more than
  the tool gives it (`get_project_file` without a path). Plain-JSON answers are read with
  `api_request(...)`, action streams with `stream=True`, never the other way round
  (`create_volume_backup` answers 202 with one JSON document: the backup record).
- **Compose content is parsed before anything else** (`compose.compose_plan`, a `SafeLoader` with
  YAML 1.2 scalars like compose-go's): invalid YAML or a file without services is refused in every
  mode; the proposal carries `risk_level`, `risks`, and for `update_project` the `changes` / `diff`
  against the current file. `update_project(env_content=...)` replaces the `.env` file under the same
  rules (`refuse_masked_content`; `compose.env_diff`: variable names in `changes` / `env`, a redacted
  `env_diff`). A risk check must never read "unknown" as "safe": booleans are read
  with `compose._truthy` (compose-go's `yes` / `on` / `y`), values go through `compose._expand`
  (a `${X:-default}` is judged like a literal, a bare variable is flagged as unchecked), and the
  diff is computed on the two files *after* `redact_text` (never redact a diff line by line).
- **Arguments that do not fit the schema** fail in FastMCP before the tool runs; the server
  middleware (`budget.ResponseBudgetMiddleware`) turns pydantic's error into
  `"<tool> failed: invalid arguments: <where>: <what>. Hint: ..."` without the values, and a log
  filter keeps the values out of FastMCP's warning.
- **A cancelled call** (`asyncio.CancelledError` is not an `Exception`) is audited as
  `success: false, outcome: "unknown"` on both audit paths.

---

## Actual Project Structure

```
src/arcane_mcp/
├── __init__.py
├── server.py              # FastMCP entrypoint — build_server(): resolve the tool selection, register the selected tools, log one startup line
├── client.py              # httpx client factory, path builders, api_request, error handling, pagination
├── budget.py              # response size budget (ARCANE_MCP_MAX_RESPONSE_CHARS) + FastMCP middleware
├── listing.py             # fetch_list(): bounded paging, one list shape, compact projection helpers, Limit/Start/Detail/Order
├── events.py              # event lists: compact items, newest-first default, client-side `since`
├── resolve.py             # resolve_project(): project name or UUID -> project id (cached 60 s); image ID lookup
├── safety.py              # TOOLS classification table (class, gated, core, group), @tool(mcp) (mask, errors, audit), serve_only, confirmation modes, propose_operation, executors
├── transport.py           # ARCANE_MCP_TRANSPORT: stdio | http; HTTPGuard (Host allowlist, Origin, bearer token), GuardedFastMCP, /healthz
├── secretfile.py          # read_secret(NAME): NAME or the file NAME_FILE names (ARCANE_API_KEY, ARCANE_MCP_HTTP_TOKEN)
├── toolsets.py            # ARCANE_MCP_TOOLSET / _TOOLS_INCLUDE / _TOOLS_EXCLUDE / _READ_ONLY -> the set of tool names a server registers (fails closed)
├── audit.py               # audit log: redaction + mask_secrets (one name list), summaries, 5 MB x 3 rotation, temp-dir / stderr fallback, tail
├── previews.py            # the vocabulary of prune / remove previews: category(), scan(), human_size(), Docker's dangling / anonymous / predefined rules
├── logs.py                # fetch_log_tail(): the last lines of a streamed log download — bounded memory, masked, within the budget
├── compose.py             # compose_plan() (services, images, ports, mounts, risks) and compose_diff() for deploy / update proposals
├── workflows.py           # executors run after one confirmation (update_project_images, redeploy_project, project_up), stream_summary() / action_summary()
└── tools/
    ├── __init__.py
    ├── activities.py      # 7 tools: list_activities, get_activity, cancel_activity, clear_activity_history, list_events, get_environment_events, delete_event
    ├── containers.py      # 16 tools: list, inspect, create, start, stop, restart, kill, pause, unpause, remove, redeploy, commit, update, logs, set_auto_update, counts
    ├── environments.py    # 5 tools: list, get, create, update, remove
    ├── images.py          # 17 tools: list, inspect, pull, remove, tag, prune, counts, build, search (Docker Hub), history, attestations, scan_vulns, get_vulns (paged list), vuln_summary, check_update, check_all_updates, update_summary
    ├── networks.py        # 9 tools: list, create, inspect, remove, connect, disconnect, prune, counts, topology
    ├── operations.py      # 3 local tools: read_audit_log; confirm_operation, get_operation_status (not in `none` mode)
    ├── ports.py           # 1 tool: list_ports
    ├── projects.py        # 21 tools: list, find_project, projects_with_updates, update_project_images, get, deploy, redeploy, update, remove, counts, up, down, restart, build, archive, unarchive, pull_images, compose, file, update_services, runtime
    ├── registries.py      # 6 tools: list, create, get, update, delete, test
    ├── system.py          # 9 tools: get_docker_info, get_docker_version, prune_system, health, check_upgrade, trigger_upgrade, start_all, start_stopped, stop_all
    ├── updater.py         # 3 tools: run, status, history
    ├── volumes.py         # 14 tools: list, create, inspect, remove, prune, counts, sizes (list), usage, list_backups, create_backup, restore_backup, delete_backup, browse, read_file
    ├── vulnerabilities.py # 6 tools: summary_all, list_all, ignore, list_ignored, unignore, scanner_status
    └── webhooks.py        # 4 tools: list, create, update, delete
```

---

## Tool sets — what a server registers

`toolsets.resolve()` turns the environment into a set of tool names, `server.build_server()` passes
it to `safety.serve_only(mcp, names)`, and from then on `@tool(mcp)` registers a selected function
and skips every other one. Nothing is hidden or disabled: an unselected tool does not exist on the
server (not listed, `Unknown tool` when called).

- Order: `ARCANE_MCP_TOOLSET` (`core` default | `readonly` | `full` | `none`) → `ARCANE_MCP_TOOLS_INCLUDE`
  adds → `ARCANE_MCP_TOOLS_EXCLUDE` removes → `ARCANE_MCP_READ_ONLY=1` keeps class `read` only.
  Include / exclude entries are tool names or tags (a tool set, a class, or a group = tool module).
  "Exactly these tools" is `ARCANE_MCP_TOOLSET=none` plus the include list.
- **One source:** `safety.TOOLS`. `core` is the rows written with `core=True`; `readonly` is the rows
  of class `read`; the group is the block of `safety._TABLE` the row stands in and must be the
  module that registers the tool. Never select by name pattern. A new tool is in `full` only
  unless its row says `core=True` — and then the golden list in `tests/test_toolsets.py` and the
  size ceiling in `tests/test_descriptions.py` must change with it.
- **Fails closed** (`ConfigurationError`, the server does not start): unknown tool set, unknown
  name or tag, unreadable switch, empty selection, a selected tool no module registered, `token`
  mode with gated tools but without `confirm_operation`, a token tool named with `ARCANE_MCP_CONFIRM=none`.
- In `elicit` mode without `confirm_operation` a client that cannot be asked gets a `ToolFailure`
  from `propose_operation`, never a token.
- A server built without `serve_only` (tests: `mcp`, `full_mcp`, `build_full_server()`) registers
  everything; tests of the selection use `server.build_server()` with the variables set.
- `server.py` logs `arcane-mcp: toolset=…: N of 121 tools; confirmation mode: …` to stderr at startup.

---

## Transports

- `ARCANE_MCP_TRANSPORT` = `stdio` (default) | `http` (Streamable HTTP on
  `ARCANE_MCP_HTTP_HOST`:`ARCANE_MCP_HTTP_PORT`, default `127.0.0.1:8000`, path `/mcp`).
  `server.main()` calls `transport.run(mcp)`; FastMCP's own `FASTMCP_TRANSPORT` is not consulted.
- **No HTTP without the bearer token.** `ARCANE_MCP_HTTP_TOKEN` / `_TOKEN_FILE` is mandatory
  (≥ 16 visible ASCII characters); `build_server()` raises without it in `http` mode, and
  `GuardedFastMCP.http_app()` raises without it in any mode — that method is where `run`, the
  `fastmcp` CLI and tests get the Starlette application, so there is no unguarded one.
- `transport.HTTPGuard` (plain ASGI middleware, first after FastMCP's request-context middleware)
  covers every path: `Host` not on the allowlist → 421; an `Origin` whose host is not on it → 403;
  no / wrong token → 401 + `WWW-Authenticate` (SHA-256 digests, `hmac.compare_digest`). Allowlist:
  `localhost`, `127.0.0.1`, `[::1]` (any port), the bind host unless it is a wildcard, plus
  `ARCANE_MCP_HTTP_ALLOWED_HOSTS` (`host` or `host:port`, no wildcards).
- A new HTTP route (`@mcp.custom_route`) is behind the guard automatically; do not add a route or
  middleware that answers before it, and no unauthenticated health endpoint (`/healthz` needs the token).
- The token is never logged or put into an error text (`HTTPSettings.token` has `repr=False`);
  refusals are logged with reason, method, bounded path and client address.
- Why not FastMCP's `auth=` or the SDK's `TransportSecuritySettings`: `docs/fastmcp-notes.md` §8.

---

## Environment & Auth

- `.env` holds `ARCANE_API_KEY` and `ARCANE_BASE_URL` — already in `.gitignore`
- A secret can come from a file: `ARCANE_API_KEY_FILE`, `ARCANE_MCP_HTTP_TOKEN_FILE`
  (`secretfile.read_secret`; stripped; both forms set, or an unusable file, stops the server at start).
  Read a new secret through `read_secret`, never `os.environ` directly.
- Auth via `X-Api-Key` header (NOT Bearer token), added at client construction
- Remote agents need nothing from this server: the manager authenticates the caller by `X-Api-Key` and sets the
  agent's stored token on the proxied request itself. `X-Arcane-Agent-Token` is never sent (sent to the manager it
  would authenticate *as that environment* instead of the API key).
- `ARCANE_MCP_DEFAULT_ENV` — the environment tools act on when the caller gives no `env_id` (default `"0"`).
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
| `await api_request(method, path, params=, json=, files=, stream=, raw=)` | parsed response; raises on failure |
| `await client.api_download(path, consume)` | streams a file download to `consume(chunk)`; never holds the body. Used by `logs.fetch_log_tail` only |
| `await logs.fetch_log_tail(path, tail=, search=)` | `{lines_total, [search, lines_matched], returned, lines, ...}` — what `get_container_logs` returns |
| `await try_api_request(method, path, ...)` | `(body, None)` or `(None, ToolFailure)` — for an optional second call |
| `await listing.fetch_list(path, params=, limit=, start=, compact=, detail=, ...)` | `{total, returned, start, limit, has_more, items}` — what every list tool returns |
| `await resolve.resolve_project(ref, env_id)` | `ProjectRef(id, name, matched)` for a project name or UUID; raises `ToolFailure` (candidates + hint) otherwise |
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
| Containers | GET `/containers`, GET `/containers/counts`, GET `/containers/{id}`, GET `/containers/{id}/logs/download` (whole log, no parameters), POST `/containers`, POST `/containers/{id}?action=start\|stop\|restart\|kill\|pause\|unpause`, POST `/containers/{id}/redeploy\|commit\|update`, PUT `/containers/{id}/autoupdate`, DELETE `/containers/{id}` |
| Images | GET `/images`, GET `/images/counts`, GET `/images/search`, GET `/images/{id}`, POST `/images/pull\|prune\|build`, DELETE `/images/{id}`, POST `/images/{id}/tag`, GET `/images/{id}/history\|attestations\|vulnerabilities\|vulnerabilities/summary`, POST `/images/{id}/vulnerabilities/scan`, GET `/images/updates/check\|summary`, POST `/images/updates/check?action=all` |
| Volumes | GET `/volumes`, GET `/volumes/counts\|sizes`, GET `/volumes/{name}`, GET `/volumes/{name}/usage\|workspace\|workspace/file`, POST `/volumes`, POST `/volumes/prune`, DELETE `/volumes/{name}`, GET/POST `/volumes/{name}/backups`, POST `/volumes/{name}/backups/{backupId}?action=restore`, DELETE `/volumes/backups/{backupId}` |
| Networks | GET `/networks`, GET `/networks/counts\|topology`, GET `/networks/{id}`, POST `/networks`, POST `/networks/prune`, DELETE `/networks/{id}`, POST `/networks/{id}?action=connect\|disconnect` |
| Projects | GET `/projects`, GET `/projects/counts`, GET `/projects/{id}`, **POST `/projects` (multipart — see below)**, **PATCH** `/projects/{id}` (JSON), DELETE `/projects/{id}`, POST `/projects/{id}?action=down\|restart\|archive\|unarchive\|updateservices`, POST `/projects/{id}/deploy?action=up\|redeploy\|pull`, POST `/projects/{id}/build`, GET `/projects/{id}/compose\|runtime`, GET `/projects/{id}/workspace/file?relativePath=` |
| System | GET `/system/docker/info`, HEAD `/system/health`, POST `/system/prune`, GET `/version`, POST `/system/containers?action=startall\|startstopped\|stopall`, GET `/system/upgrade/check`, POST `/system/upgrade/jobs` |
| Activities | GET `/activities`, GET `/activities/{id}`, POST `/activities/{id}?action=cancel`, DELETE `/activities/history` |
| Updater | GET `/updater/status\|history`, POST `/updater/run` (`?automatic=`, body `{dryRun, type, resourceIds}`) |
| Vulnerabilities | GET `/vulnerabilities/all\|summary\|scanner\|ignored`, POST `/vulnerabilities/ignored`, DELETE `/vulnerabilities/ignored/{id}` |
| Webhooks | GET/POST `/webhooks`, PATCH/DELETE `/webhooks/{id}` (no trigger tool: `POST /api/webhooks/trigger/{token}` exists outside the spec and is authenticated by the hook's token) |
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

A gated operation carries an `encoding` (`"json"` or `"multipart"`) so it is sent
correctly once approved; `multipart` bodies must be a flat `dict[str, str]`.


---

## Gated operations — confirmation modes and audit

A gated tool does nothing mutating itself. It builds the request and ends with
`return await propose_operation(...)` (`safety.py`); the mode decides what happens:

| `ARCANE_MCP_CONFIRM` | What `propose_operation` does | Who approves |
|---|---|---|
| `elicit` (default) | asks the user through MCP elicitation (`ctx.elicit`, summary of action, target, request, the server's findings, warning, plan) and on "yes" runs the operation in the same call; "no" / cancel returns `{"status": "declined" \| "cancelled", "executed": false}`. A client that **cannot be asked** (no session, capability not advertised, JSON-RPC "method not found") gets the token flow with a `note`. A client that was asked and answered with an error or a malformed form gets an MCP error and **no token** (audited as `operation_declined`). | the human |
| `token` | returns `{"status": "confirmation_required", "confirmation_token", ...}`; `confirm_operation(token)` runs it (once, within 120 s). | the same agent — a second look, **not** human approval |
| `none` | runs it immediately. | the MCP client (e.g. Hermes asks per call) |

- An unknown value fails closed: `server.py` refuses to start, and a gated tool reached anyway
  raises before anything is stored, asked or sent.
- **`ARCANE_MCP_CONFIRM_WRITES=1`** (off by default; only with `elicit`, otherwise
  `safety.confirm_writes()` raises and the server does not start): every *ungated* non-read tool
  (except the token tools) asks too. `@tool(mcp)` wraps those in `safety._asked_first`, which reads
  the switch per call and, when on, builds an `Operation` with `call="tool({args})"` (redacted) for
  `confirmation_message`, asks with `_ask_user`, and on yes runs the tool; its changing requests are
  audited with `mode: "elicit"` and the same `op` id (`_direct_mode`). No / cancel returns the
  declined dict; a client that cannot be asked gets a `ToolFailure` — there is no token path for a
  tool that builds its own requests. Gated tools are not wrapped, so they still ask once.
  `tests/test_confirm_writes.py`.
- `confirm_operation` / `get_operation_status` are registered only when a token can be issued
  (not in `none` mode). There is no `operation_hash`: the token alone identifies the stored operation.
- `safety.execute_operation` is the one place a gated operation runs (request or named executor,
  progress, audit, cache clear). Tool modules never call it (hygiene guard).
- Preview for whoever approves: `extra={"plan": ...}` / `{"would_remove": ...}` / `project_name` — shown
  in the elicitation text (bounded, redacted) and merged into a token proposal. `warning=` says what
  is lost, naming the thing (`'radarr' (4f9a1c2b3d4e)`); do not put confirmation instructions in it
  (they depend on the mode).
- **The confirmation text is the only barrier in `elicit` mode, and the model writes parts of it.**
  `safety.confirmation_message` therefore makes every part one bounded line and puts the server's
  own findings (`risk_level`, `risks`, `changes`, `would_remove`, `reclaimable`, `count` — the keys
  in `safety._VERDICT_KEYS`) directly after the request line, before the free-text warning; only
  the trailing previews are cut. In a tool: `clip()` every model-supplied string in a warning to 80
  characters, and refuse values that cannot be what they claim (`projects._checked_name`, the
  `kill_container` signal pattern) before proposing. Put a finding the approver must see into one
  of the verdict keys, not into the warning's tail.
- **Previews** are built from GETs before `propose_operation` and only `if preview_wanted():` — in
  `none` mode nobody inside this server reads one, so the tool sends exactly its one changing
  request. A mandatory lookup (the inspect of `remove_volume`, `update_container`) doubles as the
  existence check: an unknown target is that request's 404 and nothing is proposed.
- **`dry_run=True` is the default of every prune tool** and returns a real preview from GETs
  (never audited): one `previews.category(...)` — `{count, [count_is_minimum],
  [reclaimable_bytes, reclaimable], items (10 at most), [items_omitted]}` plus `notes` and
  `next_step` — for `prune_images` / `prune_volumes` / `prune_networks`, one per kind under
  `would_remove` for `prune_system`. At most 500 records are read per kind. What cannot be listed
  (build cache) says so. Use the helpers in `previews.py`; do not re-implement Docker's rules.
- `run_updater(dry_run=True)` is different: it is Arcane's own dry run, a POST that pulls and
  recreates nothing but leaves an activity and "skipped" history rows, so it is sent directly and
  audited as `direct` (default `dry_run=False`). `run_updater` sends `automatic=true` unless
  `include_excluded=True` — without it a manual run also updates containers excluded from updates.
  `scope` + `targets` limit a run (`{type, resourceIds}`): project names are resolved, a
  `compose:<name>` reference of an untracked project is passed on as it is, container references
  become complete IDs. The executed run answers with `updater._run_summary` (counters, updated /
  failed / not-updated items), `success: false` when an item failed.
- An executed operation whose answer is large or carries env vars returns a short report through a
  small executor registered next to the tool (`prune_images`, `prune_volumes`, `prune_networks`,
  `redeploy_container`, `run_updater`): `{success, deleted_count, space_reclaimed, deleted: [first 10]}`.

```python
@tool(mcp)
async def remove_volume(name: VolumeName, force: bool = False, env_id: str = DEFAULT_ENV_ID) -> Any:
    """Remove a volume by name; its data is deleted. Asks for confirmation."""
    return await propose_operation(
        action="remove_volume",                 # the tool's name = its row in safety.TOOLS
        target=f"volume:{name}",
        endpoint=agent_path(env_id, "volumes", name),
        method="DELETE",
        params={"force": str(force).lower()},
        env_id=env_id,
    )
```

**Audit log** (`audit.py`): `operation_proposed`, `operation_approved` / `operation_declined`,
`operation_result` (`success`, `duration_ms`, short `result` / `error`) for every gated operation in
every mode; an ungated write is one `operation_result` with `mode: "direct"` (written by
`@tool(mcp)`); `reveal_secrets=True` on a read is one `secrets_revealed` entry. Entries are summaries, never bodies or logs; values of keys matching
token / password / secret / key / authorization / credential and `KEY=value` strings for such names
are `[redacted]`. `ARCANE_MCP_AUDIT_LOG` names the file (default `~/.arcane-mcp-audit.log`,
`stderr` or `-` for standard error); an unwritable location falls back to
`<tmp>/arcane-mcp-audit.log`, then stderr — a tool call never fails because of the log, and stdout
is never written. Rotation: 5 MB × 3 files.

**Tests:** `call_tool` (result), `call_tool_error` (the MCP error text), `call_tool_any` (either),
`audit_entries(event)`; the autouse fixture sets `ARCANE_MCP_CONFIRM=token` and a per-test audit
file. `tests/test_classification.py` drives every tool and checks its row against the HTTP methods
it sends and against whether it proposes; `tests/test_gated_modes.py` drives every gated row in
each mode; `tests/test_confirmation.py` covers the three modes in detail with the in-memory
client; `tests/test_errors.py` the error texts; `tests/test_audit.py` the log.

---

## Security

- `.env` must stay gitignored (already is)
- Auth via `X-Api-Key` — never expose in URLs, return values, or logs
- There is no exec tool (Arcane offers exec over a websocket only) and no tool that triggers a webhook (its token would be a
  model-supplied credential). Do not add a tool that can only answer "not supported": `tests/test_spec_routes.py`
  (`REMOVED_STUBS`, `NO_REQUEST_TOOLS`) fails when a tool other than the three local helpers sends no request.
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

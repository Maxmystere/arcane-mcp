# FastMCP 3.3.1 fact sheet (verified from the installed source)

Versions in `.venv`: **fastmcp 3.3.1**, **mcp 1.27.1**. Paths below are relative to
`.venv/lib/python3.11/site-packages/`. Every snippet in this file was run against
that install; the output shown is the real output. FastMCP's 2.x constructor
arguments for tag filtering are gone in 3.x — do not copy 2.x examples.

## 1. `@mcp.tool(...)`: title, tags, annotations

Signature (`fastmcp/server/server.py:1635-1695`), keyword-only after the function:

```
name, version, title, description, icons, tags: set[str], output_schema,
annotations: ToolAnnotations | dict[str, Any] | None, exclude_args, meta,
app, task, timeout, auth, run_in_thread
```

`ToolAnnotations` is `mcp.types.ToolAnnotations` (`mcp/types.py:1247`), all fields
optional hints:

| field | type | MCP default when unset | meaning |
|---|---|---|---|
| `title` | `str` | – | display title (prefer the decorator's own `title=`) |
| `readOnlyHint` | `bool` | false | tool does not modify its environment |
| `destructiveHint` | `bool` | **true** | may perform destructive updates (only meaningful when `readOnlyHint` is false) |
| `idempotentHint` | `bool` | false | repeating the call with the same args has no additional effect |
| `openWorldHint` | `bool` | **true** | interacts with an open world of external entities |

Because the defaults for `destructiveHint` and `openWorldHint` are *true*, a
reversible write must set `destructiveHint=False` explicitly, and a closed-system
tool must set `openWorldHint=False` explicitly.

```python
from typing import Any
from mcp.types import ToolAnnotations
from fastmcp import Context, FastMCP

mcp = FastMCP("demo")

@mcp.tool(title="List things", tags={"core", "read"},
          annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def list_things(limit: int = 50) -> dict[str, Any]:
    """List things."""
    return {"data": [], "limit": limit}

@mcp.tool(title="Remove thing", tags={"destructive"},
          annotations={"readOnlyHint": False, "destructiveHint": True,
                       "idempotentHint": True, "openWorldHint": False})
async def remove_thing(name: str, ctx: Context) -> dict[str, Any]:
    """Remove a thing after asking the human."""
    ...
```

A plain dict works for `annotations=` as well as a `ToolAnnotations` instance.
There is **no `enabled=` argument** in 3.3.1 — visibility is set on the server (§3).

## 2. Listing registered tools programmatically

Server side — no client, no transport (`FastMCP.list_tools`,
`fastmcp/server/server.py:615`; `get_tool`, `:695`):

```python
for t in await mcp.list_tools():          # Sequence[fastmcp.tools.Tool]
    t.name, t.title, t.tags, t.annotations, t.parameters, t.description
tool = await mcp.get_tool("remove_thing")
tool.to_mcp_tool()                         # the wire form (mcp.types.Tool)
```

Output:

```
FunctionTool list_things | title: List things | tags: ['core', 'read'] | annotations: {'readOnlyHint': True, 'openWorldHint': False} | params: ['limit'] | schema chars: 110
FunctionTool remove_thing | title: Remove thing | tags: ['destructive'] | annotations: {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': True, 'openWorldHint': False} | params: ['name'] | schema chars: 115
to_mcp_tool: {'name': 'remove_thing', 'title': 'Remove thing', 'description': 'Remove a thing after asking the human.', 'inputSchema': {'additionalProperties': False, 'properties': {'name': {'type': 'string'}}, 'required': ['name'], 'type': 'object'}, 'outputSchema': {'additionalProperties': True, 'type': 'object'}, 'annotations': {...}, '_meta': {'fastmcp': {'tags': ['destructive']}}}
```

* `t.tags` is a `set[str]`; `t.parameters` is the JSON input schema (a `dict`);
  `t.annotations` is a `ToolAnnotations` or `None`.
* `list_tools()` already applies visibility (§3): disabled tools are not returned.
* A `ctx: Context` parameter is **not** part of the input schema (`params: ['name']`).
* Schema size for a toolset: `sum(len(json.dumps(t.to_mcp_tool().model_dump(exclude_none=True, by_alias=True))) for t in await mcp.list_tools())`.

Client side (what an agent sees) — tags travel in `_meta.fastmcp.tags`
(`fastmcp/utilities/components.py:165-172`), annotations and title as first-class fields:

```python
from fastmcp import Client
async with Client(mcp) as c:               # in-memory transport
    for t in await c.list_tools():         # list[mcp.types.Tool]
        t.name, t.title, t.annotations, t.meta, t.inputSchema
```

```
list_things | title: List things | annotations: title=None readOnlyHint=True destructiveHint=None idempotentHint=None openWorldHint=False | meta: {'fastmcp': {'tags': ['core', 'read']}} | inputSchema props: ['limit']
remove_thing | title: Remove thing | annotations: title=None readOnlyHint=False destructiveHint=True idempotentHint=True openWorldHint=False | meta: {'fastmcp': {'tags': ['destructive']}} | inputSchema props: ['name']
```

## 3. Visibility: enable / disable (replaces 2.x `include_tags` / `exclude_tags`)

`FastMCP(include_tags=..., exclude_tags=...)` no longer exists. The constructor
rejects them with (`fastmcp/server/server.py:135-136`):

```
"include_tags": "Use `server.enable(tags=..., only=True)` after creating the server."
"exclude_tags": "Use `server.disable(tags=...)` after creating the server."
```

API (`fastmcp/server/providers/base.py:541-627`, inherited by `FastMCP`):

```python
server.enable(*, names=None, keys=None, version=None, tags=None, components=None, only=False) -> Self
server.disable(*, names=None, keys=None, version=None, tags=None, components=None) -> Self
```

* Each call appends a `Visibility` transform
  (`fastmcp/server/transforms/visibility.py:39`); **later calls win**.
* Criteria inside one call are AND-ed; several `tags` in one call match a tool
  having **any** of them.
* `only=True` = allowlist mode: disable everything, then enable the matches.
* `components={"tool"}` restricts the rule to tools.
* A disabled tool is absent from `list_tools()` **and cannot be called**:
  `fastmcp.exceptions.NotFoundError: Unknown tool: 'remove_thing'`.
* Hard removal instead of hiding: `mcp.local_provider.remove_tool(name)`
  (`FastMCP.remove_tool` at `server.py:1605` is the deprecated spelling).
* There is also a per-session variant, `await ctx.enable_components(...)` /
  `ctx.disable_components(...)` (`fastmcp/server/context.py:1326`, `:1364`).

Verified behaviour:

```
disable(tags={"destructive"})                               -> ['list_things']
call disabled tool                                          -> fastmcp.exceptions.NotFoundError Unknown tool: 'remove_thing'
enable(tags={"core"}, only=True)                            -> ['list_things']
disable(names={"list_things"}, components={"tool"})         -> ['remove_thing']
enable(names={"remove_thing"}, only=True).enable(tags={"read"}) -> ['list_things', 'remove_thing']
disable(tags={"destructive"}).enable(names={"remove_thing"})   -> ['list_things', 'remove_thing']   (later wins)
local_provider.remove_tool("list_things")                   -> ['remove_thing']
```

So a toolset is: tag every tool, then
`mcp.enable(tags={"core"}, only=True)`, then apply
`ARCANE_MCP_TOOLS_INCLUDE` with `mcp.enable(names=..., tags=...)` and
`ARCANE_MCP_TOOLS_EXCLUDE` last with `mcp.disable(names=..., tags=...)`.
Note `names` and `tags` in the **same** call are AND-ed — use two calls to mean
"these names or these tags".

**What Phase 7 did instead:** nothing is hidden — an unselected tool is never
registered. `toolsets.resolve()` computes the set of names from `safety.TOOLS`
(pure, no server needed), `safety.serve_only(mcp, names)` records it for the
server, and `@tool(mcp)` skips every other function. Reasons: visibility
transforms can be undone by a later `enable()` (also per session,
`ctx.enable_components`), tags would travel to the client in
`_meta.fastmcp.tags` with every definition, and the pydantic schemas of 95
unused tools would still be built at startup. The observable result is the
same as for a disabled tool: absent from `tools/list`, and
`tools/call` fails with `Unknown tool: '<name>'` (`tests/test_toolsets.py`).

## 4. Injecting `Context`

Annotate a parameter with `fastmcp.Context` (any name; `fastmcp/server/dependencies.py:177-199`
rewrites every `Context`-typed parameter into a dependency). It is hidden from the
schema and supplied per call. `from fastmcp.server.dependencies import CurrentContext`
(`ctx: Context = CurrentContext()`) is the explicit equivalent.

Useful members (`fastmcp/server/context.py`): `ctx.request_context` (`:325`, `None`
when there is no MCP request), `ctx.session` (`:694`, raises `RuntimeError` when
there is no session), `ctx.session_id`, `ctx.elicit(...)`, `ctx.info()/warning()`.

## 5. `Context.elicit`

Signature (`fastmcp/server/context.py:1107`):

```python
async def elicit(self, message: str, response_type=None, *,
                 response_title: str | None = None,
                 response_description: str | None = None
) -> AcceptedElicitation[T] | DeclinedElicitation | CancelledElicitation
```

* `response_type`: a primitive (`str`, `int`, `bool`), `Literal[...]`, `Enum`,
  dataclass, `TypedDict`, pydantic model, or the shorthand `list[str]` of choices.
  Scalars are wrapped in an object schema with one `value` field and unwrapped
  again. **`response_type=None` is deprecated** in 3.3.1 (emits
  `FastMCPDeprecationWarning`; some clients hang on the empty form) — always pass
  a type, e.g. `Literal["yes", "no"]` or a small model with a `confirm: bool`.
* Result classes (`fastmcp/server/elicitation.py:105`), importable from
  `fastmcp.server.elicitation`:
  * `AcceptedElicitation` — `.action == "accept"`, `.data` is the typed value;
  * `DeclinedElicitation` — `.action == "decline"`;
  * `CancelledElicitation` — `.action == "cancel"`.
  Test with `isinstance` or `result.action`.
* Under the hood it is `self.session.elicit(message=..., requestedSchema=..., related_request_id=...)`
  → an MCP `elicitation/create` request (`mcp/server/session.py:357-406`).

### What happens when the client does not support elicitation

There are two distinct "unsupported" situations, and both must be handled:

1. **A real client connected without the elicitation capability.**
   `ctx.elicit()` does *not* check the capability; it sends the request and the
   client answers with a JSON-RPC error, which surfaces **inside the tool** as
   `mcp.shared.exceptions.McpError`. With FastMCP's own client and no handler the
   error is `code=-32600 (INVALID_REQUEST), message="Elicitation not supported"`
   (`mcp/client/session.py:75-82`). Other clients may answer differently
   (e.g. method-not-found), so catch `McpError` broadly.
   The capability can be checked up front
   (`mcp/server/session.py:120-141`):

   ```python
   import mcp.types as mt
   supported = ctx.session.check_client_capability(
       mt.ClientCapabilities(elicitation=mt.ElicitationCapability()))
   ```

   A client only advertises the capability when an elicitation callback is
   installed (`mcp/client/session.py:154-160`).

2. **No MCP session at all** — e.g. `await mcp.call_tool(name, args)` called
   directly on the server object, which is exactly what `tests/conftest.py::call_tool`
   does. Then `ctx.request_context is None` and touching `ctx.session` (which
   `ctx.elicit` does) raises
   `RuntimeError: session is not available because the MCP session has not been established yet...`
   (`fastmcp/server/context.py:694-714`). Uncaught, the caller sees a `ToolError`.

Recommended guard for the confirmation layer (falls back to token mode in both cases):

```python
async def can_elicit(ctx: Context) -> bool:
    if ctx.request_context is None:          # direct mcp.call_tool(), no session
        return False
    return ctx.session.check_client_capability(
        mt.ClientCapabilities(elicitation=mt.ElicitationCapability()))
```

…and still wrap `ctx.elicit` in `try/except`, because a client can advertise
the capability and fail anyway. **Such a failure is not "unsupported"** (Phase 4
review): the dialog may have been shown and nobody said yes, so `safety._ask_user`
only falls back to the token flow for the two cases above and for JSON-RPC
`-32601` (method not found); any other error fails the call without a token.

What a failing client looks like from inside the tool (verified with
`fastmcp.Client(elicitation_handler=...)`, `fastmcp/client/elicitation.py:38-88`):

* the handler raises anything (also an `McpError` with its own code) → the
  client wraps it as `ErrorData(code=-32603 INTERNAL_ERROR, message=str(e))` →
  `McpError` in the tool. The original code is lost, so a "method not found"
  answer can only come from another client implementation.
* `ElicitResult(action="accept", content=...)` with content that does not fit
  the requested schema (`{}`, `{"value": "YES"}`, `{"value": True}`,
  `{"other": "yes"}`, `content=None`) → a pydantic `ValidationError`
  ("... for ScalarElicitationType") raised by `ctx.elicit` itself, not an
  `McpError`. Catch `Exception`, not just `McpError`.

### Invalid tool arguments never reach the tool function

`FastMCP._call_tool` (`fastmcp/server/server.py:1273-1286`) validates the
arguments with pydantic *before* the function (and every decorator around it)
runs. On failure it logs
`logger.warning("Invalid arguments for tool %r: %s", name, e.errors(include_url=False))`
on the logger `fastmcp.server.server` and re-raises the `pydantic.ValidationError`;
the client receives pydantic's multi-line text as an `isError` result. Each
entry of `e.errors()` carries the `input` it was raised for — for
`missing_argument` / `unexpected_keyword_argument` that is the whole argument
dict. A server middleware sees the exception (`on_call_tool` → `call_next`
raises it) and can replace it by a `ToolError`; the log line can only be changed
with a `logging.Filter` on that logger (it is written before the middleware
gets the exception). `budget.install_response_budget` does both.

### Tested example

```python
from typing import Any, Literal
import mcp.types as mt
from mcp.shared.exceptions import McpError
from fastmcp import Client, Context, FastMCP
from fastmcp.client.elicitation import ElicitResult
from fastmcp.server.elicitation import AcceptedElicitation

mcp = FastMCP("demo")

@mcp.tool(annotations={"destructiveHint": True})
async def remove_thing(name: str, ctx: Context) -> dict[str, Any]:
    supported = ctx.session.check_client_capability(
        mt.ClientCapabilities(elicitation=mt.ElicitationCapability()))
    try:
        answer = await ctx.elicit(f"Remove {name}?", response_type=Literal["yes", "no"])
    except McpError as exc:
        return {"executed": False, "capability": supported,
                "elicit_error": f"{type(exc).__name__}: code={exc.error.code} message={exc.error.message}"}
    if isinstance(answer, AcceptedElicitation):
        return {"executed": answer.data == "yes", "action": answer.action,
                "data": answer.data, "capability": supported}
    return {"executed": False, "action": answer.action,
            "type": type(answer).__name__, "capability": supported}
```

## 6. Driving elicitation from tests

`fastmcp.Client(mcp, elicitation_handler=...)` uses the in-memory transport when
given a `FastMCP` instance (`fastmcp/client/client.py:260`, `:340`). Handler type
(`fastmcp/client/elicitation.py:26-35`):

```python
async def handler(message: str, response_type: type | None,
                  params: ElicitRequestParams, context: RequestContext
) -> T | dict[str, Any] | ElicitResult
```

* Return an instance of `response_type` (or a matching dict) → **accept**.
  For a scalar request the generated type has one field: `response_type(value="yes")`.
* Return `ElicitResult(action="decline")` / `ElicitResult(action="cancel")`
  (`from fastmcp.client.elicitation import ElicitResult`) → decline / cancel.
* `ElicitResult(action="accept", content={"value": "no"})` is the explicit accept form.
* `params.requestedSchema` is the JSON schema the server asked for; `message` is
  the text shown to the human — assert on it to check the confirmation summary.
* Omit `elicitation_handler` to simulate a client without elicitation support.
* `client.call_tool(name, args)` returns a `CallToolResult`; `.data` is the parsed
  result, `.structured_content` the raw dict.

```python
async def accept(message, response_type, params, context):
    return response_type(value="yes")

async def decline(message, response_type, params, context):
    return ElicitResult(action="decline")

async with Client(mcp, elicitation_handler=accept) as c:
    (await c.call_tool("remove_thing", {"name": "vol1"})).data
async with Client(mcp) as c:                       # no handler
    (await c.call_tool("remove_thing", {"name": "vol1"})).data
await mcp.call_tool("remove_thing", {"name": "vol1"})   # no session
```

Output of the run (handlers: accept, explicit accept with "no", decline, cancel,
none, direct call):

```
accept      -> {'executed': True, 'action': 'accept', 'data': 'yes', 'capability': True}
accept-raw  -> {'executed': False, 'action': 'accept', 'data': 'no', 'capability': True}
decline     -> {'executed': False, 'action': 'decline', 'type': 'DeclinedElicitation', 'capability': True}
cancel      -> {'executed': False, 'action': 'cancel', 'type': 'CancelledElicitation', 'capability': True}
handler saw -> ('Remove vol1?', {'properties': {'value': {'enum': ['yes', 'no'], 'title': 'Value', 'type': 'string'}}, 'required': ['value'], 'title': 'ScalarElicitationType', 'type': 'object'})
no handler  -> {'executed': False, 'elicit_error': 'McpError: code=-32600 message=Elicitation not supported', 'capability': False}
direct      -> ToolError: Error calling tool 'remove_thing': session is not available because the MCP session has not been established yet. Check `context.request_context` for None before accessing this attribute.
```

Consequences for this repo's tests:

* Existing tests call `mcp.call_tool` directly (no session). In `elicit` mode a
  gated tool reached that way must take the "elicitation unavailable" path
  (token fallback) rather than crash — `tests/test_spec_routes.py` relies on
  being able to follow a `confirmation_token`.
* Tests for accept/decline/cancel must go through
  `Client(mcp, elicitation_handler=...)`; `pytest-httpx` still intercepts the
  server's outgoing httpx calls because the in-memory transport runs in-process.

## 7. Server-side `call_tool`

`await mcp.call_tool(name, arguments)` (`fastmcp/server/server.py:1143-1164`)
returns a `ToolResult` with `.content` (list of content blocks; `.content[0].text`
is the JSON text) and `.structured_content`. Exceptions raised by the tool are
wrapped in `fastmcp.exceptions.ToolError`; an unknown or disabled tool raises
`fastmcp.exceptions.NotFoundError`.

## 8. Streamable HTTP: how FastMCP serves it, and what it does not do

Verified for `ARCANE_MCP_TRANSPORT=http` (`src/arcane_mcp/transport.py`,
`tests/test_http_transport.py`).

### Entry points

| Call | Where | What it does |
|---|---|---|
| `mcp.run(transport=None, show_banner=None, **kw)` | `fastmcp/server/mixins/transport.py:77-98` | `anyio.run(run_async)`. `transport=None` means `fastmcp.settings.transport` (`FASTMCP_TRANSPORT`, default `stdio`, `fastmcp/settings.py:257`). |
| `run_async` | `:43-75` | `"stdio"` → `run_stdio_async`; `"http"`, `"streamable-http"` (the same thing) and `"sse"` → `run_http_async`. |
| `run_http_async(transport, host, port, log_level, path, uvicorn_config, middleware, json_response, stateless_http)` | `:226-304` | builds `self.http_app(...)`, then `uvicorn.Server(uvicorn.Config(app, host, port, lifespan="on", timeout_graceful_shutdown=2, ...))`. Defaults: `settings.host` `127.0.0.1`, `settings.port` `8000`, `settings.streamable_http_path` `/mcp` (`settings.py:260-264`). |
| `http_app(path, middleware, json_response, stateless_http, transport, event_store, retry_interval)` | `:307-365` | returns the Starlette application (`create_streamable_http_app` or `create_sse_app`, `fastmcp/server/http.py:269`, `:142`). **Every HTTP path goes through this method** — `run`, `run_http_async`, and the `fastmcp run` CLI (`fastmcp/cli/run.py:266` calls `server.run_async(**kwargs)`). |
| `@mcp.custom_route(path, methods=[...])` | `:100-148` | extra Starlette routes (`/healthz`); they are appended to the application's routes and sit behind the same middleware list. |

`middleware=` is a list of `starlette.middleware.Middleware`. `create_base_app`
(`http.py:114-139`) inserts FastMCP's own `RequestContextMiddleware` at index 0
and keeps the given order after it (auth-provider middleware first, if `auth=`
is used), so the first entry of the list we pass runs before the MCP endpoint,
the custom routes and Starlette's 404.

### What is not there

* **No Host / Origin check.** The MCP SDK has one
  (`mcp/server/transport_security.py`: `TransportSecuritySettings`,
  421 for a bad `Host`, 403 for a bad `Origin`), and
  `StreamableHTTPSessionManager` takes `security_settings=`
  (`mcp/server/streamable_http_manager.py:71`) — but FastMCP constructs the
  manager without it (`http.py:362-368`; `grep -rn security_settings
  fastmcp/` finds nothing), and the SDK's default is "disabled".
* **No simple shared-secret auth.** `FastMCP(auth=...)` takes an
  `AuthProvider` (OAuth proxies, JWT verification). The one static variant,
  `StaticTokenVerifier` (`fastmcp/server/auth/providers/jwt.py:553`), is
  documented as a development helper and looks the token up as a dictionary
  key (`self.tokens.get(token)`, `:589`) — not a constant-time comparison. An
  auth provider protects the MCP route only (`RequireAuthMiddleware` wraps
  that one `Route`, `http.py:329-337`); custom routes stay open.

So the server uses neither: `transport.HTTPGuard` is a plain ASGI middleware,
first in the list, and `transport.GuardedFastMCP.http_app` adds it to every
application built from the server.

### Sessions, elicitation, progress

Default is stateful (`settings.stateless_http` false, `settings.py:320`): the
client gets an `Mcp-Session-Id` on `initialize`, server-to-client requests
(elicitation) and notifications (progress) travel on the SSE stream of the
POST that carries the tool call. Run against a real socket
(`run_server_async` from `fastmcp/utilities/tests.py:143`, uvicorn on a free
loopback port, FastMCP `Client(StreamableHttpTransport(url, auth=TOKEN))`):

```
update_project_images (elicit mode, handler answers "yes")
-> 1 elicitation shown, progress (1, "pull radarr") (2, "redeploy radarr") (3, "wait radarr"), result success
```

With `FASTMCP_STATELESS_HTTP=true` the same call cannot ask anybody (no
session carries the client's capabilities): `propose_operation` takes its
existing fallback and answers `confirmation_required` with the note "The MCP
client does not support elicitation ..." — nothing runs unasked, and the token
store is in this process, so `confirm_operation` still works. Progress
notifications are dropped in that mode.

### Testing in-process

`httpx.ASGITransport(app=app)` plus `async with app.lifespan(app):` (the
lifespan starts the session manager; without it `/mcp` answers 500) is enough
for everything that is one request and one response: `initialize` →
`notifications/initialized` (202) → `tools/list`, each a POST whose answer is
an SSE body with one `data:` line. `ASGITransport` collects the whole response
before returning it, so a call during which the server asks the client
something (elicitation) needs a real socket. `pytest-httpx` only patches
`httpx.HTTPTransport` / `AsyncHTTPTransport` when a test requests the
`httpx_mock` fixture; the transport tests do not request it.

uvicorn writes its access log (`"GET /healthz HTTP/1.1" 200`, no headers) to
**stdout**, its error log to stderr (`uvicorn/config.py:92`). In `http` mode
stdout is not a protocol channel.

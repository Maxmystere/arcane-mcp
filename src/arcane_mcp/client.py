"""HTTP client helpers for Arcane API.

Targets Arcane **v3+** only (the project's 1.0.0 line dropped v2).

Arcane v3.0.0 renamed the multi-tenant routes from ``/api/environments/{env_id}``
to ``/api/agents/{env_id}`` (upstream PR #4731) — v3 serves no
``/api/environments`` alias at all — and moved resource *actions* off their
sub-paths onto a query parameter (``POST /containers/{id}?action=start``).

Lists paginate: every v3 collection returns 20 items by default with a
``pagination`` envelope, so :func:`paginate_all` walks the pages instead of
letting an agent silently see the first 20 of 35.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, ParamSpec
from urllib.parse import quote, unquote

import httpx
from dotenv import load_dotenv

from .budget import fit_to_budget

logger = logging.getLogger(__name__)

load_dotenv()

_P = ParamSpec("_P")

_client: httpx.AsyncClient | None = None


def get_client() -> httpx.AsyncClient | None:
    """Return a lazily-created AsyncClient for Arcane API, or None if not configured."""
    global _client
    if _client is None:
        base = os.environ.get("ARCANE_BASE_URL")
        key = os.environ.get("ARCANE_API_KEY")
        if not base or not key:
            logger.warning("Arcane client not configured: ARCANE_BASE_URL or ARCANE_API_KEY missing")
            return None
        # httpx defaults to 5 s for every phase, which is fine for a LAN and
        # lethal over the internet: a docker pull or image build that goes quiet
        # for five seconds raises ReadTimeout *after* the operation started.
        # ARCANE_HTTP_TIMEOUT (seconds) overrides the read phase.
        read_timeout = float(os.environ.get("ARCANE_HTTP_TIMEOUT", "120"))
        _client = httpx.AsyncClient(
            base_url=base.rstrip("/"),
            headers={"X-Api-Key": key},
            timeout=httpx.Timeout(connect=10.0, read=read_timeout, write=30.0, pool=10.0),
        )
        logger.info("Arcane client created for %s", base)
    return _client


def require_client() -> httpx.AsyncClient:
    client = get_client()
    if client is None:
        raise RuntimeError("ARCANE_BASE_URL and ARCANE_API_KEY must be set (and loaded) to use MCP tools.")
    return client


def _build_headers(agent_token: str | None = None) -> dict[str, str]:
    """Add X-Arcane-Agent-Token header if provided."""
    headers: dict[str, str] = {}
    if agent_token:
        headers["X-Arcane-Agent-Token"] = agent_token
    return headers


# ── Path building ──


class InvalidPathError(ValueError):
    """A value cannot be used as (part of) an Arcane API path.

    Raised *before* any HTTP request is made.  :func:`handle_api_errors` turns
    it into an ``{"error": ...}`` tool result.
    """


_MAX_DECODE_ROUNDS = 8
#: Longest ID/name accepted as one path segment.  Docker caps image references
#: well below this (255-char repository + 128-char tag + digest); the cap keeps
#: a runaway value out of the URL, the error text and the log.
MAX_SEGMENT_LENGTH = 1024
_ECHO_LIMIT = 80
_SEPARATORS = re.compile(r"[/\\]")
#: C0 controls, DEL, C1 controls, LINE/PARAGRAPH SEPARATOR.
_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f  ]")


def _shown(value: object) -> str:
    """``repr(value)`` cut to a bounded length, for error messages and the log.

    A rejected value comes from the model and can be arbitrarily large; echoing
    it whole would hand a 200 KB "name" straight back as a 200 KB error.
    """
    if not isinstance(value, str):
        value = repr(value)
        if len(value) <= _ECHO_LIMIT:
            return value
        return f"{value[:_ECHO_LIMIT]}... ({len(value)} chars)"
    if len(value) <= _ECHO_LIMIT:
        return repr(value)
    return f"{value[:_ECHO_LIMIT]!r}... ({len(value)} chars)"


def _decoded_problem(value: str, max_rounds: int) -> str | None:
    """Why ``value`` is unsafe in a path at some level of percent-decoding, or ``None``.

    Checked on the value as given and on every further ``unquote`` of it, so
    ``%2e%2e``, ``%252e%252e`` and ``%20..`` are judged like what they decode to.
    """
    decoded = value
    for _ in range(max_rounds):
        if _CONTROL_CHARS.search(decoded):
            return "control characters are not valid in an ID or name"
        if decoded != decoded.strip():
            return "an ID or name must not start or end with whitespace"
        # Parts are stripped before the comparison: " .." is not a dot segment
        # for us, but it is one for whoever trims it first (see encode_segment).
        if any(part.strip() in (".", "..") for part in _SEPARATORS.split(decoded)):
            return "'.' and '..' path parts (also percent-encoded) are not valid in an ID or name"
        further = unquote(decoded)
        if further == decoded:
            return None
        decoded = further
    return "too many layers of percent-encoding"


def encode_segment(segment: str) -> str:
    """Percent-encode one path segment, refusing anything that could change the route.

    IDs and names come from the model, so they are data, never path syntax:
    every character outside the RFC 3986 unreserved set is percent-encoded
    (``quote(segment, safe="")`` — ``/`` becomes ``%2F``, ``?`` becomes
    ``%3F``, ``%`` becomes ``%25``).

    Encoding alone does not neutralise dot segments — ``.`` and ``..`` consist
    of unreserved characters only, and httpx removes them while building the
    request (``/volumes/../containers/abc`` is sent as ``/containers/abc``).
    They are rejected outright, as are the empty string (it would collapse
    ``/volumes/{name}`` into the collection route) and any value that *becomes*
    ``.`` / ``..`` after percent-decoding (``%2e%2e``, ``%252e%252e``): such a
    value is never a legitimate Docker or Arcane identifier, and a proxy or
    router that decodes more than once would treat it as a dot segment.

    The same goes for a dot segment *inside* a value — ``../containers/abc``,
    ``a/../b``, ``..\\x``.  Encoding the slash keeps *our* request on the
    intended route, but Arcane decodes path parameters again (its Echo router
    runs with ``UnescapePathParamValues``) and hands the value to the Docker
    client, which builds its own URL with ``path.Join`` — so
    ``volumes/..%2Fcontainers%2Fabc`` would become ``/containers/abc`` one hop
    later.  A plain ``/`` is still allowed (and encoded as ``%2F``): image
    references such as ``ghcr.io/org/app:tag`` legitimately contain it.

    Whitespace around the value (or around a part of it) and control
    characters are refused for the same reason: the Docker client trims the ID
    (``strings.TrimSpace`` in moby's ``trimID``) *before* joining it, so
    ``" ../containers/abc"`` and ``"..\\n"`` are dot segments one hop later even
    though they are not dot segments here.  No Docker or Arcane identifier
    starts or ends with whitespace or contains a control character.  A space
    *inside* a name (``"a b"``) is still encoded and allowed.

    Values longer than :data:`MAX_SEGMENT_LENGTH` are refused, and error
    messages quote at most the first 80 characters of the offending value.
    """
    if not isinstance(segment, str):
        raise InvalidPathError(f"Invalid path segment {_shown(segment)}: expected a string, got {type(segment).__name__}.")
    if segment == "":
        raise InvalidPathError("Invalid path segment '': an ID or name must not be empty.")
    if len(segment) > MAX_SEGMENT_LENGTH:
        raise InvalidPathError(
            f"Invalid path segment {_shown(segment)}: an ID or name must not be longer than {MAX_SEGMENT_LENGTH} characters."
        )
    problem = _decoded_problem(segment, _MAX_DECODE_ROUNDS)
    if problem is not None:
        raise InvalidPathError(f"Invalid path segment {_shown(segment)}: {problem}.")
    return quote(segment, safe="")


def api_path(*segments: str) -> str:
    """Return ``/api/<seg>/<seg>/...`` for a route outside any environment.

    Every segment goes through :func:`encode_segment`.  Pass segments
    separately — ``api_path("events", event_id)`` — never pre-joined: a ``/``
    inside a segment is encoded as ``%2F``, so ``api_path("events/" + event_id)``
    yields a route that does not exist.
    """
    if not segments:
        raise InvalidPathError("api_path() needs at least one path segment.")
    return "/api/" + "/".join(encode_segment(s) for s in segments)


def agent_collection_path() -> str:
    """Return ``/api/agents``, the environment collection (it carries no ``env_id``)."""
    return api_path("agents")


def agent_path(env_id: str, *segments: str) -> str:
    """Return ``/api/agents/{env_id}/<seg>/...`` for an environment-scoped route.

    ``agent_path("0", "containers", container_id)`` ->
    ``/api/agents/0/containers/<encoded id>``.  ``env_id`` is a segment like any
    other (encoded, and rejected if empty or a dot segment).  With no further
    segments the result is the environment itself (``/api/agents/{env_id}``).
    See :func:`api_path` for the "never pre-join" rule.
    """
    return api_path("agents", env_id, *segments)


def _check_request_path(path: str) -> None:
    """Last line of defence for paths that did not come from the builders.

    A path that contains a query/fragment delimiter, an empty segment (``//host/x``
    is a network-path reference: httpx would read ``host`` as the authority and
    drop it from the path), a backslash or a dot segment would be rewritten by
    httpx (or re-read by the server) into a different route than the caller
    believes it is requesting.  Each segment is also held to the rules of
    :func:`encode_segment` at every level of percent-decoding.
    """
    if not path.startswith("/"):
        raise InvalidPathError(f"Invalid API path {_shown(path)}: must start with '/'.")
    if "?" in path or "#" in path:
        raise InvalidPathError(f"Invalid API path {_shown(path)}: pass query parameters via params=, not in the path.")
    if "\\" in path:
        raise InvalidPathError(f"Invalid API path {_shown(path)}: backslashes are not allowed.")
    for segment in path.split("/")[1:]:
        if segment == "":
            raise InvalidPathError(f"Invalid API path {_shown(path)}: empty path segments ('//', trailing '/') are not allowed.")
        # One round more than encode_segment: the segment here is already
        # encoded once, so a value the builder accepted needs one extra decode.
        problem = _decoded_problem(segment, _MAX_DECODE_ROUNDS + 1)
        if problem is not None:
            raise InvalidPathError(f"Invalid API path {_shown(path)}: {problem}.")


# ── Requests ──


def multipart_fields(fields: Mapping[str, Any]) -> dict[str, tuple[None, str]]:
    """Turn ``{name: value}`` into httpx ``files=`` entries for plain text form fields.

    ``(None, value)`` tuples carry no filename, so httpx encodes them as
    ``multipart/form-data`` text parts and generates the boundary itself (never
    set ``Content-Type`` by hand).
    """
    return {name: (None, str(value)) for name, value in fields.items()}


async def api_request(
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    files: Mapping[str, Any] | None = None,
    stream: bool = False,
    raw: bool = False,
    agent_token: str | None = None,
) -> Any:
    """Send one request to Arcane and return the parsed response body.

    This is the only place tools talk to the HTTP client.

    Parameters
    ----------
    method, path:
        HTTP method and an absolute API path built with :func:`agent_path`,
        :func:`agent_collection_path` or :func:`api_path`.
    params:
        Query parameters (never put them in ``path``).
    json:
        JSON request body.  ``None`` sends no body; ``{}`` sends ``{}``.
    files:
        ``multipart/form-data`` parts in httpx's ``files=`` format; see
        :func:`multipart_fields` for plain form fields.
    stream:
        The endpoint answers with newline-delimited JSON
        (``application/x-json-stream``); the result is
        :func:`parse_stream_response`'s dict instead of ``resp.json()``.
    raw:
        Return the :class:`httpx.Response` itself **without**
        ``raise_for_status()`` — for the rare caller whose answer is the status
        code or headers (``HEAD /system/health``).
    agent_token:
        Sent as ``X-Arcane-Agent-Token`` when set.  (Scheduled for removal: the
        manager injects the environment's token itself.)

    Raises
    ------
    InvalidPathError
        ``path`` is malformed; no request was made.
    RuntimeError
        The client is not configured.
    httpx.HTTPStatusError
        Arcane answered 4xx/5xx (not raised when ``raw=True``).
    httpx.HTTPError, ValueError
        Transport failure, or a 2xx body that is not JSON.

    Tools do not catch these themselves: decorate the tool with
    :func:`handle_api_errors`, which converts them into the
    ``{"error", "status_code", "detail"}`` result shape (or call
    :func:`error_result` where extra work is needed on failure).
    """
    _check_request_path(path)
    client = require_client()
    kwargs: dict[str, Any] = {"headers": _build_headers(agent_token)}
    if params is not None:
        kwargs["params"] = params
    if json is not None:
        kwargs["json"] = json
    if files is not None:
        kwargs["files"] = files
    resp = await client.request(method.upper(), path, **kwargs)
    if raw:
        return resp
    resp.raise_for_status()
    if stream:
        return parse_stream_response(resp)
    return resp.json()


class ToolResultError(Exception):
    """An expected failure that already knows the tool result it should become.

    Raised by helpers below the tool function (project resolution, argument
    checks) so that the tool stops *before* sending anything else;
    :func:`error_result` returns ``result`` unchanged.  ``result`` must contain
    an ``"error"`` key.
    """

    def __init__(self, result: Mapping[str, Any]) -> None:
        super().__init__(str(result.get("error", "tool error")))
        self.result: dict[str, Any] = dict(result)


def error_result(exc: Exception) -> dict[str, Any]:
    """Convert an exception from :func:`api_request` (or path building) into a tool result.

    * :class:`ToolResultError` -> its ``result`` (``{"error": ..., ...}``)
    * HTTP 4xx/5xx -> ``{"error": str(exc), "status_code": int, "detail": <body text>}``
    * anything else -> ``{"error": str(exc)}``
    """
    if isinstance(exc, ToolResultError):
        return dict(exc.result)
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        logger.warning("HTTP %s on %s: %s", resp.status_code, exc.request.url.raw_path.decode("ascii", "replace"), resp.text)
        return {"error": str(exc), "status_code": resp.status_code, "detail": resp.text}
    if isinstance(exc, InvalidPathError):
        logger.warning("Refused request: %s", exc)
        return {"error": str(exc)}
    logger.error("Unexpected error: %s", exc, exc_info=exc)
    return {"error": str(exc)}


def handle_api_errors(fn: Callable[_P, Awaitable[Any]]) -> Callable[_P, Awaitable[Any]]:
    """Decorator for tool functions: return :func:`error_result` instead of raising.

    Apply it directly under ``@mcp.tool()``::

        @mcp.tool()
        @handle_api_errors
        async def get_project(project_id: str, env_id: str = "0") -> Any:
            return await api_request("GET", agent_path(env_id, "projects", project_id))

    It covers the whole tool body, so a rejected path segment
    (:class:`InvalidPathError`), a missing configuration, an HTTP error status
    and a transport failure all come back to the agent as an ``{"error": ...}``
    result.  ``functools.wraps`` keeps the signature FastMCP derives the tool
    schema from.

    The result — success or error — then passes through
    :func:`arcane_mcp.budget.fit_to_budget`, so no decorated tool can return
    more than ``ARCANE_MCP_MAX_RESPONSE_CHARS`` characters.
    """

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
        try:
            result = await fn(*args, **kwargs)
        except Exception as exc:
            result = error_result(exc)
        return fit_to_budget(result)

    return wrapper


async def try_api_request(method: str, path: str, **kwargs: Any) -> tuple[Any, dict[str, Any] | None]:
    """:func:`api_request` for an *optional* step: ``(body, None)`` or ``(None, error result)``.

    For tools that enrich a result with a second call and must say so when
    that call fails instead of failing as a whole (``get_updater_status``'s
    schedule lookup).  Tool modules contain no ``try`` blocks; this is the
    sanctioned way to tolerate a failure.
    """
    try:
        return await api_request(method, path, **kwargs), None
    except Exception as exc:
        return None, error_result(exc)


def parse_stream_response(resp: httpx.Response) -> dict[str, Any]:
    """Parse an Arcane action stream into one plain result dict.

    Why this exists: several Arcane action endpoints do **not** answer with a
    single JSON document.  Project build/redeploy/pull, image pull/build,
    volume backup creation and system upgrade stream newline-delimited JSON
    with ``Content-Type: application/x-json-stream``::

        {"activityId":"9e2733ae-...","type":"activity"}
        {"log":"#1 [internal] load remote build context"}
        {"log":"#1 CACHED"}
        {"log":""}
        {"done":true}

    ``httpx.Response.json()`` (and thus every ``return resp.json()`` call
    site) raises ``JSONDecodeError: Extra data: line 2 column 1`` on that
    body even when the operation succeeded server-side.  This helper turns the
    stream into a dict so the tools keep their normal success/error shape.

    Semantics:

    * blank lines are skipped;
    * ``{"log": ...}`` records are collected into ``logs`` verbatim — an empty
      log line is kept, it is part of the build output;
    * the first ``activityId`` found becomes the result's ``activityId``;
    * a ``{"done": true}`` record sets ``"done": True``;
    * an event with a truthy ``error`` sets ``success`` to ``False`` and
      surfaces that error under ``"error"``;
    * a line that is not valid JSON (or is valid JSON but not an object) is
      appended to ``logs`` verbatim instead of raising: one malformed line
      must not lose the rest of the stream.

    ``logs`` is never truncated here.  These are build logs and callers keep
    the full list — the caller's model decides what is worth reading.
    """
    result: dict[str, Any] = {"success": True, "logs": []}
    logs: list[Any] = result["logs"]

    for raw_line in resp.text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            logs.append(raw_line)
            continue

        if not isinstance(record, dict):
            logs.append(raw_line)
            continue

        if "activityId" in record and "activityId" not in result:
            result["activityId"] = record["activityId"]
        if record.get("done") is True:
            result["done"] = True
        if record.get("error"):
            result["success"] = False
            result["error"] = record["error"]
        if "log" in record:
            logs.append(record["log"])

    return result


async def paginate_all(
    path: str,
    params: dict[str, Any] | None = None,
    agent_token: str | None = None,
    page_size: int = 100,
    max_items: int = 5000,
) -> dict[str, Any]:
    """Fetch every page of a v3 collection and return one merged envelope.

    v3 returns 20 items by default with ``{"data": [...], "pagination":
    {"hasNextPage": bool, ...}}``. An agent asking "list my projects" means all
    of them, not the first 20 and no way to ask for more — the tools take no
    paging arguments, so paging is done here.

    The returned envelope keeps the server's shape with ``data`` replaced by the
    accumulated items. ``max_items`` is a guard against a runaway loop, not a
    limit anyone should normalise to.

    ``agent_token`` is forwarded as ``X-Arcane-Agent-Token`` — same as the
    non-paginated path, so a remote agent's list is not silently empty.
    """
    collected: list[Any] = []
    envelope: dict[str, Any] = {}
    start = 0

    while True:
        query = dict(params or {})
        query["start"] = start
        query["limit"] = page_size
        body = await api_request("GET", path, params=query, agent_token=agent_token)
        envelope = body if isinstance(body, dict) else {"data": body}
        page = envelope.get("data") or []
        if not isinstance(page, list):
            return envelope

        collected.extend(page)
        pagination = envelope.get("pagination") or {}
        if not pagination.get("hasNextPage") or not page or len(collected) >= max_items:
            break
        start += len(page)

    envelope["data"] = collected
    if isinstance(envelope.get("pagination"), dict):
        envelope["pagination"] = {
            **envelope["pagination"],
            "totalItems": len(collected),
        }
    return envelope

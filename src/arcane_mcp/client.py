"""HTTP client helpers for Arcane API.

Targets Arcane **v3+** only (the project's 1.0.0 line dropped v2).

Arcane v3.0.0 renamed the multi-tenant routes from ``/api/environments/{env_id}``
to ``/api/agents/{env_id}`` (upstream PR #4731) — v3 serves no
``/api/environments`` alias at all — and moved resource *actions* off their
sub-paths onto a query parameter (``POST /containers/{id}?action=start``).

Lists paginate: every v3 collection returns 20 items by default with a
``pagination`` envelope.  List tools go through
:func:`arcane_mcp.listing.fetch_list`, which pages up to the caller's ``limit``
and always reports ``total`` / ``has_more``.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import traceback
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from typing import Any, ParamSpec
from urllib.parse import quote, unquote

import httpx
from dotenv import load_dotenv
from fastmcp.exceptions import ToolError

from .audit import redact_inline, redact_text, remember_sent_secrets, sent_secrets_scope
from .budget import fit_error_text, fit_to_budget
from .secretfile import SecretError, read_secret

logger = logging.getLogger(__name__)

load_dotenv()

_P = ParamSpec("_P")

_client: httpx.AsyncClient | None = None

#: The API key: this variable holds it, or ``ARCANE_API_KEY_FILE`` names a file that does.
API_KEY_VAR = "ARCANE_API_KEY"


class NotConfiguredError(RuntimeError):
    """``ARCANE_BASE_URL`` / ``ARCANE_API_KEY`` (or ``ARCANE_API_KEY_FILE``) are missing or unusable; no request can be sent."""


def check_api_key_config() -> None:
    """Raise :class:`SecretError` for an API key configuration that can never work (``arcane_mcp.server`` calls it at start).

    A missing key is not an error here — that is reported by the first tool
    call, as before — but a key file that is named and cannot be read, or a key
    given twice, stops the server instead of failing every call later.
    """
    read_secret(API_KEY_VAR)


def require_client() -> httpx.AsyncClient:
    """The lazily created client for the Arcane API; :class:`NotConfiguredError` when it is not configured."""
    global _client
    if _client is None:
        base = os.environ.get("ARCANE_BASE_URL")
        try:
            key = read_secret(API_KEY_VAR)  # ARCANE_API_KEY, or the file ARCANE_API_KEY_FILE names
        except SecretError as exc:
            raise NotConfiguredError(f"The Arcane client is not configured: {exc}") from None
        if not base or not key:
            logger.warning("Arcane client not configured: ARCANE_BASE_URL or ARCANE_API_KEY / ARCANE_API_KEY_FILE missing")
            raise NotConfiguredError("The Arcane client is not configured: ARCANE_BASE_URL and ARCANE_API_KEY are not both set.")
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


# ── Path building ──


class InvalidPathError(ValueError):
    """A value cannot be used as (part of) an Arcane API path.

    Raised *before* any HTTP request is made.  :func:`handle_api_errors` turns
    it into an MCP error.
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
    text = value if isinstance(value, str) else repr(value)
    shown = text[:_ECHO_LIMIT]
    if isinstance(value, str):
        shown = repr(shown)
    return shown if len(text) <= _ECHO_LIMIT else f"{shown}... ({len(text)} chars)"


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


# ── Default environment ──

#: The one environment variable that names the environment a tool acts on when
#: the caller gives no ``env_id``.
DEFAULT_ENV_VAR = "ARCANE_MCP_DEFAULT_ENV"
#: Arcane's ID of the local Docker host.
LOCAL_ENV_ID = "0"


class DefaultEnvironmentError(ValueError):
    """``ARCANE_MCP_DEFAULT_ENV`` is not usable as an environment ID; the server does not start."""


def read_default_env_id(environ: Mapping[str, str] | None = None) -> str:
    """The configured default ``env_id``: ``ARCANE_MCP_DEFAULT_ENV``, or ``"0"`` (the local host) when unset or empty.

    The value becomes a path segment of every request that names no
    environment, so it is held to :func:`encode_segment`'s rules — and a bad
    one raises here, at import, instead of failing every later tool call.
    """
    value = (os.environ if environ is None else environ).get(DEFAULT_ENV_VAR, "")
    if value == "":
        return LOCAL_ENV_ID
    try:
        encode_segment(value)
    except InvalidPathError as exc:
        reason = str(exc).rpartition(": ")[2]
        raise DefaultEnvironmentError(
            f"{DEFAULT_ENV_VAR}={_shown(value)} is not a valid environment ID: {reason} "
            f'Use an ID from list_environments, or unset it for the local host ("{LOCAL_ENV_ID}").'
        ) from None
    return value


#: The default of every tool's ``env_id`` argument (and what its schema shows).
#: Read once, here, when the package is imported — after ``load_dotenv()``.
DEFAULT_ENV_ID: str = read_default_env_id()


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


SAFE_METHODS = frozenset({"GET", "HEAD"})

#: The changing requests (anything but GET / HEAD) the current tool call has
#: handed to the HTTP client, as request lines.  ``safety.tool`` installs a list
#: per call of a write tool and audits what an ungated tool sent.
sent_changes: ContextVar[list[str] | None] = ContextVar("arcane_mcp_sent_changes", default=None)


def request_line(method: str, path: str, params: Mapping[str, Any] | None = None) -> str:
    """``POST /api/agents/0/containers/web?action=restart`` — for humans and the audit log; never the body."""
    query = "&".join(f"{key}={value}" for key, value in (params or {}).items() if value is not None)
    return f"{method.upper()} {path}" + (f"?{query}" if query else "")


async def api_request(
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    files: Mapping[str, Any] | None = None,
    stream: bool = False,
    raw: bool = False,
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

    Raises
    ------
    InvalidPathError
        ``path`` is malformed; no request was made.
    NotConfiguredError
        The client is not configured.
    httpx.HTTPStatusError
        Arcane answered 4xx/5xx (not raised when ``raw=True``).
    httpx.HTTPError, ValueError
        Transport failure, or a 2xx body that is not JSON.
    ToolFailure
        ``stream=True`` and the action stream reported an error or ended
        without ``{"done": true}``; ``failure.result`` is the parsed stream.

    Tools do not catch these: ``@tool(mcp)`` (:func:`handle_api_errors`) turns
    each into an MCP error with a short text.  The request is sent **once** —
    nothing here retries, because a repeated POST / DELETE can apply twice.
    """
    _check_request_path(path)
    client = require_client()
    changes = sent_changes.get()
    if changes is not None and method.upper() not in SAFE_METHODS:
        changes.append(request_line(method, path, params))
    # No per-request headers: the one credential (``X-Api-Key``) is set on the
    # client from the environment, so nothing a caller passes can add or
    # replace a header.  Arcane attaches a remote agent's token itself.
    kwargs: dict[str, Any] = {}
    if params is not None:
        kwargs["params"] = params
    if json is not None:
        kwargs["json"] = json
        remember_sent_secrets(json)  # so that an answer quoting one back is cleaned (error text, log, audit entry)
    if files is not None:
        kwargs["files"] = files
    resp = await client.request(method.upper(), path, **kwargs)
    if raw:
        return resp
    resp.raise_for_status()
    if stream:
        result = parse_stream_response(resp)
        if not result.get("success"):
            raise stream_failure(method.upper(), path, result)
        return result
    return resp.json()


async def api_download(path: str, consume: Callable[[bytes], None]) -> None:
    """``GET`` a file download and hand its body to ``consume`` chunk by chunk.

    For the one kind of answer that must never be held as a whole: Arcane
    serves a container's log as ``application/octet-stream`` of any length
    (``GET .../containers/{id}/logs/download``).  The body is read as it
    arrives and nothing is kept here; ``consume`` decides what to remember and
    may raise to stop the download (the connection is closed).  Paths are
    checked as in :func:`api_request`; a 4xx / 5xx answer is read (it is
    Arcane's short problem document) and raised as ``httpx.HTTPStatusError``.
    Sent once, like every request.
    """
    _check_request_path(path)
    client = require_client()
    async with client.stream("GET", path) as resp:
        if resp.is_error:
            await resp.aread()  # so that the failure can quote Arcane's text
        resp.raise_for_status()
        async for chunk in resp.aiter_bytes():
            consume(chunk)


_STREAM_TAIL_LINES = 5


def stream_failure(method: str, path: str, result: Mapping[str, Any]) -> ToolFailure:
    """The failure for an action stream that reported an error or was cut off (see :func:`parse_stream_response`)."""
    logs = [str(line) for line in result.get("logs") or [] if str(line).strip()]
    # Build logs echo what a Dockerfile runs: redact each line before it is cut (a cut URL hides its "@").
    tail = " | ".join(_clip(redact_inline(line), 160) for line in logs[-_STREAM_TAIL_LINES:])
    activity = f" Activity {result['activityId']}." if result.get("activityId") else ""
    if result.get("incomplete"):
        message = f"{method} {path}: {STREAM_INCOMPLETE}{activity}"
        hint = None
    else:
        reason = _clip(redact_inline(str(result.get("error") or "no reason given")), 300)
        message = f"{method} {path}: Arcane reported that the action failed: {reason}.{activity}"
        hint = "The action ran and did not complete; do not assume a partial result. get_activity shows the full log."
    if tail:
        message += f" Last log lines: {tail}"
    return ToolFailure(message, hint=hint, result=result)


# ── Failures ──

#: Longest error text a tool call returns (also bounded by the response budget).
MAX_ERROR_CHARS = 1500
_MAX_UPSTREAM_TEXT = 300
_MAX_FIELD_ERRORS = 5


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


class ToolFailure(ToolError):  # noqa: N818 — a failed call, named for what the client sees
    """A failed tool call: becomes an MCP error result (``isError: true``) with a short text.

    FastMCP passes a :class:`fastmcp.exceptions.ToolError` through unchanged;
    the MCP layer turns it into ``CallToolResult(isError=True, content=[text])``.
    ``str(failure)`` is that text: the message, the candidates (project
    resolution) and one hint line.  The parts stay available as attributes for
    callers that decide on them (``status_code == 404``).

    Raise it from helpers below the tool function (project resolution,
    argument checks) so the tool stops *before* it sends anything else.

    Parameters
    ----------
    message:
        What failed, in one or two sentences.
    status_code:
        The HTTP status Arcane answered with, if any.
    hint:
        One line telling the model what to do next.
    candidates:
        Compact records to choose from (``[{id, name, ...}]``).
    result:
        The partial result of the failed step (a stream's parsed log), for
        workflows that report on it; never sent to the client by itself.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        hint: str | None = None,
        candidates: list[dict[str, Any]] | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.hint = hint
        self.candidates: list[dict[str, Any]] = list(candidates or [])
        self.result: dict[str, Any] | None = dict(result) if result is not None else None
        #: ``"<tool> failed: "`` — set once by :func:`handle_api_errors`.
        self.prefix = ""
        super().__init__(message)

    def __str__(self) -> str:
        """The error text: ``<prefix><message> Candidates: ... Hint: ...``, at most :data:`MAX_ERROR_CHARS`.

        An error text is not a tool *result*, so the result mask never sees it:
        the message and the candidates are redacted here
        (:func:`arcane_mcp.audit.redact_inline`), whoever built them.
        """
        parts = [self.prefix + redact_inline(self.message.strip())]
        if self.candidates:
            parts.append(redact_inline("Candidates: " + "; ".join(_candidate_text(c) for c in self.candidates) + "."))
        if self.hint:
            parts.append("Hint: " + self.hint.strip())
        return fit_error_text(" ".join(parts), MAX_ERROR_CHARS)

    def with_prefix(self, prefix: str) -> ToolFailure:
        """Name the tool that failed (kept if a prefix is already set); returns ``self``."""
        if not self.prefix:
            self.prefix = prefix
        return self


def _candidate_text(candidate: Mapping[str, Any]) -> str:
    """``name (id <id>, <status>)`` — enough to pick one and call again."""
    name = candidate.get("name") or candidate.get("id") or "?"
    details = [f"id {candidate['id']}"] if candidate.get("id") and candidate.get("name") else []
    if candidate.get("status"):
        details.append(str(candidate["status"]))
    details += [f"{key} {candidate[key]}" for key in ("composeName", "dirName", "discoveredRef") if candidate.get(key)]
    return f"{name} ({', '.join(details)})" if details else str(name)


#: One line per HTTP status: what the model should do next.
STATUS_HINTS: dict[int, str] = {
    400: "Arcane rejected the arguments; correct them as the message says. Retrying unchanged will fail again.",
    401: "Arcane did not accept the API key; ARCANE_API_KEY in the server's environment is wrong or revoked. Retrying will not help.",
    # Arcane also answers 403 for a file it does not serve and a directory it cannot write (seen on v3.4.2).
    403: "Arcane refused, for the reason in the message; if it names none, the API key is not allowed to do this "
    "(role or environment access). Retrying unchanged will not help.",
    404: "No such resource or route in this environment: check the ID or name with the matching list_* tool "
    "(find_project for projects) and check env_id.",
    409: "This conflicts with the resource's current state (already running, in use, name taken); inspect the resource, then decide.",
    422: "Arcane rejected the arguments; correct the fields named in the message. Retrying unchanged will fail again.",
    429: "Arcane is rate limiting; wait before calling again.",
}
_HINT_5XX = (
    "Arcane or Docker failed on its side. For a read, retry later; after a change, check the resource's state "
    "(inspect / list_activities) before repeating it."
)
_HINT_UNKNOWN_OUTCOME = "The request may have been applied anyway: check the resource's state before repeating it."


def _upstream_text(resp: httpx.Response) -> str:
    """Arcane's own error text from a failed response, short.

    Arcane (Huma) answers RFC 9457 problem documents — ``{"title", "status",
    "detail", "errors": [{"message", "location", "value"}]}`` — and its
    handlers ``{"success": false, "error": "..."}``; anything else (a proxy's
    HTML page) is quoted as text.
    """
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return _clip(redact_inline(resp.text), _MAX_UPSTREAM_TEXT)
    data = body.get("data")
    nested_message = data.get("message") if isinstance(data, dict) else None
    main = next(
        (str(body[key]) for key in ("detail", "error", "message", "title") if isinstance(body.get(key), str) and body[key].strip()),
        str(nested_message) if isinstance(nested_message, str) else "",
    )
    fields: list[str] = []
    errors = body.get("errors")
    for item in errors[:_MAX_FIELD_ERRORS] if isinstance(errors, list) else []:
        if isinstance(item, dict) and item.get("message"):
            where = f"{item['location']}: " if item.get("location") else ""
            fields.append(f"{where}{item['message']}")
        elif isinstance(item, str):
            fields.append(item)
    text = main
    if fields:
        text = f"{main} ({'; '.join(fields)})" if main else "; ".join(fields)
    return _clip(redact_inline(text or resp.text), _MAX_UPSTREAM_TEXT)  # redacted before it is cut


def _request_label(exc: httpx.HTTPError) -> tuple[str, str]:
    """``("POST", "/api/agents/0/...")`` of the request behind ``exc`` — path only, never the query or a header."""
    try:
        request = exc.request
    except RuntimeError:
        return "", "the request"
    # raw_path is what was sent (still percent-encoded); the query string is cut off.
    return request.method, _clip(request.url.raw_path.split(b"?", 1)[0].decode("ascii", "replace"), 200)


def describe_failure(exc: BaseException) -> ToolFailure:
    """Turn anything a tool can raise into a :class:`ToolFailure`.

    * :class:`ToolFailure` -> itself;
    * HTTP 4xx/5xx -> ``"<METHOD> <path> failed: HTTP <status>: <Arcane's error text>"`` plus the hint for that status;
    * timeout / connection / other transport error -> what was attempted and
      whether the request can have been applied (a change is **never** retried
      here: the model is told to look first);
    * :class:`NotConfiguredError`, :class:`InvalidPathError`, ``ValueError``
      (argument checks) -> their message;
    * anything else -> ``"<ExceptionType>: <message>"``.

    Nothing from request headers or the query string goes into the text.
    """
    if isinstance(exc, ToolFailure):
        return exc
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        method, path = _request_label(exc)
        logger.warning("HTTP %s on %s %s: %s", resp.status_code, method, path, _clip(redact_text(resp.text), 500))
        upstream = _upstream_text(resp)
        message = f"{method} {path} failed: HTTP {resp.status_code}" + (f": {upstream}" if upstream else f" {resp.reason_phrase}".rstrip())
        hint = STATUS_HINTS.get(resp.status_code) or (_HINT_5XX if resp.status_code >= 500 else None)
        return ToolFailure(message + ("" if message.endswith(".") else "."), status_code=resp.status_code, hint=hint)
    if isinstance(exc, httpx.HTTPError):
        method, path = _request_label(exc)
        changes = method not in ("", "GET", "HEAD")
        logger.warning("%s on %s %s: %s", type(exc).__name__, method, path, redact_inline(str(exc)))
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            return ToolFailure(
                f"{method} {path} failed: could not connect to Arcane ({type(exc).__name__}); nothing was sent.",
                hint="Check that Arcane is running and that ARCANE_BASE_URL in the server's environment points at it.",
            )
        if isinstance(exc, httpx.TimeoutException):
            return ToolFailure(
                f"{method} {path} timed out ({type(exc).__name__}): Arcane did not answer in time.",
                hint=_HINT_UNKNOWN_OUTCOME
                if changes
                else "Retry, narrow the request, or raise ARCANE_HTTP_TIMEOUT (seconds) in the server's environment.",
            )
        return ToolFailure(
            f"{method} {path} failed: {type(exc).__name__}: {_clip(redact_inline(str(exc)), _MAX_UPSTREAM_TEXT)}.",
            hint=_HINT_UNKNOWN_OUTCOME if changes else "Check the connection to Arcane (ARCANE_BASE_URL), then retry.",
        )
    if isinstance(exc, NotConfiguredError):
        return ToolFailure(str(exc), hint="Set ARCANE_BASE_URL and ARCANE_API_KEY in the MCP server's environment and restart it.")
    if isinstance(exc, InvalidPathError):
        logger.warning("Refused request: %s", exc)
        return ToolFailure(str(exc), hint="Nothing was sent. Pass the ID or name exactly as a list tool shows it.")
    if isinstance(exc, json.JSONDecodeError):
        return ToolFailure(
            "Arcane answered with a body that is not JSON.",
            hint="Check that ARCANE_BASE_URL points at the Arcane API and not at a proxy or login page.",
        )
    if isinstance(exc, ValueError):
        return ToolFailure(_clip(str(exc), MAX_ERROR_CHARS) or type(exc).__name__)
    # The frames, not ``exc_info``: a rendered traceback repeats the exception's message unredacted.
    frames = "".join(traceback.format_tb(exc.__traceback__))
    logger.error("Unexpected error: %s: %s\n%s", type(exc).__name__, redact_inline(str(exc)), frames)
    return ToolFailure(f"{type(exc).__name__}: {_clip(redact_inline(str(exc)), _MAX_UPSTREAM_TEXT)}")


def handle_api_errors(fn: Callable[_P, Awaitable[Any]]) -> Callable[_P, Awaitable[Any]]:
    """Wrap a tool function: bounded results, and failures as MCP errors.

    Applied by :func:`arcane_mcp.safety.tool` — tool modules do not use it
    directly.  It covers the whole tool body:

    * a result passes through :func:`arcane_mcp.budget.fit_to_budget`, so no
      tool returns more than ``ARCANE_MCP_MAX_RESPONSE_CHARS`` characters;
    * **any** exception — a rejected path segment, a missing configuration, an
      HTTP error status, a transport failure, a failed stream, an unresolved
      project — is re-raised as a :class:`ToolFailure` whose text starts with
      ``"<tool> failed: "``.  The client receives ``isError: true`` and that
      text, never a result that merely contains an ``error`` key.

    ``functools.wraps`` keeps the signature FastMCP derives the tool schema from.
    """

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
        with sent_secrets_scope():  # credentials this call sends are known by value until it ends
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                raise describe_failure(exc).with_prefix(f"{fn.__name__} failed: ") from exc
            return fit_to_budget(result)

    return wrapper


async def try_api_request(method: str, path: str, **kwargs: Any) -> tuple[Any, ToolFailure | None]:
    """:func:`api_request` for an *optional* step: ``(body, None)`` or ``(None, failure)``.

    For tools that enrich a result with a second call and must say so when
    that call fails instead of failing as a whole (``get_updater_status``'s
    schedule lookup), and for workflows that report each step.  Tool modules
    contain no ``try`` blocks; this is the sanctioned way to tolerate a failure.
    ``failure.message`` / ``.status_code`` / ``.result`` describe it.
    """
    try:
        return await api_request(method, path, **kwargs), None
    except Exception as exc:
        return None, describe_failure(exc)


#: ``error`` of a stream result that ended without ``{"done": true}`` or ``{"error": ...}``.
STREAM_INCOMPLETE = (
    'The action stream ended without {"done": true} or an error line (connection cut, empty or non-stream response): '
    "the outcome is unknown. Check the resource's state or its activity before retrying."
)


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
    * a stream ends with exactly one of those two (``docs/api-notes.md`` §2).
      A body with neither — cut off by a proxy, empty, an HTML error page
      served with status 200 — is **not** a success: the result is
      ``"success": False, "incomplete": True`` with an ``error`` that says the
      outcome is unknown.  The one exception is a body that is a single JSON
      object carrying ``success`` (Arcane's plain ``{"success", "data"}``
      envelope from an endpoint that does not stream): its ``success`` is used;
    * a line that is not valid JSON (or is valid JSON but not an object) is
      appended to ``logs`` verbatim instead of raising: one malformed line
      must not lose the rest of the stream.

    ``logs`` is never truncated here.  These are build logs and callers keep
    the full list — the caller's model decides what is worth reading.
    """
    result: dict[str, Any] = {"success": True, "logs": []}
    logs: list[Any] = result["logs"]
    records: list[dict[str, Any]] = []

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

        records.append(record)
        if "activityId" in record and "activityId" not in result:
            result["activityId"] = record["activityId"]
        if record.get("done") is True:
            result["done"] = True
        if record.get("error"):
            result["success"] = False
            result["error"] = record["error"]
        if "log" in record:
            logs.append(record["log"])

    if result.get("done") is not True and "error" not in result:
        if len(records) == 1 and not logs and isinstance(records[0].get("success"), bool):
            result["success"] = records[0]["success"]  # a plain JSON envelope, not a stream
        else:
            result["success"] = False
            result["incomplete"] = True
            result["error"] = STREAM_INCOMPLETE
    return result

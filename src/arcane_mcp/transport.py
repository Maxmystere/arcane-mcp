"""Transports: stdio (default) or Streamable HTTP behind a bearer token and an allowed-Host check.

``ARCANE_MCP_TRANSPORT`` = ``stdio`` | ``http``.  Over HTTP the server is a
network service that can stop, redeploy and remove things, so nothing of it is
reachable without the token:

* :class:`HTTPGuard` is a plain ASGI middleware in front of the **whole**
  application — the MCP endpoint, ``/healthz`` and every path that does not
  exist.  It refuses a request whose ``Host`` is not on the allowlist (421:
  DNS-rebinding protection), whose ``Origin`` — when a browser sent one —
  names another host (403), or that does not carry the bearer token (401 with
  ``WWW-Authenticate``).
* :class:`GuardedFastMCP` puts the guard into every HTTP application FastMCP
  builds from the server (``http_app``), not only into the one :func:`run`
  starts — ``fastmcp run server.py --transport http`` gets it too, and fails
  when no token is configured.  There is no unauthenticated HTTP mode.

FastMCP 3.3.1 has its own ``auth=`` providers (OAuth, JWT, a static token
table for development); they add discovery routes and scopes this server has
no use for, and FastMCP does not hand the MCP SDK's
``TransportSecuritySettings`` (its Host / Origin check) to the session
manager.  One small middleware does both and covers custom routes as well —
see ``docs/fastmcp-notes.md`` §8.

The token is never logged, returned or put into an error text.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp.server.http import StarletteWithLifespan
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .safety import ConfigurationError
from .secretfile import SecretError, read_secret

logger = logging.getLogger(__name__)

TRANSPORT_ENV_VAR = "ARCANE_MCP_TRANSPORT"
HOST_ENV_VAR = "ARCANE_MCP_HTTP_HOST"
PORT_ENV_VAR = "ARCANE_MCP_HTTP_PORT"
#: The bearer token: this variable holds it, or ``ARCANE_MCP_HTTP_TOKEN_FILE`` names a file that does.
TOKEN_ENV_VAR = "ARCANE_MCP_HTTP_TOKEN"
ALLOWED_HOSTS_ENV_VAR = "ARCANE_MCP_HTTP_ALLOWED_HOSTS"

TRANSPORTS = ("stdio", "http")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
#: The Streamable HTTP endpoint.  Fixed: one thing less to get wrong in two configurations.
MCP_PATH = "/mcp"
#: Liveness check; needs the same bearer token as everything else.
HEALTH_PATH = "/healthz"
#: A shorter token is a typo or a placeholder, not a secret (``openssl rand -hex 32`` gives 64 characters).
MIN_TOKEN_LENGTH = 16
#: Always accepted as ``Host``, on any port: a health check inside the container, a local client.
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")
#: Bind addresses that are not a name a client can send as ``Host``.
_WILDCARD_BINDS = frozenset({"", "0.0.0.0", "::", "[::]"})
_REALM = "arcane-mcp"


@dataclass(frozen=True)
class HostRule:
    """One allowed ``Host``: a host name or address, and a port when only that port is allowed."""

    host: str
    port: int | None = None

    def matches(self, host: str, port: int | None) -> bool:
        return self.host == host and (self.port is None or self.port == port)

    def __str__(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"


def parse_authority(value: str) -> tuple[str, int | None] | None:
    """Split ``host``, ``host:port``, ``[v6]`` or ``[v6]:port`` (lower-cased); ``None`` for anything else.

    Used for the allowlist entries and for the ``Host`` header alike, so both
    are read the same way.  Strict on purpose: no user info, path, wildcard,
    whitespace or unbracketed IPv6 address.
    """
    text = value.strip().lower()
    if not text or len(text) > 255 or any(ch.isspace() or ch in "/\\@?#*," or ord(ch) < 0x21 or ord(ch) > 0x7E for ch in text):
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 2:
            return None
        host, rest = text[: end + 1], text[end + 1 :]
        if any(ch not in "0123456789abcdef:." for ch in host[1:-1]):
            return None
        if rest and not rest.startswith(":"):
            return None
        port_text = rest[1:] if rest else None
    else:
        host, sep, tail = text.partition(":")
        if ":" in tail or "[" in host or "]" in text:  # an IPv6 address without brackets, or stray brackets
            return None
        port_text = tail if sep else None
    if not host:
        return None
    if port_text is None:
        return host, None
    if not (port_text.isascii() and port_text.isdigit()) or len(port_text) > 5 or not 0 < int(port_text) < 65536:
        return None
    return host, int(port_text)


@dataclass(frozen=True)
class HTTPSettings:
    """Everything the HTTP transport needs; reading it validates it (:func:`read_http_settings`)."""

    host: str
    port: int
    token: str = field(repr=False)  # never in a log line, a traceback's locals repr or an error text
    allowed_hosts: tuple[HostRule, ...]

    def describe(self) -> str:
        """For the startup line: where it listens and which hosts it answers to — not the token."""
        hosts = ", ".join(str(rule) for rule in self.allowed_hosts)
        return f"http on {self.host}:{self.port}{MCP_PATH} (bearer token required; allowed hosts: {hosts})"


def read_transport(environ: Mapping[str, str] | None = None) -> Literal["stdio", "http"]:
    """``ARCANE_MCP_TRANSPORT`` (unset or empty: ``stdio``); any other value than the two raises."""
    raw = (os.environ if environ is None else environ).get(TRANSPORT_ENV_VAR, "").strip().lower()
    if raw in ("", "stdio"):
        return "stdio"
    if raw == "http":
        return "http"
    raise ConfigurationError(f"{TRANSPORT_ENV_VAR}={raw[:40]!r} is not a transport; use one of: {', '.join(TRANSPORTS)}.")


def _bracketed(host: str) -> str:
    """A bind address as it appears in a ``Host`` header (``::1`` -> ``[::1]``)."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def read_http_settings(environ: Mapping[str, str] | None = None) -> HTTPSettings:
    """The HTTP settings from the environment.  Fails closed: no usable token, no HTTP server.

    Raises :class:`~arcane_mcp.safety.ConfigurationError` for a missing or
    weak token, an unusable token file, a bad port, bind host or allowlist
    entry.  No message contains the token.
    """
    env = os.environ if environ is None else environ

    try:
        token = read_secret(TOKEN_ENV_VAR, env)
    except SecretError as exc:
        raise ConfigurationError(str(exc)) from None
    if token is None:
        raise ConfigurationError(
            f"The HTTP transport needs a bearer token: set {TOKEN_ENV_VAR} or {TOKEN_ENV_VAR}_FILE "
            "(for example the output of `openssl rand -hex 32`). There is no unauthenticated HTTP mode."
        )
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigurationError(f"The HTTP bearer token is shorter than {MIN_TOKEN_LENGTH} characters; use a long random value.")
    if any(ch.isspace() or ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        raise ConfigurationError("The HTTP bearer token may only contain visible ASCII characters without spaces.")

    host = env.get(HOST_ENV_VAR, "").strip() or DEFAULT_HOST
    bind_rule: HostRule | None = None
    if host.lower() not in _WILDCARD_BINDS:
        parsed = parse_authority(_bracketed(host))
        if parsed is None or parsed[1] is not None:
            raise ConfigurationError(f"{HOST_ENV_VAR}={host[:80]!r} is not a host name or IP address to bind to.")
        bind_rule = HostRule(parsed[0])
        host = host.strip("[]")  # uvicorn binds "::1", a Host header says "[::1]"

    raw_port = env.get(PORT_ENV_VAR, "").strip()
    if not raw_port:
        port = DEFAULT_PORT
    elif raw_port.isascii() and raw_port.isdigit() and len(raw_port) <= 5 and 0 < int(raw_port) < 65536:
        port = int(raw_port)
    else:
        raise ConfigurationError(f"{PORT_ENV_VAR}={raw_port[:20]!r} is not a port number (1-65535).")

    rules: list[HostRule] = [HostRule(name) for name in LOOPBACK_HOSTS]
    if bind_rule is not None:
        rules.append(bind_rule)
    for entry in env.get(ALLOWED_HOSTS_ENV_VAR, "").split(","):
        if not entry.strip():
            continue
        parsed = parse_authority(entry)
        if parsed is None:
            raise ConfigurationError(
                f"{ALLOWED_HOSTS_ENV_VAR}: {entry.strip()[:80]!r} is not host or host:port "
                "(no scheme, path or wildcard; an IPv6 address in brackets)."
            )
        rules.append(HostRule(*parsed))
    unique = tuple(dict.fromkeys(rules))
    return HTTPSettings(host=host, port=port, token=token, allowed_hosts=unique)


def describe_transport(environ: Mapping[str, str] | None = None) -> str:
    """Validate the transport configuration and say what it is (``arcane_mcp.server`` calls this at start)."""
    if read_transport(environ) == "stdio":
        return "stdio"
    return read_http_settings(environ).describe()


def _digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def _shown(value: bytes) -> str:
    """An untrusted header or path, bounded and escaped, for a log line."""
    return repr(value[:80].decode("latin-1"))


class HTTPGuard:
    """ASGI middleware: allowed ``Host``, same-host ``Origin`` if any, then the bearer token — or no application.

    Order matters only for what an unauthenticated caller can learn, which is
    nothing either way: each refusal is a fixed text.  The comparison is
    constant-time and on SHA-256 digests, so neither the token's content nor
    its length shows in the timing.
    """

    def __init__(self, app: ASGIApp, *, settings: HTTPSettings) -> None:
        self.app = app
        self._allowed = settings.allowed_hosts
        self._token_digest = _digest(settings.token.encode("ascii"))

    def _host_allowed(self, authority: str) -> bool:
        parsed = parse_authority(authority)
        return parsed is not None and any(rule.matches(*parsed) for rule in self._allowed)

    def _refusal(self, scope: Scope) -> tuple[Response, str] | None:
        """The response for a request that may not pass (and the reason for the log), or ``None``."""
        headers: list[tuple[bytes, bytes]] = scope.get("headers") or []

        hosts = [value for name, value in headers if name == b"host"]
        if len(hosts) != 1 or not self._host_allowed(hosts[0].decode("latin-1")):
            shown = _shown(hosts[0]) if len(hosts) == 1 else f"{len(hosts)} Host headers"
            return JSONResponse({"error": "Host not allowed"}, status_code=421), f"Host {shown} is not allowed"

        for origin in (value for name, value in headers if name == b"origin"):
            parts = urlsplit(origin.decode("latin-1").strip())
            if parts.scheme not in ("http", "https") or not self._host_allowed(parts.netloc):
                return JSONResponse({"error": "Origin not allowed"}, status_code=403), f"Origin {_shown(origin)} is not allowed"

        credentials = [value for name, value in headers if name == b"authorization"]
        presented: bytes | None = None
        if len(credentials) == 1:
            scheme, _, rest = credentials[0].strip().partition(b" ")
            if scheme.lower() == b"bearer" and rest.strip():
                presented = rest.strip()
        # Always one digest comparison, whatever was sent.
        matches = hmac.compare_digest(_digest(presented if presented is not None else b""), self._token_digest)
        if presented is None or not matches:
            challenge = f'Bearer realm="{_REALM}"' + (', error="invalid_token"' if presented is not None else "")
            response = JSONResponse({"error": "Unauthorized"}, status_code=401)
            response.headers["WWW-Authenticate"] = challenge
            return response, "wrong bearer token" if presented is not None else "no bearer token"
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # this server has no WebSocket endpoint; do not let one past the guard
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        refusal = self._refusal(scope)
        if refusal is None:
            await self.app(scope, receive, send)
            return
        response, reason = refusal
        client = scope.get("client")
        logger.warning(
            "HTTP request refused (%s): %s; %s %s from %s",
            response.status_code,
            reason,
            scope.get("method", "?"),
            _shown(scope.get("path", "").encode("utf-8", "replace")),
            client[0] if client else "unknown",
        )
        await response(scope, receive, send)


async def _healthz(request: Request) -> Response:
    """Liveness: the process answers.  Behind the guard like every route; Arcane is not asked."""
    return JSONResponse({"status": "ok"})


class GuardedFastMCP(FastMCP[Any]):
    """A FastMCP server whose every HTTP application sits behind :class:`HTTPGuard`.

    ``http_app`` is where ``run(transport="http")``, ``run_http_async`` and the
    ``fastmcp`` CLI get their Starlette application (Streamable HTTP and SSE),
    so overriding it leaves no way to serve this server over HTTP without the
    token: with none configured, building the application raises.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.custom_route(HEALTH_PATH, methods=["GET"], include_in_schema=False)(_healthz)

    def http_app(
        self,
        path: str | None = None,
        middleware: list[Middleware] | None = None,
        json_response: bool | None = None,
        stateless_http: bool | None = None,
        transport: Literal["http", "streamable-http", "sse"] = "http",
        event_store: Any = None,
        retry_interval: int | None = None,
    ) -> StarletteWithLifespan:
        settings = read_http_settings()
        # First in the list: FastMCP puts only its request-context middleware in front of it.
        guarded = [Middleware(HTTPGuard, settings=settings), *(middleware or [])]
        return super().http_app(
            path=path,
            middleware=guarded,
            json_response=json_response,
            stateless_http=stateless_http,
            transport=transport,
            event_store=event_store,
            retry_interval=retry_interval,
        )


def run(server: FastMCP[Any]) -> None:
    """Serve ``server`` on the transport ``ARCANE_MCP_TRANSPORT`` names (blocking)."""
    if read_transport() == "stdio":
        server.run(transport="stdio")
        return
    settings = read_http_settings()
    server.run(transport="http", host=settings.host, port=settings.port, path=MCP_PATH)

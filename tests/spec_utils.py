"""Helpers for checking our routes against the saved Arcane OpenAPI spec.

The spec at ``docs/arcane-openapi-v3.1.1.json`` was generated from the
``getarcaneapp/arcane`` source at tag ``v3.1.1`` (see ``NOTES.md``).  Its paths
carry no ``/api`` prefix (the spec's ``servers`` entry supplies it), so every
lookup here accepts paths with or without that prefix.

Typical use::

    spec = load_spec()
    spec.has_route("POST", "/api/agents/0/containers/abc")          # True
    spec.accepts_query_param("POST", "/agents/{id}/containers/{containerId}", "action")
    match = spec.match("GET", "/api/agents/0/volumes/counts")
    match.template                                                   # "/agents/{id}/volumes/counts"
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote

SPEC_PATH = Path(__file__).resolve().parent.parent / "docs" / "arcane-openapi-v3.1.1.json"
API_PREFIX = "/api"
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})


def _segments(path: str) -> list[str]:
    """Split a URL path into segments, dropping the ``/api`` prefix if present."""
    path = path.split("?", 1)[0]
    if path == API_PREFIX or path.startswith(API_PREFIX + "/"):
        path = path[len(API_PREFIX) :]
    return [seg for seg in path.split("/") if seg != ""]


def _is_param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


@dataclass(frozen=True)
class RouteMatch:
    """One concrete request path matched to a spec operation."""

    method: str
    template: str
    operation: dict[str, Any]
    #: ``{param_name: concrete value}`` for every ``{param}`` segment of the template.
    path_params: dict[str, str] = field(default_factory=dict)

    @property
    def operation_id(self) -> str:
        return str(self.operation.get("operationId", ""))


class ArcaneSpec:
    """Read-only index over an OpenAPI document."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.paths: dict[str, dict[str, Any]] = document["paths"]
        self._templates = {template: _segments(template) for template in self.paths}

    # ── raw access ──

    def methods(self, template: str) -> set[str]:
        """HTTP methods (upper-case) defined for a path *template*."""
        item = self.paths.get(self._normalise_template(template), {})
        return {m.upper() for m in item if m in HTTP_METHODS}

    def operation(self, method: str, template: str) -> dict[str, Any] | None:
        """The operation object for ``METHOD template`` (exact template), or ``None``."""
        item = self.paths.get(self._normalise_template(template))
        if item is None:
            return None
        op = item.get(method.lower())
        return op if isinstance(op, dict) else None

    def resolve_ref(self, node: Any) -> Any:
        """Follow ``$ref`` pointers (``#/components/...``) until a concrete node."""
        seen = 0
        while isinstance(node, dict) and "$ref" in node:
            target: Any = self.document
            for part in str(node["$ref"]).removeprefix("#/").split("/"):
                target = target[part]
            node = target
            seen += 1
            if seen > 50:  # pragma: no cover - defensive
                raise ValueError("circular $ref")
        return node

    def schema(self, name: str) -> dict[str, Any]:
        """A named schema from ``components.schemas``."""
        result: dict[str, Any] = self.document["components"]["schemas"][name]
        return result

    # ── route matching ──

    def match(self, method: str, path: str) -> RouteMatch | None:
        """Match a concrete (or template) path to a spec operation.

        Matching is segment-wise: a literal template segment must equal the
        path segment, a ``{param}`` segment matches exactly one non-empty
        segment.  When several templates match (``/volumes/counts`` vs
        ``/volumes/{volumeName}``) the one with the most literal segments
        wins.  Returns ``None`` when no template matches or the matching
        template does not define *method*.
        """
        wanted = _segments(path)
        best: tuple[int, str, dict[str, str]] | None = None
        for template, parts in self._templates.items():
            if len(parts) != len(wanted):
                continue
            bound: dict[str, str] = {}
            literals = 0
            for part, seg in zip(parts, wanted, strict=True):
                if _is_param(part):
                    # a template passed as *path* may use other param names
                    if not _is_param(seg):
                        bound[part[1:-1]] = unquote(seg)
                elif part == seg:
                    literals += 1
                else:
                    break
            else:
                if method.lower() not in self.paths[template]:
                    continue
                if best is None or literals > best[0]:
                    best = (literals, template, bound)
        if best is None:
            return None
        _, template, bound = best
        return RouteMatch(method.upper(), template, self.paths[template][method.lower()], bound)

    def has_route(self, method: str, path: str) -> bool:
        """Does ``METHOD path`` exist?  *path* may be concrete or a template."""
        if self.operation(method, path) is not None:
            return True
        return self.match(method, path) is not None

    # ── parameters ──

    def parameters(self, method: str, path: str, location: str = "query") -> dict[str, dict[str, Any]]:
        """``{name: parameter object}`` for one operation, filtered by ``in``.

        Path-item level parameters are merged with operation level ones.
        """
        op = self.operation(method, path)
        template = self._normalise_template(path)
        if op is None:
            found = self.match(method, path)
            if found is None:
                raise KeyError(f"{method.upper()} {path} is not in the spec")
            op, template = found.operation, found.template
        merged: dict[str, dict[str, Any]] = {}
        for raw in [*self.paths[template].get("parameters", []), *op.get("parameters", [])]:
            param = self.resolve_ref(raw)
            if param.get("in") == location:
                merged[param["name"]] = param
        return merged

    def query_params(self, method: str, path: str) -> set[str]:
        """Names of the query parameters ``METHOD path`` accepts."""
        return set(self.parameters(method, path, "query"))

    def accepts_query_param(self, method: str, path: str, name: str) -> bool:
        """Does ``METHOD path`` accept query parameter *name*?"""
        return name in self.query_params(method, path)

    def query_param_enum(self, method: str, path: str, name: str) -> list[Any] | None:
        """The ``enum`` of a query parameter's schema, or ``None`` if unconstrained."""
        param = self.parameters(method, path, "query").get(name)
        if param is None:
            raise KeyError(f"{method.upper()} {path} has no query parameter {name!r}")
        schema = self.resolve_ref(param.get("schema", {}))
        enum = schema.get("enum")
        return list(enum) if isinstance(enum, list) else None

    def response_content_types(self, method: str, path: str, status: str = "200") -> set[str]:
        """Content types declared for one response of ``METHOD path``."""
        op = self.operation(method, path)
        if op is None:
            found = self.match(method, path)
            if found is None:
                raise KeyError(f"{method.upper()} {path} is not in the spec")
            op = found.operation
        response = self.resolve_ref(op.get("responses", {}).get(status, {}))
        return set(response.get("content", {}))

    def request_body_schema(self, method: str, path: str, content_type: str = "application/json") -> dict[str, Any] | None:
        """The (dereferenced) request body schema of ``METHOD path``, if any."""
        op = self.operation(method, path)
        if op is None:
            found = self.match(method, path)
            if found is None:
                raise KeyError(f"{method.upper()} {path} is not in the spec")
            op = found.operation
        body = self.resolve_ref(op.get("requestBody", {}))
        media = body.get("content", {}).get(content_type)
        if media is None:
            return None
        schema: dict[str, Any] = self.resolve_ref(media.get("schema", {}))
        return schema

    # ── internals ──

    @staticmethod
    def _normalise_template(template: str) -> str:
        return "/" + "/".join(_segments(template))


@lru_cache(maxsize=1)
def load_spec() -> ArcaneSpec:
    """Load (once) the saved Arcane v3.1.1 OpenAPI document."""
    with SPEC_PATH.open(encoding="utf-8") as fh:
        return ArcaneSpec(json.load(fh))

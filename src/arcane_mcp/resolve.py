"""Resolve a project reference — a name or a UUID — to an Arcane project.

Arcane addresses a project by its database ID only
(``GET /projects/{projectId}`` is ``WHERE id = ?``); an agent usually knows a
*name*.  :func:`resolve_project` bridges that, using only what Arcane v3.1.1
documents (``docs/api-notes.md`` §1.1, §1.2):

1. a UUID is used as is, lower-cased (Arcane IDs are lower-case and
   ``WHERE id = ?`` is case-sensitive) — no request, unless the caller asks
   for verification (``verify=True``: one ``GET /projects/{id}``; a 404 falls
   through to the name lookups, for the project that is *named* like a UUID);
2. ``GET /projects?name=<ref>`` (exact, case-sensitive ``name`` column) — an
   exact ``name`` hit wins;
3. ``GET /projects?search=<ref>`` (substring over name, path, status, dir name,
   tags), keeping the rows whose ``name``, ``dirName`` or ``composeName``
   equals the reference case-insensitively;
4. ``GET /projects?label=com.docker.compose.project=<ref>`` — the project
   whose running containers belong to that compose project;
5. a scan of the project list (``GET /projects``, paged), keeping the rows
   whose ``name``, ``dirName`` or ``composeName`` equals the reference
   case-insensitively.  This is what finds a *stopped* project by its compose
   project name (``search`` does not look at ``compose_project_name``, the
   label filter needs running containers) and a name that differs in case on
   a PostgreSQL-backed Arcane (``search`` is a ``LIKE``: case-insensitive on
   SQLite, case-sensitive on PostgreSQL).

Each later step runs only when the earlier ones found nothing.  Exactly one
match resolves.  No match and several matches are *errors* that list
candidates with their IDs — the resolver never guesses, and it never strips or
adds a prefix: Arcane has no naming rule such as ``ar-<name>``; a name like
``ar-sync-in`` is typically a compose project or network name.  A lookup reads
every page of its answer (up to :data:`_MAX_PAGES`); if there are more rows
than that, a single match is *not* trusted — a second project with the same
name could be among the unread rows — and the reference is refused.

Successful resolutions are cached per ``(env_id, ref)`` for
:data:`CACHE_TTL` seconds.  The cache serves reads only: a tool that changes a
project resolves afresh (``fresh=True``), and ``confirm_operation`` clears the
cache after everything it executes, so a rename or removal cannot leave a name
pointing at the wrong project.

``compose:<name>`` is the pseudo-ID Arcane v3.1.1 gives an *untracked* compose
project in ``updates=has_update`` listings
(``project/children/listing/service.go:480``, ``isDiscovered: true``).  It is
not a project ID — ``GET /projects/compose:x`` is a 404 — and such a reference
is refused up front.

Two small Docker-reference lookups live here as well, for the few endpoints
that do not take what the list tools show: :func:`resolve_image_id` (scan
reports and ignore records are keyed by the complete image ID) and
:func:`resolve_container_id` (the update endpoint matches IDs only).
"""

from __future__ import annotations

import difflib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .client import ToolResultError, agent_path, api_request, encode_segment, try_api_request
from .listing import nested, pick

#: Seconds a successful resolution stays cached.
CACHE_TTL = 60.0
#: Most candidates listed in an error / ``find_project`` result.
MAX_CANDIDATES = 10
#: Page size of the lookups (also Arcane's clamp for the in-memory ``label`` filter).
_LOOKUP_LIMIT = 100
#: Pages one lookup reads at most (1000 rows); beyond that it reports itself incomplete.
_MAX_PAGES = 10
#: Prefix of the pseudo-ID of an untracked (``isDiscovered``) compose project.
DISCOVERED_PREFIX = "compose:"
DISCOVERED_NOTE = (
    "untracked compose project (isDiscovered): not an Arcane project, the project tools cannot act on it; discoveredRef is not a project id"
)
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

#: Monotonic clock used for cache expiry; tests replace it.
clock: Callable[[], float] = time.monotonic
_cache: dict[tuple[str, str], tuple[float, ProjectRef]] = {}


@dataclass(frozen=True)
class ProjectRef:
    """A resolved project: its ID, its name when known, and how it was found."""

    id: str
    #: ``None`` for a UUID that was passed through without a lookup.
    name: str | None
    #: ``"uuid"``, ``"name"``, ``"search"``, ``"compose-label"`` or ``"list-scan"``.
    matched: str


class ProjectResolutionError(ToolResultError):
    """No project, or more than one, matches a reference.  Carries the tool result."""


def clear_cache() -> None:
    """Forget every cached resolution (``confirm_operation`` after it executed something; tests)."""
    _cache.clear()


def is_uuid(ref: str) -> bool:
    """Is ``ref`` shaped like an Arcane ID (canonical 8-4-4-4-12 UUID)?"""
    return bool(_UUID.match(ref))


def is_discovered(item: Mapping[str, Any]) -> bool:
    """Is this list row an untracked compose project (``isDiscovered``, pseudo-ID ``compose:<name>``)?"""
    return item.get("isDiscovered") is True or str(item.get("id") or "").startswith(DISCOVERED_PREFIX)


def project_summary(item: Mapping[str, Any]) -> dict[str, Any]:
    """The compact view of a project record (list items, candidates, ``find_project``).

    ``id``, ``name``, ``composeName`` / ``dirName`` only when they differ from
    ``name``, ``status``, ``hasUpdate`` + ``updateStatus`` (from
    ``updateInfo``), ``serviceCount``, ``runningCount``; ``isArchived`` /
    ``isDiscovered`` only when true.  The project ID is never shortened.

    An untracked compose project has no ``id``: its pseudo-ID is shown as
    ``discoveredRef`` next to a ``note``, so that nobody passes it to a
    project tool.
    """
    if is_discovered(item):
        out = pick(item, "name")
        if item.get("id"):
            out["discoveredRef"] = item["id"]
    else:
        out = pick(item, "id", "name")
    name = str(item.get("name") or "")
    for key in ("composeName", "dirName"):
        value = item.get(key)
        if isinstance(value, str) and value and value != name:
            out[key] = value
    out.update(pick(item, "status"))
    has_update = nested(item, "updateInfo", "hasUpdate")
    if isinstance(has_update, bool):
        out["hasUpdate"] = has_update
    update_status = nested(item, "updateInfo", "status")
    if update_status:
        out["updateStatus"] = update_status
    out.update(pick(item, "serviceCount", "runningCount"))
    if item.get("isArchived") is True:
        out["isArchived"] = True
    if is_discovered(item):
        out["isDiscovered"] = True
        out["note"] = DISCOVERED_NOTE
    return out


def _names(item: Mapping[str, Any]) -> list[str]:
    return [value for value in (item.get("name"), item.get("dirName"), item.get("composeName")) if isinstance(value, str) and value]


def _matches(item: Mapping[str, Any], ref: str) -> bool:
    wanted = ref.casefold()
    return any(name.casefold() == wanted for name in _names(item))


def _unique(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop repeats (same ID), rows without an ID and untracked ``isDiscovered`` rows (``compose:<name>``)."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        project_id = item.get("id")
        if isinstance(project_id, str) and project_id and project_id not in seen and not is_discovered(item):
            seen.add(project_id)
            out.append(item)
    return out


async def _query(env_id: str, agent_token: str | None, **filters: str) -> tuple[list[dict[str, Any]], bool]:
    """``(rows, complete)`` of one project lookup, following ``pagination.hasNextPage``.

    ``complete`` is false when :data:`_MAX_PAGES` pages were read and Arcane
    still reported more: the rows are then only part of the answer.
    """
    found: list[dict[str, Any]] = []
    for page in range(_MAX_PAGES):
        # archived=all: an archived project must be resolvable too (unarchive_project).
        body = await api_request(
            "GET",
            agent_path(env_id, "projects"),
            params={**filters, "archived": "all", "start": page * _LOOKUP_LIMIT, "limit": _LOOKUP_LIMIT},
            agent_token=agent_token,
        )
        rows = body.get("data") if isinstance(body, Mapping) else body
        page_rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        found.extend(page_rows)
        if not page_rows or nested(body, "pagination", "hasNextPage") is not True:
            return _unique(found), True
    return _unique(found), False


@dataclass(frozen=True)
class ProjectLookup:
    """What the lookups found for a reference (full project records)."""

    #: Rows whose ``name`` equals the reference exactly (``?name=``).
    by_name: list[dict[str, Any]]
    #: Rows from ``?search=`` whose name / dirName / composeName equals it case-insensitively.
    by_search: list[dict[str, Any]]
    #: Rows from the compose-label lookup (only queried when the two above are empty).
    by_label: list[dict[str, Any]]
    #: Other rows ``?search=`` returned: substring matches, useful as suggestions.
    related: list[dict[str, Any]]
    #: Rows of the project list whose name / dirName / composeName equals it
    #: case-insensitively (only scanned when everything above is empty).
    by_scan: list[dict[str, Any]] = field(default_factory=list)
    #: The other rows of that scan (ranked into suggestions).
    scanned: list[dict[str, Any]] = field(default_factory=list)
    #: A lookup that mattered had more rows than were read: a single match cannot be trusted.
    incomplete: bool = False

    @property
    def exact(self) -> tuple[str, list[dict[str, Any]]]:
        """``(how, rows)`` of the first tier that matched, or ``("", [])``."""
        for how, rows in (
            ("name", self.by_name),
            ("search", self.by_search),
            ("compose-label", self.by_label),
            ("list-scan", self.by_scan),
        ):
            if rows:
                return how, rows
        return "", []


async def lookup_project(ref: str, env_id: str = "0", agent_token: str | None = None, *, thorough: bool = False) -> ProjectLookup:
    """Run the name / search / compose-label / list-scan lookups for ``ref``.

    Stops after ``?name=`` when that gives exactly one row (the common case:
    one request) unless ``thorough`` — ``find_project`` wants the search
    matches as well.  Each later lookup runs only when the earlier ones found
    no exact match.
    """
    named, _ = await _query(env_id, agent_token, name=ref)
    by_name = [row for row in named if _matches(row, ref)]
    if len(by_name) == 1 and not thorough:
        return ProjectLookup(by_name, [], [], [])
    searched, complete = await _query(env_id, agent_token, search=ref)
    known = {row["id"] for row in by_name}
    by_search = [row for row in searched if _matches(row, ref) and row["id"] not in known]
    related = [row for row in searched if not _matches(row, ref)]
    if by_name or by_search:
        # An exact-name hit stands on its own; a search hit is only safe when the whole answer was read.
        return ProjectLookup(by_name, by_search, [], related, incomplete=not by_name and not complete)
    by_label, complete = await _query(env_id, agent_token, label=f"{COMPOSE_PROJECT_LABEL}={ref}")
    if by_label:
        return ProjectLookup([], [], by_label, related, incomplete=not complete)
    listed, complete = await _query(env_id, agent_token)
    by_scan = [row for row in listed if _matches(row, ref)]
    return ProjectLookup([], [], [], related, by_scan, [row for row in listed if not _matches(row, ref)], incomplete=not complete)


def rank_suggestions(ref: str, projects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The projects whose name resembles ``ref``, best first (at most five).

    Ranked with :mod:`difflib` plus plain containment, so ``ar-sync-in``
    suggests ``sync-in``.  These are *suggestions for the agent*, never used to
    resolve.
    """
    wanted = ref.casefold()
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for project in projects:
        best = 0.0
        for name in _names(project):
            folded = name.casefold()
            score = difflib.SequenceMatcher(None, wanted, folded).ratio()
            if len(folded) >= 3 and (folded in wanted or wanted in folded):
                score = max(score, 0.9)
            best = max(best, score)
        if best >= 0.6:
            scored.append((-best, str(project.get("name") or ""), project))
    scored.sort(key=lambda entry: (entry[0], entry[1]))
    return [project for _, _, project in scored[:5]]


def _candidates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [project_summary(row) for row in rows[:MAX_CANDIDATES]]


def check_reference(ref: str) -> None:
    """Refuse a reference that cannot name an Arcane project, before any request.

    Raises :class:`InvalidPathError` for path syntax (same rules as a path
    segment) and :class:`ProjectResolutionError` for the ``compose:<name>``
    pseudo-ID of an untracked compose project.
    """
    encode_segment(ref)
    if ref.startswith(DISCOVERED_PREFIX):
        raise ProjectResolutionError(
            {
                "error": f"{ref!r} is an untracked compose project, not an Arcane project; the project tools cannot act on it.",
                "candidates": [],
                "hint": "Arcane lists compose projects it found on the Docker host but does not manage as 'compose:<name>' "
                "(isDiscovered). Use the container tools for its containers, or import it as a project in Arcane first.",
            }
        )


async def resolve_project(
    ref: str, env_id: str = "0", agent_token: str | None = None, *, fresh: bool = False, verify: bool = False
) -> ProjectRef:
    """Return the project ``ref`` names in environment ``env_id``.

    ``ref`` is a project name (matched case-insensitively against ``name``,
    ``dirName`` and ``composeName``) or a project UUID.

    Parameters
    ----------
    fresh:
        Do not answer from the cache.  Every tool that *changes* a project
        passes this: a name must never act on the project it meant a minute
        ago.
    verify:
        Check a UUID with ``GET /projects/{id}`` instead of passing it
        through (gated tools: the proposal then names the project, and a
        mistyped ID fails here instead of producing a token for nothing).
        A 404 falls back to the name lookups.

    Raises
    ------
    InvalidPathError
        ``ref`` is empty or contains path syntax (``..``, control characters);
        nothing was requested.
    ProjectResolutionError
        No project or several projects match.  Its ``result`` is
        ``{"error": ..., "candidates": [{id, name, ...}], "hint": ...}``.

    Either way the calling tool stops before it sends anything else, so a
    failed resolution never leads to a mutating request.
    """
    check_reference(ref)  # refuse traversal payloads and pseudo-IDs before any lookup
    encode_segment(env_id)
    if is_uuid(ref):
        project_id = ref.lower()
        if not verify:
            return ProjectRef(id=project_id, name=None, matched="uuid")
        body, error = await try_api_request("GET", agent_path(env_id, "projects", project_id), agent_token=agent_token)
        if error is None:
            record = body.get("data", body) if isinstance(body, Mapping) else {}
            name = record.get("name") if isinstance(record, Mapping) else None
            return ProjectRef(id=project_id, name=str(name) if name else None, matched="uuid")
        if error.get("status_code") != 404:
            raise ToolResultError(error)
        # No project has this ID; one may still be *named* like a UUID.

    key = (env_id, ref)
    cached = _cache.get(key)
    if cached is not None:
        if not fresh and clock() < cached[0]:
            return cached[1]
        del _cache[key]

    found = await lookup_project(ref, env_id, agent_token)
    how, rows = found.exact
    if len(rows) == 1 and not found.incomplete:
        resolved = ProjectRef(id=str(rows[0]["id"]), name=str(rows[0].get("name") or "") or None, matched=how)
        _cache[key] = (clock() + CACHE_TTL, resolved)
        return resolved

    if len(rows) > 1:
        raise ProjectResolutionError(
            {
                "error": f"{len(rows)} projects match {ref!r} in environment {env_id}; not guessing.",
                "candidates": _candidates(rows),
                "hint": "Call the tool again with the `id` of the project you mean.",
            }
        )

    if rows:  # one match, but the lookup had more rows than were read
        raise ProjectResolutionError(
            {
                "error": f"Too many projects match the lookup for {ref!r} in environment {env_id} to rule out a second "
                "project with this name; not guessing.",
                "candidates": _candidates(rows),
                "hint": f"More than {_MAX_PAGES * _LOOKUP_LIMIT} rows matched and only those were read. "
                "If the candidate is the project you mean, call the tool again with its `id`.",
            }
        )

    suggestions = found.related or rank_suggestions(ref, found.scanned)
    hint = (
        f"No project has the name, directory name or compose project name {ref!r}"
        + (" among the rows that were read (the project list is longer). " if found.incomplete else ". ")
        + "Arcane has no name prefix rule, so nothing was stripped or added: a name like 'ar-sync-in' may be a "
        "compose project or network name rather than the Arcane project name. "
    )
    if is_uuid(ref):
        hint = f"No project has the ID {ref.lower()!r}, and no project is named like that either. "
    hint += (
        "If one of the candidates is the project you mean, call the tool again with its id or name; "
        "otherwise use find_project with a shorter search term (a distinctive part of the name)."
        if suggestions
        else "Use find_project with a shorter search term (a distinctive part of the name), or list_projects."
    )
    raise ProjectResolutionError(
        {
            "error": f"No project matches {ref!r} in environment {env_id}.",
            "candidates": _candidates(suggestions),
            "hint": hint,
        }
    )


# ── Docker references that an endpoint does not resolve itself ─────────

#: A complete Docker image ID.  Arcane stores vulnerability scans and ignore
#: records under exactly this value (scans: ``WHERE id = ?``,
#: ``vulnerability/children/query/service.go``; ignores: the key
#: ``imageId:vulnerabilityId:pkgName:installedVersion``,
#: ``vulnerability/children/ignores/service.go``), so those tools cannot use
#: the 12-character IDs ``list_images`` shows without looking the full ID up.
_FULL_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


async def resolve_image_id(image: str, env_id: str = "0", agent_token: str | None = None) -> str:
    """Return the complete ``sha256:...`` ID for an image reference.

    A full ID is returned as is (no request).  Anything else — the short ID
    from ``list_images``, or ``repo:tag`` — is looked up with one
    ``GET /images/{ref}`` (Docker resolves prefixes and names there); an
    unknown image surfaces as that request's 404.  If the answer carries no
    ID the reference is returned unchanged.
    """
    if _FULL_IMAGE_ID.fullmatch(image):
        return image
    body = await api_request("GET", agent_path(env_id, "images", image), agent_token=agent_token)
    resolved = nested(body, "data", "id")
    return resolved if isinstance(resolved, str) and resolved else image


async def resolve_container_id(container: str, env_id: str = "0", agent_token: str | None = None) -> str:
    """Turn a container name (or short ID) into its Docker ID with one inspect call.

    Only for endpoints that do not take a name
    (``POST .../containers/{containerId}/update`` matches with Docker's ``id``
    list filter).  An unknown container surfaces as the inspect request's 404;
    if the answer carries no ID the reference is returned unchanged.
    """
    details = await api_request("GET", agent_path(env_id, "containers", container), agent_token=agent_token)
    found = nested(details, "data", "id")
    return found if isinstance(found, str) and found else container

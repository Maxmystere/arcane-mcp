"""Safety layer: the tool classification table, confirmation, and the audit trail of changes.

Three things live here, and nowhere else:

* :data:`TOOLS` — one row per tool (class, title, idempotent, gated).  MCP
  annotations and titles are derived from it by :func:`tool`, the only way a
  tool module registers a tool.
* :func:`propose_operation` — what every gated tool ends with.  What happens
  next depends on ``ARCANE_MCP_CONFIRM`` (:func:`confirm_mode`):

  ``elicit`` (default)
      the server asks the *user* through MCP elicitation and, on an explicit
      yes, runs the operation in the same call.  A client without elicitation
      support gets the token flow instead.
  ``token``
      the tool returns a ``confirmation_token``; ``confirm_operation(token)``
      runs the stored operation.  Both steps are taken by the same agent, so
      this is a second look for the model — **not** human approval.
  ``none``
      the operation runs immediately.  For deployments where the MCP client
      asks its user before every tool call (and so already has the approval).

  An unknown value is a configuration error: the server does not start, and a
  gated tool reached anyway fails without doing anything.
* the audit trail — every gated operation writes ``operation_proposed``,
  ``operation_approved`` / ``operation_declined`` and ``operation_result`` to
  :mod:`arcane_mcp.audit` in every mode; a change made by an ungated tool is
  recorded as one ``operation_result`` with ``mode: "direct"``.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import secrets
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Annotated, Any, Literal, ParamSpec

import mcp.types as mt
from fastmcp import Context, FastMCP
from fastmcp.server.dependencies import get_context
from fastmcp.server.elicitation import AcceptedElicitation
from mcp.shared.exceptions import McpError
from mcp.types import ToolAnnotations
from pydantic import Field

from .audit import REDACTED, get_audit_log, mask_secrets, redact_inline, redact_text, sent_secrets_scope, summarize
from .budget import ENV_VAR as BUDGET_ENV_VAR
from .budget import fit_to_budget, is_cut
from .client import (
    DEFAULT_ENV_ID,
    ToolFailure,
    api_request,
    describe_failure,
    handle_api_errors,
    multipart_fields,
    request_line,
    sent_changes,
)
from .resolve import clear_cache

logger = logging.getLogger(__name__)

#: Seconds a confirmation token stays valid.
TOKEN_TTL = 120.0
#: Replaced in tests: token expiry and operation durations.
clock: Callable[[], float] = time.monotonic

# ── Tool classification: the one table ──


class ToolClass(StrEnum):
    """What a tool does to the Arcane side.

    ``READ`` changes nothing (GET / HEAD requests and local helpers only);
    ``WRITE`` changes state without deleting anything (start, stop, create,
    pull, settings); ``DESTRUCTIVE`` removes or replaces something that the
    API cannot bring back (containers, volumes, images, records, a running
    deployment).
    """

    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


@dataclass(frozen=True)
class ToolSpec:
    """One row of :data:`TOOLS`."""

    cls: ToolClass
    title: str
    #: Repeating the call with the same arguments changes nothing further.
    idempotent: bool = False
    #: The tool must go through :func:`propose_operation` (confirmation + audit).
    gated: bool = False
    #: Member of the default ``core`` tool set (:mod:`arcane_mcp.toolsets`): the tools of daily operations.
    core: bool = False
    #: The tool module that registers it (``containers``, ``projects`` ...); filled in from :data:`_TABLE`.
    group: str = ""


def _read(title: str, *, core: bool = False) -> ToolSpec:
    return ToolSpec(ToolClass.READ, title, idempotent=True, core=core)


def _write(title: str, *, idempotent: bool = False, gated: bool = False, core: bool = False) -> ToolSpec:
    return ToolSpec(ToolClass.WRITE, title, idempotent=idempotent, gated=gated, core=core)


def _destructive(title: str, *, idempotent: bool = False, gated: bool = True, core: bool = False) -> ToolSpec:
    return ToolSpec(ToolClass.DESTRUCTIVE, title, idempotent=idempotent, gated=gated, core=core)


#: The classification table, one block per tool module (the block's name is the
#: tool's ``group``).  ``core=True`` puts a tool into the default tool set.
_TABLE: dict[str, dict[str, ToolSpec]] = {
    "activities": {  # activities / events
        "list_activities": _read("List activities", core=True),
        "get_activity": _read("Get activity log", core=True),
        "cancel_activity": _write("Cancel activity", idempotent=True),
        "clear_activity_history": _destructive("Clear activity history", idempotent=True),
        "list_events": _read("List events", core=True),
        "get_environment_events": _read("List environment events"),
        "delete_event": _destructive("Delete event", idempotent=True),
    },
    "containers": {
        "list_containers": _read("List containers", core=True),
        "inspect_container": _read("Inspect container", core=True),
        "get_container_counts": _read("Count containers"),
        "get_container_logs": _read("Get container logs", core=True),
        "create_container": _write("Create container"),
        "start_container": _write("Start container", idempotent=True, core=True),
        "stop_container": _write("Stop container", idempotent=True, core=True),
        "restart_container": _write("Restart container", core=True),
        "pause_container": _write("Pause container", idempotent=True),
        "unpause_container": _write("Unpause container", idempotent=True),
        "commit_container": _write("Commit container to image"),
        "set_container_auto_update": _write("Set container auto-update", idempotent=True),
        "kill_container": _destructive("Kill container"),
        "remove_container": _destructive("Remove container", idempotent=True),
        "redeploy_container": _destructive("Redeploy container"),
        "update_container": _destructive("Update container image"),
    },
    "environments": {
        "list_environments": _read("List environments", core=True),
        "get_environment": _read("Get environment"),
        "create_environment": _write("Create environment"),
        # Not gated: the v3.1.1 body can change ``name`` and ``enabled`` only, and the same tool undoes either.
        "update_environment": _write("Update environment", idempotent=True),
        "remove_environment": _destructive("Remove environment", idempotent=True),
    },
    "images": {
        "list_images": _read("List images", core=True),
        "inspect_image": _read("Inspect image"),
        "get_image_counts": _read("Count images"),
        "search_images": _read("Search images"),
        "get_image_history": _read("Get image history"),
        "get_image_attestations": _read("Get image attestations"),
        "get_image_vulnerabilities": _read("List image vulnerabilities"),
        "get_vulnerability_summary": _read("Get image vulnerability summary"),
        "check_image_update": _read("Check image update"),
        "get_image_update_summary": _read("Get image update summary"),
        "check_all_image_updates": _write("Check all image updates", idempotent=True),
        "scan_image_vulnerabilities": _write("Scan image for vulnerabilities"),
        "pull_image": _write("Pull image"),
        "build_image": _write("Build image"),
        "tag_image": _write("Tag image", idempotent=True),
        "remove_image": _destructive("Remove image", idempotent=True),
        "prune_images": _destructive("Prune images"),
    },
    "networks": {
        "list_networks": _read("List networks"),
        "inspect_network": _read("Inspect network"),
        "get_network_counts": _read("Count networks"),
        "get_network_topology": _read("Get network topology"),
        "create_network": _write("Create network"),
        "connect_container_to_network": _write("Connect container to network", idempotent=True),
        "disconnect_container_from_network": _write("Disconnect container from network", idempotent=True),
        "remove_network": _destructive("Remove network", idempotent=True),
        "prune_networks": _destructive("Prune networks"),
    },
    "ports": {
        "list_ports": _read("List published ports"),
    },
    "projects": {
        "list_projects": _read("List projects", core=True),
        "find_project": _read("Find project", core=True),
        "projects_with_updates": _read("List projects with updates", core=True),
        "get_project": _read("Get project", core=True),
        "get_project_counts": _read("Count projects"),
        "get_project_compose": _read("Get project compose file", core=True),
        "get_project_file": _read("Get project file"),
        "get_project_runtime": _read("Get project runtime state"),
        "pull_project_images": _write("Pull project images"),
        "build_project": _write("Build project images"),
        "archive_project": _write("Archive project", idempotent=True),
        "unarchive_project": _write("Unarchive project", idempotent=True),
        "restart_project": _write("Restart project", gated=True, core=True),
        # Creates the project (stopped) from compose content; nothing runs until it is redeployed.  Gated
        # all the same: the file it stores is what the next deploy executes (privileged, host mounts ...).
        "deploy_project": _write("Create project", gated=True),
        "update_project": _destructive("Update project compose", idempotent=True, core=True),
        "update_project_images": _destructive("Update project images", core=True),
        "update_project_services": _destructive("Update project services to new tags"),
        "redeploy_project": _destructive("Redeploy project", core=True),
        # compose up applies the compose file as it is now: a container that diverged from it is replaced
        # (pkg/projects/cmds.go RecreateDiverged).  It is the deploy that redeploy_project runs after its pull.
        "project_up": _destructive("Start project (compose up)", idempotent=True, core=True),
        "project_down": _destructive("Take project down", idempotent=True, core=True),
        "remove_project": _destructive("Remove project", idempotent=True),
    },
    "registries": {
        "list_registries": _read("List registries"),
        "get_registry": _read("Get registry"),
        "create_registry": _write("Create registry"),
        # Gated: the stored login is overwritten for good, and a new URL sends it to another host.
        "update_registry": _write("Update registry", idempotent=True, gated=True),
        "test_registry": _write("Test registry credentials", idempotent=True),
        "delete_registry": _destructive("Delete registry", idempotent=True),
    },
    "system": {
        "get_docker_info": _read("Get Docker info"),
        "get_docker_version": _read("Get Arcane version"),
        "get_system_health": _read("Check system health"),
        "check_system_upgrade": _read("Check for Arcane upgrade"),
        "start_all_containers": _write("Start all containers", idempotent=True, gated=True),
        "start_stopped_containers": _write("Start stopped containers", idempotent=True, gated=True),
        "stop_all_containers": _destructive("Stop all containers", idempotent=True),
        "prune_system": _destructive("Prune system"),
        "trigger_upgrade": _destructive("Upgrade Arcane"),
    },
    "updater": {
        "get_updater_status": _read("Get updater status", core=True),
        "get_updater_history": _read("List updater history", core=True),
        "run_updater": _destructive("Run updater"),
    },
    "volumes": {
        "list_volumes": _read("List volumes"),
        "inspect_volume": _read("Inspect volume"),
        "get_volume_counts": _read("Count volumes"),
        "get_volume_sizes": _read("List volume sizes"),
        "get_volume_usage": _read("Get volume usage"),
        "list_volume_backups": _read("List volume backups"),
        "browse_volume": _read("Browse volume"),
        "read_volume_file": _read("Read volume file"),
        "create_volume": _write("Create volume"),
        "create_volume_backup": _write("Create volume backup"),
        "delete_volume_backup": _destructive("Delete volume backup", idempotent=True),
        "restore_volume_backup": _destructive("Restore volume backup"),
        "remove_volume": _destructive("Remove volume", idempotent=True),
        "prune_volumes": _destructive("Prune volumes"),
    },
    "vulnerabilities": {
        "get_vulnerability_summary_all": _read("Get vulnerability summary"),
        "list_all_vulnerabilities": _read("List all vulnerabilities"),
        "list_ignored_vulnerabilities": _read("List ignored vulnerabilities"),
        "get_scanner_status": _read("Get scanner status"),
        "ignore_vulnerability": _write("Ignore vulnerability"),
        "unignore_vulnerability": _destructive("Remove vulnerability ignore", idempotent=True),
    },
    "webhooks": {
        "list_webhooks": _read("List webhooks"),
        "create_webhook": _write("Create webhook"),
        "update_webhook": _write("Update webhook", idempotent=True),
        "delete_webhook": _destructive("Delete webhook", idempotent=True),
    },
    "operations": {  # local helpers (no Arcane request of their own)
        "read_audit_log": _read("Read audit log", core=True),
        "get_operation_status": _read("Check confirmation token"),
        # Runs whatever was proposed, so it is annotated like the worst of them;
        # it *is* the confirmation step and therefore not gated itself.
        "confirm_operation": _destructive("Confirm proposed operation", gated=False, core=True),
    },
}


#: Every tool this server can register, by name.  The single source for MCP
#: annotations, titles, "does this tool need confirmation", and which tool
#: sets a tool belongs to (:mod:`arcane_mcp.toolsets`).  A tool that is not
#: listed here cannot be registered (:func:`tool` raises), and
#: ``tests/test_classification.py`` checks each row against what the tool
#: really sends.
TOOLS: dict[str, ToolSpec] = {name: replace(spec, group=group) for group, rows in _TABLE.items() for name, spec in rows.items()}
if len(TOOLS) != sum(len(rows) for rows in _TABLE.values()):  # pragma: no cover - a mistake in the table above
    raise RuntimeError("safety._TABLE lists a tool name in two groups.")

#: The two tools of the token flow; they exist only where a token can be issued (:func:`token_tools_enabled`).
TOKEN_TOOLS = frozenset({"confirm_operation", "get_operation_status"})


def tool_spec(name: str) -> ToolSpec:
    """The :data:`TOOLS` row for ``name``; ``KeyError`` with instructions when there is none."""
    try:
        return TOOLS[name]
    except KeyError:
        raise KeyError(f"Tool {name!r} has no entry in arcane_mcp.safety.TOOLS; classify it there before registering it.") from None


def annotations_for(spec: ToolSpec) -> ToolAnnotations:
    """MCP annotations for one table row: all four hints, always explicit.

    MCP's defaults for an unset hint are ``destructiveHint=true`` and
    ``openWorldHint=true``, and clients differ in how they read "unset", so
    nothing is left unset.  ``openWorldHint`` is false for every tool: the
    server only ever talks to the configured Arcane instance.  The title is
    set on the tool itself (``Tool.title``), not repeated in the annotations.
    """
    return ToolAnnotations(
        readOnlyHint=spec.cls is ToolClass.READ,
        destructiveHint=spec.cls is ToolClass.DESTRUCTIVE,
        idempotentHint=spec.idempotent,
        openWorldHint=False,
    )


_CLASSIFICATION_HEAD = """# Tool classification

Generated from `arcane_mcp.safety.TOOLS`, the one table that decides each tool's title, its MCP
annotations, whether it asks for confirmation and which tool sets it is in. Do not edit: `tests/test_classification.py`
fails when this file and the table differ. Regenerate with

    uv run python -c "from arcane_mcp.safety import classification_document as d; print(d(), end='')" > docs/tool-classification.md

* **read** — changes nothing on the Arcane side: only `GET` / `HEAD` requests, or a local helper.
  `readOnlyHint` is true for these tools and for no other.
* **write** — changes state without deleting anything (start, stop, create, pull, settings).
* **destructive** — removes or replaces something the API cannot bring back (containers, volumes,
  images, records, a running deployment). `destructiveHint` is true.

`openWorldHint` is false for every tool: the server only talks to the configured Arcane instance.

"Asks" means the tool goes through `propose_operation`. What happens then depends on
`ARCANE_MCP_CONFIRM`: `elicit` (default) asks the user through MCP elicitation and runs on an
explicit yes; `token` returns a `confirmation_token` for `confirm_operation` — a second look for
the agent, not approval by a person; `none` runs at once, for clients that ask their user before
every tool call. Every destructive tool asks, and so do the few writes that hit many containers at
once or store a compose file. With `ARCANE_MCP_CONFIRM_WRITES=1` (only with `elicit`) every
other write asks the user the same way before it runs. A tool with a `dry_run` argument only
reports while that is true (the default). Every change is written to the audit log in every mode.

"Group" is the tool's module and "core" marks the default tool set. `ARCANE_MCP_TOOLSET` selects
`core` (default), `readonly` (every tool of class read), `full` (every row) or `none`;
`ARCANE_MCP_TOOLS_INCLUDE` then adds and `ARCANE_MCP_TOOLS_EXCLUDE` removes tool names, groups,
classes or tool sets, and `ARCANE_MCP_READ_ONLY=1` leaves only class read. A tool that is not
selected is not registered.
"""


def classification_document() -> str:
    """:data:`TOOLS` as the Markdown document ``docs/tool-classification.md`` (a test keeps the file in step)."""
    counts = {cls: sum(1 for spec in TOOLS.values() if spec.cls is cls) for cls in ToolClass}
    summary = ", ".join(f"{count} {cls.value}" for cls, count in counts.items())
    lines = [
        _CLASSIFICATION_HEAD,
        f"{len(TOOLS)} tools: {summary}; {sum(1 for spec in TOOLS.values() if spec.gated)} ask for confirmation; "
        f"{sum(1 for spec in TOOLS.values() if spec.core)} are in `core`.",
        "",
        "| tool | title | group | class | core | asks | readOnlyHint | destructiveHint | idempotentHint |",
        "|---|---|---|---|:-:|:-:|:-:|:-:|:-:|",
    ]
    for name, spec in TOOLS.items():
        hints = annotations_for(spec)
        flags = (spec.core, spec.gated, hints.readOnlyHint, hints.destructiveHint, hints.idempotentHint)
        cells = " | ".join("yes" if flag else "no" for flag in flags)
        lines.append(f"| `{name}` | {spec.title} | {spec.group} | {spec.cls.value} | {cells} |")
    return "\n".join(lines) + "\n"


# ── Confirmation mode ──

CONFIRM_ENV_VAR = "ARCANE_MCP_CONFIRM"


class ConfirmMode(StrEnum):
    ELICIT = "elicit"
    TOKEN = "token"
    NONE = "none"


class ConfigurationError(ValueError):
    """An environment variable of this server has a value it does not understand."""


def confirm_mode() -> ConfirmMode:
    """The confirmation mode from ``ARCANE_MCP_CONFIRM`` (unset or empty: ``elicit``).

    Fails closed: any other value raises :class:`ConfigurationError` instead of
    being read as some mode.  ``arcane_mcp.server`` calls this at import, so a
    typo (``ARCANE_MCP_CONFIRM=off``) stops the server from starting; a gated
    tool reached on a server built another way fails before anything is sent.
    """
    raw = os.environ.get(CONFIRM_ENV_VAR, "").strip().lower()
    if not raw:
        return ConfirmMode.ELICIT
    try:
        return ConfirmMode(raw)
    except ValueError:
        allowed = ", ".join(mode.value for mode in ConfirmMode)
        raise ConfigurationError(f"{CONFIRM_ENV_VAR}={raw!r} is not a confirmation mode; use one of: {allowed}.") from None


CONFIRM_WRITES_ENV_VAR = "ARCANE_MCP_CONFIRM_WRITES"
_SWITCH_ON = frozenset({"1", "true", "yes", "on"})
_SWITCH_OFF = frozenset({"", "0", "false", "no", "off"})


def confirm_writes() -> bool:
    """Must every changing tool ask the user first, not only the gated ones?  (``ARCANE_MCP_CONFIRM_WRITES``)

    Off by default.  On, a ``write`` tool that is not gated (``restart_container``,
    ``pull_project_images`` ...) asks through MCP elicitation before it runs
    (:func:`_asked_first`).  It needs ``ARCANE_MCP_CONFIRM=elicit``: those tools
    have no token path, so with any other mode the switch could not be honoured.
    Fails closed: an unreadable value, or the switch with another mode, raises
    :class:`ConfigurationError` (the server does not start).
    """
    raw = os.environ.get(CONFIRM_WRITES_ENV_VAR, "")
    value = raw.strip().lower()
    if value in _SWITCH_OFF:
        return False
    if value not in _SWITCH_ON:
        raise ConfigurationError(f"{CONFIRM_WRITES_ENV_VAR}={raw!r} is not a switch; use 1 or 0.")
    mode = confirm_mode()
    if mode is not ConfirmMode.ELICIT:
        raise ConfigurationError(
            f"{CONFIRM_WRITES_ENV_VAR}=1 needs {CONFIRM_ENV_VAR}=elicit (it is {mode.value!r}): "
            "the tools it adds a question to can only ask through elicitation."
        )
    return True


def token_tools_enabled() -> bool:
    """Can a confirmation token ever be issued?  (``confirm_operation`` is registered only then.)

    True in ``token`` mode and in ``elicit`` mode (the fallback for clients
    without elicitation); false in ``none``, where gated tools run directly.
    """
    return confirm_mode() is not ConfirmMode.NONE


def preview_wanted() -> bool:
    """Should a gated tool spend GET requests on a preview for whoever approves?

    Yes in ``elicit`` and ``token`` mode: the preview goes into the question to
    the user or into the proposal.  No in ``none`` mode — the operation runs at
    once and nobody inside this server reads it; the tool sends exactly its
    one changing request.  (A ``dry_run`` is not a gated call and always
    previews.)
    """
    return confirm_mode() is not ConfirmMode.NONE


# ── Named multi-step executors ──

#: An executor runs a confirmed operation that is more than one HTTP request
#: (pull, redeploy, poll ...).  It receives the ``executor_args`` stored with
#: the operation and returns the tool result; a dict with ``"success": False``
#: is recorded as a failed operation in the audit log.
Executor = Callable[[dict[str, Any]], Awaitable[Any]]

_executors: dict[str, Executor] = {}


def register_executor(name: str, fn: Executor) -> None:
    """Make ``fn`` available to gated operations under ``name``.

    An operation references its executor *by name*
    (``executor="update_project_images", executor_args={...}``), never by
    callable: the stored operation stays plain data that can be shown and
    logged.  Registering the same name again replaces the function (module
    reloads, tests).
    """
    _executors[name] = fn


def get_executor(name: str) -> Executor | None:
    return _executors.get(name)


#: Receives one human-readable line per stage of a long operation.
ProgressCallback = Callable[[str], Awaitable[None]]

_progress: ContextVar[ProgressCallback | None] = ContextVar("arcane_mcp_progress", default=None)


async def report_progress(message: str) -> None:
    """Tell the caller of the running executor what it is doing (no-op without a listener).

    An executor can run for minutes (pull, redeploy, poll); MCP clients time a
    silent request out.  Whoever runs the operation — the gated tool itself in
    ``elicit`` / ``none`` mode, ``confirm_operation`` in ``token`` mode —
    forwards each line as an MCP progress notification.  A failing callback
    never fails the operation.
    """
    callback = _progress.get()
    if callback is None:
        return
    try:
        await callback(message)
    except Exception as exc:
        logger.debug("progress callback failed: %s", exc)


async def run_executor(name: str, args: dict[str, Any] | None, progress: ProgressCallback | None = None) -> Any:
    """Run the executor registered as ``name``; ``RuntimeError`` if there is none.

    ``progress`` receives the executor's :func:`report_progress` lines.
    """
    fn = _executors.get(name)
    if fn is None:
        raise RuntimeError(f"No executor named {name!r} is registered; the operation cannot be run.")
    token = _progress.set(progress)
    try:
        return await fn(dict(args or {}))
    finally:
        _progress.reset(token)


# ── Operations ──


@dataclass
class Operation:
    """A gated operation: everything needed to show it, run it and log it.

    Either one HTTP request (``method`` / ``endpoint`` / ``params`` / ``body``
    / ``encoding``) or a named executor with its arguments.
    """

    action: str
    target: str
    env_id: str | None = DEFAULT_ENV_ID
    endpoint: str = ""
    method: str = "POST"
    body: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    encoding: str = "json"
    executor: str | None = None
    executor_args: dict[str, Any] | None = None
    warning: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    #: Ties the audit events of one operation together.  Not a credential.
    id: str = field(default_factory=lambda: secrets.token_hex(6))
    expires: float = 0.0
    #: How the audit log names the mode when the operation is confirmed with its token.
    token_mode: str = ConfirmMode.TOKEN.value
    #: Shown instead of a request line: the tool call a write tool will make (:func:`_asked_first`).
    call: str = ""

    @property
    def classification(self) -> str:
        return TOOLS[self.action].cls.value if self.action in TOOLS else ToolClass.DESTRUCTIVE.value

    @property
    def title(self) -> str:
        return TOOLS[self.action].title if self.action in TOOLS else self.action

    def request_line(self) -> str:
        """``DELETE /api/agents/0/volumes/data`` or ``steps: update_project_images`` — never the body."""
        if self.call:
            return self.call
        if self.executor:
            return f"steps: {self.executor}"
        return request_line(self.method, self.endpoint, self.params)


class TokenStore:
    """One-time confirmation tokens, each holding the :class:`Operation` it confirms.

    A token is a random handle: it identifies the stored operation and nothing
    else — the operation cannot be changed after the proposal, so there is
    nothing for the caller to re-submit or hash.  Tokens expire after
    :data:`TOKEN_TTL` seconds and work once.
    """

    def __init__(self) -> None:
        self._tokens: dict[str, Operation] = {}

    def create(self, operation: Operation) -> str:
        self._purge()
        token = secrets.token_hex(8)
        operation.expires = clock() + TOKEN_TTL
        self._tokens[token] = operation
        return token

    def consume(self, token: str) -> Operation | None:
        """Remove and return the operation for ``token``; ``None`` if unknown, used or expired."""
        operation = self._tokens.pop(token, None)
        if operation is None or clock() > operation.expires:
            return None
        return operation

    def peek(self, token: str) -> Operation | None:
        """Look a token up without consuming it."""
        operation = self._tokens.get(token)
        if operation is not None and clock() > operation.expires:
            del self._tokens[token]
            return None
        return operation

    def _purge(self) -> None:
        now = clock()
        for token in [token for token, operation in self._tokens.items() if now > operation.expires]:
            del self._tokens[token]

    def __len__(self) -> int:
        self._purge()
        return len(self._tokens)


_token_store: TokenStore | None = None


def get_token_store() -> TokenStore:
    global _token_store
    if _token_store is None:
        _token_store = TokenStore()
    return _token_store


# ── Audit helpers ──

#: Set while the confirmation path handles the running tool call: its audit
#: entries are written there, not by the wrapper in :func:`tool`.
_accounted: ContextVar[bool] = ContextVar("arcane_mcp_accounted", default=False)
#: ``(mode, operation id)`` for the ``operation_result`` of a write tool the user approved first.
_direct_mode: ContextVar[tuple[str, str | None]] = ContextVar("arcane_mcp_direct_mode", default=("direct", None))


def _audit(event: str, operation: Operation, mode: str, **fields: Any) -> None:
    get_audit_log().write(
        event,
        op=operation.id,
        action=operation.action,
        target=operation.target,
        env_id=operation.env_id,
        classification=operation.classification,
        mode=mode,
        **fields,
    )


def _reports_failure(result: Any) -> bool:
    """Did a *completed* multi-step operation say that it failed (``{"success": false, ...}``)?"""
    return isinstance(result, Mapping) and result.get("success") is False


def _current_context() -> Context | None:
    try:
        return get_context()
    except RuntimeError:
        return None


async def execute_operation(operation: Operation, *, mode: str) -> Any:
    """Run an approved operation, audit how it ended, return the (budgeted) result.

    The one place a gated operation is executed, whatever the mode: the stored
    request is sent once (never retried), or the named executor runs with
    progress notifications.  A failure is recorded and raised as a
    :class:`~arcane_mcp.client.ToolFailure`; a multi-step executor that ran to
    the end and reports ``success: false`` is recorded as failed and its
    summary returned (it says which steps happened).  The project-name cache
    is cleared either way: whatever ran may have renamed or removed a project.
    """
    _accounted.set(True)
    ctx = _current_context()
    steps = 0

    async def progress(message: str) -> None:
        nonlocal steps
        steps += 1
        if ctx is not None and ctx.request_context is not None:
            await ctx.report_progress(steps, None, message)

    started = clock()
    try:
        if operation.executor:
            result = await run_executor(operation.executor, operation.executor_args, progress)
        else:
            json_body: dict[str, Any] | None = operation.body
            files: dict[str, tuple[None, str]] | None = None
            if operation.body is not None and operation.encoding == "multipart":
                json_body, files = None, multipart_fields(operation.body)  # httpx generates the boundary
            result = await api_request(
                operation.method,
                operation.endpoint,
                params=operation.params,
                json=json_body,
                files=files,
                stream=operation.encoding == "stream",
            )
    except Exception as exc:
        clear_cache()  # the request may have been applied before it failed
        failure = describe_failure(exc)
        _audit("operation_result", operation, mode, success=False, duration_ms=_elapsed_ms(started), error=summarize(failure.message))
        raise failure.with_prefix(f"{operation.action} failed: ") from exc
    except BaseException:
        # asyncio.CancelledError: the client gave up or the session dropped after the request left.
        clear_cache()
        _audit("operation_result", operation, mode, success=False, outcome="unknown", duration_ms=_elapsed_ms(started), error=CANCELLED)
        raise
    clear_cache()
    failed = _reports_failure(result)
    _audit(
        "operation_result",
        operation,
        mode,
        success=not failed,
        duration_ms=_elapsed_ms(started),
        result=summarize(result),
        error=summarize(str(result.get("error") or "the operation reported failure")) if failed else None,
    )
    return fit_to_budget(result)


#: ``error`` of an audit entry for a call that was cancelled while its request was out.
CANCELLED = "cancelled before Arcane answered; the request may have been applied — check the resource's state"


def _elapsed_ms(started: float) -> int:
    return max(0, round((clock() - started) * 1000))


# ── Asking the user (elicitation) ──

_MAX_MESSAGE_CHARS = 2000
_MAX_EXTRA_CHARS = 700
_MAX_TARGET_CHARS = 160
_MAX_REQUEST_CHARS = 240
_MAX_WARNING_CHARS = 600
#: Extras that are the server's own verdict on the operation: shown first, each on its line, never displaced.
_VERDICT_KEYS = ("risk_level", "risks", "changes", "would_remove", "reclaimable", "count")
#: Extras whose line structure is their content (a unified diff).
_MULTILINE_KEYS = frozenset({"diff", "env_diff"})


def _one_line(value: Any, limit: int) -> str:
    """``value`` as one bounded line: line breaks and control characters become spaces.

    Targets, names and request parameters come from the model (or from
    Arcane).  In the text a person approves they must not be able to start a
    line of their own or to push the lines after them out of the message.
    """
    text = " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _extra_text(key: str, value: Any) -> str:
    text = redact_text(value) if isinstance(value, str) else _compact_json(summarize(value))
    if key in _MULTILINE_KEYS:
        lines = ["".join(char if char.isprintable() else " " for char in line) for line in text.splitlines()]
        text = "\n".join(lines)
        return text if len(text) <= _MAX_EXTRA_CHARS else text[:_MAX_EXTRA_CHARS] + "…"
    return _one_line(text, _MAX_EXTRA_CHARS)


def confirmation_message(operation: Operation) -> str:
    """The text a human reads before approving: what, on what, the server's verdict, the request, what is lost, the plan.

    In ``elicit`` mode this text is the only thing between a confused or
    prompt-injected model and the operation, and the model supplies parts of
    it (names, parameters).  So the layout is fixed: every part is one bounded
    line (:func:`_one_line`), the server's own findings (``risk_level``,
    ``risks``, ``changes``, ``would_remove`` ...) come directly after the
    target and before any free text, and only the trailing previews (plan,
    diff) are cut when the message would exceed the limit.
    """
    name = operation.extra.get("project_name")
    target = f"{name} ({operation.target})" if name and name != operation.target else operation.target
    head = [
        f"Arcane: {operation.title} ({operation.action})",
        f"Target: {_one_line(target, _MAX_TARGET_CHARS)}"
        + (f" in environment {_one_line(operation.env_id, 40)}" if operation.env_id is not None else ""),
        f"Request: {_one_line(redact_inline(operation.request_line()), _MAX_REQUEST_CHARS)}",
    ]
    shown = {key: value for key, value in operation.extra.items() if key != "project_name" and value not in (None, "", [], {})}
    head += [f"{key}: {_extra_text(key, shown[key])}" for key in _VERDICT_KEYS if key in shown]
    if operation.warning:
        head.append(_one_line(operation.warning, _MAX_WARNING_CHARS))
    message = "\n".join(head)
    for key, value in shown.items():
        if key in _VERDICT_KEYS:
            continue
        line = f"\n{key}: {_extra_text(key, value)}"
        room = _MAX_MESSAGE_CHARS - len(message)
        if room < 40:
            break
        message += line if len(line) <= room else line[: room - 1] + "…"
    return message


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


class ElicitationFailed(Exception):  # noqa: N818 — an outcome of asking, caught in propose_operation
    """The client supports elicitation, was asked, and gave no usable answer (an error, a malformed form)."""


async def _ask_user(operation: Operation) -> Literal["accept", "decline", "cancel", "unsupported"]:
    """Ask through MCP elicitation.  ``"unsupported"`` when the client cannot be asked.

    "Cannot be asked" means exactly two things: there is no MCP session
    (``mcp.call_tool`` on the server object), or the client did not advertise
    the elicitation capability (or answers "method not found" although it
    did).  Only then may the token flow stand in.

    Everything else that is not an explicit answer — the dialog crashed, the
    request timed out, the client "accepted" with something other than the
    literal ``yes`` — raises :class:`ElicitationFailed`: a person may have
    been shown the question and did not say yes, so the operation must not
    become something the agent can confirm on its own.
    """
    ctx = _current_context()
    if ctx is None or ctx.request_context is None:
        return "unsupported"
    try:
        capable = ctx.session.check_client_capability(mt.ClientCapabilities(elicitation=mt.ElicitationCapability()))
    except Exception:
        capable = False
    if not capable:
        return "unsupported"
    try:
        # A list of strings is FastMCP's "pick one" form.  mypy only sees the first
        # overload of Context.elicit (docstrings sit between the overloads in
        # fastmcp 3.3.1, which ends the overload chain), hence the ignore.
        answer = await ctx.elicit(
            confirmation_message(operation) + "\n\nRun it?",
            response_type=["yes", "no"],  # type: ignore[arg-type]
        )
    except McpError as exc:
        if exc.error.code == mt.METHOD_NOT_FOUND:
            logger.info("The client advertises elicitation but does not implement it; using the token flow")
            return "unsupported"
        raise ElicitationFailed(f"the client answered the question with an error ({_one_line(exc.error.message, 120)})") from exc
    except Exception as exc:  # a malformed answer: pydantic ValidationError, ValueError ...
        raise ElicitationFailed(f"the client's answer could not be read ({type(exc).__name__})") from exc
    if isinstance(answer, AcceptedElicitation):
        choice: Any = answer.data
        if choice == "yes":
            return "accept"
        if choice == "no":
            return "decline"
        raise ElicitationFailed("the client accepted without choosing yes or no")
    return "cancel" if answer.action == "cancel" else "decline"


# ── propose_operation: what every gated tool ends with ──

_DEFAULT_WARNINGS = {
    ToolClass.DESTRUCTIVE.value: "Destructive: this removes or replaces something and cannot be undone through this server.",
    ToolClass.WRITE.value: "This changes running state for everything it targets.",
}
FALLBACK_NOTE = "The MCP client does not support elicitation, so the user could not be asked; the token flow is used instead."


async def propose_operation(
    *,
    action: str,
    target: str,
    endpoint: str | None = None,
    method: str = "POST",
    body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    env_id: str | None = DEFAULT_ENV_ID,
    encoding: str = "json",
    warning: str | None = None,
    extra: dict[str, Any] | None = None,
    executor: str | None = None,
    executor_args: dict[str, Any] | None = None,
) -> Any:
    """Hand a gated operation to the confirmation path; the mode decides what happens.

    Every gated tool ends with ``return await propose_operation(...)`` and does
    nothing mutating before it.  Depending on :func:`confirm_mode` the return
    value is

    * the operation's **result** — ``none`` mode, or ``elicit`` mode after the
      user said yes (the operation ran inside this call);
    * ``{"status": "declined" | "cancelled", "executed": false, ...}`` — the
      user said no;
    * a **proposal** ``{"status": "confirmation_required",
      "confirmation_token", "expires_in_seconds", "action", "target",
      "classification", "warning", "next_step", **extra}`` — ``token`` mode,
      or ``elicit`` mode with a client that cannot be asked (then with a
      ``note`` saying so).  Nothing has been sent.

    Parameters
    ----------
    action:
        The tool's own name; it selects the row of :data:`TOOLS`.
    target:
        What the operation acts on, as shown to the user and written to the
        audit log (a project ID, ``f"volume:{name}"``, ``"all"`` ...).
    endpoint:
        The fully built request path — ``client.agent_path()`` /
        ``client.api_path()``, so every segment is encoded and a bad one
        raises before anything is stored or asked.
    method, params, body:
        The request to send on approval.  ``body=None`` sends no body.
    env_id:
        Environment the operation belongs to (``None`` for global routes).
    encoding:
        ``"json"`` (default), ``"multipart"`` (``body`` is a flat dict of
        already serialised form fields) or ``"stream"`` (the reply is an
        NDJSON action log).
    warning:
        One or two sentences on what is lost or changed.  Shown to the user
        and returned in a proposal.  Do not put instructions for confirming in
        it — they depend on the mode and are added here.
    extra:
        A preview for whoever approves — ``{"plan": ...}``, ``{"preview":
        ...}``, ``project_name`` — shown in the elicitation text (bounded) and
        merged into a proposal.  It cannot override the standard keys.
    executor, executor_args:
        For an operation that is several requests (``update_project_images``):
        the name of a function registered with :func:`register_executor` and
        its JSON-serialisable arguments, *instead of* ``endpoint``.  One
        confirmation, however many steps.
    """
    _accounted.set(True)  # from here on this call's audit entries are written by the confirmation path
    if action not in TOOLS:
        raise ValueError(f"propose_operation(action={action!r}): the action must be the tool's name as listed in safety.TOOLS.")
    if encoding not in ("json", "multipart", "stream"):
        raise ValueError(f"encoding must be 'json', 'multipart' or 'stream', got {encoding!r}")
    if bool(executor) == bool(endpoint):
        raise ValueError("a gated operation needs exactly one of endpoint= (one request) or executor= (named multi-step executor)")
    if executor is not None and get_executor(executor) is None:
        raise ValueError(f"No executor named {executor!r} is registered.")
    mode = confirm_mode()  # raises on an unknown value: nothing is stored, asked or sent
    operation = Operation(
        action=action,
        target=target,
        env_id=env_id,
        endpoint=endpoint or "",
        method=method.upper(),
        body=body,
        params=params,
        encoding=encoding,
        executor=executor,
        executor_args=executor_args,
        extra=dict(extra or {}),
    )
    operation.warning = warning or _DEFAULT_WARNINGS[operation.classification]
    _audit(
        "operation_proposed",
        operation,
        mode.value,
        request=operation.request_line(),
        arguments=summarize(executor_args if executor else body),
    )

    if mode is ConfirmMode.NONE:
        return await execute_operation(operation, mode=mode.value)

    note: str | None = None
    if mode is ConfirmMode.ELICIT:
        try:
            answer = await _ask_user(operation)
        except ElicitationFailed as exc:
            # Fail closed: no token, nothing the agent could confirm by itself.
            _audit("operation_declined", operation, mode.value, reason=f"elicitation failed: {exc}")
            raise ToolFailure(
                f"The user could not be asked to confirm {action} on {_one_line(target, 80)}: {exc}. Nothing was changed.",
                hint="Do not retry on your own and do not look for another way to run it; tell the user that the confirmation failed.",
            ) from exc
        except BaseException:
            # Cancelled (client timeout, dropped session) while the question was open.
            _audit("operation_declined", operation, mode.value, reason="the call ended before the user answered")
            raise
        if answer == "accept":
            _audit("operation_approved", operation, mode.value, approved_by="user (elicitation)")
            return await execute_operation(operation, mode=mode.value)
        if answer != "unsupported":
            status = "cancelled" if answer == "cancel" else "declined"
            _audit("operation_declined", operation, mode.value, reason=f"user {status} the elicitation")
            return {
                "status": status,
                "executed": False,
                "action": action,
                "target": target,
                "message": f"The user {status} the confirmation; nothing was changed. Do not try again unless the user asks for it.",
            }
        if not _confirm_operation_served():
            # A token would be a dead end: confirm_operation is not among this server's tools (ARCANE_MCP_TOOLS_EXCLUDE ...).
            _audit("operation_declined", operation, mode.value, reason="the client cannot elicit and confirm_operation is not served")
            raise ToolFailure(
                f"{action} needs the user's confirmation, but the MCP client does not support elicitation and this server "
                "does not serve confirm_operation. Nothing was changed.",
                hint="Tell the user; the operator can use a client with elicitation or change the server's tool selection.",
            )
        note = FALLBACK_NOTE
        operation.token_mode = "elicit (token fallback)"

    token = get_token_store().create(operation)
    response: dict[str, Any] = dict(operation.extra)
    response.update(
        {
            "status": "confirmation_required",
            "confirmation_token": token,
            "expires_in_seconds": int(TOKEN_TTL),
            "action": action,
            "target": target,
            "classification": operation.classification,
            "warning": operation.warning,
            "next_step": "Nothing was executed. To run it, call confirm_operation(token=<confirmation_token>). "
            "This second call is a check for you, the agent, not an approval by the user: "
            "make sure the user asked for exactly this.",
        }
    )
    if note:
        response["note"] = note
    return response


async def confirm_proposed(token: str) -> Any:
    """Run the operation a confirmation token stands for (the body of ``confirm_operation``)."""
    _accounted.set(True)  # this call's audit entries are written here
    operation = get_token_store().consume(token)
    if operation is None:
        raise ToolFailure(
            "Invalid, used or expired confirmation token; nothing was executed.",
            hint=f"A token works once, for {int(TOKEN_TTL)} seconds. Call the original tool again to get a new one.",
        )
    mode = operation.token_mode
    _audit("operation_approved", operation, mode, approved_by="agent (confirm_operation)")
    return await execute_operation(operation, mode=mode)


# ── Registration ──

_P = ParamSpec("_P")


def _audited_directly(fn: Callable[_P, Awaitable[Any]], spec: ToolSpec) -> Callable[_P, Awaitable[Any]]:
    """Audit the changing requests a write tool sends itself, i.e. outside the confirmation path.

    One ``operation_result`` entry with ``mode: "direct"`` per call that handed
    at least one POST / PUT / PATCH / DELETE to the HTTP client.  A call that
    sent none (a dry run, a refused argument, a failed name lookup) changed
    nothing and is not logged; a call that went through
    :func:`propose_operation` is logged there.
    """

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
        accounted = _accounted.set(False)
        changes: list[str] = []
        collecting = sent_changes.set(changes)
        started = clock()
        error: str | None = None
        result: Any = None
        cancelled = False
        try:
            result = await fn(*args, **kwargs)
            return result
        except Exception as exc:
            error = describe_failure(exc).message
            raise
        except BaseException:
            # asyncio.CancelledError is not an Exception: without this branch a call that was
            # cancelled mid-request was logged as a success.
            cancelled, error = True, CANCELLED
            raise
        finally:
            handled = _accounted.get()
            _accounted.reset(accounted)
            sent_changes.reset(collecting)
            if changes and not handled:
                failed = error is not None or _reports_failure(result)
                mode, op = _direct_mode.get()
                get_audit_log().write(
                    "operation_result",
                    op=op,
                    outcome="unknown" if cancelled else None,
                    action=fn.__name__,
                    env_id=kwargs.get("env_id"),
                    classification=spec.cls.value,
                    mode=mode,
                    request=changes[0] if len(changes) == 1 else changes,
                    arguments=summarize({key: value for key, value in kwargs.items() if key != "env_id" and value is not None}),
                    success=not failed,
                    duration_ms=_elapsed_ms(started),
                    result=summarize(result) if error is None else None,
                    error=summarize(error) if error is not None else None,
                )

    return wrapper


#: Arguments that name what a tool acts on, in the order they are looked for.
_TARGET_ARGUMENTS = ("container", "project", "image", "name", "volume", "network", "repository", "activity_id", "registry_id", "webhook_id")


def _call_target(kwargs: Mapping[str, Any]) -> str:
    for key in _TARGET_ARGUMENTS:
        value = kwargs.get(key)
        if isinstance(value, str) and value:
            return value
    return "(see arguments)"


def _asked_first(fn: Callable[_P, Awaitable[Any]], spec: ToolSpec) -> Callable[_P, Awaitable[Any]]:
    """With ``ARCANE_MCP_CONFIRM_WRITES=1``: ask the user before an ungated write tool runs.

    The question is the same elicitation as for a gated operation
    (:func:`confirmation_message`): the tool, its target, the call with its
    (redacted) arguments.  Yes runs the tool (its changing requests are audited
    with ``mode: "elicit"`` and the same ``op`` id); no / cancel returns
    ``{"status": "declined" | "cancelled", "executed": false}`` and sends
    nothing.  There is no token fallback for these tools: a client that cannot
    be asked, or whose answer cannot be read, gets an MCP error and nothing is
    sent.  The switch is read per call, like ``ARCANE_MCP_CONFIRM``.
    """

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
        if not confirm_writes():
            return await fn(*args, **kwargs)
        shown = {key: value for key, value in kwargs.items() if key != "env_id" and value is not None}
        target = _call_target(kwargs)
        env_id = kwargs.get("env_id")
        operation = Operation(
            action=fn.__name__,
            target=target,
            env_id=env_id if isinstance(env_id, str) else None,
            call=f"{fn.__name__}({redact_inline(_compact_json(summarize(shown)))})",
        )
        operation.warning = _DEFAULT_WARNINGS[spec.cls.value]
        mode = ConfirmMode.ELICIT.value
        _audit("operation_proposed", operation, mode, request=operation.call, arguments=summarize(shown))
        try:
            answer = await _ask_user(operation)
        except ElicitationFailed as exc:
            _audit("operation_declined", operation, mode, reason=f"elicitation failed: {exc}")
            raise ToolFailure(
                f"The user could not be asked to confirm {fn.__name__} on {_one_line(target, 80)}: {exc}. Nothing was changed.",
                hint="Do not retry on your own and do not look for another way to run it; tell the user that the confirmation failed.",
            ) from exc
        except BaseException:
            _audit("operation_declined", operation, mode, reason="the call ended before the user answered")
            raise
        if answer == "unsupported":
            _audit("operation_declined", operation, mode, reason="the client cannot elicit (ARCANE_MCP_CONFIRM_WRITES needs it)")
            raise ToolFailure(
                f"{fn.__name__} needs the user's confirmation (ARCANE_MCP_CONFIRM_WRITES=1), but the MCP client "
                "does not support elicitation. Nothing was changed.",
                hint="Tell the user; the operator can use a client with elicitation or turn ARCANE_MCP_CONFIRM_WRITES off.",
            )
        if answer != "accept":
            status = "cancelled" if answer == "cancel" else "declined"
            _audit("operation_declined", operation, mode, reason=f"user {status} the elicitation")
            return {
                "status": status,
                "executed": False,
                "action": fn.__name__,
                "target": target,
                "message": f"The user {status} the confirmation; nothing was changed. Do not try again unless the user asks for it.",
            }
        _audit("operation_approved", operation, mode, approved_by="user (elicitation)")
        labelled = _direct_mode.set((mode, operation.id))
        try:
            return await fn(*args, **kwargs)
        finally:
            _direct_mode.reset(labelled)

    return wrapper


class _Unmasked(dict[str, Any]):
    """A result that carries a credential on purpose; see :func:`unmasked`."""


def unmasked(result: Mapping[str, Any]) -> dict[str, Any]:
    """Mark a tool result that must reach the model as it is, credentials included.

    Every tool result passes :func:`arcane_mcp.audit.mask_secrets` in
    :func:`tool` — so a tool that forgets about secrets leaks none.  The few
    results that exist to hand a credential out say so by returning this:
    ``reveal_secrets=True`` (:func:`sensitive_result`), the token of a webhook
    that was just created, and records a module has filtered field by field
    itself (registries).  ``tests/test_no_secret_leaks.py`` lists them.
    """
    return _Unmasked(result)


#: Keys of a result that look secret by name but are the model's to use.
_NOT_SECRET_KEYS = frozenset({"confirmation_token"})


def _mask_output(result: Any) -> Any:
    """The default for everything a tool returns: secret-looking values replaced (proposals and results alike)."""
    if isinstance(result, _Unmasked):
        return dict(result)
    masked, _ = mask_secrets(result)
    if isinstance(result, Mapping):
        for key in _NOT_SECRET_KEYS & set(result):
            masked[key] = result[key]
    return masked


def _masked(fn: Callable[_P, Awaitable[Any]]) -> Callable[_P, Awaitable[Any]]:
    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
        return _mask_output(await fn(*args, **kwargs))

    return wrapper


def _own_secrets(fn: Callable[_P, Awaitable[Any]]) -> Callable[_P, Awaitable[Any]]:
    """The outermost layer of a tool: credentials it sends are known by value for this call only (``audit.sent_secrets_scope``)."""

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
        with sent_secrets_scope():
            return await fn(*args, **kwargs)

    return wrapper


#: ``server -> the only tool names it may register`` (:func:`serve_only`).  A server without an entry registers every tool.
_SERVED: weakref.WeakKeyDictionary[FastMCP, frozenset[str]] = weakref.WeakKeyDictionary()
#: ``server -> names registered on it through`` :func:`tool`.
_REGISTERED: weakref.WeakKeyDictionary[FastMCP, set[str]] = weakref.WeakKeyDictionary()


def serve_only(mcp: FastMCP, names: Iterable[str]) -> None:
    """Limit ``mcp`` to the tools in ``names``: :func:`tool` registers no other one on it.

    Call it before the tool modules' ``register(mcp)``.  A tool that is not
    registered is not listed and cannot be called, whatever the client asks
    for.  The limit can be replaced only before the first registration.
    """
    selected = frozenset(names)
    unknown = sorted(selected - set(TOOLS))
    if unknown:
        raise ConfigurationError(f"serve_only: not in safety.TOOLS: {', '.join(unknown)}.")
    if _REGISTERED.get(mcp):
        raise RuntimeError("serve_only must be called before any tool is registered on the server.")
    _SERVED[mcp] = selected


def served_tools(mcp: FastMCP) -> frozenset[str] | None:
    """The limit set with :func:`serve_only`, or ``None`` for a server without one."""
    return _SERVED.get(mcp)


def registered_tools(mcp: FastMCP) -> frozenset[str]:
    """The names :func:`tool` has registered on ``mcp`` so far."""
    return frozenset(_REGISTERED.get(mcp, ()))


def _confirm_operation_served() -> bool:
    """Can the agent redeem a confirmation token on the server that runs this call?  (Unknown server: yes.)"""
    context = _current_context()
    served = _SERVED.get(context.fastmcp) if context is not None else None
    return served is None or "confirm_operation" in served


def tool(mcp: FastMCP) -> Callable[[Callable[_P, Awaitable[Any]]], Callable[_P, Awaitable[Any]]]:
    """Register a tool function on ``mcp`` — the only way a tool module registers one.

    ``@tool(mcp)`` is the single decorator of a tool::

        @tool(mcp)
        async def get_project(project: str, env_id: str = DEFAULT_ENV_ID) -> Any:
            ...

    The function's name is looked up in :data:`TOOLS` (no row, no tool), which
    supplies the title and the MCP annotations.  Failures become MCP errors
    and results are bounded (:func:`arcane_mcp.client.handle_api_errors`).
    Secret-looking values in the result are replaced (:func:`_mask_output`)
    unless the tool marked it :func:`unmasked`.  A ``write`` / ``destructive``
    tool that sends a changing request without going through
    :func:`propose_operation` is audited here: one ``operation_result`` entry
    with ``mode: "direct"`` per call.

    On a server limited with :func:`serve_only` a tool outside the selection
    is not registered at all (``ARCANE_MCP_TOOLSET`` and friends).
    """

    def decorate(fn: Callable[_P, Awaitable[Any]]) -> Callable[_P, Awaitable[Any]]:
        spec = tool_spec(fn.__name__)
        served = _SERVED.get(mcp)
        if served is not None and fn.__name__ not in served:
            return fn
        inner = fn if spec.cls is ToolClass.READ else _audited_directly(fn, spec)
        if spec.cls is not ToolClass.READ and not spec.gated and fn.__name__ not in TOKEN_TOOLS:
            inner = _asked_first(inner, spec)  # asks only when ARCANE_MCP_CONFIRM_WRITES=1
        wrapped = _own_secrets(handle_api_errors(_masked(inner)))
        mcp.tool(title=spec.title, annotations=annotations_for(spec))(wrapped)
        _REGISTERED.setdefault(mcp, set()).add(fn.__name__)
        return wrapped

    return decorate


SENSITIVE_WARNING = "This response may contain sensitive data (env vars, secrets, config). Handle with care."
REDACTED_NOTE = (
    "Secret-looking values (env vars, labels, lines of compose / .env files, URL passwords) are shown as [redacted]. "
    "Call again with reveal_secrets=true only when the user needs the real values, e.g. to edit and write the file back."
)

#: The ``reveal_secrets`` argument of every read tool whose result can carry credentials.
RevealSecrets = Annotated[
    bool,
    Field(
        description="true: return secret-looking values instead of [redacted]. Only when the user needs them; "
        "the call is written to the audit log."
    ),
]


def sensitive_result(data: Any) -> dict[str, Any]:
    """Wrap a result that is handed out *with* its secrets (``reveal_secrets=True``, a file read) with a warning for the model."""
    return unmasked({"classification": "credential_sensitive", "warning": SENSITIVE_WARNING, "data": data})


def masked_result(data: Any) -> dict[str, Any]:
    """Wrap an inspect-style result with its secret values replaced (:func:`arcane_mcp.audit.mask_secrets`).

    The default form of a result that carries container env vars, labels or
    compose / ``.env`` files.  ``secrets_redacted`` is the number of values
    replaced; the ``note`` is only there when something was.
    """
    masked, count = mask_secrets(data)
    result: dict[str, Any] = {"secrets_redacted": count}
    if count:
        result["note"] = REDACTED_NOTE
    result["data"] = masked
    return result


def audit_disclosure(action: str, target: str, env_id: str | None = DEFAULT_ENV_ID) -> None:
    """Record that a read tool handed out unredacted secrets (``reveal_secrets=True``).

    A read is on neither audit path (it proposes nothing and sends no changing
    request), so this is written once the tool holds the data.  One
    ``secrets_revealed`` entry: which tool, on what, where — never the values.
    """
    get_audit_log().write(
        "secrets_revealed",
        action=action,
        target=target,
        env_id=env_id,
        classification=tool_spec(action).cls.value,
    )


def secret_bearing_result(data: Any, *, reveal: bool, action: str, target: str, env_id: str | None = DEFAULT_ENV_ID) -> dict[str, Any]:
    """What a read tool returns for data that can hold credentials — the one place that decides masked or not.

    Default: :func:`masked_result`.  With the tool's ``reveal_secrets=True``:
    the data as Arcane sent it (:func:`sensitive_result`), and one audit entry
    (:func:`audit_disclosure`).  Call it after the fetch, so a failed read
    records nothing.  ``data`` is the API answer: Arcane's ``{"success",
    "data"}`` envelope is taken off, so the record sits directly under
    ``data`` of the result.
    """
    if isinstance(data, Mapping) and "data" in data and isinstance(data.get("success"), bool):
        data = data["data"]
    if not reveal:
        return masked_result(data)
    audit_disclosure(action, target, env_id)
    return sensitive_result(data)


def refuse_masked_content(content: str | None, what: str) -> None:
    """Refuse to write back a file that is not the real text: a masked copy (``[redacted]``) or one the response budget cut.

    Without this an agent that reads a compose file, changes one line and
    saves it would replace every secret in it with the literal placeholder,
    and saving a shortened copy would delete everything that was cut out.
    """
    if content is not None and is_cut(content):
        raise ToolFailure(
            f"The {what} contains a '[N chars truncated]' marker: it is a shortened copy, and saving it would delete the missing part.",
            hint=f"Nothing was sent. Do not guess the missing part: ask the user to raise {BUDGET_ENV_VAR} (0 = no limit), "
            "then read the file again; or edit it in Arcane.",
        )
    if content is not None and REDACTED in content:
        raise ToolFailure(
            f"The {what} contains the placeholder {REDACTED}: it is a masked copy, and saving it would overwrite the real secrets.",
            hint="Read the file again with reveal_secrets=true, apply the change to that text and send it. Nothing was sent.",
        )

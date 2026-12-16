"""Local helper tools: confirm a proposed operation, look at a token, read the audit log.

``confirm_operation`` and ``get_operation_status`` exist only when a
confirmation token can be issued at all: in ``token`` mode and in ``elicit``
mode (the fallback for clients without elicitation).  With
``ARCANE_MCP_CONFIRM=none`` gated tools run directly and neither tool is
registered — two fewer schemas in every request, and nothing for a model to
call by mistake.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from .. import safety
from ..audit import MAX_TAIL, STDERR, get_audit_log
from ..budget import fit_to_budget
from ..safety import confirm_proposed, get_token_store, token_tools_enabled, tool

EventType = Annotated[
    str | None,
    Field(description="Only this event: operation_proposed, operation_approved, operation_declined or operation_result."),
]


def register(mcp: FastMCP) -> None:
    if token_tools_enabled():
        _register_token_tools(mcp)

    @tool(mcp)
    async def read_audit_log(
        lines: Annotated[int, Field(description="How many of the newest entries to read (at most 1000).")] = 50,
        event_type: EventType = None,
    ) -> Any:
        """Read the newest entries of the audit log of changes made through this server (oldest first).

        Each entry is a summary: action, target, env_id, mode, success, duration_ms, a short result or error.
        """
        log = get_audit_log()
        if lines < 1:
            raise ValueError(f"lines must be an integer >= 1, got {lines!r}.")
        entries = log.tail(min(lines, MAX_TAIL))
        if event_type:
            entries = [entry for entry in entries if entry.get("event") == event_type]
        result: dict[str, Any] = {"log": log.target, "returned": len(entries), "items": entries}
        if log.target == STDERR:
            result["note"] = "The audit log is written to the server's standard error (ARCANE_MCP_AUDIT_LOG); it cannot be read back here."
        # Oldest first; when the entries exceed the response budget the oldest go, not the newest.
        return fit_to_budget(result, keep="tail", hint="Use a smaller `lines` value or an `event_type` filter.")


def _register_token_tools(mcp: FastMCP) -> None:
    @tool(mcp)
    async def confirm_operation(
        token: Annotated[str, Field(description="The confirmation_token a tool returned with status confirmation_required.")],
    ) -> Any:
        """Run the operation a tool proposed: second step of the token flow, valid once within 120 seconds.

        This is a check for the agent, not an approval by the user; a multi-step operation sends progress notifications.
        """
        return await confirm_proposed(token)

    @tool(mcp)
    async def get_operation_status(
        token: Annotated[str, Field(description="A confirmation_token.")],
    ) -> Any:
        """Check whether a confirmation token is still valid, without using it."""
        operation = get_token_store().peek(token)
        if operation is None:
            return {"valid": False, "note": "Unknown, used or expired token. Call the original tool again to get a new one."}
        return {
            "valid": True,
            "expires_in_seconds": max(0, int(operation.expires - safety.clock())),
            "action": operation.action,
            "target": operation.target,
            "classification": operation.classification,
            "request": operation.request_line(),
        }

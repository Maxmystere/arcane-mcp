"""Safety tools: confirm destructive operations and read audit log."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastmcp import Context, FastMCP

from ..budget import fit_to_budget
from ..client import api_request, error_result, multipart_fields
from ..resolve import clear_cache
from ..safety import (
    ToolClass,
    compute_resource_hash,
    get_audit_log,
    get_token_store,
    run_executor,
)

logger = logging.getLogger(__name__)


def register(mcp: FastMCP) -> None:
    token_store = get_token_store()
    audit_log = get_audit_log()

    @mcp.tool()
    async def confirm_operation(token: str, ctx: Context, operation_hash: str | None = None) -> Any:
        """Confirm and execute a destructive operation.

        Provide the ``confirmation_token`` that the earlier destructive tool
        call returned, and optionally the ``operation_hash`` for strongest
        safety.  The token expires after 120 seconds.

        When ``operation_hash`` is provided it MUST match the hash returned
        by the destructive tool.  This prevents a token obtained for

            remove_container("my-app")

        from being used to execute

            remove_container("other-app").

        If the target resource supports it, the server will also check
        whether the resource has changed since the token was issued.
        If it has, the confirmation is denied.

        A multi-step operation (update_project_images) can run for minutes;
        it sends MCP progress notifications while it works.
        """
        # Validate token
        entry = token_store.consume(token, operation_hash=operation_hash)
        if entry is None:
            return {
                "error": "Invalid or expired confirmation token. "
                "If operation_hash was provided, it may not match. "
                "Tokens expire after 120 seconds. "
                "Request a new token by calling the destructive tool again.",
            }

        audit_log.log_approved(
            token=token,
            action=entry["action"],
            target=entry["target"],
            env_id=entry.get("env_id", "0"),
        )

        # Resource change detection — re-fetch and compare hashes
        stored_resource_hash = entry.get("resource_hash")
        if stored_resource_hash is not None:
            try:
                inspect_endpoint = entry.get("inspect_endpoint", entry["endpoint"].rstrip("/"))
                inspect_resp = await api_request(
                    "GET",
                    inspect_endpoint,
                    raw=True,
                    agent_token=entry.get("agent_token"),
                )
                if inspect_resp.status_code < 500:
                    fresh_hash = compute_resource_hash(inspect_resp.json())
                    if fresh_hash is not None and fresh_hash != stored_resource_hash:
                        logger.warning(
                            "Token %s: resource %s changed since proposal",
                            token,
                            entry["target"],
                        )
                        return {
                            "error": "Resource state has changed since the "
                            f"confirmation token was created. "
                            f"The target {entry['target']} was modified between "
                            f"the proposal and this confirmation. "
                            f"Call the destructive tool again to create a fresh token.",
                            "action": entry["action"],
                            "target": entry["target"],
                        }
            except Exception as e:
                logger.debug("Resource change check skipped for %s: %s", entry["target"], e)

        # Execute: replay the stored request verbatim.
        endpoint: str = entry["endpoint"]
        body: dict[str, Any] | None = entry.get("body")
        encoding = entry.get("encoding", "json")
        json_body: dict[str, Any] | None = body
        files: dict[str, tuple[None, str]] | None = None
        if body is not None and encoding == "multipart":
            # Plain text form fields; httpx generates the boundary.
            json_body, files = None, multipart_fields(body)

        executor: str | None = entry.get("executor")
        steps = 0

        async def progress(message: str) -> None:
            nonlocal steps
            steps += 1
            await ctx.report_progress(steps, None, message)

        try:
            if executor:
                # A named multi-step operation (update_project_images: pull,
                # redeploy, poll) instead of one stored request.
                result = await run_executor(executor, entry.get("executor_args"), progress)
            else:
                result = await api_request(
                    entry["method"],
                    endpoint,
                    params=entry.get("params"),
                    json=json_body,
                    files=files,
                    # Arcane action endpoints (e.g. /system/upgrade) answer with
                    # newline-delimited JSON; resp.json() raises "Extra data".
                    stream=encoding == "stream",
                    agent_token=entry.get("agent_token"),
                )
        except Exception as e:
            clear_cache()  # the request may have been applied before it failed
            if isinstance(e, httpx.HTTPStatusError):
                error = f"HTTP {e.response.status_code}: {e.response.text}"
            else:
                error = str(e)
            audit_log.log_result(
                token=token,
                action=entry["action"],
                target=entry["target"],
                env_id=entry.get("env_id", "0"),
                success=False,
                error=error,
            )
            return fit_to_budget(error_result(e))

        # Whatever just ran may have renamed, removed or created a project:
        # a name resolved before it (even between proposal and confirmation)
        # must not be served from the cache afterwards.
        clear_cache()

        # A stream can complete transport-wise and still report a failure
        # inside its event payload; record that in the audit trail.
        # An executor reports the same way: {"success": False, "error": ...}.
        reports_success = encoding == "stream" or bool(executor)
        stream_failed = reports_success and isinstance(result, dict) and not result.get("success")
        audit_log.log_result(
            token=token,
            action=entry["action"],
            target=entry["target"],
            env_id=entry.get("env_id", "0"),
            success=not stream_failed,
            result=result,
            error=(result.get("error") or "operation reported failure") if stream_failed else None,
        )
        # The audit log keeps the full result; the agent gets one that fits
        # the response budget (a confirmed redeploy can stream megabytes of logs).
        return fit_to_budget(result)

    @mcp.tool()
    async def read_audit_log(lines: int = 50, event_type: str | None = None) -> Any:
        """Read the last N lines of the audit log for destructive operations.

        Parameters
        ----------
        lines:
            Number of most recent log entries to return.
        event_type:
            Optional filter: ``operation_proposed``, ``operation_approved``,
            or ``operation_result``.  When omitted, returns all events.
        """
        entries = audit_log.read_lines(lines)
        if event_type:
            entries = [e for e in entries if e.get("event") == event_type]
        # Oldest first; when the entries exceed the response budget the oldest go, not the newest.
        return fit_to_budget(entries, keep="tail", hint="Use a smaller `lines` value or an `event_type` filter.")

    @mcp.tool()
    async def get_operation_status(token: str) -> Any:
        """Check whether a confirmation token is still valid without consuming it.

        Returns the operation details (minus sensitive fields) or an error
        if the token is invalid or expired.
        """
        entry = token_store.peek(token)
        if entry is None:
            return {
                "error": "Token not found or expired.",
                "token": token,
                "valid": False,
            }
        return {
            "token": token,
            "valid": True,
            "expires_in_seconds": max(0, int(entry["expires"] - __import__("time").time())),
            "action": entry["action"],
            "target": entry["target"],
            "classification": entry.get("classification", ToolClass.DESTRUCTIVE_WRITE),
            "operation_hash": entry.get("operation_hash"),
        }

    @mcp.tool()
    async def classify_tool(
        action: str,
        classification: str = ToolClass.DESTRUCTIVE_WRITE,
    ) -> Any:
        """Return the classification label for a given tool classification value."""
        from ..safety import CLASSIFICATION_LABELS

        return {
            "classification": classification,
            "label": CLASSIFICATION_LABELS.get(ToolClass(classification), "Unknown"),
        }
